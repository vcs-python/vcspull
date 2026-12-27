"""Shared checkout settings and sync outcomes for CLI commands."""

from __future__ import annotations

import collections.abc
import dataclasses
import datetime as dt
import os
import pathlib
import re
import typing as t

from libvcs import BaseSync, RecoveryToken, SyncPolicy, SyncResult, SyncTarget
from libvcs._internal.shortcuts import create_project
from libvcs._internal.types import VCSLiteral
from libvcs.sync.git import GitOptions, GitRemote, GitSync
from libvcs.sync.hg import HgOptions, HgSync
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
    progress_callback: collections.abc.Callable[[str, dt.datetime], None] | None = None,
) -> BaseSync:
    """Construct a typed backend without accessing or changing its checkout."""
    url = str(repo.get("url", repo.get("pip_url", repo["path"])))
    if vcs == "svn":
        # vcspull's prefix names the VCS; to svn it is a tunnel, as in svn+ssh.
        url = re.sub(r"^svn\+(?=(?:https?|file|svn)://)", "", url)
    options_type = {"git": GitOptions, "hg": HgOptions, "svn": SvnOptions}[vcs]
    arguments: dict[str, t.Any] = {
        "url": url,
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


@dataclasses.dataclass(frozen=True, slots=True)
class RemoteChange:
    """A remote URL that ``sync`` writes to an existing checkout.

    Attributes
    ----------
    name : str
        Remote name, such as ``origin``.
    old : str | None
        URL in the checkout; ``None`` when the remote is missing there.
    new : str
        Configured URL.
    push : bool
        Whether only the push URL differs.

    Examples
    --------
    >>> str(RemoteChange("origin", "https://e.com/a.git", "https://e.com/b.git"))
    'change origin from https://e.com/a.git to https://e.com/b.git'
    >>> str(RemoteChange("fork", None, "https://me:token@e.com/a.git"))
    'add remote fork https://me:***@e.com/a.git'
    """

    name: str
    old: str | None
    new: str
    push: bool = False

    def __str__(self) -> str:
        """Describe the change with passwords masked."""
        old, new = (
            re.sub(r"(?<=://)([^/@:]*):[^/@]*@", r"\1:***@", url or "")
            for url in (self.old, self.new)
        )
        if self.old is None:
            return f"add remote {self.name} {new}"
        what = f"push URL of {self.name}" if self.push else self.name
        return f"change {what} from {old} to {new}"


def _clean_hg_url(url: str) -> str:
    """Drop the prefix that marks a Mercurial URL in the configuration."""
    return url.removeprefix("hg+")


def _git_urls(project: GitSync) -> dict[str, tuple[str, str]]:
    """Return the stored fetch and push URL of each remote in a Git checkout.

    ``GitSync.get_remotes`` returns URLs after ``insteadOf`` rewrites. ``sync``
    does not store those, so a comparison with them would never settle.
    ``GIT_CONFIG`` would make ``git config`` read another file.
    """
    pattern = r"^remote\..*\.(url|pushurl)$"
    listing = project.cmd.run(
        ["config", "--get-regexp", pattern],
        env={key: value for key, value in os.environ.items() if key != "GIT_CONFIG"},
        check_returncode=False,
    )
    fetch: dict[str, str] = {}
    push: dict[str, str] = {}
    for name, key, url in re.findall(
        r"^remote\.(.+?)\.(url|pushurl) (.*)$", listing, re.MULTILINE
    ):
        (fetch if key == "url" else push).setdefault(name, url)
    return {name: (url, push.get(name, url)) for name, url in fetch.items()}


def remote_changes(repo: collections.abc.Mapping[str, t.Any]) -> list[RemoteChange]:
    """Return the remote URLs that ``sync`` writes when it updates a checkout.

    The result is empty for a missing checkout and for Subversion. Whether
    ``sync`` gets as far as writing them depends on the checkout policy.
    """
    path = pathlib.Path(repo["path"])
    remotes: dict[str, GitRemote] = dict(repo.get("remotes") or {})
    clean: collections.abc.Callable[[str], str]
    if (path / ".git").exists():
        project = create_sync_project(repo, vcs="git")
        assert isinstance(project, GitSync)
        clean = project.chomp_protocol
        current = _git_urls(project)
        remotes.setdefault("origin", GitRemote("origin", project.url, project.url))
    elif (path / ".hg").exists():
        project = create_sync_project(repo, vcs="hg")
        assert isinstance(project, HgSync)
        clean = _clean_hg_url
        current = {
            name: (remote.fetch_url, remote.push_url or remote.fetch_url)
            for name, remote in project.get_remotes().items()
        }
        push_url = current.get("default", ("", ""))[1]
        remotes.setdefault("default", GitRemote("default", project.url, push_url))
    else:
        return []

    changes = []
    for name, remote in remotes.items():
        fetch, push = clean(remote.fetch_url), clean(remote.push_url or "")
        old_fetch, old_push = current.get(name, (None, None))
        if fetch != old_fetch:
            changes.append(RemoteChange(name, old_fetch, fetch))
        separate_push = old_push != old_fetch or push != fetch
        if old_push is not None and push not in {"", old_push} and separate_push:
            changes.append(RemoteChange(name, old_push, push, push=True))
    return changes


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
        raise exc.VCSPullError(message)
