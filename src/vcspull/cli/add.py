"""Add single repository functionality for vcspull."""

from __future__ import annotations

import argparse
import collections.abc
import copy
import dataclasses
import enum
import logging
import os
import pathlib
import subprocess
import traceback
import typing as t

import yaml
from colorama import Fore, Style
from libvcs.url.git import GitURL

from vcspull._internal import scopes
from vcspull._internal.config_reader import (
    DuplicateAwareConfigReader,
    config_format_from_path,
)
from vcspull._internal.private_path import PrivatePath
from vcspull.config import (
    Holder,
    KnownEntry,
    ScopeLabel,
    active_scope_files,
    build_repo_entry,
    canonicalize_workspace_path,
    check_alias_conflict,
    effective_entries,
    entry_directory,
    expand_dir,
    expand_single_entry,
    find_home_config_files,
    get_pin_reason,
    is_pinned_for_op,
    known_entries_for_writer,
    loader_order,
    merge_duplicate_workspace_roots,
    normalize_config_file_path,
    project_config_contained,
    project_handle_warning,
    render_config_items,
    resolve_clone_depth,
    save_config,
    save_config_items,
    save_config_json,
    save_config_yaml_with_items,
    scope_of_file,
    shorten_reason,
    source_escapes,
    workspace_root_label,
)
from vcspull.exc import VCSPullError
from vcspull.types import ConfigDict
from vcspull.validator import alias_problem

log = logging.getLogger(__name__)


class _OrderedItem(t.TypedDict):
    """Ordered config entry preserving label/section pairs."""

    label: str
    section: object


class AddAction(enum.Enum):
    """Action resolved for a single repo during ``vcspull add``."""

    ADD = "add"
    SKIP_EXISTING = "skip_existing"
    SKIP_PINNED = "skip_pinned"


def _classify_add_action(existing_entry: t.Any) -> AddAction:
    """Classify the add action for a single repository.

    Parameters
    ----------
    existing_entry : Any
        Current config entry for this repo name, or ``None`` if absent.

    Examples
    --------
    Not in config:

    >>> _classify_add_action(None)
    <AddAction.ADD: 'add'>

    Already exists (unpinned):

    >>> _classify_add_action({"repo": "git+ssh://x"})
    <AddAction.SKIP_EXISTING: 'skip_existing'>

    Pinned for add:

    >>> _classify_add_action({"repo": "git+ssh://x", "options": {"pin": True}})
    <AddAction.SKIP_PINNED: 'skip_pinned'>
    >>> entry = {"repo": "git+ssh://x", "options": {"pin": {"add": True}}}
    >>> _classify_add_action(entry)
    <AddAction.SKIP_PINNED: 'skip_pinned'>

    Pinned for import only — not pinned for add:

    >>> entry = {"repo": "git+ssh://x", "options": {"pin": {"import": True}}}
    >>> _classify_add_action(entry)
    <AddAction.SKIP_EXISTING: 'skip_existing'>
    """
    if existing_entry is None:
        return AddAction.ADD
    if is_pinned_for_op(existing_entry, "add"):
        return AddAction.SKIP_PINNED
    return AddAction.SKIP_EXISTING


def create_add_subparser(parser: argparse.ArgumentParser) -> None:
    """Create ``vcspull add`` argument subparser.

    Parameters
    ----------
    parser : argparse.ArgumentParser
        The parser to configure
    """
    parser.add_argument(
        "repo_path",
        nargs="?",
        default=None,
        help=(
            "Filesystem path to an existing project, or a repository URL to "
            "declare without checking it out. A path's parent directory "
            "becomes the workspace; a URL uses --workspace, else a workspace "
            "root already declared in the config."
        ),
    )
    parser.add_argument(
        "--name",
        dest="override_name",
        help=(
            "Override the repository name detected from the path or URL. "
            "Required when a URL has no path segment to name."
        ),
    )
    parser.add_argument(
        "--alias",
        dest="alias",
        metavar="HANDLE",
        help=(
            "Record an extra handle ('alias') matched by sync, list, status, "
            "search, and worktree in addition to the name. On a checkout that "
            "is already configured, attach the alias to that entry and change "
            "nothing else."
        ),
    )
    parser.add_argument(
        "--url",
        dest="url",
        help=(
            "Repository URL to record for a path (overrides detected remotes). "
            "Omit when the argument is already a URL."
        ),
    )
    parser.add_argument(
        "--pin",
        dest="pin",
        metavar="REF",
        help="Record a fixed commit, tag, or branch as the repository 'rev'",
    )
    parser.add_argument(
        "--shallow",
        dest="shallow",
        action="store_true",
        help=(
            "Record 'git.depth: 1' (clone --depth 1 on sync). A "
            "shallow checkout is detected automatically; this forces it on."
        ),
    )
    parser.add_argument(
        "--depth",
        dest="depth",
        type=int,
        metavar="N",
        help=(
            "Record 'git.depth: N' (clone --depth N on sync). Overrides "
            "--shallow. An existing shallow checkout's depth is detected "
            "automatically."
        ),
    )
    parser.add_argument(
        "-f",
        "--file",
        dest="config",
        metavar="FILE",
        help=(
            "path to config file to write "
            "(default: ~/.vcspull.yaml, else ./.vcspull.yaml)"
        ),
    )
    parser.add_argument(
        "-w",
        "--workspace",
        "--workspace-root",
        dest="workspace_root_path",
        metavar="DIR",
        help=(
            "Workspace root directory in config (e.g., '~/projects/'). Defaults "
            "to the parent directory of the repository path."
        ),
    )
    parser.add_argument(
        "--dry-run",
        "-n",
        action="store_true",
        help="Preview changes without writing to config file",
    )
    parser.add_argument(
        "--no-merge",
        dest="merge_duplicates",
        action="store_false",
        help="Skip merging duplicate workspace roots before writing",
    )
    parser.add_argument(
        "-y",
        "--yes",
        dest="assume_yes",
        action="store_true",
        help="Automatically confirm interactive prompts",
    )
    parser.set_defaults(merge_duplicates=True)


def _resolve_workspace_path(
    workspace_root: str | None,
    repo_path_str: str | None,
    *,
    cwd: pathlib.Path,
) -> pathlib.Path:
    """Resolve workspace path from arguments.

    Parameters
    ----------
    workspace_root : str | None
        Workspace root path from user
    repo_path_str : str | None
        Repo path from user
    cwd : pathlib.Path
        Current working directory

    Returns
    -------
    pathlib.Path
        Resolved workspace path
    """
    if workspace_root:
        return canonicalize_workspace_path(workspace_root, cwd=cwd)
    if repo_path_str:
        repo_path = expand_dir(pathlib.Path(repo_path_str), cwd)
        return repo_path.parent
    return cwd


def _detect_git_remote(repo_path: pathlib.Path) -> str | None:
    """Return the ``origin`` remote URL for a Git repository if available."""
    try:
        result = subprocess.run(
            ["git", "-C", str(repo_path), "remote", "get-url", "origin"],
            check=True,
            capture_output=True,
            text=True,
        )
    except FileNotFoundError:
        log.debug("git executable not found when inspecting %s", repo_path)
        return None
    except subprocess.CalledProcessError:
        log.debug("No git remote 'origin' configured for %s", repo_path)
        return None

    remote = result.stdout.strip()
    return remote or None


def _normalize_detected_url(remote: str | None) -> tuple[str, str]:
    """Return display and config URLs derived from a detected remote."""
    if remote is None:
        return "", ""

    display_url = remote
    config_url = remote

    normalized = remote.strip()

    if normalized and not normalized.startswith("git+"):
        if normalized.startswith(("http://", "https://", "file://")):
            config_url = f"git+{normalized}"
        else:
            config_url = normalized
    elif normalized:
        config_url = normalized

    return display_url, config_url


class ParsedRepoUrl(t.NamedTuple):
    """What ``add`` needs from a repository URL, as libvcs parses it.

    Attributes
    ----------
    name : str | None
        Repository name taken from the URL's path, or ``None`` when the URL
        carries no path segment to name.
    url : str
        The URL without any pip-style ``@rev``, suitable to record as ``repo``.
    rev : str | None
        Revision from a pip-style ``@rev``, to record as ``working_copy.rev``.
    unparsed_rev : str | None
        Revision trailing a URL libvcs does not parse revisions for, which
        would otherwise stay in the recorded URL and fail to clone.
    """

    name: str | None
    url: str
    rev: str | None
    unparsed_rev: str | None


def _parse_repo_url(url: str) -> ParsedRepoUrl:
    """Split a repository URL into a name, a rev-free URL, and a revision.

    ``add`` accepts a URL argument on :meth:`GitURL.is_valid`, so it derives
    the name and revision from that same parse rather than splitting strings
    itself. Two libvcs details shape this:

    - :meth:`GitURL.to_url` re-appends a revision the input already carried, so
      the rev-free URL drops the parsed revision from the tail instead.
    - The pip ``file://`` rule leaves ``.git`` on ``path`` instead of moving it
      to ``suffix``, so the final segment is trimmed unconditionally.

    Only pip-style URLs (``git+…``) carry a revision; libvcs parses ``@rev`` on
    a bare ``https://`` URL as part of the path.

    Parameters
    ----------
    url : str
        Repository URL, already accepted by :meth:`GitURL.is_valid`.

    Returns
    -------
    ParsedRepoUrl
        ``name`` is ``None`` when the URL has no path segment to name.

    Examples
    --------
    >>> _parse_repo_url("https://github.com/pallets/flask.git").name
    'flask'

    A pip-style revision moves out of the URL:

    >>> parsed = _parse_repo_url("git+https://github.com/pallets/flask.git@v1.0")
    >>> parsed.name, parsed.rev
    ('flask', 'v1.0')
    >>> parsed.url
    'git+https://github.com/pallets/flask.git'

    Scp-style remotes, trailing slashes, and a missing ``.git`` all resolve:

    >>> _parse_repo_url("git@github.com:pallets/flask.git").name
    'flask'
    >>> _parse_repo_url("https://github.com/pallets/flask/").name
    'flask'
    >>> _parse_repo_url("git+file:///srv/git/flask.git").name
    'flask'

    A URL with no path segment yields no name:

    >>> _parse_repo_url("https://host/.git").name is None
    True

    A revision on a URL libvcs parses no revision for is reported, not kept:

    >>> _parse_repo_url("https://github.com/pallets/flask.git@v1.0").unparsed_rev
    'v1.0'
    >>> _parse_repo_url("https://user@host/pallets/flask.git").unparsed_rev is None
    True
    """
    cleaned = url.strip()
    parsed = GitURL(url=cleaned)

    rev = parsed.rev or None
    if rev is not None and cleaned.endswith(f"@{rev}"):
        cleaned = cleaned[: -(len(rev) + 1)]

    segment = (parsed.path or "").rstrip("/").rsplit("/", 1)[-1].removesuffix(".git")

    # Only pip-style URLs expose a revision, so on any other shape an ``@rev``
    # stays in the URL and git cannot clone it. Anchor the search on the parsed
    # path rather than scanning for ``@``, which would also match ``user@host``.
    unparsed_rev = None
    if rev is None and parsed.path:
        trailer = cleaned.rsplit(parsed.path, 1)[-1]
        if "@" in trailer:
            unparsed_rev = trailer.rsplit("@", 1)[-1] or None

    return ParsedRepoUrl(
        name=segment or None,
        url=cleaned,
        rev=rev,
        unparsed_rev=unparsed_rev,
    )


class RepoPlacement(t.NamedTuple):
    """Where a repository lands, for the preview and the write to agree on.

    Attributes
    ----------
    workspace_label : str
        Workspace root label the entry is recorded under.
    display_path : str
        Destination path of the working tree, shortened for display.
    """

    workspace_label: str
    display_path: str


def _resolve_placement(
    workspace_root_input: str,
    repo_name: str,
    repo_path: pathlib.Path,
    *,
    url_mode: bool,
    cwd: pathlib.Path,
) -> RepoPlacement:
    """Derive the workspace label and destination path for a workspace root.

    Called once the workspace root is settled — after the prompt, which may
    swap in a different declared root — so the preview cannot announce a
    workspace the entry is not written under.

    Parameters
    ----------
    workspace_root_input : str
        Workspace root as the user, the config, or the prompt supplied it.
    repo_name : str
        Repository name that becomes the config key.
    repo_path : pathlib.Path
        Existing checkout. Unused in URL mode, where nothing is on disk.
    url_mode : bool
        ``True`` when declaring from a URL rather than importing a checkout.
    cwd : pathlib.Path
        Current working directory, for resolving relative roots.

    Returns
    -------
    RepoPlacement
        Label and destination path to preview and to write under.

    Examples
    --------
    In URL mode the destination is the workspace root joined with the name:

    >>> placement = _resolve_placement(
    ...     "~/code/",
    ...     "flask",
    ...     pathlib.Path("/nonexistent"),
    ...     url_mode=True,
    ...     cwd=pathlib.Path.cwd(),
    ... )
    >>> placement.workspace_label
    '~/code/'
    >>> placement.display_path
    '~/code/flask'

    In path mode the destination is the checkout itself:

    >>> checkout = tmp_path / "workspace" / "flask"
    >>> placement = _resolve_placement(
    ...     str(tmp_path / "workspace"),
    ...     "flask",
    ...     checkout,
    ...     url_mode=False,
    ...     cwd=pathlib.Path.cwd(),
    ... )
    >>> placement.display_path == str(checkout)
    True
    """
    workspace_path = expand_dir(pathlib.Path(workspace_root_input), cwd=cwd)
    return RepoPlacement(
        workspace_label=workspace_root_label(
            workspace_path,
            cwd=cwd,
            home=pathlib.Path.home(),
            preserve_cwd_label=workspace_root_input in {".", "./"},
        ),
        display_path=str(
            PrivatePath(workspace_path / repo_name if url_mode else repo_path),
        ),
    )


class ConfigFileResolution(t.NamedTuple):
    """Outcome of deciding which config file ``add`` should write to.

    Attributes
    ----------
    path : pathlib.Path | None
        Config file to write to, or ``None`` when the choice was ambiguous.
    creates_new_default : bool
        Whether writing creates a config file that did not exist yet.
    ambiguous : bool
        Whether several home config files matched, so none can be chosen.
    """

    path: pathlib.Path | None
    creates_new_default: bool
    ambiguous: bool


def _resolve_config_file(config_file_path_str: str | None) -> ConfigFileResolution:
    """Resolve which config file ``add`` should write to.

    Reports discovery outcomes rather than logging them, so callers that only
    need the path (to read declared workspace roots, say) do not emit the
    discovery messages a second time.

    Parameters
    ----------
    config_file_path_str : str | None
        Value of ``-f/--file``, or ``None`` to discover a default.

    Returns
    -------
    ConfigFileResolution
        ``path`` is ``None`` only when ``ambiguous`` is ``True``.

    Examples
    --------
    An explicit ``-f/--file`` path is taken as given:

    >>> resolution = _resolve_config_file(str(tmp_path / "custom.yaml"))
    >>> resolution.path.name
    'custom.yaml'
    >>> resolution.creates_new_default, resolution.ambiguous
    (False, False)

    With no explicit path and no config in the home directory, ``add`` falls
    back to creating one in the current directory:

    >>> resolution = _resolve_config_file(None)
    >>> resolution.path.name
    '.vcspull.yaml'
    >>> resolution.creates_new_default
    True
    """
    if config_file_path_str:
        return ConfigFileResolution(
            path=normalize_config_file_path(pathlib.Path(config_file_path_str)),
            creates_new_default=False,
            ambiguous=False,
        )

    home_configs = find_home_config_files(filetype=["yaml"])
    if not home_configs:
        local_config = pathlib.Path.cwd() / ".vcspull.yaml"
        return ConfigFileResolution(
            path=local_config,
            creates_new_default=(
                not local_config.exists() and not local_config.is_symlink()
            ),
            ambiguous=False,
        )
    if len(home_configs) > 1:
        return ConfigFileResolution(
            path=None,
            creates_new_default=False,
            ambiguous=True,
        )
    return ConfigFileResolution(
        path=home_configs[0],
        creates_new_default=False,
        ambiguous=False,
    )


def _declared_workspace_labels(config_file_path: pathlib.Path) -> list[str]:
    r"""Return workspace root labels already declared in a config file.

    Used to offer the workspace roots a user already keeps repositories under
    when adding by URL, where there is no parent directory to infer from.
    Duplicate labels collapse to their first occurrence, preserving file order.

    Parameters
    ----------
    config_file_path : pathlib.Path
        Config file to inspect. A missing or unreadable file yields ``[]``.

    Returns
    -------
    list[str]
        Workspace root labels in the order they appear in the file.

    Examples
    --------
    A missing file has no declared roots:

    >>> _declared_workspace_labels(tmp_path / "absent.yaml")
    []

    Labels come back in file order, without duplicates:

    >>> config_file = tmp_path / "declared.yaml"
    >>> _ = config_file.write_text(
    ...     "~/code/:\n  a: git+https://example.com/a.git\n"
    ...     "~/study/:\n  b: git+https://example.com/b.git\n",
    ...     encoding="utf-8",
    ... )
    >>> _declared_workspace_labels(config_file)
    ['~/code/', '~/study/']
    """
    if not (config_file_path.exists() and config_file_path.is_file()):
        return []

    try:
        (
            raw_config,
            _duplicates,
            top_level_items,
        ) = DuplicateAwareConfigReader.load_with_duplicates(config_file_path)
    except Exception:
        log.debug(
            "Could not read workspace roots from %s",
            PrivatePath(config_file_path),
            exc_info=True,
        )
        return []

    source = top_level_items or list(raw_config.items())
    labels: list[str] = []
    seen: set[str] = set()
    for label, section in source:
        if isinstance(section, dict) and label not in seen:
            seen.add(label)
            labels.append(label)
    return labels


def _build_ordered_items(
    top_level_items: list[tuple[str, object]] | None,
    raw_config: dict[str, object],
) -> list[_OrderedItem]:
    """Return deep-copied top-level items preserving original ordering."""
    source: list[tuple[str, object]] = top_level_items or list(raw_config.items())

    ordered: list[_OrderedItem] = []
    for label, section in source:
        ordered.append({"label": label, "section": copy.deepcopy(section)})
    return ordered


def _aggregate_from_ordered_items(
    items: list[_OrderedItem],
) -> dict[str, object]:
    """Collapse ordered top-level items into a mapping grouped by label."""
    aggregated: dict[str, object] = {}
    for entry in items:
        label = entry["label"]
        section = entry["section"]
        if isinstance(section, dict):
            workspace_section = t.cast(
                "dict[str, object]",
                aggregated.setdefault(label, {}),
            )
            for repo_name, repo_config in section.items():
                workspace_section[str(repo_name)] = copy.deepcopy(repo_config)
        else:
            aggregated[label] = copy.deepcopy(section)
    return aggregated


def _collapse_ordered_items_to_dict(
    ordered_items: list[_OrderedItem],
) -> dict[str, t.Any]:
    """Collapse ordered items into a flat dict for JSON serialization.

    JSON does not support duplicate keys, so sections with the same
    workspace label are merged at the repo level via ``dict.update()``
    (last occurrence of a repo name wins).

    Examples
    --------
    Distinct labels pass through unchanged:

    >>> _collapse_ordered_items_to_dict([
    ...     {"label": "~/code/", "section": {"repo1": {"repo": "git+x"}}},
    ...     {"label": "~/work/", "section": {"repo2": {"repo": "git+y"}}},
    ... ])
    {'~/code/': {'repo1': {'repo': 'git+x'}}, '~/work/': {'repo2': {'repo': 'git+y'}}}

    Duplicate labels are merged (repos from both sections appear):

    >>> result = _collapse_ordered_items_to_dict([
    ...     {"label": "~/code/", "section": {"repo1": {"repo": "git+a"}}},
    ...     {"label": "~/code/", "section": {"repo2": {"repo": "git+b"}}},
    ... ])
    >>> sorted(result["~/code/"].keys())
    ['repo1', 'repo2']
    """
    result: dict[str, t.Any] = {}
    for entry in ordered_items:
        label = entry["label"]
        section = entry["section"]
        if (
            label in result
            and isinstance(result[label], dict)
            and isinstance(section, dict)
        ):
            result[label].update(section)
        else:
            result[label] = (
                copy.deepcopy(section) if isinstance(section, dict) else section
            )
    return result


def _collect_duplicate_sections(
    items: list[_OrderedItem],
) -> dict[str, list[object]]:
    """Return mapping of labels to their repeated sections (>= 2 occurrences)."""
    occurrences: dict[str, list[object]] = {}
    for entry in items:
        label = entry["label"]
        occurrences.setdefault(label, []).append(copy.deepcopy(entry["section"]))

    return {
        label: sections for label, sections in occurrences.items() if len(sections) > 1
    }


def _save_ordered_items(
    config_file_path: pathlib.Path,
    ordered_items: list[_OrderedItem],
) -> None:
    """Persist ordered items in the format matching the config file extension.

    Parameters
    ----------
    config_file_path : pathlib.Path
        Path to config file (.yaml or .json).
    ordered_items : list of dict
        Each dict has ``"label"`` and ``"section"`` keys.

    Examples
    --------
    YAML output:

    >>> import pathlib
    >>> config_file = tmp_path / "test.yaml"
    >>> items = [{"label": "~/code/", "section": {"myrepo": "git+https://example.com/r.git"}}]
    >>> _save_ordered_items(config_file, items)
    >>> config_file.read_text().strip()  # doctest: +ELLIPSIS
    '~/code/...'

    JSON output:

    >>> config_file = tmp_path / "test.json"
    >>> _save_ordered_items(config_file, items)
    >>> import json
    >>> data = json.loads(config_file.read_text())
    >>> "~/code/" in data
    True
    """
    if config_format_from_path(config_file_path) == "json":
        save_config_json(
            config_file_path,
            _collapse_ordered_items_to_dict(ordered_items),
        )
    else:
        items = [(entry["label"], entry["section"]) for entry in ordered_items]
        save_config_yaml_with_items(config_file_path, items)


def _save_config_or_log_error(
    save_fn: t.Callable[[], None],
    *,
    config_file_path: pathlib.Path,
) -> bool:
    """Execute a config-save callable with standardised error handling.

    Wraps the save call in a try/except block, logging an exception message on
    failure and optionally printing the traceback when DEBUG logging is active.
    The success message is left to the caller, since each save site phrases it
    differently (e.g. "added" vs "label adjustments saved").

    Parameters
    ----------
    save_fn : Callable[[], None]
        Zero-argument callable that performs the actual file write (e.g. a
        lambda wrapping ``save_config`` or ``_save_ordered_items``).
    config_file_path : pathlib.Path
        Path to the config file, used only for error-log messages.

    Returns
    -------
    bool
        ``True`` if the save succeeded, ``False`` otherwise.

    Examples
    --------
    >>> import pathlib
    >>> p = pathlib.Path("/tmp/x.yaml")
    >>> def _ok_save() -> None:
    ...     pass
    >>> _save_config_or_log_error(_ok_save, config_file_path=p)
    True

    >>> def _bad_save() -> None:
    ...     raise RuntimeError("disk full")
    >>> _save_config_or_log_error(_bad_save, config_file_path=p)
    False
    """
    try:
        save_fn()
    except Exception:
        log.exception(
            "Error saving config to %s",
            PrivatePath(config_file_path),
        )
        if log.isEnabledFor(logging.DEBUG):
            traceback.print_exc()
        return False
    return True


def _extract_current_url(existing_config: t.Any) -> str:
    """Derive a display URL from an existing repository config entry.

    Parameters
    ----------
    existing_config : Any
        The value stored in the workspace section for a given repo name.
        May be a plain URL string, a dict with ``repo`` / ``url`` keys,
        or any other object.

    Returns
    -------
    str
        A human-readable URL string suitable for log messages.

    Examples
    --------
    >>> _extract_current_url("git+https://github.com/user/repo.git")
    'git+https://github.com/user/repo.git'

    >>> _extract_current_url({"repo": "git+https://github.com/user/repo.git"})
    'git+https://github.com/user/repo.git'

    >>> _extract_current_url({"url": "https://example.com/repo.git"})
    'https://example.com/repo.git'

    >>> _extract_current_url({"repo": None, "url": None})
    'unknown'

    >>> _extract_current_url(42)
    '42'
    """
    if isinstance(existing_config, str):
        return existing_config
    if isinstance(existing_config, dict):
        repo_value = existing_config.get("repo")
        url_value = existing_config.get("url")
        return str(repo_value or url_value or "unknown")
    return str(existing_config)


class _Located(t.NamedTuple):
    """An entry found in a raw configuration mapping.

    Attributes
    ----------
    label : str
        Workspace root key written in the configuration file.
    section : collections.abc.MutableMapping[str, object]
        Mutable workspace mapping holding ``key``.
    key : str
        Entry key inside ``section``.
    value : object
        Raw entry value stored under ``key``.
    checkout : pathlib.Path
        Normalized absolute checkout directory of the entry.
    file : pathlib.Path | None
        Configuration file holding ``section``.
    scope : ScopeLabel | None
        Configuration scope tier of ``file``.
    index : int
        Index of ``(label, section)`` inside top-level ``items``.
    merge_identity : pathlib.Path | None
        Merge identity ``path.parent / name`` as expanded by the loader.
    """

    label: str
    section: collections.abc.MutableMapping[str, object]
    key: str
    value: object
    checkout: pathlib.Path
    file: pathlib.Path | None = None
    scope: ScopeLabel | None = None
    index: int = -1
    merge_identity: pathlib.Path | None = None

    @property
    def name(self) -> str:
        """Resolved entry name (``name:`` override, else key)."""
        if isinstance(self.value, collections.abc.Mapping) and isinstance(
            self.value.get("name"), str
        ):
            return str(self.value["name"])
        return self.key

    @property
    def identity(self) -> pathlib.Path:
        """Merge identity, ``path.parent / name``."""
        return self.merge_identity or (self.checkout.parent / self.name)


@dataclasses.dataclass(frozen=True)
class _AliasPlan:
    """Target file and located definition for ``add --alias``, or a refusal.

    Attributes
    ----------
    target : pathlib.Path | None
        Resolved target file when different from the default write path.
    refusal : str | None
        Pre-prompt refusal reason, or ``None`` when the edit is permitted.
    subject : str | None
        Formatted entry subject for refusal messages.
    attaching : bool
        Whether the command is attaching to an existing entry.
    located : _Located | None
        Located existing definition to attach to, or ``None`` for a new entry.
    items : collections.abc.Sequence[tuple[str, object]]
        Parsed top-level ``(label, section)`` pairs of the target file.
    """

    target: pathlib.Path | None = None
    refusal: str | None = None
    subject: str | None = None
    attaching: bool = False
    located: _Located | None = None
    items: collections.abc.Sequence[tuple[str, object]] = ()


def _definitions_of(
    checkout: pathlib.Path,
    items: collections.abc.Sequence[tuple[str, object]],
    *,
    file: pathlib.Path,
    scope: ScopeLabel,
    cwd: pathlib.Path,
) -> list[_Located]:
    """Return entries in *items* that resolve to *checkout*, in loader order.

    Examples
    --------
    >>> items = [
    ...     (
    ...         "/w/",
    ...         {
    ...             "docs": "git+https://e.com/d.git",
    ...             "x": {"repo": "git+https://e.com/d.git", "path": "/w/docs"},
    ...         },
    ...     )
    ... ]
    >>> [d.key for d in _definitions_of(
    ...     pathlib.Path("/w/docs"), items, file=pathlib.Path("/c.yaml"),
    ...     scope="user", cwd=pathlib.Path("/"),
    ... )]
    ['docs', 'x']
    """
    target_checkout = pathlib.Path(os.path.normpath(checkout))
    found: list[_Located] = []
    for index, label, key, value in loader_order(items):
        if not isinstance(label, str) or not isinstance(key, str):
            continue
        repo = expand_single_entry(label, key, value, cwd=cwd)
        if repo is None:
            continue
        where = entry_directory(repo, cwd)
        if where != target_checkout:
            continue
        section = items[index][1]
        assert isinstance(section, collections.abc.MutableMapping)
        merge_key = pathlib.Path(repo["path"]).parent / repo["name"]
        found.append(
            _Located(
                label,
                section,
                key,
                value,
                where,
                file,
                scope,
                index,
                merge_key,
            )
        )
    return found


def _read_items(config_file_path: pathlib.Path) -> list[tuple[str, object]]:
    """Return top-level ``(label, section)`` pairs of *config_file_path*, or ``[]``.

    Examples
    --------
    >>> _read_items(pathlib.Path("/nonexistent.yaml"))
    []
    """
    if not config_file_path.is_file():
        return []
    try:
        items = DuplicateAwareConfigReader.load_items(config_file_path)
    except (OSError, TypeError, ValueError, yaml.YAMLError, NotImplementedError):
        return []
    return [(str(k), v) for k, v in items if isinstance(k, str)]


def _plan_alias_target(
    checkout: pathlib.Path,
    config_file_path: pathlib.Path,
    *,
    explicit: bool,
    known: collections.abc.Sequence[KnownEntry],
    cwd: pathlib.Path,
    include_project: bool = True,
) -> _AliasPlan:
    """Resolve which entry ``add PATH --alias X`` edits, or why it refuses.

    Examples
    --------
    >>> held = KnownEntry(
    ...     pathlib.Path("/w/docs"), "docs", None, pathlib.Path("/c/a.yaml"), "user"
    ... )
    >>> _plan_alias_target(
    ...     pathlib.Path("/w/other"), pathlib.Path("/h/.vcspull.yaml"),
    ...     explicit=False, known=[held], cwd=pathlib.Path("/"),
    ... ).attaching
    False
    """
    stack_scope: dict[str, ScopeLabel] = {}
    files: list[pathlib.Path] = []
    known_real = {os.path.realpath(entry.file) for entry in known}
    for source_path, source_scope in active_scope_files(
        cwd=cwd, include_project=include_project
    ):
        real = os.path.realpath(source_path)
        if real in stack_scope:
            continue
        if (
            source_scope == "project"
            and real not in known_real
            and source_escapes(
                scopes.ConfigSource("project", source_path, source_path.parent),
                cwd=cwd,
            )
        ):
            continue
        stack_scope[real] = source_scope
        files.append(source_path)
    for entry in known:
        real = os.path.realpath(entry.file)
        if real not in stack_scope:
            stack_scope[real] = entry.scope
            files.append(entry.file)
    here = os.path.realpath(config_file_path)
    outside = here not in stack_scope
    if outside and (
        explicit
        or project_config_contained(
            config_file_path, cwd=cwd, explicit=False, report=False
        )
    ):
        stack_scope[here] = scope_of_file(
            config_file_path, known, explicit=explicit, cwd=cwd
        )
        files.append(config_file_path)

    def holder(definition: _Located) -> Holder:
        assert definition.file is not None
        return Holder(
            definition.checkout,
            "name",
            definition.file,
            stack_scope[os.path.realpath(definition.file)],
            root=definition.label,
            entry=definition.key,
        )

    definitions: list[_Located] = []
    items_of: dict[str, list[tuple[str, object]]] = {}
    for file in files:
        real = os.path.realpath(file)
        items_of[real] = _read_items(file)
        definitions.extend(
            _definitions_of(
                checkout,
                items_of[real],
                file=file,
                scope=stack_scope[real],
                cwd=cwd,
            )
        )
    if not definitions:
        return _AliasPlan()

    entries: dict[str, _Located] = {}
    for definition in definitions:
        entries[str(definition.identity)] = definition
    if len(entries) > 1:
        keys = [f"'{d.key}'" for d in entries.values()]
        names = f"{', '.join(keys[:-1])} and {keys[-1]}"
        holders = "\n".join(
            f"    {holder(definition).detailed()}" for definition in entries.values()
        )
        return _AliasPlan(
            subject=f"the entries {names}",
            refusal=(
                f"{len(entries)} entries are configured for the directory:\n"
                f"{holders}\n"
                "vcspull list shows each of them, so add --alias cannot tell "
                "which one to edit. Add 'alias: <alias>' by hand to the entry "
                "you want (each may carry its own alias), or remove the others"
            ),
        )

    loaded = [
        d
        for d in definitions
        if not (outside and d.file and os.path.realpath(d.file) == here)
    ]
    if explicit and outside and loaded:
        used = ([d for d in loaded if d.scope == "user"] or loaded)[-1]
        assert used.file is not None
        return _AliasPlan(
            subject=f"'{used.name}'",
            refusal=(
                f"vcspull uses the definition {holder(used)}, and "
                f"{PrivatePath(config_file_path)} is not a file it reads for "
                f"this directory; pass -f {PrivatePath(used.file)} to attach "
                "the alias there"
            ),
        )

    own = [d for d in definitions if d.scope in {"user", "explicit"}]
    winner = (own or definitions)[-1]
    assert winner.file is not None
    chosen = winner
    if explicit:
        in_here = [
            d for d in definitions if d.file and os.path.realpath(d.file) == here
        ]
        if not in_here:
            return _AliasPlan(
                subject=f"'{winner.name}'",
                refusal=(
                    f"{holder(winner)} defines the checkout, not "
                    f"{PrivatePath(config_file_path)}; pass -f "
                    f"{PrivatePath(winner.file)} to attach the alias there"
                ),
            )
        chosen = in_here[-1]
        if chosen.scope == "project":
            protected = [
                d
                for d in definitions
                if d.scope in {"system", "user"}
                and _own_alias(d.value, d.name) is not None
            ]
            effective_winner = protected[-1] if protected else definitions[-1]
        else:
            effective_winner = winner
        assert effective_winner.file is not None
        if os.path.realpath(effective_winner.file) != here:
            return _AliasPlan(
                subject=f"'{effective_winner.name}'",
                refusal=(
                    f"vcspull uses the definition {holder(effective_winner)}, "
                    f"not the one in {PrivatePath(config_file_path)}; pass -f "
                    f"{PrivatePath(effective_winner.file)} to attach the alias "
                    "there"
                ),
            )
    elif winner.scope not in {"user", "explicit"}:
        return _AliasPlan(
            subject=f"'{winner.name}'",
            refusal=(
                f"{holder(winner)} is the definition vcspull uses, and it is "
                "not in one of your own config files; pass -f "
                f"{PrivatePath(winner.file)} to attach the alias there"
            ),
        )
    assert chosen.file is not None
    chosen_real = os.path.realpath(chosen.file)
    return _AliasPlan(
        target=None if chosen_real == here else chosen.file,
        attaching=True,
        located=chosen,
        items=items_of[chosen_real],
    )


def _own_alias(value: object, name: str) -> str | None:
    """Return the non-redundant alias carried by *value*, or ``None``.

    Examples
    --------
    >>> _own_alias({"repo": "u", "alias": "x"}, "docs")
    'x'
    >>> _own_alias({"repo": "u", "alias": "docs"}, "docs") is None
    True
    >>> _own_alias("u", "docs") is None
    True
    """
    if not isinstance(value, collections.abc.Mapping):
        return None
    alias = value.get("alias")
    if not isinstance(alias, str) or alias == name:
        return None
    return alias


def _refusal_line(
    name: str,
    alias: str,
    reason: str,
    *,
    attaching: bool,
    subject: str | None = None,
) -> str:
    """Format the refusal error message for ``add --alias``.

    Examples
    --------
    >>> _refusal_line("docs", "x", "it is taken", attaching=True)
    "Cannot attach alias 'x' to 'docs': it is taken"
    >>> _refusal_line("docs", "x", "it is taken", attaching=False)
    "Cannot add 'docs': it is taken"
    """
    if attaching:
        what = subject or f"'{name}'"
        return f"Cannot attach alias '{alias}' to {what}: {reason}"
    return f"Cannot add '{name}': {reason}"


def _find_key_collision(
    sections: collections.abc.Iterable[tuple[str, object]],
    *,
    workspace_path: pathlib.Path,
    name: str,
    cwd: pathlib.Path,
) -> _Located | None:
    """Find an entry in *sections* under *workspace_path* with key *name*."""
    found: _Located | None = None
    for label, section in sections:
        if not isinstance(label, str) or not isinstance(
            section, collections.abc.MutableMapping
        ):
            continue
        try:
            in_workspace = canonicalize_workspace_path(label, cwd=cwd) == workspace_path
        except (OSError, ValueError, TypeError):
            in_workspace = False
        if in_workspace and name in section:
            found = _Located(label, section, name, section[name], workspace_path / name)
    return found


def _entry_url(value: object) -> str:
    """Return the normalized URL carried by a raw entry.

    Examples
    --------
    >>> _entry_url({"repo": "https://example.com/a.git"})
    'git+https://example.com/a.git'
    """
    return _normalize_detected_url(_extract_current_url(value))[1]


class _AttachFlags(t.NamedTuple):
    """CLI flags forbidden when attaching an alias to an existing entry.

    Attributes
    ----------
    pin : str | None
        Revision passed via ``--pin``, or ``None``.
    depth : int | None
        Clone depth passed via ``--depth``, or ``None``.
    shallow : bool
        Whether ``--shallow`` was passed.
    name : str | None
        Override name passed via ``--name``, or ``None``.
    url : str | None
        Explicit repository URL passed on the CLI, or ``None``.
    workspace : str | None
        Workspace override passed via ``-w``/``--workspace``, or ``None``.
    """

    pin: str | None = None
    depth: int | None = None
    shallow: bool = False
    name: str | None = None
    url: str | None = None
    workspace: str | None = None


def _attach_flag_refusal(
    located: _Located,
    flags: _AttachFlags,
    *,
    path_mode: bool,
) -> str | None:
    """Return why *flags* cannot be combined with an attach, or ``None``.

    Examples
    --------
    >>> held = _Located("/w/", {}, "docs", {"repo": "git+https://e.com/d.git"},
    ...                 pathlib.Path("/w/docs"))
    >>> print(
    ...     _attach_flag_refusal(held, _AttachFlags(pin="v1"), path_mode=True)
    ... )
    an attach changes only the alias; --pin would change the entry (edit ...
    >>> _attach_flag_refusal(held, _AttachFlags(), path_mode=True) is None
    True
    """
    changed: list[str] = []
    if flags.pin:
        changed.append("--pin")
    if flags.depth is not None:
        changed.append("--depth")
    if flags.shallow:
        changed.append("--shallow")
    if changed:
        return (
            f"an attach changes only the alias; {', '.join(changed)} would change "
            "the entry (edit the config file, or remove the entry and add it "
            "again)"
        )
    if flags.workspace and path_mode:
        return (
            "the checkout is already configured, so -w/--workspace has no "
            "effect on an attach (drop it)"
        )
    if flags.name is not None:
        if flags.name != located.name:
            return (
                f"the entry is named '{located.name}' but --name says '{flags.name}'; "
                "an attach changes only the alias (drop --name)"
            )
        return "an attach changes only the alias (drop --name)"
    if flags.url is not None:
        existing = _entry_url(located.value)
        if _normalize_detected_url(flags.url)[1] != existing:
            return (
                f"the entry has the URL {existing} but the URL given is "
                f"{_normalize_detected_url(flags.url)[1]}; an attach changes only "
                "the alias (drop the URL, or edit the config file to change it)"
            )
    return None


def _with_next_step(conflict: str | None) -> str | None:
    """Append the remediation hint to a handle conflict message.

    Examples
    --------
    >>> _with_next_step("alias 'x' equals its own name")
    "alias 'x' equals its own name; choose another alias"
    >>> print(_with_next_step("name 'x' equals the alias of '/r' (...)"))
    name 'x' equals the alias of '/r' (...); rename or remove that alias
    """
    if conflict is None:
        return None
    if conflict.startswith("name "):
        return f"{conflict}; rename or remove that alias"
    return f"{conflict}; choose another alias"


def _alias_refusal(
    existing: object | None,
    *,
    name: str,
    alias: str,
    raw_config: collections.abc.Mapping[str, object],
    known: collections.abc.Sequence[KnownEntry],
    identity: pathlib.Path,
    target: pathlib.Path,
    checkout: pathlib.Path | None = None,
    cwd: pathlib.Path | None = None,
    as_loaded: bool = False,
    explicit: bool = False,
) -> str | None:
    """Return why ``add --alias`` must refuse *name*/*alias*, or ``None``.

    Examples
    --------
    >>> print(_alias_refusal(
    ...     {"repo": "u", "alias": "a"}, name="docs", alias="b", raw_config={},
    ...     known=[], identity=pathlib.Path("/w/docs"), target=pathlib.Path("/c.yaml"),
    ...     checkout=pathlib.Path("/w/docs"), explicit=True,
    ... ))
    'docs' already has the alias 'a', held as '/w/docs' (alias, /c.yaml
    (explicit scope)); edit /c.yaml to change it
    """
    problem = alias_problem(alias)
    if problem is not None:
        return f"invalid alias {alias!r}: {problem}"
    if existing is not None:
        current = _own_alias(existing, name)
        if current is not None:
            scope = scope_of_file(target, known, explicit=explicit, cwd=cwd)
            held = Holder(checkout or identity, "alias", target, scope)
            return (
                f"'{name}' already has the alias '{current}', held as {held}; "
                f"edit {PrivatePath(target)} to change it"
            )
    return _with_next_step(
        check_alias_conflict(
            raw_config,
            name,
            alias,
            known=known,
            identity=identity,
            target=target,
            cwd=cwd,
            as_loaded=as_loaded,
            explicit=explicit,
        )
    )


def _items_view(
    items: collections.abc.Sequence[tuple[str, object]],
) -> dict[str, object]:
    """Aggregate *items* into a single mapping view."""
    return _aggregate_from_ordered_items(
        [{"label": label, "section": section} for label, section in items]
    )


def _attached_entry(value: object, alias: str) -> dict[str, object] | None:
    """Return *value* as a mapping with *alias* attached, preserving key order.

    Examples
    --------
    >>> _attached_entry("git+https://e.com/d.git", "x")
    {'repo': 'git+https://e.com/d.git', 'alias': 'x'}
    >>> _attached_entry({"repo": "u", "worktrees": [{"dir": "d"}]}, "x")
    {'repo': 'u', 'worktrees': [{'dir': 'd'}], 'alias': 'x'}
    """
    if isinstance(value, str):
        return {"repo": value, "alias": alias}
    if isinstance(value, collections.abc.Mapping):
        entry: dict[str, object] = dict(value)
        entry["alias"] = alias
        return entry
    return None


def _effect_problem(
    before: collections.abc.Sequence[ConfigDict | collections.abc.Mapping[str, object]],
    after: collections.abc.Sequence[ConfigDict | collections.abc.Mapping[str, object]],
    checkout: pathlib.Path,
    alias: str,
    cwd: pathlib.Path,
) -> str | None:
    """Verify the rendered attach edit changes only *checkout*'s ``alias``.

    Examples
    --------
    >>> docs = {"name": "docs", "path": pathlib.Path("/w/docs")}
    >>> other = {"name": "o", "path": pathlib.Path("/w/o")}
    >>> root = pathlib.Path("/")
    >>> _effect_problem(
    ...     [docs, other], [{**docs, "alias": "x"}, other], pathlib.Path("/w/docs"),
    ...     "x", root,
    ... ) is None
    True
    >>> _effect_problem(
    ...     [docs, other], [docs, other], pathlib.Path("/w/docs"), "x", root
    ... )
    'the alias would not take effect'
    """
    target_checkout = pathlib.Path(os.path.normpath(checkout))
    hits = [
        index
        for index, repo in enumerate(before)
        if entry_directory(repo, cwd) == target_checkout
    ]
    if len(before) != len(after) or len(hits) != 1:
        return (
            "writing it back would change another entry"
            if len(before) != len(after)
            else "the alias would not take effect"
        )
    target = hits[0]
    for index, (old, new) in enumerate(zip(before, after, strict=True)):
        if index != target and old != new:
            return (
                "writing it back would change another entry "
                f"('{old['name']}' at '{PrivatePath(entry_directory(old, cwd))}')"
            )
    edited = after[target]
    if edited.get("alias") != alias:
        return "the alias would not take effect"
    if {k: v for k, v in edited.items() if k != "alias"} != {
        k: v for k, v in before[target].items() if k != "alias"
    }:
        return "writing it back would change more than the alias"
    return None


def _attach_edit(
    items: collections.abc.Sequence[tuple[str, object]],
    located: _Located,
    entry: dict[str, object],
    target: pathlib.Path,
    *,
    known: collections.abc.Sequence[KnownEntry],
    alias: str,
    explicit: bool,
    cwd: pathlib.Path,
    expanded: dict[str, list[ConfigDict]] | None = None,
) -> tuple[list[tuple[str, object]], str | None]:
    r"""Render *items* with *entry* attached and verify the reload result.

    Examples
    --------
    >>> config_file = tmp_path / "c.yaml"
    >>> _ = config_file.write_text(
    ...     "/w/:\n  docs: git+https://e.com/d.git\n  o: git+https://e.com/o.git\n",
    ...     encoding="utf-8",
    ... )
    >>> items = _read_items(config_file)
    >>> section = items[0][1]
    >>> held = _Located("/w/", section, "docs", section["docs"],
    ...                 pathlib.Path("/w/docs"), config_file, "user", 0)
    >>> edited, problem = _attach_edit(
    ...     items, held,
    ...     {"repo": "git+https://e.com/d.git", "alias": "x"},
    ...     config_file, known=[], alias="x", explicit=True,
    ...     cwd=pathlib.Path("/"),
    ... )
    >>> problem is None, edited[0][1]["docs"]["alias"], section["docs"]
    (True, 'x', 'git+https://e.com/d.git')
    """
    edited = copy.deepcopy(list(items))
    edited_section = (
        edited[located.index][1] if 0 <= located.index < len(edited) else None
    )
    if not isinstance(edited_section, collections.abc.MutableMapping):
        return edited, "the entry could not be found again in the file"
    edited_section[located.key] = copy.deepcopy(entry)
    fmt = config_format_from_path(target)
    if fmt is None:
        return edited, "its format is not supported"
    try:
        written = render_config_items(target, edited, sort_keys=False)
    except (TypeError, ValueError, yaml.YAMLError, NotImplementedError) as error:
        return edited, f"it cannot be written back unchanged ({error})"

    stack: list[pathlib.Path] = []
    labels: dict[pathlib.Path, str] = {}
    seen: set[str] = set()
    for known_entry in known:
        real = os.path.realpath(known_entry.file)
        if real not in seen:
            seen.add(real)
            stack.append(known_entry.file)
            labels[known_entry.file] = known_entry.scope
    in_stack = os.path.realpath(target) in seen
    if expanded is None:
        expanded = {}
    views: list[tuple[list[pathlib.Path], dict[pathlib.Path, str]]] = []
    if in_stack:
        views.append((stack, labels))
    if explicit or not in_stack:
        views.append(([target], {target: "explicit"}))
    for files, scope_labels in views:
        try:
            before = effective_entries(
                files, cwd=cwd, scope_labels=scope_labels, expanded=expanded
            )
            after = effective_entries(
                files,
                cwd=cwd,
                scope_labels=scope_labels,
                texts={target: written},
                expanded=expanded,
            )
        except (
            VCSPullError,
            yaml.YAMLError,
            TypeError,
            ValueError,
            OSError,
            AssertionError,
            AttributeError,
            NotImplementedError,
        ) as error:
            reason = " ".join(str(error).split())
            for file in (*files, target):
                reason = reason.replace(str(file), str(PrivatePath(file)))
            return edited, (
                f"the files would not load as vcspull reads them "
                f"({shorten_reason(reason)})"
            )
        if problem := _effect_problem(before, after, located.checkout, alias, cwd):
            return edited, problem
    return edited, None


def _pin_refusal(located: _Located, target: pathlib.Path) -> str | None:
    """Return why a pinned entry refuses an attach, or ``None`` if unpinned.

    Examples
    --------
    >>> held = _Located("/w/", {}, "tools", {"repo": "u", "options": {"pin": True}},
    ...                 pathlib.Path("/w/tools"))
    >>> print(_pin_refusal(held, pathlib.Path("/c/a.yaml")))
    the entry is pinned; a pin protects it from every vcspull writer. Add the ...
    """
    if not is_pinned_for_op(located.value, "add"):
        return None
    reason = get_pin_reason(located.value)
    return (
        f"the entry is pinned{f' ({reason})' if reason else ''}; a pin protects "
        "it from every vcspull writer. Add the alias by hand to the entry "
        f"'{located.key}' under '{located.label}' in {PrivatePath(target)}"
    )


def _unsafe_reason(
    problem: str,
    alias: str,
    target: pathlib.Path,
    located: _Located,
) -> str:
    """Format the refusal when the attach reload verification fails.

    Examples
    --------
    >>> held = _Located("~/w/", {}, "docs", "u", pathlib.Path("/w/docs"))
    >>> print(_unsafe_reason(
    ...     "the alias would not take effect", "x", pathlib.Path("/c.yaml"), held
    ... ))
    the alias would not take effect, so /c.yaml is left as it is. Add
    'alias: x' by hand to the entry 'docs' under '~/w/' in /c.yaml
    """
    by_hand = (
        f"'alias: {alias}' by hand to the entry '{located.key}' under "
        f"'{located.label}' in {PrivatePath(target)}"
    )
    if problem.startswith("the files would not load"):
        return (
            f"{problem}, so {PrivatePath(target)} is left as it is. Fix that "
            f"first, then run the command again (or add {by_hand})"
        )
    return f"{problem}, so {PrivatePath(target)} is left as it is. Add {by_hand}"


def _attach_alias(
    *,
    located: _Located,
    items: collections.abc.Sequence[tuple[str, object]],
    alias: str,
    known: collections.abc.Sequence[KnownEntry],
    target: pathlib.Path,
    dry_run: bool,
    display_config_path: str,
    cwd: pathlib.Path,
    explicit: bool = False,
    checked: list[tuple[str, object]] | None = None,
    expanded: dict[str, list[ConfigDict]] | None = None,
) -> None:
    """Write *alias* onto *located* without altering any other entry or key order."""
    name = located.name
    entry = _attached_entry(located.value, alias)
    if entry is None:
        log.error("Cannot attach alias to '%s': unsupported entry", name)
        return

    edited, unsafe = [], None
    if checked is None:
        refusal = _alias_refusal(
            located.value,
            name=name,
            alias=alias,
            raw_config=_items_view(items),
            known=known,
            identity=located.identity,
            target=target,
            checkout=located.checkout,
            cwd=cwd,
            explicit=explicit,
        )
        if refusal:
            log.error("%s", _refusal_line(name, alias, refusal, attaching=True))
            return
        edited, unsafe = _attach_edit(
            items,
            located,
            entry,
            target,
            known=known,
            alias=alias,
            explicit=explicit,
            cwd=cwd,
            expanded=expanded,
        )
    else:
        edited = checked
    if unsafe:
        log.error(
            "%s",
            _refusal_line(
                name,
                alias,
                _unsafe_reason(unsafe, alias, target, located),
                attaching=True,
            ),
        )
        return
    if warning := project_handle_warning(
        known, name, alias, identity=located.identity, target=target
    ):
        log.warning("Attaching alias '%s' to '%s': %s", alias, name, warning)

    if dry_run:
        log.info(
            "%s→%s Would attach alias %s'%s'%s to %s'%s'%s in %s%s%s under '%s'.",
            Fore.YELLOW,
            Style.RESET_ALL,
            Fore.CYAN,
            alias,
            Style.RESET_ALL,
            Fore.CYAN,
            name,
            Style.RESET_ALL,
            Fore.BLUE,
            display_config_path,
            Style.RESET_ALL,
            located.label,
        )
        return
    if _save_config_or_log_error(
        lambda: save_config_items(target, edited, sort_keys=False),
        config_file_path=target,
    ):
        log.info(
            "%s✓%s Attached alias %s'%s'%s to %s'%s'%s in %s%s%s under '%s'.",
            Fore.GREEN,
            Style.RESET_ALL,
            Fore.CYAN,
            alias,
            Style.RESET_ALL,
            Fore.CYAN,
            name,
            Style.RESET_ALL,
            Fore.BLUE,
            display_config_path,
            Style.RESET_ALL,
            located.label,
        )


_LoadedFile = tuple[dict[str, t.Any], dict[str, list[t.Any]], list[tuple[str, t.Any]]]


def _peek_loaded(config_file_path: pathlib.Path) -> _LoadedFile | None:
    """Read *config_file_path* silently for preflight checks, or return ``None``."""
    if not config_file_path.is_file():
        return None
    try:
        return DuplicateAwareConfigReader.load_with_duplicates(config_file_path)
    except (OSError, TypeError, ValueError, yaml.YAMLError):
        return None


class _Preflight(t.NamedTuple):
    """Outcome of pre-prompt checks for ``add --alias``.

    Attributes
    ----------
    plan : _AliasPlan
        Resolved target file and attach plan.
    refusal : str | None
        Formatted pre-prompt refusal message, or ``None``.
    known : list[KnownEntry]
        Effective entries resolved across active scopes.
    located : _Located | None
        Located existing definition when attaching, else ``None``.
    edited : list[tuple[str, object]] | None
        Verified rendered items ready to write on attach, else ``None``.
    expanded : dict[str, list[ConfigDict]] | None
        Cached expanded repository entries by real file path.
    loaded : _LoadedFile | None
        Pre-read target file contents when adding a new entry.
    """

    plan: _AliasPlan
    refusal: str | None
    known: list[KnownEntry]
    located: _Located | None
    edited: list[tuple[str, object]] | None = None
    expanded: dict[str, list[ConfigDict]] | None = None
    loaded: _LoadedFile | None = None


def _preflight_alias(
    *,
    name: str,
    alias: str,
    workspace_path: pathlib.Path,
    checkout: pathlib.Path,
    config_file_path: pathlib.Path,
    explicit: bool,
    include_project: bool,
    cwd: pathlib.Path,
    report_unreadable: bool = True,
    flags: _AttachFlags | None = None,
    path_mode: bool = True,
    known: list[KnownEntry] | None = None,
    plan: _AliasPlan | None = None,
    expanded: dict[str, list[ConfigDict]] | None = None,
) -> _Preflight:
    """Run all ``add --alias`` refusal and reload checks before prompting."""
    identity = workspace_path / name
    if expanded is None:
        expanded = {}
    if known is None:
        known = known_entries_for_writer(
            cwd=cwd,
            include_project=include_project,
            report=report_unreadable,
            expanded=expanded,
        )
    if plan is None:
        plan = _plan_alias_target(
            checkout,
            config_file_path,
            explicit=explicit,
            known=known,
            cwd=cwd,
            include_project=include_project,
        )
    if plan.refusal:
        return _Preflight(
            plan,
            _refusal_line(
                name, alias, plan.refusal, attaching=True, subject=plan.subject
            ),
            known,
            None,
        )
    target = plan.target or config_file_path
    located = plan.located
    items = plan.items
    loaded: _LoadedFile | None = None
    if located is not None:
        raw_config: collections.abc.Mapping[str, object] = _items_view(items)
    else:
        loaded = _peek_loaded(target)
        raw_config = dict(loaded[0]) if loaded is not None else {}

    other = (
        _find_key_collision(
            raw_config.items(),
            workspace_path=workspace_path,
            name=name,
            cwd=cwd,
        )
        if located is None
        else None
    )
    if other is not None:
        other_repo = expand_single_entry(other.label, other.key, other.value, cwd=cwd)
        where = entry_directory(other_repo, cwd) if other_repo is not None else None
        why = (
            f"the entry '{other.key}' under '{other.label}' in "
            f"{PrivatePath(target)} does not load, so vcspull cannot tell "
            "whether it is this directory (fix it first)"
            if where is None
            else (
                f"the entry '{other.key}' under '{other.label}' in "
                f"{PrivatePath(target)} is for another checkout "
                f"({PrivatePath(where)}), and an alias is never added to it. To "
                f"alias {PrivatePath(checkout)}, add an entry for it by hand "
                f"under another key in {PrivatePath(target)} with 'path: "
                f"{PrivatePath(checkout)}', or change the entry '{other.key}'"
            )
        )
        return _Preflight(
            plan,
            _refusal_line(name, alias, why, attaching=False),
            known,
            None,
        )

    if located is not None:
        flag_refusal = _pin_refusal(located, target) or _attach_flag_refusal(
            located, flags or _AttachFlags(), path_mode=path_mode
        )
        if flag_refusal:
            return _Preflight(
                plan,
                _refusal_line(located.name, alias, flag_refusal, attaching=True),
                known,
                located,
            )

    refusal = _alias_refusal(
        located.value if located else None,
        name=located.name if located else name,
        alias=alias,
        raw_config=raw_config,
        known=known,
        identity=located.identity if located else identity,
        target=target,
        checkout=located.checkout if located else None,
        cwd=cwd,
        as_loaded=True,
        explicit=explicit,
    )
    edited: list[tuple[str, object]] | None = None
    if (
        refusal is None
        and located is not None
        and (entry := _attached_entry(located.value, alias)) is not None
    ):
        edited, unsafe = _attach_edit(
            items,
            located,
            entry,
            target,
            known=known,
            alias=alias,
            explicit=explicit,
            cwd=cwd,
            expanded=expanded,
        )
        if unsafe:
            refusal = _unsafe_reason(unsafe, alias, target, located)
            edited = None
    if refusal:
        refusal = _refusal_line(
            located.name if located else name,
            alias,
            refusal,
            attaching=located is not None,
        )
    return _Preflight(plan, refusal, known, located, edited, expanded, loaded)


class _ConfiguredForAttach(t.NamedTuple):
    """Configuration read once when checking if ``add PATH --alias`` is an attach.

    Attributes
    ----------
    known : list[KnownEntry]
        Effective entries resolved across active scopes.
    plan : _AliasPlan
        Target file and attach plan resolved for the checkout path.
    expanded : dict[str, list[ConfigDict]]
        Cached expanded repository entries by real file path.
    problems : list[str]
        Diagnostics for unreadable or skipped scope files.
    """

    known: list[KnownEntry]
    plan: _AliasPlan
    expanded: dict[str, list[ConfigDict]]
    problems: list[str]

    @property
    def found(self) -> bool:
        """Whether a loaded file defines the checkout or refuses the attach."""
        return self.plan.located is not None or self.plan.refusal is not None

    @property
    def located(self) -> _Located | None:
        """Located definition to edit, or ``None``."""
        return self.plan.located


def _configured_for_attach(
    repo_path: pathlib.Path,
    args: argparse.Namespace,
    *,
    cwd: pathlib.Path,
) -> _ConfiguredForAttach | None:
    """Inspect loaded configs once to see if *repo_path* is already configured."""
    resolution = _resolve_config_file(getattr(args, "config", None))
    if resolution.ambiguous or resolution.path is None:
        return None
    include_project = not getattr(args, "no_project", False)
    expanded: dict[str, list[ConfigDict]] = {}
    problems: list[str] = []
    known = known_entries_for_writer(
        cwd=cwd,
        include_project=include_project,
        report=False,
        expanded=expanded,
        problems=problems,
    )
    plan = _plan_alias_target(
        pathlib.Path(os.path.normpath(repo_path)),
        resolution.path,
        explicit=bool(getattr(args, "config", None)),
        known=known,
        cwd=cwd,
        include_project=include_project,
    )
    return _ConfiguredForAttach(known, plan, expanded, problems)


def _validate_or_route_default_target(
    config_file_path: pathlib.Path,
    *,
    checkout: pathlib.Path | None,
    cwd: pathlib.Path,
    home: pathlib.Path,
    explicit: bool,
    creates_new_default: bool,
) -> pathlib.Path:
    """Validate project containment or route a new out-of-dir default to ``$HOME``.

    Examples
    --------
    >>> home = tmp_path / "home"
    >>> proj = home / "work" / "proj"
    >>> proj.mkdir(parents=True)
    >>> _validate_or_route_default_target(
    ...     proj / ".vcspull.yaml",
    ...     checkout=home / "code" / "repo",
    ...     cwd=proj,
    ...     home=home,
    ...     explicit=False,
    ...     creates_new_default=True,
    ... ) == home / ".vcspull.yaml"
    True
    """
    if (
        not explicit
        and creates_new_default
        and checkout is not None
        and scopes.classify_scope(config_file_path, cwd=cwd, home=home) == "project"
        and scopes.escaping_destinations(
            [checkout], config_dir=config_file_path.parent, cwd=cwd
        )
    ):
        config_file_path = home / ".vcspull.yaml"

    display_config_path = str(PrivatePath(config_file_path))
    if not project_config_contained(
        config_file_path,
        cwd=cwd,
        explicit=explicit,
        report=False,
    ):
        root = PrivatePath(os.path.realpath(config_file_path.parent))
        msg = (
            f"refusing to modify {display_config_path}: project configs cannot "
            f"target paths outside {root} (pass -f {display_config_path})"
        )
        raise VCSPullError(msg)

    if (
        not explicit
        and checkout is not None
        and scopes.classify_scope(config_file_path, cwd=cwd, home=home) == "project"
        and scopes.escaping_destinations(
            [checkout], config_dir=config_file_path.parent, cwd=cwd
        )
    ):
        root = PrivatePath(os.path.realpath(config_file_path.parent))
        msg = (
            f"refusing to write {PrivatePath(checkout)} into "
            f"{display_config_path}: project configs cannot target paths "
            f"outside {root} (pass --file ~/.vcspull.yaml or -f "
            f"{display_config_path})"
        )
        raise VCSPullError(msg)

    return config_file_path


def handle_add_command(args: argparse.Namespace) -> None:
    """Entry point for the ``vcspull add`` CLI command."""
    repo_input = getattr(args, "repo_path", None)
    if repo_input is None:
        log.error("A repository path or URL must be provided.")
        return

    cwd = pathlib.Path.cwd()
    repo_path = expand_dir(pathlib.Path(repo_input), cwd=cwd)
    explicit_url = getattr(args, "url", None)
    alias_arg: str | None = getattr(args, "alias", None)

    # An existing directory always wins, so every path-mode invocation keeps
    # behaving as before; a URL is only considered when nothing is on disk.
    url_mode = not repo_path.exists() and GitURL.is_valid(repo_input)

    configured = (
        _configured_for_attach(repo_path, args, cwd=cwd)
        if alias_arg is not None and not url_mode
        else None
    )
    found = configured is not None and configured.found

    if not url_mode and not found:
        if not repo_path.exists():
            if configured is not None and configured.problems:
                log.error(
                    "Repository path %s does not exist, and the config does not "
                    "load, so no entry for it can be looked up:\n    %s\nFix "
                    "the file, then run the command again.",
                    PrivatePath(repo_path),
                    "\n    ".join(configured.problems),
                )
                return
            log.error("Repository path %s does not exist.", PrivatePath(repo_path))
            return

        if not repo_path.is_dir():
            log.error("Repository path %s is not a directory.", PrivatePath(repo_path))
            return

    resolution = _resolve_config_file(getattr(args, "config", None))
    if resolution.ambiguous or resolution.path is None:
        log.error(
            "Multiple home config files found, please specify one with -f/--file",
        )
        return
    # Discovery messages stay in add_repo, which owns the write, so resolving
    # here to read declared workspace roots does not duplicate them.
    config_file_path = resolution.path

    override_name = getattr(args, "override_name", None)
    pin_rev = getattr(args, "pin", None)
    url_rev: str | None = None

    if url_mode:
        if explicit_url:
            log.error(
                "Cannot combine a repository URL argument with --url; "
                "pass the URL once.",
            )
            return
        parsed_url = _parse_repo_url(repo_input)
        if parsed_url.rev is not None and pin_rev:
            log.error(
                "Cannot combine the revision '@%s' in the URL with "
                "--pin %s; pass the revision once.",
                parsed_url.rev,
                pin_rev,
            )
            return
        if parsed_url.unparsed_rev is not None:
            log.error(
                "Cannot record the revision '@%s' from %s: only pip-style "
                "'git+' URLs carry a revision. Pass the URL without it and "
                "--pin %s instead.",
                parsed_url.unparsed_rev,
                repo_input,
                parsed_url.unparsed_rev,
            )
            return
        derived_name = override_name or parsed_url.name
        if derived_name is None:
            log.error(
                "Could not derive a repository name from %s; pass --name to set one.",
                repo_input,
            )
            return
        url_rev = parsed_url.rev
        repo_name = derived_name
        display_url, config_url = _normalize_detected_url(parsed_url.url)
    elif found and configured is not None:
        repo_name = override_name or repo_path.name
        configured_url = (
            _entry_url(configured.located.value) if configured.located else ""
        )
        display_url, config_url = configured_url, configured_url
    else:
        repo_name = override_name or repo_path.name
        if explicit_url:
            display_url, config_url = _normalize_detected_url(explicit_url)
        else:
            detected_remote = _detect_git_remote(repo_path)
            display_url, config_url = _normalize_detected_url(detected_remote)

        if not config_url:
            display_url = str(PrivatePath(repo_path))
            config_url = str(repo_path)
            log.warning(
                "Unable to determine git remote for %s; using local path in config.",
                repo_path,
            )

    workspace_root_arg = getattr(args, "workspace_root_path", None)
    workspace_candidates: list[str] = []

    if workspace_root_arg is not None:
        workspace_root_input = workspace_root_arg
    elif url_mode:
        # No parent directory to infer from, so offer the roots this config
        # already declares before falling back to the current directory.
        workspace_candidates = (
            _declared_workspace_labels(config_file_path)
            if project_config_contained(
                config_file_path,
                cwd=cwd,
                explicit=bool(getattr(args, "config", None)),
                report=False,
            )
            else []
        )
        if workspace_candidates:
            workspace_root_input = workspace_candidates[0]
        else:
            workspace_root_input = workspace_root_label(
                cwd,
                cwd=cwd,
                home=pathlib.Path.home(),
                preserve_cwd_label=config_file_path.parent == cwd,
            )
    else:
        workspace_root_input = repo_path.parent.as_posix()

    summary_url = display_url or config_url

    # Offering the choice inline keeps URL mode to a single prompt: confirming
    # accepts the default root, a number picks a different declared one.
    offer_choice = len(workspace_candidates) > 1
    answers = "[y/N]" if not offer_choice else f"[y/N/1-{len(workspace_candidates)}]"
    interactive = not args.dry_run and not getattr(args, "assume_yes", False)
    # Only an answered choice can move the workspace, so anything else is
    # already settled and previews in place.
    workspace_settled = not (offer_choice and interactive)

    def announce_placement() -> None:
        """Log where the entry lands, reading the settled workspace root."""
        placement = _resolve_placement(
            workspace_root_input,
            repo_name,
            repo_path,
            url_mode=url_mode,
            cwd=cwd,
        )
        log.info(
            "  %s•%s workspace: %s%s%s",
            Fore.BLUE,
            Style.RESET_ALL,
            Fore.MAGENTA,
            placement.workspace_label,
            Style.RESET_ALL,
        )
        log.info(
            "  %s↳%s path: %s%s%s",
            Fore.BLUE,
            Style.RESET_ALL,
            Fore.BLUE,
            placement.display_path,
            Style.RESET_ALL,
        )

    explicit_depth = getattr(args, "depth", None)
    if explicit_depth is not None and explicit_depth < 1:
        log.error("--depth must be a positive integer (got %s)", explicit_depth)
        return

    preflight: _Preflight | None = None
    attach_target: _Located | None = None
    if alias_arg is not None:
        workspace_path = _resolve_workspace_path(
            workspace_root_input,
            None if url_mode else str(repo_path),
            cwd=cwd,
        )
        checkout = (
            workspace_path / repo_name
            if url_mode
            else pathlib.Path(os.path.normpath(repo_path))
        )
        preflight = _preflight_alias(
            name=repo_name,
            alias=alias_arg,
            workspace_path=workspace_path,
            checkout=checkout,
            config_file_path=config_file_path,
            explicit=bool(getattr(args, "config", None)),
            include_project=not getattr(args, "no_project", False),
            cwd=cwd,
            flags=_AttachFlags(
                pin=pin_rev,
                depth=explicit_depth,
                shallow=bool(getattr(args, "shallow", False)),
                name=override_name,
                url=repo_input if url_mode else explicit_url,
                workspace=workspace_root_arg,
            ),
            path_mode=not url_mode,
            known=configured.known if configured is not None else None,
            plan=configured.plan if configured is not None else None,
            expanded=configured.expanded if configured is not None else None,
        )
        if configured is not None:
            for problem in configured.problems:
                log.warning("%s", problem)
        if preflight.refusal:
            log.error("%s", preflight.refusal)
            return
        if preflight.plan.target is not None:
            log.info(
                "'%s' is defined in %s; editing that file.",
                repo_name,
                PrivatePath(preflight.plan.target),
            )
            config_file_path = preflight.plan.target
        attach_target = preflight.located

    attaching = attach_target is not None
    explicit_arg = bool(getattr(args, "config", None))
    prospective_checkout = (
        None
        if attaching
        else (
            _resolve_workspace_path(workspace_root_input, None, cwd=cwd) / repo_name
            if url_mode
            else pathlib.Path(os.path.normpath(repo_path))
        )
    )
    config_file_path = _validate_or_route_default_target(
        config_file_path,
        checkout=prospective_checkout,
        cwd=cwd,
        home=pathlib.Path.home(),
        explicit=explicit_arg,
        creates_new_default=(
            resolution.creates_new_default
            and (preflight is None or preflight.plan.target is None)
        ),
    )

    question = (
        f"Attach alias '{alias_arg}' to this repository?"
        if attaching
        else (
            f"Import this repository with alias '{alias_arg}'?"
            if alias_arg is not None
            else "Import this repository?"
        )
    )

    log.info(
        "%sFound %s repository to %s:%s",
        Fore.GREEN,
        "configured" if attaching else "new",
        "alias" if attaching else "import",
        Style.RESET_ALL,
    )
    log.info(
        "  %s+%s %s%s%s (%s%s%s)",
        Fore.GREEN,
        Style.RESET_ALL,
        Fore.CYAN,
        attach_target.name if attach_target is not None else repo_name,
        Style.RESET_ALL,
        Fore.YELLOW,
        summary_url,
        Style.RESET_ALL,
    )
    if attach_target is not None:
        log.info(
            "  %s•%s workspace: %s%s%s",
            Fore.BLUE,
            Style.RESET_ALL,
            Fore.MAGENTA,
            attach_target.label,
            Style.RESET_ALL,
        )
        log.info(
            "  %s↳%s path: %s%s%s",
            Fore.BLUE,
            Style.RESET_ALL,
            Fore.BLUE,
            PrivatePath(attach_target.checkout),
            Style.RESET_ALL,
        )
        log.info(
            "  %s•%s file: %s%s%s",
            Fore.BLUE,
            Style.RESET_ALL,
            Fore.BLUE,
            PrivatePath(config_file_path),
            Style.RESET_ALL,
        )
    elif workspace_settled:
        announce_placement()
    effective_rev = None if attaching else pin_rev or url_rev
    if effective_rev:
        log.info(
            "  %s•%s rev: %s%s%s",
            Fore.BLUE,
            Style.RESET_ALL,
            Fore.YELLOW,
            effective_rev,
            Style.RESET_ALL,
        )

    if attaching:
        shallow, depth = False, None
    else:
        shallow, depth = resolve_clone_depth(
            repo_path,
            explicit_shallow=bool(getattr(args, "shallow", False)),
            explicit_depth=explicit_depth,
        )
    if depth is not None:
        log.info(
            "  %s•%s depth: %s%s%s",
            Fore.BLUE,
            Style.RESET_ALL,
            Fore.YELLOW,
            depth,
            Style.RESET_ALL,
        )
    elif shallow:
        log.info(
            "  %s•%s shallow: %strue%s",
            Fore.BLUE,
            Style.RESET_ALL,
            Fore.YELLOW,
            Style.RESET_ALL,
        )

    if offer_choice:
        log.info(
            "  %s•%s workspace roots in %s%s%s:",
            Fore.BLUE,
            Style.RESET_ALL,
            Fore.BLUE,
            PrivatePath(config_file_path),
            Style.RESET_ALL,
        )
        for index, candidate in enumerate(workspace_candidates, start=1):
            log.info(
                "      %s%d)%s %s%s%s%s",
                Fore.YELLOW,
                index,
                Style.RESET_ALL,
                Fore.MAGENTA,
                candidate,
                Style.RESET_ALL,
                " (default)" if index == 1 else "",
            )

    prompt_text = f"{Fore.CYAN}?{Style.RESET_ALL} {question} {answers}: "
    prompted = False

    if args.dry_run:
        log.info(
            "%s?%s %s %s: %sskipped (dry-run)%s",
            Fore.CYAN,
            Style.RESET_ALL,
            question,
            answers,
            Fore.YELLOW,
            Style.RESET_ALL,
        )
    elif getattr(args, "assume_yes", False):
        log.info(
            "%s?%s %s %s: %sy (auto-confirm)%s",
            Fore.CYAN,
            Style.RESET_ALL,
            question,
            answers,
            Fore.GREEN,
            Style.RESET_ALL,
        )
    else:
        prompted = True
        try:
            response = input(prompt_text)
        except EOFError:
            response = ""
        answer = response.strip().lower()

        chosen: str | None = None
        if answer in {"y", "yes"}:
            chosen = workspace_root_input
        elif offer_choice and answer.isdecimal():
            # ``isdecimal()`` and not ``isdigit()``: the latter accepts
            # characters such as '²' that ``int()`` then rejects.
            index = int(answer)
            if 1 <= index <= len(workspace_candidates):
                chosen = workspace_candidates[index - 1]

        if chosen is None:
            if attach_target is not None:
                log.info(
                    "Aborted: alias '%s' was not attached to '%s'; nothing changed.",
                    alias_arg,
                    attach_target.name,
                )
            else:
                log.info(
                    "Aborted import of '%s' from %s",
                    repo_name,
                    repo_input if url_mode else PrivatePath(repo_path),
                )
            return
        workspace_root_input = chosen

    if not workspace_settled and not attaching:
        # The answer above may have swapped in a different declared root, so
        # the placement is only announced once it can no longer change.
        announce_placement()

    target_str = (
        str(preflight.plan.target)
        if preflight is not None and preflight.plan.target is not None
        else args.config
    )
    add_repo(
        name=repo_name,
        url=config_url,
        config_file_path_str=target_str,
        path=None if url_mode else str(repo_path),
        workspace_root_path=workspace_root_input,
        dry_run=args.dry_run,
        merge_duplicates=args.merge_duplicates,
        rev=effective_rev,
        shallow=shallow,
        depth=depth,
        alias=alias_arg,
        include_project=not getattr(args, "no_project", False),
        report_unreadable=False,
        explicit=bool(getattr(args, "config", None)),
        preflight=None if prompted else preflight,
    )


def add_repo(
    name: str,
    url: str,
    config_file_path_str: str | None,
    path: str | None,
    workspace_root_path: str | None,
    dry_run: bool,
    *,
    merge_duplicates: bool = True,
    rev: str | None = None,
    shallow: bool = False,
    depth: int | None = None,
    alias: str | None = None,
    include_project: bool = True,
    report_unreadable: bool = True,
    explicit: bool | None = None,
    preflight: _Preflight | None = None,
) -> None:
    """Add a repository to the vcspull configuration.

    Parameters
    ----------
    name : str
        Repository name for the config
    url : str
        Repository URL
    config_file_path_str : str | None
        Path to config file, or None to use default
    path : str | None
        Local path where repo will be cloned
    workspace_root_path : str | None
        Workspace root to use in config
    dry_run : bool
        If True, preview changes without writing
    rev : str | None
        Commit, tag, or branch to record as ``working_copy.rev``.
    shallow : bool
        If ``True``, record ``git.depth: 1`` for the repository.
    depth : int | None
        If set, record ``git.depth: N`` for the repository.
    alias : str | None
        Extra handle to record as ``alias``, or attach to an existing entry.
    include_project : bool
        Whether project configs count when checking for handle collisions.
    report_unreadable : bool
        Whether to log unreadable sibling config files.
    explicit : bool, optional
        Whether the target file was explicitly named with ``-f``.
    preflight : _Preflight, optional
        Pre-validated state from :func:`handle_add_command`.
    """
    # Determine config file
    resolution = _resolve_config_file(config_file_path_str)
    if resolution.ambiguous or resolution.path is None:
        log.error(
            "Multiple home config files found, please specify one with -f/--file",
        )
        return
    config_file_path = resolution.path
    cwd = pathlib.Path.cwd()
    home = pathlib.Path.home()
    workspace_path = _resolve_workspace_path(
        workspace_root_path,
        path,
        cwd=cwd,
    )
    identity = workspace_path / name
    checkout = (
        pathlib.Path(os.path.normpath(expand_dir(pathlib.Path(path), cwd)))
        if path is not None
        else identity
    )
    named = bool(config_file_path_str) if explicit is None else explicit
    attach_flags = _AttachFlags(
        pin=rev,
        depth=depth,
        shallow=shallow,
        url=url,
    )

    redirected = False
    if alias is not None:
        if preflight is None:
            preflight = _preflight_alias(
                name=name,
                alias=alias,
                workspace_path=workspace_path,
                checkout=checkout,
                config_file_path=config_file_path,
                explicit=named,
                include_project=include_project,
                cwd=cwd,
                report_unreadable=report_unreadable,
                flags=attach_flags,
                path_mode=path is not None,
            )
            if preflight.plan.target is not None:
                log.info(
                    "'%s' is defined in %s; editing that file.",
                    name,
                    PrivatePath(preflight.plan.target),
                )
                config_file_path = preflight.plan.target
                redirected = True
        else:
            if preflight.plan.target is not None:
                config_file_path = preflight.plan.target
                redirected = True
        if preflight.refusal:
            log.error("%s", preflight.refusal)
            return

    attaching_existing = (
        alias is not None and preflight is not None and preflight.located is not None
    )
    routed_path = _validate_or_route_default_target(
        config_file_path,
        checkout=None if attaching_existing else checkout,
        cwd=cwd,
        home=home,
        explicit=named,
        creates_new_default=resolution.creates_new_default and not redirected,
    )
    if resolution.creates_new_default and not redirected:
        log.info(
            "No config specified and no default found, will create at %s",
            PrivatePath(routed_path),
        )
    config_file_path = routed_path
    display_config_path = str(PrivatePath(config_file_path))

    if attaching_existing and preflight is not None and preflight.located is not None:
        attach_file = preflight.plan.target or config_file_path
        _attach_alias(
            located=preflight.located,
            items=preflight.plan.items,
            alias=alias,
            known=preflight.known,
            target=attach_file,
            dry_run=dry_run,
            display_config_path=str(PrivatePath(attach_file)),
            cwd=cwd,
            explicit=named,
            checked=preflight.edited,
            expanded=preflight.expanded,
        )
        return

    known = preflight.known if preflight is not None else []
    reuse_loaded = preflight.loaded if preflight is not None else None

    # Load existing config
    raw_config: dict[str, object]
    duplicate_root_occurrences: dict[str, list[object]]
    top_level_items: list[tuple[str, object]]

    if reuse_loaded is not None:
        raw_config, duplicate_root_occurrences, top_level_items = copy.deepcopy(
            reuse_loaded
        )
    elif config_file_path.exists() and config_file_path.is_file():
        try:
            (
                raw_config,
                duplicate_root_occurrences,
                top_level_items,
            ) = DuplicateAwareConfigReader.load_with_duplicates(config_file_path)
        except TypeError:
            log.exception(
                "Config file %s is not a valid YAML dictionary.",
                display_config_path,
            )
            return
        except Exception:
            log.exception(
                "Error loading YAML from %s. Aborting.",
                PrivatePath(config_file_path),
            )
            if log.isEnabledFor(logging.DEBUG):
                traceback.print_exc()
            return
    else:
        raw_config = {}
        duplicate_root_occurrences = {}
        top_level_items = []
        log.info(
            "Config file %s not found. A new one will be created.",
            display_config_path,
        )

    explicit_dot = workspace_root_path in {".", "./"}

    preferred_label = workspace_root_label(
        workspace_path,
        cwd=cwd,
        home=home,
        preserve_cwd_label=explicit_dot,
    )

    if alias is not None and (
        project_warning := project_handle_warning(
            known, name, alias, identity=identity, target=config_file_path
        )
    ):
        log.warning("Adding '%s': %s", name, project_warning)

    alias_note = f" with alias '{alias}'" if alias is not None else ""
    try:
        new_repo_entry = build_repo_entry(
            url, rev=rev, shallow=shallow, depth=depth, alias=alias
        )
    except VCSPullError as error:
        log.error("%s: %s", name, error)  # noqa: TRY400
        return

    def _ensure_workspace_label_for_merge(
        config_data: dict[str, object],
    ) -> tuple[str, bool]:
        workspace_map: dict[pathlib.Path, str] = {}
        for label, section in config_data.items():
            if not isinstance(section, dict):
                continue
            try:
                path_key = canonicalize_workspace_path(label, cwd=cwd)
            except (OSError, ValueError):
                continue
            workspace_map[path_key] = label

        existing_label = workspace_map.get(workspace_path)
        relabelled = False

        if explicit_dot:
            workspace_label = "./"
            if existing_label and existing_label != "./":
                config_data["./"] = config_data.pop(existing_label)
                relabelled = True
            else:
                config_data.setdefault("./", {})
        elif existing_label is None:
            workspace_label = preferred_label
            config_data.setdefault(workspace_label, {})
        else:
            workspace_label = existing_label

        if workspace_label not in config_data:
            config_data[workspace_label] = {}

        return workspace_label, relabelled

    def _prepare_no_merge_items(
        items: list[_OrderedItem],
    ) -> tuple[str, int, bool]:
        matching_indexes: list[int] = []
        for idx, entry in enumerate(items):
            section = entry["section"]
            if not isinstance(section, dict):
                continue
            try:
                path_key = canonicalize_workspace_path(entry["label"], cwd=cwd)
            except (OSError, ValueError):
                continue
            if path_key == workspace_path:
                matching_indexes.append(idx)

        relabelled = False

        if explicit_dot:
            if matching_indexes:
                for idx in matching_indexes:
                    if items[idx]["label"] != "./":
                        items[idx]["label"] = "./"
                        relabelled = True
                target_index = matching_indexes[-1]
            else:
                items.append({"label": "./", "section": {}})
                target_index = len(items) - 1
            workspace_label = items[target_index]["label"]
            return workspace_label, target_index, relabelled

        if not matching_indexes:
            workspace_label = preferred_label
            items.append({"label": workspace_label, "section": {}})
            target_index = len(items) - 1
            return workspace_label, target_index, relabelled

        target_index = matching_indexes[-1]
        workspace_label = items[target_index]["label"]
        return workspace_label, target_index, relabelled

    config_was_relabelled = False
    duplicate_merge_conflicts: list[str] = []
    duplicate_merge_changes = 0
    duplicate_merge_details: list[tuple[str, int]] = []

    if merge_duplicates:
        (
            raw_config,
            duplicate_merge_conflicts,
            duplicate_merge_changes,
            duplicate_merge_details,
        ) = merge_duplicate_workspace_roots(raw_config, duplicate_root_occurrences)
        for message in duplicate_merge_conflicts:
            log.warning(message)

        if duplicate_merge_changes and duplicate_merge_details:
            for label, occurrence_count in duplicate_merge_details:
                log.info(
                    "%s•%s Merged %s%d%s duplicate entr%s for workspace root %s%s%s",
                    Fore.BLUE,
                    Style.RESET_ALL,
                    Fore.YELLOW,
                    occurrence_count,
                    Style.RESET_ALL,
                    "y" if occurrence_count == 1 else "ies",
                    Fore.MAGENTA,
                    label,
                    Style.RESET_ALL,
                )

        workspace_label, relabelled = _ensure_workspace_label_for_merge(raw_config)
        config_was_relabelled = relabelled
        workspace_section = raw_config.get(workspace_label)
        if not isinstance(workspace_section, dict):
            log.error(
                "Workspace root '%s' in configuration is not a dictionary. Aborting.",
                workspace_label,
            )
            return

        existing_config = workspace_section.get(name)
        add_action = _classify_add_action(existing_config)

        if add_action == AddAction.SKIP_PINNED:
            reason = get_pin_reason(existing_config)
            log.warning(
                "Repository '%s' is pinned%s — skipping",
                name,
                f" ({reason})" if reason else "",
            )
            if (duplicate_merge_changes > 0 or config_was_relabelled) and not dry_run:
                if _save_config_or_log_error(
                    lambda: save_config(config_file_path, raw_config),
                    config_file_path=config_file_path,
                ):
                    log.info(
                        "%s✓%s Workspace label adjustments saved to %s%s%s.",
                        Fore.GREEN,
                        Style.RESET_ALL,
                        Fore.BLUE,
                        display_config_path,
                        Style.RESET_ALL,
                    )
            elif (duplicate_merge_changes > 0 or config_was_relabelled) and dry_run:
                log.info(
                    "%s→%s Would save workspace label adjustments to %s%s%s.",
                    Fore.YELLOW,
                    Style.RESET_ALL,
                    Fore.BLUE,
                    display_config_path,
                    Style.RESET_ALL,
                )
            return
        elif add_action == AddAction.SKIP_EXISTING:
            current_url = _extract_current_url(existing_config)

            log.warning(
                "Repository '%s' already exists under '%s'. Current URL: %s. "
                "To update, remove and re-add, or edit the config file manually.",
                name,
                workspace_label,
                current_url,
            )

            if (duplicate_merge_changes > 0 or config_was_relabelled) and not dry_run:
                if _save_config_or_log_error(
                    lambda: save_config(config_file_path, raw_config),
                    config_file_path=config_file_path,
                ):
                    log.info(
                        "%s✓%s Workspace label adjustments saved to %s%s%s.",
                        Fore.GREEN,
                        Style.RESET_ALL,
                        Fore.BLUE,
                        display_config_path,
                        Style.RESET_ALL,
                    )
            elif (duplicate_merge_changes > 0 or config_was_relabelled) and dry_run:
                log.info(
                    "%s→%s Would save workspace label adjustments to %s%s%s.",
                    Fore.YELLOW,
                    Style.RESET_ALL,
                    Fore.BLUE,
                    display_config_path,
                    Style.RESET_ALL,
                )
            return

        if (
            alias is not None
            and duplicate_merge_changes
            and (
                conflict := check_alias_conflict(
                    raw_config,
                    name,
                    alias,
                    known=known,
                    identity=identity,
                    target=config_file_path,
                    cwd=cwd,
                    explicit=named,
                )
            )
        ):
            log.error("Cannot add '%s': %s", name, _with_next_step(conflict))
            return

        workspace_section[name] = copy.deepcopy(new_repo_entry)

        if dry_run:
            log.info(
                "%s→%s Would add %s'%s'%s (%s%s%s) to %s%s%s under '%s%s%s'%s.",
                Fore.YELLOW,
                Style.RESET_ALL,
                Fore.CYAN,
                name,
                Style.RESET_ALL,
                Fore.YELLOW,
                url,
                Style.RESET_ALL,
                Fore.BLUE,
                display_config_path,
                Style.RESET_ALL,
                Fore.MAGENTA,
                workspace_label,
                Style.RESET_ALL,
                alias_note,
            )
            return

        if _save_config_or_log_error(
            lambda: save_config(config_file_path, raw_config),
            config_file_path=config_file_path,
        ):
            log.info(
                "%s✓%s Successfully added %s'%s'%s (%s%s%s) to %s%s%s "
                "under '%s%s%s'%s.",
                Fore.GREEN,
                Style.RESET_ALL,
                Fore.CYAN,
                name,
                Style.RESET_ALL,
                Fore.YELLOW,
                url,
                Style.RESET_ALL,
                Fore.BLUE,
                display_config_path,
                Style.RESET_ALL,
                Fore.MAGENTA,
                workspace_label,
                Style.RESET_ALL,
                alias_note,
            )
        return

    ordered_items = _build_ordered_items(top_level_items, raw_config)

    workspace_label, target_index, relabelled = _prepare_no_merge_items(ordered_items)
    config_was_relabelled = relabelled

    duplicate_sections = _collect_duplicate_sections(ordered_items)
    for label, sections in duplicate_sections.items():
        occurrence_count = len(sections)
        log.warning(
            "%s•%s Duplicate workspace root %s%s%s appears %s%d%s time%s; "
            "skipping merge because --no-merge was provided.",
            Fore.BLUE,
            Style.RESET_ALL,
            Fore.MAGENTA,
            label,
            Style.RESET_ALL,
            Fore.YELLOW,
            occurrence_count,
            Style.RESET_ALL,
            "" if occurrence_count == 1 else "s",
        )

    raw_config_view = _aggregate_from_ordered_items(ordered_items)
    workspace_section_view = raw_config_view.get(workspace_label)
    if workspace_section_view is None:
        workspace_section_view = {}
        raw_config_view[workspace_label] = workspace_section_view

    if not isinstance(workspace_section_view, dict):
        log.error(
            "Workspace root '%s' in configuration is not a dictionary. Aborting.",
            workspace_label,
        )
        return

    existing_config = workspace_section_view.get(name)
    no_merge_add_action = _classify_add_action(existing_config)

    if no_merge_add_action == AddAction.SKIP_PINNED:
        reason = get_pin_reason(existing_config)
        log.warning(
            "Repository '%s' is pinned%s — skipping",
            name,
            f" ({reason})" if reason else "",
        )
        if config_was_relabelled:
            if dry_run:
                log.info(
                    "%s→%s Would save workspace label adjustments to %s%s%s.",
                    Fore.YELLOW,
                    Style.RESET_ALL,
                    Fore.BLUE,
                    display_config_path,
                    Style.RESET_ALL,
                )
            else:
                if _save_config_or_log_error(
                    lambda: _save_ordered_items(config_file_path, ordered_items),
                    config_file_path=config_file_path,
                ):
                    log.info(
                        "%s✓%s Workspace label adjustments saved to %s%s%s.",
                        Fore.GREEN,
                        Style.RESET_ALL,
                        Fore.BLUE,
                        display_config_path,
                        Style.RESET_ALL,
                    )
        return
    elif no_merge_add_action == AddAction.SKIP_EXISTING:
        current_url = _extract_current_url(existing_config)

        log.warning(
            "Repository '%s' already exists under '%s'. Current URL: %s. "
            "To update, remove and re-add, or edit the config file manually.",
            name,
            workspace_label,
            current_url,
        )

        if config_was_relabelled:
            if dry_run:
                log.info(
                    "%s→%s Would save workspace label adjustments to %s%s%s.",
                    Fore.YELLOW,
                    Style.RESET_ALL,
                    Fore.BLUE,
                    display_config_path,
                    Style.RESET_ALL,
                )
            else:
                if _save_config_or_log_error(
                    lambda: _save_ordered_items(config_file_path, ordered_items),
                    config_file_path=config_file_path,
                ):
                    log.info(
                        "%s✓%s Workspace label adjustments saved to %s%s%s.",
                        Fore.GREEN,
                        Style.RESET_ALL,
                        Fore.BLUE,
                        display_config_path,
                        Style.RESET_ALL,
                    )
        return

    target_section = ordered_items[target_index]["section"]
    if not isinstance(target_section, dict):
        log.error(
            "Workspace root '%s' in configuration is not a dictionary. Aborting.",
            ordered_items[target_index]["label"],
        )
        return

    if alias is not None and (
        conflict := check_alias_conflict(
            raw_config_view,
            name,
            alias,
            known=known,
            identity=identity,
            target=config_file_path,
            cwd=cwd,
            explicit=named,
        )
    ):
        log.error("Cannot add '%s': %s", name, _with_next_step(conflict))
        return

    target_section[name] = copy.deepcopy(new_repo_entry)
    workspace_section_view[name] = copy.deepcopy(new_repo_entry)

    if dry_run:
        log.info(
            "%s→%s Would add %s'%s'%s (%s%s%s) to %s%s%s under '%s%s%s'%s.",
            Fore.YELLOW,
            Style.RESET_ALL,
            Fore.CYAN,
            name,
            Style.RESET_ALL,
            Fore.YELLOW,
            url,
            Style.RESET_ALL,
            Fore.BLUE,
            display_config_path,
            Style.RESET_ALL,
            Fore.MAGENTA,
            workspace_label,
            Style.RESET_ALL,
            alias_note,
        )
        return

    if _save_config_or_log_error(
        lambda: _save_ordered_items(config_file_path, ordered_items),
        config_file_path=config_file_path,
    ):
        log.info(
            "%s✓%s Successfully added %s'%s'%s (%s%s%s) to %s%s%s under '%s%s%s'%s.",
            Fore.GREEN,
            Style.RESET_ALL,
            Fore.CYAN,
            name,
            Style.RESET_ALL,
            Fore.YELLOW,
            url,
            Style.RESET_ALL,
            Fore.BLUE,
            display_config_path,
            Style.RESET_ALL,
            Fore.MAGENTA,
            workspace_label,
            Style.RESET_ALL,
            alias_note,
        )
