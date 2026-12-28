"""Shared checkout settings and sync outcomes for CLI commands."""

from __future__ import annotations

import collections.abc
import contextlib
import dataclasses
import datetime as dt
import functools
import logging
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

log = logging.getLogger(__name__)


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
    changes : tuple[str, ...]
        What else the sync changed, such as ``changed origin from … to …``.
    """

    project: BaseSync
    result: SyncResult
    before: WorkingCopyPosition | None = None
    after: WorkingCopyPosition | None = None
    changes: tuple[str, ...] = ()


def login_hint(error: str) -> str | None:
    """Return what to do if *error* says that SSH could not log in.

    vcspull runs SSH without a terminal, so it fails where it would ask a question.
    The answer repeats nothing from *error*, because the server may have written it.
    For a host key that has changed, SSH itself says what to do.

    Examples
    --------
    >>> print(login_hint("git@example.com: Permission denied (publickey)."))
    SSH could not log in, and it can't ask for a passphrase here. If your key has one,
    load it with ssh-add, then try again.
    >>> print(login_hint("Host key verification failed."))
    SSH does not know the server yet, and it can't ask here if you trust it. Connect
    to it once with ssh, and compare the fingerprint before you accept it.
    >>> print(login_hint("rsync: Permission denied (13)"))
    None
    """
    if re.search(r"Permission denied \((publickey|password|keyboard|gssapi)", error):
        return (
            "SSH could not log in, and it can't ask for a passphrase here. If your key "
            "has one, load it with ssh-add, then try again."
        )
    if "Host key verification failed" in error and not re.search(
        "HAS CHANGED|strict checking|revoked", error, re.IGNORECASE
    ):
        return (
            "SSH does not know the server yet, and it can't ask here if you trust it. "
            "Connect to it once with ssh, and compare the fingerprint before you "
            "accept it."
        )
    return None


def create_sync_project(
    repo: collections.abc.Mapping[str, t.Any],
    *,
    vcs: VCSLiteral,
    progress_callback: collections.abc.Callable[[str, dt.datetime], None] | None = None,
) -> BaseSync:
    """Construct a typed backend without accessing or changing its checkout.

    libvcs refuses a path with a symbolic link in it, so it gets the resolved one.
    """
    url = str(repo.get("url", repo.get("pip_url", repo["path"])))
    if vcs == "svn":
        # vcspull's prefix names the VCS; to svn it is a tunnel, as in svn+ssh.
        url = re.sub(r"^svn\+(?=(?:https?|file|svn)://)", "", url)
    options_type = {"git": GitOptions, "hg": HgOptions, "svn": SvnOptions}[vcs]
    arguments: dict[str, t.Any] = {
        "url": url,
        "path": real_destination(repo["path"], repo),
        "options": options_type(**repo.get(vcs, {})),
        "progress_callback": progress_callback,
    }
    if "remotes" in repo:
        arguments["remotes"] = repo["remotes"]
    if vcs == "hg":
        if "remotes" in repo:
            arguments["remotes"] = {
                name: {"fetch_url": remote.fetch_url, "push_url": remote.push_url}
                if isinstance(remote, GitRemote)
                else remote
                for name, remote in repo["remotes"].items()
            }
        return _HgSync(**arguments)
    if vcs == "git":
        return _GitSync(**arguments)
    return create_project(vcs=vcs, **arguments)


class _GitSync(GitSync):
    """Git, with ``rev`` finding a branch that only the remote has.

    libvcs looks for ``rev: docs`` among local branches, and so finds only the
    default branch in a new clone.
    """

    def resolve_target(self, target: SyncTarget | None = None) -> WorkingCopyPosition:
        """Resolve *target* locally."""
        try:
            return super().resolve_target(target)
        except vcs_exc.CommandError:
            if target is None or not isinstance(target.rev, str):
                raise
            with contextlib.suppress(vcs_exc.CommandError):
                branch = SyncTarget(branch=target.rev, remote=target.remote)
                return super().resolve_target(branch)
            raise


class _HgSync(HgSync):
    """Mercurial, with ``rev`` finding a tag as it does for git.

    libvcs asks for the heads of ``branch('v1')``. For the name of a tag that is the
    branch the tag lies on, so that it checked out the newest changeset.
    """

    def resolve_target(self, target: SyncTarget | None = None) -> WorkingCopyPosition:
        """Resolve *target* locally."""
        position = super().resolve_target(target)
        if target is None or target.rev is None or position.ref_kind != "branch":
            return position
        name = str(target.rev)
        command = ["log", "--rev", position.revision, "--template", "{branch}"]
        if self.cmd.run(command, check_returncode=True) == name:
            return position
        try:
            return super().resolve_target(SyncTarget(tag=name, remote=target.remote))
        except ValueError:
            return super().resolve_target(SyncTarget(commit=name, remote=target.remote))


def real_destination(
    path: pathlib.Path | str, repo: collections.abc.Mapping[str, t.Any]
) -> pathlib.Path:
    """Return *path* with its symbolic links resolved.

    ``real_paths`` of *repo* has what its destinations resolved to before the sync.
    A repository cloned since then may contain a link, which must not lead the next
    one out of the folder that its project configuration may write to.

    >>> link = tmp_path / "link"
    >>> link.symlink_to(tmp_path / "code")
    >>> real_destination(link / "flask", {}) == tmp_path / "code" / "flask"
    True
    >>> real_destination(link, {"real_paths": [str(link)]})
    Traceback (most recent call last):
    ...
    vcspull.exc.VCSPullError: a symbolic link that this sync cloned leads to ...
    """
    real = os.path.realpath(path)
    if real not in repo.get("real_paths", [real]):
        message = f"a symbolic link that this sync cloned leads to {PrivatePath(real)}"
        raise exc.VCSPullError(message)
    return pathlib.Path(real)


def find_obstacle(path: pathlib.Path, vcs: str) -> str | None:
    """Say what is in the place of a *vcs* checkout, if anything is.

    >>> find_obstacle(tmp_path / "missing", "git")
    >>> (tmp_path / "notes").write_text("x")
    1
    >>> find_obstacle(tmp_path / "notes", "git")
    'a file is in the way'
    >>> find_obstacle(tmp_path, "git")
    'folder is not empty and not a checkout'
    >>> (tmp_path / ".hg").mkdir()
    >>> find_obstacle(tmp_path, "git")
    'configured git repository contains a hg checkout'
    """
    if not path.exists():
        return None
    if not path.is_dir():
        return "a file is in the way"
    found = [name for name in ("git", "hg", "svn") if (path / f".{name}").exists()]
    if not found:
        empty = next(path.iterdir(), None) is None
        return None if empty else "folder is not empty and not a checkout"
    if vcs != found[0]:
        return f"configured {vcs} repository contains a {found[0]} checkout"
    return None


def fetch_shallow_target(project: GitSync, target: SyncTarget) -> None:
    """Fetch what *target* names, if a shallow clone does not have it.

    ``git clone --depth`` gets the default branch alone. A branch that is fetched here
    is added to those that ``git fetch`` updates.
    """
    remote = target.remote or "origin"
    run = functools.partial(
        project.cmd.run,
        config=None if project.options.tls_verify else {"http.sslVerify": False},
        check_returncode=True,
    )
    if run(["rev-parse", "--is-shallow-repository"]).strip() != "true":
        return
    with contextlib.suppress(vcs_exc.LibVCSException, ValueError):
        project.resolve_target(target)
        return
    wanted = {
        "refs/heads/{}": target.branch or target.rev,
        "refs/tags/{}": target.tag or target.rev,
    }
    refs = [ref.format(name) for ref, name in wanted.items() if name is not None]
    listing = run(["ls-remote", remote, *refs]) if refs else ""
    ref = next((ref for ref in refs if f"\t{ref}\n" in f"{listing}\n"), None)
    if ref is None:
        source = str(target.commit or target.rev)
    elif ref.startswith("refs/tags/"):
        source = f"{ref}:{ref}"
    else:
        branch = ref.removeprefix("refs/heads/")
        run(["remote", "set-branches", "--add", remote, branch])
        source = f"+{ref}:refs/remotes/{remote}/{branch}"
    run(["fetch", "--depth", str(project.options.depth or 1), remote, source])


@contextlib.contextmanager
def tracking_new_branches(
    project: BaseSync, target: SyncTarget | None
) -> collections.abc.Generator[None]:
    """Let each branch that the ``with`` block creates track the one it came from.

    libvcs creates a branch at a commit, so that ``git pull`` finds no upstream.
    Branches that exist already stay as they are.
    """
    if not isinstance(project, GitSync) or target is None:
        yield
        return
    before = _untracked_branches(project)
    yield
    after = _untracked_branches(project)
    if before is None or after is None:
        return
    remote = target.remote or "origin"
    for branch in after - before:
        # A branch that the remote does not have gets no upstream.
        with contextlib.suppress(vcs_exc.LibVCSException):
            project.cmd.run(
                ["branch", f"--set-upstream-to={remote}/{branch}", branch],
                check_returncode=True,
            )


def _untracked_branches(project: GitSync) -> set[str] | None:
    """Return the local branches without an upstream, or ``None`` if Git fails."""
    if not (project.path / ".git").exists():
        return set()
    name = "%(if)%(upstream)%(then)%(else)%(refname:lstrip=2)%(end)"
    try:
        listing = project.cmd.run(
            ["for-each-ref", f"--format={name}", "refs/heads"], check_returncode=True
        )
    except vcs_exc.LibVCSException:
        return None
    return {line for line in listing.splitlines() if line}


def release_restored(project: BaseSync, result: SyncResult) -> None:
    """Delete the copy of local changes that a sync has put back, as Git's autostash.

    The copy stays if they conflict or are not back, and *result* then still names it.
    """
    if result.recovery is None or result.preservation_state != "restored":
        return
    try:
        project.release_changes(result.recovery)
    except (
        vcs_exc.LibVCSException,
        OSError,
        ValueError,
        RuntimeError,
        KeyError,
    ) as error:
        log.warning("could not delete the copy of the local changes: %s", error)
    else:
        result.recovery = None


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

    def done(self) -> str:
        """Describe the change after ``sync`` made it.

        >>> RemoteChange("fork", None, "https://e.com/a.git").done()
        'added remote fork https://e.com/a.git'
        """
        verb, _, rest = str(self).partition(" ")
        past = {"add": "added", "switch": "switched", "change": "changed"}
        return f"{past[verb]} {rest}"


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
        if primary.recovery is None and primary.preservation_state == "restored":
            lines.append(_outcome_line(primary))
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
        lines.append(_outcome_line(result))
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


def _outcome_line(result: SyncResult) -> str:
    return f"Update: {result.update_state}; local changes: {result.preservation_state}"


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


def ignored_folders(repo_path: pathlib.Path) -> set[pathlib.Path]:
    """Return the ignored folders of a git checkout that hold no tracked file.

    libvcs works around another checkout in one of them. Mercurial and Subversion
    checkouts have none, because libvcs stops at any checkout inside those.
    """
    if not (repo_path / ".git").exists():
        return set()
    options = ["--others", "--ignored", "--exclude-standard", "--directory", "-z"]
    listing = subprocess.run(
        ["git", "ls-files", *options],
        cwd=repo_path,
        capture_output=True,
        check=False,
    ).stdout
    return {
        repo_path / os.fsdecode(entry)
        for entry in listing.split(b"\0")
        if entry.endswith(b"/")
    }


def find_inner_checkout(
    repo_path: pathlib.Path, *, skip: collections.abc.Set[pathlib.Path] = frozenset()
) -> pathlib.Path | None:
    """Return a checkout inside *repo_path* that isn't one of its git submodules.

    Folders in *skip* are not searched.
    """
    submodules: set[pathlib.Path] | None = None
    for folder, dirs, files in os.walk(repo_path):
        path = pathlib.Path(folder)
        if path in skip:
            dirs.clear()
            continue
        found = _METADATA.intersection(dirs) or _METADATA.intersection(files)
        if path != repo_path and found:
            if submodules is None:
                submodules = _submodule_paths(repo_path)
            if path not in submodules:
                return path
            dirs.clear()
        dirs[:] = sorted(set(dirs) - _METADATA)
    return None


def _listed_checkout(entry: bytes) -> bytes | None:
    """Return the checkout that an entry of ``git ls-files --others`` is part of.

    >>> _listed_checkout(b"build/lib/")  # git does not look into another repository
    b'build/lib/'
    >>> _listed_checkout(b"build/lib/.hg/requires")
    b'build/lib'
    >>> _listed_checkout(b"build/lib.o") is None
    True
    """
    if entry.endswith(b"/"):
        return entry
    for metadata in (b"/.hg/", b"/.svn/"):
        folder, found, _file = entry.partition(metadata)
        if found:
            return folder
    return None


def foresee_inner_checkout(
    repo_path: pathlib.Path, *, discards: bool = False
) -> pathlib.Path | None:
    """Return the checkout inside *repo_path* that sync will stop at, if any.

    Sync works around one in an ignored folder, unless it *discards* local changes.
    That may drop the rule that ignores the folder, and then delete the folder.

    A plan reads many checkouts at once, and Python's threads slow each other down
    when they list folders. Git lists the files of its checkouts much faster. It
    leaves out a checkout in a folder with tracked files, and one whose ``.git`` is
    empty. ``sync`` still stops at those.
    """
    if not (repo_path / ".git").exists():
        return find_inner_checkout(repo_path)
    listing = subprocess.run(
        ["git", "ls-files", "--others", "-z"],
        cwd=repo_path,
        capture_output=True,
        check=False,
    ).stdout
    ignored: set[pathlib.Path] | None = set() if discards else None
    for entry in listing.split(b"\0"):
        folder = _listed_checkout(entry)
        if folder is None:
            continue
        if ignored is None:
            ignored = ignored_folders(repo_path)
        inner = repo_path / os.fsdecode(folder)
        if ignored.isdisjoint((inner, *inner.parents)):
            return inner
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
