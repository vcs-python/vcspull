#!/usr/bin/env python3
"""Generate the JSON Schema for vcspull configuration files.

Builds the schema from the TypedDicts in ``vcspull.types`` with pydantic and
writes ``docs/_static/schemas/vcspull.schema.json``. Editors that read a
``# yaml-language-server: $schema=...`` comment use it for completion and
inline checks.

pydantic is a dev dependency only; vcspull itself never imports it. The
generator needs Python 3.12 or newer, because pydantic rejects
``typing.TypedDict`` on older versions.

Run ``python scripts/generate_schema.py`` after changing the config types;
``--check`` exits nonzero when the committed file is out of date.
"""

from __future__ import annotations

import argparse
import json
import pathlib
import sys
import typing as t

from vcspull.types import (
    GitFilterAutoDict,
    GitFilterBlobLimitDict,
    GitFilterBlobNoneDict,
    GitFilterCombineDict,
    GitFilterObjectTypeDict,
    GitFilterSparseOidDict,
    GitFilterTreeDict,
    GitOptionsDict,
    RepoOptionsDict,
    RepoPinDict,
    WorktreeConfigDict,
)

try:
    from pydantic import TypeAdapter
except ImportError:  # pytest imports this module even without the dev group
    TypeAdapter = None  # type: ignore[assignment,misc]


class _RemoteSchemaDict(t.TypedDict):
    """A remote written as a mapping instead of a URL string."""

    fetch_url: str
    """URL to fetch from."""

    push_url: str
    """URL to push to."""


class _RepoEntrySchemaDict(t.TypedDict, total=False):
    """A repository entry as written in a config file.

    ``vcspull.types.RepoEntryDict`` requires ``repo``, but config files may
    use ``url`` instead; the schema requires one of the two.
    """

    repo: str
    """VCS URL, e.g. ``git+https://github.com/user/repo.git``."""

    url: str
    """Alternative spelling of ``repo``."""

    rev: str
    """Deprecated: use ``options.rev``."""

    shallow: bool
    """Deprecated: use ``git_options.shallow``."""

    depth: int
    """Deprecated: use ``git_options.depth``."""

    options: RepoOptionsDict
    """Revision to check out, and which vcspull commands may rewrite this entry."""

    git_options: GitOptionsDict
    """Git-only clone settings: ``shallow``, ``depth``, and ``filter``."""

    remotes: dict[str, str | _RemoteSchemaDict]
    """Extra git remotes, by name."""

    worktrees: list[WorktreeConfigDict]
    """Git worktrees to check out alongside the clone."""

    shell_command_after: list[str]
    """Shell commands to run in the checkout after it syncs."""

    metadata: dict[str, t.Any]
    """Bookkeeping written by vcspull, such as ``imported_from``."""


#: Workspace root -> repository name -> URL string or entry mapping.
ConfigFileSchema = dict[str, dict[str, str | _RepoEntrySchemaDict]]

#: TypedDicts that get field descriptions and ``additionalProperties: false``.
_STRICT_TYPEDDICTS: tuple[t.Any, ...] = (
    GitFilterAutoDict,
    GitFilterBlobLimitDict,
    GitFilterBlobNoneDict,
    GitFilterCombineDict,
    GitFilterObjectTypeDict,
    GitFilterSparseOidDict,
    GitFilterTreeDict,
    GitOptionsDict,
    RepoOptionsDict,
    RepoPinDict,
    WorktreeConfigDict,
    _RemoteSchemaDict,
    _RepoEntrySchemaDict,
)

_FILTER_MAPPING_DEFS = (
    "GitFilterBlobNoneDict",
    "GitFilterBlobLimitDict",
    "GitFilterTreeDict",
    "GitFilterObjectTypeDict",
    "GitFilterSparseOidDict",
    "GitFilterAutoDict",
    "GitFilterCombineDict",
)

DEFAULT_OUTPUT = (
    pathlib.Path(__file__).resolve().parent.parent
    / "docs"
    / "_static"
    / "schemas"
    / "vcspull.schema.json"
)


def _group_filter_entries(anyof: list[dict[str, t.Any]]) -> list[dict[str, t.Any]]:
    """Group pydantic's flat string-or-mapping ``anyOf`` as string, then mappings.

    Grouping keeps the schema readable; ``anyOf`` is unaffected by nesting.
    """
    assert len(anyof) == 1 + len(_FILTER_MAPPING_DEFS), anyof
    mappings = {
        "anyOf": [{"$ref": f"#/$defs/{name}"} for name in _FILTER_MAPPING_DEFS],
        "description": "Partial-clone filter as a mapping, selected by 'kind'.",
    }
    return [anyof[0], mappings]


def _add_constraints(schema: dict[str, t.Any]) -> dict[str, t.Any]:
    """Add the checks a TypedDict annotation cannot express."""
    defs = schema["$defs"]

    defs["GitFilterBlobLimitDict"]["properties"]["size"]["anyOf"] = [
        {"type": "integer", "minimum": 0},
        {"type": "string", "pattern": r"^\d+[kKmMgG]?$"},
    ]
    defs["GitFilterTreeDict"]["properties"]["depth"]["minimum"] = 0
    defs["GitFilterSparseOidDict"]["properties"]["oid"]["minLength"] = 1

    combine_filters = defs["GitFilterCombineDict"]["properties"]["filters"]
    combine_filters["minItems"] = 1
    combine_filters["items"]["anyOf"] = _group_filter_entries(
        combine_filters["items"]["anyOf"],
    )

    filter_prop = defs["GitOptionsDict"]["properties"]["filter"]
    *entries, array = filter_prop["anyOf"]
    assert array["type"] == "array", array
    array["minItems"] = 1
    array["items"]["anyOf"] = _group_filter_entries(array["items"]["anyOf"])
    filter_prop["anyOf"] = [*_group_filter_entries(entries), array]

    defs["_RepoEntrySchemaDict"]["anyOf"] = [
        {"required": ["repo"]},
        {"required": ["url"]},
    ]
    return schema


def build_schema() -> dict[str, t.Any]:
    """Return the config file JSON Schema.

    Raises
    ------
    RuntimeError
        If pydantic, from the ``dev`` dependency group, is not installed.
    """
    if TypeAdapter is None:
        msg = "generating the schema needs pydantic from the 'dev' dependency group"
        raise RuntimeError(msg)

    for typed_dict in _STRICT_TYPEDDICTS:
        typed_dict.__pydantic_config__ = {
            "use_attribute_docstrings": True,
            "extra": "forbid",
        }

    schema = _add_constraints(TypeAdapter(ConfigFileSchema).json_schema())
    return {
        "$schema": "https://json-schema.org/draft/2020-12/schema",
        "title": "vcspull configuration",
        **schema,
    }


def render_schema() -> str:
    """Return the schema as stable JSON text."""
    return json.dumps(build_schema(), indent=2, sort_keys=True) + "\n"


def main(argv: list[str] | None = None) -> int:
    """Write the schema, or with ``--check`` report whether it is current."""
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--output", type=pathlib.Path, default=DEFAULT_OUTPUT)
    parser.add_argument(
        "--check",
        action="store_true",
        help="exit 1 if the schema file is out of date",
    )
    args = parser.parse_args(argv)
    rendered = render_schema()

    if args.check:
        current = args.output.read_text() if args.output.exists() else ""
        if current != rendered:
            print(
                f"{args.output} is out of date; "
                "run `python scripts/generate_schema.py`",
                file=sys.stderr,
            )
            return 1
        return 0

    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(rendered)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
