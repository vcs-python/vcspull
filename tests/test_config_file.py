"""Tests for vcspull configuration files."""

from __future__ import annotations

import os
import pathlib
import textwrap
import typing as t

import pytest

from vcspull import config, exc
from vcspull._internal.config_reader import ConfigReader, config_format_from_path
from vcspull.config import expand_dir, extract_repos
from vcspull.validator import is_valid_config

from .fixtures import example as fixtures
from .helpers import EnvironmentVarGuard, write_config


class WorkingCopyErrorFixture(t.NamedTuple):
    """Invalid checkout targets rejected identically for main and extra copies."""

    test_id: str
    target: dict[str, t.Any]
    error_key: str


@pytest.mark.parametrize("worktree", [False, True], ids=["main", "worktree"])
@pytest.mark.parametrize(
    list(WorkingCopyErrorFixture._fields),
    [
        WorkingCopyErrorFixture("missing-ref", {}, "must specify one"),
        WorkingCopyErrorFixture(
            "multiple-refs", {"branch": "main", "tag": "v1"}, "multiple refs"
        ),
        WorkingCopyErrorFixture("boolean-revision", {"rev": True}, "rev"),
        WorkingCopyErrorFixture(
            "unknown-key", {"branch": "main", "brnach": "x"}, "brnach"
        ),
        WorkingCopyErrorFixture(
            "unknown-policy", {"branch": "main", "sync": {"drfit": "keep"}}, "drfit"
        ),
        WorkingCopyErrorFixture(
            "bad-drift", {"branch": "main", "sync": {"drift": "reset"}}, "sync.drift"
        ),
        WorkingCopyErrorFixture(
            "bad-dirty", {"branch": "main", "sync": {"dirty": True}}, "sync.dirty"
        ),
        WorkingCopyErrorFixture(
            "bad-remote", {"branch": "main", "remote": False}, "remote"
        ),
    ],
)
def test_load_rejects_invalid_working_copy(
    test_id: str,
    target: dict[str, t.Any],
    error_key: str,
    worktree: bool,
    tmp_path: pathlib.Path,
) -> None:
    """Load errors identify the file, workspace, repository, and target field."""
    config_file = tmp_path / "repos.yaml"
    entry: dict[str, t.Any] = {"repo": "git+https://example.test/project.git"}
    key = "worktrees" if worktree else "working_copy"
    entry[key] = [{"dir": "../extra", **target}] if worktree else target
    config.save_config_yaml(config_file, {"~/code/": {"project": entry}})

    with pytest.raises(exc.VCSPullError) as error:
        config.load_configs([config_file])

    for expected in ("repos.yaml", "~/code/", "project", key, error_key):
        assert expected in str(error.value)


def test_load_keeps_working_copy_policies(tmp_path: pathlib.Path) -> None:
    """Main and extra checkout targets retain their explicit update policies."""
    config_file = tmp_path / "repos.yaml"
    target = {
        "rev": 42,
        "remote": "upstream",
        "sync": {"drift": "follow", "dirty": "preserve"},
    }
    config.save_config_yaml(
        config_file,
        {
            "~/code/": {
                "project": {
                    "repo": "git+https://example.test/project.git",
                    "working_copy": target,
                    "worktrees": [{"dir": "../extra", **target}],
                }
            }
        },
    )

    [loaded] = config.load_configs([config_file])

    assert loaded["working_copy"] == target
    assert loaded["worktrees"] == [{"dir": "../extra", **target}]


@pytest.fixture
def yaml_config(config_path: pathlib.Path) -> pathlib.Path:
    """Ensure and return vcspull yaml configuration file path."""
    yaml_file = config_path / "repos1.yaml"
    yaml_file.touch()
    return yaml_file


@pytest.fixture
def json_config(config_path: pathlib.Path) -> pathlib.Path:
    """Ensure and return vcspull json configuration file path."""
    json_file = config_path / "repos2.json"
    json_file.touch()
    return json_file


def test_dict_equals_yaml() -> None:
    """Verify that example YAML is returning expected dict fmt."""
    config = ConfigReader._load(
        fmt="yaml",
        content="""\
            /home/me/myproject/study/:
              linux: git+git://git.kernel.org/linux/torvalds/linux.git
              freebsd: git+https://github.com/freebsd/freebsd.git
              sphinx: hg+https://bitbucket.org/birkenfeld/sphinx
              docutils: svn+http://svn.code.sf.net/p/docutils/code/trunk
            /home/me/myproject/github_projects/:
              kaptan:
                url: git+git@github.com:tony/kaptan.git
                remotes:
                  upstream: git+https://github.com/emre/kaptan
                  ms: git+https://github.com/ms/kaptan.git
            /home/me/myproject:
              .vim:
                url: git+git@github.com:tony/vim-config.git
                shell_command_after: ln -sf /home/me/.vim/.vimrc /home/me/.vimrc
              .tmux:
                url: git+git@github.com:tony/tmux-config.git
                shell_command_after:
                  - ln -sf /home/me/.tmux/.tmux.conf /home/me/.tmux.conf
            """,
    )
    assert fixtures.config_dict == config


def test_export_json(tmp_path: pathlib.Path) -> None:
    """Test exporting vcspull to JSON format."""
    json_config = tmp_path / ".vcspull.json"

    config = ConfigReader(content=fixtures.config_dict)

    json_config_data = config.dump("json", indent=2)

    json_config.write_text(json_config_data, encoding="utf-8")

    new_config = ConfigReader._from_file(json_config)
    assert fixtures.config_dict == new_config


def test_export_yaml(tmp_path: pathlib.Path) -> None:
    """Test exporting vcspull to YAML format."""
    yaml_config = tmp_path / ".vcspull.yaml"

    config = ConfigReader(content=fixtures.config_dict)

    yaml_config_data = config.dump("yaml", indent=2)
    yaml_config.write_text(yaml_config_data, encoding="utf-8")

    new_config = ConfigReader._from_file(yaml_config)
    assert fixtures.config_dict == new_config


def test_scan_config(tmp_path: pathlib.Path) -> None:
    """Test scanning of config files."""
    config_files: list[str] = []

    exists = os.path.exists
    garbage_file = tmp_path / ".vcspull.psd"
    garbage_file.write_text("wat", encoding="utf-8")

    for _r, _d, file in os.walk(str(tmp_path)):
        config_files += [
            str(tmp_path / scanned_file)
            for scanned_file in file
            if scanned_file.endswith((".json", "yaml"))
            and scanned_file.startswith(".vcspull")
        ]

    files = 0
    if exists(str(tmp_path / ".vcspull.json")):
        files += 1
        assert str(tmp_path / ".vcspull.json") in config_files

    if exists(str(tmp_path / ".vcspull.yaml")):
        files += 1
        assert str(tmp_path / ".vcspull.json") in config_files

    assert len(config_files) == files


def test_expand_shell_command_after() -> None:
    """Test resolution / expansion of configuration shorthands and variables."""
    # Expand shell commands from string to list.
    assert is_valid_config(fixtures.config_dict)
    config = extract_repos(fixtures.config_dict)

    assert config, fixtures.config_dict_expanded


def test_expandenv_and_homevars() -> None:
    """Ensure ~ tildes and environment template vars are resolved."""
    config1 = ConfigReader._load(
        content="""\
                '~/study/':
                  sphinx: hg+file://{hg_repo_path}
                  docutils: svn+file://{svn_repo_path}
                  linux: git+file://{git_repo_path}
                '${HOME}/github_projects/':
                  kaptan:
                    url: git+file://{git_repo_path}
                    remotes:
                      test_remote: git+file://{git_repo_path}
                '~':
                  .vim:
                    url: git+file://{git_repo_path}
                  .tmux:
                    url: git+file://{git_repo_path}
                """,
        fmt="yaml",
    )
    config2 = ConfigReader._load(
        content="""\
                {
                  "~/study/": {
                    "sphinx": "hg+file://${hg_repo_path}",
                    "docutils": "svn+file://${svn_repo_path}",
                    "linux": "git+file://${git_repo_path}"
                  },
                  "${HOME}/github_projects/": {
                    "kaptan": {
                      "url": "git+file://${git_repo_path}",
                      "remotes": {
                        "test_remote": "git+file://${git_repo_path}"
                      }
                    }
                  }
                }
                """,
        fmt="json",
    )

    assert is_valid_config(config1)
    assert is_valid_config(config2)

    config1_expanded = extract_repos(config1)
    config2_expanded = extract_repos(config2)

    paths = [r["path"].parent for r in config1_expanded]
    assert expand_dir(pathlib.Path("${HOME}/github_projects/")) in paths
    assert expand_dir(pathlib.Path("~/study/")) in paths
    assert expand_dir(pathlib.Path("~")) in paths

    paths = [r["path"].parent for r in config2_expanded]
    assert expand_dir(pathlib.Path("${HOME}/github_projects/")) in paths
    assert expand_dir(pathlib.Path("~/study/")) in paths


def test_find_config_files(tmp_path: pathlib.Path) -> None:
    """Test find_config_files in home directory."""
    pull_config = tmp_path / ".vcspull.yaml"
    pull_config.touch()
    with EnvironmentVarGuard() as env:
        env.set("HOME", str(tmp_path))
        assert pathlib.Path.home() == tmp_path
        expected_in = tmp_path / ".vcspull.yaml"
        results = config.find_home_config_files()

        assert expected_in in results


def test_multiple_config_files_raises_exception(tmp_path: pathlib.Path) -> None:
    """Tests an exception is raised when multiple config files are found."""
    json_conf_file = tmp_path / ".vcspull.json"
    json_conf_file.touch()
    yaml_conf_file = tmp_path / ".vcspull.yaml"
    yaml_conf_file.touch()
    with EnvironmentVarGuard() as env:
        env.set("HOME", str(tmp_path))
        assert pathlib.Path.home() == tmp_path

        with pytest.raises(exc.MultipleConfigError):
            config.find_home_config_files()


def test_home_config_file_may_end_in_yml(tmp_path: pathlib.Path) -> None:
    """A home file has the names that a project file has."""
    (tmp_path / ".vcspull.yml").touch()
    assert config.find_home_config_files(home=tmp_path) == [tmp_path / ".vcspull.yml"]
    assert config.find_home_config_files(["yaml"], home=tmp_path)
    assert not config.find_home_config_files(["json"], home=tmp_path)

    (tmp_path / ".vcspull.yaml").touch()
    names = r"\.vcspull\.yaml and .*\.vcspull\.yml; merge them into one"
    with pytest.raises(exc.MultipleConfigError, match=names):
        config.find_home_config_files(home=tmp_path)


def test_find_home_config_files_filetype_yaml_only(tmp_path: pathlib.Path) -> None:
    """When filetype=['yaml'], only .yaml is returned even if .json exists."""
    (tmp_path / ".vcspull.yaml").touch()
    (tmp_path / ".vcspull.json").touch()
    with EnvironmentVarGuard() as env:
        env.set("HOME", str(tmp_path))
        # Should NOT raise MultipleConfigError because json is filtered out
        results = config.find_home_config_files(filetype=["yaml"])
        assert len(results) == 1
        assert results[0].suffix == ".yaml"


def test_find_home_config_files_filetype_json_only(tmp_path: pathlib.Path) -> None:
    """When filetype=['json'], only .json is returned even if .yaml exists."""
    (tmp_path / ".vcspull.yaml").touch()
    (tmp_path / ".vcspull.json").touch()
    with EnvironmentVarGuard() as env:
        env.set("HOME", str(tmp_path))
        results = config.find_home_config_files(filetype=["json"])
        assert len(results) == 1
        assert results[0].suffix == ".json"


def test_find_home_config_files_both_types_still_raises(
    tmp_path: pathlib.Path,
) -> None:
    """Default filetype still raises MultipleConfigError when both exist."""
    (tmp_path / ".vcspull.yaml").touch()
    (tmp_path / ".vcspull.json").touch()
    with EnvironmentVarGuard() as env:
        env.set("HOME", str(tmp_path))
        with pytest.raises(exc.MultipleConfigError):
            config.find_home_config_files()


def test_find_home_config_files_preserves_symlink_suffix(
    tmp_path: pathlib.Path,
) -> None:
    """Symlinked home configs should keep the logical suffix for format detection."""
    dotfiles_dir = tmp_path / ".dot-config"
    dotfiles_dir.mkdir()
    real_file = dotfiles_dir / "vcspull-config"
    real_file.write_text("~/code/: {}\n", encoding="utf-8")

    symlink = tmp_path / ".vcspull.yaml"
    symlink.symlink_to(real_file)

    with EnvironmentVarGuard() as env:
        env.set("HOME", str(tmp_path))
        results = config.find_home_config_files()

        assert len(results) == 1
        assert results[0] == symlink
        assert results[0].suffix == ".yaml"
        assert results[0].is_symlink()
        assert results[0].resolve() == real_file.resolve()


def test_config_format_from_path_prefers_supported_symlink_target(
    tmp_path: pathlib.Path,
) -> None:
    """Symlink targets with supported suffixes should determine the config format."""
    real_json = tmp_path / "vcspull.json"
    real_json.write_text("{}\n", encoding="utf-8")

    mismatch = tmp_path / ".vcspull.yaml"
    mismatch.symlink_to(real_json)

    assert config_format_from_path(mismatch) == "json"


def test_in_dir(
    config_path: pathlib.Path,
    yaml_config: pathlib.Path,
    json_config: pathlib.Path,
) -> None:
    """Tests in_dir() returns configuration files found in directory."""
    expected = [yaml_config.stem, json_config.stem]
    result = config.in_dir(config_path)

    assert len(expected) == len(result)


def test_find_config_path_string(
    config_path: pathlib.Path,
    yaml_config: pathlib.Path,
    json_config: pathlib.Path,
) -> None:
    """Tests find_config_files() returns configuration files found in directory."""
    config_files = config.find_config_files(path=config_path)

    assert yaml_config in config_files
    assert json_config in config_files


def test_find_config_path_list(
    config_path: pathlib.Path,
    yaml_config: pathlib.Path,
    json_config: pathlib.Path,
) -> None:
    """Tests find_config_files() accepts a list of search paths."""
    config_files = config.find_config_files(path=[config_path])

    assert yaml_config in config_files
    assert json_config in config_files


def test_find_config_files_sorts_a_directory(tmp_path: pathlib.Path) -> None:
    """``load_configs`` lets the last file win, so the order has to be fixed."""
    names = ["c.yaml", "a.yml", "d.json", "b.yaml"]
    for name in names:
        (tmp_path / name).write_text("{}", encoding="utf-8")

    found = config.find_config_files(path=tmp_path)
    assert [file.name for file in found] == sorted(names)


def test_find_config_match_string(
    config_path: pathlib.Path,
    yaml_config: pathlib.Path,
    json_config: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Tests find_config_files() filters files with match param passed."""
    config_files = config.find_config_files(path=config_path, match=yaml_config.stem)
    assert yaml_config in config_files
    assert json_config not in config_files

    config_files = config.find_config_files(path=[config_path], match=json_config.stem)
    assert yaml_config not in config_files
    assert json_config in config_files

    config_files = config.find_config_files(path=[config_path], match="randomstring")
    assert yaml_config not in config_files
    assert json_config not in config_files

    config_files = config.find_config_files(path=[config_path], match="*")
    assert yaml_config in config_files
    assert json_config in config_files

    config_files = config.find_config_files(path=[config_path], match="repos*")
    assert yaml_config in config_files
    assert json_config in config_files

    config_files = config.find_config_files(path=[config_path], match="repos[1-9]*")
    assert len([c for c in config_files if str(yaml_config) in str(c)]) == 1
    assert yaml_config in config_files
    assert json_config in config_files


def test_find_config_match_list(
    config_path: pathlib.Path,
    yaml_config: pathlib.Path,
    json_config: pathlib.Path,
) -> None:
    """Tests find_config_Files() accepts multiple match params."""
    config_files = config.find_config_files(
        path=[config_path],
        match=[yaml_config.stem, json_config.stem],
    )
    assert yaml_config in config_files
    assert json_config in config_files

    config_files = config.find_config_files(
        path=[config_path],
        match=[yaml_config.stem],
    )
    assert yaml_config in config_files
    assert len([c for c in config_files if str(yaml_config) in str(c)]) == 1
    assert json_config not in config_files
    assert len([c for c in config_files if str(json_config) in str(c)]) == 0


def test_find_config_filetype_string(
    config_path: pathlib.Path,
    yaml_config: pathlib.Path,
    json_config: pathlib.Path,
) -> None:
    """Tests find_config_files() filters files by filetype when param passed."""
    config_files = config.find_config_files(
        path=[config_path],
        match=yaml_config.stem,
        filetype="yaml",
    )
    assert yaml_config in config_files
    assert json_config not in config_files

    config_files = config.find_config_files(
        path=[config_path],
        match=yaml_config.stem,
        filetype="json",
    )
    assert yaml_config not in config_files
    assert json_config not in config_files

    config_files = config.find_config_files(
        path=[config_path],
        match="repos*",
        filetype="json",
    )
    assert yaml_config not in config_files
    assert json_config in config_files

    config_files = config.find_config_files(
        path=[config_path],
        match="repos*",
        filetype="*",
    )
    assert yaml_config in config_files
    assert json_config in config_files


def test_find_config_filetype_list(
    config_path: pathlib.Path,
    yaml_config: pathlib.Path,
    json_config: pathlib.Path,
) -> None:
    """Test find_config_files() accepts a list of file types, including wildcards."""
    config_files = config.find_config_files(
        path=[config_path],
        match=["repos*"],
        filetype=["*"],
    )
    assert yaml_config in config_files
    assert json_config in config_files

    config_files = config.find_config_files(
        path=[config_path],
        match=["repos*"],
        filetype=["json", "yaml"],
    )
    assert yaml_config in config_files
    assert json_config in config_files

    config_files = config.find_config_files(
        path=[config_path],
        filetype=["json", "yaml"],
    )
    assert yaml_config in config_files
    assert json_config in config_files


def test_find_config_include_home_config_files(
    tmp_path: pathlib.Path,
    config_path: pathlib.Path,
    yaml_config: pathlib.Path,
    json_config: pathlib.Path,
) -> None:
    """Tests find_config_files() includes vcspull user configuration files."""
    with EnvironmentVarGuard() as env:
        env.set("HOME", str(tmp_path))
        config_files = config.find_config_files(
            path=[config_path],
            match="*",
            include_home=True,
        )
        assert yaml_config in config_files
        assert json_config in config_files

        config_file3 = tmp_path / ".vcspull.json"
        config_file3.touch()
        results = config.find_config_files(
            path=[config_path],
            match="*",
            include_home=True,
        )
        assert results[-1] == config_file3, "load_configs() lets the last file win"
        assert yaml_config in results
        assert json_config in results


def test_merge_nested_dict(tmp_path: pathlib.Path, config_path: pathlib.Path) -> None:
    """Tests configuration merges repositories on the same path."""
    config1 = write_config(
        config_path=config_path / "repoduplicate1.yaml",
        content=textwrap.dedent(
            """\
/path/to/test/:
  subRepoDiffVCS:
    url: svn+file:///path/to/svnrepo
  subRepoSameVCS: git+file://path/to/gitrepo
  vcsOn1: svn+file:///path/to/another/svn
            """,
        ),
    )
    config2 = write_config(
        config_path=config_path / "repoduplicate2.yaml",
        content=textwrap.dedent(
            """\
/path/to/test/:
  subRepoDiffVCS:
    url: git+file:///path/to/diffrepo
  subRepoSameVCS: git+file:///path/to/gitrepo
  vcsOn2: svn+file:///path/to/another/svn
            """,
        ),
    )

    # A repeated destination resolves to the nearest file's whole entry, and
    # distinct destinations union.
    config_files = sorted(
        config.find_config_files(path=config_path, match="repoduplicate[1-2]"),
    )
    assert config1 in config_files
    assert config2 in config_files

    repos = config.load_configs(config_files)
    by_name = {repo["name"]: repo for repo in repos}
    assert set(by_name) == {"subRepoDiffVCS", "subRepoSameVCS", "vcsOn1", "vcsOn2"}
    assert by_name["subRepoDiffVCS"]["url"] == "git+file:///path/to/diffrepo"
