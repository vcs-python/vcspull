"""Tests for repository groups: selection, scopes, and configuration writers."""

from __future__ import annotations

import json
import logging
import pathlib
import re
import shlex
import subprocess
import typing as t

import jsonschema
import pytest
import yaml

from tests.helpers import write_config
from vcspull import exc
from vcspull._internal.remotes import ImportOptions, RemoteRepo
from vcspull.cli import cli
from vcspull.cli.import_cmd._common import _run_import
from vcspull.config import load_configs, load_scoped_configs

FLASK = "git+https://github.com/pallets/flask.git"
FLASK_FORK = "git+https://github.com/mitsuhiko/flask.git"
DJANGO = "git+https://github.com/django/django.git"
CLICK = "git+https://github.com/pallets/click.git"
RIPGREP = "git+https://github.com/BurntSushi/ripgrep.git"
ROOT = pathlib.Path(__file__).parents[1]
SCHEMA = jsonschema.Draft202012Validator(
    json.loads((ROOT / "docs/_static/schemas/vcspull.schema.json").read_text())
)


@pytest.fixture
def home(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> pathlib.Path:
    """Return a home of its own whose two user files share the group ``web``."""
    home = tmp_path / "home"
    (home / ".config" / "vcspull").mkdir(parents=True)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(home / ".config"))
    monkeypatch.delenv("VCSPULL_NO_PROJECT", raising=False)
    monkeypatch.chdir(home)
    write_config(
        home / ".config" / "vcspull" / "web.yaml",
        """\
~/code/web/:
  caddy:
    repo: git+https://github.com/caddyserver/caddy.git
    groups: [web]
    worktrees: [{dir: ../../tags/caddy, tag: v2.10.0}]
""",
    )
    write_config(
        home / ".vcspull.yaml",
        f"""\
~/code/python/:
  django:
    repo: {DJANGO}
    groups: [web]
    worktrees: [{{dir: ../../tags/django, tag: '6.0'}}]
  flask:
    repo: {FLASK}
    groups: [maintained, maintained]
    worktrees: [{{dir: ../../tags/flask, tag: 3.1.0}}]
  requests: git+https://github.com/psf/requests.git
""",
    )
    return home


class Command(t.NamedTuple):
    """Arguments for one ``vcspull`` command."""

    test_id: str
    arguments: list[str]


GROUP_COMMANDS = [
    Command("list", ["list", "--json"]),
    Command("status", ["status", "--json"]),
    Command("search", ["search", "--json", "github"]),
    Command("sync", ["sync", "--dry-run", "--json"]),
    Command("worktree-list", ["worktree", "list", "--json"]),
    Command("worktree-sync", ["worktree", "sync", "--dry-run", "--json"]),
    Command("worktree-prune", ["worktree", "prune", "--dry-run", "--json"]),
]


def _selected(output: str) -> set[str]:
    """Return the repositories in a JSON payload, by name or worktree directory."""
    return set(re.findall(r'"(?:name": "|worktree_path": "~/tags/)([\w-]+)"', output))


@pytest.mark.parametrize(
    list(Command._fields),
    [command for command in GROUP_COMMANDS if command.test_id != "worktree-prune"],
    ids=[c.test_id for c in GROUP_COMMANDS if c.test_id != "worktree-prune"],
)
def test_one_group_spans_workspace_roots_and_files(
    test_id: str,
    arguments: list[str],
    home: pathlib.Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """``--group web`` selects from both roots and both files, and nothing else."""
    cli([*arguments, "--group", "web"])

    assert _selected(capsys.readouterr().out) == {"caddy", "django"}


@pytest.mark.parametrize(
    list(Command._fields),
    GROUP_COMMANDS,
    ids=[command.test_id for command in GROUP_COMMANDS],
)
def test_unknown_group_stops_every_command(
    test_id: str,
    arguments: list[str],
    home: pathlib.Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """A group no entry is in is an error, even beside one that exists."""
    with pytest.raises(SystemExit) as stopped:
        cli([*arguments, "--group", "web", "--group", "wbe", "--group", "maintained"])

    captured = capsys.readouterr()
    assert stopped.value.code == 1
    assert captured.err == (
        "vcspull: no repository is in the group 'wbe'; "
        "groups in effect: maintained, web\n"
    )
    assert _selected(captured.out) == set()


@pytest.mark.parametrize(
    list(Command._fields),
    GROUP_COMMANDS,
    ids=[command.test_id for command in GROUP_COMMANDS],
)
def test_group_without_members_in_the_selection_is_not_unknown(
    test_id: str,
    arguments: list[str],
    home: pathlib.Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """``maintained`` has members, so narrowing it to none is only empty."""
    for selector in (["--workspace", "~/code/web/"], ["caddy"]):
        cli([*arguments, *selector, "--group", "maintained"])

        assert _selected(capsys.readouterr().out) == set(), selector


def test_group_stays_on_its_entry_when_a_name_repeats(
    home: pathlib.Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Two entries called ``docs`` are two repositories."""
    path = write_config(
        home / "docs.yaml",
        f"""\
~/code/python/: {{docs: {{repo: {FLASK}, groups: [maintained]}}}}
~/code/web/: {{docs: {DJANGO}}}
""",
    )
    cli(["list", "--file", str(path), "--group", "maintained"])

    assert capsys.readouterr().out == "• docs → ~/code/python/docs\n"


@pytest.mark.parametrize("name", ["we*", "Web", "web,maintained", "all", ""])
def test_group_name_is_exact(
    name: str,
    home: pathlib.Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """A name is no glob, no list, and nothing built in, and it keeps its case.

    An unset shell variable gives an empty name, which must not select everything.
    """
    with pytest.raises(SystemExit):
        cli(["list", "--group", name])

    error = capsys.readouterr().err
    assert f"no repository is in the group '{name}'" in error


@pytest.mark.parametrize("name", ["maintained", "w*"])
def test_unknown_group_without_any_group_says_where_to_look(
    name: str,
    home: pathlib.Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """``maintained`` exists in a file that ``--file`` leaves out."""
    path = write_config(home / "other.yaml", f"~/code/: {{flask: {FLASK}}}\n")

    with pytest.raises(SystemExit):
        cli(["list", "--file", str(path), "--group", name])

    example = "web" if name == "w*" else name  # a legal name, whatever was typed
    assert capsys.readouterr().err == (
        f"vcspull: no repository is in the group '{name}'; no entry in effect has "
        f"groups; add 'groups: [{example}]' next to a 'repo:' key, or check "
        "--file and --no-project\n"
    )


class Selection(t.NamedTuple):
    """Flags after ``list`` or ``sync``, and the repositories they select."""

    test_id: str
    arguments: list[str]
    expected: set[str]


SELECTIONS = [
    Selection(
        "repeat-widens",
        ["list", "--json", "--group", "maintained", "--group", "web"],
        {"caddy", "django", "flask"},
    ),
    Selection(
        "all-stays-inside-the-group",
        ["sync", "--dry-run", "--json", "--all", "--group", "maintained"],
        {"flask"},
    ),
    Selection(
        "sync-term-narrows",
        ["sync", "--dry-run", "--json", "--group", "web", "caddy", "flask"],
        {"caddy"},
    ),
]


@pytest.mark.parametrize(
    list(Selection._fields),
    SELECTIONS,
    ids=[case.test_id for case in SELECTIONS],
)
def test_group_combines_with_other_selectors(
    test_id: str,
    arguments: list[str],
    expected: set[str],
    home: pathlib.Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Repeating ``--group`` widens; everything else selects within the groups."""
    cli(arguments)

    assert _selected(capsys.readouterr().out) == expected


@pytest.mark.parametrize(
    "selector",
    [["--workspace", "~/code/python/"], ["django", "flask"]],
    ids=["workspace", "terms"],
)
@pytest.mark.parametrize(
    list(Command._fields),
    [command for command in GROUP_COMMANDS if command.test_id != "worktree-prune"],
    ids=[c.test_id for c in GROUP_COMMANDS if c.test_id != "worktree-prune"],
)
def test_other_selectors_stay_inside_the_group(
    test_id: str,
    arguments: list[str],
    selector: list[str],
    home: pathlib.Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """``flask`` matches each selector and is in another group."""
    if test_id == "search" and selector[0] == "django":
        arguments = ["search", "--json", "--any"]  # else every term has to match

    cli([*arguments, *selector, "--group", "web"])

    assert _selected(capsys.readouterr().out) == {"django"}


def test_sync_all_with_a_group_still_refuses_terms(
    home: pathlib.Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """``--all`` and a term contradict each other inside a group too."""
    with pytest.raises(SystemExit) as stopped:
        cli(["sync", "--all", "--group", "web", "django"])

    assert stopped.value.code == 2
    error = capsys.readouterr().err
    assert "--all cannot be combined with positional patterns" in error


def test_sync_says_that_it_looked_inside_the_group(
    home: pathlib.Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """``requests`` is configured, so "not found" alone would be puzzling."""
    groups = ["--group", "web", "--group", "maintained", "--group", "web"]
    cli(["sync", *groups, "requests"])

    assert (
        'No repo found in config(s) for "requests" in the group web or maintained\n'
        in capsys.readouterr().err
    )


def test_example_commands_select_what_their_comments_say(
    home: pathlib.Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Every command in ``examples/groups.yaml`` selects the entries beside it."""
    example = ROOT / "examples" / "groups.yaml"
    assert SCHEMA.is_valid(yaml.safe_load(example.read_text()))
    commands = re.findall(r"(?m)^#   vcspull (.+?) +-> (.+)$", example.read_text())
    assert commands

    for command, names in commands:
        cli([*shlex.split(command), "--dry-run", "--json", "--file", str(example)])
        assert _selected(capsys.readouterr().out) == set(names.split(", ")), command


def test_json_rows_carry_groups(
    home: pathlib.Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Rows of ``list`` and ``search`` name an entry's groups, each once."""
    write_config(
        home / ".config" / "vcspull" / "rust.yaml",
        f"~/code/rust/:\n  ripgrep: {{repo: {RIPGREP}, groups: [web, docs, web]}}\n",
    )
    for arguments in (
        ["list", "--json"],
        ["list", "--tree", "--json"],
        ["search", "--json", "github"],
    ):
        cli(arguments)
        rows = json.loads(capsys.readouterr().out)
        assert {row["name"]: row["groups"] for row in rows} == {
            "caddy": ["web"],
            "django": ["web"],
            "flask": ["maintained"],
            "requests": [],
            "ripgrep": ["web", "docs"],
        }


def test_rows_about_a_checkout_and_search_terms_ignore_groups(
    home: pathlib.Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """A group is no part of a checkout's identity, and no text to search in."""
    for arguments in (["status", "--json"], ["sync", "--dry-run", "--json", "--all"]):
        cli([*arguments, "--group", "web"])
        assert '"groups"' not in capsys.readouterr().out

    cli(["search", "--json", "--group", "maintained", "maintained"])
    assert json.loads(capsys.readouterr().out) == []


def _git(directory: pathlib.Path, *arguments: str) -> None:
    subprocess.run(["git", "-C", str(directory), *arguments], check=True)


def test_group_limits_what_sync_clones_and_prune_deletes(
    tmp_path: pathlib.Path,
    home: pathlib.Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """The commands that change the disk leave every other group alone."""
    remote = tmp_path / "remote"
    remote.mkdir()
    _git(remote, "init", "--quiet")
    _git(remote, "commit", "--quiet", "--allow-empty", "--message", "first")
    path = home / "disk.yaml"
    worktree = "worktrees: [{dir: ../kept, branch: kept}]"
    write_config(
        path,
        f"""\
~/code/:
  flask: {{repo: git+file://{remote}, groups: [maintained], {worktree}}}
  django: {{repo: git+file://{remote}, groups: [web], {worktree}}}
""",
    )

    cli(["sync", "--file", str(path), "--group", "web"])
    assert [p.name for p in (home / "code").iterdir()] == ["django"]

    cli(["sync", "--file", str(path), "--all"])
    capsys.readouterr()
    cli(["sync", "--file", str(path), "--all", "--group", "web", "--dry-run"])
    assert "✓ django" in capsys.readouterr().out

    def add_orphan(name: str) -> None:
        orphan = str(home / f"{name}-orphan")
        _git(home / "code" / name, "worktree", "add", "--quiet", "--detach", orphan)

    add_orphan("flask")
    prune = ["worktree", "prune", "--yes", "--file", str(path)]
    for selector in ([], ["--workspace", "~/code/"], ["django", "flask"]):
        add_orphan("django")
        cli([*prune, "--group", "web", *selector])
        assert [p.name for p in home.glob("*-orphan")] == ["flask-orphan"], selector


class Redefinition(t.NamedTuple):
    """Groups of ``flask`` after a file redefines the one in ``[maintained]``."""

    test_id: str
    stated: str
    from_user: list[str]
    from_project: list[str]


REDEFINITIONS = [
    Redefinition("left-out", "", ["maintained"], ["maintained"]),
    Redefinition("stated", "groups: [docs]", ["docs"], ["maintained", "docs"]),
    Redefinition("restated", "groups: [maintained]", ["maintained"], ["maintained"]),
    Redefinition("emptied", "groups: []", [], ["maintained"]),
]


@pytest.mark.parametrize(
    list(Redefinition._fields),
    REDEFINITIONS,
    ids=[case.test_id for case in REDEFINITIONS],
)
def test_redefined_entry_settles_its_groups(
    test_id: str,
    stated: str,
    from_user: list[str],
    from_project: list[str],
    home: pathlib.Path,
) -> None:
    """Your own file replaces stated groups; a project file only adds."""
    weaker = home / ".config" / "vcspull" / "web.yaml"
    stronger = home / ".vcspull.yaml"
    project = home / "code" / "python"
    project.mkdir(parents=True)
    write_config(
        weaker,
        f"~/code/python/:\n  flask: {{repo: {FLASK}, groups: [maintained]}}\n",
    )
    entry = f"flask: {{repo: {FLASK}, {stated}}}"

    write_config(stronger, f"~/code/python/:\n  {entry}\n")
    (flask,) = load_scoped_configs(cwd=home)
    assert flask.get("groups", []) == from_user

    stronger.unlink()
    write_config(project / ".vcspull.yaml", f"./:\n  {entry}\n")
    (flask,) = load_scoped_configs(cwd=project)
    assert flask.get("groups", []) == from_project
    (flask,) = load_scoped_configs(cwd=project, include_project=False)
    assert flask.get("groups", []) == ["maintained"]


def test_project_files_only_add_groups(
    home: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An inner project keeps what an outer one gave, and may bring new entries."""
    inner = home / "code" / "python"
    inner.mkdir(parents=True)
    write_config(
        home / "code" / ".vcspull.yaml",
        f"~/code/python/:\n  click: {{repo: {CLICK}, groups: [web]}}\n",
    )
    write_config(
        inner / ".vcspull.yaml", f"./:\n  click: {{repo: {CLICK}, groups: []}}\n"
    )
    monkeypatch.chdir(inner)

    members = {
        repo["name"]
        for repo in load_scoped_configs()
        if "web" in repo.get("groups", [])
    }
    assert members == {"caddy", "django", "click"}


@pytest.mark.parametrize(
    "arguments",
    [
        ["list"],
        ["status"],
        ["search", "github"],
        ["sync", "--dry-run"],
        ["worktree", "list"],
    ],
    ids=lambda arguments: arguments[0],
)
def test_group_lost_to_a_stronger_file_is_announced(
    arguments: list[str],
    home: pathlib.Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A selection that is shorter than one of your files says why."""
    write_config(
        home / ".config" / "vcspull" / "base.yaml",
        f"~/code/python/:\n  flask: {{repo: {FLASK}, groups: [web, docs]}}\n",
    )

    cli([*arguments, "--group", "web", "--group", "web"])
    (record,) = caplog.records
    assert record.getMessage() == (
        "~/code/python/flask: left out of the group 'web', because another file "
        "states other groups for it (see 'vcspull config ls')"
    )

    caplog.clear()
    cli([*arguments, "--group", "maintained"])
    cli([*arguments, "--group", "web", "--json"])
    assert not caplog.records


def test_every_lost_group_is_announced(
    home: pathlib.Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Each group of a selection gets a line of its own."""
    write_config(
        home / ".config" / "vcspull" / "base.yaml",
        f"~/code/python/:\n  flask: {{repo: {FLASK}, groups: [api, docs]}}\n",
    )

    with pytest.raises(SystemExit):
        cli(["list", "--group", "web", "--group", "docs", "--group", "api"])

    assert re.findall(r"left out of the group '(\w+)'", caplog.text) == ["docs", "api"]


def test_unknown_group_that_was_lost_is_announced(
    home: pathlib.Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """The file does state the group, so the error alone would be a puzzle."""
    write_config(
        home / ".config" / "vcspull" / "base.yaml",
        f"~/code/python/:\n  flask: {{repo: {FLASK}, groups: [docs]}}\n",
    )

    with pytest.raises(SystemExit):
        cli(["list", "--group", "docs"])

    assert "left out of the group 'docs'" in caplog.text


class NotLost(t.NamedTuple):
    """Files that change the groups of ``click`` and still leave ``docs`` as meant."""

    test_id: str
    files: dict[str, str]
    listed: str


@pytest.mark.parametrize(
    list(NotLost._fields),
    [
        NotLost(
            "added-back-by-a-project",
            {
                ".config/vcspull/a.yaml": f"click: {{repo: {CLICK}, groups: [docs]}}",
                ".config/vcspull/b.yaml": f"click: {{repo: {CLICK}, groups: [web]}}",
                "code/cli/.vcspull.yaml": f"click: {{repo: {CLICK}, groups: [docs]}}",
            },
            "click",
        ),
        NotLost(
            "emptied-after-another-list",
            {
                ".config/vcspull/a.yaml": f"click: {{repo: {CLICK}, groups: [docs]}}",
                ".config/vcspull/b.yaml": f"click: {{repo: {CLICK}, groups: [web]}}",
                ".config/vcspull/c.yaml": f"click: {{repo: {CLICK}, groups: []}}\n"
                f"  ripgrep: {{repo: {RIPGREP}, groups: [docs]}}",
            },
            "ripgrep",
        ),
        NotLost(
            "alias-named-like-the-group",
            {
                ".config/vcspull/a.yaml": f"click: {{repo: {CLICK}, alias: docs, "
                "groups: [docs]}\n"
                f"  ripgrep: {{repo: {RIPGREP}, alias: docs}}",
            },
            "click",
        ),
    ],
    ids=[
        "added-back-by-a-project",
        "emptied-after-another-list",
        "alias-named-like-the-group",
    ],
)
def test_no_entry_is_said_to_be_left_out(
    test_id: str,
    files: dict[str, str],
    listed: str,
    home: pathlib.Path,
    capsys: pytest.CaptureFixture[str],
    caplog: pytest.LogCaptureFixture,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The message is for an entry that a list took out, and for nothing else."""
    project = home / "code" / "cli"
    project.mkdir(parents=True)
    for name, entries in files.items():
        write_config(home / name, f"~/code/cli/:\n  {entries}\n")
    monkeypatch.chdir(project)

    cli(["list", "--group", "docs"])

    assert re.findall(r"^• (\S+)", capsys.readouterr().out, re.MULTILINE) == [listed]
    assert "left out" not in caplog.text


class Lost(t.NamedTuple):
    """Groups of ``flask`` in two more user files, and what ``config ls`` reports."""

    test_id: str
    first: str
    second: str
    summary: str | None
    files: list[str]
    second_root: str = "~/code/python/"


@pytest.mark.parametrize(
    list(Lost._fields),
    [
        Lost(
            "replaced",
            "[web, docs]",
            "[docs, api]",
            "'flask' is not in api, docs, web",
            ["~/.config/vcspull/a.yaml", "~/.config/vcspull/b.yaml", "~/.vcspull.yaml"],
        ),
        Lost(
            "stated-first",
            "[docs, maintained]",
            "[maintained]",
            "'flask' is not in docs",
            ["~/.config/vcspull/a.yaml", "~/.vcspull.yaml"],
        ),
        Lost(
            "stated-second",
            "[maintained]",
            "[docs, maintained]",
            "'flask' is not in docs",
            ["~/.config/vcspull/b.yaml", "~/.vcspull.yaml"],
        ),
        Lost(
            "stated-twice",
            "[docs]",
            "[docs]",
            "'flask' is not in docs",
            ["~/.config/vcspull/a.yaml", "~/.config/vcspull/b.yaml", "~/.vcspull.yaml"],
            second_root="$HOME/code/python/",
        ),
        Lost("same", "[maintained]", "[maintained]", None, []),
    ],
    ids=["replaced", "stated-first", "stated-second", "stated-twice", "same"],
)
def test_config_ls_lists_lost_groups(
    test_id: str,
    first: str,
    second: str,
    summary: str | None,
    files: list[str],
    second_root: str,
    home: pathlib.Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Each entry is listed once, with the files that name a group it lost."""
    roots = {"a": "~/code/python/", "b": second_root}
    for name, groups in (("a", first), ("b", second)):
        write_config(
            home / ".config" / "vcspull" / f"{name}.yaml",
            f"{roots[name]}:\n  flask: {{repo: {FLASK}, groups: {groups}}}\n",
        )

    cli(["config", "ls"])
    counted, _, audit = capsys.readouterr().out.partition(
        "\ngroups lost because a nearer file states other groups:\n"
    )
    assert "4 repositories in effect." in counted
    if summary is None:
        assert not audit
        return
    assert audit.splitlines()[0] == f"  {summary}"
    assert re.findall(r"(\S+) \(user scope\)", audit) == files
    for name, root in roots.items():
        if f"/{name}.yaml" in audit:
            assert f"under '{root}', ~/.config/vcspull/{name}.yaml" in audit


def test_lost_group_under_an_unknown_home_still_loads(
    home: pathlib.Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Two files that disagree about groups need no directory to say so."""
    for name, groups in (("a", "[docs]"), ("b", "[web]")):
        write_config(
            home / ".config" / "vcspull" / f"{name}.yaml",
            "~/code/python/:\n"
            f"  click: {{repo: {CLICK}, path: ~nosuchuser/click, groups: {groups}}}\n",
        )

    for arguments in (["list"], ["status"], ["search", "click"]):
        cli(arguments)
        assert "click" in capsys.readouterr().out, arguments

    cli(["config", "ls"])
    output = capsys.readouterr().out
    assert "  'click' is not in docs\n" in output
    assert output.count("    '~nosuchuser/click' (name, entry 'click' under") == 2


def test_lost_group_names_the_checkout(
    home: pathlib.Path,
    caplog: pytest.LogCaptureFixture,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """The directory is printed as other notices print it, not as it is written."""
    for name, groups in (("a", "[docs]"), ("b", "[web]")):
        write_config(
            home / ".config" / "vcspull" / f"{name}.yaml",
            "~/code/python/:\n"
            f"  flask: {{repo: {FLASK}, path: ~/code/../src/flask, groups: {groups}}}\n"
            f"  click: {{repo: {CLICK}, path: src/../click, groups: {groups}}}\n",
        )

    cli(["config", "ls"])
    output = capsys.readouterr().out
    assert output.count("    '~/src/flask' (name, entry 'flask' under") == 2
    assert output.count("    '~/click' (name, entry 'click' under") == 2

    with pytest.raises(SystemExit):
        cli(["list", "--group", "docs"])
    assert "~/src/flask, ~/click: left out of the group 'docs'" in caplog.text


def test_lost_group_of_a_moved_entry_names_both_checkouts(
    home: pathlib.Path,
    caplog: pytest.LogCaptureFixture,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """``config ls`` prints what each file says, the message what is in effect."""
    for name, groups in (("a", "[docs]"), ("b", "[web]")):
        write_config(
            home / ".config" / "vcspull" / f"{name}.yaml",
            f"~/code/:\n  click: {{repo: {CLICK}, path: ~/code/click-{name}, "
            f"groups: {groups}}}\n",
        )

    cli(["config", "ls"])
    output = capsys.readouterr().out
    for name in ("a", "b"):
        assert re.search(rf"'~/code/click-{name}' \(name, .*/{name}\.yaml", output)

    with pytest.raises(SystemExit):
        cli(["list", "--group", "docs"])
    assert "~/code/click-b: left out of the group 'docs'" in caplog.text


def test_project_file_does_not_hide_a_lost_group(
    home: pathlib.Path,
    caplog: pytest.LogCaptureFixture,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The user's two files still disagree while a project empties ``groups``."""
    write_config(
        home / ".config" / "vcspull" / "base.yaml",
        f"~/code/python/:\n  flask: {{repo: {FLASK}, groups: [web]}}\n",
    )
    project = home / "code" / "python"
    project.mkdir(parents=True)
    write_config(
        project / ".vcspull.yaml", f"./:\n  flask: {{repo: {FLASK}, groups: []}}\n"
    )
    monkeypatch.chdir(project)

    cli(["list", "--group", "web"])

    assert "flask: left out of the group 'web'" in caplog.text


def test_emptying_groups_or_a_project_file_loses_nothing(
    home: pathlib.Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """``groups: []`` says what it does, and a project file cannot take one out."""
    base = home / ".config" / "vcspull" / "base.yaml"
    write_config(
        base,
        f"~/code/python/:\n  django: {{repo: {DJANGO}, groups: [docs]}}\n",
    )
    user = home / ".vcspull.yaml"
    user.write_text(user.read_text().replace("groups: [web]", "groups: []"))
    cli(["config", "ls"])
    output = capsys.readouterr().out
    assert "4 repositories in effect." in output
    assert "groups lost" not in output

    user.unlink()
    project = home / "code" / "python"
    project.mkdir(parents=True)
    write_config(
        project / ".vcspull.yaml",
        f"./:\n  django: {{repo: {DJANGO}, groups: [web]}}\n",
    )
    monkeypatch.chdir(project)
    cli(["config", "ls"])
    output = capsys.readouterr().out
    assert "2 repositories in effect." in output
    assert "groups lost" not in output


class BadGroups(t.NamedTuple):
    """An invalid ``groups`` value and the message after the entry's name."""

    test_id: str
    value: str
    message: str


BAD_GROUPS = [
    BadGroups(
        "bare-name",
        "maintained",
        "expected a list of group names, for example groups: [maintained]",
    ),
    BadGroups(
        "number",
        "[web, 2026]",
        "item 2 was read as 2026, not as text; put the name in quotes",
    ),
    BadGroups(
        "date",
        "[2026-12-25]",
        "item 1 was read as 2026-12-25, not as text; put the name in quotes",
    ),
    BadGroups(
        "nothing",
        "[null]",
        "item 1 is not a name; expected a list of group names",
    ),
    BadGroups(
        "phrase",
        "web apps",
        "expected a list of group names, for example groups: [web]",
    ),
    BadGroups(
        "mapping-in-the-list",
        "[{web: true}]",
        "item 1 is not a name; expected a list of group names",
    ),
    BadGroups(
        "nested",
        "[[web]]",
        "item 1 is not a name; "
        "expected a list of group names, for example groups: [web]",
    ),
    BadGroups(
        "empty",
        "['']",
        "'' is not a group name; "
        "a group must start with a letter, digit, or underscore",
    ),
    BadGroups("null", "", "expected a list of group names, for example"),
    BadGroups("dot", "[.web]", "'.web' is not a group name; a group must start"),
    BadGroups("glob", "['web*']", "'web*' is not a group name; a group must"),
    BadGroups("comma", "['a,b']", "'a,b' is not a group name; a group must"),
    BadGroups("long", f"[{'a' * 256}]", f"'{'a' * 256}' is not a group name"),
    BadGroups(
        "space",
        "[web apps]",
        "'web apps' is not a group name; "
        "a group must start with a letter, digit, or underscore",
    ),
]


@pytest.mark.parametrize(
    list(BadGroups._fields),
    BAD_GROUPS,
    ids=[case.test_id for case in BAD_GROUPS],
)
def test_bad_groups_name_the_file_the_entry_and_the_fix(
    test_id: str,
    value: str,
    message: str,
    tmp_path: pathlib.Path,
) -> None:
    """A bad value stops the load, and the published schema rejects it too."""
    path = write_config(
        tmp_path / "invalid.yaml",
        f"~/code/:\n  flask:\n    repo: {FLASK}\n    groups: {value}\n",
    )
    with pytest.raises(exc.VCSPullError) as error:
        load_configs([path])

    expected = f"{path}: '~/code/' -> 'flask'.groups: {message}"
    assert str(error.value).startswith(expected)
    assert not SCHEMA.is_valid(yaml.safe_load(path.read_text()))


@pytest.mark.parametrize(
    ("content", "place"),
    [
        ("groups: {{maintained: [flask]}}\n~/code/: {{flask: {url}}}\n", "'groups'"),
        ("groups: [web]\n~/code/: {{flask: {url}}}\n", "'groups'"),
        ("~/code/: {{groups: [web], flask: {url}}}\n", "'~/code/' -> 'groups'"),
        (
            "~/code/: {{flask: {url}}}\n~/code/: {{groups: [web]}}\n",
            "'~/code/' -> 'groups'",
        ),
        (
            "~/code/: {{flask: {url}, groups: {{web: [flask]}}}}\n",
            "'~/code/' -> 'groups'",
        ),
        ("~/code/: {{flask: {url}, groups: }}\n", "'~/code/' -> 'groups'"),
    ],
    ids=[
        "mapping",
        "file",
        "workspace-root",
        "repeated-root",
        "workspace-root-mapping",
        "workspace-root-empty",
    ],
)
def test_groups_outside_an_entry_say_where_they_go(
    content: str,
    place: str,
    tmp_path: pathlib.Path,
) -> None:
    """The file did not load before either, but the message named no place."""
    path = write_config(tmp_path / "invalid.yaml", content.format(url=FLASK))
    with pytest.raises(exc.VCSPullError) as error:
        load_configs([path])

    assert str(error.value) == (
        f"{path}: {place}: groups go on each entry, next to 'repo'"
    )
    assert not SCHEMA.is_valid(yaml.safe_load(path.read_text(encoding="utf-8")))


def test_entry_with_groups_and_no_repo_is_named(tmp_path: pathlib.Path) -> None:
    """A second file cannot add a group without saying which repository it means."""
    path = write_config(
        tmp_path / "invalid.yaml",
        "~/code/:\n"
        f"  django: {{repo: {DJANGO}, groups: [web]}}\n"
        "  flask: {groups: [web]}\n",
    )
    with pytest.raises(exc.VCSPullError) as error:
        load_configs([path])

    assert str(error.value) == (
        f"{path}: '~/code/' -> 'flask': expected a 'repo' key next to 'groups'"
    )


def _groups_in(path: pathlib.Path) -> dict[str, list[str]]:
    """Return the groups each entry of one file has when it is loaded."""
    return {
        repo["name"]: repo["groups"]
        for repo in load_configs([path], warn_legacy_options=False)
        if "groups" in repo
    }


WRITERS = [
    Command("fmt", ["fmt", "--write"]),
    Command("fmt-concise", ["fmt", "--write", "--style", "concise"]),
    Command("fmt-standard", ["fmt", "--write", "--style", "standard"]),
    Command("fmt-verbose", ["fmt", "--write", "--style", "verbose"]),
    Command("migrate", ["migrate", "--write"]),
    Command("add", ["add", "~/code/ripgrep", "--url", RIPGREP, "--yes"]),
    Command(
        "add-no-merge",
        ["add", "~/code/ripgrep", "--url", RIPGREP, "--yes", "--no-merge"],
    ),
    Command("add-alias", ["add", "~/code/django", "--alias", "dj", "--yes"]),
    Command("discover", ["discover", "~/code", "--yes"]),
]


@pytest.mark.parametrize(
    list(Command._fields),
    WRITERS,
    ids=[case.test_id for case in WRITERS],
)
def test_writers_keep_groups(
    test_id: str,
    arguments: list[str],
    home: pathlib.Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Every rewrite keeps each entry's groups, in order."""
    caplog.set_level(logging.INFO)
    path = write_config(
        home / ".vcspull.yaml",
        f"""\
~/code/:
  flask: {{repo: {FLASK}, groups: [web, maintained], rev: main}}
  django: {{repo: {DJANGO}, groups: [web]}}
  click: {{repo: {CLICK}, groups: [web], alias: cli}}
""",
    )
    before = path.read_text(encoding="utf-8")
    checkout = str(home / "code" / "ripgrep")
    url = RIPGREP.removeprefix("git+")
    subprocess.run(["git", "init", "--quiet", checkout], check=True)
    subprocess.run(
        ["git", "-C", checkout, "remote", "add", "origin", url],
        check=True,
    )

    cli(arguments)

    assert path.read_text(encoding="utf-8") != before
    assert _groups_in(path) == {
        "flask": ["web", "maintained"],
        "django": ["web"],
        "click": ["web"],
    }
    # `flask` has `rev:` too, which the concise style does warn about.
    warned = re.findall(r"'(\w+)' has", "\n".join(caplog.messages))
    assert set(warned) <= {"flask"}


@pytest.mark.parametrize("owner", ["mitsuhiko", "pallets"])
def test_import_keeps_groups(owner: str, home: pathlib.Path) -> None:
    """``import --sync`` leaves groups alone, whether or not the URL changes."""

    class Forge:
        """Importer that lists one repository without a network."""

        service_name = "GitHub"

        def fetch_repos(self, options: ImportOptions) -> t.Iterator[RemoteRepo]:
            """Yield ``flask`` under its current URL."""
            yield RemoteRepo(
                name="flask",
                clone_url="https://github.com/pallets/flask.git",
                ssh_url="git@github.com:pallets/flask.git",
                html_url="https://github.com/pallets/flask",
                description=None,
                language=None,
                topics=(),
                stars=0,
                is_fork=False,
                is_archived=False,
                default_branch="main",
                owner="pallets",
            )

    path = write_config(
        home / ".vcspull.yaml",
        f"~/code/:\n  flask:\n    repo: git+git@github.com:{owner}/flask.git\n"
        "    groups: [web]\n",
    )
    _run_import(
        Forge(),
        service_name="github",
        target="pallets",
        workspace="~/code/",
        mode="org",
        language=None,
        topics=None,
        min_stars=0,
        include_archived=False,
        include_forks=False,
        limit=100,
        config_path_str=str(path),
        dry_run=False,
        yes=True,
        output_json=False,
        output_ndjson=False,
        color="never",
        sync=True,
        import_source="github:pallets",
    )

    text = path.read_text(encoding="utf-8")
    assert "pallets/flask" in text
    assert "imported_from: github:pallets" in text
    assert _groups_in(path) == {"flask": ["web"]}


def _flask_groups() -> list[str] | None:
    """Return the groups ``flask`` has once every file is merged."""
    [flask] = [repo for repo in load_scoped_configs() if repo["name"] == "flask"]
    return flask.get("groups")


@pytest.mark.parametrize("second_root", ["~/code/", "~/code", "$HOME/code/"])
def test_sections_for_one_workspace_root_add_their_groups(
    second_root: str,
    home: pathlib.Path,
) -> None:
    """Neither section is stronger, so loading and formatting keep both lists."""
    write_config(
        home / ".config" / "vcspull" / "work.yaml",
        f"~/code/:\n  flask: {{repo: {FLASK}, groups: [docs]}}\n",
    )
    path = write_config(
        home / ".vcspull.yaml",
        f"""\
~/code/:
  flask: {{repo: {FLASK}, groups: [web]}}
{second_root}:
  flask: {{repo: {FLASK}, groups: [maintained, web]}}
  django: {{repo: {DJANGO}, groups: [web]}}
""",
    )
    expected = {"flask": ["web", "maintained"], "django": ["web"]}
    assert _groups_in(path) == expected
    assert _flask_groups() == ["web", "maintained"]

    cli(["fmt", "--write"])

    [entries] = yaml.safe_load(path.read_text(encoding="utf-8")).values()
    assert {name: entry["groups"] for name, entry in entries.items()} == expected
    assert _flask_groups() == ["web", "maintained"]


@pytest.mark.parametrize("second_root", ["~/code/", "$HOME/code/"])
@pytest.mark.parametrize(
    ("first_entry", "second_entry", "conflicts"),
    [
        (FLASK, f"{{repo: {FLASK}, groups: [docs]}}", 0),
        (f"{{repo: {FLASK}, groups: [web]}}", f"{{repo: {FLASK}, groups: [docs]}}", 0),
        (FLASK, f"{{repo: {FLASK}, groups: [docs], alias: fl}}", 1),
        (FLASK, f"{{repo: {FLASK_FORK}, groups: [docs]}}", 1),
    ],
    ids=["one-states-groups", "both-state-groups", "alias-differs", "url-differs"],
)
def test_sections_conflict_only_beyond_their_groups(
    first_entry: str,
    second_entry: str,
    conflicts: int,
    second_root: str,
    home: pathlib.Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Groups add up, so a message that one entry was kept would be wrong."""
    path = write_config(
        home / ".vcspull.yaml",
        f"~/code/:\n  flask: {first_entry}\n{second_root}:\n  flask: {second_entry}\n",
    )

    cli(["fmt", "--write"])

    messages = [record.getMessage().lower() for record in caplog.records]
    assert sum("keeping" in message for message in messages) == conflicts
    text = path.read_text(encoding="utf-8")
    assert text.count("flask:") == 1
    expected = ["web", "docs"] if "groups" in first_entry else ["docs"]
    assert _groups_in(path) == {"flask": expected}


@pytest.mark.parametrize(
    "command",
    ["fmt --write --no-merge", "discover ~/code --yes --no-merge"],
    ids=["fmt", "discover"],
)
def test_unmerged_sections_keep_their_groups(command: str, home: pathlib.Path) -> None:
    """``--no-merge`` writes both sections back, each entry with its own groups."""
    path = write_config(
        home / ".vcspull.yaml",
        f"""\
~/code/:
  flask: {{url: {FLASK}, groups: [web]}}
~/code/:
  flask: {{url: {FLASK}, groups: [docs]}}
  django: {{url: {DJANGO}, groups: [web]}}
""",
    )
    checkout = str(home / "code" / "ripgrep")
    subprocess.run(["git", "init", "--quiet", checkout], check=True)
    _git(pathlib.Path(checkout), "remote", "add", "origin", RIPGREP[len("git+") :])
    before = path.read_text(encoding="utf-8")

    cli(command.split())

    text = path.read_text(encoding="utf-8")
    assert text != before
    assert text.count("~/code/:\n") == 2
    assert text.count("groups:") == 3
    assert _groups_in(path) == {"flask": ["web", "docs"], "django": ["web"]}


@pytest.mark.parametrize("second_root", ["~/code/", "$HOME/code/"])
@pytest.mark.parametrize(
    "second_wins", [True, False], ids=["second-wins", "first-wins"]
)
def test_groups_keep_the_order_of_the_file(
    second_wins: bool,
    second_root: str,
    home: pathlib.Path,
) -> None:
    """Which section wins the entry does not change the order of its groups."""
    extra = "options: {pin: true}" if second_wins else "alias: fl"
    path = write_config(
        home / ".vcspull.yaml",
        f"""\
~/code/:
  flask: {{repo: {FLASK}, groups: [web]}}
{second_root}:
  flask: {{repo: {FLASK}, groups: [docs], {extra}}}
""",
    )
    assert _groups_in(path) == {"flask": ["web", "docs"]}

    cli(["fmt", "--write"])

    assert _groups_in(path) == {"flask": ["web", "docs"]}
    # A repeated root keeps the first entry unless a later one is pinned; two
    # spellings of a root keep the last. Either way it is the one in use.
    kept = second_wins or second_root != "~/code/"
    assert (extra.split()[0] in path.read_text(encoding="utf-8")) is kept


def test_pinned_section_keeps_the_groups_it_displaces(home: pathlib.Path) -> None:
    """A later pinned entry wins, and its silence about groups removes none."""
    path = write_config(
        home / ".vcspull.yaml",
        f"""\
~/code/:
  flask: {{repo: {FLASK}, groups: [web]}}
~/code/:
  flask: {{repo: {FLASK}, options: {{pin: true}}}}
""",
    )
    assert _groups_in(path) == {"flask": ["web"]}

    cli(["fmt", "--write"])

    assert _groups_in(path) == {"flask": ["web"]}
    assert "pin: true" in path.read_text(encoding="utf-8")


@pytest.mark.parametrize("second_root", ["~/code/", "$HOME/code/"])
@pytest.mark.parametrize(
    ("first", "second"),
    [
        ("", ", groups: []"),
        (", groups: []", ""),
        ("", ", groups: [docs]"),
        (", groups: [docs]", ""),
    ],
    ids=["empty-last", "empty-first", "stated-last", "stated-first"],
)
def test_groups_stated_in_one_section_replace_a_weaker_file(
    first: str,
    second: str,
    second_root: str,
    home: pathlib.Path,
) -> None:
    """The order of the sections and the spelling of the root do not matter."""
    write_config(
        home / ".config" / "vcspull" / "work.yaml",
        f"~/code/:\n  flask: {{repo: {FLASK}, groups: [web]}}\n",
    )
    write_config(
        home / ".vcspull.yaml",
        f"~/code/:\n  flask: {{repo: {FLASK}{first}}}\n"
        f"{second_root}:\n  flask: {{repo: {FLASK}{second}}}\n",
    )
    expected = ["docs"] if "docs" in first + second else []

    assert _flask_groups() == expected

    cli(["fmt", "--write"])

    assert _flask_groups() == expected


@pytest.mark.parametrize(("first", "second"), [("web", "[docs]"), ("[docs]", "web")])
def test_fmt_keeps_groups_of_a_section_it_cannot_read(
    first: str,
    second: str,
    home: pathlib.Path,
) -> None:
    """``fmt`` does not validate, so a name written without a list survives."""
    path = write_config(
        home / ".vcspull.yaml",
        f"""\
~/code/:
  flask: {{repo: {FLASK}, groups: {first}}}
~/code/:
  flask: {{repo: {FLASK}, groups: {second}}}
""",
    )
    cli(["fmt", "--write"])

    assert sorted(_groups_in(path)["flask"]) == ["docs", "web"]


def test_fmt_keeps_a_group_that_is_not_a_name(home: pathlib.Path) -> None:
    """Merging sections neither fails on the value nor hides it from the loader."""
    path = write_config(
        home / ".vcspull.yaml",
        f"""\
~/code/:
  flask: {{repo: {FLASK}, groups: [[web]]}}
~/code/:
  flask: {{repo: {FLASK}, groups: [docs]}}
""",
    )
    cli(["fmt", "--write"])

    (entries,) = yaml.safe_load(path.read_text(encoding="utf-8")).values()
    assert entries["flask"]["groups"] == [["web"], "docs"]


@pytest.mark.parametrize(
    "command",
    ["list d", "status d", "sync --dry-run d", "worktree list d", "search alias:^d$"],
)
@pytest.mark.parametrize(
    ("options", "holders"),
    [
        ("", ["a", "b", "c"]),
        ("--workspace ~/a/", []),
        ("--group one", []),
        ("--group two", ["b", "c"]),
        ("--group two --workspace ~/a/", []),
        ("--group two --group one --workspace ~/[ab]/", ["a", "b"]),
    ],
)
def test_alias_is_shared_only_among_what_the_options_leave(
    command: str,
    options: str,
    holders: list[str],
    home: pathlib.Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """The warning counted entries that ``--workspace`` or ``--group`` left out."""
    entries = "".join(
        f"~/{root}/:\n  {name}: {{repo: {FLASK}, alias: d, groups: [{group}]}}\n"
        for root, name, group in [
            ("a", "x", "one"),
            ("b", "y", "two"),
            ("c", "z", "two"),
        ]
    )
    path = write_config(home / "repos.yaml", entries)

    cli([*command.split(), *options.split(), "--file", str(path)])

    error = capsys.readouterr().err
    assert ("'d' is shared by" in error) == bool(holders)
    if holders:
        assert f"'d' is shared by {len(holders)} entries" in error
    assert re.findall(r"^    '~/(\w)/", error, re.MULTILINE) == holders
