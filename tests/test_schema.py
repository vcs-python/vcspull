"""Published editor schema and config-loader agreement."""

from __future__ import annotations

import collections.abc
import json
import pathlib
import random
import subprocess
import sys
import typing as t

import jsonschema
import pytest
import yaml

from vcspull.config import load_configs, save_config_yaml
from vcspull.exc import VCSPullError

ROOT = pathlib.Path(__file__).resolve().parents[1]
SCHEMA = ROOT / "docs" / "_static" / "schemas" / "vcspull.schema.json"


class SchemaCase(t.NamedTuple):
    """Config entry fragment and whether schema and loader must accept it."""

    test_id: str
    expected: bool
    fields: dict[str, t.Any]


CASES: list[SchemaCase] = [
    SchemaCase("minimal-entry", True, {}),
    SchemaCase(
        "tree-depth-max-safe-int",
        True,
        {"git": {"filter": {"kind": "tree", "depth": 2**53 - 1}}},
    ),
    SchemaCase(
        "tree-spec-uint64-max", True, {"git": {"filter": "tree:18446744073709551615"}}
    ),
    SchemaCase(
        "blob-limit-string-uint64-max",
        True,
        {"git": {"filter": {"kind": "blob:limit", "limit": "18446744073709551615"}}},
    ),
    SchemaCase(
        "tree-depth-above-safe-int",
        False,
        {"git": {"filter": {"kind": "tree", "depth": 2**53}}},
    ),
    SchemaCase(
        "blob-limit-int-above-safe-int",
        False,
        {"git": {"filter": {"kind": "blob:limit", "limit": 2**53}}},
    ),
    SchemaCase("git-depth-above-safe-int", False, {"git": {"depth": 2**53}}),
    SchemaCase(
        "working-copy-rev-above-safe-int",
        False,
        {"working_copy": {"rev": 2**53}},
    ),
    SchemaCase("legacy-depth-above-safe-int", False, {"options": {"depth": 2**53}}),
    SchemaCase(
        "legacy-rev-fills-empty-working-copy", True, {"working_copy": {}, "rev": "main"}
    ),
    SchemaCase(
        "legacy-options-rev-with-remote",
        True,
        {"working_copy": {"remote": "origin"}, "options": {"rev": "main"}},
    ),
    SchemaCase(
        "legacy-rev-with-sync-policy",
        True,
        {"working_copy": {"sync": {"dirty": "abort"}}, "rev": "main"},
    ),
    SchemaCase(
        "options-null-rev-clears-selector",
        False,
        {"working_copy": {}, "rev": "main", "options": {"rev": None}},
    ),
    SchemaCase(
        "top-level-null-rev-empty-target", False, {"working_copy": {}, "rev": None}
    ),
    SchemaCase(
        "plain-https-git-inferred", True, {"repo": "https://example.com/r", "git": {}}
    ),
    SchemaCase("scp-unicode-leading-untyped", False, {"repo": "host:éx", "git": {}}),
    SchemaCase(
        "scp-unicode-leading-explicit-git",
        True,
        {"repo": "host:éx", "vcs": "git", "git": {}},
    ),
    SchemaCase(
        "scp-unicode-leading-explicit-hg",
        True,
        {"repo": "host:éx", "vcs": "hg", "hg": {}},
    ),
    SchemaCase("scp-astral-leading-untyped", False, {"repo": "host:𐌀x", "git": {}}),
    SchemaCase("scp-ascii-leading-astral-suffix", True, {"repo": "host:x𐌀", "git": {}}),
    SchemaCase("substring-git-prefix", True, {"repo": "junk git+file://x", "git": {}}),
    SchemaCase(
        "ambiguous-url-explicit-vcs",
        True,
        {"repo": "hg+https://x/git+file://y", "vcs": "git", "git": {}},
    ),
    SchemaCase("scp-single-unicode-untyped", False, {"repo": "host:é", "git": {}}),
    SchemaCase(
        "ambiguous-url-missing-vcs",
        False,
        {"repo": "hg+https://x/git+file://y", "git": {}},
    ),
    SchemaCase("empty-url", False, {"url": ""}),
    SchemaCase(
        "overridden-legacy-depth-wrong-vcs",
        False,
        {"repo": "hg+https://example.com/r", "depth": 2, "options": {"depth": None}},
    ),
    SchemaCase(
        "option-like-remote",
        False,
        {"working_copy": {"branch": "main", "remote": "-bad"}},
    ),
    SchemaCase(
        "nul-in-remote",
        False,
        {"working_copy": {"branch": "main", "remote": "bad\0remote"}},
    ),
    SchemaCase(
        "hg-options-valid",
        True,
        {"url": "hg+https://example.com/r", "hg": {"pull": True}},
    ),
    SchemaCase(
        "svn-integer-rev",
        True,
        {
            "repo": "svn+https://example.com/r",
            "svn": {"depth": "files"},
            "working_copy": {"rev": 2},
        },
    ),
    SchemaCase(
        "git-integral-float-depth",
        True,
        {"git": {"depth": 2.0, "filter": "blob:none", "tls_verify": False}},
    ),
    SchemaCase(
        "combine-nested-list",
        True,
        {
            "git": {
                "filter": {
                    "kind": "combine",
                    "filters": ["blob:none", [{"kind": "tree", "depth": 2}]],
                }
            }
        },
    ),
    SchemaCase(
        "sparse-oid-plus-percent", True, {"git": {"filter": "sparse:oid=a+b%25"}}
    ),
    SchemaCase("tree-hex-unit-g", True, {"git": {"filter": "tree:0xFG"}}),
    SchemaCase("filter-auto", True, {"git": {"filter": "auto"}}),
    SchemaCase(
        "legacy-options-bundle",
        True,
        {
            "options": {
                "shallow": True,
                "depth": None,
                "pin": {"fmt": True},
                "rev": "main",
            }
        },
    ),
    SchemaCase(
        "git-options-overridden-by-git",
        True,
        {"git_options": {"depth": 4, "filter": "blob:none"}, "git": {"depth": 2}},
    ),
    SchemaCase(
        "json-compatible-metadata",
        True,
        {"metadata": {"labels": ["python", None, True, 2.5], "nested": {}}},
    ),
    SchemaCase(
        "remotes-fetch-push-mapping",
        True,
        {
            "remotes": {
                "upstream": {
                    "fetch_url": "git+https://example.com/up.git",
                    "push_url": "git+ssh://example.com/up.git",
                }
            }
        },
    ),
    SchemaCase(
        "worktree-with-sync-policy",
        True,
        {
            "worktrees": [
                {
                    "dir": "../branch",
                    "branch": "main",
                    "sync": {"drift": "keep", "dirty": "abort"},
                }
            ]
        },
    ),
    SchemaCase(
        "null-hook-and-worktrees",
        True,
        {"shell_command_after": None, "worktrees": None},
    ),
    SchemaCase("git-unknown-option", False, {"git": {"deph": 2}}),
    SchemaCase("git-depth-bool", False, {"git": {"depth": True}}),
    SchemaCase("git-depth-fractional", False, {"git": {"depth": 1.5}}),
    SchemaCase("git-filter-empty-list", False, {"git": {"filter": []}}),
    SchemaCase("git-filter-auto-in-list", False, {"git": {"filter": ["auto"]}}),
    SchemaCase(
        "git-filter-auto-in-combine",
        False,
        {"git": {"filter": {"kind": "combine", "filters": ["auto"]}}},
    ),
    SchemaCase(
        "git-filter-negative-depth",
        False,
        {"git": {"filter": {"kind": "tree", "depth": -1}}},
    ),
    SchemaCase(
        "git-filter-depth-uint64-overflow",
        False,
        {"git": {"filter": {"kind": "tree", "depth": 2**64}}},
    ),
    SchemaCase(
        "git-filter-spec-uint64-overflow",
        False,
        {"git": {"filter": "tree:18446744073709551616"}},
    ),
    SchemaCase(
        "git-filter-raw-combine-string",
        False,
        {"git": {"filter": "combine:blob:none+tree:1"}},
    ),
    SchemaCase("git-filter-unknown-kind", False, {"git": {"filter": {"kind": "nope"}}}),
    SchemaCase("git-filter-newline", False, {"git": {"filter": "blob:none\n"}}),
    SchemaCase(
        "overridden-options-depth-bool",
        False,
        {"options": {"depth": False}, "git": {"depth": 2}},
    ),
    SchemaCase(
        "overridden-git-options-depth-bool",
        False,
        {"git_options": {"depth": False}, "git": {"depth": 2}},
    ),
    SchemaCase(
        "overridden-rev-list",
        False,
        {"rev": [], "working_copy": {"branch": "main"}},
    ),
    SchemaCase(
        "overridden-repo-bool",
        False,
        {"repo": False, "url": "git+https://example.com/r.git"},
    ),
    SchemaCase("mismatched-hg-block-on-git", False, {"hg": {}}),
    SchemaCase("mismatched-svn-options-on-git", False, {"svn_options": {}}),
    SchemaCase("mismatched-declared-vcs", False, {"vcs": "svn"}),
    SchemaCase(
        "working-copy-multiple-selectors",
        False,
        {"working_copy": {"branch": "main", "tag": "v1"}},
    ),
    SchemaCase(
        "working-copy-missing-selector",
        False,
        {"working_copy": {"sync": {"dirty": "preserve"}}},
    ),
    SchemaCase("working-copy-rev-bool", False, {"working_copy": {"rev": True}}),
    SchemaCase(
        "working-copy-option-like-branch",
        False,
        {"working_copy": {"branch": "-invalid"}},
    ),
    SchemaCase(
        "working-copy-invalid-drift",
        False,
        {"working_copy": {"branch": "main", "sync": {"drift": "guess"}}},
    ),
    SchemaCase("worktree-missing-dir", False, {"worktrees": [{"branch": "main"}]}),
    SchemaCase(
        "remote-missing-push-url",
        False,
        {"remotes": {"upstream": {"fetch_url": "https://example.com/up.git"}}},
    ),
    SchemaCase("remote-empty-url", False, {"remotes": {"upstream": ""}}),
    SchemaCase(
        "remote-newline-url",
        False,
        {"remotes": {"upstream": "https://example.com/r\n"}},
    ),
    SchemaCase("metadata-non-mapping", False, {"metadata": []}),
    SchemaCase("pin-unknown-operation", False, {"pin": {"sync": True}}),
    SchemaCase("unknown-entry-key", False, {"working_coppy": {"branch": "main"}}),
    SchemaCase("alias-valid-simple", True, {"alias": "libtmux-docs"}),
    SchemaCase("alias-valid-underscore-dot", True, {"alias": "_x.y-z9"}),
    SchemaCase("alias-valid-max-length", True, {"alias": "a" * 255}),
    SchemaCase("alias-invalid-empty", False, {"alias": ""}),
    SchemaCase("alias-invalid-over-max-length", False, {"alias": "a" * 256}),
    SchemaCase("alias-invalid-leading-hyphen", False, {"alias": "-libtmux"}),
    SchemaCase("alias-invalid-leading-dot", False, {"alias": ".libtmux"}),
    SchemaCase("alias-invalid-slash", False, {"alias": "libtmux/docs"}),
    SchemaCase("alias-invalid-glob", False, {"alias": "libtmux-*"}),
    SchemaCase("alias-invalid-trailing-newline", False, {"alias": "libtmux\n"}),
    SchemaCase("alias-invalid-int", False, {"alias": 123}),
    SchemaCase("alias-invalid-bool", False, {"alias": True}),
    SchemaCase("alias-invalid-null", False, {"alias": None}),
    SchemaCase("alias-invalid-list", False, {"alias": ["a", "b"]}),
    SchemaCase("alias-invalid-mapping", False, {"alias": {"a": "b"}}),
    SchemaCase("groups-valid", True, {"groups": ["maintained", "web", "2026"]}),
    SchemaCase("groups-valid-empty", True, {"groups": []}),
    SchemaCase("groups-valid-repeated", True, {"groups": ["web", "web"]}),
    SchemaCase("if-valid", True, {"if": {"hostname": ["web-*", "db"]}}),
    SchemaCase("if-valid-env", True, {"if": {"env": {"CI": "*", "X": ["a"]}}}),
]


@pytest.fixture(scope="module")
def validator() -> jsonschema.Draft202012Validator:
    """Validate the committed schema before using it as an oracle."""
    schema = json.loads(SCHEMA.read_text())
    jsonschema.Draft202012Validator.check_schema(schema)
    return jsonschema.Draft202012Validator(schema)


def _assert_schema_and_loader_agree(
    expected: bool,
    fields: dict[str, t.Any],
    tmp_path: pathlib.Path,
    validator: jsonschema.Draft202012Validator,
) -> None:
    document = {"./": {"project": {"repo": "git+https://example.com/r.git", **fields}}}
    path = tmp_path / "config.yaml"
    save_config_yaml(path, document)
    try:
        load_configs([path], warn_legacy_options=False)
    except VCSPullError:
        loaded = False
    else:
        loaded = True
    assert loaded is expected
    assert validator.is_valid(document) is expected


@pytest.mark.parametrize(
    ("expected", "fields"),
    [(case.expected, case.fields) for case in CASES],
    ids=[case.test_id for case in CASES],
)
def test_schema_and_loader_agree(
    expected: bool,
    fields: dict[str, t.Any],
    tmp_path: pathlib.Path,
    validator: jsonschema.Draft202012Validator,
) -> None:
    """Both validators see the original document without custom validators."""
    _assert_schema_and_loader_agree(expected, fields, tmp_path, validator)


@pytest.mark.skipif(
    sys.version_info < (3, 12),
    reason="Pydantic requires Python 3.12 for typing.TypedDict generation",
)
def test_committed_schema_is_current() -> None:
    """The generator checks the same artifact that the docs publish."""
    script = ROOT / "scripts" / "generate_schema.py"
    assert script.stat().st_mode & 0o111
    subprocess.run(
        [sys.executable, str(script), "--check"],
        cwd=ROOT,
        check=True,
    )


@pytest.mark.skipif(
    sys.version_info < (3, 12),
    reason="Pydantic requires Python 3.12 for typing.TypedDict generation",
)
def test_generate_schema_cli_output_and_stale_stderr(
    tmp_path: pathlib.Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """``generate_schema.main`` supports ``--output`` and reports stale stderr."""
    import importlib.util

    script = ROOT / "scripts" / "generate_schema.py"
    spec = importlib.util.spec_from_file_location("generate_schema", script)
    assert spec is not None
    assert spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)

    out = tmp_path / "vcspull.schema.json"
    assert mod.main(["--check", "--output", str(out)]) == 1
    captured = capsys.readouterr()
    assert captured.out == ""
    assert "Schema is stale" in captured.err

    assert mod.main(["--output", str(out)]) == 0
    assert mod.main(["--check", "--output", str(out)]) == 0
    capsys.readouterr()

    out.write_text("{}\n")
    assert mod.main(["--check", "--output", str(out)]) == 1
    captured = capsys.readouterr()
    assert captured.out == ""
    assert str(out) in captured.err


def test_schema_exposes_filter_completions_and_hover_descriptions() -> None:
    """Published schema carries filter completions and per-field hover docs."""
    schema = json.loads(SCHEMA.read_text())
    defs = schema["$defs"]

    git_props = defs["GitOptionsDict"]["properties"]
    for key in ("depth", "filter", "tls_verify"):
        assert git_props[key].get("description"), f"missing description on git.{key}"
    for opt_def, keys in (
        ("HgOptionsDict", ("ssh", "remote_cmd", "pull", "stream", "tls_verify")),
        (
            "SvnOptionsDict",
            ("username", "password", "depth", "trust_server_cert", "ignore_externals"),
        ),
    ):
        for key in keys:
            assert defs[opt_def]["properties"][key].get("description"), (
                f"missing description on {opt_def}.{key}"
            )

    top_enums = [
        branch["enum"] for branch in git_props["filter"]["anyOf"] if "enum" in branch
    ]
    assert top_enums == [["auto", "blob:none", "tree:0"]]

    atomic_enums = [
        branch["enum"] for branch in defs["AtomicFilter"]["anyOf"] if "enum" in branch
    ]
    assert atomic_enums == [["blob:none", "tree:0"]]

    for def_name in (
        "GitFilterBlobNoneDict",
        "GitFilterBlobLimitDict",
        "GitFilterTreeDict",
        "GitFilterObjectTypeDict",
        "GitFilterSparseOidDict",
        "GitFilterAutoDict",
    ):
        assert defs[def_name].get("description"), f"missing description on {def_name}"
    assert defs["GitFilterBlobLimitDict"]["properties"]["limit"].get("description")
    assert defs["GitFilterTreeDict"]["properties"]["depth"].get("description")
    assert defs["GitFilterObjectTypeDict"]["properties"]["type"].get("description")
    assert defs["GitFilterSparseOidDict"]["properties"]["oid"].get("description")
    combine_branches = [
        branch
        for branch in defs["FilterDepth0"]["anyOf"]
        if branch.get("properties", {}).get("kind") == {"const": "combine"}
    ]
    assert len(combine_branches) == 1
    assert combine_branches[0].get("description")


def test_cli_does_not_import_schema_dependencies() -> None:
    """Development-only schema dependencies stay out of CLI startup."""
    subprocess.run(
        [
            sys.executable,
            "-c",
            (
                "import sys; import vcspull.cli; "
                "assert not {'pydantic', 'jsonschema'} & sys.modules.keys()"
            ),
        ],
        check=True,
    )


@pytest.mark.parametrize("depth", [31, 32, 33])
@pytest.mark.parametrize("outer_list", [False, True])
def test_schema_filter_depth_matches_loader(
    depth: int,
    outer_list: bool,
    tmp_path: pathlib.Path,
    validator: jsonschema.Draft202012Validator,
) -> None:
    """The repeated outer list does not consume a combination nesting level."""
    filter_value: t.Any = "blob:none"
    for _ in range(depth):
        filter_value = {"kind": "combine", "filters": [filter_value]}
    if outer_list:
        filter_value = [filter_value]
    _assert_schema_and_loader_agree(
        depth <= 32, {"git": {"filter": filter_value}}, tmp_path, validator
    )


def numeric_filter_cases() -> list[tuple[bool, dict[str, t.Any]]]:
    """Exercise native base/unit limits with independently calculated verdicts."""
    values = [
        (True, "0xFG"),
        (True, "  +077K"),
        (False, "08"),
        (False, "1KB"),
        (False, "1\n"),
        (False, "\u00a01"),
    ]
    maximum = 2**64 - 1
    for power, unit in enumerate(("", "k", "M", "g")):
        bound = maximum // 1024**power
        for number in (bound - 1, bound, bound + 1):
            values.extend(
                (number <= bound, form + unit)
                for form in (str(number), hex(number), "0" + format(number, "o"))
            )
    rng = random.Random(576)
    for _ in range(32):
        number = rng.randrange(2**66)
        power = rng.randrange(4)
        values.append(
            (number <= maximum // 1024**power, hex(number) + ("", "k", "M", "g")[power])
        )
    return [
        (expected, {"git": {"filter": prefix + value}})
        for expected, value in values
        for prefix in ("tree:", "blob:limit=")
    ]


def test_schema_numeric_filter_boundaries(
    tmp_path: pathlib.Path,
    validator: jsonschema.Draft202012Validator,
) -> None:
    """Every native uint64 base/unit boundary agrees before any normalization."""
    for expected, fields in numeric_filter_cases():
        _assert_schema_and_loader_agree(expected, fields, tmp_path, validator)


class DaemonUrlSchemaCase(t.NamedTuple):
    """Agreement test case for unprefixed git:// and svn:// daemon URLs."""

    test_id: str
    expected: bool
    entry: collections.abc.Mapping[
        str, str | bool | collections.abc.Mapping[str, bool | int]
    ]


DAEMON_URL_CASES: list[DaemonUrlSchemaCase] = [
    DaemonUrlSchemaCase(
        test_id="git-daemon-legacy-shallow",
        expected=True,
        entry={
            "repo": "git://git.savannah.gnu.org/bash.git",
            "options": {"shallow": True},
        },
    ),
    DaemonUrlSchemaCase(
        test_id="git-plus-git-daemon-depth",
        expected=True,
        entry={
            "repo": "git+git://git.savannah.gnu.org/bash.git",
            "git": {"depth": 1},
        },
    ),
    DaemonUrlSchemaCase(
        test_id="svn-daemon-svn-options",
        expected=True,
        entry={
            "repo": "svn://svn.example.org/project/trunk",
            "svn": {},
        },
    ),
    DaemonUrlSchemaCase(
        test_id="svn-daemon-rejects-git-options",
        expected=False,
        entry={
            "repo": "svn://svn.example.org/project/trunk",
            "git": {"depth": 1},
        },
    ),
    DaemonUrlSchemaCase(
        test_id="hg-legacy-shallow-noop-accepted",
        expected=True,
        entry={
            "repo": "hg+https://hg.libsdl.org/SDL",
            "options": {"shallow": True},
        },
    ),
    DaemonUrlSchemaCase(
        test_id="svn-legacy-shallow-noop-accepted",
        expected=True,
        entry={
            "repo": "svn+https://svn.apache.org/repos/asf/subversion/trunk",
            "shallow": True,
        },
    ),
    DaemonUrlSchemaCase(
        test_id="hg-legacy-depth-rejected",
        expected=False,
        entry={
            "repo": "hg+https://hg.libsdl.org/SDL",
            "options": {"depth": 1},
        },
    ),
    DaemonUrlSchemaCase(
        test_id="unknown-vcs-legacy-shallow-rejected",
        expected=False,
        entry={
            "repo": "host:éx",
            "options": {"shallow": True},
        },
    ),
]


@pytest.mark.parametrize(
    list(DaemonUrlSchemaCase._fields),
    DAEMON_URL_CASES,
    ids=[case.test_id for case in DAEMON_URL_CASES],
)
def test_daemon_url_schema_and_loader_agree(
    test_id: str,
    expected: bool,
    entry: collections.abc.Mapping[
        str, str | bool | collections.abc.Mapping[str, bool | int]
    ],
    tmp_path: pathlib.Path,
    validator: jsonschema.Draft202012Validator,
) -> None:
    """Both schema and loader recognize git:// and svn:// daemon URLs."""
    del test_id
    document = {"./": {"project": entry}}
    path = tmp_path / "config.yaml"
    save_config_yaml(path, document)
    try:
        load_configs([path], warn_legacy_options=False)
    except VCSPullError:
        loaded = False
    else:
        loaded = True
    assert loaded is expected
    assert validator.is_valid(document) is expected


def test_legacy_mismatch_reports_legacy_key_instead_of_git(
    tmp_path: pathlib.Path,
) -> None:
    """Legacy depth/shallow errors name the legacy key, not .git."""
    depth_path = tmp_path / "depth.yaml"
    save_config_yaml(
        depth_path,
        {
            "./": {
                "sdl": {
                    "repo": "hg+https://hg.libsdl.org/SDL",
                    "options": {"depth": 1},
                }
            }
        },
    )
    with pytest.raises(VCSPullError, match=r"options\.depth:.*\(hg\)") as exc_info:
        load_configs([depth_path], warn_legacy_options=False)
    assert "options.git" not in str(exc_info.value)

    shallow_path = tmp_path / "shallow.yaml"
    save_config_yaml(
        shallow_path,
        {
            "./": {
                "ambiguous": {
                    "repo": "host:éx",
                    "options": {"shallow": True},
                }
            }
        },
    )
    with pytest.raises(
        VCSPullError, match=r"options\.shallow:.*\(unknown\)"
    ) as shallow_exc:
        load_configs([shallow_path], warn_legacy_options=False)
    assert "options.git" not in str(shallow_exc.value)


@pytest.mark.parametrize(
    "example", sorted((ROOT / "examples").glob("*.yaml")), ids=lambda path: path.stem
)
def test_every_example_file_loads(example: pathlib.Path) -> None:
    """The configurations the documentation shows are ones vcspull reads."""
    assert load_configs([example], warn_legacy_options=False)


def test_aliases_example_validates_with_schema_and_loader(
    validator: jsonschema.Draft202012Validator,
) -> None:
    """``examples/aliases.yaml`` passes both JSON Schema and config loading."""
    example = ROOT / "examples" / "aliases.yaml"
    document = yaml.safe_load(example.read_text(encoding="utf-8"))
    assert validator.is_valid(document)
    repos = load_configs([example], warn_legacy_options=False)
    by_alias = {repo["alias"]: repo for repo in repos if "alias" in repo}
    assert sorted(by_alias) == ["libtmux-assets", "libtmux-docs"]
    assert by_alias["libtmux-docs"]["name"] == "docs"


def test_gitlab_subgroups_example_and_empty_mapping_validate_with_schema(
    validator: jsonschema.Draft202012Validator,
    tmp_path: pathlib.Path,
) -> None:
    """``examples/gitlab-subgroups.yaml`` and emptied ``{}`` configs validate."""
    example = ROOT / "examples" / "gitlab-subgroups.yaml"
    document = yaml.safe_load(example.read_text(encoding="utf-8"))
    assert validator.is_valid(document)
    repos = load_configs([example], warn_legacy_options=False)
    assert sorted(repo["name"] for repo in repos) == [
        "billing",
        "compliance-audit",
        "gateway",
        "handbook",
    ]

    # An emptied config file ({}) after pruning all sections stays schema-valid
    assert validator.is_valid({})
    empty_cfg = tmp_path / ".vcspull.yaml"
    empty_cfg.write_text("{}\n", encoding="utf-8")
    assert load_configs([empty_cfg], warn_legacy_options=False) == []

    # So does a root whose entries are all commented out
    assert validator.is_valid({"~/code/": None})
    empty_cfg.write_text("~/code/:\n", encoding="utf-8")
    assert load_configs([empty_cfg], warn_legacy_options=False) == []
