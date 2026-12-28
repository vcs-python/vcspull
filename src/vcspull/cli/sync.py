"""Synchronization functionality for vcspull."""

from __future__ import annotations

import argparse
import collections
import collections.abc
import contextlib
import copy
import dataclasses
import datetime as dt
import functools
import itertools
import logging
import os
import pathlib
import queue
import re
import shlex
import signal
import subprocess
import sys
import threading
import time
import traceback
import types
import typing as t

from libvcs import SyncResult, WorkingCopyPosition, exc as vcs_exc
from libvcs._internal.types import VCSLiteral
from libvcs.sync.git import GitSync

from vcspull import exc
from vcspull._internal import preview
from vcspull._internal.private_path import (
    PrivatePath,
    hide_private,
    mask_passwords,
    shell_path,
)
from vcspull._internal.sync import (
    RemoteChange,
    SyncExecution,
    checkout_settings,
    create_sync_project,
    fetch_shallow_target,
    find_inner_checkout,
    find_obstacle,
    foresee_inner_checkout,
    format_recovery_lines,
    ignored_folders,
    login_hint,
    read_position,
    release_restored,
    remote_changes,
    require_discard_authorization,
    settle_remotes,
    sync_result_data,
    tracking_new_branches,
    unfinished_git_command,
)
from vcspull._internal.sync_process import (
    CancelFlag,
    SyncInterrupted,
    SyncOutcome as _SyncOutcome,
    defer_sigint,
    run_sync_process,
    stop_session,
    tracked_session,
)
from vcspull._internal.worktree_sync import (
    WorktreeAction,
    WorktreeInterrupted,
    WorktreeSyncResult,
    left_commits_text,
    require_worktree_authorization,
    sync_all_worktrees,
    unreferenced_commits,
)
from vcspull.config import (
    GroupNames,
    check_entry_homes,
    expand_dir,
    load_scoped_configs,
    migrate_repo_entry,
    record_real_paths,
)
from vcspull.exc import CouldNotGuessVCSFromURL
from vcspull.log import (
    default_debug_log_path,
    has_content,
    setup_file_logger,
    teardown_file_logger,
)
from vcspull.types import ConfigDict
from vcspull.util import expand_user, write_stderr, write_stdout
from vcspull.validator import match_vcs_url

from ._colors import Colors, get_color_mode
from ._output import (
    JsonObject,
    JsonValue,
    OutputFormatter,
    OutputMode,
    PlanAction,
    PlanEntry,
    PlanRenderOptions,
    PlanResult,
    PlanSummary,
    get_output_mode,
    repo_label,
)
from ._progress import (
    PlainProgress,
    SyncStatusIndicator,
    build_indicator,
    strip_colors,
)
from ._workspaces import (
    TERMS_HELP,
    add_group_argument,
    drop_skipped,
    explain_selection,
    is_path_term,
    narrow_repos,
    select_repos,
)
from .status import (
    DEFAULT_STATUS_TIMEOUT,
    PositionDict,
    StatusResult,
    _exists,
    check_repo_status,
    count_commits,
    describe_position,
    is_elsewhere,
    map_in_threads,
    ref_label,
)
from .worktree import _emit_worktree_entry, plan_worktrees, repo_fields

log = logging.getLogger(__name__)

ProgressCallback = collections.abc.Callable[[str, dt.datetime], None]


PLAN_SYMBOLS: dict[PlanAction, str] = {
    PlanAction.CLONE: "+",
    PlanAction.UPDATE: "~",
    PlanAction.UNCHANGED: "✓",
    PlanAction.BLOCKED: "⚠",
    PlanAction.ERROR: "✗",
}

PLAN_ORDER: dict[PlanAction, int] = {
    PlanAction.ERROR: 0,
    PlanAction.BLOCKED: 1,
    PlanAction.CLONE: 2,
    PlanAction.UPDATE: 3,
    PlanAction.UNCHANGED: 4,
}

PLAN_TIP_MESSAGE = (
    "Tip: run without --dry-run to apply. Use --show-unchanged to include ✓ rows."
)
PLAN_TIP_MESSAGE_FILTERED = "Tip: run without --dry-run to apply."
PLAN_FETCH_MESSAGE = (
    "Compared with the last fetch. Use --fetch to ask the remotes first."
)

DEFAULT_PLAN_CONCURRENCY = max(1, min(32, (os.cpu_count() or 4) * 2))
ANSI_ESCAPE_RE = re.compile(r"\x1b\[[0-9;]*m")


@dataclasses.dataclass
class SyncPlanConfig:
    """Configuration options for building sync plans.

    Attributes
    ----------
    fetch : bool
        Run ``git fetch --prune`` before reading status (``--fetch``), so
        ahead/behind counts reflect current remote refs. Ignored when
        ``offline`` is set.
    offline : bool
        Plan without touching the network (``--offline``). Repositories whose
        remote state cannot be compared are planned as updates.
    timeout : int
        Seconds that asking the server of a repository may take (``--timeout``).
    read_timeout : int
        Seconds that reading a checkout may take (``--timeout``).
    jobs : int
        Repositories whose servers are asked at once (``--jobs``).
    """

    fetch: bool
    offline: bool
    timeout: int = 10
    read_timeout: int = DEFAULT_STATUS_TIMEOUT
    jobs: int = DEFAULT_PLAN_CONCURRENCY


def _visible_length(text: str) -> int:
    """Return the printable length of string stripped of ANSI codes."""
    return len(ANSI_ESCAPE_RE.sub("", text))


class PlanProgressPrinter:
    """Render incremental plan progress for human-readable dry runs."""

    def __init__(self, total: int, colors: Colors, enabled: bool) -> None:
        self.total = total
        self._colors = colors
        self._enabled = enabled and total > 0
        self._stream = sys.stdout
        self._last_render_len = 0

    def update(self, summary: PlanSummary, processed: int) -> None:
        """Update the progress line with the latest summary counts."""
        if not self._enabled:
            return

        line = " ".join(
            (
                f"Progress: {processed}/{self.total}",
                self._colors.success(f"+:{summary.clone}"),
                self._colors.warning(f"~:{summary.update}"),
                self._colors.muted(f"✓:{summary.unchanged}"),
                self._colors.warning(f"⚠:{summary.blocked}"),
                self._colors.error(f"✗:{summary.errors}"),
            ),
        )
        clean_len = _visible_length(line)
        padding = max(self._last_render_len - clean_len, 0)
        self._stream.write("\r" + line + " " * padding)
        self._stream.flush()
        self._last_render_len = clean_len

    def finish(self) -> None:
        """Clear the progress line, which the plan replaces."""
        if not self._enabled:
            return
        self._stream.write("\r" + " " * self._last_render_len + "\r")
        self._stream.flush()


def _extract_repo_url(repo: ConfigDict) -> str | None:
    """Extract the primary repository URL from a config dictionary."""
    url = repo.get("url")
    if isinstance(url, str):
        return url
    pip_url = repo.get("pip_url")
    if isinstance(pip_url, str):
        return pip_url
    return None


def _get_repo_path(repo: ConfigDict) -> pathlib.Path:
    """Return the resolved filesystem path for a repository entry."""
    raw_path = repo.get("path")
    if raw_path is None:
        return pathlib.Path.cwd()
    return expand_user(pathlib.Path(str(raw_path)))


def clamp(n: int, _min: int, _max: int) -> int:
    """Clamp a number between a min and max value."""
    return max(_min, min(n, _max))


EXIT_ON_ERROR_MSG = "Exiting via error (--exit-on-error passed)"


def _exit_on_error(parser: argparse.ArgumentParser | None) -> t.NoReturn:
    """Exit with status 1, because ``--exit-on-error`` was passed."""
    if parser is not None:
        parser.exit(status=1, message=f"{EXIT_ON_ERROR_MSG}\n")
    raise SystemExit(EXIT_ON_ERROR_MSG)


#: Default wall-clock deadline for each repository in ``vcspull sync``.
#:
#: Kept aggressive on purpose -- a healthy fetch/pull against a warm remote is
#: almost always under 10 seconds. Anything over that is "suspect" and should
#: surface as an actionable timeout rather than a silent hang. Callers can
#: override via ``--timeout`` or the ``VCSPULL_SYNC_TIMEOUT_SECONDS`` env var.
_DEFAULT_REPO_TIMEOUT_SECONDS = 10


def _get_no_prompt_env() -> dict[str, str]:
    """Return an environment dict that prevents git from prompting on stdin.

    Built fresh per call rather than cached at module scope: a cache
    snapshots ``os.environ`` at first access, which means
    ``monkeypatch.setenv`` calls in tests after that point never reach
    the subprocess. A dict copy on every fetch is cheap.
    """
    return {**os.environ, "GIT_TERMINAL_PROMPT": "0"}


def _maybe_fetch(
    repo_path: pathlib.Path,
    *,
    config: SyncPlanConfig,
) -> tuple[bool, str | None]:
    """Optionally fetch remote refs to provide accurate status."""
    if config.offline or not config.fetch:
        return True, None
    if not _exists(repo_path / ".git"):
        return True, None

    try:
        # sync, too, asks every remote.
        command = ["git", "fetch", "--all", "--prune"]
        result = _ask_server(command, repo_path, config=config)
    except (OSError, subprocess.TimeoutExpired) as error:
        return False, _command_error(error)
    if result.returncode != 0:
        return False, _command_error(result)
    return True, None


def _ask_server(
    command: list[str], repo_path: pathlib.Path, *, config: SyncPlanConfig
) -> subprocess.CompletedProcess[str]:
    """Run a command that may wait for a server, and leave nothing running.

    It gets a session of its own, and so no terminal: SSH would ask there for a
    passphrase that nobody sees, or whether to trust a server. Now it fails instead.
    """
    with (
        subprocess.Popen(
            command,
            cwd=repo_path,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            errors="replace",
            env={**_get_no_prompt_env(), "HGPLAIN": "1"},
            start_new_session=True,
        ) as process,
        tracked_session(process),
    ):
        try:
            out, err = process.communicate(timeout=config.timeout)
        except subprocess.TimeoutExpired:
            stop_session(process)
            raise
    return subprocess.CompletedProcess(command, process.returncode, out, err)


def _command_error(
    outcome: OSError | subprocess.TimeoutExpired | subprocess.CompletedProcess[str],
) -> str:
    """Say in one message why a command that asks a server failed.

    >>> _command_error(subprocess.TimeoutExpired(["git", "fetch", "--prune"], 10))
    'git fetch timed out after 10s'
    >>> _command_error(FileNotFoundError(2, "No such file or directory", "git"))
    'git executable not found'
    """
    if isinstance(outcome, subprocess.TimeoutExpired):
        return f"{' '.join(outcome.cmd[:2])} timed out after {outcome.timeout}s"
    if isinstance(outcome, FileNotFoundError):
        return f"{outcome.filename} executable not found"
    if isinstance(outcome, OSError):
        return str(outcome)
    message = outcome.stderr.strip() or outcome.stdout.strip()
    command = " ".join(outcome.args[:2])
    return message or f"{command} failed with exit code {outcome.returncode}"


def _count_changesets(
    repo: ConfigDict, status: StatusResult, *, config: SyncPlanConfig
) -> tuple[int, int]:
    """Return how many changesets a Mercurial checkout and its server lack.

    Raises
    ------
    ValueError
        If the server does not answer.
    """
    position = status["position"]
    options = repo.get("hg") or {}
    flags = ["--quiet", "--template", "{node}\n"]
    if position is not None and position["ref_kind"] == "branch":
        flags += ["--branch", position["ref_name"]]
    if ssh := options.get("ssh"):
        flags += ["--ssh", ssh]
    if remote_cmd := options.get("remote_cmd"):
        flags += ["--remotecmd", remote_cmd]
    if options.get("tls_verify") is False:
        flags.append("--insecure")
    url = settle_remotes(repo)["default"].fetch_url
    counts = []
    for direction in ("incoming", "outgoing"):
        command = ["hg", direction, *flags, "--", url]
        try:
            result = _ask_server(command, _get_repo_path(repo), config=config)
        except (OSError, subprocess.TimeoutExpired) as error:
            raise ValueError(_command_error(error)) from error
        if result.returncode not in {0, 1}:
            raise ValueError(_command_error(result))
        counts.append(len(result.stdout.split()))
    return counts[0], counts[1]


def _compare_with_server(
    repo: ConfigDict,
    status: StatusResult,
    action: PlanAction,
    detail: str | None,
    *,
    config: SyncPlanConfig,
) -> tuple[PlanAction, str | None]:
    """Plan for what ``sync`` will pull into a Mercurial checkout."""
    target = status["target_position"]
    if target is None or not target["follows"] or action is PlanAction.BLOCKED:
        return action, detail
    try:
        incoming, outgoing = _count_changesets(repo, status, config=config)
    except ValueError as error:
        return PlanAction.ERROR, str(error)
    if incoming and outgoing:
        return PlanAction.BLOCKED, f"diverged (ahead {outgoing}, behind {incoming})"
    if incoming:
        return PlanAction.UPDATE, f"behind by {incoming}"
    if outgoing and action is PlanAction.UNCHANGED:
        return action, f"ahead by {outgoing} (not pushed)"
    return action, detail


def _determine_plan_action(
    status: StatusResult,
    *,
    config: SyncPlanConfig,
) -> tuple[PlanAction, str | None]:
    """Decide which plan action applies to a repository."""
    if not status["exists"]:
        return PlanAction.CLONE, "missing"
    if status["vcs"] is None:
        return PlanAction.BLOCKED, "folder is not empty and not a checkout"

    position, target = status["position"], status["target_position"]
    policy = status["policy"] or {"drift": "follow", "dirty": "abort"}
    follow = policy["drift"] == "follow"
    if errors := status["errors"]:
        message = errors[0]["message"]
        fetches = follow and not config.fetch and status["vcs"] != "svn"
        if errors[0]["step"] == "target" and status["configured_target"] and fetches:
            return PlanAction.UPDATE, f"{message}; sync fetches first"
        return PlanAction.ERROR, message

    if not follow:
        detail = f"{describe_position(status)} (drift: {policy['drift']})"
        return PlanAction.UNCHANGED, detail

    if status["clean"] is False:
        if policy["dirty"] == "abort":
            return PlanAction.BLOCKED, "working tree has local changes"
        detail = (
            "preserve local changes during update"
            if policy["dirty"] == "preserve"
            else "discard local changes during update (requires --yes)"
        )
        return PlanAction.UPDATE, detail

    if position is not None and status["vcs"] == "svn" and target is None:
        return PlanAction.UPDATE, describe_position(status)
    if position is None or target is None:
        return PlanAction.ERROR, "status unavailable"
    if is_elsewhere(status):
        return PlanAction.UPDATE, f"{ref_label(position)} → {ref_label(target)}"
    detail = describe_position(status)
    if status["is_git"]:
        ahead, behind = status["ahead"], status["behind"]
        if ahead and behind and target["follows"]:
            return PlanAction.BLOCKED, detail
        if behind:
            return PlanAction.UPDATE, detail
        if ahead:
            detail += " (not pushed)"
    elif status["drifted"]:
        return PlanAction.UPDATE, detail
    return PlanAction.UNCHANGED, detail


def _planned_remote_changes(repo: ConfigDict) -> list[RemoteChange]:
    """Return the remote URLs that the drift policy lets ``sync`` write."""
    try:
        _, policy = checkout_settings(repo.get("working_copy"))
        return remote_changes(repo) if policy.drift == "follow" else []
    except (
        OSError,
        ValueError,
        TypeError,
        NotImplementedError,
        vcs_exc.LibVCSException,
    ):
        return []  # check_repo_status reports the same failure


def _add_remote_changes(
    status: StatusResult,
    action: PlanAction,
    detail: str | None,
    changes: list[RemoteChange],
) -> tuple[PlanAction, str | None]:
    """Plan an update for *changes* where ``sync`` gets as far as writing them.

    ``sync`` writes remotes after it reads the checkout and rejects local
    changes, and before it fetches and compares the target.
    """
    failed = {error["step"] for error in status["errors"]} - {"target"}
    if failed or (action is PlanAction.BLOCKED and status["clean"] is False):
        return action, detail
    notes = [str(change) for change in changes]
    if action is PlanAction.ERROR:
        notes.append("target unknown until fetched")
    elif action is not PlanAction.UNCHANGED and detail:
        notes.append(detail)
    return PlanAction.UPDATE, "; ".join(notes)


def _update_summary(summary: PlanSummary, action: PlanAction) -> None:
    """Update summary counters for the given plan action."""
    if action is PlanAction.CLONE:
        summary.clone += 1
    elif action is PlanAction.UPDATE:
        summary.update += 1
    elif action is PlanAction.UNCHANGED:
        summary.unchanged += 1
    elif action is PlanAction.BLOCKED:
        summary.blocked += 1
    elif action is PlanAction.ERROR:
        summary.errors += 1


def _check_switch(
    repo_path: pathlib.Path, status: StatusResult, detail: str | None
) -> tuple[PlanAction, str | None]:
    """Add what a switch to another branch or tag of a git checkout runs into."""
    position, target = status["position"], status["target_position"]
    if position is None or target is None or not is_elsewhere(status):
        return PlanAction.UPDATE, detail
    if target["follows"]:
        branch = target["ref_name"]
        counts = count_commits(repo_path, target["revision"], f"refs/heads/{branch}")
        if counts and all(counts):
            ahead, behind = counts
            text = f"{branch} has diverged (ahead {ahead}, behind {behind})"
            return PlanAction.BLOCKED, text
    if not position["follows"] and (left := unreferenced_commits(repo_path)):
        detail = f"{detail}; {left_commits_text(left)}"
    return PlanAction.UPDATE, detail


def _refusal(repo_path: pathlib.Path, status: StatusResult) -> str | None:
    """Say why sync won't touch a checkout, wherever the config wants it."""
    if unfinished := unfinished_git_command(repo_path):
        return unfinished
    policy = status["policy"]
    discards = policy is not None and policy["dirty"] == "discard"
    discards = discards and status["clean"] is False
    if inner := foresee_inner_checkout(repo_path, discards=discards):
        return f"has another checkout inside: {inner.relative_to(repo_path)}"
    return None


def _failed_plan_entry(repo: ConfigDict, error: Exception) -> PlanEntry:
    """Construct a plan entry for a repository that could not be read."""
    detail = hide_private(str(error))
    return PlanEntry(
        name=str(repo.get("name", "unknown")),
        alias=repo.get("alias"),
        path=str(PrivatePath(_get_repo_path(repo))),
        workspace_root=str(repo.get("workspace_root", "")),
        action=PlanAction.ERROR,
        detail=detail,
        url=_extract_repo_url(repo),
        error=detail,
    )


def _build_plan_entry(
    repo: ConfigDict,
    *,
    config: SyncPlanConfig,
) -> PlanEntry:
    """Construct a plan entry for a repository configuration."""
    url = str(repo.get("url") or repo.get("pip_url") or "")
    if not repo.get("vcs") and guess_vcs(url) is None:
        return _failed_plan_entry(repo, CouldNotGuessVCSFromURL(url))
    repo_path = _get_repo_path(repo)
    workspace_root = str(repo.get("workspace_root", ""))

    changes = _planned_remote_changes(repo)
    fetch_ok = True
    fetch_error: str | None = None
    # A URL that sync replaces may be dead, and its refs say nothing of the new one.
    replaced = any(change.old and not change.push for change in changes)
    if _exists(repo_path / ".git") and not replaced:
        fetch_ok, fetch_error = _maybe_fetch(repo_path, config=config)

    status = check_repo_status(repo, detailed=True)

    action: PlanAction
    detail: str | None
    policy = status["policy"]
    if not fetch_ok and (policy is None or policy["drift"] == "follow"):
        action = PlanAction.ERROR
        detail = fetch_error or "failed to refresh remotes"
    else:
        action, detail = _determine_plan_action(status, config=config)
        if status["vcs"] is None and _exists(repo_path):
            if obstacle := find_obstacle(repo_path, str(repo.get("vcs", "git"))):
                action, detail = PlanAction.BLOCKED, obstacle
            else:
                action, detail = PlanAction.CLONE, "empty folder"
        if status["vcs"] == "hg" and config.fetch:
            action, detail = _compare_with_server(
                repo, status, action, detail, config=config
            )
        if action is PlanAction.UPDATE and status["is_git"]:
            action, detail = _check_switch(repo_path, status, detail)
        if changes:
            action, detail = _add_remote_changes(status, action, detail, changes)
        if status["vcs"] is not None and (reason := _refusal(repo_path, status)):
            action, detail = PlanAction.BLOCKED, reason

    position = status.get("position")
    target_position = status.get("target_position")
    return PlanEntry(
        name=str(repo.get("name", "unknown")),
        alias=repo.get("alias"),
        path=str(PrivatePath(repo_path)),
        workspace_root=workspace_root,
        action=action,
        detail=detail,
        url=_extract_repo_url(repo),
        branch=status.get("branch"),
        remote_branch=None,
        current_rev=position["revision"] if position is not None else None,
        target_rev=target_position["revision"] if target_position is not None else None,
        ahead=status.get("ahead"),
        behind=status.get("behind"),
        dirty=status.get("clean") is False if status.get("clean") is not None else None,
        error=fetch_error if not fetch_ok else None,
    )


def _build_plan_result(
    repos: list[ConfigDict],
    *,
    config: SyncPlanConfig,
    progress: PlanProgressPrinter,
) -> PlanResult:
    """Build a plan while updating progress output."""
    summary = PlanSummary()
    processed = itertools.count(1)

    def count(entry: PlanEntry) -> None:
        _update_summary(summary, entry.action)
        progress.update(summary, next(processed))

    asks_servers = config.fetch and not config.offline
    timeout = config.read_timeout + (config.timeout if asks_servers else 0)
    entries = map_in_threads(
        functools.partial(_build_plan_entry, config=config),
        repos,
        limit=config.jobs if asks_servers else DEFAULT_PLAN_CONCURRENCY,
        timeout=timeout,
        on_result=count,
        on_failure=_failed_plan_entry,
    )
    return PlanResult(entries=entries, summary=summary)


def _filter_entries_for_display(
    entries: list[PlanEntry],
    *,
    show_unchanged: bool,
) -> list[PlanEntry]:
    """Filter entries based on whether unchanged repos should be rendered."""
    if show_unchanged:
        return list(entries)
    return [entry for entry in entries if entry.action is not PlanAction.UNCHANGED]


def _format_detail_text(
    entry: PlanEntry,
    *,
    colors: Colors,
    include_extras: bool,
) -> str:
    """Generate the detail text for a plan entry."""
    detail = entry.detail or ""
    extra_bits: list[str] = []

    if include_extras:
        if entry.action is PlanAction.CLONE and entry.url:
            extra_bits.append(mask_passwords(entry.url))
        if entry.action is PlanAction.BLOCKED and entry.error:
            extra_bits.append(entry.error)

    if extra_bits:
        detail = f"{detail} {'; '.join(extra_bits)}".strip()

    color_map: dict[PlanAction, t.Callable[[str], str]] = {
        PlanAction.CLONE: colors.success,
        PlanAction.UPDATE: colors.warning,
        PlanAction.UNCHANGED: colors.muted,
        PlanAction.BLOCKED: colors.warning,
        PlanAction.ERROR: colors.error,
    }

    formatter = color_map.get(entry.action, colors.info)
    return formatter(detail) if detail else ""


def _render_plan(
    formatter: OutputFormatter,
    colors: Colors,
    plan: PlanResult,
    render_options: PlanRenderOptions,
    *,
    dry_run: bool,
    total_repos: int,
) -> None:
    """Render the plan in human-readable format."""
    summary = plan.summary
    summary_line = (
        f"Plan: "
        f"{colors.success(str(summary.clone))} to clone (+), "
        f"{colors.warning(str(summary.update))} to update (~), "
        f"{colors.muted(str(summary.unchanged))} unchanged (✓), "
        f"{colors.warning(str(summary.blocked))} blocked (⚠), "
        f"{colors.error(str(summary.errors))} errors (✗)"
    )
    if summary.skipped:
        summary_line += f", {colors.muted(str(summary.skipped))} skipped (-)"
    formatter.emit_text(summary_line)

    if total_repos == 0 and summary.skipped:
        return
    if total_repos == 0:
        formatter.emit_text(colors.warning("No repositories matched the criteria."))
        return

    if render_options.summary_only:
        return

    tip = (
        PLAN_TIP_MESSAGE_FILTERED
        if render_options.has_explicit_patterns or render_options.show_unchanged
        else PLAN_TIP_MESSAGE
    )
    if not render_options.fetched and any(
        entry.action is not PlanAction.CLONE for entry in plan.entries
    ):
        tip += f"\n{PLAN_FETCH_MESSAGE}"

    display_entries = _filter_entries_for_display(
        sorted(
            plan.entries,
            key=lambda entry: (
                PLAN_ORDER.get(entry.action, 99),
                entry.workspace_root or "",
                entry.name.lower(),
            ),
        ),
        show_unchanged=render_options.show_unchanged
        or render_options.has_explicit_patterns,
    )

    if not display_entries:
        formatter.emit_text(colors.muted("All repositories are up to date."))
        if dry_run:
            formatter.emit_text(colors.muted(tip))
        return

    formatter.emit_text("")

    grouped: dict[str, list[PlanEntry]] = {}
    for entry in display_entries:
        key = entry.workspace_root or "(no workspace)"
        grouped.setdefault(key, []).append(entry)

    for idx, (workspace, group_entries) in enumerate(grouped.items()):
        if idx > 0:
            formatter.emit_text("")
        formatter.emit_text(colors.highlight(workspace))
        name_width = max(
            len(repo_label(entry.name, entry.alias)) for entry in group_entries
        )

        for entry in group_entries:
            symbol = PLAN_SYMBOLS.get(entry.action, "?")
            color_map: dict[PlanAction, t.Callable[[str], str]] = {
                PlanAction.CLONE: colors.success,
                PlanAction.UPDATE: colors.warning,
                PlanAction.UNCHANGED: colors.muted,
                PlanAction.BLOCKED: colors.warning,
                PlanAction.ERROR: colors.error,
            }
            symbol_text = color_map.get(entry.action, colors.info)(symbol)

            display_path = entry.path
            if render_options.relative_paths and entry.workspace_root:
                workspace_path = expand_user(pathlib.Path(entry.workspace_root))
                try:
                    rel_path = expand_user(pathlib.Path(entry.path)).relative_to(
                        workspace_path
                    )
                    display_path = str(rel_path)
                except ValueError:
                    display_path = entry.path
            else:
                # Contract home directory for privacy/brevity in human output
                display_path = str(PrivatePath(display_path))

            detail_text = _format_detail_text(
                entry,
                colors=colors,
                include_extras=render_options.verbosity > 0 or render_options.long,
            )

            label = repo_label(entry.name, entry.alias).ljust(name_width)
            line = f"  {symbol_text} {colors.info(label)}  {colors.muted(display_path)}"
            if detail_text:
                line = f"{line}  {detail_text}"
            formatter.emit_text(line.rstrip())

            if render_options.long or render_options.verbosity > 1:
                extra_lines: list[str] = []
                if entry.url:
                    extra_lines.append(f"url: {mask_passwords(entry.url)}")
                if entry.ahead is not None or entry.behind is not None:
                    extra_lines.append(
                        f"ahead/behind: {entry.ahead or 0}/{entry.behind or 0}",
                    )
                if entry.error:
                    extra_lines.append(f"error: {entry.error}")
                for msg in extra_lines:
                    formatter.emit_text(f"    {colors.muted(msg)}")

    login_hints = {
        login_hint(entry.detail or "")
        for entry in display_entries
        if entry.action is PlanAction.ERROR
    }
    for hint in sorted(filter(None, login_hints)):
        formatter.emit_text(f"{colors.info('→')} {hint}")

    if dry_run:
        formatter.emit_text(colors.muted(tip))


def _emit_plan_output(
    formatter: OutputFormatter,
    colors: Colors,
    plan: PlanResult,
    render_options: PlanRenderOptions,
    *,
    dry_run: bool,
    total_repos: int,
) -> None:
    """Emit plan output for the requested format."""
    if formatter.mode == OutputMode.HUMAN:
        _render_plan(
            formatter=formatter,
            colors=colors,
            plan=plan,
            render_options=render_options,
            dry_run=dry_run,
            total_repos=total_repos,
        )
        return

    display_entries = _filter_entries_for_display(
        plan.entries,
        show_unchanged=render_options.show_unchanged
        or render_options.has_explicit_patterns,
    )

    for entry in display_entries:
        formatter.emit(entry)
    formatter.emit(plan.summary)


def create_sync_subparser(parser: argparse.ArgumentParser) -> argparse.ArgumentParser:
    """Create ``vcspull sync`` argument subparser."""
    try:
        import shtab
    except ImportError:
        config_action: str | type[argparse.Action] = "store"
    else:

        class _ConfigFileAction(argparse._StoreAction):
            """Store the path and expose shtab's filename completion metadata."""

            complete = shtab.FILE

        config_action = _ConfigFileAction

    parser.add_argument(
        "-f",
        "--file",
        dest="config",
        action=config_action,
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
        "--dry-run",
        "-n",
        action="store_true",
        help="preview what would be synced without making changes",
    )
    parser.add_argument(
        "--yes",
        "-y",
        action="store_true",
        help="authorize configured dirty: discard policies",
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
        "--exit-on-error",
        "-x",
        action="store_true",
        dest="exit_on_error",
        help="exit immediately encountering error (when syncing multiple repos)",
    )
    parser.add_argument(
        "--show-unchanged",
        action="store_true",
        help="with --dry-run: include repositories that are already up to date",
    )
    parser.add_argument(
        "--summary-only",
        action="store_true",
        dest="summary_only",
        help="with --dry-run: print only the plan summary line",
    )
    parser.add_argument(
        "--long",
        action="store_true",
        dest="long_view",
        help="with --dry-run: show extended details for each repository",
    )
    parser.add_argument(
        "--relative-paths",
        action="store_true",
        dest="relative_paths",
        help="with --dry-run: show paths relative to the workspace root",
    )
    parser.add_argument(
        "--fetch",
        action="store_true",
        help="with --dry-run: ask the remotes before planning (sync always does)",
    )
    parser.add_argument(
        "--offline",
        action="store_true",
        help="with --dry-run: stay off the network (overrides --fetch)",
    )
    parser.add_argument(
        "-v",
        "--verbose",
        action="count",
        dest="verbosity",
        default=0,
        help=(
            "increase verbosity. -v opens libvcs INFO ('Updating to ...'); "
            "-vv opens libvcs DEBUG (full per-repo trace) plus extra "
            "dry-run plan detail. Default keeps libvcs at WARNING+."
        ),
    )
    parser.add_argument(
        "--all",
        "-a",
        action="store_true",
        dest="sync_all",
        help="sync all configured repositories, or all in the given --group",
    )
    parser.add_argument(
        "--include-worktrees",
        action="store_true",
        dest="include_worktrees",
        help="also sync configured worktrees for each repository",
    )
    parser.add_argument(
        "--timeout",
        dest="timeout",
        type=_positive_int_arg,
        default=None,
        metavar="SECONDS",
        help=(
            "per-repository wall-clock deadline in seconds "
            f"(default: {_DEFAULT_REPO_TIMEOUT_SECONDS}; env: "
            "VCSPULL_SYNC_TIMEOUT_SECONDS). Repos that exceed the deadline "
            "are skipped and the rest of the batch continues."
        ),
    )
    parser.add_argument(
        "--panel-lines",
        dest="panel_lines",
        type=_panel_lines_arg,
        default=None,
        metavar="N",
        help=(
            "live-trail panel height for sequential sync output above the "
            "spinner (default: 3; 0 streams plain lines in --jobs 1 and hides "
            "per-row snippets in parallel runs; -1 unbounded; env: "
            "VCSPULL_PROGRESS_LINES)"
        ),
    )
    parser.add_argument(
        "-j",
        "--jobs",
        dest="jobs",
        type=_positive_int_arg,
        default=None,
        metavar="N",
        help=(
            "number of repositories to synchronize concurrently "
            f"(default: {_DEFAULT_SYNC_JOBS}; env: VCSPULL_JOBS; "
            "pass -j 1 for sequential sync)"
        ),
    )
    parser.add_argument(
        "--log-file",
        dest="log_file",
        metavar="PATH",
        default=None,
        help=(
            "write a debug log to PATH (default: $TMPDIR/vcspull/debug-<ts>-"
            "<pid>.log; $TMPDIR/vcspull-test/... under pytest). The path is "
            "only printed to the terminal when a sync fails or times out, "
            "matching npm/pnpm/yarn."
        ),
    )
    parser.add_argument(
        "--no-log-file",
        dest="no_log_file",
        action="store_true",
        help="disable the debug log file entirely",
    )

    return parser


@dataclasses.dataclass
class _TimedOutRepo:
    """Metadata about a repository that exceeded its per-repo timeout."""

    name: str
    path: str
    workspace_root: str
    duration: float


def _positive_int_arg(value: str) -> int:
    """Validate CLI integer flags accept only positive integers.

    Examples
    --------
    >>> _positive_int_arg("60")
    60
    >>> _positive_int_arg("0")
    Traceback (most recent call last):
    ...
    argparse.ArgumentTypeError: must be a positive integer (got 0)
    >>> _positive_int_arg("-5")
    Traceback (most recent call last):
    ...
    argparse.ArgumentTypeError: must be a positive integer (got -5)
    >>> _positive_int_arg("abc")
    Traceback (most recent call last):
    ...
    argparse.ArgumentTypeError: must be an integer (got 'abc')
    """
    try:
        parsed = int(value)
    except ValueError:
        msg = f"must be an integer (got {value!r})"
        raise argparse.ArgumentTypeError(msg) from None
    if parsed <= 0:
        msg = f"must be a positive integer (got {parsed})"
        raise argparse.ArgumentTypeError(msg)
    return parsed


def _resolve_repo_timeout(cli_timeout: int | None) -> int:
    """Resolve the repo timeout from CLI flag / env var / built-in default.

    Programmatic callers passing non-positive values still fall back to
    the env/default ladder; the CLI surface enforces positive-int
    semantics via :func:`_positive_int_arg` at parse time.

    Examples
    --------
    >>> import os
    >>> _ = os.environ.pop("VCSPULL_SYNC_TIMEOUT_SECONDS", None)
    >>> _resolve_repo_timeout(None)
    10
    >>> _resolve_repo_timeout(60)
    60
    >>> _resolve_repo_timeout(0)
    10
    >>> _resolve_repo_timeout(-5)
    10
    """
    if cli_timeout is not None and cli_timeout > 0:
        return cli_timeout
    env_value = os.environ.get("VCSPULL_SYNC_TIMEOUT_SECONDS")
    if env_value:
        try:
            parsed = int(env_value)
        except ValueError:
            log.warning(
                "Ignoring non-integer VCSPULL_SYNC_TIMEOUT_SECONDS=%s",
                env_value,
            )
        else:
            if parsed > 0:
                return parsed
    return _DEFAULT_REPO_TIMEOUT_SECONDS


#: Mirrors the default in ``vcspull.cli._progress`` -- duplicated here so
#: the ``--help`` text can interpolate the real number without importing
#: the private ``_DEFAULT_OUTPUT_LINES`` symbol.
_DEFAULT_PANEL_LINES = 3


def _panel_lines_arg(value: str) -> int:
    """Validate ``--panel-lines`` accepts ``-1``, ``0``, or any positive int.

    The flag uses ``-1`` as the "unbounded panel" sentinel and ``0`` as
    the "hide panel" sentinel. Any other negative value (``-2``, ``-7``,
    …) is meaningless; ``argparse`` would silently coerce them to
    "unbounded" via :func:`_resolve_panel_lines`'s permissive branch,
    which masks user typos. Reject at parse time with a typer-style
    ``ArgumentTypeError`` instead.

    Examples
    --------
    >>> _panel_lines_arg("0")
    0
    >>> _panel_lines_arg("-1")
    -1
    >>> _panel_lines_arg("5")
    5
    >>> _panel_lines_arg("-2")
    Traceback (most recent call last):
    ...
    argparse.ArgumentTypeError: --panel-lines must be -1, 0, or positive (got -2)
    >>> _panel_lines_arg("abc")
    Traceback (most recent call last):
    ...
    argparse.ArgumentTypeError: --panel-lines must be an integer (got 'abc')
    """
    try:
        parsed = int(value)
    except ValueError:
        msg = f"--panel-lines must be an integer (got {value!r})"
        raise argparse.ArgumentTypeError(msg) from None
    if parsed < -1:
        msg = f"--panel-lines must be -1, 0, or positive (got {parsed})"
        raise argparse.ArgumentTypeError(msg)
    return parsed


def _resolve_panel_lines(cli_value: int | None) -> int:
    """Resolve the live-trail panel height: CLI flag > env > default.

    The flag accepts ``0`` (hide panel) and ``-1`` (unbounded), so we can't
    short-circuit on ``> 0`` like :func:`_resolve_repo_timeout`. We do
    accept any integer the user passes via the CLI; only the env var
    override is validated, with a warning on garbage values.

    Examples
    --------
    >>> import os
    >>> _ = os.environ.pop("VCSPULL_PROGRESS_LINES", None)
    >>> _resolve_panel_lines(None)
    3
    >>> _resolve_panel_lines(0)
    0
    >>> _resolve_panel_lines(-1)
    -1
    >>> _resolve_panel_lines(5)
    5
    """
    if cli_value is not None:
        return cli_value
    env_value = os.environ.get("VCSPULL_PROGRESS_LINES")
    if env_value:
        try:
            return int(env_value)
        except ValueError:
            log.warning(
                "Ignoring non-integer VCSPULL_PROGRESS_LINES=%s",
                env_value,
            )
    return _DEFAULT_PANEL_LINES


_DEFAULT_SYNC_JOBS = min(8, (os.cpu_count() or 4) * 2)


def _resolve_jobs(cli_jobs: int | None) -> int:
    """Resolve worker concurrency from ``--jobs``, ``VCSPULL_JOBS``, or default.

    Examples
    --------
    >>> import os
    >>> _ = os.environ.pop("VCSPULL_JOBS", None)
    >>> _resolve_jobs(4)
    4
    >>> _resolve_jobs(None) >= 1
    True
    """
    if cli_jobs is not None and cli_jobs > 0:
        return cli_jobs
    env_value = os.environ.get("VCSPULL_JOBS")
    if env_value:
        try:
            parsed = int(env_value)
        except ValueError:
            log.warning(
                "Ignoring non-integer VCSPULL_JOBS=%s",
                env_value,
            )
        else:
            if parsed > 0:
                return parsed
            log.warning(
                "Ignoring non-positive VCSPULL_JOBS=%s",
                env_value,
            )
    return min(8, (os.cpu_count() or 4) * 2)


class _SyncInterruptedAfterSummary(KeyboardInterrupt):
    """Internal marker: ``_sync_impl`` already emitted the interrupt summary.

    Lets the outer ``sync()`` handler skip the plain-stderr fallback when the
    inner layer has already printed a coloured partial summary through the
    formatter. Subclassing ``KeyboardInterrupt`` keeps the exception in the
    same taxonomy for the outer ``except KeyboardInterrupt`` catch.

    Invariant: the only ``except KeyboardInterrupt`` between the inner
    raise and process exit is :func:`sync`'s own handler, which
    dispatches on ``isinstance(err, _SyncInterruptedAfterSummary)``. A
    future broader catch higher up the stack must either re-raise the
    marker unchanged or perform the same isinstance check -- otherwise
    the inner partial-summary print AND the outer plain-stderr fallback
    both fire, restoring the double-print artefact this marker exists
    to suppress.
    """


_exit_signal: signal.Signals = signal.SIGINT
"""The signal that stopped the command, for the caller to see."""


@contextlib.contextmanager
def stop_on_termination() -> collections.abc.Generator[None]:
    """Let SIGTERM, SIGHUP, and SIGQUIT stop a command as Ctrl-C does.

    Without a handler they end the interpreter on the spot, with the cursor hidden
    and Git processes still running: the terminal sends SIGQUIT to vcspull, and
    not to a fetch that runs in a session of its own. A signal that is ignored, as
    under ``nohup``, stays ignored.

    Examples
    --------
    >>> import signal
    >>> with stop_on_termination():
    ...     try:
    ...         signal.raise_signal(signal.SIGTERM)
    ...     except KeyboardInterrupt:
    ...         print("stopped")
    stopped
    >>> signal.getsignal(signal.SIGTERM) is signal.SIG_DFL
    True
    """
    global _exit_signal
    _exit_signal = signal.SIGINT
    if (
        sys.platform == "win32"
        or threading.current_thread() is not threading.main_thread()
    ):
        yield
        return

    def on_termination(signum: int, _frame: types.FrameType | None) -> None:
        global _exit_signal
        _exit_signal = signal.Signals(signum)
        if signal.getsignal(signal.SIGINT) is signal.SIG_IGN:
            # A shell script starts its background jobs like this.
            raise KeyboardInterrupt
        signal.raise_signal(signal.SIGINT)

    handled = [
        signum
        for signum in (signal.SIGTERM, signal.SIGHUP, signal.SIGQUIT)
        if signal.getsignal(signum) is signal.SIG_DFL
    ]
    for signum in handled:
        signal.signal(signum, on_termination)
    try:
        yield
    finally:
        for signum in handled:
            signal.signal(signum, signal.SIG_DFL)


def _exit_on_sigint() -> t.NoReturn:
    """Terminate so the parent shell sees ``WIFSIGNALED(SIGINT)``.

    Interactive shells (bash, zsh) abort ``cmd1; cmd2`` sequential lists
    only when the child was killed by a signal -- a clean
    ``SystemExit(130)`` leaves the shell no reason to stop. Match git's
    pattern (``sigchain.h:20-34``; ``builtin/clone.c:416``): cleanup first,
    install ``SIG_DFL``, self-deliver SIGINT so the kernel reports
    ``WIFSIGNALED`` to the parent.

    Callers MUST complete cleanup before invoking this. Python ``atexit``
    hooks and ``finally`` blocks do NOT run once ``SIG_DFL`` terminates the
    process at the C level.

    Windows has no ``WIFSIGNALED`` analogue and its ``raise_signal(SIGINT)``
    under ``SIG_DFL`` raises ``KeyboardInterrupt`` back at the caller
    instead of exiting -- fall back to the conventional ``SystemExit(130)``.

    Precondition: must be called from the main thread of the main
    interpreter. ``signal.signal`` raises ``ValueError`` otherwise. The CLI
    dispatcher at ``vcspull/cli/__init__.py`` always invokes ``sync()`` on
    the main thread, so this is a callsite contract rather than a runtime
    check -- a silent non-main-thread fallback would only kill that thread,
    not the process, and bash would still see a clean exit and continue
    the ``;`` chain, defeating the whole change.
    """
    if sys.platform == "win32":
        raise SystemExit(130)
    # The two-line swap here is deliberate: a SIGINT delivered during the
    # gap either hits SIG_IGN (dropped) or SIG_DFL (terminates) -- both
    # outcomes let bash see WIFSIGNALED(SIGINT), so we don't need the
    # heavier ``pthread_sigmask`` route.
    signal.signal(_exit_signal, signal.SIG_IGN)
    signal.signal(_exit_signal, signal.SIG_DFL)
    signal.raise_signal(_exit_signal)
    # raise_signal does not return under SIG_DFL on POSIX; the SystemExit
    # is defence-in-depth only, satisfying ``NoReturn`` and covering exotic
    # kernels where the default disposition doesn't terminate.
    raise SystemExit(128 + _exit_signal)  # pragma: no cover


class _IndicatorStreamProxy:
    r"""File-like adapter routing logger writes through a synchronized sink."""

    def __init__(
        self,
        target: SyncStatusIndicator | collections.abc.Callable[[str], None],
    ) -> None:
        self._write = target if callable(target) else target.write

    def write(self, text: str) -> int:
        self._write(text)
        return len(text)

    def flush(self) -> None:
        return


def _install_indicator_log_diverter(
    indicator: SyncStatusIndicator | collections.abc.Callable[[str], None],
) -> collections.abc.Callable[[], None]:
    """Rebind the ``libvcs`` / ``vcspull`` stream handlers through ``indicator``.

    Returns a callable that restores the original streams. Only touches
    handlers that are :class:`logging.StreamHandler` but not
    :class:`logging.FileHandler` -- the debug log file keeps writing
    straight to disk regardless of the spinner.

    Both the install and the restore swap ``handler.stream`` while
    holding ``handler.lock`` -- the same lock ``Handler.handle`` (stdlib
    ``logging/__init__.py:1011``) takes around every ``emit()``. Direct
    ``handler.stream = X`` without the lock technically violates that
    contract even if CPython's GIL hides the race in practice.

    We don't go through :meth:`logging.StreamHandler.setStream` because
    its first action is to ``flush()`` the old stream. Under pytest, the
    handler may already point at a finalized ``capsys``/``CaptureIO``
    from a prior test (``setup_logger`` set ``handler.stream = sys.stdout``
    when stdout *was* the live capture); flushing a closed file there
    raises ``ValueError``. Skipping the flush is safe -- we are not
    *closing* the stream, only redirecting future writes.

    At default verbosity, retain libvcs target-drift warnings and suppress
    failure diagnostics already shown by the sync result. Explicit verbosity
    and file handlers retain all diagnostics.
    """
    proxy = _IndicatorStreamProxy(indicator)
    patched: list[tuple[logging.StreamHandler[t.Any], t.Any]] = []
    filtered: list[logging.StreamHandler[t.Any]] = []

    def policy_warning(record: logging.LogRecord) -> bool:
        event = getattr(record, "vcs_event", None)
        return isinstance(event, str) and event == "target_drift"

    for logger_name in ("libvcs", "vcspull"):
        logger = logging.getLogger(logger_name)
        for handler in logger.handlers:
            if not isinstance(handler, logging.StreamHandler):
                continue
            if isinstance(handler, logging.FileHandler):
                continue
            handler.acquire()
            try:
                previous = handler.stream
                handler.stream = proxy
            finally:
                handler.release()
            patched.append((handler, previous))
            if logger_name == "libvcs" and handler.level == logging.WARNING:
                filtered.append(handler)
                handler.addFilter(policy_warning)

    def _restore() -> None:
        for handler, original in patched:
            handler.acquire()
            try:
                handler.stream = original
            finally:
                handler.release()
        for handler in filtered:
            handler.removeFilter(policy_warning)

    return _restore


def _sync_repo_with_watchdog(
    repo: ConfigDict,
    *,
    progress_callback: ProgressCallback,
    timeout: float,
    is_human: bool,
    yes: bool = False,
    cancel_event: CancelFlag | None = None,
) -> _SyncOutcome:
    """Run sync in an owned process and stop its descendants before returning."""
    return run_sync_process(
        repo,
        progress_callback=progress_callback,
        timeout=timeout,
        is_human=is_human,
        yes=yes,
        cancel_event=cancel_event,
    )


def _current_branch(repo_path: pathlib.Path) -> str | None:
    """Return the branch that a git checkout is on, else ``None``."""
    try:
        head = (repo_path / ".git" / "HEAD").read_text(encoding="utf-8").strip()
    except (OSError, UnicodeDecodeError):
        return None
    prefix = "ref: refs/heads/"
    return head.removeprefix(prefix) if head.startswith(prefix) else None


def _emit_rerun_recipe(
    formatter: OutputFormatter,
    colors: Colors,
    *,
    timed_out_repos: list[_TimedOutRepo],
    timeout: int,
    options: str = "",
) -> None:
    """Print a copyable recipe for rerunning just the timed-out repositories.

    Modelled on the way ``cargo``/``npm`` surface actionable next steps after
    a failure. The suggested timeout is ``max(120, timeout * 10)`` so a user
    who kept the aggressive default still gets a meaningful headroom when
    they retry. *options* are those of this run that the rerun needs too, each with a
    space before it.
    """
    if not timed_out_repos:
        return

    suggested_timeout = max(120, timeout * 10)

    # Group by workspace so the user can paste one line per workspace.
    grouped: dict[str, list[_TimedOutRepo]] = {}
    for repo in timed_out_repos:
        grouped.setdefault(repo.workspace_root, []).append(repo)

    formatter.emit_text("")
    formatter.emit_text(
        f"{colors.warning('Timed out:')} "
        f"{colors.warning(str(len(timed_out_repos)))} "
        f"repositor{'y' if len(timed_out_repos) == 1 else 'ies'} "
        f"exceeded {timeout}s.",
    )
    shown_timed_out, remaining_timed_out = preview.slice_preview(
        timed_out_repos,
        preview.LIST_PREVIEW_LIMIT,
    )
    for repo in shown_timed_out:
        display_path = str(PrivatePath(repo.path))
        formatter.emit_text(
            f"  {colors.warning('-')} {colors.info(repo.name.ljust(32))} "
            f"{colors.muted('→')} {display_path}  "
            f"({colors.muted(f'{repo.duration:.1f}s elapsed')})",
        )
    if remaining_timed_out > 0:
        formatter.emit_text(
            f"  {colors.muted('…')} and "
            f"{preview.more_noun(remaining_timed_out, 'repository', 'repositories')}",
        )

    grouped_items = list(grouped.items())
    shown_groups, remaining_groups = preview.slice_preview(
        grouped_items,
        preview.INLINE_PREVIEW_LIMIT,
    )

    def _format_workspace_rerun(
        workspace_root: str,
        repos: list[_TimedOutRepo],
        *,
        verbose: bool,
    ) -> str:
        workspace_arg = f"--workspace {shell_path(workspace_root)}"
        flag_str = f"--timeout {suggested_timeout}" + (" -vv" if verbose else "")
        prefix = f"    vcspull sync{options} {workspace_arg} {flag_str}"
        if len(repos) <= preview.LIST_PREVIEW_LIMIT:
            names = " ".join(shlex.quote(r.name) for r in repos)
            if len(f"{prefix} {names}") - len(options) <= 80:
                return f"{prefix} {names}"
        return f"{prefix} --all"

    formatter.emit_text("")
    formatter.emit_text(
        f"{colors.info('→')} Rerun just the affected repositories with a "
        f"larger timeout:",
    )
    for workspace_root, repos in shown_groups:
        formatter.emit_text(
            _format_workspace_rerun(workspace_root, repos, verbose=False)
        )
    if remaining_groups > 0:
        more_ws = preview.more_noun(remaining_groups, "workspace")
        formatter.emit_text(
            f"    {colors.muted(f'# … and {more_ws}; or rerun all:')}",
        )
        formatter.emit_text(
            f"    vcspull sync{options} --all --timeout {suggested_timeout}",
        )

    formatter.emit_text(
        f"{colors.info('→')} Or with verbose logging to diagnose the hang:",
    )
    for workspace_root, repos in shown_groups:
        formatter.emit_text(
            _format_workspace_rerun(workspace_root, repos, verbose=True)
        )
    if remaining_groups > 0:
        more_ws = preview.more_noun(remaining_groups, "workspace")
        formatter.emit_text(
            f"    {colors.muted(f'# … and {more_ws}; or rerun all:')}",
        )
        formatter.emit_text(
            f"    vcspull sync{options} --all --timeout {suggested_timeout} -vv",
        )

    cloned = [
        repo for repo in timed_out_repos if (pathlib.Path(repo.path) / ".git").exists()
    ]
    if not cloned:
        return
    shown_probes, remaining_probes = preview.slice_preview(
        cloned,
        preview.INLINE_PREVIEW_LIMIT,
    )
    formatter.emit_text(
        f"{colors.info('→')} Probe each repository manually "
        f"({colors.muted('these should return in under 10s')}):",
    )
    for repo in shown_probes:
        formatter.emit_text(
            f"    GIT_TERMINAL_PROMPT=0 timeout 10 "
            f"git -C {shell_path(repo.path)} fetch --dry-run",
        )
    if remaining_probes > 0:
        more_probes = preview.more_noun(
            remaining_probes,
            "repository",
            "repositories",
        )
        formatter.emit_text(
            f"    {colors.muted(f'# … and {more_probes}')}",
        )


_TARGET_KEYS = ("branch", "tag", "commit", "rev")

_BRANCH_ERROR_SIGNATURES = (
    "invalid upstream",
    "no upstream",
    "ambiguous argument",
    "did not match any file",
    "couldn't find remote ref",
    "unknown revision",
)


def _configured_revision(repo: ConfigDict) -> str | None:
    """Read a canonical checkout selector, retaining the legacy direct-call form."""
    target = repo.get("working_copy", {})
    selected = next(
        (target[key] for key in _TARGET_KEYS if target.get(key) is not None),
        repo.get("rev"),
    )
    return str(selected) if selected is not None else None


def _looks_like_branch_error(err_msg: str, *, has_rev: bool) -> bool:
    """Return True when a sync failure looks branch/revision-related.

    A failed ``git checkout`` is only treated as a branch problem when the
    repository pins a ``rev`` -- otherwise it may be an unrelated checkout
    failure we should not second-guess.

    Parameters
    ----------
    err_msg : str
        The failure message surfaced by the sync.
    has_rev : bool
        Whether the repository configures a ``working_copy`` selector.

    Returns
    -------
    bool
        True if the failure resembles a missing branch or revision.
    """
    lowered = err_msg.lower()
    if has_rev and "git checkout" in lowered:
        return True
    if "git rev-parse --verify head\n" in lowered:
        return False  # the repository has no commits
    if "git rev-parse" in lowered and "needed a single revision" in lowered:
        return True
    return any(signature in lowered for signature in _BRANCH_ERROR_SIGNATURES)


def _list_remote_branches(repo_path: pathlib.Path) -> list[str]:
    """Return a repository's remote-tracking branch names (best-effort).

    Parameters
    ----------
    repo_path : pathlib.Path
        Local path to the repository.

    Returns
    -------
    list of str
        Remote-tracking branch names (e.g. ``origin/main``), empty on failure.
    """
    try:
        result = subprocess.run(
            [
                "git",
                "-C",
                str(repo_path),
                "for-each-ref",
                "--format=%(refname:short)",
                "refs/remotes",
            ],
            capture_output=True,
            text=True,
            errors="replace",
            timeout=5,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return []
    if result.returncode != 0:
        return []
    branches = []
    for line in result.stdout.splitlines():
        # A remote-tracking branch is always remote-qualified (``origin/main``);
        # the bare remote name comes from the ``refs/remotes/<remote>/HEAD``
        # symref and is not a branch.
        name = line.strip()
        if name and "/" in name and not name.endswith("/HEAD"):
            branches.append(name)
    return branches


def _upstream(
    repo_path: pathlib.Path, target: collections.abc.Mapping[str, t.Any], branch: str
) -> str:
    """Return the remote branch that sync compares *branch* with."""
    if not target:
        command = ["git", "rev-parse", "--abbrev-ref", f"{branch}@{{upstream}}"]
        try:
            found = subprocess.run(
                command, cwd=repo_path, capture_output=True, text=True, check=True
            )
        except (OSError, subprocess.CalledProcessError):
            pass
        else:
            return found.stdout.strip()
    return f"{target.get('remote') or 'origin'}/{branch}"


def _failure_hint(repo: ConfigDict, err_msg: str) -> str | None:
    """Return what the user can do about a sync that stopped to protect their work.

    Examples
    --------
    >>> repo = {"path": pathlib.Path.home() / "code" / "flask", "vcs": "git"}
    >>> _failure_hint(repo, "dirty: working copy has local changes")
    "Commit or stash them, or carry them over with \
'working_copy: {branch: BRANCH, sync: {dirty: preserve}}': \
cd ~/code/flask && git status"
    >>> _failure_hint(
    ...     {**repo, "url": "git+https://example.com/flask.git"},
    ...     "fatal: could not read Username for 'https://example.com'",
    ... )
    'Servers also ask for a login if a repository is gone, renamed, or private. \
Check its URL: git ls-remote https://example.com/flask.git'
    >>> _failure_hint(repo, "fetch: timed out") is None
    True
    """
    repo_path = _get_repo_path(repo)
    path = shell_path(repo_path)
    target = repo.get("working_copy", {})
    if "working copy has local changes" in err_msg:
        vcs = next((v for v in ("hg", "svn") if (repo_path / f".{v}").exists()), "git")
        aside = {"git": "stash", "hg": "shelve", "svn": "revert"}[vcs]
        wanted = {"git": "branch: BRANCH", "hg": "branch: default", "svn": "rev: HEAD"}
        selector = next(
            (f"{key}: {target[key]}" for key in _TARGET_KEYS if key in target),
            wanted[vcs].replace("BRANCH", _current_branch(repo_path) or "BRANCH"),
        )
        return (
            f"Commit or {aside} them, or carry them over with 'working_copy: "
            f"{{{selector}, sync: {{dirty: preserve}}}}': cd {path} && {vcs} status"
        )
    if "Mercurial target is unavailable or ambiguous" in err_msg and not target:
        return f"The branch has several heads. Merge them: hg -R {path} merge"
    if "fast-forward required" in err_msg:
        current = _current_branch(repo_path)
        branch = str(target.get("branch") or target.get("rev") or current or "BRANCH")
        upstream = _upstream(repo_path, target, branch)
        # The server chose the name of its default branch.
        command = f"git -C {path} rebase {shlex.quote(upstream)}"
        if branch != current:
            command += f" {shlex.quote(branch)}"
        return (
            f"{branch} and {upstream} have diverged. Rebase or merge yours, "
            f"then sync again: {command}"
        )
    if "git rev-parse --verify HEAD\n" in err_msg:
        return (
            "The repository had no commits when it was cloned. Once its server has "
            f"some: git -C {path} pull"
        )
    if "not a checkout" in err_msg or "a file is in the way" in err_msg:
        return f"{path} is not a checkout. Move it away, then sync again."
    if " repository contains a " in err_msg:
        return f"Move {path} away, or correct the URL in the config, then sync again."
    if unreachable := re.search(r"could not fetch '?([^\s']+)", err_msg):
        name = unreachable.group(1)
        if name not in {"origin", target.get("remote")}:
            return (
                "This sync does not need that remote. To leave it out: "
                f"git -C {path} config {shlex.quote(f'remote.{name}.skipFetchAll')} "
                "true"
            )
    if "nested repository prevents" in err_msg:
        ignored = ignored_folders(repo_path)
        if inner := find_inner_checkout(repo_path, skip=ignored):
            ways = f"Move it out of {path}"
            if (repo_path / ".git").exists():
                ways = f"Let Git ignore its folder, or move it out of {path}"
            return (
                f"{shell_path(inner)} is a checkout inside this one, and vcspull "
                f"can't sync around it. {ways}, then sync again."
            )
        inner = find_inner_checkout(repo_path) or repo_path / "..."
        return (
            f"{shell_path(inner)} is a checkout inside this one, and discarding local "
            f"changes could delete it. Commit or stash them, then sync again."
        )
    if "could not read Username for" in err_msg:
        url = mask_passwords(_extract_repo_url(repo) or "").removeprefix("git+")
        return (
            "Servers also ask for a login if a repository is gone, renamed, or "
            f"private. Check its URL: git ls-remote {shlex.quote(url)}"
        )
    if "indexed restoration has unresolved conflicts" in err_msg:
        return f"Resolve them, and 'git add' the files: git -C {path} status"
    if "unmerged index or submodule changes" in err_msg:
        return (
            "Resolve its conflicts, or commit the changes in its submodules, "
            f"then sync again: git -C {path} status"
        )
    if "native Git activity prevents" in err_msg:
        unfinished = unfinished_git_command(repo_path) or "git command in progress"
        return f"Finish or abort it first ({unfinished}): git -C {path} status"
    return None


def _emit_branch_error_guidance(
    formatter: OutputFormatter,
    colors: Colors,
    *,
    repo: ConfigDict,
    err_msg: str,
) -> None:
    """Emit actionable guidance when a sync fails on a branch/revision error.

    Reacts to an actual failure rather than pre-checking, so healthy
    repositories never see a spurious warning.

    Parameters
    ----------
    formatter : OutputFormatter
        Sink for human-facing text.
    colors : Colors
        Palette used to style the guidance.
    repo : ConfigDict
        The repository whose sync failed.
    err_msg : str
        The failure message surfaced by the sync.
    """
    rev = _configured_revision(repo)
    if not _looks_like_branch_error(err_msg, has_rev=bool(rev)):
        return

    repo_path = pathlib.Path(str(repo.get("path", "")))

    formatter.emit_text("")
    if rev:
        formatter.emit_text(
            f"{colors.info('→')} Revision {colors.warning(str(rev))} could not be "
            f"checked out; it may not exist on the remote.",
        )
        if (repo_path / ".git" / "shallow").exists():
            fetch = f"git -C {shell_path(repo_path)} fetch --unshallow --tags"
            formatter.emit_text(
                "    This clone does not have the whole history ('git.depth'). To "
                f"fetch the rest: {colors.muted(fetch)}",
            )
            return
        if (repo_path / ".hg").exists():
            listing = f"hg -R {shell_path(repo_path)} branches"
            formatter.emit_text(f"    To see its branches: {colors.muted(listing)}")
            return
    else:
        formatter.emit_text(
            f"{colors.info('→')} This branch has no matching remote branch.",
        )
    formatter.emit_text(
        f"    Select a branch with {colors.muted('working_copy.branch')}, or run "
        f"{colors.muted(f'git -C {shell_path(repo_path)} checkout <branch>')}",
    )

    branches = _list_remote_branches(repo_path)
    if branches:
        formatter.emit_text(
            f"{colors.info('→')} Available remote branches: "
            f"{colors.muted(', '.join(branches[:10]))}",
        )


def sync(
    repo_patterns: list[str],
    config: pathlib.Path | None,
    workspace_root: str | None,
    dry_run: bool,
    output_json: bool,
    output_ndjson: bool,
    color: str,
    exit_on_error: bool,
    show_unchanged: bool,
    summary_only: bool,
    long_view: bool,
    relative_paths: bool,
    fetch: bool,
    offline: bool,
    verbosity: int,
    sync_all: bool = False,
    parser: argparse.ArgumentParser
    | None = None,  # optional so sync can be unit tested
    include_worktrees: bool = False,
    timeout: int | None = None,
    log_file: str | pathlib.Path | None = None,
    no_log_file: bool = False,
    panel_lines: int | None = None,
    jobs: int | None = None,
    yes: bool = False,
    include_project: bool = True,
    groups: GroupNames = (),
) -> None:
    """Entry point for ``vcspull sync``."""
    # Prevent git from blocking on credential prompts during batch sync
    os.environ.setdefault("GIT_TERMINAL_PROMPT", "0")

    repo_timeout = _resolve_repo_timeout(timeout)
    # The default limit is for a sync that falls silent. Reading may take longer.
    read_timeout = (
        repo_timeout if timeout else max(repo_timeout, DEFAULT_STATUS_TIMEOUT)
    )
    resolved_panel_lines = _resolve_panel_lines(panel_lines)
    resolved_jobs = _resolve_jobs(jobs)

    # Set up the debug log file early so libvcs's per-repo activity is also
    # captured. The path is surfaced to the user only when something failed
    # (or on an explicit path override), matching npm/pnpm/yarn UX.
    log_file_path: pathlib.Path | None = None
    log_file_handler: logging.FileHandler | None = None
    if not no_log_file:
        log_file_path = (
            expand_user(pathlib.Path(log_file))
            if log_file is not None
            else default_debug_log_path()
        )
        try:
            log_file_handler = setup_file_logger(log_file_path)
        except OSError as exc_obj:
            log.warning(
                "Could not open debug log at %s: %s",
                log_file_path,
                exc_obj,
            )
            log_file_path = None
            log_file_handler = None

    try:
        _sync_impl(
            repo_patterns=repo_patterns,
            config=config,
            workspace_root=workspace_root,
            output_json=output_json,
            output_ndjson=output_ndjson,
            color=color,
            exit_on_error=exit_on_error,
            show_unchanged=show_unchanged,
            summary_only=summary_only,
            long_view=long_view,
            relative_paths=relative_paths,
            fetch=fetch,
            offline=offline,
            verbosity=verbosity,
            sync_all=sync_all,
            parser=parser,
            include_worktrees=include_worktrees,
            repo_timeout=repo_timeout,
            read_timeout=read_timeout,
            log_file_path=log_file_path,
            dry_run=dry_run,
            panel_lines=resolved_panel_lines,
            jobs=resolved_jobs,
            yes=yes,
            include_project=include_project,
            groups=groups,
        )
    except KeyboardInterrupt as err:
        # Catch Ctrl-C from ANY phase of the sync -- the repo loop (where
        # ``_sync_impl`` handles it with a partial summary and re-raises
        # ``_SyncInterruptedAfterSummary``) and also long pre-loop work
        # like ``load_configs`` (YAML parse on big vcspull configs) and
        # post-loop emission, where the formatter may not be built yet.
        # The plain-stderr fallback below is the only safe surface in the
        # pre-loop case; skip it when the inner layer already printed a
        # coloured summary through the formatter.
        if not isinstance(err, _SyncInterruptedAfterSummary):
            write_stderr("\nInterrupted by user.\n")
            if has_content(log_file_path):
                write_stderr(f"Full debug log: {PrivatePath(log_file_path)}\n")
        # Python ``atexit`` and ``finally`` do NOT run once
        # ``_exit_on_sigint`` terminates via ``SIG_DFL`` at the C level, so
        # close the debug log inline. Nulling the handle makes the outer
        # ``finally`` a no-op for the POSIX path AND a correct single-close
        # for the Windows fallback path (where ``_exit_on_sigint`` does
        # raise a regular ``SystemExit`` and the ``finally`` does run).
        if log_file_handler is not None:
            teardown_file_logger(log_file_handler, delete_empty=log_file is None)
            log_file_handler = None
        _exit_on_sigint()
    finally:
        if log_file_handler is not None:
            teardown_file_logger(log_file_handler, delete_empty=log_file is None)


def _sync_impl(
    *,
    repo_patterns: list[str],
    config: pathlib.Path | None,
    workspace_root: str | None,
    dry_run: bool,
    output_json: bool,
    output_ndjson: bool,
    color: str,
    exit_on_error: bool,
    show_unchanged: bool,
    summary_only: bool,
    long_view: bool,
    relative_paths: bool,
    fetch: bool,
    offline: bool,
    verbosity: int,
    sync_all: bool,
    parser: argparse.ArgumentParser | None,
    include_worktrees: bool,
    repo_timeout: int,
    read_timeout: int,
    log_file_path: pathlib.Path | None,
    panel_lines: int,
    jobs: int = 1,
    yes: bool = False,
    include_project: bool = True,
    groups: GroupNames = (),
) -> None:
    """Run the core body of :func:`sync`.

    Kept separate so log-file teardown runs through ``finally`` regardless of
    where the caller exits the sync.
    """
    for_the_plan = {
        "--offline": offline,
        "--fetch": fetch,
        "--summary-only": summary_only,
        "--long": long_view,
        "--show-unchanged": show_unchanged,
        "--relative-paths": relative_paths,
    }
    if not dry_run and any(for_the_plan.values()):
        given = ", ".join(option for option, used in for_the_plan.items() if used)
        msg = f"only a plan can use {given}: add --dry-run"
        if parser is not None:
            parser.error(msg)
        raise SystemExit(msg)

    # Show help if nothing is selected
    if not repo_patterns and not sync_all and not groups:
        if parser is not None:
            if workspace_root:
                parser.error(
                    "--workspace needs --all, --group, or a repository pattern"
                )
            if output_json or output_ndjson:
                parser.error("nothing selected: name repositories, or add --all")
            parser.print_help()
        else:
            log.warning(
                "sync() called with no repo patterns and no --all flag; nothing to do",
            )
        return

    output_mode = get_output_mode(output_json, output_ndjson)
    formatter = OutputFormatter(output_mode)
    colors = Colors(get_color_mode(color))

    verbosity_level = clamp(verbosity, 0, 2)
    render_options = PlanRenderOptions(
        show_unchanged=show_unchanged,
        has_explicit_patterns=bool(groups) or (not sync_all and bool(repo_patterns)),
        summary_only=summary_only,
        long=long_view,
        verbosity=verbosity_level,
        relative_paths=relative_paths,
        fetched=fetch or offline,
    )
    plan_config = SyncPlanConfig(
        fetch=bool(fetch and not offline),
        offline=offline,
        timeout=repo_timeout,
        read_timeout=read_timeout,
        jobs=jobs,
    )

    name_terms = (
        () if sync_all else tuple(p for p in repo_patterns if not is_path_term(p))
    )
    configs = load_scoped_configs(
        config,
        include_project=include_project,
        warn_legacy_options=True,
        report=not (output_json or output_ndjson),
        terms=name_terms,
        groups=groups,
        narrow=functools.partial(
            narrow_repos, groups=groups, workspace_root=workspace_root
        ),
    )
    if sync_all and repo_patterns:
        msg = "--all cannot be combined with positional patterns"
        if parser is not None:
            parser.error(msg)
        else:
            raise SystemExit(msg)
    found_repos, unmatched = select_repos(
        configs, repo_patterns, groups=groups, workspace_root=workspace_root
    )
    unmatched_count = len(unmatched)
    explain_selection(
        configs,
        unmatched,
        Colors(get_color_mode(color), sys.stderr),
        groups=groups,
        workspace_root=workspace_root,
        config_path=config,
        include_project=include_project,
    )

    check_entry_homes(
        found_repos,
        config,
        worktrees=include_worktrees,
        include_project=include_project,
    )

    applicable = drop_skipped(found_repos, formatter, colors, quiet=summary_only)
    for repo in found_repos:
        if "skip_reason" not in repo:
            continue
        if dry_run:
            entry = PlanEntry(
                name=repo["name"],
                path=str(PrivatePath(repo["path"])),
                workspace_root=str(repo.get("workspace_root", "")),
                action=PlanAction.SKIPPED,
                detail=repo["skip_reason"],
                url=repo.get("url"),
                alias=repo.get("alias"),
            )
            formatter.emit(entry)
            continue
        *_, event = _make_sync_event(repo)
        formatter.emit(
            {**event, "status": "skipped", "skip_reason": repo["skip_reason"]}
        )
    skipped = len(found_repos) - len(applicable)
    found_repos = applicable
    total_repos = len(found_repos)

    if dry_run:
        progress_enabled = formatter.mode == OutputMode.HUMAN and sys.stdout.isatty()
        progress_printer = PlanProgressPrinter(total_repos, colors, progress_enabled)
        start_time = time.perf_counter()
        plan_result = _build_plan_result(
            found_repos, config=plan_config, progress=progress_printer
        )
        plan_result.summary.skipped = skipped
        plan_result.summary.unmatched = unmatched_count
        plan_result.summary.duration_ms = int((time.perf_counter() - start_time) * 1000)
        progress_printer.finish()
        _emit_plan_output(
            formatter=formatter,
            colors=colors,
            plan=plan_result,
            render_options=render_options,
            dry_run=True,
            total_repos=total_repos,
        )

        problems = plan_result.summary.errors + plan_result.summary.blocked
        # Show worktree plans if --include-worktrees is set
        if include_worktrees:
            with_worktrees = [repo for repo in found_repos if repo.get("worktrees")]
            for repo, wt_entries in plan_worktrees(
                with_worktrees, timeout=repo_timeout
            ):
                for entry in wt_entries:
                    _emit_worktree_entry(entry, repo, formatter, colors)
                    problems += entry.action in {
                        WorktreeAction.BLOCKED,
                        WorktreeAction.ERROR,
                    }

        formatter.finalize()
        if exit_on_error and (problems or unmatched_count):
            _exit_on_error(parser)
        return

    if total_repos == 0:
        if unmatched_count > 0 or skipped:
            summary = {
                "total": 0,
                "synced": 0,
                "previewed": 0,
                "failed": 0,
                "unmatched": unmatched_count,
                "skipped": skipped,
            }
            _emit_summary(formatter, colors, summary)
            if exit_on_error and unmatched_count > 0:
                formatter.finalize()
                _exit_on_error(parser)
        else:
            formatter.emit_text(
                colors.warning("No repositories matched the criteria."),
            )
        formatter.finalize()
        return

    is_human = formatter.mode == OutputMode.HUMAN
    found_repos = _outer_checkouts_first(found_repos)
    record_real_paths(found_repos)
    effective_jobs = 1 if jobs <= 1 else min(jobs, len(found_repos))

    summary = {
        "total": 0,
        "synced": 0,
        "previewed": 0,
        "failed": 0,
        "timed_out": 0,
        "unmatched": unmatched_count,
        "skipped": skipped,
    }
    timed_out_repos: list[_TimedOutRepo] = []
    login_hints: set[str] = set()

    indicator = build_indicator(
        human=is_human,
        color=color,
        colors=colors,
        output_lines=panel_lines,
        slots=effective_jobs,
        total_repos=total_repos,
    )

    plain_progress = PlainProgress(
        indicator.write if indicator.enabled else write_stdout
    )
    progress_callback: ProgressCallback
    if is_human and indicator.has_panel:
        # Route libvcs's streaming subprocess output into the indicator's
        # live-trail panel: ``add_output_line`` appends to a bounded deque
        # that the spinner thread renders above the spinner row, then
        # collapses on ``stop_repo``.
        def _indicator_progress(output: str, timestamp: dt.datetime) -> None:
            indicator.add_output_line(output)

        progress_callback = _indicator_progress
    elif is_human:
        progress_callback = plain_progress
    else:

        def silent_progress(output: str, timestamp: dt.datetime) -> None:
            """Suppress progress for machine-readable output."""
            return

        progress_callback = silent_progress

    plain_lock = threading.Lock()

    def _locked_stdout_write(text: str) -> None:
        with plain_lock:
            write_stdout(text)

    restore_log_streams: collections.abc.Callable[[], None] | None = None
    text_sink: collections.abc.Callable[[str], None] | None = None
    if indicator.enabled:
        restore_log_streams = _install_indicator_log_diverter(indicator)
        if effective_jobs > 1:
            text_sink = indicator.write
    elif effective_jobs > 1 and is_human:
        restore_log_streams = _install_indicator_log_diverter(_locked_stdout_write)
        text_sink = _locked_stdout_write

    cancel_event = CancelFlag()
    interrupted = False
    try:
        with formatter.redirect_text(text_sink), defer_sigint(cancel_event):
            if effective_jobs == 1:
                _run_sync_loop(
                    found_repos=found_repos,
                    formatter=formatter,
                    colors=colors,
                    summary=summary,
                    timed_out_repos=timed_out_repos,
                    login_hints=login_hints,
                    progress_callback=progress_callback,
                    finish_progress=plain_progress.finish,
                    is_human=is_human,
                    repo_timeout=repo_timeout,
                    exit_on_error=exit_on_error,
                    include_worktrees=include_worktrees,
                    indicator=indicator,
                    cancel_event=cancel_event,
                    yes=yes,
                )
            else:
                _run_sync_parallel(
                    found_repos=found_repos,
                    effective_jobs=effective_jobs,
                    formatter=formatter,
                    colors=colors,
                    summary=summary,
                    timed_out_repos=timed_out_repos,
                    login_hints=login_hints,
                    is_human=is_human,
                    repo_timeout=repo_timeout,
                    exit_on_error=exit_on_error,
                    include_worktrees=include_worktrees,
                    indicator=indicator,
                    plain_write=_locked_stdout_write if is_human else None,
                    cancel_event=cancel_event,
                    yes=yes,
                )
        interrupted = cancel_event.is_set()
    except KeyboardInterrupt:
        # Ctrl-C during the loop: stop the indicator cleanly, print a
        # partial summary via the formatter, then hand termination
        # semantics to the outer ``sync()`` catch. We re-raise a typed
        # marker so the outer layer doesn't double-print.
        interrupted = True
    finally:
        if restore_log_streams is not None:
            restore_log_streams()
        indicator.close()

    if interrupted:
        # Shield the summary emission against late-breaking ``OSError``
        # (e.g. ``BrokenPipeError`` when stdout is piped to ``head``)
        # so the marker exception *always* propagates. If an OSError
        # escaped here the outer layer would see a non-KeyboardInterrupt
        # and bash would see a plain exit 1, letting the ``;`` chain
        # continue -- exactly what this change is designed to prevent.
        try:
            formatter.emit_text("")
            formatter.emit_text(colors.warning("Interrupted by user."))
            _emit_summary(formatter, colors, summary)
            if has_content(log_file_path):
                formatter.emit_text(
                    f"{colors.info('→')} Full debug log: "
                    f"{colors.muted(str(PrivatePath(log_file_path)))}",
                )
            formatter.finalize()
        except (OSError, ValueError):
            pass
        # The ``from None`` chain-suppresses the original ``KeyboardInterrupt``
        # so the marker reaches the outer ``except KeyboardInterrupt as err``
        # in :func:`sync` cleanly. See ``_SyncInterruptedAfterSummary`` for
        # the no-double-print invariant this raise relies on.
        raise _SyncInterruptedAfterSummary from None

    _emit_summary(formatter, colors, summary)
    rerun_options = "" if config is None else f" --file {shell_path(config)}"
    if not include_project:
        rerun_options += " --no-project"
    if include_worktrees:
        rerun_options += " --include-worktrees"
    with _on_stderr(formatter, colors):
        _emit_rerun_recipe(
            formatter,
            colors,
            timed_out_repos=timed_out_repos,
            timeout=repo_timeout,
            options=rerun_options,
        )
        for hint in sorted(login_hints):
            formatter.emit_text(f"{colors.info('→')} {hint}")

        # Surface the debug log path once, only when something went wrong, so the
        # user has a single post-mortem trail regardless of the failure mode.
        if summary.get("failed", 0) > 0 and has_content(log_file_path):
            formatter.emit_text(
                f"{colors.info('→')} Full debug log: "
                f"{colors.muted(str(PrivatePath(log_file_path)))}",
            )

    if exit_on_error and (unmatched_count > 0 or summary.get("failed", 0) > 0):
        formatter.finalize()
        _exit_on_error(parser)

    formatter.finalize()


@dataclasses.dataclass(slots=True)
class _WorkerDone:
    """Completion payload delivered from a parallel sync worker thread.

    Attributes
    ----------
    slot_id : int
        Worker slot index in ``0 .. effective_jobs - 1``.
    repo : ConfigDict
        Repository entry that completed or was interrupted.
    outcome : _SyncOutcome | None
        Watchdog synchronization outcome.
    worktrees : WorktreeSyncResult | None
        What happened to the worktrees that were reached, if any are configured.
    interrupted : bool
        Whether execution stopped on ``SIGINT`` or cancellation.
    fatal_exc : BaseException | None
        Unexpected exception raised inside the worker thread.
    """

    slot_id: int
    repo: ConfigDict
    outcome: _SyncOutcome | None = None
    worktrees: WorktreeSyncResult | None = None
    interrupted: bool = False
    fatal_exc: BaseException | None = None


def _make_sync_event(
    repo: ConfigDict,
) -> tuple[str, str, str, str, dict[str, JsonValue]]:
    repo_name = str(repo.get("name", "unknown"))
    repo_path = str(repo.get("path", "unknown"))
    workspace_label = str(repo.get("workspace_root", ""))
    display_repo_path = str(PrivatePath(repo_path))
    event = {"reason": "sync", **repo_fields(repo)}
    return repo_name, repo_path, workspace_label, display_repo_path, event


def _record_interrupted_repo(
    *,
    formatter: OutputFormatter,
    colors: Colors,
    summary: dict[str, int],
    event: dict[str, JsonValue],
    outcome: _SyncOutcome,
) -> None:
    summary["interrupted"] = summary.get("interrupted", 0) + 1
    event["status"] = "interrupted"
    if outcome.result is not None:
        event.update(sync_result_data(outcome.result))
    event["retained_recoveries"] = [
        sync_result_data(result) for result in outcome.retained_recoveries
    ]
    formatter.emit(event)
    label = repo_label(str(event["name"]), t.cast("str | None", event["alias"]))
    formatter.emit_text(
        f"{colors.warning('-')} Interrupted {colors.info(label)} "
        f"{colors.muted('→')} {event['path']}"
    )
    _emit_recoveries(formatter, outcome)


def _describe_move(
    before: WorkingCopyPosition | None,
    after: WorkingCopyPosition,
    working_copy: collections.abc.Mapping[str, t.Any] | None,
    changes: tuple[str, ...] = (),
) -> str:
    """Say what a sync did to a checkout.

    >>> old = WorkingCopyPosition("1f0c9d2ab4", "main", "branch", True)
    >>> new = dataclasses.replace(old, revision="77aa01c3de")
    >>> _describe_move(None, new, None)
    'cloned'
    >>> _describe_move(old, new, None)
    '1f0c9d2a → 77aa01c3'
    >>> _describe_move(old, old, {"branch": "main", "sync": {"drift": "keep"}})
    'left as it was, drift: keep'
    >>> tag = WorkingCopyPosition("77aa01c3de", "77aa01c3de", "commit", False)
    >>> _describe_move(new, tag, {"tag": "v1"})
    'main → 77aa01c3'
    >>> _describe_move(tag, tag, None)
    'not on a branch, so left at 77aa01c3'
    >>> _describe_move(old, new, None, ("discarded local changes",))
    'discarded local changes; 1f0c9d2a → 77aa01c3'
    >>> _describe_move(old, old, None, ("discarded local changes",))
    'discarded local changes'
    """
    if before is None:
        return "cloned"
    if changes:
        move = _describe_move(before, after, working_copy)
        return "; ".join([*changes, move][: None if move != "up to date" else -1])
    drift = (working_copy or {}).get("sync", {}).get("drift", "follow")
    if drift != "follow":
        return f"left as it was, drift: {drift}"
    old, new = (
        ref_label(t.cast("PositionDict", dataclasses.asdict(position)))
        for position in (before, after)
    )
    if old != new:
        return f"{old} → {new}"
    if before.revision != after.revision:
        return f"{before.revision[:8]} → {after.revision[:8]}"
    if after.ref_kind == "commit" and not working_copy:
        return f"not on a branch, so left at {new}"
    return "up to date"


def _record_repo_outcome(
    *,
    repo: ConfigDict,
    repo_name: str,
    repo_path: str,
    workspace_label: str,
    display_repo_path: str,
    event: dict[str, JsonValue],
    outcome: _SyncOutcome,
    formatter: OutputFormatter,
    colors: Colors,
    summary: dict[str, int],
    timed_out_repos: list[_TimedOutRepo],
    login_hints: set[str],
    is_human: bool,
    finish_indicator: collections.abc.Callable[[str | None], bool],
) -> bool:
    """Emit a completed repository's event and output; return ``True`` on failure."""
    label = repo_label(repo_name, repo.get("alias"))
    if outcome.result is not None:
        event.update(sync_result_data(outcome.result))
    if outcome.retained_recoveries:
        event["retained_recoveries"] = [
            sync_result_data(result) for result in outcome.retained_recoveries
        ]
    if outcome.changes:
        event["changes"] = list(outcome.changes)
    if outcome.left_commits:
        event["left_commits"] = [commit for commit, _ in outcome.left_commits]

    if outcome.status == "timed_out":
        summary["timed_out"] += 1
        summary["failed"] += 1
        timed_out_repos.append(
            _TimedOutRepo(
                name=repo_name,
                path=repo_path,
                workspace_root=workspace_label,
                duration=outcome.duration,
            ),
        )
        event["status"] = "timed_out"
        event["duration_ms"] = int(outcome.duration * 1000)
        if outcome.captured_output:
            event["details"] = hide_private(outcome.captured_output.strip())
        permanent = (
            f"{colors.warning('-')} Timed out {colors.info(label)} "
            f"after {colors.warning(f'{outcome.duration:.1f}s')} "
            f"{colors.muted('→')} {display_repo_path}"
        )
        wrote_final = finish_indicator(
            permanent if is_human and _one_terminal() else None
        )
        formatter.emit(event)
        with _on_stderr(formatter, colors):
            if not wrote_final:
                formatter.emit_text(permanent)
            _emit_recoveries(formatter, outcome)
        return True

    if outcome.status == "failed":
        summary["failed"] += 1
        err = outcome.error
        raw_err = (str(err).strip() if err is not None else "") or "unknown error"
        err_msg = hide_private(raw_err.removeprefix(f"Sync failed for {repo_name}: "))
        event["status"] = "error"
        event["error"] = err_msg
        if outcome.captured_output:
            event["details"] = hide_private(outcome.captured_output.strip())
        permanent = (
            f"{colors.error('✗')} Failed syncing {colors.info(label)}: "
            f"{colors.error(err_msg)}"
        )
        wrote_final = finish_indicator(
            permanent if is_human and _one_terminal() else None
        )
        formatter.emit(event)
        if is_human:
            log.debug("Failed syncing %s", repo_name)
        if log.isEnabledFor(logging.DEBUG) and err is not None:
            write_stderr(hide_private("".join(traceback.format_exception(err))))
        with _on_stderr(formatter, colors):
            if not wrote_final:
                formatter.emit_text(permanent)
            _emit_recoveries(formatter, outcome)
            if is_human:
                _emit_branch_error_guidance(
                    formatter,
                    colors,
                    repo=repo,
                    err_msg=err_msg,
                )
                if hint := _failure_hint(repo, err_msg):
                    formatter.emit_text(f"{colors.info('→')} {hint}")
                if hint := login_hint(raw_err):
                    login_hints.add(hint)
        return True

    summary["synced"] += 1
    event["status"] = "synced"
    permanent = (
        f"{colors.success('✓')} Synced {colors.info(label)} "
        f"{colors.muted('→')} {display_repo_path}"
    )
    if outcome.after is not None:
        before, after = outcome.before, outcome.after
        event["previous_revision"] = before.revision if before is not None else None
        event["revision"] = after.revision
        what = _describe_move(before, after, repo.get("working_copy"), outcome.changes)
        permanent += f" {colors.muted(f'({what})')}"
    wrote_final = finish_indicator(permanent if is_human else None)
    formatter.emit(event)
    if not wrote_final:
        formatter.emit_text(permanent)
    if left := outcome.left_commits:
        path = shell_path(display_repo_path)
        formatter.emit_text(
            f"  {colors.warning('⚠')} This {left_commits_text(list(left))}. To keep "
            f"{'it' if len(left) == 1 else 'them'}: "
            f"git -C {path} branch NAME {left[0][0][:8]}"
        )
    if outcome.drift:
        formatter.emit_text(f"  {colors.warning('⚠')} {outcome.drift} (drift: warn)")
    _emit_recoveries(formatter, outcome)
    return False


def _sync_repo_worktrees(
    repo: ConfigDict,
    *,
    yes: bool,
    repo_timeout: int,
    cancel_event: CancelFlag,
) -> tuple[WorktreeSyncResult | None, bool]:
    """Synchronize a repository's worktrees; return ``(result, interrupted)``."""
    worktrees_config = repo.get("worktrees")
    if not worktrees_config:
        return None, False
    try:
        return (
            sync_all_worktrees(
                pathlib.Path(repo["path"]),
                worktrees_config,
                expand_dir(pathlib.Path(str(repo.get("workspace_root", "")))),
                allow_discard=yes,
                repo_config=repo,
                timeout=repo_timeout,
                cancel_event=cancel_event,
            ),
            False,
        )
    except WorktreeInterrupted as error:
        return error.result, True


def _record_worktrees(
    repo: ConfigDict,
    result: WorktreeSyncResult | None,
    *,
    formatter: OutputFormatter,
    colors: Colors,
    summary: dict[str, int],
    login_hints: set[str],
) -> bool:
    """Emit a repository's worktrees; return ``True`` if one failed."""
    if result is None:
        return False
    for entry in result.entries:
        _emit_worktree_entry(entry, repo, formatter, colors)
        if hint := login_hint(entry.error or ""):
            login_hints.add(hint)
    failed = result.errors + result.blocked
    if interrupted := sum(entry.status == "interrupted" for entry in result.entries):
        summary["interrupted"] = summary.get("interrupted", 0) + interrupted
    summary["worktree_created"] = summary.get("worktree_created", 0) + result.created
    summary["worktree_updated"] = summary.get("worktree_updated", 0) + result.updated
    summary["worktree_failed"] = summary.get("worktree_failed", 0) + failed
    summary["failed"] += failed
    return failed > 0


def _run_sync_loop(
    *,
    found_repos: list[ConfigDict],
    formatter: OutputFormatter,
    colors: Colors,
    summary: dict[str, int],
    timed_out_repos: list[_TimedOutRepo],
    login_hints: set[str],
    progress_callback: ProgressCallback,
    finish_progress: collections.abc.Callable[[], None],
    is_human: bool,
    repo_timeout: int,
    exit_on_error: bool,
    include_worktrees: bool,
    indicator: SyncStatusIndicator,
    cancel_event: CancelFlag,
    yes: bool = False,
) -> None:
    """Iterate the repositories sequentially and drive the watchdog + indicator."""
    for repo in found_repos:
        repo_name, repo_path, workspace_label, display_repo_path, event = (
            _make_sync_event(repo)
        )
        summary["total"] += 1
        indicator.heartbeat()
        indicator.start_repo(repo_label(repo_name, repo.get("alias")))
        try:
            if include_worktrees:
                require_worktree_authorization(
                    repo.get("worktrees") or [], allow_discard=yes
                )
            try:
                outcome = _sync_repo_with_watchdog(
                    repo,
                    progress_callback=progress_callback,
                    timeout=repo_timeout,
                    is_human=is_human,
                    yes=yes,
                    cancel_event=cancel_event,
                )
            finally:
                finish_progress()
        except SyncInterrupted as error:
            indicator.stop_repo()
            _record_interrupted_repo(
                formatter=formatter,
                colors=colors,
                summary=summary,
                event=event,
                outcome=error.outcome,
            )
            raise
        except exc.VCSPullError as error:
            outcome = _SyncOutcome(status="failed", error=error)
        except BaseException:
            indicator.stop_repo()
            raise

        repo_failed = _record_repo_outcome(
            repo=repo,
            repo_name=repo_name,
            repo_path=repo_path,
            workspace_label=workspace_label,
            display_repo_path=display_repo_path,
            event=event,
            outcome=outcome,
            formatter=formatter,
            colors=colors,
            summary=summary,
            timed_out_repos=timed_out_repos,
            login_hints=login_hints,
            is_human=is_human,
            finish_indicator=indicator.stop_repo,
        )
        if cancel_event.is_set():
            raise KeyboardInterrupt
        if repo_failed:
            if exit_on_error:
                return
            continue

        if include_worktrees:
            worktrees, wt_interrupted = _sync_repo_worktrees(
                repo,
                yes=yes,
                repo_timeout=repo_timeout,
                cancel_event=cancel_event,
            )
            wt_failed = _record_worktrees(
                repo,
                worktrees,
                formatter=formatter,
                colors=colors,
                summary=summary,
                login_hints=login_hints,
            )
            if wt_interrupted or cancel_event.is_set():
                raise KeyboardInterrupt
            if exit_on_error and wt_failed:
                return


def _outer_checkouts_first(repos: list[ConfigDict]) -> list[ConfigDict]:
    """Order a checkout before the ones inside it, and keep the rest as listed.

    Cloning ``~/code/app/plugin`` creates ``~/code/app``, and ``git clone`` refuses
    a folder that has something in it.

    Examples
    --------
    >>> repos = [{"path": f"/code/{name}"} for name in ("app/plugin", "zlib", "app")]
    >>> [repo["path"] for repo in _outer_checkouts_first(repos)]
    ['/code/zlib', '/code/app', '/code/app/plugin']
    """
    paths = {pathlib.Path(repo["path"]) for repo in repos}
    return sorted(
        repos,
        key=lambda repo: len(paths.intersection(pathlib.Path(repo["path"]).parents)),
    )


def _run_sync_parallel(
    *,
    found_repos: list[ConfigDict],
    effective_jobs: int,
    formatter: OutputFormatter,
    colors: Colors,
    summary: dict[str, int],
    timed_out_repos: list[_TimedOutRepo],
    login_hints: set[str],
    is_human: bool,
    repo_timeout: int,
    exit_on_error: bool,
    include_worktrees: bool,
    indicator: SyncStatusIndicator,
    plain_write: collections.abc.Callable[[str], None] | None,
    cancel_event: CancelFlag,
    yes: bool = False,
) -> None:
    """Synchronize repositories concurrently using a ``SimpleQueue`` worker pool."""
    task_queue: queue.SimpleQueue[tuple[int, ConfigDict] | None] = queue.SimpleQueue()
    # A second Ctrl-C can discard whatever ``get()`` hands over before it is
    # assigned, so results stay in ``finished`` and the queue only wakes this thread.
    finished: list[_WorkerDone] = []
    wake_queue: queue.SimpleQueue[None] = queue.SimpleQueue()
    plain = [
        PlainProgress(plain_write)
        for _ in range(effective_jobs)
        if is_human and not indicator.enabled and plain_write is not None
    ]

    def _make_slot_progress(slot_id: int) -> ProgressCallback:
        if is_human and indicator.enabled:
            return lambda output, _ts: indicator.update_slot(slot_id, output)
        if plain:
            return plain[slot_id]
        return lambda _out, _ts: None

    def _flush_plain_slot(slot_id: int) -> None:
        if plain:
            plain[slot_id].finish()

    def _finish(done: _WorkerDone) -> None:
        finished.append(done)
        wake_queue.put(None)

    def _worker() -> None:
        while True:
            item = task_queue.get()
            if item is None:
                return
            slot_id, repo = item
            try:
                if include_worktrees:
                    require_worktree_authorization(
                        repo.get("worktrees") or [], allow_discard=yes
                    )
                outcome = _sync_repo_with_watchdog(
                    repo,
                    progress_callback=_make_slot_progress(slot_id),
                    timeout=repo_timeout,
                    is_human=is_human,
                    yes=yes,
                    cancel_event=cancel_event,
                )
                worktrees = None
                if include_worktrees and outcome.status == "synced" and not stopping:
                    worktrees, wt_interrupted = _sync_repo_worktrees(
                        repo,
                        yes=yes,
                        repo_timeout=repo_timeout,
                        cancel_event=cancel_event,
                    )
                    if wt_interrupted and not cancel_event.is_set():
                        cancel_event.set()
            except SyncInterrupted as err:
                _finish(
                    _WorkerDone(
                        slot_id=slot_id,
                        repo=repo,
                        outcome=err.outcome,
                        interrupted=True,
                    )
                )
            except exc.VCSPullError as err:
                _finish(
                    _WorkerDone(
                        slot_id=slot_id,
                        repo=repo,
                        outcome=_SyncOutcome(status="failed", error=err),
                    )
                )
            except BaseException as err:
                _finish(
                    _WorkerDone(
                        slot_id=slot_id,
                        repo=repo,
                        fatal_exc=err,
                    )
                )
            else:
                _finish(
                    _WorkerDone(
                        slot_id=slot_id,
                        repo=repo,
                        outcome=outcome,
                        worktrees=worktrees,
                    )
                )

    threads = [
        threading.Thread(
            target=_worker,
            daemon=True,
            name=f"vcspull-sync-worker-{idx}",
        )
        for idx in range(effective_jobs)
    ]
    for thread in threads:
        thread.start()

    waiting = collections.deque(found_repos)
    idle_slots = collections.deque(range(effective_jobs))
    syncing: set[pathlib.Path] = set()
    dispatched = 0
    handled = 0
    stopping = False

    def _dispatch() -> None:
        """Fill idle slots; a checkout waits for the one that it is inside."""
        nonlocal dispatched
        while waiting and idle_slots:
            path = pathlib.Path(waiting[0]["path"])
            if not syncing.isdisjoint(path.parents):
                return
            repo = waiting.popleft()
            slot_id = idle_slots.popleft()
            syncing.add(path)
            repo_name = str(repo.get("name", "unknown"))
            summary["total"] += 1
            indicator.heartbeat()
            indicator.start_slot(slot_id, repo_label(repo_name, repo.get("alias")))
            task_queue.put((slot_id, repo))
            dispatched += 1

    interrupted = False
    pending_fatal: BaseException | None = None
    try:
        _dispatch()
        while handled < dispatched:
            while handled == len(finished) and not cancel_event.is_set():
                try:
                    wake_queue.get(timeout=0.2)
                except queue.Empty:
                    indicator.heartbeat()
            if cancel_event.is_set():
                interrupted = True
                break

            done = finished[handled]
            handled += 1
            _flush_plain_slot(done.slot_id)

            if done.fatal_exc is not None:
                indicator.finish_slot(done.slot_id)
                if isinstance(done.fatal_exc, KeyboardInterrupt):
                    interrupted = True
                    break
                pending_fatal = done.fatal_exc
                break

            assert done.outcome is not None
            repo_name, repo_path, workspace_label, display_repo_path, event = (
                _make_sync_event(done.repo)
            )

            if done.interrupted:
                indicator.finish_slot(done.slot_id)
                _record_interrupted_repo(
                    formatter=formatter,
                    colors=colors,
                    summary=summary,
                    event=event,
                    outcome=done.outcome,
                )
                interrupted = True
                break

            repo_failed = _record_repo_outcome(
                repo=done.repo,
                repo_name=repo_name,
                repo_path=repo_path,
                workspace_label=workspace_label,
                display_repo_path=display_repo_path,
                event=event,
                outcome=done.outcome,
                formatter=formatter,
                colors=colors,
                summary=summary,
                timed_out_repos=timed_out_repos,
                login_hints=login_hints,
                is_human=is_human,
                finish_indicator=functools.partial(indicator.finish_slot, done.slot_id),
            )
            wt_failed = _record_worktrees(
                done.repo,
                done.worktrees,
                formatter=formatter,
                colors=colors,
                summary=summary,
                login_hints=login_hints,
            )
            if exit_on_error and (repo_failed or wt_failed):
                stopping = True

            syncing.discard(pathlib.Path(done.repo["path"]))
            idle_slots.append(done.slot_id)
            if not stopping and not cancel_event.is_set():
                _dispatch()
    except KeyboardInterrupt:
        interrupted = True
    finally:
        draining = interrupted or pending_fatal is not None
        if draining:
            if not cancel_event.is_set():
                cancel_event.set()
            indicator.close()
        for _ in threads:
            task_queue.put(None)
        if draining:
            while True:
                # Read before ``finished``: a worker adds its result, then ends.
                running = any(thread.is_alive() for thread in threads)
                if handled == len(finished):
                    if not running:
                        break
                    with contextlib.suppress(queue.Empty, KeyboardInterrupt):
                        wake_queue.get(timeout=0.1)
                    continue
                done = finished[handled]
                handled += 1
                _flush_plain_slot(done.slot_id)
                indicator.finish_slot(done.slot_id)
                if done.fatal_exc is not None:
                    if pending_fatal is None and not isinstance(
                        done.fatal_exc, KeyboardInterrupt
                    ):
                        pending_fatal = done.fatal_exc
                    continue
                assert done.outcome is not None
                repo_name, repo_path, workspace_label, display_repo_path, event = (
                    _make_sync_event(done.repo)
                )
                if done.interrupted:
                    _record_interrupted_repo(
                        formatter=formatter,
                        colors=colors,
                        summary=summary,
                        event=event,
                        outcome=done.outcome,
                    )
                else:
                    _record_repo_outcome(
                        repo=done.repo,
                        repo_name=repo_name,
                        repo_path=repo_path,
                        workspace_label=workspace_label,
                        display_repo_path=display_repo_path,
                        event=event,
                        outcome=done.outcome,
                        formatter=formatter,
                        colors=colors,
                        summary=summary,
                        timed_out_repos=timed_out_repos,
                        login_hints=login_hints,
                        is_human=is_human,
                        finish_indicator=lambda _line: False,
                    )
                    _record_worktrees(
                        done.repo,
                        done.worktrees,
                        formatter=formatter,
                        colors=colors,
                        summary=summary,
                        login_hints=login_hints,
                    )
        for thread in threads:
            thread.join(timeout=1.0)

    if pending_fatal is not None:
        raise pending_fatal
    if interrupted:
        raise KeyboardInterrupt


def _one_terminal() -> bool:
    """Return whether errors and other output appear on a terminal together."""
    return all(stream.isatty() for stream in (sys.stdout, sys.stderr))


def _on_stderr(
    formatter: OutputFormatter, colors: Colors
) -> contextlib.AbstractContextManager[None]:
    """Send text about a failure to standard error, so that ``> file`` still shows it.

    On one terminal it stays with the other lines, which the live display writes.
    """
    if _one_terminal():
        return contextlib.nullcontext()
    colored = Colors(colors.mode, sys.stderr).enabled

    def sink(text: str) -> None:
        write_stderr(text if colored else strip_colors(text))

    return formatter.redirect_text(sink)


def _emit_recoveries(formatter: OutputFormatter, outcome: _SyncOutcome) -> None:
    """Report each known token once, even when interruption inspection fails."""
    for line in format_recovery_lines(outcome.result, outcome.retained_recoveries):
        formatter.emit_text(line)


def _emit_recovery_note(formatter: OutputFormatter, result: SyncResult | None) -> None:
    """Show retained material after a sync succeeds or fails."""
    for line in format_recovery_lines(result):
        formatter.emit_text(line)


def _emit_summary(
    formatter: OutputFormatter,
    colors: Colors,
    summary: dict[str, int],
) -> None:
    """Emit the structured summary event and optional human-readable text."""
    formatter.emit(t.cast("JsonObject", {"reason": "summary", **summary}))
    if formatter.mode == OutputMode.HUMAN:
        previewed = summary.get("previewed", 0)
        unmatched = summary.get("unmatched", 0)
        timed_out = summary.get("timed_out", 0)
        parts = [
            (
                f"\n{colors.info('Summary:')} "
                f"{colors.info(str(summary['total']))} repos, "
                f"{colors.success(str(summary['synced']))} synced, "
                f"{colors.error(str(summary['failed']))} failed"
            ),
        ]
        if timed_out > 0:
            parts.append(
                f", {colors.warning(str(timed_out))} timed out",
            )
        if interrupted := summary.get("interrupted", 0):
            parts.append(f", {colors.warning(str(interrupted))} interrupted")
        if previewed > 0:
            parts.append(
                f", {colors.warning(str(previewed))} previewed",
            )
        if unmatched > 0:
            parts.append(
                f", {colors.warning(str(unmatched))} unmatched",
            )
        if skipped := summary.get("skipped", 0):
            parts.append(f", {colors.muted(str(skipped))} skipped")
        wt_created = summary.get("worktree_created", 0)
        wt_updated = summary.get("worktree_updated", 0)
        wt_failed = summary.get("worktree_failed", 0)
        if wt_created or wt_updated or wt_failed:
            wt_parts = []
            if wt_created:
                wt_parts.append(f"{colors.success(str(wt_created))} created")
            if wt_updated:
                wt_parts.append(f"{colors.warning(str(wt_updated))} updated")
            if wt_failed:
                wt_parts.append(f"{colors.error(str(wt_failed))} failed")
            parts.append(
                f"; worktrees: {', '.join(wt_parts)}",
            )
        formatter.emit_text("".join(parts))


def progress_cb(output: str, timestamp: dt.datetime) -> None:
    """CLI Progress callback for command."""
    write_stdout(output)


def guess_vcs(url: str) -> VCSLiteral | None:
    """Guess the VCS from a URL."""
    vcs_matches = match_vcs_url(url)

    return vcs_matches[0] if len(vcs_matches) == 1 else None


class SyncFailedError(exc.VCSPullError):
    """Retain native outcomes and recovery identity when synchronization fails.

    Attributes
    ----------
    repo_name : str
        Configured display name or fallback URL of the failed repository.
    result : SyncResult
        Structured synchronization outcome, including recovery metadata.
    errors : str
        Semicolon-delimited ``step: message`` summary of recorded errors.
    """

    def __init__(self, repo_name: str, result: SyncResult) -> None:
        self.repo_name = repo_name
        self.result = result
        self.errors = "; ".join(
            f"{error.step}: {error.message}" for error in result.errors
        )
        message = f"Sync failed for {repo_name}"
        if self.errors:
            message = f"{message}: {self.errors}"
        super().__init__(message)


def update_repo(
    repo_dict: t.Any,
    progress_callback: ProgressCallback | None = None,
    *,
    yes: bool = False,
) -> SyncExecution:
    """Synchronize a single repository."""
    _, repo_dict = migrate_repo_entry(copy.deepcopy(repo_dict))
    target, policy = checkout_settings(repo_dict.get("working_copy"))
    require_discard_authorization(policy, allow_discard=yes)
    url = repo_dict.get("url", repo_dict.get("pip_url"))
    vcs = repo_dict.get("vcs") or guess_vcs(url=url)
    if vcs is None:
        raise CouldNotGuessVCSFromURL(repo_url=url)

    repo_path = _get_repo_path(repo_dict)
    if obstacle := find_obstacle(repo_path, vcs):
        # svn would check out into the folder, and git would name its own reasons.
        raise exc.VCSPullError(obstacle)
    follow = policy.drift == "follow"
    changes = [change.done() for change in remote_changes(repo_dict)] if follow else []
    if vcs != "svn":
        repo_dict["remotes"] = settle_remotes({**repo_dict, "vcs": vcs})
    r = create_sync_project(
        repo_dict, vcs=vcs, progress_callback=progress_callback or progress_cb
    )
    before = read_position(r)
    if before and follow and policy.dirty == "discard" and r.is_dirty():
        changes.append("discarded local changes")
    if isinstance(r, GitSync) and target is not None:
        if not (repo_path / ".git").exists() and r.options.depth:
            r.obtain()
            policy = dataclasses.replace(policy, drift="follow")
        if (repo_path / ".git").exists() and policy.drift == "follow":
            fetch_shallow_target(r, target)
    with tracking_new_branches(r, target):
        result = (
            r.update_repo(set_remotes=True, target=target, policy=policy)
            if vcs == "git"
            else r.update_repo(target=target, policy=policy)
        )
    release_restored(r, result)
    if not result.ok:
        repo_name = str(repo_dict.get("name", repo_dict.get("url", "unknown")))
        raise SyncFailedError(repo_name=repo_name, result=result)
    return SyncExecution(
        project=r,
        result=result,
        before=before,
        after=read_position(r),
        changes=tuple(changes),
    )
