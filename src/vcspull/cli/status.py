"""Repository status checking functionality for vcspull."""

from __future__ import annotations

import argparse
import collections
import collections.abc
import dataclasses
import functools
import logging
import os
import pathlib
import queue
import re
import subprocess
import sys
import threading
import time
import typing as t

from libvcs import SyncTarget, exc as vcs_exc
from libvcs._internal.types import VCSLiteral

from vcspull import exc
from vcspull._internal.private_path import PrivatePath, hide_private
from vcspull._internal.sync import (
    checkout_settings,
    create_sync_project,
    find_obstacle,
    remote_changes,
    unfinished_git_command,
)
from vcspull._internal.sync_process import stop_descendants, stop_sessions
from vcspull.config import (
    GroupNames,
    load_scoped_configs,
)
from vcspull.types import ConfigDict
from vcspull.validator import match_vcs_url

from ._colors import Colors, get_color_mode
from ._output import JsonObject, OutputFormatter, get_output_mode, repo_label
from ._workspaces import (
    TERMS_HELP,
    add_group_argument,
    explain_selection,
    narrow_repos,
    select_repos,
)

log = logging.getLogger(__name__)

ResultT = t.TypeVar("ResultT")

DEFAULT_STATUS_CONCURRENCY = max(1, min(32, (os.cpu_count() or 4) * 2))
DEFAULT_STATUS_TIMEOUT = 60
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
    remote_changes: list[str]
    errors: list[StatusError]
    clean: bool | None
    branch: str | None
    ahead: int | None
    behind: int | None
    skip_reason: str | None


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
        self._counts: collections.Counter[str] = collections.Counter()

    def update(self, status: StatusResult) -> None:
        """Count one more checked repository on the progress line."""
        kind = (
            "skipped"
            if status["skip_reason"]
            else "exists"
            if status["exists"]
            else "missing"
        )
        self._counts[kind] += 1
        if not self._enabled:
            return

        parts = [
            f"Progress: {self._counts.total()}/{self.total}",
            self._colors.success(f"✓:{self._counts['exists']}"),
            self._colors.error(f"✗:{self._counts['missing']}"),
        ]
        if self._counts["skipped"]:
            parts.append(self._colors.muted(f"-:{self._counts['skipped']}"))
        line = " ".join(parts)
        clean_len = _visible_length(line)
        padding = max(self._last_render_len - clean_len, 0)
        self._stream.write("\r" + line + " " * padding)
        self._stream.flush()
        self._last_render_len = clean_len

    def finish(self) -> None:
        """Clear the progress line, which the results replace."""
        if not self._enabled:
            return
        self._stream.write("\r" + " " * self._last_render_len + "\r")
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
        help=TERMS_HELP,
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
    parser.add_argument(
        "--timeout",
        type=_positive_int_arg,
        default=DEFAULT_STATUS_TIMEOUT,
        metavar="SECONDS",
        help=(
            "give up on a repository that takes longer "
            f"(default: {DEFAULT_STATUS_TIMEOUT})"
        ),
    )


def map_in_threads(
    function: t.Callable[[ConfigDict], ResultT],
    repos: collections.abc.Sequence[ConfigDict],
    *,
    limit: int,
    timeout: float,
    on_result: t.Callable[[ResultT], None],
    on_failure: t.Callable[[ConfigDict, Exception], ResultT],
) -> list[ResultT]:
    """Call *function* on up to *limit* repositories at once.

    Each check waits for git, so threads are enough. *on_result* gets the results
    as they come, for a progress line. Ctrl-C does not wait for running checks.

    *on_failure* supplies the result of a check that raised, or that took more than
    *timeout* seconds, with a `TimeoutError`. One repository that can't be read, or a
    hung filesystem or hook, must not cost the results of the others.

    Returns
    -------
    list[ResultT]
        One result per repository, in the order of *repos*.

    Examples
    --------
    >>> repos = [{"name": "flask"}, {"name": "hung"}, {"name": "django"}]
    >>> def check(repo):
    ...     time.sleep(5 if repo["name"] == "hung" else 0)
    ...     return repo["name"]
    >>> seen = []
    >>> map_in_threads(
    ...     check,
    ...     repos,
    ...     limit=2,
    ...     timeout=0.1,
    ...     on_result=seen.append,
    ...     on_failure=lambda repo, error: str(error),
    ... )
    ['flask', 'no answer within 0.1 seconds', 'django']
    >>> sorted(seen)
    ['django', 'flask', 'no answer within 0.1 seconds']
    """
    done: queue.SimpleQueue[tuple[int, ResultT]] = queue.SimpleQueue()

    def run(index: int) -> None:
        try:
            result = function(repos[index])
        except Exception as error:
            log.debug("check of %s failed", repos[index].get("name"), exc_info=True)
            result = on_failure(repos[index], error)
        done.put((index, result))

    waiting = collections.deque(range(len(repos)))
    threads: list[threading.Thread] = []
    deadlines: dict[int, float] = {}
    results: dict[int, ResultT] = {}
    left_running = True
    try:
        gave_up = False
        while waiting or deadlines:
            while waiting and len(deadlines) < limit:
                index = waiting.popleft()
                deadlines[index] = time.monotonic() + timeout
                threads.append(threading.Thread(target=run, args=(index,), daemon=True))
                threads[-1].start()
            first, deadline = next(iter(deadlines.items()))
            left = deadline - time.monotonic()
            try:
                # Python notices a signal between two waits, and may miss it as one
                # begins. So Ctrl-C must not depend on a single long one.
                index, result = done.get(timeout=min(max(0, left), 0.2))
            except queue.Empty:
                if left > 0.2:
                    continue
                late = TimeoutError(f"no answer within {timeout:g} seconds")
                index, result = first, on_failure(repos[first], late)
                gave_up = True
            if deadlines.pop(index, None) is not None:
                results[index] = result
                on_result(result)
        left_running = gave_up
    finally:
        # Ctrl-C, too, must not leave a `git fetch` that changes a repository later.
        if left_running:
            _stop_checks(threads)
    return [results[index] for index in range(len(repos))]


def _stop_checks(threads: collections.abc.Sequence[threading.Thread]) -> None:
    """Stop the git commands of the checks that are still running.

    A check whose command was killed may start the next one, which would go on
    after vcspull has ended. So this repeats until each check is over, or for a
    second: one that waits for a hung filesystem has no command to stop.
    """
    give_up_at = time.monotonic() + 1
    while running := [thread for thread in threads if thread.is_alive()]:
        stop_sessions()
        stop_descendants(os.getpid())
        running[0].join(timeout=0.05)
        if time.monotonic() > give_up_at:
            break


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
            errors="replace",
            check=True,
        )
    except (subprocess.CalledProcessError, FileNotFoundError):
        return None


def _is_empty_folder(path: pathlib.Path) -> bool:
    """Return whether *path* is a folder without content, as a failed clone leaves it.

    Examples
    --------
    >>> _is_empty_folder(tmp_path), _is_empty_folder(tmp_path / "missing")
    (True, False)
    """
    try:
        return path.is_dir() and not any(path.iterdir())
    except OSError:
        return False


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


def ref_label(position: PositionDict) -> str:
    """Return the short name of what a checkout is on.

    Examples
    --------
    >>> from libvcs.sync.base import WorkingCopyPosition
    >>> def label(*args):
    ...     return ref_label(dataclasses.asdict(WorkingCopyPosition(*args)))
    >>> label("1f0c9d2ab4", "main", "branch", True)
    'main'
    >>> label("1f0c9d2ab4", "1f0c9d2ab4", "commit", False)
    '1f0c9d2a'
    >>> label("42", "https://svn.example.org/trunk", "url", False)
    'r42'
    """
    if position["ref_kind"] == "commit":
        return position["revision"][:8]
    if position["ref_kind"] == "url":
        return f"r{position['revision']}"
    return position["ref_name"]


def is_elsewhere(status: StatusResult) -> bool:
    """Return whether the config asks for another branch, tag, or commit."""
    position, target = status["position"], status["target_position"]
    if position is None or target is None:
        return False
    if status["vcs"] == "svn":
        return status["drifted"] is True
    if target["follows"]:
        names = [(ref["ref_name"], ref["ref_kind"]) for ref in (position, target)]
        return names[0] != names[1]
    return position["revision"] != target["revision"] or (
        status["is_git"] and position["follows"]
    )


def count_commits(
    repo_path: pathlib.Path, target: str, ref: str = "HEAD"
) -> tuple[int, int] | None:
    """Return how many commits *ref* is ahead of and behind *target*, in git."""
    result = _run_git_command(
        repo_path, "rev-list", "--left-right", "--count", f"{target}...{ref}"
    )
    parts = result.stdout.split() if result is not None else []
    if len(parts) != 2 or not all(part.isdecimal() for part in parts):
        return None
    behind, ahead = map(int, parts)
    return ahead, behind


def describe_position(status: StatusResult) -> str:
    """Say where a checkout is, compared with what ``vcspull sync`` checks out."""
    position, target = status["position"], status["target_position"]
    if position is None:
        return "status unavailable" if not status["errors"] else ""
    if target is None:
        if status["vcs"] == "svn":
            return f"{ref_label(position)}; server not checked"
        return f"on {ref_label(position)}"
    if is_elsewhere(status):
        return f"on {ref_label(position)}; config wants {ref_label(target)}"
    if status["is_git"] and not status["configured_target"] and not target["follows"]:
        return f"not on a branch ({ref_label(position)})"
    ahead, behind = status["ahead"] or 0, status["behind"] or 0
    if ahead and behind:
        return f"diverged (ahead {ahead}, behind {behind})"
    if ahead:
        return f"ahead by {ahead}"
    if behind:
        return f"behind by {behind}"
    if status["drifted"]:
        return f"at {position['revision'][:8]}; newest is {target['revision'][:8]}"
    return "up to date"


def _missing_ref(target: SyncTarget | None, position: PositionDict) -> str:
    """Say which branch, tag, or commit a git checkout does not have.

    Examples
    --------
    >>> from libvcs.sync.base import SyncTarget
    >>> _missing_ref(SyncTarget(tag="v2.0"), {})
    "no tag 'v2.0' as of the last fetch"
    >>> _missing_ref(None, {"ref_name": "topic"})
    "no branch 'topic' on origin as of the last fetch"
    """
    if target is None:
        kind, name = "branch", position["ref_name"]
    else:
        kind, name = next(
            (kind, getattr(target, kind))
            for kind in ("branch", "tag", "commit", "rev")
            if getattr(target, kind) is not None
        )
    remote = (target.remote if target else None) or "origin"
    where = f" on {remote}" if kind == "branch" else ""
    kind = "revision" if kind == "rev" else kind
    return f"no {kind} {str(name)!r}{where} as of the last fetch"


def _new_status(repo: ConfigDict) -> StatusResult:
    """Return the status of a repository before anything was read."""
    repo_path = pathlib.Path(str(repo.get("path", "")))
    repo_name = repo.get("name", "unknown")
    workspace_root = repo.get("workspace_root", "")

    return {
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
        "remote_changes": [],
        "errors": [],
        "clean": None,
        "branch": None,
        "ahead": None,
        "behind": None,
        "skip_reason": repo.get("skip_reason"),
    }


def _failed_status(repo: ConfigDict, error: Exception) -> StatusResult:
    """Return the status of a repository that could not be checked."""
    status = _new_status(repo)
    status["exists"] = True
    step = "timeout" if isinstance(error, TimeoutError) else "status"
    status["errors"].append({"step": step, "message": hide_private(str(error))})
    return status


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
    status = _new_status(repo)
    if not _exists(repo_path) or _is_empty_folder(repo_path):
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
    target: SyncTarget | None = None
    try:
        target, policy = checkout_settings(repo.get("working_copy"))
        status["configured_target"] = target is not None
        status["policy"] = {
            "drift": policy.drift,
            "dirty": policy.dirty,
        }
        expected = repo.get("vcs")
        url = repo.get("url", repo.get("pip_url"))
        if expected is None and url:
            matches = match_vcs_url(str(url))
            expected = matches[0] if len(matches) == 1 else None
        if expected is not None and (msg := find_obstacle(repo_path, expected)):
            raise ValueError(msg)  # noqa: TRY301 - report configuration with unknown state
        if expected is None and url:
            reason = str(exc.CouldNotGuessVCSFromURL(str(url)))
            status["errors"].append({"step": step, "message": reason})
        elif policy.drift == "follow":
            status["remote_changes"] = [str(change) for change in remote_changes(repo)]
        project = create_sync_project(repo, vcs=vcs)
        step = "dirty"
        status["clean"] = not project.is_dirty()
        step = "position"
        position = project.get_position()
        status["position"] = t.cast("PositionDict", dataclasses.asdict(position))
        if detailed:
            status["branch"] = position.ref_name
        step = "target"
        if vcs == "svn" and (target is None or str(target.rev) == "HEAD"):
            return status  # only the server knows its newest revision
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
        message = str(error)
        position_read = status["position"]
        if (
            vcs == "git"
            and step == "target"
            and position_read is not None
            and isinstance(error, vcs_exc.CommandError)
        ):
            message = _missing_ref(target, position_read)
        elif "git rev-parse --verify HEAD\n" in message:
            message = "no commits yet"
        status["errors"].append({"step": step, "message": message})

    if unfinished := unfinished_git_command(repo_path):
        status["errors"].append({"step": "precondition", "message": unfinished})
    if vcs == "git" and status["target_position"] is not None:
        counts = count_commits(repo_path, status["target_position"]["revision"])
        if counts is not None:
            status["ahead"], status["behind"] = counts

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
    timeout: float = DEFAULT_STATUS_TIMEOUT,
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
    timeout : float
        Seconds that the check of one repository may take
    """
    # Load configs
    configs = load_scoped_configs(
        config_path,
        include_project=include_project,
        report=not (output_json or output_ndjson),
        terms=repo_patterns or (),
        groups=groups,
        narrow=functools.partial(
            narrow_repos, groups=groups, workspace_root=workspace_root
        ),
    )
    found_repos, unmatched = select_repos(
        configs, repo_patterns or (), groups=groups, workspace_root=workspace_root
    )
    explain_selection(
        configs,
        unmatched,
        Colors(get_color_mode(color), sys.stderr),
        groups=groups,
        workspace_root=workspace_root,
        config_path=config_path,
        include_project=include_project,
    )

    # Initialize output formatter and colors
    output_mode = get_output_mode(output_json, output_ndjson)
    formatter = OutputFormatter(output_mode)
    colors = Colors(get_color_mode(color))

    if not found_repos:
        formatter.emit_text(colors.warning("No repositories found."))
        formatter.finalize()
        return

    from ._output import OutputMode

    progress = StatusProgressPrinter(
        len(found_repos),
        colors,
        concurrent and formatter.mode == OutputMode.HUMAN and sys.stdout.isatty(),
    )
    start_time = time.perf_counter()
    status_results = map_in_threads(
        functools.partial(check_repo_status, detailed=detailed),
        found_repos,
        limit=(max_concurrent or DEFAULT_STATUS_CONCURRENCY) if concurrent else 1,
        timeout=timeout,
        on_result=progress.update,
        on_failure=_failed_status,
    )
    duration_ms = int((time.perf_counter() - start_time) * 1000) if concurrent else None
    progress.finish()

    # Process results
    summary = {
        "total": 0,
        "exists": 0,
        "missing": 0,
        "clean": 0,
        "dirty": 0,
        "skipped": 0,
    }

    names = collections.Counter(
        repo_label(status["name"], status.get("alias")) for status in status_results
    )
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
        name = repo_label(status["name"], status.get("alias"))
        if names[name] > 1 and not detailed:
            name += f" ({PrivatePath(status['path'])})"
        _format_status_line(name, status, formatter, colors, detailed)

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
    name: str,
    status: StatusResult,
    formatter: OutputFormatter,
    colors: Colors,
    detailed: bool,
) -> None:
    """Format a single repository status line for human output.

    Parameters
    ----------
    name : str
        What to call the repository
    status : dict
        Repository status information
    formatter : OutputFormatter
        Output formatter
    colors : Colors
        Color manager
    detailed : bool
        Whether to show detailed information
    """
    if status["skip_reason"]:
        symbol = colors.muted("-")
        left = " (its checkout is still here)" if status["exists"] else ""
        status_color = colors.muted(f"skipped here: {status['skip_reason']}{left}")
    elif not status["exists"]:
        symbol = colors.error("✗")
        message = "missing"
        status_color = colors.error(message)
    elif status["vcs"] is None:
        symbol = colors.warning("⚠")
        reasons = [error["message"] for error in status["errors"]]
        status_color = colors.warning(
            "; ".join(reasons) or "not a supported VCS checkout"
        )
    else:
        notes = [note for note in [describe_position(status)] if note]
        if status["clean"] is False:
            notes = ["dirty", *(note for note in notes if note != "up to date")]
        errors = [error["message"] for error in status["errors"]]
        notes.extend(errors)
        if status["remote_changes"]:
            notes.append(f"sync will {', '.join(status['remote_changes'])}")
        behind_only = bool(status["behind"]) and not status["ahead"]
        if (
            errors
            or status["clean"] is not True
            or (status["ahead"] and status["behind"] and not is_elsewhere(status))
        ):
            symbol, paint = "⚠", colors.warning
        elif (
            is_elsewhere(status)
            or behind_only
            or status["remote_changes"]
            or (status["vcs"] == "hg" and status["drifted"])
        ):
            symbol, paint = "~", colors.warning
        else:
            symbol, paint = "✓", colors.success
        policy = status["policy"]
        if symbol == "~" and policy is not None and policy["drift"] != "follow":
            symbol, paint = "✓", colors.success
            notes[-1] += f" (drift: {policy['drift']})"
        symbol = paint(symbol)
        status_color = paint("; ".join(notes))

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
