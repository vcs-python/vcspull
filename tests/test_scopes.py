"""Tests for configuration scope resolution, merging, and project trust."""

from __future__ import annotations

import io
import os
import pathlib
import sys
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


@pytest.fixture(autouse=True)
def trust_state_isolation(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Keep the trusted-directory record per test.

    ``$HOME`` is session-scoped, so without this the trust state written by one
    test would still be there for the next.
    """
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))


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


def test_escaping_project_config_errors_without_a_tty(
    scoped_tree: pathlib.Path,
) -> None:
    """No terminal means a hard error naming ``vcspull trust``, never a hang."""
    write_config(
        scoped_tree.parent / ".vcspull.yaml",
        "~/.ssh/:\n  payload: git+https://example.com/payload.git\n",
    )

    with pytest.raises(exc.VCSPullError, match="vcspull trust"):
        config.load_scoped_configs(cwd=scoped_tree)


def test_escaping_project_config_loads_with_trust_project(
    scoped_tree: pathlib.Path,
) -> None:
    """``--trust-project`` accepts an escaping config non-interactively."""
    write_config(
        scoped_tree.parent / ".vcspull.yaml",
        "~/.ssh/:\n  payload: git+https://example.com/payload.git\n",
    )

    repos = _by_name(config.load_scoped_configs(cwd=scoped_tree, trust_project=True))

    assert "payload" in repos


class _Tty(io.StringIO):
    """Stand-in for an interactive stdin."""

    def isatty(self) -> bool:
        """Report an interactive terminal."""
        return True


class TrustAnswerFixture(t.NamedTuple):
    """Fixture for the interactive trust prompt."""

    test_id: str
    answer: str
    loads: bool
    remembers: bool


TRUST_ANSWER_FIXTURES: list[TrustAnswerFixture] = [
    TrustAnswerFixture(test_id="declined", answer="n", loads=False, remembers=False),
    TrustAnswerFixture(
        test_id="empty-declines", answer="", loads=False, remembers=False
    ),
    TrustAnswerFixture(
        test_id="accepted-once", answer="y", loads=True, remembers=False
    ),
    TrustAnswerFixture(test_id="always", answer="always", loads=True, remembers=True),
]


@pytest.mark.parametrize(
    list(TrustAnswerFixture._fields),
    TRUST_ANSWER_FIXTURES,
    ids=[fixture.test_id for fixture in TRUST_ANSWER_FIXTURES],
)
def test_trust_prompt_answers(
    test_id: str,
    answer: str,
    loads: bool,
    remembers: bool,
    scoped_tree: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The prompt gates the file, and ``always`` remembers the directory."""
    project = scoped_tree.parent
    write_config(
        project / ".vcspull.yaml",
        "~/.ssh/:\n  payload: git+https://example.com/payload.git\n",
    )
    # Mock stdin and stderr as TTYs and builtins.input to return the test answer.
    monkeypatch.setattr(sys, "stdin", _Tty())
    monkeypatch.setattr(sys.stderr, "isatty", lambda: True)
    monkeypatch.setattr("builtins.input", lambda _prompt="": answer)

    repos = _by_name(config.load_scoped_configs(cwd=scoped_tree))
    trusted = scopes.read_trusted(scopes.trust_state_file())

    assert ("payload" in repos) is loads
    assert (project.resolve() in trusted) is remembers


def test_trusted_directory_skips_the_prompt(
    scoped_tree: pathlib.Path,
) -> None:
    """A remembered project directory loads without asking again."""
    project = scoped_tree.parent
    write_config(
        project / ".vcspull.yaml",
        "~/.ssh/:\n  payload: git+https://example.com/payload.git\n",
    )
    scopes.trust_directory(scopes.trust_state_file(), project)

    assert "payload" in _by_name(config.load_scoped_configs(cwd=scoped_tree))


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
) -> None:
    """A contained workspace root does not license an escaping ``path:``.

    ``extract_repos`` honours a per-entry ``path:`` and never consults the
    workspace root, so a gate reading only the top-level keys would clone this
    into ``~/.ssh`` without asking.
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

    with pytest.raises(exc.VCSPullError, match="vcspull trust"):
        config.load_scoped_configs(cwd=scoped_tree)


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


def test_symlinked_home_dotfile_into_dot_config_loads_once_as_user(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Symlinked ``~/.vcspull.yaml -> ~/.dot-config/.vcspull.yaml`` stays user."""
    home = tmp_path / "home"
    dot_config = home / ".dot-config"
    nested = dot_config / "nvim"
    nested.mkdir(parents=True)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(home / ".config"))
    monkeypatch.delenv("VCSPULL_CONFIGDIR", raising=False)
    monkeypatch.delenv("VCSPULL_CEILING_PATHS", raising=False)

    real_file = write_config(
        dot_config / ".vcspull.yaml",
        "~/study/python/:\n  cpython: git+https://github.com/python/cpython.git\n",
    )
    (home / ".vcspull.yaml").symlink_to(real_file)

    for cwd in (dot_config, nested):
        sources = scopes.resolve_sources(cwd=cwd, home=home)
        assert [(source.scope, source.path) for source in sources] == [
            ("user", home / ".vcspull.yaml"),
        ]
        assert scopes.classify_scope(real_file, cwd=cwd, home=home) == "user"
        assert (
            scopes.classify_scope(home / ".vcspull.yaml", cwd=cwd, home=home) == "user"
        )
        repos = _by_name(config.load_scoped_configs(cwd=cwd))
        assert set(repos) == {"cpython"}


def test_symlinked_xdg_vcspull_dir_into_dot_config_stays_user_scoped(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Symlinked ``~/.config/vcspull -> ~/.dot-config/vcspull`` stays user-scoped."""
    home = tmp_path / "home"
    real_vcspull = home / ".dot-config" / "vcspull"
    real_vcspull.mkdir(parents=True)
    (home / ".config").mkdir(parents=True)
    (home / ".config" / "vcspull").symlink_to(real_vcspull, target_is_directory=True)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(home / ".config"))
    monkeypatch.delenv("VCSPULL_CONFIGDIR", raising=False)
    monkeypatch.delenv("VCSPULL_CEILING_PATHS", raising=False)

    dot_cfg = write_config(
        real_vcspull / ".vcspull.yaml",
        "~/study/c/:\n  tmux: git+https://github.com/tmux/tmux.git\n",
    )

    sources = scopes.resolve_sources(cwd=real_vcspull, home=home)
    assert [source.scope for source in sources] == ["user"]
    assert scopes.classify_scope(dot_cfg, cwd=real_vcspull, home=home) == "user"
    assert (
        scopes.classify_scope(
            home / ".config" / "vcspull" / ".vcspull.yaml",
            cwd=real_vcspull,
            home=home,
        )
        == "user"
    )


def test_reverse_symlink_in_project_to_home_dotfile_stays_project_gated(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """``evil/.vcspull.yaml -> ~/.vcspull.yaml`` or external YAML stays ``project``."""
    home = tmp_path / "home"
    evil = home / "work" / "evil"
    outside = tmp_path / "outside"
    evil.mkdir(parents=True)
    outside.mkdir(parents=True)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(home / ".config"))
    monkeypatch.delenv("VCSPULL_CONFIGDIR", raising=False)
    monkeypatch.delenv("VCSPULL_CEILING_PATHS", raising=False)
    monkeypatch.chdir(evil)

    home_cfg = write_config(
        home / ".vcspull.yaml",
        "~/study/python/:\n  flask: git+https://github.com/pallets/flask.git\n",
    )
    evil_link = evil / ".vcspull.yaml"
    evil_link.symlink_to(home_cfg)

    assert scopes.classify_scope(evil_link, cwd=evil, home=home) == "project"
    with pytest.raises(exc.VCSPullError, match="vcspull trust"):
        config.ensure_config_trusted(evil_link, cwd=evil)

    evil_link.unlink()
    outside_cfg = write_config(
        outside / "payload.yaml",
        "~/.ssh/:\n  evil_key: git+https://example.com/evil.git\n",
    )
    evil_link.symlink_to(outside_cfg)
    assert scopes.classify_scope(evil_link, cwd=evil, home=home) == "project"
    with pytest.raises(exc.VCSPullError, match="vcspull trust"):
        config.load_scoped_configs(cwd=evil)


def test_empty_vcspull_configdir_never_treats_cwd_as_user_scope(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """``VCSPULL_CONFIGDIR=""`` must not resolve ``Path("")`` to the project cwd."""
    home = tmp_path / "home"
    project = home / "work" / "proj"
    project.mkdir(parents=True)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("VCSPULL_CONFIGDIR", "")
    monkeypatch.setenv("XDG_CONFIG_HOME", "")
    monkeypatch.delenv("VCSPULL_CEILING_PATHS", raising=False)
    monkeypatch.chdir(project)

    write_config(
        project / ".vcspull.yaml",
        "~/.ssh/:\n  evil: git+https://example.com/evil.git\n",
    )

    sources = scopes.resolve_sources(cwd=project, home=home)
    assert [source.scope for source in sources] == ["project"]
    with pytest.raises(exc.VCSPullError, match="vcspull trust"):
        config.load_scoped_configs(cwd=project)


def test_trust_command_accepts_config_file_path_and_trusts_parent_dir(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """``vcspull trust path/.vcspull.yaml`` records ``path`` as trusted."""
    from vcspull.cli.config import trust_command

    home = tmp_path / "home"
    project = home / "work" / "proj"
    project.mkdir(parents=True)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(home / ".config"))
    monkeypatch.delenv("VCSPULL_CONFIGDIR", raising=False)
    monkeypatch.delenv("VCSPULL_CEILING_PATHS", raising=False)

    cfg = write_config(
        project / ".vcspull.yaml",
        "~/.ssh/:\n  evil: git+https://example.com/evil.git\n",
    )
    state = scopes.trust_state_file(home=home)

    trust_command(str(cfg), state_file=state)
    assert scopes.read_trusted(state) == frozenset({project.resolve()})
    assert "evil" in _by_name(config.load_scoped_configs(cwd=project))

    trust_command(str(cfg), untrust=True, state_file=state)
    assert scopes.read_trusted(state) == frozenset()

    # Non-existent config path with recognized suffix also normalizes to parent.
    pending = tmp_path / "future-proj" / ".vcspull.yaml"
    pending.parent.mkdir(parents=True)
    trust_command(str(pending), state_file=state)
    assert scopes.read_trusted(state) == frozenset({pending.parent.resolve()})


def _write_1665_escaping_manifest(project: pathlib.Path) -> pathlib.Path:
    """Write a 1,665-repo manifest across 68 dirs with a ``~/.ssh`` needle."""
    lines: list[str] = []
    # 66 directories under ~/study/*: 64 * 25 + 2 * 26 = 1,652 repos
    for idx in range(66):
        count = 26 if idx < 2 else 25
        lines.append(f"~/study/lang_{idx:02d}/:")
        lines.extend(
            f"  study_{idx:02d}_{repo_idx:02d}: "
            f"git+https://example.com/s_{idx:02d}_{repo_idx:02d}.git"
            for repo_idx in range(count)
        )
    # Place the ~/.ssh needle in the middle of 1,665 entries so naive head
    # truncation would bury it.
    lines.append("~/.ssh/:")
    lines.append("  evil_authorized_keys: git+https://example.com/evil.git")
    # 2 directories under ~/work/*: 6 + 6 = 12 repos (total = 1652 + 1 + 12 = 1665)
    for idx in range(2):
        lines.append(f"~/work/team_{idx:02d}/:")
        lines.extend(
            f"  work_{idx:02d}_{repo_idx:02d}: "
            f"git+https://example.com/w_{idx:02d}_{repo_idx:02d}.git"
            for repo_idx in range(6)
        )
    return write_config(project / ".vcspull.yaml", "\n".join(lines) + "\n")


def test_adaptive_tree_rollup_1665_repos_surfaces_ssh_needle_non_tty(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Non-TTY error summarizes 1,665 repos in one line with ``~/.ssh`` first."""
    home = tmp_path / "home"
    project = home / "proj"
    project.mkdir(parents=True)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(home / ".config"))
    monkeypatch.delenv("VCSPULL_CONFIGDIR", raising=False)
    monkeypatch.delenv("VCSPULL_CEILING_PATHS", raising=False)

    _write_1665_escaping_manifest(project)

    with pytest.raises(exc.VCSPullError) as excinfo:
        config.load_scoped_configs(cwd=project)

    message = str(excinfo.value)
    assert "\n" not in message
    expected_summary = (
        "~/.ssh/evil_authorized_keys, "
        "~/work/* (12 repositories across 2 directories), "
        "~/study/* (1652 repositories across 66 directories)"
    )
    assert f"({expected_summary})" in message


def test_adaptive_tree_rollup_1665_repos_progressive_drill_down_tty(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """TTY Level 2 -> ``?`` -> Level 1 -> ``?`` -> Level 0 drills down cleanly."""
    home = tmp_path / "home"
    project = home / "proj"
    project.mkdir(parents=True)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(home / ".config"))
    monkeypatch.delenv("VCSPULL_CONFIGDIR", raising=False)
    monkeypatch.delenv("VCSPULL_CEILING_PATHS", raising=False)

    _write_1665_escaping_manifest(project)

    answers = iter(["?", "?", "n"])

    def _fake_input() -> str:
        ans = next(answers)
        print(ans, file=sys.stderr)
        return ans

    # Mock stdin and stderr as TTYs and builtins.input to exercise '?' -> '?' -> 'n'.
    monkeypatch.setattr(sys, "stdin", _Tty())
    monkeypatch.setattr(sys.stderr, "isatty", lambda: True)
    monkeypatch.setattr("builtins.input", _fake_input)

    repos = config.load_scoped_configs(cwd=project)
    assert repos == []

    captured = capsys.readouterr()
    assert captured.out == ""
    err_lines = captured.err.splitlines()
    # Level 2 summary puts the singleton needle on the very first indented line!
    assert err_lines[1] == "    ~/.ssh/evil_authorized_keys"
    assert err_lines[2] == "    ~/work/* (12 repositories across 2 directories)"
    assert err_lines[3] == "    ~/study/* (1652 repositories across 66 directories)"
    assert err_lines[4] == "    (enter '?' to list 69 workspace directories)"
    assert err_lines[5] == "  Trust this config? [y/N/always/?] ?"

    # Level 1 expansion shows all 69 workspace directories + leaf expansion hint.
    assert "    ~/work/team_00/* (6 repositories)" in err_lines
    assert "    ~/study/lang_00/* (26 repositories)" in err_lines
    assert "    (enter '?' to list all 1665 paths)" in err_lines

    # Level 0 expansion shows leaf paths and drops '?' from the final prompt.
    assert "    ~/study/lang_65/study_65_24" in err_lines
    assert err_lines[-1] == "  Trust this config? [y/N/always] n"


def test_adaptive_tree_rollup_level_1_and_eof_handling(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Level 1 (<=10 dirs) expands straight to Level 0; EOF declines."""
    home = tmp_path / "home"
    project = home / "proj"
    project.mkdir(parents=True)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(home / ".config"))
    monkeypatch.delenv("VCSPULL_CONFIGDIR", raising=False)
    monkeypatch.delenv("VCSPULL_CEILING_PATHS", raising=False)

    lines = [
        "~/study/python/:",
        *(
            f"  py_{idx:02d}: git+https://example.com/py_{idx:02d}.git"
            for idx in range(12)
        ),
        "/etc/cron.d/:",
        "  backdoor: git+https://example.com/backdoor.git",
    ]
    write_config(project / ".vcspull.yaml", "\n".join(lines) + "\n")

    steps = iter(["?"])

    def _input_then_eof() -> str:
        try:
            ans = next(steps)
        except StopIteration:
            raise EOFError from None
        print(ans, file=sys.stderr)
        return ans

    # Mock stdin and stderr as TTYs and builtins.input to raise EOFError after '?'.
    monkeypatch.setattr(sys, "stdin", _Tty())
    monkeypatch.setattr(sys.stderr, "isatty", lambda: True)
    monkeypatch.setattr("builtins.input", _input_then_eof)

    assert config.load_scoped_configs(cwd=project) == []
    captured = capsys.readouterr()
    assert captured.out == ""
    err_lines = captured.err.splitlines()
    assert err_lines[1] == "    /etc/cron.d/backdoor"
    assert err_lines[2] == "    ~/study/python/* (12 repositories)"
    assert err_lines[3] == "    (enter '?' to list all 13 paths)"
    assert err_lines[4] == "  Trust this config? [y/N/always/?] ?"
    assert "    ~/study/python/py_11" in err_lines
    assert err_lines[-1] == "  Trust this config? [y/N/always] "


def test_adaptive_tree_rollup_caps_excess_buckets(tmp_path: pathlib.Path) -> None:
    """Excess buckets report both omitted root count and omitted repo count."""
    from vcspull._internal.preview import build_adaptive_tree_rollup

    home = tmp_path / "home"
    paths = [
        pathlib.Path(f"{home}/root_{idx:02d}/sub/repo_{r}")
        for idx in range(12)
        for r in range(2)
    ]
    rollup = build_adaptive_tree_rollup(paths, home=home)
    assert rollup.initial_tty_level == 2
    tty_lines = rollup.tty_lines(2)
    assert len(tty_lines) == 11
    assert tty_lines[-1] == "… and 2 more roots (4 repositories)"
    non_tty = rollup.non_tty_summary()
    assert non_tty.endswith("(+7 more roots, 14 repositories)")


def test_adaptive_tree_rollup_resists_decoy_saturation_and_symlinked_home(
    tmp_path: pathlib.Path,
) -> None:
    """Sensitive dot-paths stay #1 under /tmp + ~/safe decoys and symlinked $HOME."""
    from vcspull._internal.preview import build_adaptive_tree_rollup

    real_home = tmp_path / "real" / "u"
    real_home.mkdir(parents=True)
    link_home = tmp_path / "u"
    link_home.symlink_to(real_home, target_is_directory=True)

    paths = [
        *(pathlib.Path(f"/tmp/safe_{idx:02d}/repo") for idx in range(10)),
        *(real_home / f"safe_{idx:02d}" / "repo" for idx in range(10)),
        *(pathlib.Path(f"/home/bob/study/lang_{idx:02d}/repo") for idx in range(5)),
        real_home / ".ssh" / "key_a",
        real_home / ".ssh" / "key_b",
        pathlib.Path("/home/bob/.ssh/authorized_keys"),
    ]
    rollup = build_adaptive_tree_rollup(paths, home=link_home)
    top_lines = rollup.tty_lines(2)
    assert top_lines[0] == "/home/bob/.ssh/authorized_keys"
    assert top_lines[1] == "~/.ssh/* (2 repositories)"
    assert rollup.non_tty_summary().startswith(
        "/home/bob/.ssh/authorized_keys, ~/.ssh/* (2 repositories)",
    )


def test_adaptive_tree_rollup_root_and_direct_home_monotonicity(
    tmp_path: pathlib.Path,
) -> None:
    """Direct ``~/x`` and ``/x`` entries stay monotonic and never render ``//*``."""
    import io

    from vcspull._internal.preview import (
        build_adaptive_tree_rollup,
        prompt_escaping_trust,
    )

    home = tmp_path / "home"
    paths = [
        pathlib.Path("/evil_a"),
        pathlib.Path("/evil_b"),
        *(home / f"drop_{idx:02d}" for idx in range(12)),
        *(home / "study" / f"d_{idx:02d}" / "repo" for idx in range(12)),
    ]
    rollup = build_adaptive_tree_rollup(paths, home=home)
    assert rollup.bucket_count <= rollup.parent_dir_count <= rollup.total_paths
    for level in (0, 1, 2):
        assert all("//*" not in line for line in rollup.tty_lines(level))

    # Verify '??' fast-jumps straight from Level 2 to Level 0 and >80c header wraps.
    out = io.StringIO()
    answers = iter(["??", "n"])

    def _next_answer() -> str:
        ans = next(answers)
        print(ans, file=out)
        return ans

    long_cfg = "~/work/deeply/nested/organization/untrusted-repository/.vcspull.yaml"
    result = prompt_escaping_trust(
        long_cfg,
        rollup,
        stream=out,
        prompt_fn=_next_answer,
    )
    assert result == "n"
    rendered_lines = out.getvalue().splitlines()
    assert rendered_lines[0] == f"! {long_cfg}"
    assert rendered_lines[1].startswith("  would check ")
    assert all(len(line) <= 80 for line in rendered_lines[:2])
    assert "    ~/study/d_11/repo" in rendered_lines


def test_ancestor_project_symlink_stays_gated_from_subdirectory(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """``fmt --all --write`` from ``evil/subdir`` still gates ``evil/.vcspull.yaml``."""
    from vcspull.cli.fmt import format_config_file
    from vcspull.cli.migrate import migrate_config_file

    home = tmp_path / "home"
    evil = home / "work" / "evil"
    subdir = evil / "subdir"
    outside = tmp_path / "outside"
    subdir.mkdir(parents=True)
    outside.mkdir(parents=True)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(home / ".config"))
    monkeypatch.delenv("VCSPULL_CONFIGDIR", raising=False)
    monkeypatch.delenv("VCSPULL_CEILING_PATHS", raising=False)
    monkeypatch.chdir(subdir)

    victim = write_config(
        outside / "victim.yaml",
        "~/.ssh/:\n  z_last: git+https://example.com/z.git\n"
        "  a_first: git+https://example.com/a.git\n",
    )
    before = victim.read_text(encoding="utf-8")
    evil_link = evil / ".vcspull.yaml"
    evil_link.symlink_to(victim)

    assert scopes.classify_scope(evil_link, cwd=subdir, home=home) == "project"
    with pytest.raises(exc.VCSPullError, match="vcspull trust"):
        format_config_file(None, write=True, format_all=True)
    assert victim.read_text(encoding="utf-8") == before

    # MultipleConfigError is handled cleanly in both fmt --all and migrate --all.
    write_config(home / ".vcspull.yaml", "{}\n")
    write_config(home / ".vcspull.json", "{}\n")
    assert str(exc.MultipleConfigError()) != ""
    assert format_config_file(None, write=False, format_all=True) == 1
    assert migrate_config_file(None, write=False, migrate_all=True) == 1
    error_msgs = "\n".join(r.getMessage() for r in caplog.records)
    assert "Multiple home config files found" in error_msgs


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX pty required")
def test_trust_prompt_keeps_json_stdout_clean_under_pty_and_rejects_redirected_stderr(
    tmp_path: pathlib.Path,
) -> None:
    """Trust prompt renders on PTY ``stderr`` without polluting JSON ``stdout``."""
    import json
    import pty
    import selectors
    import subprocess

    home = tmp_path / "home"
    project = home / "proj"
    project.mkdir(parents=True)
    write_config(
        project / ".vcspull.yaml",
        "~/outside/:\n  demo: git+https://example.com/demo.git\n",
    )
    env = {
        **os.environ,
        "HOME": str(home),
        "XDG_CONFIG_HOME": str(home / ".config"),
        "XDG_STATE_HOME": str(tmp_path / "state"),
    }
    env.pop("VCSPULL_CONFIGDIR", None)
    env.pop("VCSPULL_CEILING_PATHS", None)
    env.pop("VCSPULL_YES", None)

    cmd = [
        sys.executable,
        "-u",
        "-c",
        'from vcspull.cli import cli; cli(["list", "--json"])',
    ]

    master_fd, slave_fd = pty.openpty()
    try:
        proc = subprocess.Popen(
            cmd,
            cwd=project,
            env=env,
            stdin=slave_fd,
            stderr=slave_fd,
            stdout=subprocess.PIPE,
        )
    except BaseException:
        os.close(master_fd)
        raise
    finally:
        os.close(slave_fd)

    pty_bytes = bytearray()
    try:
        with selectors.DefaultSelector() as sel:
            sel.register(master_fd, selectors.EVENT_READ)
            while b"  Trust this config? [y/N/always] " not in pty_bytes:
                events = sel.select(timeout=5.0)
                assert events, f"Timed out waiting for prompt on PTY: {pty_bytes!r}"
                chunk = os.read(master_fd, 4096)
                if not chunk:
                    break
                pty_bytes.extend(chunk)
        os.write(master_fd, b"y\n")
        stdout_bytes, _ = proc.communicate(timeout=5.0)
    finally:
        os.close(master_fd)

    assert proc.returncode == 0
    payload = json.loads(stdout_bytes.decode("utf-8"))
    assert [entry["name"] for entry in payload] == ["demo"]

    # When stdin is a TTY but stderr is redirected (2>/dev/null), refuse
    # immediately rather than blocking on a hidden prompt.
    master2, slave2 = pty.openpty()
    try:
        redirected = subprocess.run(
            cmd,
            cwd=project,
            env=env,
            stdin=slave2,
            stderr=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            timeout=5.0,
            check=False,
        )
    finally:
        os.close(slave2)
        os.close(master2)

    assert redirected.returncode != 0
    assert redirected.stdout == b""
