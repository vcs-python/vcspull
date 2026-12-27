"""Repository status checking functionality for vcspull."""

from __future__ import annotations

import argparse
import asyncio
import dataclasses
import logging
import os
import pathlib
import re
import subprocess
import sys
import time
import typing as t

from libvcs import exc as vcs_exc
from libvcs._internal.types import VCSLiteral

from vcspull._internal.private_path import PrivatePath
from vcspull._internal.sync import checkout_settings, create_sync_project
from vcspull.config import (
    GroupNames,
    filter_by_group,
    filter_repos,
    load_scoped_configs,
    unique_repos,
)
from vcspull.types import ConfigDict
from vcspull.validator import match_vcs_url

from ._colors import Colors, get_color_mode
from ._output import JsonObject, OutputFormatter, get_output_mode, repo_label
from ._workspaces import add_group_argument, filter_by_workspace

log = logging.getLogger(__name__)

DEFAULT_STATUS_CONCURRENCY = max(1, min(32, (os.cpu_count() or 4) * 2))
ANSI_ESCAPE_RE = re.compile(r"\x1b\[[0-9;]*m")


class PositionDict(t.TypedDict):
    """Serialized checkout position from ``libvcs.WorkingCopyPosition``."""

    revision: str
    ref_name: str
    ref_kind: t.Literal["branch", "bookmark", "tag", "commit", "url"]
    follows: bool
    mixed: bool
    switched: bool


class StatusPolicyDict(t.TypedDict):
    """Serialized synchronization policy from ``libvcs.SyncPolicy``."""

    drift: t.Literal["keep", "follow", "warn"]
    dirty: t.Literal["abort", "preserve", "discard"]


class StatusError(t.TypedDict):
    """Structured error recorded while inspecting repository status."""

    step: str
    message: str


class StatusResult(t.TypedDict):
    """Typed status payload for a single repository."""

    name: str
    alias: str | None
    path: str
    workspace_root: str
    exists: bool
    is_git: bool
    vcs: VCSLiteral | None
    position: PositionDict | None
    target_position: PositionDict | None
    configured_target: bool
    policy: StatusPolicyDict | None
    drifted: bool | None
    errors: list[StatusError]
    clean: bool | None
    branch: str | None
    ahead: int | None
    behind: int | None
    skip_reason: str | None


@dataclasses.dataclass
class StatusCheckConfig:
    """Configuration options for status checking.

    Attributes
    ----------
    max_concurrent : int
        Ceiling on repositories inspected at once (``--max-concurrent``),
        bounding the semaphore that guards the async checks.
    detailed : bool
        Collect the current branch and ahead/behind counts on top of the
        existence, VCS, and cleanliness checks (``--detailed``). Each extra
        field costs another git invocation per repository.
    """

    max_concurrent: int
    detailed: bool


def _visible_length(text: str) -> int:
    """Return the printable length of string stripped of ANSI codes."""
    return len(ANSI_ESCAPE_RE.sub("", text))


class StatusProgressPrinter:
    """Render incremental status check progress for TTY output."""

    def __init__(self, total: int, colors: Colors, enabled: bool) -> None:
        """Initialize the progress printer.

        Parameters
        ----------
        total : int
            Total number of repositories to check
        colors : Colors
            Color formatter instance
        enabled : bool
            Whether progress output is enabled
        """
        self.total = total
        self._colors = colors
        self._enabled = enabled and total > 0
        self._stream = sys.stdout
        self._last_render_len = 0

    def update(self, processed: int, exists: int, missing: int) -> None:
        """Update the progress line with the latest counts.

        Parameters
        ----------
        processed : int
            Number of repositories processed so far
        exists : int
            Number of repositories that exist
        missing : int
            Number of repositories that are missing
        """
        if not self._enabled:
            return

        line = " ".join(
            (
                f"Progress: {processed}/{self.total}",
                self._colors.success(f"✓:{exists}"),
                self._colors.error(f"✗:{missing}"),
            ),
        )
        clean_len = _visible_length(line)
        padding = max(self._last_render_len - clean_len, 0)
        self._stream.write("\r" + line + " " * padding)
        self._stream.flush()
        self._last_render_len = clean_len

    def finish(self) -> None:
        """Ensure the progress line is terminated with a newline."""
        if not self._enabled:
            return
        self._stream.write("\n")
        self._stream.flush()


def create_status_subparser(parser: argparse.ArgumentParser) -> None:
    """Create ``vcspull status`` argument subparser.

    Parameters
    ----------
    parser : argparse.ArgumentParser
        The parser to configure
    """
    from .sync import _positive_int_arg

    parser.add_argument(
        "-f",
        "--file",
        dest="config",
        metavar="FILE",
        help="path to config file (replaces the resolved scope stack)",
    )
    parser.add_argument(
        "-w",
        "--workspace",
        "--workspace-root",
        dest="workspace_root",
        metavar="DIR",
        help="filter by workspace root directory",
    )
    add_group_argument(parser)
    parser.add_argument(
        "repo_patterns",
        metavar="term",
        nargs="*",
        help=(
            "terms: a name or an alias (supports fnmatch). "
            "A term that names an alias selects every repo that answers to it"
        ),
    )
    parser.add_argument(
        "--detailed",
        "-d",
        action="store_true",
        help="show detailed status information",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        dest="output_json",
        help="output as JSON",
    )
    parser.add_argument(
        "--ndjson",
        action="store_true",
        dest="output_ndjson",
        help="output as NDJSON (one JSON per line)",
    )
    parser.add_argument(
        "--color",
        choices=["auto", "always", "never"],
        default="auto",
        help="when to use colors (default: auto)",
    )
    parser.add_argument(
        "--no-concurrent",
        "--sequential",
        action="store_true",
        dest="no_concurrent",
        help="check repositories sequentially instead of concurrently",
    )
    parser.add_argument(
        "--max-concurrent",
        type=_positive_int_arg,
        metavar="N",
        dest="max_concurrent",
        help=(
            f"maximum concurrent status checks (default: {DEFAULT_STATUS_CONCURRENCY})"
        ),
    )


async def _check_repos_status_async(
    repos: list[ConfigDict],
    *,
    config: StatusCheckConfig,
    progress: StatusProgressPrinter | None,
) -> list[StatusResult]:
    """Check repository status concurrently using asyncio.

    Parameters
    ----------
    repos : list[ConfigDict]
        List of repository configurations to check
    config : StatusCheckConfig
        Configuration for status checking
    progress : StatusProgressPrinter | None
        Optional progress printer for live updates

    Returns
    -------
    list[StatusResult]
        List of status dictionaries in completion order
    """
    if not repos:
        return []

    semaphore = asyncio.Semaphore(min(config.max_concurrent, len(repos)))
    results: list[StatusResult] = []
    exists_count = 0
    missing_count = 0

    async def check_with_limit(repo: ConfigDict) -> StatusResult:
        async with semaphore:
            return await asyncio.to_thread(
                check_repo_status,
                repo,
                detailed=config.detailed,
            )

    tasks = [asyncio.create_task(check_with_limit(repo)) for repo in repos]

    for index, task in enumerate(asyncio.as_completed(tasks), start=1):
        status = await task
        results.append(status)

        # Update counts for progress
        if status["exists"]:
            exists_count += 1
        else:
            missing_count += 1

        if progress is not None:
            progress.update(index, exists_count, missing_count)

    return results


def _run_git_command(
    repo_path: pathlib.Path,
    *args: str,
) -> subprocess.CompletedProcess[str] | None:
    """Execute a git command and return the completed process."""
    try:
        return subprocess.run(
            ["git", "-c", "protocol.allow=never", *args],
            cwd=repo_path,
            env={
                **{
                    key: value
                    for key, value in os.environ.items()
                    if key != "GIT_CONFIG"
                },
                "GIT_NO_LAZY_FETCH": "1",
                "GIT_TERMINAL_PROMPT": "0",
            },
            capture_output=True,
            text=True,
            check=True,
        )
    except (subprocess.CalledProcessError, FileNotFoundError):
        return None


def _exists(path: pathlib.Path) -> bool:
    """Return whether *path* exists, as far as the current user may see.

    Before Python 3.14, :meth:`pathlib.Path.exists` raises an error for a path in
    a directory that the user may not enter, such as another user's home.

    Examples
    --------
    >>> _exists(tmp_path), _exists(tmp_path / "flask")
    (True, False)
    """
    try:
        return path.exists()
    except OSError:
        return False


def check_repo_status(repo: ConfigDict, detailed: bool = False) -> StatusResult:
    """Check the status of a single repository.

    Parameters
    ----------
    repo : ConfigDict
        Repository configuration
    detailed : bool
        Whether to include detailed status information

    Returns
    -------
    dict
        Repository status information
    """
    repo_path = pathlib.Path(str(repo.get("path", "")))
    repo_name = repo.get("name", "unknown")
    workspace_root = repo.get("workspace_root", "")

    status: StatusResult = {
        "name": repo_name,
        "alias": repo.get("alias"),
        "path": str(PrivatePath(repo_path)),
        "workspace_root": workspace_root,
        "exists": False,
        "is_git": False,
        "vcs": None,
        "position": None,
        "target_position": None,
        "configured_target": bool(repo.get("working_copy")),
        "policy": None,
        "drifted": None,
        "errors": [],
        "clean": None,
        "branch": None,
        "ahead": None,
        "behind": None,
        "skip_reason": repo.get("skip_reason"),
    }

    if not _exists(repo_path):
        return status
    status["exists"] = True
    vcs: VCSLiteral | None = next(
        (name for name in ("git", "hg", "svn") if _exists(repo_path / f".{name}")),
        None,
    )
    status["vcs"] = vcs
    status["is_git"] = vcs == "git"
    if vcs is None or status["skip_reason"]:
        return status

    step = "configuration"
    try:
        target, policy = checkout_settings(repo.get("working_copy"))
        status["policy"] = {
            "drift": policy.drift,
            "dirty": policy.dirty,
        }
        expected = repo.get("vcs")
        if expected is None and (url := repo.get("url", repo.get("pip_url"))):
            matches = match_vcs_url(str(url))
            expected = matches[0] if len(matches) == 1 else None
        if expected is not None and vcs != expected:
            msg = f"configured {expected} repository contains a {vcs} checkout"
            raise ValueError(msg)  # noqa: TRY301 - report configuration with unknown state
        project = create_sync_project(repo, vcs=vcs)
        step = "dirty"
        status["clean"] = not project.is_dirty()
        step = "position"
        position = project.get_position()
        status["position"] = t.cast("PositionDict", dataclasses.asdict(position))
        if detailed:
            status["branch"] = position.ref_name
        step = "target"
        resolved = project.resolve_target(target)
        status["target_position"] = t.cast("PositionDict", dataclasses.asdict(resolved))
        drifted = position.revision != resolved.revision
        if vcs == "svn":
            drifted = drifted or (
                position.ref_name != resolved.ref_name or position.switched
            )
            if position.mixed and not drifted:
                status["drifted"] = None
                status["errors"].append(
                    {"step": "target", "message": "mixed working-copy revisions"}
                )
            else:
                status["drifted"] = drifted
        else:
            status["drifted"] = drifted
    except (
        OSError,
        ValueError,
        TypeError,
        NotImplementedError,
        vcs_exc.LibVCSException,
    ) as error:
        status["errors"].append({"step": step, "message": str(error)})

    if detailed and vcs == "git":
        counts = _run_git_command(
            repo_path, "rev-list", "--left-right", "--count", "@{upstream}...HEAD"
        )
        if counts is not None:
            parts = counts.stdout.strip().split()
            if len(parts) == 2 and all(part.isdecimal() for part in parts):
                status["behind"], status["ahead"] = map(int, parts)

    return status


def status_repos(
    repo_patterns: list[str],
    config_path: pathlib.Path | None,
    workspace_root: str | None,
    detailed: bool,
    output_json: bool,
    output_ndjson: bool,
    color: str,
    concurrent: bool = True,
    max_concurrent: int | None = None,
    include_project: bool = True,
    groups: GroupNames = (),
) -> None:
    """Check status of configured repositories.

    Parameters
    ----------
    repo_patterns : list[str]
        Patterns to filter repositories (fnmatch)
    config_path : pathlib.Path | None
        Path to config file, or None to auto-discover
    workspace_root : str | None
        Filter by workspace root
    detailed : bool
        Show detailed status information
    output_json : bool
        Output as JSON
    output_ndjson : bool
        Output as NDJSON
    color : str
        Color mode (auto, always, never)
    concurrent : bool
        Whether to check repositories concurrently (default: True)
    max_concurrent : int | None
        Maximum concurrent status checks (default: based on CPU count)
    include_project : bool
        Include ``.vcspull.*`` files found above the working directory
    groups : GroupNames
        Only repositories in at least one of these groups
    """
    # Load configs
    configs = load_scoped_configs(
        config_path,
        include_project=include_project,
        report=not (output_json or output_ndjson),
        terms=repo_patterns or (),
        groups=groups,
    )
    configs = filter_by_group(configs, groups)

    # Filter by patterns if provided
    if repo_patterns:
        found_repos: list[ConfigDict] = []
        for pattern in repo_patterns:
            found_repos.extend(filter_repos(configs, name=pattern))
        found_repos = unique_repos(found_repos)
    else:
        # No patterns = all repos
        found_repos = configs

    # Further filter by workspace root if specified
    if workspace_root:
        found_repos = filter_by_workspace(found_repos, workspace_root)

    # Initialize output formatter and colors
    output_mode = get_output_mode(output_json, output_ndjson)
    formatter = OutputFormatter(output_mode)
    colors = Colors(get_color_mode(color))

    if not found_repos:
        formatter.emit_text(colors.warning("No repositories found."))
        formatter.finalize()
        return

    # Check status of repositories (concurrent or sequential)
    if concurrent:
        # Concurrent mode using asyncio
        actual_max_concurrent = (
            max_concurrent if max_concurrent is not None else DEFAULT_STATUS_CONCURRENCY
        )
        check_config = StatusCheckConfig(
            max_concurrent=actual_max_concurrent,
            detailed=detailed,
        )

        # Enable progress for TTY human output
        from ._output import OutputMode

        progress_enabled = formatter.mode == OutputMode.HUMAN and sys.stdout.isatty()
        progress_printer = StatusProgressPrinter(
            len(found_repos),
            colors,
            progress_enabled,
        )

        start_time = time.perf_counter()
        status_results = asyncio.run(
            _check_repos_status_async(
                found_repos,
                config=check_config,
                progress=progress_printer if progress_enabled else None,
            ),
        )
        duration_ms = int((time.perf_counter() - start_time) * 1000)

        if progress_enabled:
            progress_printer.finish()
    else:
        # Sequential mode (original behavior)
        status_results = []
        for repo in found_repos:
            status = check_repo_status(repo, detailed=detailed)
            status_results.append(status)
        duration_ms = None

    # Process results
    summary = {
        "total": 0,
        "exists": 0,
        "missing": 0,
        "clean": 0,
        "dirty": 0,
        "skipped": 0,
    }

    for status in status_results:
        summary["total"] += 1

        if status["skip_reason"]:
            summary["skipped"] += 1
        elif status["exists"]:
            summary["exists"] += 1
            if status["clean"] is True:
                summary["clean"] += 1
            elif status["clean"] is False:
                summary["dirty"] += 1
        else:
            summary["missing"] += 1

        # Emit status
        status_payload = t.cast(
            "JsonObject",
            {
                "reason": "status",
                **status,
            },
        )
        formatter.emit(status_payload)

        # Human output
        _format_status_line(status, formatter, colors, detailed)

    # Emit summary
    summary_payload = t.cast(
        "JsonObject",
        {
            "reason": "summary",
            **summary,
            **({"duration_ms": duration_ms} if duration_ms is not None else {}),
        },
    )
    formatter.emit(summary_payload)

    # Human summary
    formatter.emit_text(
        f"\n{colors.info('Summary:')} {summary['total']} repositories, "
        f"{colors.success(str(summary['exists']))} exist, "
        f"{colors.error(str(summary['missing']))} missing"
        + (f", {summary['skipped']} skipped" if summary["skipped"] else ""),
    )

    formatter.finalize()


def _format_status_line(
    status: StatusResult,
    formatter: OutputFormatter,
    colors: Colors,
    detailed: bool,
) -> None:
    """Format a single repository status line for human output.

    Parameters
    ----------
    status : dict
        Repository status information
    formatter : OutputFormatter
        Output formatter
    colors : Colors
        Color manager
    detailed : bool
        Whether to show detailed information
    """
    name = repo_label(status["name"], status.get("alias"))

    if status["skip_reason"]:
        symbol = colors.muted("-")
        left = " (its checkout is still here)" if status["exists"] else ""
        status_color = colors.muted(f"skipped here: {status['skip_reason']}{left}")
    elif not status["exists"]:
        symbol = colors.error("✗")
        message = "missing"
        status_color = colors.error(message)
    elif status.get("vcs") or status["is_git"]:
        symbol = colors.success("✓")
        clean_state = status["clean"]
        ahead = status.get("ahead")
        behind = status.get("behind")
        if clean_state is None:
            message = "status unavailable"
            status_color = colors.warning(message)
        elif clean_state is False:
            message = "dirty"
            status_color = colors.warning(message)
        elif isinstance(ahead, int) and isinstance(behind, int):
            if ahead > 0 and behind > 0:
                message = f"diverged (ahead {ahead}, behind {behind})"
                status_color = colors.warning(message)
            elif ahead > 0:
                message = f"ahead by {ahead}"
                status_color = colors.info(message)
            elif behind > 0:
                message = f"behind by {behind}"
                status_color = colors.warning(message)
            else:
                message = "up to date"
                status_color = colors.success(message)
        else:
            message = "up to date" if clean_state else "dirty"
            status_color = (
                colors.success(message)
                if clean_state in {True, None}
                else colors.warning(message)
            )
    else:
        symbol = colors.warning("⚠")
        message = "not a supported VCS checkout"
        status_color = colors.warning(message)

    drifted = status.get("drifted")
    if drifted is True:
        status_color += colors.warning("; target drifted")
    elif status.get("errors"):
        status_color += colors.warning("; target unavailable")
    formatter.emit_text(f"{symbol} {colors.info(name)}: {status_color}")

    if detailed:
        formatter.emit_text(
            f"  {colors.muted('Path:')} {PrivatePath(status['path'])}",
        )
        for error in status.get("errors", []):
            formatter.emit_text(f"  {error['step']}: {error['message']}")
        branch = status.get("branch")
        if branch:
            formatter.emit_text(f"  {colors.muted('Branch:')} {branch}")
        ahead = status.get("ahead")
        behind = status.get("behind")
        if isinstance(ahead, int) and isinstance(behind, int):
            formatter.emit_text(f"  {colors.muted('Ahead/Behind:')} {ahead}/{behind}")
