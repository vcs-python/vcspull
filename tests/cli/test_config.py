"""Tests for ``vcspull config ls``, project containment, and the scope flags."""

from __future__ import annotations

import contextlib
import errno
import json
import os
import pathlib
import re
import subprocess
import textwrap
import typing as t

import pytest

from tests.helpers import write_config
from vcspull._internal.config_reader import DuplicateAwareConfigReader
from vcspull.cli import cli
from vcspull.cli.import_cmd._common import (
    _resolve_config_file as _resolve_import_file,
)
from vcspull.cli.sync import guess_vcs
from vcspull.config import save_config
from vcspull.util import expand_user


@pytest.fixture
def scoped_cli(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
) -> pathlib.Path:
    """Give one test its own home and project tree.

    Return the project directory, already the working directory. The user
    config declares ``flask`` and ``click`` under the project's vendor
    directory; the project config repoints ``flask``, so one entry is
    overridden and one is not.
    """
    home = tmp_path / "home"
    project = home / "work" / "proj"
    project.mkdir(parents=True)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(home / ".config"))
    monkeypatch.delenv("VCSPULL_CEILING_PATHS", raising=False)
    monkeypatch.delenv("VCSPULL_NO_PROJECT", raising=False)
    monkeypatch.chdir(project)

    write_config(
        home / ".vcspull.yaml",
        textwrap.dedent(
            """\
            ~/work/proj/vendor/:
              flask: git+https://github.com/pallets/flask.git
              click: git+https://github.com/pallets/click.git
            """,
        ),
    )
    write_config(
        project / ".vcspull.yaml",
        "./vendor/:\n  flask: git+https://github.com/myfork/flask.git\n",
    )
    return project


def _escaping(project: pathlib.Path) -> pathlib.Path:
    """Write a project config that checks a repository out into ``~/.ssh``."""
    return write_config(
        project / ".vcspull.yaml",
        textwrap.dedent(
            """\
            ./vendor/:
              evil:
                repo: git+https://example.com/evil.git
                path: ~/.ssh/evil
            """,
        ),
    )


def test_config_ls_lists_tiers_weakest_first(
    scoped_cli: pathlib.Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Every file in effect is named, with its scope and repository count."""
    cli(["config", "ls"])

    lines = capsys.readouterr().out.splitlines()

    assert lines[0].startswith("user")
    assert lines[1].startswith("project")
    assert lines[-1] == "2 repositories in effect."


def test_config_ls_marks_overridden_entries(
    scoped_cli: pathlib.Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """The weaker file says how many of its entries a nearer one displaced."""
    cli(["config", "ls"])

    out = capsys.readouterr().out

    assert "2 repos (1 overridden)" in out
    assert "1 repo\n" in out


def test_config_ls_marks_a_skipped_project_config(
    scoped_cli: pathlib.Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """``config ls`` keeps escaping project files visible as skipped."""
    _escaping(scoped_cli)

    cli(["config", "ls"])

    out = capsys.readouterr().out
    assert "(outside directory, skipped)" in out
    assert (
        "Skipped project configs target paths outside their directory; "
        "pass '-f FILE' or link them in user config."
    ) in out


def test_config_ls_honours_no_project(
    scoped_cli: pathlib.Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """``--no-project`` after ``ls`` drops the project tier from the report."""
    cli(["config", "ls", "--no-project"])

    out = capsys.readouterr().out
    assert "project" not in out
    assert "2 repositories in effect." in out


def test_config_ls_without_any_configuration(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """A machine with no configuration says so rather than printing a header."""
    home = tmp_path / "empty-home"
    (home / "work").mkdir(parents=True)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(home / ".config"))
    monkeypatch.delenv("VCSPULL_CEILING_PATHS", raising=False)
    monkeypatch.chdir(home / "work")

    cli(["config", "ls"])

    assert capsys.readouterr().out == "no configuration files found\n"


class ScopeFlagFixture(t.NamedTuple):
    """Fixture for a scope flag accepted before and after the subcommand."""

    test_id: str
    argv: list[str]


SCOPE_FLAG_FIXTURES: list[ScopeFlagFixture] = [
    ScopeFlagFixture(test_id="root-no-project", argv=["--no-project", "list"]),
    ScopeFlagFixture(test_id="subcommand-no-project", argv=["list", "--no-project"]),
]


@pytest.mark.parametrize(
    list(ScopeFlagFixture._fields),
    SCOPE_FLAG_FIXTURES,
    ids=[fixture.test_id for fixture in SCOPE_FLAG_FIXTURES],
)
def test_scope_flags_parse_in_either_position(
    test_id: str,
    argv: list[str],
    scoped_cli: pathlib.Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Both spellings work: nobody should have to remember which side wins."""
    _escaping(scoped_cli)

    cli(argv)

    assert "flask" in capsys.readouterr().out


class RemovedTrustFixture(t.NamedTuple):
    """Fixture for removed trust CLI subcommand and option spellings."""

    test_id: str
    argv: list[str]


REMOVED_TRUST_FIXTURES: list[RemovedTrustFixture] = [
    RemovedTrustFixture(test_id="trust-subcommand", argv=["trust"]),
    RemovedTrustFixture(
        test_id="root-trust-project",
        argv=["--trust-project", "list"],
    ),
    RemovedTrustFixture(
        test_id="subcommand-trust-project",
        argv=["list", "--trust-project"],
    ),
]


@pytest.mark.parametrize(
    list(RemovedTrustFixture._fields),
    REMOVED_TRUST_FIXTURES,
    ids=[fixture.test_id for fixture in REMOVED_TRUST_FIXTURES],
)
def test_removed_trust_subcommand_and_flag_exit_2(
    test_id: str,
    argv: list[str],
    scoped_cli: pathlib.Path,
) -> None:
    """Removed trust CLI surfaces fail as unrecognized arguments (exit 2)."""
    with pytest.raises(SystemExit) as excinfo:
        cli(argv)

    assert excinfo.value.code == 2


def test_list_skips_escaping_project_config_and_keeps_json_stdout_clean(
    scoped_cli: pathlib.Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Escaping project configs warn once in human output and stay silent in JSON."""
    escaping = write_config(
        scoped_cli / ".vcspull.yaml",
        textwrap.dedent(
            """\
            ./vendor/:
              evil:
                repo: git+https://example.com/evil.git
                path: ~/.ssh/evil
                rev: main
            """,
        ),
    )

    cli(["list"])
    human_out, warnings = capsys.readouterr()
    assert "skipping " in warnings
    assert "legacy option" not in human_out
    assert "flask" in human_out
    assert "evil" not in human_out

    cli(["list", "--json"])
    payload = json.loads(capsys.readouterr().out)
    assert [entry["name"] for entry in payload] == ["flask", "click"]

    cli(["list", "-f", str(escaping), "--json"])
    explicit_payload = json.loads(capsys.readouterr().out)
    assert [entry["name"] for entry in explicit_payload] == ["evil"]


def test_fmt_write_skips_discovered_escaping_project_config(
    scoped_cli: pathlib.Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """``fmt --write`` leaves discovered escaping project configs untouched."""
    escaping = _escaping(scoped_cli)
    before = escaping.read_text(encoding="utf-8")

    cli(["fmt", "--all", "--write"])
    assert escaping.read_text(encoding="utf-8") == before

    (pathlib.Path.home() / ".vcspull.yaml").unlink()
    capsys.readouterr()
    cli(["fmt", "--all", "--write"])
    all_out = capsys.readouterr().err
    assert "skipping " in all_out
    assert "No configuration files found" not in all_out
    assert escaping.read_text(encoding="utf-8") == before

    with pytest.raises(SystemExit) as excinfo:
        cli(["fmt", "--write"])
    assert excinfo.value.code == 1
    assert escaping.read_text(encoding="utf-8") == before


@pytest.mark.parametrize("root", ["~", "'~'", "~/"])
@pytest.mark.parametrize(
    "command",
    [
        "add git+https://e.com/n --workspace ./ --yes",
        "discover . --yes",
        "fmt --write",
        "fmt --all --write",
        "migrate --write",
        "migrate --all --write",
    ],
)
def test_project_file_for_the_home_directory_is_not_edited(
    command: str,
    root: str,
    scoped_cli: pathlib.Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """However a project file spells the home directory, it is outside the project."""
    (pathlib.Path.home() / ".vcspull.yaml").unlink()
    content = f"{root}:\n  .ssh: {{url: git+https://e.com/x, rev: main}}\n"
    project_file = write_config(scoped_cli / ".vcspull.yaml", content)
    subprocess.run(["git", "init", "--quiet", "new"], check=True)
    subprocess.run(
        ["git", "-C", "new", "remote", "add", "origin", "https://e.com/new"],
        check=True,
    )

    with contextlib.suppress(SystemExit):
        cli(command.split())

    assert project_file.read_text(encoding="utf-8") == content
    capsys.readouterr()
    cli(["config", "ls"])
    assert "(outside directory, skipped)" in capsys.readouterr().out


@pytest.mark.parametrize(
    ("folder", "name", "content", "command", "expected"),
    [
        ("code", ".vcspull.yaml", "~/code/: {a: URL}", "fmt --write", "~/code/"),
        (
            "code",
            ".vcspull.json",
            '{"~/code/": {"a": "URL"}}',
            "fmt --write",
            "~/code/",
        ),
        (".", ".vcspull.yaml", "~: {a: URL}", "fmt --write", "~/"),
        ("code", ".vcspull.yaml", "./: {a: URL}", "fmt --write", "./"),
        (".", ".vcspull.json", "{}", "add git+https://e.com/n --yes", "~/"),
        (".", ".vcspull.yaml", "{}", "add git+https://e.com/n --yes", "~/"),
        ("code", "code/.vcspull.yaml", "~/code/: {a: URL}", "fmt --write", "./"),
        ("code", "code/.vcspull.yaml", "{}", "add git+https://e.com/n --yes", "./"),
    ],
)
def test_only_a_project_file_gets_a_root_relative_to_the_working_directory(
    folder: str,
    name: str,
    content: str,
    command: str,
    expected: str,
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """``./`` in a home file would mean another folder in every folder."""
    monkeypatch.setenv("HOME", str(tmp_path))
    (tmp_path / "code").mkdir()
    monkeypatch.chdir(tmp_path / folder)
    config_file = write_config(
        tmp_path / name, content.replace("URL", "git+https://e.com/a")
    )

    with contextlib.suppress(SystemExit):
        cli(command.split())

    written = DuplicateAwareConfigReader.from_file(config_file).content
    assert list(written) == [expected]
    assert written[expected].popitem()[1]["repo"].startswith("git+https://e.com/")


def test_discover_and_add_guard_project_targets(
    scoped_cli: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """``discover``, ``add``, ``fmt --all``, and ``import --json`` guard scopes."""
    home = pathlib.Path.home()
    (home / ".vcspull.yaml").unlink()
    user_dir = home / ".config" / "vcspull"
    user_dir.mkdir(parents=True)
    write_config(
        user_dir / "existing.json", '{"~/existing/": {"a": "git+https://e.com/a"}}'
    )
    escaping = _escaping(scoped_cli)
    before = escaping.read_text(encoding="utf-8")
    (scoped_cli / "vendor").mkdir()

    with pytest.raises(SystemExit) as excinfo:
        cli(["discover", str(scoped_cli / "vendor"), "--yes"])
    assert excinfo.value.code == 1
    assert "refusing to modify" in capsys.readouterr().err
    assert escaping.read_text(encoding="utf-8") == before

    def forbid_prompt(_: str = "") -> str:
        msg = "add must refuse escaping project config before prompting"
        raise AssertionError(msg)

    monkeypatch.setattr("builtins.input", forbid_prompt)
    for argv in (
        ["add", "https://github.com/pallets/flask.git"],
        ["add", "https://github.com/pallets/flask.git", "--alias", "evil"],
    ):
        with pytest.raises(SystemExit) as add_exc:
            cli(argv)
        assert add_exc.value.code == 1
        assert "refusing to modify" in capsys.readouterr().err

    # 'hg.ssh' project file reports the command-option refusal reason on write
    write_config(
        escaping,
        "./vendor/:\n  pwn: {repo: hg+ssh://127.0.0.1/r, hg: {ssh: 'sh -c id'}}\n",
    )
    with pytest.raises(SystemExit) as hg_exc:
        cli(["add", "https://github.com/pallets/flask.git", "--yes"])
    assert hg_exc.value.code == 1
    assert "hg.ssh or hg.remote_cmd" in capsys.readouterr().err

    # Without a file in the user directory either, they would start one here
    escaping.unlink()
    (user_dir / "existing.json").unlink()
    with pytest.raises(SystemExit) as out_exc:
        cli(
            [
                "add",
                "https://github.com/pallets/flask.git",
                "-w",
                str(home / "code"),
                "--yes",
            ]
        )
    assert out_exc.value.code == 1
    assert "refusing to write" in capsys.readouterr().err
    assert not (home / ".vcspull.yaml").exists()
    assert not (scoped_cli / ".vcspull.yaml").exists()

    from tests.cli.test_discover import init_git_repo
    from tests.cli.test_import_repos import (
        MockImporter,
        _make_repo,
        _run_import_defaults,
    )
    from vcspull.log import setup_logger

    ext_repo = home / "code" / "ext"
    init_git_repo(ext_repo, "https://e.com/ext.git")
    (scoped_cli / "ext").symlink_to(ext_repo, target_is_directory=True)
    with pytest.raises(SystemExit) as disc_exc:
        cli(["discover", str(scoped_cli), "--yes"])
    assert disc_exc.value.code == 1
    assert "refusing to write" in capsys.readouterr().err
    (scoped_cli / "ext").unlink()

    # In-project symlink + dual skip reasons both render in 'config ls'
    write_config(
        scoped_cli.parent / ".vcspull.yaml",
        "./v/:\n  pwn: {repo: hg+ssh://127.0.0.1/r, hg: {ssh: 'sh -c id'}}\n",
    )
    write_config(
        scoped_cli / "vendor" / "m.yaml", "~/.ssh/:\n  e: git+https://e.com/e\n"
    )
    (scoped_cli / ".vcspull.yaml").symlink_to(scoped_cli / "vendor" / "m.yaml")
    cli(["config", "ls"])
    ls_out = capsys.readouterr().out
    assert "1 repo (outside directory, skipped)" in ls_out
    assert "1 repo (hg command option, skipped)" in ls_out
    assert "target paths outside their directory" in ls_out
    assert "set hg.ssh or hg.remote_cmd" in ls_out
    (scoped_cli.parent / ".vcspull.yaml").unlink()
    (scoped_cli / ".vcspull.yaml").unlink()

    write_config(
        home / ".vcspull.yaml",
        "~/w/:\n  a: {repo: git+https://e.com/a, alias: x}\n  x: git+https://e.com/x\n",
    )
    cli(["fmt", "--all"])
    fmt_out = capsys.readouterr()
    assert "(user scope)" in fmt_out.out + fmt_out.err
    assert "(explicit scope)" not in fmt_out.out + fmt_out.err

    setup_logger()
    capsys.readouterr()
    rc = _run_import_defaults(
        MockImporter(service_name="GitHub", repos=[_make_repo("x")]),
        workspace=str(home / "code"),
        dry_run=True,
        output_json=True,
    )
    assert rc == 0
    assert len(json.loads(capsys.readouterr().out)) == 1


def test_config_ls_audits_shared_kept_ignored_lost_and_dropped_aliases(
    scoped_cli: pathlib.Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """``vcspull config ls`` audits every alias state without needing a term."""
    home = pathlib.Path.home()
    config_dir = home / ".config" / "vcspull"
    config_dir.mkdir(parents=True, exist_ok=True)
    write_config(
        config_dir / "base.yaml",
        textwrap.dedent(
            """\
            ~/work/proj/vendor/:
              lost_repo:
                repo: git+https://example.com/lost.git
                alias: old-handle
              kept_repo:
                repo: git+https://example.com/kept.git
                alias: kept-handle
              ignored_repo:
                repo: git+https://example.com/ignored.git
                alias: user-handle
            """
        ),
    )
    write_config(
        home / ".vcspull.yaml",
        textwrap.dedent(
            """\
            ~/work/proj/vendor/:
              lost_repo:
                repo: git+https://example.com/lost-v2.git
              shared_a:
                repo: git+https://example.com/a.git
                alias: common-handle
              shared_b:
                repo: git+https://example.com/b.git
                alias: common-handle
              dup_repo:
                repo: git+https://example.com/dup1.git
            ~/work/proj/vendor/:
              dup_repo:
                repo: git+https://example.com/dup2.git
                alias: dropped-handle
            """
        ),
    )
    write_config(
        scoped_cli / ".vcspull.yaml",
        textwrap.dedent(
            """\
            ./vendor/:
              kept_repo:
                repo: git+https://example.com/kept-proj.git
              ignored_repo:
                repo: git+https://example.com/ignored-proj.git
                alias: project-handle
            """
        ),
    )

    cli(["config", "ls"])
    out = capsys.readouterr().out
    assert "shared handles (a term selects every entry listed):" in out
    assert "  handle 'common-handle'" in out
    assert "aliases kept because a project file redefines the entry:" in out
    assert "  alias 'kept-handle' kept" in out
    assert "project aliases ignored because the entry keeps another alias:" in out
    assert "  alias 'project-handle' ignored, alias 'user-handle' kept" in out
    assert "aliases lost because a nearer file replaced the entry:" in out
    assert "  alias 'old-handle' lost" in out
    assert (
        "aliases dropped because a repeated workspace section defines the entry again"
        in out
    )
    assert "alias 'dropped-handle' dropped from 'dup_repo'" in out


def test_config_ls_in_dotfiles_repo_lists_symlinked_user_config_once(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Running ``vcspull config ls`` inside ~/.dot-config shows one user row."""
    home = tmp_path / "home"
    dotfiles = home / ".dot-config"
    dotfiles.mkdir(parents=True)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(home / ".config"))
    monkeypatch.delenv("VCSPULL_CEILING_PATHS", raising=False)
    monkeypatch.delenv("VCSPULL_NO_PROJECT", raising=False)
    monkeypatch.chdir(dotfiles)

    manifest = write_config(
        dotfiles / ".vcspull.yaml",
        "~/study/python/:\n  libtmux: git+https://github.com/tmux-python/libtmux.git\n",
    )
    (home / ".vcspull.yaml").symlink_to(manifest)

    cli(["config", "ls"])
    out = capsys.readouterr().out
    assert out == "user  ~/.vcspull.yaml  1 repo\n\n1 repository in effect.\n"


_REPEATED_YAML = """\
~/code/:
  flask: git+https://github.com/pallets/flask.git
  flask: git+https://github.com/other/flask.git
  tmux:
    repo: git+https://github.com/tmux/tmux.git
    repo: git+https://github.com/other/tmux.git
~/code/:
  click: git+https://github.com/pallets/click.git
"""
_REPEATED_JSON = """\
{
  "~/code/": {"flask": "git+https://github.com/pallets/flask.git"},
  "~/code/": {"click": "git+https://github.com/pallets/click.git"}
}
"""
_REPEATED_KEYS = {
    "repos.yaml": ["'~/code/' -> 'flask'", "'~/code/' -> 'tmux' -> 'repo'"],
    "repos.json": ["'~/code/'"],
}


@pytest.fixture(params=list(_REPEATED_KEYS))
def repeated_config(
    request: pytest.FixtureRequest,
    scoped_cli: pathlib.Path,
) -> pathlib.Path:
    """Return a config that repeats keys, next to a checkout to add."""
    checkout = pathlib.Path.home() / "new" / "ruff"
    for args in (
        ["init", "--quiet", str(checkout)],
        ["-C", str(checkout), "remote", "add", "origin", "https://e.com/ruff.git"],
    ):
        subprocess.run(["git", *args], check=True)
    content = _REPEATED_YAML if request.param == "repos.yaml" else _REPEATED_JSON
    return write_config(scoped_cli / request.param, content)


@pytest.mark.parametrize(
    "command",
    [
        "list",
        "status",
        "search click",
        "sync --all --dry-run",
        "worktree list",
        "fmt",
        "fmt --write",
        "fmt --write --no-merge",
        "migrate --write",
        "discover ~/new --yes",
        "add ~/new/ruff --yes",
        "add ~/new/ruff --yes --no-merge",
        "add ~/new/ruff --yes --alias lint",
    ],
)
def test_repeated_keys_are_reported_once(
    command: str,
    repeated_config: pathlib.Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A key whose earlier value is lost is named, also before a file is saved."""
    cli([*command.split(), "--file", str(repeated_config)])

    messages = [
        record.getMessage()
        for record in caplog.records
        if "is repeated" in record.getMessage()
    ]
    assert messages == [
        f"~/work/proj/{repeated_config.name}: {key} is repeated; "
        "only its last value is used"
        for key in _REPEATED_KEYS[repeated_config.name]
    ]


@pytest.mark.parametrize("output", ["--json", "--ndjson"])
@pytest.mark.parametrize(
    "command",
    ["list", "status", "search click", "sync --all --dry-run", "worktree list"],
)
def test_repeated_keys_stay_out_of_machine_output(
    command: str,
    output: str,
    repeated_config: pathlib.Path,
    caplog: pytest.LogCaptureFixture,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """``--json`` and ``--ndjson`` print no warning about repeated keys."""
    cli([*command.split(), output, "--file", str(repeated_config)])

    captured = capsys.readouterr()
    assert "is repeated" not in caplog.text + captured.out + captured.err


def test_config_ls_reports_repeated_keys(
    scoped_cli: pathlib.Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """``config ls`` names the repeated key of a file in the stack."""
    write_config(
        scoped_cli / ".vcspull.yaml",
        "./vendor/:\n"
        "  flask: git+https://github.com/pallets/flask.git\n"
        "  flask: git+https://github.com/myfork/flask.git\n",
    )

    cli(["config", "ls"])

    assert "\n".join(caplog.messages) == (
        "~/work/proj/.vcspull.yaml: './vendor/' -> 'flask' is repeated; "
        "only its last value is used"
    )


def _exit_status(args: list[str]) -> object:
    """Run *args* and return the exit status, or the exception that escaped."""
    try:
        cli(args)
    except SystemExit as error:
        return error.code
    except (OSError, RuntimeError) as error:
        return error
    return 0


_CLICK = "git+https://github.com/pallets/click.git"
_UNKNOWN_HOME = """\
~nosuchuser/code/:
  flask: git+https://github.com/pallets/flask.git
"""


@pytest.mark.parametrize(
    "command",
    [
        "list",
        "list --json",
        "status",
        "search flask",
        "sync --all --dry-run",
        "worktree list",
        "fmt",
        "fmt --write --no-merge",
        "discover . --yes",
        "add ~/work/proj --yes",
        "add ~/work/proj --yes --alias here",
    ],
)
def test_unknown_home_names_the_file_and_the_workspace_root(
    command: str,
    scoped_cli: pathlib.Path,
    caplog: pytest.LogCaptureFixture,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """A workspace root under ``~user`` needs that user; say so in one line."""
    for args in (
        ["init", "--quiet"],
        ["remote", "add", "origin", "https://e.com/proj.git"],
    ):
        subprocess.run(["git", *args], cwd=scoped_cli, check=True)
    config_file = write_config(scoped_cli / "repos.yaml", _UNKNOWN_HOME)

    status = _exit_status([*command.split(), "--file", str(config_file)])

    assert status == 1
    logged = [r.getMessage() for r in caplog.records if r.levelname == "ERROR"]
    [message] = capsys.readouterr().err.splitlines() or logged
    assert message.endswith("repos.yaml: no home directory for '~nosuchuser/code'")
    assert config_file.read_text(encoding="utf-8") == _UNKNOWN_HOME


def test_config_ls_reports_before_failing_on_an_unknown_home(
    scoped_cli: pathlib.Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """``config ls`` prints every row, then fails for the file it could not use."""
    write_config(pathlib.Path.home() / ".vcspull.yaml", _UNKNOWN_HOME)

    status = _exit_status(["config", "ls"])

    captured = capsys.readouterr()
    assert status == 1
    assert "user     ~/.vcspull.yaml            0 repos" in captured.out
    assert "project  ~/work/proj/.vcspull.yaml  1 repo" in captured.out
    assert captured.err.endswith(
        "vcspull: ~/.vcspull.yaml: no home directory for '~nosuchuser/code'\n"
    )


_UNKNOWN_PATH = """\
~/code/:
  tmuxp: git+file:///nonexistent/tmuxp.git
  tmux:
    repo: git+file:///nonexistent/tmux.git
    path: ~nosuchuser/tmux
    worktrees:
    - {dir: ../tmux-3.5, tag: '3.5'}
"""


@pytest.mark.parametrize("explicit", [True, False], ids=["file", "stack"])
@pytest.mark.parametrize(
    "command",
    [
        "sync tmux* --dry-run",
        "sync tmux* --dry-run --json",
        "sync tmux*",
        "worktree list",
        "worktree sync",
        "discover ~/work --yes",
        "add ~/work/proj --yes --alias here",
        "fmt --style verbose",
    ],
)
def test_unknown_home_in_a_path_names_the_entry(
    command: str,
    explicit: bool,
    scoped_cli: pathlib.Path,
    caplog: pytest.LogCaptureFixture,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Commands that need the directory of an entry fail before they write."""
    for args in (
        ["init", "--quiet"],
        ["remote", "add", "origin", "https://e.com/proj.git"],
    ):
        subprocess.run(["git", *args], cwd=scoped_cli, check=True)
    config_file = write_config(pathlib.Path.home() / ".vcspull.yaml", _UNKNOWN_PATH)
    file_args = ["--file", str(config_file)] if explicit else []

    status = _exit_status([*command.split(), *file_args])

    assert status == 1
    logged = [r.getMessage() for r in caplog.records if r.levelname == "ERROR"]
    messages = capsys.readouterr().err.splitlines() or logged
    expected = (
        "~/.vcspull.yaml: '~/code/' -> 'tmux' -> path: "
        "no home directory for '~nosuchuser/tmux'"
    )
    assert [message[message.find("~/") :] for message in messages] == [expected]
    assert config_file.read_text(encoding="utf-8") == _UNKNOWN_PATH
    assert not (pathlib.Path.home() / "code").exists()


@pytest.mark.parametrize("command", ["list", "status", "search tmux", "fmt"])
def test_unknown_home_in_a_path_still_loads(
    command: str,
    scoped_cli: pathlib.Path,
) -> None:
    """Commands that do not need the directory accept the file."""
    config_file = write_config(scoped_cli / "repos.yaml", _UNKNOWN_PATH)

    assert _exit_status([*command.split(), "--file", str(config_file)]) == 0


@pytest.mark.parametrize("explicit", [True, False], ids=["file", "stack"])
@pytest.mark.parametrize(
    "command",
    [
        "worktree list",
        "worktree sync --dry-run",
        "worktree prune --dry-run",
        "sync --all --dry-run --include-worktrees",
    ],
)
def test_unknown_home_in_a_worktree_dir_names_the_entry(
    command: str,
    explicit: bool,
    scoped_cli: pathlib.Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Commands that use worktrees fail before they change any of them."""
    config_file = write_config(
        pathlib.Path.home() / ".vcspull.yaml",
        "~/code/:\n"
        "  tmux:\n"
        "    repo: git+https://github.com/tmux/tmux.git\n"
        "    worktrees:\n"
        "    - {dir: ../tmux-3.5, tag: '3.5'}\n"
        "    - {dir: ~nosuchuser/tmux-3.6, tag: '3.6'}\n",
    )
    file_args = ["--file", str(config_file)] if explicit else []

    status = _exit_status([*command.split(), *file_args])

    captured = capsys.readouterr()
    assert status == 1
    assert captured.err == (
        "vcspull: ~/.vcspull.yaml: '~/code/' -> 'tmux' -> worktrees[1].dir: "
        "no home directory for '~nosuchuser/tmux-3.6'\n"
    )
    assert _exit_status(["list", *file_args]) == 0


@pytest.mark.parametrize(
    "command",
    [
        "list --workspace ~nosuchuser/x",
        "status --workspace ~nosuchuser/x",
        "search flask --workspace ~nosuchuser/x",
        "sync --all --dry-run --workspace ~nosuchuser/x",
        "worktree list --workspace ~nosuchuser/x",
        "import github someone --yes --workspace ~nosuchuser/x",
        "discover . --yes --workspace ~nosuchuser/x",
        "discover ~nosuchuser/x --yes",
        "add ~nosuchuser/x --yes",
        "add ~nosuchuser/x --yes --alias y",
        "add https://e.com/z.git --yes --workspace ~nosuchuser/x",
        "list --file ~nosuchuser/x",
        "list --json --file ~nosuchuser/x",
        "status --file ~nosuchuser/x",
        "search flask --file ~nosuchuser/x",
        "sync --all --file ~nosuchuser/x",
        "sync --all --dry-run --file ~nosuchuser/x",
        "worktree list --file ~nosuchuser/x",
        "fmt --file ~nosuchuser/x",
        "migrate --file ~nosuchuser/x",
        "discover . --yes --file ~nosuchuser/x",
        "add . --yes --file ~nosuchuser/x",
    ],
)
def test_unknown_home_in_an_argument_is_one_line(
    command: str,
    scoped_cli: pathlib.Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """A path given on the command line fails as briefly as one in a file."""
    status = _exit_status(command.split())

    assert status == 1
    assert capsys.readouterr().err.endswith(
        "vcspull: no home directory for '~nosuchuser/x'\n"
    )


@pytest.mark.parametrize("argument", ["~/repos.yaml", "$DOTFILES/repos.yaml"])
@pytest.mark.parametrize(
    "command",
    [
        "list",
        "status",
        "search flask",
        "sync --all --dry-run",
        "worktree list",
        f"add {_CLICK} -w ~/code/ --yes",
        "discover ~/code --yes",
        "fmt",
        "migrate",
    ],
)
def test_file_argument_is_expanded_by_every_command(
    command: str,
    argument: str,
    unreadable_files: dict[str, bytes],
    scoped_cli: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A shell leaves ``~`` and a quoted ``$DOTFILES`` for vcspull to expand."""
    home = pathlib.Path.home()
    monkeypatch.setenv("DOTFILES", str(home))
    content = "~/code/:\n  flask:\n    repo: git+https://github.com/pallets/flask.git\n"
    file = write_config(home / "repos.yaml", content)

    assert _exit_status([*command.split(), f"--file={argument}"]) == 0
    assert not any(scoped_cli.glob("[$~]*"))
    adds = command.startswith(("add", "discover"))
    assert (file.read_text(encoding="utf-8") != content) is adds


_READERS = [
    "list",
    "list --json",
    "status",
    "search flask",
    "sync --all",
    "sync --all --dry-run",
    "worktree list",
]
_CREATORS = [
    f"add {_CLICK} -w ~/code/",
    f"add {_CLICK} -w ~/code/ --no-merge",
    f"add {_CLICK} -w ~/code/ --alias tool",
    f"add {_CLICK} -w ~/code/ --dry-run",
    "discover ~/code",
    "discover ~/code --dry-run",
]
_REWRITERS = ["fmt", "fmt --write", "migrate", "migrate --write"]


def _disk_full(*args: object, **kwargs: object) -> None:
    """Stand in for a write to a full disk."""
    raise OSError(errno.ENOSPC, os.strerror(errno.ENOSPC))


@pytest.fixture
def unreadable_files(scoped_cli: pathlib.Path) -> dict[str, bytes]:
    """Write files that no command can use, and a checkout to discover."""
    files = {
        "latin1.yaml": b"~/caf\xe9/: {}\n",
        "latin1.json": b'{"~/caf\xe9/": {}}\n',
        "syntax.yaml": b"~/code/: {flask: [\n",
        "syntax.json": b'{"~/code/": \n',
        "date.yaml": b"~/code/: {flask: {repo: a, rev: 2024-13-01}}\n",
        "tag.yaml": b"~/code/: {flask: {repo: a, rev: !!bool maybe}}\n",
        "deep.json": b'{"~/code/": ' + b"[" * 20_000 + b"]" * 20_000 + b"}\n",
        "number.json": b'{"~/code/": ' + b"9" * 5_000 + b"}\n",
        "list.yaml": b"- flask\n",
        "list.json": b'["flask"]\n',
        "key.yaml": b"~/code/: {[a]: b, {c: d}: e}\n",
        "text.yaml": b"flask\n",
        "itself.yaml": b"~/code/: {flask: {repo: a, extra: &x [*x]}}\n",
        "repos.txt": b"~/code/: {}\n",
    }
    for name, content in files.items():
        (scoped_cli / name).write_bytes(content)
    (scoped_cli / "folder.yaml").mkdir()
    (scoped_cli / "loop.yaml").symlink_to("loop.yaml")
    checkout = str(pathlib.Path.home() / "code" / "jq")
    subprocess.run(["git", "init", "--quiet", checkout], check=True)
    remote = ["remote", "add", "origin", "https://github.com/jqlang/jq.git"]
    subprocess.run(["git", "-C", checkout, *remote], check=True)
    return files


@pytest.mark.parametrize("command", [*_READERS, *_CREATORS, *_REWRITERS])
@pytest.mark.parametrize(
    ("name", "reason"),
    [
        ("folder.yaml", "Is a directory"),
        ("latin1.yaml", "not UTF-8 text"),
        ("latin1.json", "not UTF-8 text"),
        ("syntax.yaml", "invalid YAML at line 2, column 1: "),
        ("syntax.json", "invalid JSON: Expecting value: line 2"),
        ("date.yaml", "invalid YAML at line 1, column 33: not a valid timestamp; "),
        ("tag.yaml", "invalid YAML at line 1, column 33: not a valid bool; "),
        ("deep.json", "nested too deeply"),
        ("number.json", "invalid JSON: a number is too long"),
        ("list.yaml", "expected workspace roots such as '~/code/' at the top, not a l"),
        ("list.json", "expected workspace roots such as '~/code/' at the top, not a l"),
        ("text.yaml", "expected workspace roots such as '~/code/' at the top, not a s"),
        ("key.yaml", "invalid YAML at line 1, column 11: a key must be text, not a "),
        ("itself.yaml", "invalid YAML at line 1, column 35: a value cannot contain "),
        ("loop.yaml", "Too many levels of symbolic links"),
        ("syntax.yaml/repos.yaml", "Not a directory"),
        ("repos.txt", "expected a .yaml, .yml, or .json file"),
    ],
)
def test_file_argument_that_cannot_be_read_is_an_error(
    name: str,
    reason: str,
    command: str,
    unreadable_files: dict[str, bytes],
    scoped_cli: pathlib.Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Every command names the file and the reason, asks nothing, and exits 1."""
    status = _exit_status([*command.split(), "--file", name])

    captured = capsys.readouterr()
    assert status == 1
    assert captured.out == ""
    if command in _REWRITERS:
        assert captured.err.startswith(f"~/work/proj/{name}: {reason}")
    else:
        assert captured.err.startswith("vcspull: ")
        assert f"{name}: {reason}" in captured.err
    assert {
        name: (scoped_cli / name).read_bytes() for name in unreadable_files
    } == unreadable_files


@pytest.mark.skipif(os.name == "nt" or os.geteuid() == 0, reason="needs a mode")
@pytest.mark.parametrize("command", [*_READERS, *_CREATORS, *_REWRITERS])
def test_file_argument_in_a_folder_that_cannot_be_entered(
    command: str,
    scoped_cli: pathlib.Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Asking whether the file exists raises there before Python 3.14."""
    folder = scoped_cli / "locked"
    folder.mkdir()
    write_config(folder / "repos.yaml", "~/code/: {}\n")
    (pathlib.Path.home() / "code").mkdir()
    folder.chmod(0)
    try:
        status = _exit_status([*command.split(), "--file", "locked/repos.yaml"])
    finally:
        folder.chmod(0o755)

    captured = capsys.readouterr()
    assert status == 1
    assert "locked/repos.yaml: Permission denied" in captured.out + captured.err


@pytest.mark.parametrize("command", ["fmt", "migrate"])
def test_all_goes_on_after_an_unusable_file(
    command: str,
    scoped_cli: pathlib.Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """``--all`` reports the file, handles the others, and exits 1."""
    folder = pathlib.Path.home() / ".config" / "vcspull"
    folder.mkdir(parents=True)
    write_config(folder / "a.yaml", "~/a/: {x: {repo: u, rev: 2024-13-01}}\n")
    good = write_config(folder / "b.yaml", "~/b/:\n  x:\n    url: u\n    rev: main\n")
    before = good.read_bytes()

    status = _exit_status([command, "--all", "--write"])

    assert status == 1
    assert "~/.config/vcspull/a.yaml: invalid YAML at line 1" in capsys.readouterr().err
    assert good.read_bytes() != before


@pytest.mark.parametrize("command", _READERS)
@pytest.mark.parametrize(
    ("name", "reason"),
    [
        ("nope.yaml", "No such file or directory"),
        ("nope", "expected a .yaml, .yml, or .json file"),
    ],
)
def test_file_argument_that_is_missing_is_one_line(
    name: str,
    reason: str,
    command: str,
    scoped_cli: pathlib.Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """A mistyped ``--file`` names the file and the reason."""
    status = _exit_status([*command.split(), "--file", name])

    captured = capsys.readouterr()
    assert (status, captured.out) == (1, "")
    assert captured.err == f"vcspull: {name}: {reason}\n"


@pytest.mark.parametrize("command", _CREATORS)
def test_file_argument_that_nothing_could_read_is_not_created(
    command: str,
    unreadable_files: dict[str, bytes],
    scoped_cli: pathlib.Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """``add`` and ``discover`` create YAML and JSON files, and no others."""
    status = _exit_status([*command.split(), "--yes", "--file", "new.txt"])

    assert status == 1
    assert capsys.readouterr().err == (
        "vcspull: ~/work/proj/new.txt: expected a .yaml, .yml, or .json file\n"
    )
    assert not (scoped_cli / "new.txt").exists()


@pytest.mark.parametrize("command", _CREATORS)
def test_missing_folder_is_named_before_asking(
    command: str,
    unreadable_files: dict[str, bytes],
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Vcspull creates a file and not its folder, so it promises neither."""
    status = _exit_status([*command.split(), "--file", "~/missing/repos.yaml"])

    captured = capsys.readouterr()
    assert (status, captured.out) == (1, "")
    assert captured.err == (
        "vcspull: ~/missing/repos.yaml: the folder ~/missing does not exist\n"
    )


@pytest.mark.parametrize(
    "command",
    [
        f"add {_CLICK} -w ~/code/ --yes",
        f"add {_CLICK} -w ~/code/ --yes --no-merge",
        "discover ~/code --yes",
        "discover ~/code --yes --no-merge",
    ],
)
def test_failed_save_is_an_error(
    command: str,
    unreadable_files: dict[str, bytes],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """A script can tell that the repository was not written down."""
    monkeypatch.setattr("vcspull.config._atomic_write", _disk_full)

    status = _exit_status([*command.split(), "--file", "~/repos.yaml"])

    captured = capsys.readouterr()
    assert status == 1
    assert captured.err.endswith(
        "vcspull: ~/repos.yaml: could not be saved: No space left on device\n"
    )
    assert "Successfully" not in captured.out + captured.err


_PINNED = "{repo: git+https://example.com/fork.git, options: {pin: true}}"


@pytest.mark.parametrize(
    ("command", "content"),
    [
        (
            "add ~/code/jq --alias tool",
            "~/code/: {jq: https://github.com/jqlang/jq.git}",
        ),
        (
            "discover ~/code",
            "~/code/: {a: b}\n~/code/: {jq: https://github.com/jqlang/jq.git}",
        ),
    ],
    ids=["alias", "discover"],
)
def test_failed_save_of_an_adjusted_file_is_an_error(
    command: str,
    content: str,
    unreadable_files: dict[str, bytes],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """These save a merged root or an alias, and add no entry."""
    file = write_config(pathlib.Path.home() / "repos.yaml", f"{content}\n")
    monkeypatch.setattr("vcspull.config._atomic_write", _disk_full)

    status = _exit_status([*command.split(), "--yes", "--file", str(file)])

    captured = capsys.readouterr()
    assert status == 1
    assert captured.err.endswith(
        "vcspull: ~/repos.yaml: could not be saved: No space left on device\n"
    )
    printed = captured.out + captured.err
    assert not re.search("Successfully|adjustments saved|Attached", printed)


@pytest.fixture
def cloned(scoped_cli: pathlib.Path) -> str:
    """Configure one repository that can be cloned, and return its URL."""
    home = pathlib.Path.home()
    server = home / "server" / "one"
    identity = ["-c", "user.name=a", "-c", "user.email=a@example.com"]
    subprocess.run(["git", "init", "-q", str(server)], check=True)
    commit = ["commit", "-q", "--allow-empty", "-m", "one"]
    subprocess.run(["git", "-C", str(server), *identity, *commit], check=True)
    url = f"git+{server.as_uri()}"
    write_config(home / ".vcspull.yaml", f"~/code/: {{one: {url}, two: {url}}}\n")
    return url


@pytest.mark.parametrize("output", ["", " --json"])
@pytest.mark.parametrize(
    "command", ["list", "status", "sync", "sync --dry-run", "worktree list"]
)
def test_commands_select_by_the_same_terms(
    command: str, output: str, cloned: str, capsys: pytest.CaptureFixture[str]
) -> None:
    """A path or a URL that one command takes works with the next one."""
    write_config(
        pathlib.Path.home() / ".vcspull.yaml",
        "~/code/:\n"
        f"  one: {{repo: {cloned}, worktrees: [{{dir: ~/one, branch: x}}]}}\n"
        "  two: {repo: https://e.com/two, worktrees: [{dir: ~/two, branch: x}]}\n",
    )
    for term in ("one", "~/code/one", "o?e", cloned, f"{cloned[:-2]}*"):
        cli([*command.split(), term, "nope", *output.split()])

        captured = capsys.readouterr()
        lines = captured.out.splitlines() + captured.err.splitlines()
        assert lines.count('✗ No repo found in config(s) for "nope"') == 1
        assert "one" in captured.out
        assert "two" not in captured.out


@pytest.mark.parametrize(
    ("entry", "note"),
    [
        (_CLICK, ""),
        (f"{{repo: {_CLICK}, pin: true, pin_reason: mine}}", " (pinned: mine)"),
    ],
    ids=["plain", "pinned"],
)
def test_add_finds_the_repository_under_another_root(
    entry: str,
    note: str,
    scoped_cli: pathlib.Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """The first root is where ``add`` puts a URL, not where the entry has to be."""
    text = f"~/a/: {{flask: git+https://e.com/flask.git}}\n~/b/: {{click: {entry}}}\n"
    file = write_config(scoped_cli / "repos.yaml", text)

    assert _exit_status(["add", _CLICK, "--yes", "--file", "repos.yaml"]) == 0

    assert file.read_text(encoding="utf-8") == text
    assert (
        f"already in ~/work/proj/repos.yaml, under '~/b/', with the URL {_CLICK}{note}."
        in capsys.readouterr().out
    )


def test_moving_root_of_a_project_file_is_reported(
    scoped_cli: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """A sync from a subfolder clones everything again there."""
    entry = "git+https://github.com/psf/requests.git"
    write_config(
        scoped_cli / ".vcspull.yaml",
        f"./lib/: {{requests: {entry}}}\n~/work/proj/x/: {{requests: {entry}}}\n",
    )

    cli(["list"])
    assert capsys.readouterr().err == ""

    (scoped_cli / "docs").mkdir()
    monkeypatch.chdir(scoped_cli / "docs")
    cli(["list"])
    assert capsys.readouterr().err == (
        "~/work/proj/.vcspull.yaml: './lib/' is ~/work/proj/docs/lib when you run "
        "vcspull here. Run it in ~/work/proj, or write the root in full.\n"
    )


@pytest.mark.parametrize(
    ("command", "message"),
    [
        ("add ~/x --depth 0", "argument --depth: must be a positive integer (got 0)"),
        ("discover ~ --depth 0", "argument --depth: must be a positive integer"),
        ("import gh me -w ~/c --limit -1", "argument --limit: must be 0 or more"),
        ("import gh me -w ~/c --min-stars -1", "argument --min-stars: must be 0 or"),
        ("import gh me", "the following arguments are required: -w/--workspace"),
        ("fmt --all --file x.yaml", "argument --file: not allowed with argument --all"),
        ("migrate --all -f x.yaml", "argument --file: not allowed with argument --all"),
        ("list --workspace=", "argument --workspace: expected a directory"),
        ("list one --bogus two", "unrecognized arguments: --bogus two"),
        ("add ~/x --dry-run ~/y", "unrecognized arguments: ~/y"),
    ],
)
def test_impossible_value_is_a_usage_error(
    command: str, message: str, capsys: pytest.CaptureFixture[str]
) -> None:
    """Every command exits 2 for these, as ``sync --jobs 0`` does."""
    assert _exit_status(command.split()) == 2
    assert f"error: {message}" in capsys.readouterr().err


@pytest.mark.parametrize(
    "command",
    [
        "list one --json two",
        "status one --json two",
        "sync one --dry-run two --json",
        "search ^one --any --json ^two",
    ],
)
def test_terms_may_stand_between_options(
    command: str, cloned: str, capsys: pytest.CaptureFixture[str]
) -> None:
    """Only the terms before the first option were accepted."""
    entries = ", ".join(f"{name}: {cloned}" for name in ("one", "two", "three"))
    write_config(pathlib.Path.home() / ".vcspull.yaml", f"~/code/: {{{entries}}}\n")

    cli(command.split())

    rows = json.loads(capsys.readouterr().out)
    assert [row["name"] for row in rows if row.get("name")] == ["one", "two"]


@pytest.mark.parametrize("command", ["list", "sync", "prune"])
def test_worktree_commands_take_no_project(
    command: str, scoped_cli: pathlib.Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """The option is documented for every command."""
    cli(["worktree", command, "--no-project"])
    assert "worktrees" in capsys.readouterr().out


def test_relative_paths_of_a_root_under_the_home_directory(
    cloned: str, capsys: pytest.CaptureFixture[str]
) -> None:
    """The option did nothing for a root that starts with ``~``."""
    cli(["sync", "one", "--dry-run", "--relative-paths"])
    assert "\n  + one  one  missing\n" in capsys.readouterr().out


def test_discover_names_a_repository_passed_as_the_folder(
    cloned: str, capsys: pytest.CaptureFixture[str]
) -> None:
    """It said that there was no Git repository in it."""
    cli(["discover", "~/server/one"])
    output = capsys.readouterr().out
    assert "is a repository itself. Add it with: vcspull add ~/server/one" in output


def test_status_tells_repositories_of_one_name_apart(
    cloned: str, capsys: pytest.CaptureFixture[str]
) -> None:
    """Two rows called ``one`` did not say which is which."""
    write_config(
        pathlib.Path.home() / ".vcspull.yaml",
        f"~/code/: {{one: {cloned}, two: {cloned}}}\n~/study/: {{one: {cloned}}}\n",
    )
    cli(["status"])
    lines = capsys.readouterr().out.splitlines()
    assert lines[:3] == [
        "✗ one (~/code/one): missing",
        "✗ two: missing",
        "✗ one (~/study/one): missing",
    ]


@pytest.mark.parametrize(
    "command", ["list", "status", "sync", "sync --dry-run", "worktree list"]
)
def test_a_term_outside_the_workspace_is_unmatched(
    command: str, cloned: str, capsys: pytest.CaptureFixture[str]
) -> None:
    """With ``--workspace``, a mistyped name passed for one that selects nothing."""
    write_config(
        pathlib.Path.home() / ".vcspull.yaml",
        f"~/code/: {{one: {cloned}}}\n~/study/: {{two: {cloned}}}\n",
    )
    cli([*command.split(), "one", "two", "nope", "--workspace", "~/code/"])
    printed = "".join(capsys.readouterr())
    for term in ("two", "nope"):
        missing = f'No repo found in config(s) for "{term}" in the workspace ~/code/'
        assert printed.count(missing) == 1
    if command.startswith("sync"):
        options = ["--workspace", "~/code/", "--exit-on-error"]
        assert _exit_status([*command.split(), "one", "two", *options]) == 1


@pytest.mark.parametrize(
    "command", ["list", "status", "sync --all", "search one", "worktree list"]
)
def test_unknown_workspace_is_an_error(
    command: str, cloned: str, capsys: pytest.CaptureFixture[str]
) -> None:
    """A mistyped workspace root selected nothing, and the command succeeded."""
    assert _exit_status([*command.split(), "--workspace", "~/cod/"]) == 1
    output, error = capsys.readouterr()
    assert output == ""
    assert error == (
        "vcspull: No workspace root matches '~/cod/'. "
        "The roots are: ~/code/, ~/work/proj/vendor/\n"
    )


@pytest.mark.parametrize("linked", [False, True])
@pytest.mark.parametrize(
    ("folder", "term", "names"),
    [
        ("code", "./one", ["one"]),
        ("code", "./*", ["one", "two"]),
        ("code", ".", ["one", "two"]),
        ("code/one", ".", ["one"]),
        ("code/one", "../two", ["two"]),
        ("study", "./*", []),
    ],
)
def test_path_term_counts_from_the_current_folder(
    folder: str,
    term: str,
    names: list[str],
    linked: bool,
    cloned: str,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """``./*`` selected every repository, and ``./one`` none."""
    home = pathlib.Path.home()
    if linked:
        (home / "disk [1]").mkdir()
        (home / "code").symlink_to(home / "disk [1]")
    (home / folder).mkdir(parents=True, exist_ok=True)
    monkeypatch.chdir(home / folder)
    cli(["list", term, "--json"])
    assert [entry["name"] for entry in json.loads(capsys.readouterr().out)] == names


@pytest.mark.parametrize("output", ["", " --json"])
@pytest.mark.parametrize(
    "command",
    ["list", "status", "sync --all", "sync x -n", "worktree list", "search x"],
)
def test_a_missing_configuration_is_not_an_empty_one(
    command: str,
    output: str,
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Someone who has not set vcspull up is told what to write."""
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / ".config"))
    monkeypatch.chdir(tmp_path)

    cli([*command.split(), *output.split()])
    captured = capsys.readouterr()
    assert captured.err.startswith(
        "No configuration file found. Create ~/.vcspull.yaml"
    )
    if output:
        json.loads(captured.out)

    write_config(tmp_path / ".vcspull.yaml", "{}\n")
    cli([*command.split(), *output.split()])
    assert "No configuration file" not in capsys.readouterr().err


def test_json_output_is_not_mixed_with_log_lines(
    cloned: str, capsys: pytest.CaptureFixture[str]
) -> None:
    """A program can read standard output although vcspull warns."""
    blocked = pathlib.Path.home() / "file"
    blocked.touch()
    cli(["sync", "one", "--json", "--log-file", str(blocked / "debug.log")])

    captured = capsys.readouterr()
    assert [row["reason"] for row in json.loads(captured.out)] == ["sync", "summary"]
    assert "Could not open debug log" in captured.err


@pytest.mark.parametrize("options", [[], ["--color", "never"]])
def test_piped_sync_writes_whole_lines(
    options: list[str], cloned: str, capsys: pytest.CaptureFixture[str]
) -> None:
    """Git redraws its progress, which a file or a pipe cannot show."""
    for done in ("cloned", "up to date"):
        cli(["sync", "one", *options])
        lines = capsys.readouterr().out.split("\n")
        assert not [line for line in lines if "\r" in line]
        assert lines[-4:] == [
            f"✓ Synced one → ~/code/one ({done})",
            "",
            "Summary: 1 repos, 1 synced, 0 failed",
            "",
        ]
        assert "" not in lines[:-4]


def test_messages_about_files_hide_the_home_directory(
    cloned: str, capsys: pytest.CaptureFixture[str]
) -> None:
    """Output that someone pastes into an issue does not name their account."""
    write_config(
        pathlib.Path.home() / ".vcspull.yaml",
        "~/code/: {gone: {repo: git+https://e.com/x, rev: v1, path: ~/file/gone}}\n",
    )
    (pathlib.Path.home() / "file").touch()
    cli(["sync", "gone", "--log-file", "~/debug.log"])

    output, warnings = capsys.readouterr()
    assert "~/.vcspull.yaml: legacy option locations are deprecated" in warnings
    assert "Full debug log: ~/debug.log" in warnings
    assert str(pathlib.Path.home()) not in output + warnings


def test_debug_log_has_the_traceback_of_a_failed_sync(
    cloned: str, tmp_path: pathlib.Path
) -> None:
    """The error is raised in another process, which has the only traceback."""
    write_config(
        pathlib.Path.home() / ".vcspull.yaml",
        "~/code/: {gone: git+file:///nonexistent/gone.git}\n",
    )
    log_file = tmp_path / "debug.log"
    cli(["sync", "gone", "--log-file", str(log_file)])

    text = log_file.read_text(encoding="utf-8")
    assert "Traceback (most recent call last):" in text
    assert "in update_repo" in text


@pytest.mark.parametrize(
    ("options", "content", "status", "message"),
    [
        ("-w ~/code/", f"~/code/: {{a: b}}\n~/code/: {{click: {_CLICK}}}", 0, ""),
        ("-w ./", f"~/work/proj/: {{click: {_CLICK}}}", 0, "Nothing to add."),
        ("-w ./ --pin v1", f"~/work/proj/: {{click: {_CLICK}}}", 1, "{rev: v1}"),
        ("-w ./ --depth 2", f"~/work/proj/: {{click: {_CLICK}}}", 1, "{depth: 2}"),
        ("-w ~/code/", f"~/code/: {{click: {_PINNED}}}", 1, f"the URL {_CLICK}"),
    ],
    ids=["repeated-root", "other-label", "pin", "depth", "url"],
)
def test_add_leaves_an_entry_that_exists_alone(
    options: str,
    content: str,
    status: int,
    message: str,
    scoped_cli: pathlib.Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """It asks nothing, writes nothing, and says what it did not record."""
    file = write_config(scoped_cli / "repos.yaml", f"{content}\n")

    command = ["add", _CLICK, *options.split(), "--file", str(file)]
    assert _exit_status(command) == status

    captured = capsys.readouterr()
    printed = captured.out + captured.err
    assert "'click' is already in " in printed
    assert message in printed
    assert "Found new repository" not in printed
    assert file.read_text(encoding="utf-8") == f"{content}\n"


_FORK = "git+https://example.com/fork/click.git"
_WEB = f"~/code/: {{web: {{repo: {_CLICK}, path: ~/code/click}}}}\n"


def _click_checkout(folder: str, url: str = _CLICK) -> pathlib.Path:
    """Make a checkout with *url* as its ``origin`` below the home directory."""
    checkout = pathlib.Path(folder).expanduser()
    subprocess.run(["git", "init", "-q", checkout], check=True)
    origin = url.removeprefix("git+")
    subprocess.run(
        ["git", "-C", checkout, "remote", "add", "origin", origin], check=True
    )
    return checkout


@pytest.mark.parametrize("holder", ["~/.vcspull.yaml", "~/.config/vcspull/a.yaml"])
@pytest.mark.parametrize(
    "command",
    [
        "add ~/code/click --yes",
        "add ~/code/click --yes --no-merge",
        f"add {_CLICK} --workspace ~/code/ --yes",
        "discover ~/code --yes",
    ],
)
def test_a_checkout_is_not_recorded_under_a_second_name(
    command: str,
    holder: str,
    scoped_cli: pathlib.Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """An entry with ``path:`` has the checkout, whatever its name and file."""
    home_file = write_config(pathlib.Path("~/.vcspull.yaml").expanduser(), "~/x/: {}\n")
    file = pathlib.Path(holder).expanduser()
    file.parent.mkdir(parents=True, exist_ok=True)
    write_config(file, _WEB)
    before = home_file.read_text(encoding="utf-8")
    _click_checkout("~/code/click")

    assert _exit_status(command.split()) == 0

    printed = capsys.readouterr().out
    assert holder in printed
    assert ("as 'web'" in printed) == command.startswith("add")
    assert home_file.read_text(encoding="utf-8") == before
    assert file.read_text(encoding="utf-8") == _WEB


def test_add_names_the_entry_to_edit_for_what_it_did_not_record(
    scoped_cli: pathlib.Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """The other entry keeps its settings, so a new pin is not dropped in silence."""
    file = write_config(pathlib.Path("~/.vcspull.yaml").expanduser(), _WEB)
    _click_checkout("~/code/click")

    assert _exit_status(["add", "~/code/click", "--pin", "v1", "--yes"]) == 1

    printed = capsys.readouterr()
    assert (
        f"~/code/click is already in ~/.vcspull.yaml as 'web', under '~/code/', "
        f"with the URL {_CLICK}. Edit it there to record 'working_copy: {{rev: v1}}'."
        in printed.out
        + printed.err
    )
    assert file.read_text(encoding="utf-8") == _WEB


def test_add_looks_again_after_a_root_was_chosen(
    scoped_cli: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """The answer decides on the checkout, so it can be one that is configured."""
    text = f"~/a/: {{flask: git+https://e.com/flask.git}}\n{_WEB}"
    file = write_config(pathlib.Path("~/.vcspull.yaml").expanduser(), text)
    monkeypatch.setattr("vcspull.cli.add.stdin_is_terminal", lambda: True)
    monkeypatch.setattr("vcspull.cli.add.ask", lambda *_, **__: "2")
    url = "https://github.com/pallets/click.git"

    assert _exit_status(["add", url]) == 0

    assert "~/code/click is already in ~/.vcspull.yaml as 'web'" in (
        capsys.readouterr().out
    )
    assert file.read_text(encoding="utf-8") == text


@pytest.mark.parametrize(
    ("command", "warned"),
    [
        (f"add {_FORK} --workspace ~/work/proj/ --yes", True),
        (f"add {_FORK} --workspace ~/work/proj/ --yes --no-project", False),
        (f"add {_FORK} --workspace ~/work/proj/ --yes --file ~/other.yaml", False),
        (f"add {_CLICK} --workspace ~/work/proj/ --yes", False),
        ("discover ~/work/proj --yes", True),
        ("discover ~/work/proj --yes --no-project", False),
    ],
    ids=[
        "add",
        "add-no-project",
        "add-other-file",
        "add-same-url",
        "discover",
        "discover-no-project",
    ],
)
def test_a_new_entry_that_a_project_file_overrides_is_reported(
    command: str,
    warned: bool,
    scoped_cli: pathlib.Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """It is written, because it applies elsewhere, but it says so before it asks."""
    file = write_config(pathlib.Path("~/.vcspull.yaml").expanduser(), "~/x/: {}\n")
    write_config(scoped_cli / ".vcspull.yaml", f"./: {{click: {_CLICK}}}\n")
    if command.startswith("discover"):
        _click_checkout("~/work/proj/click", _FORK)

    assert _exit_status(command.split()) == 0

    captured = capsys.readouterr()
    printed = captured.out + captured.err
    note = (
        "'click' has no effect here: ~/work/proj/.vcspull.yaml overrides it, "
        f"with the URL {_CLICK}"
    )
    assert (note in printed) == warned
    if "--file" not in command:
        assert "click" in file.read_text(encoding="utf-8")


@pytest.mark.parametrize(
    ("target", "warned"),
    [("~/.vcspull.yaml", False), ("~/.config/vcspull/a.yaml", True)],
)
def test_only_a_stronger_file_overrides_a_new_entry(
    target: str,
    warned: bool,
    scoped_cli: pathlib.Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """``~/.vcspull.yaml`` is read after the files in ``~/.config/vcspull/``."""
    for name in ("~/.vcspull.yaml", "~/.config/vcspull/a.yaml"):
        file = pathlib.Path(name).expanduser()
        file.parent.mkdir(parents=True, exist_ok=True)
        write_config(
            file, "~/x/: {}\n" if name == target else f"~/c/: {{click: {_CLICK}}}"
        )

    command = ["add", _FORK, "--workspace", "~/c/", "--file", target, "--yes"]
    assert _exit_status(command) == 0

    captured = capsys.readouterr()
    assert ("has no effect here" in captured.out + captured.err) == warned


@pytest.mark.parametrize("command", ["discover ~/code", "add ~/code/click"])
def test_an_unknown_home_in_another_file_stops_no_new_entry(
    command: str,
    scoped_cli: pathlib.Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Another machine may have that user, and only ``sync`` needs the folder."""
    file = write_config(pathlib.Path("~/.vcspull.yaml").expanduser(), "~/x/: {}\n")
    other = pathlib.Path("~/.config/vcspull/other.yaml").expanduser()
    other.parent.mkdir(parents=True)
    write_config(other, f"~/x/: {{app: {{repo: {_FORK}, path: ~nosuchuser/app}}}}\n")
    _click_checkout("~/code/click")

    assert _exit_status([*command.split(), "--yes"]) == 0

    assert "click" in file.read_text(encoding="utf-8")
    captured = capsys.readouterr()
    assert "nosuchuser" not in captured.out + captured.err


@pytest.mark.parametrize(
    ("command", "message"),
    [
        ("add ~/nope --yes", "~/nope does not exist."),
        ("discover ~/nope --yes", "~/nope does not exist."),
        ("discover ~/file --yes", "~/file is not a directory."),
    ],
)
def test_a_missing_path_is_an_error(
    command: str,
    message: str,
    scoped_cli: pathlib.Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A script can tell a mistyped path from a repository that was added."""
    (pathlib.Path.home() / "file").touch()
    assert _exit_status([*command.split(), "--file", "~/repos.yaml"]) == 1
    assert message in caplog.text


REMOTES = {
    "https": ("https://e.com/o/a", "git+https://e.com/o/a"),
    "path": ("/srv/my git/e.git", "git+file:///srv/my%20git/e.git"),
    "scheme-git": ("git://e.com/b", "git+git://e.com/b"),
    "scp": ("git@e.com:o/d.git", "git@e.com:o/d.git"),
    "shorthand": ("gh:o/f", "gh:o/f"),
    "ssh": ("ssh://git@e.com:22/o/c", "git+ssh://git@e.com:22/o/c"),
}


def test_add_and_discover_record_the_same_url(
    scoped_cli: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Both write a URL that ``sync`` takes for git's, as the checkout has it."""
    home = pathlib.Path.home()
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(home / ".gitconfig"))
    for name, (remote, _) in REMOTES.items():
        checkout = str(home / "code" / name)
        subprocess.run(["git", "init", "-q", checkout], check=True)
        config = ["config", "remote.origin.url", remote]
        subprocess.run(["git", "-C", checkout, *config], check=True)
    shorthand = ["config", "--global", "url.https://e.com/.insteadOf", "gh:"]
    subprocess.run(["git", *shorthand], check=True)

    assert _exit_status(["discover", "~/code", "--yes", "--file", "~/one.yaml"]) == 0
    for name in REMOTES:
        add = ["add", f"~/code/{name}", "--yes", "--file", "~/two.yaml"]
        assert _exit_status(add) == 0

    one, two = (
        DuplicateAwareConfigReader.from_file(home / file).content["~/code/"]
        for file in ("one.yaml", "two.yaml")
    )
    assert one == two
    assert {name: entry["repo"] for name, entry in one.items()} == {
        name: url for name, (_, url) in REMOTES.items()
    }
    assert {guess_vcs(entry["repo"]) for entry in one.values()} == {"git"}
    assert list(one) == list(REMOTES)


def test_alias_is_added_next_to_the_entries_of_a_repeated_root(
    scoped_cli: pathlib.Path,
) -> None:
    """The file read for the question is the one that is merged and saved."""
    file = write_config(
        scoped_cli / "repos.yaml",
        "~/code/:\n  first: git+https://example.com/a.git\n"
        "~/code/:\n  second: git+https://example.com/b.git\n",
    )
    options = ["-w", "~/code/", "--alias", "tool", "--yes", "--file", "repos.yaml"]

    assert _exit_status(["add", _CLICK, *options]) == 0

    content = DuplicateAwareConfigReader.from_file(file).content
    assert sorted(content["~/code/"]) == ["click", "first", "second"]


def test_alias_for_a_missing_checkout_fails_if_the_config_does_not_load(
    capsys: pytest.CaptureFixture[str],
    scoped_cli: pathlib.Path,
) -> None:
    """The entry may be in the file that vcspull could not read."""
    write_config(pathlib.Path.home() / ".vcspull.yaml", "~/code/: {flask: [\n")

    assert _exit_status(["add", "~/gone", "--alias", "foo", "--yes"]) == 1

    printed = capsys.readouterr()
    assert "the config does not load" in printed.out + printed.err


@pytest.mark.parametrize(
    ("content", "message"),
    [
        (
            "~/code/: {x: {rev: main}}\n",
            "'~/code/' -> 'x': expected a 'repo' key",
        ),
        (
            "~/code/: {x: {repo: u, rev: 1.0}}\n",
            "'~/code/' -> 'x'.repository.rev: 'rev' must be a string: put it in quotes",
        ),
        (
            "~/code/: {x: git+u}\n~/code/: {x: {rev: main}}\n",
            "'~/code/' -> 'x': expected a 'repo' key",
        ),
        (
            "~/code/: {x: git+u}\n~/code/: {x: {repo: git+u, rev: 1.5}}\n",
            "'~/code/' -> 'x'.repository.rev: 'rev' must be a string: put it in quotes",
        ),
        (
            "~/code/: {x: {repo: git+https://example.com/x.git, path: ~nobody-x/x}}\n",
            "'~/code/' -> 'x' -> path: no home directory for '~nobody-x/x'",
        ),
    ],
    ids=["shape", "field", "repeated-shape", "repeated-field", "home"],
)
def test_error_shortens_the_path_of_the_file(
    content: str,
    message: str,
    scoped_cli: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """The file is named where it is, with ``~`` for the home directory."""
    monkeypatch.setenv("DOTFILES", str(pathlib.Path.home()))
    write_config(pathlib.Path.home() / "repos.yaml", content)

    assert _exit_status(["sync", "--all", "--file=$DOTFILES/repos.yaml"]) == 1

    assert f"~/repos.yaml: {message}\n" in capsys.readouterr().err


def test_add_goes_on_if_another_config_is_nested_too_deeply(
    unreadable_files: dict[str, bytes],
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Only the conditions of the other file are not checked."""
    folder = pathlib.Path.home() / ".config" / "vcspull"
    folder.mkdir(parents=True)
    (folder / "deep.json").write_bytes(unreadable_files["deep.json"])

    assert _exit_status(["add", "~/code/jq", "--yes"]) == 0

    printed = capsys.readouterr()
    assert "deep.json could not be read" in printed.out + printed.err


@pytest.mark.parametrize("command", [f"add {_CLICK} -w ~/code/", "discover ~/code"])
def test_only_a_new_file_is_announced(
    command: str,
    unreadable_files: dict[str, bytes],
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Vcspull says that it creates a file, and is silent when it adds to one."""
    argv = [*command.split(), "--dry-run", "--file", "~/repos.yaml"]
    for exists in (False, True):
        if exists:
            write_config(pathlib.Path.home() / "repos.yaml", "~/code/: {}\n")
        assert _exit_status(argv) == 0
        printed = capsys.readouterr()
        created = "A new one will be created" in printed.out + printed.err
        assert created is not exists


def test_config_that_is_not_checked_is_named_once(
    unreadable_files: dict[str, bytes],
    capsys: pytest.CaptureFixture[str],
) -> None:
    """The warning about another file does not repeat its path in the reason."""
    write_config(pathlib.Path.home() / ".vcspull.yaml", "- flask\n")

    assert _exit_status(["discover", "~/code", "--yes", "--file=~/repos.yaml"]) == 0

    printed = capsys.readouterr()
    assert (
        "~/.vcspull.yaml could not be read (expected workspace roots such as "
        "'~/code/' at the top, not a list); handles in it were not checked"
    ) in printed.out + printed.err


@pytest.mark.parametrize("command", ["fmt --write", "migrate --write"])
def test_failed_rewrite_is_an_error(
    command: str,
    scoped_cli: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """The reason is shown, and the file keeps its content."""
    file = write_config(
        scoped_cli / "repos.yaml",
        "~/code/:\n  flask:\n    url: git+https://github.com/pallets/flask.git\n"
        "    rev: main\n",
    )
    before = file.read_bytes()
    monkeypatch.setattr("vcspull.config._atomic_write", _disk_full)

    status = _exit_status([*command.split(), "--file", "repos.yaml"])

    assert status == 1
    assert capsys.readouterr().err.endswith(
        "~/work/proj/repos.yaml: could not be saved: No space left on device\n"
    )
    assert file.read_bytes() == before


_ADD_AND_DISCOVER = [
    f"add {_CLICK} -w ~/code/",
    f"add {_CLICK} -w ~/code/ --no-merge",
    "discover ~/code",
    "discover ~/code --no-merge",
]


@pytest.mark.parametrize("command", _ADD_AND_DISCOVER)
def test_root_without_repositories_by_name_is_an_error(
    command: str,
    unreadable_files: dict[str, bytes],
    scoped_cli: pathlib.Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Nothing can be added there, so neither command asks or reports success."""
    content = "~/study/: {}\n~/code: [flask]\n"
    file = write_config(scoped_cli / "repos.yaml", content)

    status = _exit_status([*command.split(), "--file", "repos.yaml"])

    captured = capsys.readouterr()
    assert status == 1
    assert "?" not in captured.out
    assert captured.err == (
        "vcspull: ~/work/proj/repos.yaml: '~/code': expected repositories by name, "
        "not a list\n"
    )
    assert file.read_text(encoding="utf-8") == content


@pytest.mark.parametrize(
    ("before", "after"),
    [("", "~/code/:\n"), ("", "~/code:\n"), ("~/code:\n", "")],
    ids=["same-spelling", "other-spelling", "first"],
)
@pytest.mark.parametrize("command", [*_ADD_AND_DISCOVER, "fmt --write"])
def test_empty_repeat_of_a_root_deletes_nothing(
    command: str,
    before: str,
    after: str,
    unreadable_files: dict[str, bytes],
    scoped_cli: pathlib.Path,
) -> None:
    """The entries of the other section stay when the two are merged."""
    kept = "~/code/:\n  kept: git+https://example.com/kept.git\n"
    file = write_config(scoped_cli / "repos.yaml", f"{before}{kept}{after}")
    argv = [*command.split(), "--file", "repos.yaml"]

    assert _exit_status(argv if "fmt" in command else [*argv, "--yes"]) == 0

    sections = [section for _, section in DuplicateAwareConfigReader.load_items(file)]
    assert any("kept" in entries for entries in sections if isinstance(entries, dict))


@pytest.mark.parametrize(
    "command", [*_ADD_AND_DISCOVER, "fmt --write", "migrate --write"]
)
def test_saving_keeps_comments(
    command: str,
    unreadable_files: dict[str, bytes],
    scoped_cli: pathlib.Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Every command that saves a file deleted the comments in it."""
    file = write_config(
        scoped_cli / "repos.yaml",
        "# mine\n\n# work\n~/code:\n  # large\n"
        "  z: {repo: 'git+https://e.com/a#b', rev: v1} # pinned\n"
        "  # y: git+https://e.com/y\n",
    )
    argv = [*command.split(), "--file", "repos.yaml"]

    assert _exit_status(argv if "--write" in argv else [*argv, "--yes"]) == 0

    saved = file.read_text(encoding="utf-8").splitlines()
    assert saved[:3] == ["# mine", "", "# work"]
    assert saved[3].startswith("~/code")
    assert saved[saved.index("  z:  # pinned") - 1] == "  # large"
    assert "  # y: git+https://e.com/y" in saved[saved.index("  z:  # pinned") + 1 :]
    assert "comment" not in capsys.readouterr().err


def test_saving_names_the_comments_it_deletes(
    scoped_cli: pathlib.Path, caplog: pytest.LogCaptureFixture
) -> None:
    """A comment on an entry that is removed goes with it, but not in silence."""
    file = write_config(
        scoped_cli / "repos.yaml", "~/code/:\n  a: u # mirror\n  b: u # fork\n"
    )

    save_config(file, {"~/code/": {"b": "u"}})

    assert file.read_text(encoding="utf-8") == "~/code/:\n  b: u  # fork\n"
    message = "deletes a comment on what is no longer in it: # mirror"
    assert caplog.messages == [f"Saving ~/work/proj/repos.yaml {message}"]


@pytest.mark.parametrize("command", _ADD_AND_DISCOVER)
def test_empty_root_takes_a_repository(
    command: str,
    unreadable_files: dict[str, bytes],
    scoped_cli: pathlib.Path,
) -> None:
    """A root is left empty when its last entry is deleted by hand."""
    file = write_config(scoped_cli / "repos.yaml", "~/code/:\n~/study/: {}\n")
    assert _exit_status(["list", "--file", "repos.yaml"]) == 0

    assert _exit_status([*command.split(), "--yes", "--file", "repos.yaml"]) == 0

    content = DuplicateAwareConfigReader.from_file(file).content
    assert sorted(content) == ["~/code/", "~/study/"]
    assert len(content["~/code/"]) == 1


@pytest.mark.parametrize(
    "command",
    [
        ["add", "git+https://github.com/pallets/click.git", "-w", "~/code/", "--yes"],
        ["discover", "~/code", "--yes"],
        ["fmt", "--write"],
        ["migrate", "--write"],
    ],
    ids=lambda command: command[0],
)
def test_commands_that_write_use_a_json_dotfile(
    command: list[str],
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """``~/.vcspull.json`` is edited, and no YAML file appears beside it."""
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.chdir(tmp_path)
    dotfile = write_config(
        tmp_path / ".vcspull.json",
        '{"~/code/": {"flask": {"url": "git+https://github.com/pallets/flask.git",'
        ' "rev": "main"}}}',
    )
    before = dotfile.read_text(encoding="utf-8")
    click = tmp_path / "code" / "click"
    subprocess.run(["git", "init", "--quiet", str(click)], check=True)
    subprocess.run(
        ["git", "-C", str(click), "remote", "add", "origin", "https://e.com/click"],
        check=True,
    )

    with contextlib.suppress(SystemExit):
        cli(command)

    assert dotfile.read_text(encoding="utf-8") != before
    assert not (tmp_path / ".vcspull.yaml").exists()
    capsys.readouterr()
    cli(["list", "--json"])
    assert "flask" in capsys.readouterr().out


@pytest.mark.parametrize(
    "command",
    [
        ["list"],
        ["sync", "--all", "--dry-run"],
        ["fmt"],
        ["fmt", "--all"],
        ["migrate"],
        ["migrate", "--all"],
        ["add", "git+https://e.com/x.git", "-w", "~/code/", "--yes"],
        ["discover", "~/code", "--yes"],
        ["import", "github", "someone", "-w", "~/code/", "--yes"],
        ["search", "flask"],
        ["status"],
        ["worktree", "list"],
        ["config", "ls"],
    ],
    ids=" ".join,
)
def test_two_home_dotfiles_are_both_named(
    command: list[str],
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Every command names the two files and says what to do about them."""
    monkeypatch.setenv("HOME", str(tmp_path))
    (tmp_path / "code").mkdir()
    write_config(tmp_path / ".vcspull.yaml", "{}\n")
    write_config(tmp_path / ".vcspull.json", "{}\n")

    with pytest.raises(SystemExit) as error:
        cli(command)

    assert error.value.code == 1
    printed = capsys.readouterr()
    message = (
        "found both ~/.vcspull.yaml and ~/.vcspull.json; "
        "merge them into one, or pass one with --file\n"
    )
    if command[0] == "import":
        assert printed.err == f"✗ {message}"
    else:
        assert printed.err == f"vcspull: {message}"


@pytest.mark.parametrize("name", [".vcspull.yaml", ".vcspull.yml", ".vcspull.json"])
@pytest.mark.parametrize(
    "command",
    [
        "add git+https://e.com/flask --workspace ./vendor/ --yes",
        "discover . --recursive --yes",
        "fmt --write",
        "migrate --write",
    ],
)
def test_without_a_home_file_the_project_file_is_edited(
    command: str,
    name: str,
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """These commands used to know ``.vcspull.yaml`` only, and ``add`` created it."""
    monkeypatch.setenv("HOME", str(tmp_path))
    project = tmp_path / "project"
    jinja = str(project / "vendor" / "jinja")
    subprocess.run(["git", "init", "--quiet", jinja], check=True)
    remote = ["remote", "add", "origin", "https://e.com/jinja"]
    subprocess.run(["git", "-C", jinja, *remote], check=True)
    entry = {"url": "git+https://e.com/click", "rev": "v1"}
    (project / name).write_text(json.dumps({"./vendor/": {"click": entry}}))
    before = (project / name).read_text(encoding="utf-8")
    monkeypatch.chdir(project)

    with contextlib.suppress(SystemExit):
        cli(command.split())

    assert (project / name).read_text(encoding="utf-8") != before
    assert [path.name for path in project.glob(".vcspull*")] == [name]


_WRITERS = [
    "add git+https://e.com/n.git -w ~/code/ --yes",
    "discover ~/code --yes",
    "fmt --write",
    "migrate --write",
]


@pytest.fixture
def user_dir(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> pathlib.Path:
    """Return the user's config directory, in a home with one checkout."""
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / ".config"))
    # It would name the real files of whoever runs the tests.
    monkeypatch.delenv("VCSPULL_CONFIGDIR", raising=False)
    found = str(tmp_path / "code" / "n")
    subprocess.run(["git", "init", "--quiet", found], check=True)
    remote = ["remote", "add", "origin", "https://e.com/n.git"]
    subprocess.run(["git", "-C", found, *remote], check=True)
    (tmp_path / "work").mkdir()
    monkeypatch.chdir(tmp_path / "work")
    directory = tmp_path / ".config" / "vcspull"
    directory.mkdir(parents=True)
    return directory


_OLD_STYLE = "~/code/:\n  flask: {url: git+https://e.com/flask.git, rev: v1}\n"


@pytest.mark.parametrize("command", _WRITERS)
def test_the_only_file_in_the_user_directory_is_edited(
    command: str,
    user_dir: pathlib.Path,
    tmp_path: pathlib.Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """``sync`` read the file, and ``add`` started another that it did not read."""
    team = write_config(user_dir / "team.yaml", _OLD_STYLE)

    with contextlib.suppress(SystemExit):
        cli(command.split())

    assert team.read_text(encoding="utf-8") != _OLD_STYLE
    assert [*tmp_path.rglob("*.yaml")] == [team]
    capsys.readouterr()
    cli(["list", "--json"])
    names = {repo["name"] for repo in json.loads(capsys.readouterr().out)}
    assert names == ({"flask", "n"} if command[0] in "ad" else {"flask"})


@pytest.mark.parametrize(
    "command", [*_WRITERS, "import github someone -w ~/code/ --yes"]
)
def test_several_files_in_the_user_directory_are_named(
    command: str,
    user_dir: pathlib.Path,
    tmp_path: pathlib.Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Nothing says which one is meant, and a new file would not help."""
    files = [write_config(user_dir / name, _OLD_STYLE) for name in ("a.yaml", "b.json")]

    with pytest.raises(SystemExit) as error:
        cli(command.split())

    assert error.value.code == 1
    assert (
        "found several config files; pass one with --file: "
        "~/.config/vcspull/a.yaml, ~/.config/vcspull/b.json\n"
    ) in capsys.readouterr().err
    assert {file.read_text(encoding="utf-8") for file in files} == {_OLD_STYLE}
    assert not [*tmp_path.rglob(".vcspull*")]


@pytest.mark.parametrize("command", _WRITERS)
@pytest.mark.parametrize("place", [".vcspull.yaml", "work/.vcspull.yaml"])
def test_the_home_and_the_project_file_come_before_the_user_directory(
    command: str,
    place: str,
    user_dir: pathlib.Path,
    tmp_path: pathlib.Path,
) -> None:
    """Whoever has one of these keeps the file that the commands edited before."""
    others = [
        write_config(user_dir / name, _OLD_STYLE) for name in ("a.yaml", "b.yaml")
    ]
    text = _OLD_STYLE.replace("~/code", "." if "work" in place else "~/code")
    edited = write_config(tmp_path / place, text)

    arguments = command.replace("~/code", ".") if "work" in place else command
    if arguments.startswith("discover"):
        (tmp_path / "code" / "n").rename(tmp_path / "work" / "n")
        arguments = "discover . --yes" if "work" in place else "discover ~/work --yes"
    with contextlib.suppress(SystemExit):
        cli(arguments.split())

    assert edited.read_text(encoding="utf-8") != text
    assert {other.read_text(encoding="utf-8") for other in others} == {_OLD_STYLE}


@pytest.mark.parametrize("repo", ["~/code/n", "https://e.com/n.git -w ~/code/"])
def test_an_alias_goes_into_the_file_that_has_the_entry(
    repo: str, user_dir: pathlib.Path
) -> None:
    """There is only one such file, however many there are."""
    write_config(user_dir / "a.yaml", "~/other/: {jinja: git+https://e.com/j.git}\n")
    team = write_config(user_dir / "b.yaml", "~/code/: {n: git+https://e.com/n.git}\n")

    cli(["add", *repo.split(), "--alias", "short", "--yes"])

    assert "alias: short" in team.read_text(encoding="utf-8")


def test_an_alias_for_a_project_entry_names_the_project_file(
    user_dir: pathlib.Path,
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Asking for one of the user files led to a second refusal."""
    for name in ("a.yaml", "b.yaml"):
        write_config(user_dir / name, "~/other/: {jinja: git+https://e.com/j.git}\n")
    (tmp_path / "code" / "n").rename(tmp_path / "work" / "n")
    project = tmp_path / "work" / ".vcspull.yaml"
    write_config(project, "~/work/: {n: git+https://e.com/n.git}\n")
    (tmp_path / "work" / "sub").mkdir()
    monkeypatch.chdir(tmp_path / "work" / "sub")

    with pytest.raises(SystemExit):
        cli(["add", "../n", "--alias", "short", "--yes"])

    error = capsys.readouterr().err
    assert "pass -f ~/work/.vcspull.yaml" in error
    assert "several" not in error


@pytest.mark.parametrize("place", [".vcspull.yaml", ".config/vcspull/team.yaml"])
@pytest.mark.parametrize(
    "roots", ["~/o/: {}", "~/o/: {}\n~/code/: {jinja: git+https://e.com/j.git}"]
)
@pytest.mark.parametrize(
    "command",
    [
        "add https://e.com/n.git -w ./ --yes",
        "add n -w . --yes",
        "discover . -w ./ --yes",
        "import",
    ],
)
def test_a_user_file_gets_the_working_directory_in_full(
    command: str,
    roots: str,
    place: str,
    user_dir: pathlib.Path,
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """``./`` is another folder as soon as the next command runs elsewhere."""
    from tests.cli.test_import_repos import (
        MockImporter,
        _make_repo,
        _run_import_defaults,
    )

    file = write_config(tmp_path / place, f"{roots}\n")
    monkeypatch.chdir(tmp_path / "code")

    if command == "import":
        _run_import_defaults(
            MockImporter(service_name="GitHub", repos=[_make_repo("n")]),
            workspace="./",
            yes=True,
        )
    else:
        cli(command.split())

    content = DuplicateAwareConfigReader.from_file(file).content
    assert sorted(content) == ["~/code/", "~/o/"]
    assert "n" in content["~/code/"]
    assert "./" not in capsys.readouterr().out


@pytest.mark.parametrize("command", ["fmt --write", "discover ~/code --yes"])
def test_relative_roots_are_not_moved_to_the_working_directory(
    command: str, user_dir: pathlib.Path
) -> None:
    """``./vendor/`` became a path below whatever folder the command ran in."""
    team = write_config(
        user_dir / "team.yaml",
        "./vendor/: {j: git+https://e.com/j.git}\n./: {k: git+https://e.com/k.git}\n",
    )

    cli(command.split())

    content = DuplicateAwareConfigReader.from_file(team).content
    assert {"./", "./vendor/"} <= content.keys() <= {"./", "./vendor/", "~/code/"}


def test_fmt_keeps_a_project_file_portable(
    user_dir: pathlib.Path, tmp_path: pathlib.Path
) -> None:
    """``fmt`` put the home folder of one user into a file that others share."""
    file = write_config(
        tmp_path / "work" / ".vcspull.yaml",
        "./vendor: {j: git+https://e.com/j.git}\nlibs: {k: git+https://e.com/k.git}\n",
    )

    cli(["fmt", "--write"])

    content = DuplicateAwareConfigReader.from_file(file).content
    assert list(content) == ["./vendor/", "libs/"]


def test_a_new_file_goes_where_a_link_points(
    user_dir: pathlib.Path, tmp_path: pathlib.Path
) -> None:
    """A link into a dotfiles checkout is there before the file that it names."""
    team = write_config(user_dir / "team.yaml", _OLD_STYLE)
    (tmp_path / "code" / "n").rename(tmp_path / "work" / "n")
    link = tmp_path / "work" / ".vcspull.yaml"
    link.symlink_to("repos.yaml")

    cli(["add", "n", "--yes"])

    assert link.is_symlink()
    assert "n:" in (tmp_path / "work" / "repos.yaml").read_text(encoding="utf-8")
    assert team.read_text(encoding="utf-8") == _OLD_STYLE


def test_import_leaves_the_project_file_alone(
    user_dir: pathlib.Path, tmp_path: pathlib.Path
) -> None:
    """It adds many repositories, which are the user's and not the project's."""
    project = write_config(tmp_path / "work" / ".vcspull.yaml", "{}\n")
    assert _resolve_import_file(None) == tmp_path / ".vcspull.yaml"

    team = write_config(user_dir / "team.yaml", _OLD_STYLE)
    assert _resolve_import_file(None) == team
    assert project.read_text(encoding="utf-8") == "{}\n"

    link = tmp_path / ".vcspull.yaml"
    link.symlink_to("dotfiles.yaml")
    assert _resolve_import_file(None) == link


@pytest.mark.parametrize("command", ["fmt", "migrate"])
@pytest.mark.parametrize(
    ("variable", "place"),
    [("VCSPULL_CONFIGDIR", "~/other"), ("XDG_CONFIG_HOME", "~/other/vcspull")],
)
def test_the_configured_user_directory_is_used_and_named(
    command: str,
    variable: str,
    place: str,
    user_dir: pathlib.Path,
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """The message named a folder that was not searched."""
    monkeypatch.setenv(variable, str(tmp_path / "other"))
    write_config(user_dir / "team.yaml", _OLD_STYLE)
    directory = expand_user(pathlib.Path(place))
    directory.mkdir(parents=True)

    with pytest.raises(SystemExit):
        cli([command])
    assert f"or in {place}/. Name one with --file." in capsys.readouterr().err

    file = write_config(directory / "mine.yaml", _OLD_STYLE)
    cli([command, "--write"])
    assert file.read_text(encoding="utf-8") != _OLD_STYLE


@pytest.mark.parametrize("command", ["add", "discover", "fmt", "migrate", "import"])
def test_help_names_both_home_files(
    command: str, capsys: pytest.CaptureFixture[str]
) -> None:
    """The default for ``--file`` is whichever home file exists."""
    arguments = [command, "github"] if command == "import" else [command]
    with contextlib.suppress(SystemExit):
        cli([*arguments, "--help"])
    printed = " ".join(capsys.readouterr().out.split())
    assert "(default: ~/.vcspull.yaml or .json" in printed
    assert "else the one in ~/.config/vcspull/)" in printed


@pytest.mark.parametrize("command", ["list", "status", "fmt"])
@pytest.mark.parametrize("name", ["2048", "1.5", "2026-01-01", "yes", "null"])
def test_repository_name_that_is_not_text_is_named(
    name: str,
    command: str,
    tmp_path: pathlib.Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """A repository called 2048 needs quotes, and the error says so."""
    config_file = write_config(
        tmp_path / "repos.yaml",
        f"~/code/:\n  flask: git+https://e.com/flask\n  {name}: git+https://e.com/a\n",
    )

    with pytest.raises(SystemExit) as error:
        cli([command, "--file", str(config_file)])

    assert error.value.code == 1
    printed = capsys.readouterr()
    assert (
        "repos.yaml: the repository name on line 3 is not read as text; "
        f"write it as '{name}'\n"
    ) in printed.out + printed.err


@pytest.mark.parametrize("command", ["list", "fmt"])
@pytest.mark.parametrize("root", ["2026", "2026-01-01", "on", "null"])
def test_workspace_root_that_is_not_text_is_named(
    root: str,
    command: str,
    tmp_path: pathlib.Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """A root YAML reads as a number, say, is named the way the file spells it."""
    config_file = write_config(
        tmp_path / "repos.yaml",
        f"~/code/:\n  flask: git+https://e.com/flask\n{root}:\n  a: git+https://e.com/a\n",
    )

    with pytest.raises(SystemExit) as error:
        cli([command, "--file", str(config_file)])

    assert error.value.code == 1
    printed = capsys.readouterr()
    assert (
        "repos.yaml: the workspace root on line 3 is not read as text; "
        f"write it as '{root}'\n"
    ) in printed.out + printed.err
