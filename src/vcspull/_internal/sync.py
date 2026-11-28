"""Shared checkout settings and sync outcomes for CLI commands."""

from __future__ import annotations

import collections.abc
import dataclasses
import datetime
import typing as t

from libvcs import BaseSync, RecoveryToken, SyncPolicy, SyncResult, SyncTarget
from libvcs._internal.shortcuts import create_project
from libvcs._internal.types import VCSLiteral
from libvcs.sync.git import GitOptions, GitRemote
from libvcs.sync.hg import HgOptions
from libvcs.sync.svn import SvnOptions

from vcspull import exc
from vcspull._internal.private_path import PrivatePath
from vcspull.validator import validate_working_copy


@dataclasses.dataclass(frozen=True, slots=True)
class SyncExecution:
    """Keep the backend instance and its complete synchronization result.

    Attributes
    ----------
    project : BaseSync
        Constructed libvcs synchronization backend for the repository.
    result : SyncResult
        Completed synchronization outcome, including recovery metadata.
    """

    project: BaseSync
    result: SyncResult


def create_sync_project(
    repo: collections.abc.Mapping[str, t.Any],
    *,
    vcs: VCSLiteral,
    progress_callback: collections.abc.Callable[[str, datetime.datetime], None]
    | None = None,
) -> BaseSync:
    """Construct a typed backend without accessing or changing its checkout."""
    options_type = {"git": GitOptions, "hg": HgOptions, "svn": SvnOptions}[vcs]
    arguments: dict[str, t.Any] = {
        "url": repo.get("url", repo.get("pip_url", str(repo["path"]))),
        "path": repo["path"],
        "options": options_type(**repo.get(vcs, {})),
        "progress_callback": progress_callback,
    }
    if "remotes" in repo:
        arguments["remotes"] = repo["remotes"]
        if vcs == "hg":
            arguments["remotes"] = {
                name: {"fetch_url": remote.fetch_url, "push_url": remote.push_url}
                if isinstance(remote, GitRemote)
                else remote
                for name, remote in repo["remotes"].items()
            }
    return create_project(vcs=vcs, **arguments)


def checkout_settings(
    config: collections.abc.Mapping[str, t.Any] | None, *, worktree: bool = False
) -> tuple[SyncTarget | None, SyncPolicy]:
    """Translate a validated checkout without collapsing its selector kind.

    >>> target, policy = checkout_settings({"tag": "v1", "sync": {"drift": "keep"}})
    >>> target.tag, policy.drift
    ('v1', 'keep')
    >>> checkout_settings(None)
    (None, SyncPolicy(drift='follow', dirty='abort'))
    """
    if config is None:
        return None, SyncPolicy()
    values = dict(config)
    validate_working_copy(values, worktree=worktree)
    target = SyncTarget(
        **{
            key: values[key]
            for key in ("branch", "tag", "commit", "rev", "remote")
            if key in values
        }
    )
    return target, SyncPolicy(**values.get("sync", {}))


def sync_result_data(result: SyncResult) -> dict[str, t.Any]:
    """Serialize recovery identity and outcomes without exception objects.

    >>> sync_result_data(SyncResult())["preservation_state"]
    'not-needed'
    """
    return {
        "update_state": result.update_state,
        "preservation_state": result.preservation_state,
        "recovery": dataclasses.asdict(result.recovery) if result.recovery else None,
        "conflicts": [dataclasses.asdict(conflict) for conflict in result.conflicts],
        "errors": [
            {"step": error.step, "message": error.message} for error in result.errors
        ],
    }


def format_recovery_lines(
    primary: SyncResult | None,
    retained: collections.abc.Sequence[SyncResult] = (),
) -> list[str]:
    """Render deduplicated recovery, conflict, and inspection lines.

    >>> token = RecoveryToken("tok-1", "git", "/tmp/store/tok-1")
    >>> res = SyncResult(
    ...     recovery=token,
    ...     update_state="completed",
    ...     preservation_state="restored",
    ... )
    >>> format_recovery_lines(res)
    ['Update: completed; local changes: restored', 'Recovery retained (git): tok-1 ...']
    """
    lines: list[str] = []
    if primary is not None:
        lines.extend(
            f"Recovery inspection: {error.message}"
            for error in primary.errors
            if error.step == "recovery-inspection"
        )
    seen: set[RecoveryToken] = set()
    for result in (primary, *retained):
        if result is None or result.recovery is None or result.recovery in seen:
            continue
        token = result.recovery
        seen.add(token)
        lines.append(
            f"Update: {result.update_state}; local changes: {result.preservation_state}"
        )
        lines.extend(
            f"Conflict: {conflict.path} ({conflict.reason})"
            for conflict in result.conflicts
        )
        lines.append(
            f"Recovery retained ({token.backend}): {token.id} "
            f"at {PrivatePath(token.location)}"
        )
    return lines


def require_discard_authorization(policy: SyncPolicy, *, allow_discard: bool) -> None:
    """Require explicit invocation consent before constructing a discard backend."""
    if policy.dirty == "discard" and not allow_discard:
        message = "dirty: discard requires --yes before synchronization"
        raise exc.VCSPullException(message)
