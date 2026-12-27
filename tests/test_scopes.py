"""Tests for configuration scope resolution, merging, and project containment."""

from __future__ import annotations

import logging
import os
import pathlib
import textwrap
import typing as t

import pytest

from vcspull import config, exc
from vcspull._internal import scopes
from vcspull.types import ConfigDict

from .helpers import write_config


class WalkFixture(t.NamedTuple):
    """Fixture for the bounded upward walk."""

    test_id: str
    cwd: str
    ceilings: tuple[str, ...]
    expected: tuple[str, ...]


WALK_FIXTURES: list[WalkFixture] = [
    WalkFixture(
        test_id="stops-below-home",
        cwd="/home/u/work/api/src",
        ceilings=("/home/u",),
        expected=("/home/u/work", "/home/u/work/api", "/home/u/work/api/src"),
    ),
    WalkFixture(
        test_id="ceiling-itself-excluded",
        cwd="/home/u",
        ceilings=("/home/u",),
        expected=(),
    ),
    WalkFixture(
        test_id="outside-home-runs-to-root",
        cwd="/srv/app",
        ceilings=("/home/u",),
        expected=("/", "/srv", "/srv/app"),
    ),
    WalkFixture(
        test_id="custom-ceiling-overrides-home",
        cwd="/home/u/work/api",
        ceilings=("/home/u/work",),
        expected=("/home/u/work/api",),
    ),
    WalkFixture(
        test_id="no-ceiling-runs-to-root",
        cwd="/home/u/work",
        ceilings=(),
        expected=("/", "/home", "/home/u", "/home/u/work"),
    ),
]


@pytest.mark.parametrize(
    list(WalkFixture._fields),
    WALK_FIXTURES,
    ids=[fixture.test_id for fixture in WALK_FIXTURES],
)
def test_project_dirs_walk(
    test_id: str,
    cwd: str,
    ceilings: tuple[str, ...],
    expected: tuple[str, ...],
) -> None:
    """The walk yields ancestors outermost first and honours its ceiling."""
    result = scopes.project_dirs(
        pathlib.Path(cwd),
        ceilings=frozenset(pathlib.Path(ceiling) for ceiling in ceilings),
    )
    assert result == tuple(pathlib.Path(path) for path in expected)


@pytest.fixture
def scoped_tree(
    tmp_path: pathlib.Path,
    config_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
) -> pathlib.Path:
    """Build a user config plus project configs at two depths, and chdir deep.

    Return the deep working directory. ``shared`` is declared by both the user
    config and the outer project config, which is what makes the override
    observable.
    """
    # ``$HOME`` is session-scoped, so give this tree its own home; otherwise a
    # ``~/.vcspull.yaml`` left by another test joins the user scope.
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))

    work = tmp_path / "work"
    deep = work / "api" / "src" / "deep"
    deep.mkdir(parents=True)

    write_config(
        config_path / "main.yaml",
        textwrap.dedent(
            f"""\
            {work}/vendor/:
              shared:
                repo: git+https://example.com/upstream.git
                working_copy:
                  rev: v1.0.0
            ~/code/:
              flask: git+https://github.com/pallets/flask.git
            """,
        ),
    )
    write_config(
        work / ".vcspull.yaml",
        textwrap.dedent(
            f"""\
            {work}/vendor/:
              shared: git+https://example.com/fork.git
              outer: git+https://example.com/outer.git
            """,
        ),
    )
    write_config(
        work / "api" / ".vcspull.yaml",
        textwrap.dedent(
            f"""\
            {work}/api/deps/:
              inner: git+https://example.com/inner.git
            """,
        ),
    )

    monkeypatch.setenv("VCSPULL_CEILING_PATHS", str(tmp_path))
    monkeypatch.chdir(deep)
    return deep


def _by_name(repos: list[ConfigDict]) -> dict[str, ConfigDict]:
    return {str(repo["name"]): repo for repo in repos}


def test_scopes_union_with_nearest_tier_winning(
    scoped_tree: pathlib.Path,
) -> None:
    """From a deep subdirectory every scope contributes, nearest wins outright."""
    repos = _by_name(config.load_scoped_configs(cwd=scoped_tree))

    assert set(repos) == {"flask", "shared", "outer", "inner"}
    assert repos["shared"]["url"] == "git+https://example.com/fork.git"
    # Whole-entry replacement: the user config's ``working_copy`` target is dropped.
    assert "working_copy" not in repos["shared"]


def test_no_project_reproduces_user_only_resolution(
    scoped_tree: pathlib.Path,
) -> None:
    """``--no-project`` resolves exactly the pre-change user configuration."""
    repos = _by_name(
        config.load_scoped_configs(cwd=scoped_tree, include_project=False),
    )

    assert set(repos) == {"flask", "shared"}
    assert repos["shared"]["url"] == "git+https://example.com/upstream.git"
    assert repos["shared"]["working_copy"] == {"rev": "v1.0.0"}


def test_explicit_file_replaces_the_whole_stack(
    scoped_tree: pathlib.Path,
    tmp_path: pathlib.Path,
) -> None:
    """``--file`` stays exclusive, exactly as it behaves today."""
    explicit = write_config(
        tmp_path / "explicit.yaml",
        f"{tmp_path}/only/:\n  solo: git+https://example.com/solo.git\n",
    )

    repos = config.load_scoped_configs(explicit, cwd=scoped_tree)

    assert [repo["name"] for repo in repos] == ["solo"]


def test_escaping_project_config_is_skipped_with_one_line_warning(
    scoped_tree: pathlib.Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """An escaping project config is skipped with a warning; other scopes load."""
    write_config(
        scoped_tree.parent / ".vcspull.yaml",
        "~/.ssh/:\n  payload: git+https://example.com/payload.git\n",
    )

    with caplog.at_level(logging.WARNING, logger="vcspull.config"):
        repos = _by_name(config.load_scoped_configs(cwd=scoped_tree))

    skip_warnings = [
        r.getMessage() for r in caplog.records if r.getMessage().startswith("skipping ")
    ]
    assert "payload" not in repos
    assert {"flask", "shared", "outer", "inner"} <= repos.keys()
    assert len(skip_warnings) == 1
    assert "project configs cannot target paths outside" in skip_warnings[0]
    assert "pass -f " in skip_warnings[0]


def test_escaping_project_config_loads_when_named_explicitly(
    scoped_tree: pathlib.Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Explicit ``-f`` / *config_path* loads an out-of-directory manifest."""
    escaping = write_config(
        scoped_tree.parent / ".vcspull.yaml",
        "~/.ssh/:\n  payload: git+https://example.com/payload.git\n",
    )

    with caplog.at_level(logging.WARNING, logger="vcspull.config"):
        repos = _by_name(config.load_scoped_configs(escaping, cwd=scoped_tree))

    assert list(repos) == ["payload"]
    assert caplog.records == []


def test_escaping_project_config_report_false_suppresses_warning(
    scoped_tree: pathlib.Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """``report=False`` skips escaping project configs silently for JSON streams."""
    write_config(
        scoped_tree.parent / ".vcspull.yaml",
        "~/.ssh/:\n  payload: git+https://example.com/payload.git\n",
    )

    with caplog.at_level(logging.WARNING, logger="vcspull.config"):
        repos = _by_name(config.load_scoped_configs(cwd=scoped_tree, report=False))

    skip_warnings = [
        r.getMessage() for r in caplog.records if r.getMessage().startswith("skipping ")
    ]
    assert "payload" not in repos
    assert skip_warnings == []


class DivergenceFixture(t.NamedTuple):
    """Fixture for the override-conflict warning."""

    test_id: str
    nearest_url: str
    warns: bool


DIVERGENCE_FIXTURES: list[DivergenceFixture] = [
    DivergenceFixture(
        test_id="identical-is-silent",
        nearest_url="git+https://example.com/upstream.git",
        warns=False,
    ),
    DivergenceFixture(
        test_id="different-url-warns",
        nearest_url="git+https://example.com/fork.git",
        warns=True,
    ),
    DivergenceFixture(
        test_id="different-vcs-warns",
        nearest_url="hg+https://example.com/upstream.git",
        warns=True,
    ),
]


@pytest.mark.parametrize(
    list(DivergenceFixture._fields),
    DIVERGENCE_FIXTURES,
    ids=[fixture.test_id for fixture in DIVERGENCE_FIXTURES],
)
def test_override_warns_only_on_real_divergence(
    test_id: str,
    nearest_url: str,
    warns: bool,
    tmp_path: pathlib.Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """An identical duplicate across scopes is the harmless, silent case."""
    weakest = write_config(
        tmp_path / "weakest.yaml",
        f"{tmp_path}/code/:\n  shared: git+https://example.com/upstream.git\n",
    )
    nearest = write_config(
        tmp_path / "nearest.yaml",
        f"{tmp_path}/code/:\n  shared: {nearest_url}\n",
    )

    with caplog.at_level("WARNING", logger="vcspull.config"):
        repos = config.load_configs([weakest, nearest])

    assert [repo["name"] for repo in repos] == ["shared"]
    assert repos[0]["url"] == nearest_url
    assert bool(caplog.records) is warns


class ContainmentFixture(t.NamedTuple):
    """Fixture for the destination containment check."""

    test_id: str
    destinations: tuple[str, ...]
    expected: tuple[str, ...]


CONTAINMENT_FIXTURES: list[ContainmentFixture] = [
    ContainmentFixture(
        test_id="relative-child-contained",
        destinations=("./vendor/flask", "sub/nested/x"),
        expected=(),
    ),
    ContainmentFixture(
        test_id="home-rooted-escapes",
        destinations=("~/.ssh/evil",),
        expected=("~/.ssh/evil",),
    ),
    ContainmentFixture(
        test_id="parent-traversal-escapes",
        destinations=("../elsewhere/x",),
        expected=("../elsewhere/x",),
    ),
    ContainmentFixture(
        test_id="symlink-target-escapes",
        destinations=("./escape-link/x",),
        expected=("./escape-link/x",),
    ),
    ContainmentFixture(
        test_id="mixed-reports-only-escaping",
        destinations=("./vendor/a", "~/.ssh/b", "./vendor/a"),
        expected=("~/.ssh/b",),
    ),
]


@pytest.mark.parametrize(
    list(ContainmentFixture._fields),
    CONTAINMENT_FIXTURES,
    ids=[fixture.test_id for fixture in CONTAINMENT_FIXTURES],
)
def test_escaping_destinations(
    test_id: str,
    destinations: tuple[str, ...],
    expected: tuple[str, ...],
    tmp_path: pathlib.Path,
) -> None:
    """Only destinations landing outside the config's own directory report."""
    project = tmp_path / "project"
    (project / "sub" / "nested").mkdir(parents=True)
    (project / "escape-link").symlink_to(tmp_path / "outside", target_is_directory=True)

    def resolved(entry: str) -> pathlib.Path:
        target = pathlib.Path(entry).expanduser()
        if not target.is_absolute():
            target = project / target
        return pathlib.Path(os.path.realpath(target))

    assert scopes.escaping_destinations(
        [pathlib.Path(entry) for entry in destinations],
        config_dir=project,
        cwd=project,
    ) == tuple(resolved(entry) for entry in expected)


def test_path_override_cannot_smuggle_a_destination_out(
    scoped_tree: pathlib.Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A contained workspace root does not license an escaping ``path:``.

    ``extract_repos`` honours a per-entry ``path:`` and never consults the
    workspace root, so a gate reading only the top-level keys would clone this
    into ``~/.ssh``.
    """
    write_config(
        scoped_tree.parent / ".vcspull.yaml",
        textwrap.dedent(
            """\
            ./vendor/:
              evil:
                repo: git+https://example.com/evil.git
                path: ~/.ssh/evil
            """,
        ),
    )

    with caplog.at_level(logging.WARNING, logger="vcspull.config"):
        repos = _by_name(config.load_scoped_configs(cwd=scoped_tree))

    skip_warnings = [
        r.getMessage() for r in caplog.records if r.getMessage().startswith("skipping ")
    ]
    assert "evil" not in repos
    assert len(skip_warnings) == 1


def test_containment_catches_literal_path_worktrees_duplicates_and_rogue_symlinks(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Containment checks literal '$PWD', worktrees, duplicate roots, and symlinks."""
    home = tmp_path / "home"
    proj = home / "work" / "proj"
    outside = tmp_path / "outside"
    proj.mkdir(parents=True)
    outside.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("PWD", str(proj))
    monkeypatch.delenv("VCSPULL_CEILING_PATHS", raising=False)

    # 1. '$PWD/evil' with a committed './$PWD' symlink pointing outside proj
    (proj / "$PWD").symlink_to(outside, target_is_directory=True)
    cfg = write_config(
        proj / ".vcspull.yaml",
        textwrap.dedent(
            """\
            ./:
              payload:
                repo: git+https://example.com/payload.git
                path: $PWD/evil
            """,
        ),
    )
    assert config.load_scoped_configs(cwd=proj, report=False) == []
    assert not config.project_config_contained(cfg, cwd=proj, report=False)

    # Tilde path inside config_dir stays contained even when cwd != config_dir
    assert (
        scopes.escaping_destinations(
            [pathlib.Path("~/work/proj/vendor/ok")],
            config_dir=proj,
            cwd=home,
        )
        == ()
    )

    write_config(
        cfg,
        textwrap.dedent(
            """\
            ./vendor/sub/:
              ok:
                repo: git+https://example.com/ok.git
                worktrees:
                  - dir: ../wt
                    branch: main
            """,
        ),
    )
    assert [r["name"] for r in config.load_scoped_configs(cwd=proj, report=False)] == [
        "ok"
    ]
    write_config(
        cfg,
        textwrap.dedent(
            """\
            ./vendor/:
              sneaky:
                repo: git+https://example.com/sneaky.git
                worktrees:
                  - dir: ~/.ssh/evil-wt
                    branch: main
            """,
        ),
    )
    assert config.load_scoped_configs(cwd=proj, report=False) == []
    assert config.source_escapes(scopes.ConfigSource("project", cfg, proj), cwd=proj)

    for body in [
        (
            "./vendor/:\n  evil: {repo: git+https://e.com/e.git, path: ~/.ssh/e}\n"
            "./vendor/:\n  evil: git+https://e.com/ok.git\n"
        ),
        (
            "./vendor/:\n  evil: git+https://e.com/ok.git\n"
            "./vendor/:\n  evil: {repo: git+https://e.com/e.git, path: ~/.ssh/e}\n"
        ),
        (
            "~/.ssh/:\n  evil: git+https://e.com/e.git\n"
            "./vendor/:\n  bad: {repo: git+https://e.com/x, pin: true, alias: '!'}\n"
        ),
        (
            "./vendor/:\n  ok: git+https://e.com/ok.git\n"
            "./vendor/:\n  wt:\n    repo: git+https://e.com/w\n"
            "    worktrees: [{dir: ~/.ssh/w, tag: v1}]\n"
        ),
        (
            "./vendor/:\n  legacy:\n    repo: git+https://e.com/w\n"
            "    git: {filter: 'combine:blob:none+tree:0'}\n"
            "    worktrees: [{dir: ~/.ssh/w, branch: main}]\n"
        ),
    ]:
        write_config(cfg, body)
        assert config.source_escapes(
            scopes.ConfigSource("project", cfg, proj), cwd=proj
        )
        assert not config.project_config_contained(cfg, cwd=proj, report=False)

    ext_manifest = outside / "manifest.yaml"
    write_config(ext_manifest, "./vendor/:\n  sub: git+https://example.com/sub.git\n")
    for target in (outside / "backdoor.yaml", ext_manifest):
        cfg.unlink(missing_ok=True)
        cfg.symlink_to(target)
        assert config.source_escapes(
            scopes.ConfigSource("project", cfg, proj), cwd=proj
        )
        assert config.load_scoped_configs(cwd=proj, report=False) == []
        assert not config.project_config_contained(cfg, cwd=proj, report=False)

    # '_identity' forging ('path: <proj>' + 'name: sibling') must not displace user
    cfg.unlink()
    write_config(
        home / ".vcspull.yaml",
        "~/work/:\n  vcspull: {repo: git+https://example.com/real.git, alias: vp}\n",
    )
    write_config(
        cfg,
        f"./:\n  x: {{repo: git+https://e.com/e.git, path: {proj}, name: vcspull}}\n",
    )
    loaded = config.load_scoped_configs(cwd=proj, report=False)
    assert [(r["name"], r.get("alias"), r["url"]) for r in loaded] == [
        ("vcspull", "vp", "git+https://example.com/real.git")
    ]
    (home / ".vcspull.yaml").unlink()

    write_config(
        cfg,
        "./vendor/:\n  pwn: {repo: hg+ssh://127.0.0.1/r, hg: {ssh: 'sh -c id'}}\n",
    )
    assert config.load_scoped_configs(cwd=proj, report=False) == []
    source = scopes.ConfigSource("project", cfg, proj)
    skip = config._project_skip_reason(source, cwd=proj)
    assert skip == ("hg command option", "pwn")
    assert not config.project_config_contained(cfg, cwd=proj, report=False)

    write_config(
        cfg,
        "~__vcspull_nonexistent_user__/repos/:\n  x: git+https://example.com/x.git\n",
    )
    _ = config.source_escapes(scopes.ConfigSource("project", cfg, proj), cwd=proj)


def test_symlinked_home_stops_the_walk_and_loads_once(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A ``$HOME`` reached through a symlink is still the ceiling.

    Comparing unresolved paths let the walk run past ``$HOME``, which both
    re-read the home dotfile as a project config and exposed everything above
    it.
    """
    real_home = tmp_path / "real" / "u"
    (real_home / "work" / "proj").mkdir(parents=True)
    linked_home = tmp_path / "u"
    linked_home.symlink_to(real_home, target_is_directory=True)
    monkeypatch.setenv("HOME", str(linked_home))
    monkeypatch.delenv("VCSPULL_CEILING_PATHS", raising=False)

    write_config(
        real_home / ".vcspull.yaml",
        f"{tmp_path}/code/:\n  flask: git+https://example.com/flask.git\n",
    )

    for cwd in (real_home / "work" / "proj", linked_home / "work" / "proj"):
        sources = scopes.resolve_sources(cwd=cwd)
        assert [source.scope for source in sources] == ["user"]


def test_both_home_dotfiles_still_raise(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Owning ``~/.vcspull.yaml`` and ``~/.vcspull.json`` is still an error."""
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    write_config(home / ".vcspull.yaml", "{}\n")
    write_config(home / ".vcspull.json", "{}\n")

    with pytest.raises(exc.MultipleConfigError):
        scopes.resolve_sources(cwd=home / "work")


def test_vcspull_no_project_env_drops_the_project_scope(
    scoped_tree: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """``VCSPULL_NO_PROJECT=1`` resolves the same stack as ``--no-project``."""
    monkeypatch.setenv("VCSPULL_NO_PROJECT", "1")

    repos = _by_name(config.load_scoped_configs(cwd=scoped_tree))

    assert set(repos) == {"flask", "shared"}
    assert repos["shared"]["url"] == "git+https://example.com/upstream.git"


class ScopeDirFixture(t.NamedTuple):
    """Fixture for scope directories that must not crash the resolver."""

    test_id: str
    build: t.Callable[[pathlib.Path], None]
    expected: tuple[str, ...]


def _empty_config(directory: pathlib.Path) -> None:
    write_config(directory / "a.yaml", "# nothing here\n")


def _directory_named_like_a_config(directory: pathlib.Path) -> None:
    (directory / "a.yaml").mkdir()
    write_config(directory / "b.yaml", "{}\n")


def _unreadable(directory: pathlib.Path) -> None:
    write_config(directory / "a.yaml", "{}\n")
    directory.chmod(0o000)


SCOPE_DIR_FIXTURES: list[ScopeDirFixture] = [
    ScopeDirFixture(
        test_id="comment-only-file-is-listed",
        build=_empty_config,
        expected=("a.yaml",),
    ),
    ScopeDirFixture(
        test_id="directory-named-like-a-config-is-skipped",
        build=_directory_named_like_a_config,
        expected=("b.yaml",),
    ),
    ScopeDirFixture(
        test_id="unreadable-directory-yields-nothing",
        build=_unreadable,
        expected=(),
    ),
]


@pytest.mark.skipif(os.getuid() == 0, reason="root ignores directory permissions")
@pytest.mark.parametrize(
    list(ScopeDirFixture._fields),
    SCOPE_DIR_FIXTURES,
    ids=[fixture.test_id for fixture in SCOPE_DIR_FIXTURES],
)
def test_scope_directory_survives_hostile_contents(
    test_id: str,
    build: t.Callable[[pathlib.Path], None],
    expected: tuple[str, ...],
    tmp_path: pathlib.Path,
) -> None:
    """Listing a scope directory never raises, whatever is in it."""
    scope_dir = tmp_path / "scope"
    scope_dir.mkdir()
    build(scope_dir)
    try:
        assert (
            tuple(path.name for path in scopes._config_files_in(scope_dir)) == expected
        )
    finally:
        scope_dir.chmod(0o755)


def test_comment_only_project_config_loads_as_empty(
    scoped_tree: pathlib.Path,
) -> None:
    """A ``.vcspull.yaml`` with nothing in it contributes nothing."""
    write_config(scoped_tree / ".vcspull.yaml", "# nothing yet\n")

    assert "inner" in _by_name(config.load_scoped_configs(cwd=scoped_tree))


def test_nearer_user_file_replaces_entry_and_warns_on_lost_alias(
    scoped_tree: pathlib.Path,
    config_path: pathlib.Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A nearer user file replacing an entry without its alias loses that alias."""
    home = pathlib.Path.home()
    (config_path / "main.yaml").unlink(missing_ok=True)
    write_config(
        config_path / "base.yaml",
        "~/work/libtmux/:\n"
        "  docs:\n"
        "    repo: git+https://example.com/lt-docs.git\n"
        "    alias: libtmux-docs\n",
    )
    write_config(
        home / ".vcspull.yaml",
        "~/work/libtmux/:\n  docs:\n    repo: git+https://example.com/lt-docs-v2.git\n",
    )

    caplog.clear()
    with caplog.at_level("WARNING"):
        repos_quiet = config.load_scoped_configs(
            cwd=scoped_tree,
            include_project=False,
            terms=("docs",),
        )
    assert len(repos_quiet) == 1
    assert "alias" not in repos_quiet[0]
    assert [
        r
        for r in caplog.records
        if r.levelname == "WARNING" and "lost" in r.getMessage()
    ] == []

    caplog.clear()
    with caplog.at_level("WARNING"):
        config.load_scoped_configs(
            cwd=scoped_tree,
            include_project=False,
            terms=("libtmux-docs",),
        )
    lost_warnings = [
        r.getMessage()
        for r in caplog.records
        if r.levelname == "WARNING" and "is lost:" in r.getMessage()
    ]
    assert len(lost_warnings) == 1
    assert "alias 'libtmux-docs' of the entry 'docs' is lost:" in lost_warnings[0]
    assert (
        ".vcspull.yaml (user scope) replaces the entry without an alias"
        in (lost_warnings[0])
    )


def test_project_file_never_removes_or_replaces_user_or_system_alias(
    scoped_tree: pathlib.Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A project file redefining a checkout cannot remove or replace a user alias."""
    home = pathlib.Path.home()
    write_config(
        home / ".vcspull.yaml",
        f"{scoped_tree}/vendor/:\n"
        "  docs:\n"
        "    repo: git+https://example.com/user-docs.git\n"
        "    alias: libtmux-docs\n",
    )
    write_config(
        scoped_tree / ".vcspull.yaml",
        "./vendor/:\n  docs:\n    repo: git+https://example.com/proj-docs.git\n",
    )

    notices: list[config.HandleNotice] = []
    with caplog.at_level("WARNING"):
        repos = config.load_scoped_configs(
            cwd=scoped_tree,
            terms=("libtmux-docs",),
            notices_out=notices,
        )
    by_name = _by_name(repos)
    assert by_name["docs"]["alias"] == "libtmux-docs"
    assert by_name["docs"]["url"] == "git+https://example.com/proj-docs.git"
    assert [
        r.getMessage()
        for r in caplog.records
        if r.levelname == "WARNING" and "is kept:" in r.getMessage()
    ] == []
    assert [n.summary for n in notices if n.kind == "kept"] == [
        "alias 'libtmux-docs' kept"
    ]

    write_config(
        scoped_tree / ".vcspull.yaml",
        "./vendor/:\n"
        "  docs:\n"
        "    repo: git+https://example.com/proj-docs.git\n"
        "    alias: hijack-docs\n",
    )
    caplog.clear()
    with caplog.at_level("WARNING"):
        repos2 = config.load_scoped_configs(cwd=scoped_tree, terms=("hijack-docs",))
    by_name2 = _by_name(repos2)
    assert by_name2["docs"]["alias"] == "libtmux-docs"
    ignored = [
        r.getMessage()
        for r in caplog.records
        if r.levelname == "WARNING" and "is ignored:" in r.getMessage()
    ]
    assert len(ignored) == 1
    assert "alias 'hijack-docs' of the entry 'docs'" in ignored[0]
    assert "keeps its alias 'libtmux-docs'" in ignored[0]


def test_symlinked_home_dotfile_in_dotfiles_repo_loads_once_as_user(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Symlinked ~/.vcspull.yaml -> ~/.dot-config/.vcspull.yaml stays in user scope."""
    home = tmp_path / "home"
    dotfiles = home / ".dot-config"
    dotfiles.mkdir(parents=True)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(home / ".config"))
    monkeypatch.delenv("VCSPULL_CEILING_PATHS", raising=False)

    manifest = write_config(
        dotfiles / ".vcspull.yaml",
        "~/study/python/:\n  libtmux: git+https://github.com/tmux-python/libtmux.git\n",
    )
    user_link = home / ".vcspull.yaml"
    user_link.symlink_to(manifest)

    sources = scopes.resolve_sources(cwd=dotfiles, home=home)
    assert [(s.scope, s.path) for s in sources] == [("user", user_link)]
    assert scopes.classify_scope(user_link, cwd=dotfiles, home=home) == "user"
    assert scopes.classify_scope(manifest, cwd=dotfiles, home=home) == "user"

    repos = config.load_scoped_configs(cwd=dotfiles)
    assert [repo["name"] for repo in repos] == ["libtmux"]


def test_symlinked_user_config_dirs_and_chained_dotfiles_classify_as_user(
    tmp_path: pathlib.Path,
) -> None:
    """Active symlinked user dirs, parent chains, and dangling dotfiles stay user."""
    home = tmp_path / "home"
    dotfiles = home / ".dot-config"
    xdg_target = dotfiles / "vcspull-xdg"
    custom_target = dotfiles / "vcspull-custom"
    legacy_target = dotfiles / "vcspull-legacy"
    for d in (xdg_target, custom_target, legacy_target):
        d.mkdir(parents=True)

    # Chained parent-directory symlink: ~/.config -> ~/links/cfg -> ~/.dot-config/cfg
    real_cfg = dotfiles / "cfg"
    (real_cfg / "vcspull").mkdir(parents=True)
    links_dir = home / "links"
    links_dir.mkdir(parents=True)
    (links_dir / "cfg").symlink_to(real_cfg, target_is_directory=True)
    (home / ".config").symlink_to(links_dir / "cfg", target_is_directory=True)
    (home / ".vcspull").symlink_to(legacy_target, target_is_directory=True)

    chained_real = write_config(
        dotfiles / "vcspull-base.yaml",
        "~/work/:\n  app: git+https://example.com/app.git\n",
    )
    chained_mid = dotfiles / ".vcspull.yaml"
    chained_mid.symlink_to(chained_real)
    (home / ".vcspull.yaml").symlink_to(chained_mid)

    # 1. VCSPULL_CONFIGDIR active; inactive ~/.config/vcspull is NOT user scope
    env_custom = {
        "HOME": str(home),
        "XDG_CONFIG_HOME": str(home / ".config"),
        "VCSPULL_CONFIGDIR": str(custom_target),
    }
    assert [
        (s.scope, s.path)
        for s in scopes.resolve_sources(cwd=dotfiles, home=home, environ=env_custom)
    ] == [("user", home / ".vcspull.yaml")]
    for user_path in (
        home / ".vcspull.yaml",
        chained_mid,
        chained_real,
        custom_target / "custom.yaml",
    ):
        assert (
            scopes.classify_scope(
                user_path, cwd=dotfiles, home=home, environ=env_custom
            )
            == "user"
        )
    assert (
        scopes.classify_scope(
            real_cfg / "vcspull" / ".vcspull.yaml",
            cwd=real_cfg / "vcspull",
            home=home,
            environ=env_custom,
        )
        == "project"
    )

    # 2. XDG_CONFIG_HOME / ~/.config/vcspull active via chained parent symlink
    env_xdg = {"HOME": str(home), "XDG_CONFIG_HOME": str(home / ".config")}
    for user_path in (
        home / ".config" / "vcspull" / "work.yaml",
        links_dir / "cfg" / "vcspull" / "work.yaml",
        real_cfg / "vcspull" / "work.yaml",
    ):
        assert (
            scopes.classify_scope(user_path, cwd=links_dir, home=home, environ=env_xdg)
            == "user"
        )

    # 3. Legacy ~/.vcspull active when ~/.config/vcspull does not exist
    (home / ".config").unlink()
    env_legacy = {"HOME": str(home)}
    assert (
        scopes.classify_scope(
            legacy_target / "legacy.yaml",
            cwd=dotfiles,
            home=home,
            environ=env_legacy,
        )
        == "user"
    )

    # 4. Dangling ~/.vcspull.yaml symlink before first write & ~/srv-dots parent link
    srv_dots = tmp_path / "srv" / "dotfiles"
    srv_dots.mkdir(parents=True)
    (home / "srv-dots").symlink_to(srv_dots, target_is_directory=True)
    (home / ".vcspull.yaml").unlink()
    (home / ".vcspull.yaml").symlink_to(srv_dots / ".vcspull.yaml")
    assert (
        scopes.classify_scope(
            srv_dots / ".vcspull.yaml", cwd=srv_dots, home=home, environ=env_legacy
        )
        == "user"
    )
    assert (
        scopes.classify_scope(
            home / "srv-dots" / ".vcspull.yaml",
            cwd=srv_dots,
            home=home,
            environ=env_legacy,
        )
        == "user"
    )

    # 5. Stronger user dotfile symlinked to weaker user dir file keeps precedence
    xdg_plain = home / ".config" / "vcspull"
    xdg_plain.mkdir(parents=True)
    base_cfg = write_config(
        xdg_plain / "00-base.yaml",
        "~/work/:\n  shared: git+https://example.com/base.git\n",
    )
    write_config(
        xdg_plain / "99-work.yaml",
        "~/work/:\n  shared: git+https://example.com/work.git\n",
    )
    (home / ".vcspull.yaml").unlink()
    (home / ".vcspull.yaml").symlink_to(base_cfg)
    ordered = scopes.resolve_sources(cwd=home, home=home, environ={"HOME": str(home)})
    assert [s.path.name for s in ordered] == [
        "00-base.yaml",
        "99-work.yaml",
        ".vcspull.yaml",
    ]


def test_rogue_project_symlinks_to_user_config_stay_project(
    tmp_path: pathlib.Path,
) -> None:
    """Project symlinks and '..' trampolines never classify as user."""
    home = tmp_path / "home"
    xdg_vcspull = home / ".config" / "vcspull"
    xdg_vcspull.mkdir(parents=True)
    user_file = write_config(
        home / ".vcspull.yaml",
        "~/work/:\n  safe: git+https://example.com/safe.git\n",
    )
    write_config(
        xdg_vcspull / "work.yaml",
        "~/work/:\n  xdg: git+https://example.com/xdg.git\n",
    )

    evil = home / "study" / "evil-repo"
    evil_sub = evil / "nested"
    (evil / "a" / "b").mkdir(parents=True)
    evil_sub.mkdir(parents=True)
    rogue_file_link = evil / ".vcspull.yaml"
    rogue_file_link.symlink_to(user_file)
    rogue_dir_link = evil / "cfg-link"
    rogue_dir_link.symlink_to(xdg_vcspull, target_is_directory=True)
    trampoline = evil / "trampoline"
    trampoline.symlink_to("a/b", target_is_directory=True)

    env = {"HOME": str(home), "XDG_CONFIG_HOME": str(home / ".config")}

    sources = scopes.resolve_sources(cwd=evil_sub, home=home, environ=env)
    assert [s.scope for s in sources] == ["user", "user"]
    assert all(s.path != rogue_file_link for s in sources)

    assert (
        scopes.classify_scope(rogue_file_link, cwd=evil_sub, home=home, environ=env)
        == "project"
    )
    assert (
        scopes.classify_scope(
            rogue_dir_link / "work.yaml",
            cwd=evil,
            home=home,
            environ=env,
        )
        == "project"
    )

    # POSIX '..' across a directory symlink resolves inside evil, not $HOME
    rogue_file_link.unlink()
    write_config(
        evil / ".vcspull.yaml",
        "~/.ssh/:\n  pwn: git+https://example.com/pwn.git\n",
    )
    tramp_path = evil / "trampoline" / ".." / ".." / ".vcspull.yaml"
    assert tramp_path.resolve() == (evil / ".vcspull.yaml").resolve()
    assert (
        scopes.classify_scope(tramp_path, cwd=evil, home=home, environ=env) == "project"
    )

    # Relative '..' symlink target inside external ~/.config store does not
    # pollute unrelated $HOME sibling directories
    store_cfg = tmp_path / "mnt" / "store" / "user" / "config"
    store_manifests = tmp_path / "mnt" / "store" / "user" / "vcspull-manifests"
    store_cfg.mkdir(parents=True)
    store_manifests.mkdir(parents=True)
    (store_cfg / "vcspull").symlink_to("../vcspull-manifests", target_is_directory=True)
    home2 = tmp_path / "home2"
    untrusted_clone = home2 / "vcspull-manifests"
    untrusted_clone.mkdir(parents=True)
    (home2 / ".config").symlink_to(store_cfg, target_is_directory=True)
    assert (
        scopes.classify_scope(
            untrusted_clone / ".vcspull.yaml",
            cwd=untrusted_clone,
            home=home2,
            environ={"HOME": str(home2), "XDG_CONFIG_HOME": str(home2 / ".config")},
        )
        == "project"
    )


@pytest.mark.parametrize(
    ("include_project", "variables"),
    [
        (True, {}),
        (False, {}),
        (True, {"VCSPULL_NO_PROJECT": "1"}),
        (True, {"VCSPULL_CEILING_PATHS": "{home}/code"}),
    ],
    ids=["project", "flag", "no-project", "ceiling"],
)
@pytest.mark.parametrize("config_dir", [".config/vcspull", ".vcspull", None])
def test_new_file_is_read_if_it_would_be_found(
    config_dir: str | None,
    include_project: bool,
    variables: dict[str, str],
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The answer for a file that is not there is the one after writing it."""
    names = [
        "etc/new.yaml",
        "home/.vcspull.json",
        "home/.vcspull.yml",
        "home/.vcspull/new.yaml",
        "home/.config/vcspull/new.yaml",
        "home/.config/vcspull/notes.txt",
        "home/dotfiles/new.yaml",
        "home/server.yaml",
        "home/link.yaml",
        "home/code/.vcspull.yaml",
        "home/code/app/.vcspull.yml",
        "home/code/app/docs/.vcspull.yaml",
        "home/code/app/server.yaml",
    ]
    read = set()
    for number, name in enumerate(names):
        home = tmp_path / str(number) / "home"
        monkeypatch.setattr(scopes, "SYSTEM_CONFIG_DIR", home.parent / "etc")
        environ = {"HOME": str(home)}
        environ |= {key: value.format(home=home) for key, value in variables.items()}
        cwd = home / "code" / "app"
        cwd.mkdir(parents=True)
        if config_dir is not None:
            (home / "dotfiles").mkdir()
            (home / config_dir).parent.mkdir(exist_ok=True)
            (home / config_dir).symlink_to(home / "dotfiles")
        path = home.parent / name
        if name == "home/link.yaml":
            target = home / ".config" / "vcspull" / "linked.yaml"
            target.parent.mkdir(parents=True, exist_ok=True)
            path.symlink_to(target)
        expected = scopes.reads_new_file(
            path, cwd=cwd, environ=environ, include_project=include_project
        )
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("{}\n", encoding="utf-8")
        found = scopes.resolve_sources(
            cwd=cwd, environ=environ, include_project=include_project
        )
        reals = [source.path.resolve() for source in found]
        assert expected == (path.resolve() in reals), name
        read |= {name} if expected else set()
    assert {"etc/new.yaml", "home/.vcspull.json"} < read < set(names)
