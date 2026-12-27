"""Shared checkout settings and sync outcomes for CLI commands."""

from __future__ import annotations

import collections.abc
import dataclasses
import datetime as dt
import os
import pathlib
import re
import subprocess
import typing as t
import urllib.parse

from libvcs import (
    BaseSync,
    RecoveryToken,
    SyncPolicy,
    SyncResult,
    SyncTarget,
    WorkingCopyPosition,
    exc as vcs_exc,
)
from libvcs._internal.shortcuts import create_project
from libvcs._internal.types import VCSLiteral
from libvcs.sync.git import GitOptions, GitRemote, GitSync
from libvcs.sync.hg import HgOptions, HgSync
from libvcs.sync.svn import SvnOptions

from vcspull import exc
from vcspull._internal.private_path import PrivatePath, hide_private, mask_passwords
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
    before : WorkingCopyPosition | None
        Where the checkout was, or ``None`` if the sync created it.
    after : WorkingCopyPosition | None
        Where the checkout is now, or ``None`` if that could not be read.
    """

    project: BaseSync
    result: SyncResult
    before: WorkingCopyPosition | None = None
    after: WorkingCopyPosition | None = None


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


def read_position(project: BaseSync) -> WorkingCopyPosition | None:
    """Return where a checkout is, or ``None`` without one that can be read."""
    if not (project.path / f".{project.bin_name}").exists():
        # Git would answer for a checkout that the folder lies in.
        return None
    try:
        return project.get_position()
    except (OSError, ValueError, vcs_exc.LibVCSException):
        return None


@dataclasses.dataclass(frozen=True, slots=True)
class RemoteChange:
    """A remote URL that ``sync`` writes to an existing checkout.

    Attributes
    ----------
    name : str
        Remote name, such as ``origin``. Empty for Subversion, which has none.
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
    >>> str(RemoteChange("", "svn://e.com/branches/x", "svn://e.com/trunk"))
    'switch from svn://e.com/branches/x to svn://e.com/trunk'
    """

    name: str
    old: str | None
    new: str
    push: bool = False

    def __str__(self) -> str:
        """Describe the change with passwords masked."""
        old, new = mask_passwords(self.old or ""), mask_passwords(self.new)
        if self.old is None:
            return f"add remote {self.name} {new}"
        if not self.name:
            return f"switch from {old} to {new}"
        what = f"push URL of {self.name}" if self.push else self.name
        return f"change {what} from {old} to {new}"


def _clean_hg_url(url: str) -> str:
    """Drop the prefix that marks a Mercurial URL in the configuration."""
    return url.removeprefix("hg+")


def _git_urls(project: GitSync) -> dict[str, tuple[str, str]]:
    """Return the stored fetch and push URL of each remote in a Git checkout.

    The push URL is empty for a remote without ``pushurl``.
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
    return {name: (url, push.get(name, "")) for name, url in fetch.items()}


def _read_remotes(
    repo: collections.abc.Mapping[str, t.Any],
) -> tuple[VCSLiteral, dict[str, tuple[str, str]]] | None:
    """Return the fetch and push URL of each remote in a Git or Mercurial checkout."""
    path = pathlib.Path(repo["path"])
    if (path / ".git").exists():
        project = create_sync_project(repo, vcs="git")
        assert isinstance(project, GitSync)
        return "git", _git_urls(project)
    if (path / ".hg").exists():
        project = create_sync_project(repo, vcs="hg")
        assert isinstance(project, HgSync)
        return "hg", {
            name: (remote.fetch_url, remote.push_url or "")
            for name, remote in project.get_remotes().items()
        }
    return None


def _clean_url(url: str, vcs: VCSLiteral) -> str:
    """Drop the prefix that names the VCS in the configuration."""
    return GitSync.chomp_protocol(url) if vcs == "git" else _clean_hg_url(url)


def settle_remotes(
    repo: collections.abc.Mapping[str, t.Any],
) -> dict[str, GitRemote]:
    """Return the remotes to write, leaving alone what only the checkout sets.

    A remote whose configured push URL is its fetch URL asks for no separate one.
    Its push URL is then empty, which keeps ``remote.origin.pushurl`` and
    ``pushInsteadOf`` as the user set them. A push URL that only repeats the old
    fetch URL is no choice of the user, so it moves along with a new one.
    """
    url = str(repo.get("url", repo.get("pip_url", repo["path"])))
    vcs, stored = _read_remotes(repo) or (repo.get("vcs") or "git", {})
    main = "default" if vcs == "hg" else "origin"
    remotes = {main: GitRemote(main, url, url), **(repo.get("remotes") or {})}

    settled: dict[str, GitRemote] = {}
    for name, remote in remotes.items():
        if isinstance(remote, str):
            remote = GitRemote(name, remote, remote)
        if isinstance(remote, GitRemote):
            remote = dataclasses.asdict(remote)
        fetch = _clean_url(remote["fetch_url"], vcs)
        push = _clean_url(remote["push_url"] or remote["fetch_url"], vcs)
        if push == fetch:
            old_fetch, old_push = stored.get(name, (fetch, ""))
            if old_push and old_push != old_fetch:
                push = old_push
            # Git needs a push URL only to replace one that repeats the old URL.
            if vcs == "git" and (push != fetch or old_push in {"", fetch}):
                push = ""
        settled[name] = GitRemote(name, fetch, push)
    return settled


def remote_changes(repo: collections.abc.Mapping[str, t.Any]) -> list[RemoteChange]:
    """Return the remote URLs that ``sync`` writes when it updates a checkout.

    The result is empty for a missing checkout. Whether ``sync`` gets as far as
    writing them depends on the checkout policy.
    """
    if (pathlib.Path(repo["path"]) / ".svn").exists():
        project = create_sync_project(repo, vcs="svn")
        old, new = project.get_position().ref_name, project.url.rstrip("/")
        same = urllib.parse.unquote(old) == urllib.parse.unquote(new)
        return [] if same else [RemoteChange("", old, new)]
    current = _read_remotes(repo)
    if current is None:
        return []
    changes = []
    for name, remote in settle_remotes(repo).items():
        old_fetch, old_push = current[1].get(name, (None, None))
        if remote.fetch_url != old_fetch:
            changes.append(RemoteChange(name, old_fetch, remote.fetch_url))
        push, old_push = remote.push_url, old_push or old_fetch
        pushes_elsewhere = push != remote.fetch_url or old_push != old_fetch
        if push and old_push not in {None, push} and pushes_elsewhere:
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
            {"step": error.step, "message": hide_private(error.message)}
            for error in result.errors
        ],
    }


#: The states of local changes that libvcs has put in a stash.
_STASHED: t.Final = frozenset({"restored", "conflicted"})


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
    ['Update: completed; local changes: restored', \
'Recovery retained (git): tok-1 at /tmp/store/tok-1', \
"→ 'git stash list' keeps a copy of them, libvcs:tok-1, until you drop it."]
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
        if token.backend == "git" and result.preservation_state in _STASHED:
            lines.append(
                f"→ 'git stash list' keeps a copy of them, libvcs:{token.id}, "
                "until you drop it."
            )
    return lines


def require_discard_authorization(policy: SyncPolicy, *, allow_discard: bool) -> None:
    """Require explicit invocation consent before constructing a discard backend."""
    if policy.dirty == "discard" and not allow_discard:
        message = "dirty: discard requires --yes before synchronization"
        raise exc.VCSPullError(message)


#: What ``.git`` holds while a command that sync won't interrupt is unfinished.
_UNFINISHED_GIT: t.Final = {
    "index.lock": "another git command is running",
    "MERGE_HEAD": "merge in progress",
    "CHERRY_PICK_HEAD": "cherry-pick in progress",
    "REVERT_HEAD": "revert in progress",
    "rebase-merge": "rebase in progress",
    "rebase-apply": "rebase in progress",
    "sequencer": "cherry-pick or revert in progress",
}


def unfinished_git_command(repo_path: pathlib.Path) -> str | None:
    """Return the git command that a checkout is in the middle of."""
    git_dir = repo_path / ".git"
    for name, text in _UNFINISHED_GIT.items():
        if (git_dir / name).exists():
            return text
    return None


#: The folder, or in a git worktree the file, that makes a folder a checkout.
_METADATA: t.Final = frozenset({".git", ".hg", ".svn"})


def find_inner_checkout(repo_path: pathlib.Path) -> pathlib.Path | None:
    """Return a checkout inside *repo_path* that isn't one of its git submodules.

    libvcs refuses to sync a checkout with another one inside it, ignored or not.
    """
    submodules: set[pathlib.Path] | None = None
    for folder, dirs, files in os.walk(repo_path):
        path = pathlib.Path(folder)
        found = _METADATA.intersection(dirs) or _METADATA.intersection(files)
        if path != repo_path and found:
            if submodules is None:
                submodules = _submodule_paths(repo_path)
            if path not in submodules:
                return path
            dirs.clear()
        dirs[:] = sorted(set(dirs) - _METADATA)
    return None


def _submodule_paths(repo_path: pathlib.Path) -> set[pathlib.Path]:
    """Return where the submodules of a git checkout are."""
    try:
        listing = subprocess.run(
            ["git", "ls-files", "--stage", "-z"],
            cwd=repo_path,
            capture_output=True,
            text=True,
            errors="surrogateescape",
            check=True,
        ).stdout
    except (subprocess.CalledProcessError, OSError):
        return set()
    return {
        repo_path / entry.partition("\t")[2]
        for entry in listing.split("\0")
        if entry.startswith("160000 ")
    }
