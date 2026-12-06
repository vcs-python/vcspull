"""Tests for ``vcspull config ls``, project containment, and the scope flags."""

from __future__ import annotations

import json
import pathlib
import textwrap
import typing as t

import pytest

from tests.helpers import write_config
from vcspull.cli import cli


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
    human_out = capsys.readouterr().out
    assert "skipping " in human_out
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
    all_out = capsys.readouterr().out
    assert "skipping " in all_out
    assert "No configuration files found" not in all_out
    assert escaping.read_text(encoding="utf-8") == before

    with pytest.raises(SystemExit) as excinfo:
        cli(["fmt", "--write"])
    assert excinfo.value.code == 1
    assert escaping.read_text(encoding="utf-8") == before


def test_discover_and_add_guard_project_targets(
    scoped_cli: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """``discover``, ``add``, ``fmt --all``, and ``import --json`` guard scopes."""
    home = pathlib.Path.home()
    (home / ".vcspull.yaml").unlink()
    write_config(
        home / ".vcspull.json", '{"~/existing/": {"a": "git+https://e.com/a"}}'
    )
    escaping = _escaping(scoped_cli)
    before = escaping.read_text(encoding="utf-8")
    (scoped_cli / "vendor").mkdir()

    with pytest.raises(SystemExit) as excinfo:
        cli(["discover", str(scoped_cli / "vendor"), "--yes"])
    assert excinfo.value.code == 1
    assert "refusing to modify" in capsys.readouterr().err
    assert escaping.read_text(encoding="utf-8") == before

    # 'add' and 'add --alias' refuse before prompting or reading escaping config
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

    # Out-of-dir write without -f refuses instead of creating ~/.vcspull.yaml
    escaping.unlink()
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

    # 'discover .' catches a symlinked checkout pointing outside the project dir
    from tests.cli.test_discover import init_git_repo

    ext_repo = home / "code" / "ext"
    init_git_repo(ext_repo, "https://e.com/ext.git")
    (scoped_cli / "ext").symlink_to(ext_repo, target_is_directory=True)
    with pytest.raises(SystemExit) as disc_exc:
        cli(["discover", str(scoped_cli), "--yes"])
    assert disc_exc.value.code == 1
    assert "refusing to write" in capsys.readouterr().err
    (scoped_cli / "ext").unlink()

    # 'fmt --all' preserves real scope labels (not 'explicit scope') in handle notes
    (home / ".vcspull.json").unlink()
    write_config(
        home / ".vcspull.yaml",
        "~/w/:\n  a: {repo: git+https://e.com/a, alias: x}\n  x: git+https://e.com/x\n",
    )
    cli(["fmt", "--all"])
    fmt_out = capsys.readouterr()
    assert "(user scope)" in fmt_out.out + fmt_out.err
    assert "(explicit scope)" not in fmt_out.out + fmt_out.err

    # 'import --json' suppresses alias-collision warnings on stdout
    from vcspull._internal.remotes.base import RemoteRepo
    from vcspull.cli.import_cmd._common import _run_import
    from vcspull.log import setup_logger

    class _StubImporter:
        service_name = "GitHub"

        def fetch_repos(self, options: object) -> t.Iterator[RemoteRepo]:
            del options
            yield RemoteRepo(
                name="x",
                clone_url="https://e.com/x.git",
                ssh_url="git@e.com:o/x.git",
                html_url="https://e.com/o/x",
                description=None,
                language=None,
                topics=(),
                stars=0,
                is_fork=False,
                is_archived=False,
                default_branch="main",
                owner="o",
            )

    setup_logger()
    capsys.readouterr()
    assert (
        _run_import(
            _StubImporter(),
            service_name="github",
            target="o",
            workspace=str(home / "code"),
            mode="user",
            language=None,
            topics=None,
            min_stars=0,
            include_archived=False,
            include_forks=False,
            limit=10,
            config_path_str=None,
            dry_run=True,
            yes=True,
            output_json=True,
            output_ndjson=False,
            color="never",
        )
        == 0
    )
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
