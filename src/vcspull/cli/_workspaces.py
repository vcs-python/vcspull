"""Workspace and group selection helpers for vcspull CLI."""

from __future__ import annotations

import fnmatch
import pathlib
import typing as t

from vcspull._internal.private_path import PrivatePath
from vcspull.config import canonicalize_workspace_path, workspace_root_label
from vcspull.util import expand_user

from ._output import repo_label

if t.TYPE_CHECKING:
    import argparse

    from vcspull.types import ConfigDict

    from ._colors import Colors
    from ._output import OutputFormatter


def add_group_argument(parser: argparse.ArgumentParser) -> None:
    """Add the repeatable ``--group`` option to *parser*.

    Examples
    --------
    >>> import argparse
    >>> parser = argparse.ArgumentParser()
    >>> add_group_argument(parser)
    >>> parser.parse_args(["--group", "web", "--group", "docs"]).groups
    ['web', 'docs']
    """
    parser.add_argument(
        "--group",
        action="append",
        default=[],
        dest="groups",
        metavar="NAME",
        help=(
            "only repos in this group ('groups:' key); repeat it to include "
            "more groups. Terms and --workspace narrow the groups further"
        ),
    )


def _normalize_workspace_label(
    workspace_root: str,
    *,
    cwd: pathlib.Path,
    home: pathlib.Path,
) -> str:
    canonical_path = canonicalize_workspace_path(workspace_root, cwd=cwd)
    return workspace_root_label(canonical_path, cwd=cwd, home=home)


def _repo_workspace_label(
    repo: ConfigDict,
    *,
    cwd: pathlib.Path,
    home: pathlib.Path,
) -> str:
    raw_label = repo.get("workspace_root")
    if raw_label:
        return _normalize_workspace_label(str(raw_label), cwd=cwd, home=home)

    repo_path = expand_user(pathlib.Path(repo["path"]))
    return workspace_root_label(repo_path.parent, cwd=cwd, home=home)


def filter_by_workspace(
    repos: list[ConfigDict],
    workspace_root: str | None,
    *,
    cwd: pathlib.Path | None = None,
    home: pathlib.Path | None = None,
) -> list[ConfigDict]:
    """Filter repositories by workspace root pattern."""
    if not workspace_root:
        return repos

    cwd = cwd or pathlib.Path.cwd()
    home = home or pathlib.Path.home()

    normalized_filter = _normalize_workspace_label(
        workspace_root,
        cwd=cwd,
        home=home,
    )
    has_glob = any(char in workspace_root for char in "*?[]")

    filtered: list[ConfigDict] = []
    for repo in repos:
        root_label = _repo_workspace_label(repo, cwd=cwd, home=home)
        if has_glob:
            if fnmatch.fnmatch(root_label, workspace_root) or fnmatch.fnmatch(
                root_label,
                normalized_filter,
            ):
                filtered.append(repo)
        elif root_label == normalized_filter:
            filtered.append(repo)
    return filtered


def drop_skipped(
    repos: list[ConfigDict],
    formatter: OutputFormatter,
    colors: Colors,
    *,
    quiet: bool = False,
) -> list[ConfigDict]:
    """Return the *repos* that apply here, printing one line per reason for others.

    Examples
    --------
    >>> from vcspull.cli._colors import ColorMode, Colors
    >>> from vcspull.cli._output import OutputFormatter
    >>> repo = {"name": "jq", "path": "/c/jq", "skip_reason": "env CI is not set"}
    >>> drop_skipped([repo], OutputFormatter(), Colors(ColorMode.NEVER))
    - skipped /c/jq: env CI is not set
    []
    """
    skipped: dict[str, list[str]] = {}
    for repo in repos:
        if "skip_reason" in repo:
            path = str(PrivatePath(repo["path"]))
            skipped.setdefault(repo["skip_reason"], []).append(
                repo_label(path, repo.get("alias"))
            )
    if not quiet:
        for reason, paths in skipped.items():
            formatter.emit_text(
                f"{colors.muted('-')} skipped {', '.join(paths)}: {reason}"
            )
    return [repo for repo in repos if "skip_reason" not in repo]
