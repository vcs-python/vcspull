"""Tests for the config JSON Schema generator."""

from __future__ import annotations

import sys
import typing as t

import pytest

pytest.importorskip("pydantic")
jsonschema = pytest.importorskip("jsonschema")

import generate_schema  # noqa: E402

from vcspull import config, exc  # noqa: E402

if t.TYPE_CHECKING:
    import pathlib

pytestmark = pytest.mark.skipif(
    sys.version_info < (3, 12),
    reason="pydantic needs typing_extensions.TypedDict before Python 3.12",
)


def test_schema_is_fresh() -> None:
    """The committed schema matches what the generator produces."""
    assert generate_schema.main(["--check"]) == 0, (
        "run `python scripts/generate_schema.py` to refresh the schema"
    )


class EntryAgreementFixture(t.NamedTuple):
    """A repository entry, and whether both schema and loader accept it."""

    test_id: str
    entry: dict[str, t.Any]
    valid: bool


_REPO = "git+https://example.com/repo.git"

ENTRY_AGREEMENT_FIXTURES: list[EntryAgreementFixture] = [
    EntryAgreementFixture(
        "filter-spec-string",
        {"repo": _REPO, "git_options": {"filter": "blob:none"}},
        True,
    ),
    EntryAgreementFixture(
        "filter-mapping",
        {
            "repo": _REPO,
            "git_options": {"filter": {"kind": "blob:limit", "size": "1m"}},
        },
        True,
    ),
    EntryAgreementFixture(
        "filter-list",
        {
            "repo": _REPO,
            "git_options": {"filter": ["blob:none", {"kind": "tree", "depth": 0}]},
        },
        True,
    ),
    EntryAgreementFixture(
        "filter-combine-string",
        {"repo": _REPO, "git_options": {"filter": "combine:blob:none+tree:3"}},
        True,
    ),
    EntryAgreementFixture(
        "url-only-with-imported-metadata",
        {
            "url": _REPO,
            "remotes": {"upstream": {"fetch_url": _REPO, "push_url": _REPO}},
            "metadata": {"imported_from": "github:org"},
        },
        True,
    ),
    EntryAgreementFixture(
        "deprecated-options-depth",
        {"repo": _REPO, "options": {"rev": "v1", "depth": 1}},
        True,
    ),
    EntryAgreementFixture(
        "filter-spec-typo",
        {"repo": _REPO, "git_options": {"filter": "blob:nonee"}},
        False,
    ),
    EntryAgreementFixture(
        "filter-bad-size",
        {
            "repo": _REPO,
            "git_options": {"filter": {"kind": "blob:limit", "size": "lots"}},
        },
        False,
    ),
    EntryAgreementFixture(
        "filter-unknown-kind",
        {"repo": _REPO, "git_options": {"filter": {"kind": "nope"}}},
        False,
    ),
    EntryAgreementFixture(
        "filter-bool-depth",
        {"repo": _REPO, "git_options": {"filter": {"kind": "tree", "depth": True}}},
        False,
    ),
    EntryAgreementFixture(
        "filter-empty-oid",
        {"repo": _REPO, "git_options": {"filter": {"kind": "sparse:oid", "oid": ""}}},
        False,
    ),
    EntryAgreementFixture(
        "filter-field-from-another-kind",
        {"repo": _REPO, "git_options": {"filter": {"kind": "blob:none", "size": 1}}},
        False,
    ),
    EntryAgreementFixture(
        "filter-bad-list-item",
        {"repo": _REPO, "git_options": {"filter": ["blob:none", "blob:nonee"]}},
        False,
    ),
    EntryAgreementFixture(
        "git-options-unknown-key",
        {"repo": _REPO, "git_options": {"filtre": "blob:none"}},
        False,
    ),
]


@pytest.mark.parametrize(
    list(EntryAgreementFixture._fields),
    ENTRY_AGREEMENT_FIXTURES,
    ids=[f.test_id for f in ENTRY_AGREEMENT_FIXTURES],
)
def test_schema_and_loader_agree(
    test_id: str,
    entry: dict[str, t.Any],
    valid: bool,
    tmp_path: pathlib.Path,
) -> None:
    """The schema file and the config loader accept and reject the same entries.

    Validating the generated JSON document, rather than asking pydantic again,
    also covers the constraints the generator adds by hand.
    """
    raw_config = {"~/code/": {"repo": entry}}

    try:
        jsonschema.validate(instance=raw_config, schema=generate_schema.build_schema())
    except jsonschema.ValidationError:
        schema_ok = False
    else:
        schema_ok = True

    config_file = tmp_path / ".vcspull.yaml"
    config.save_config_yaml(config_file, raw_config)
    try:
        config.load_configs([config_file])
    except exc.VCSPullException:
        loader_ok = False
    else:
        loader_ok = True

    assert (schema_ok, loader_ok) == (valid, valid)
