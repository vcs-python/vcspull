"""Tests for ``vcspull facts``."""

from __future__ import annotations

import dataclasses
import io
import json
import logging
import pathlib
import re
import sys
import textwrap
import typing as t

import pytest
import yaml

from tests.helpers import write_config
from vcspull._internal.machine import Machine
from vcspull.cli import cli
from vcspull.cli.facts import FACT_NAMES
from vcspull.config import load_configs
from vcspull.validator import CONDITIONS

FLASK = "git+https://github.com/pallets/flask.git"
DJANGO = "git+https://github.com/django/django.git"
SECRET = "sentinel-that-must-not-be-printed"
WORKSTATION = Machine(
    env={"VCSPULL_ROLE": "work"},
    hostname="workstation-2",
    username="ana",
    unix_groups=frozenset({"docker", "ana"}),
)
"""A machine to print, so no test depends on the one it runs on."""


@pytest.fixture
def home(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> pathlib.Path:
    """Return a home of its own, which is also the working directory."""
    home = tmp_path / "home"
    (home / ".config" / "vcspull").mkdir(parents=True)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(home / ".config"))
    for name in ("VCSPULL_CONFIGDIR", "VCSPULL_NO_PROJECT", "VCSPULL_CEILING_PATHS"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.chdir(home)
    return home


def _on(monkeypatch: pytest.MonkeyPatch, machine: Machine) -> None:
    """Run ``vcspull facts`` on *machine*; only the reading of it is replaced."""
    monkeypatch.setattr("vcspull.cli.facts.read_machine", lambda: machine)


def _run(capsys: pytest.CaptureFixture[str], *argv: str) -> tuple[object, str, str]:
    """Return the exit status, standard output, and standard error of *argv*."""
    status: object = 0
    try:
        cli(list(argv))
    except SystemExit as error:
        status = error.code
    captured = capsys.readouterr()
    return status, captured.out, captured.err


def _entry(name: str, conditions: str, root: str = "~/code/") -> str:
    """Return a file with one entry that compares ``env`` with *conditions*."""
    return f"{root}:\n  {name}: {{repo: {FLASK}, if: {{env: {conditions}}}}}\n"


def _pasted(lines: str) -> str:
    """Return a file whose entry has *lines* under ``if:``."""
    return (
        f"~/code/:\n  flask:\n    repo: {FLASK}\n    if:\n"
        f"{textwrap.indent(lines, ' ' * 6)}"
    )


def _applies(tmp_path: pathlib.Path, lines: str, machine: Machine) -> bool:
    """Return whether an entry with *lines* under ``if:`` applies on *machine*."""
    path = write_config(tmp_path / "pasted.yaml", _pasted(lines))
    [repo] = load_configs([path], machine=machine)
    return "skip_reason" not in repo


def test_facts_are_the_keys_an_entry_can_compare() -> None:
    """A new condition needs a fact of the same name."""
    assert sorted(FACT_NAMES) == sorted(CONDITIONS)


def test_facts_prints_yaml_named_like_the_keys_of_if(
    home: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Groups are sorted, and variables are comments that say if they are set."""
    _on(monkeypatch, WORKSTATION)
    write_config(home / ".vcspull.yaml", _entry("flask", "{VCSPULL_ROLE: x, CI: x}"))

    status, out, err = _run(capsys, "facts")

    assert (status, err) == (0, "")
    assert out.splitlines() == [
        "hostname: workstation-2",
        "username: ana",
        "unix_group: [ana, docker]",
        "# env: CI is not set",
        "# env: VCSPULL_ROLE is set",
    ]


class Awkward(t.NamedTuple):
    """Facts that YAML or a glob would read as something else."""

    test_id: str
    hostname: str
    username: str
    groups: tuple[str, ...]


AWKWARD = [
    Awkward("booleans", "on", "yes", ("off", "true")),
    Awkward("numbers", "123", "0x1F", ("1.5", "10:30")),
    Awkward("null-and-date", "null", "~", ("2024-01-01", "=")),
    Awkward("yaml-syntax", "a: b", "- ana", ("a, b", "[x]", "{y}", "#z")),
    Awkward("glob", "host[1]", "a?c", ("*", "x[*]?")),
    Awkward("spaces-and-unicode", "Büro", " ana ", ("domain users", "café")),
    Awkward("long", "h" * 100, "ana", tuple(f"group-{n:02}" for n in range(30))),
]


@pytest.mark.parametrize(
    list(Awkward._fields), AWKWARD, ids=[case.test_id for case in AWKWARD]
)
def test_facts_paste_under_if_and_match_the_machine(
    test_id: str,
    hostname: str,
    username: str,
    groups: tuple[str, ...],
    home: pathlib.Path,
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """The whole output, or any one line of it, matches the machine it is from."""
    machine = Machine(
        env={}, hostname=hostname, username=username, unix_groups=frozenset(groups)
    )
    _on(monkeypatch, machine)
    elsewhere = Machine(env={}, hostname="-", username="-", unix_groups=frozenset())

    status, out, err = _run(capsys, "facts")

    assert (status, err) == (0, "")
    lines = out.splitlines(keepends=True)
    assert [line.partition(":")[0] for line in lines] == [
        "hostname",
        "username",
        "unix_group",
    ]
    for pasted in (out, *lines):
        assert _applies(tmp_path, pasted, machine), pasted
        assert not _applies(tmp_path, pasted, elsewhere), pasted


def test_facts_of_this_machine_paste_into_a_condition_that_applies(
    home: pathlib.Path,
    tmp_path: pathlib.Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """``list`` reads the machine as ``facts`` does."""
    _status, out, _err = _run(capsys, "facts")
    path = write_config(tmp_path / "pasted.yaml", _pasted(out))

    status, listed, err = _run(capsys, "list", "--file", str(path))

    assert (status, err) == (0, "")
    assert "skipped" not in listed


class Lacking(t.NamedTuple):
    """A machine that lacks facts, and what stands in their place."""

    test_id: str
    machine: Machine
    lines: list[str]


LACKING = [
    Lacking(
        "windows",
        Machine(env={}, hostname="desk", username="ana", unix_groups=None),
        [
            "hostname: desk",
            "username: ana",
            "# unix_group: this system has no Unix groups",
        ],
    ),
    Lacking(
        "nameless",
        Machine(env={}, hostname="", username="", unix_groups=frozenset()),
        [
            "# hostname: this machine has no hostname",
            "# username: the username cannot be found",
            "# unix_group: not in any Unix group",
        ],
    ),
]


@pytest.mark.parametrize(
    list(Lacking._fields), LACKING, ids=[case.test_id for case in LACKING]
)
def test_facts_says_what_this_machine_lacks(
    test_id: str,
    machine: Machine,
    lines: list[str],
    home: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """A comment is still YAML, and pastes to no condition."""
    _on(monkeypatch, machine)

    status, out, _err = _run(capsys, "facts")

    assert status == 0
    assert out.splitlines() == lines
    assert list(yaml.safe_load(out) or {}) == [
        line.partition(":")[0] for line in lines if not line.startswith("#")
    ]


def test_facts_names_every_variable_that_a_condition_compares(
    home: pathlib.Path,
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Skipped, replaced, and dropped definitions count; refused files do not."""
    _on(monkeypatch, dataclasses.replace(WORKSTATION, env={"CI": ""}))
    config_dir = home / ".config" / "vcspull"
    write_config(config_dir / "base.yaml", _entry("flask", "{REPLACED: x}"))
    write_config(
        config_dir / "extra.json",
        json.dumps(
            {
                "~/json/": {
                    "flask": {"repo": FLASK, "if": {"env": {"JSON": "x", "CI": "x"}}}
                }
            }
        ),
    )
    write_config(
        home / ".vcspull.yaml",
        f"~/code/:\n  flask: {FLASK}\n"
        f"  django: {{repo: {DJANGO}, if: {{hostname: nowhere, "
        "env: {SKIPPED: x, CI: x}}}\n"
        f"~/code/:\n  flask: {{repo: {DJANGO}, if: {{env: {{DROPPED: x}}}}}}\n",
    )
    project = home / "work" / "proj"
    project.mkdir(parents=True)
    write_config(
        home / "work" / ".vcspull.yaml", _entry("flask", "{OF_PROJECT: x}", "./")
    )
    outside = write_config(
        tmp_path / "outside.yaml", _entry("flask", "{LINKED: x}", "./")
    )
    (project / ".vcspull.yaml").symlink_to(outside)
    monkeypatch.chdir(project)

    status, out, err = _run(capsys, "facts", "env")

    assert status == 0
    assert out.splitlines() == [
        "CI: set",
        "DROPPED: not set",
        "JSON: not set",
        "REPLACED: not set",
        "SKIPPED: not set",
    ]
    of_env, of_path = err.splitlines()
    assert of_env.startswith(
        "skipping ~/work/.vcspull.yaml: project configs cannot use if.env, "
    )
    assert of_path.startswith(
        "skipping ~/work/proj/.vcspull.yaml: project configs cannot target paths "
    )


def test_facts_keeps_an_odd_variable_name_on_its_line(
    home: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """A line break in a name would end the comment and break the YAML."""
    _on(monkeypatch, WORKSTATION)
    write_config(home / ".vcspull.yaml", _entry("flask", '{"A\\nhostname": x}'))

    _status, out, _err = _run(capsys, "facts")

    assert out.splitlines()[-1] == "# env: 'A\\nhostname' is not set"
    assert yaml.safe_load(out)["hostname"] == "workstation-2"


@pytest.mark.parametrize(
    "argv",
    [
        "facts",
        "facts env",
        "facts hostname",
        "facts --json",
        "facts --ndjson",
        "facts env --json",
        "facts env --ndjson",
        "facts --color always",
        "facts --file .vcspull.yaml",
        "facts --file broken.yaml",
        "facts --file missing.yaml",
    ],
)
def test_facts_never_prints_the_value_of_a_variable(
    argv: str,
    home: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Not in the output, an error, a warning, or a debug message."""
    monkeypatch.setenv("API_TOKEN", SECRET)
    write_config(home / ".vcspull.yaml", _entry("flask", "{API_TOKEN: 'a*'}"))
    write_config(home / ".config" / "vcspull" / "broken.yaml", "a: [\n")
    write_config(home / "broken.yaml", "a: [\n")

    with caplog.at_level(logging.DEBUG):
        _status, out, err = _run(capsys, "--log-level", "debug", *argv.split())

    assert SECRET not in out + err
    assert not [
        record
        for record in caplog.records
        if SECRET in record.getMessage() or SECRET in str(record.exc_info)
    ]
    if argv.startswith("facts env"):
        assert "API_TOKEN" in out


class Bare(t.NamedTuple):
    """What ``vcspull facts NAME`` prints."""

    test_id: str
    name: str
    output: str


BARE = [
    Bare("hostname", "hostname", "on\n"),
    Bare("username", "username", "ana[1]\n"),
    Bare("unix-group", "unix_group", "123\nana\n"),
    Bare("env", "env", "CI: not set\nVCSPULL_ROLE: set\n"),
]


@pytest.mark.parametrize(list(Bare._fields), BARE, ids=[case.test_id for case in BARE])
def test_facts_name_prints_the_bare_value(
    test_id: str,
    name: str,
    output: str,
    home: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """A script gets the value as it is, without quotes or escapes."""
    _on(
        monkeypatch,
        Machine(
            env={"VCSPULL_ROLE": "work"},
            hostname="on",
            username="ana[1]",
            unix_groups=frozenset({"ana", "123"}),
        ),
    )
    write_config(home / ".vcspull.yaml", _entry("flask", "{VCSPULL_ROLE: x, CI: x}"))

    assert _run(capsys, "facts", name, "--color", "always") == (0, output, "")


class Nothing(t.NamedTuple):
    """A fact with no value, and the reason on standard error."""

    test_id: str
    name: str
    groups: frozenset[str] | None
    reason: str


NOTHING = [
    Nothing("hostname", "hostname", None, "this machine has no hostname"),
    Nothing("username", "username", None, "the username cannot be found"),
    Nothing("windows", "unix_group", None, "this system has no Unix groups"),
    Nothing("no-group", "unix_group", frozenset(), "not in any Unix group"),
    Nothing("env", "env", None, "no condition compares an environment variable"),
]


@pytest.mark.parametrize(
    list(Nothing._fields), NOTHING, ids=[case.test_id for case in NOTHING]
)
def test_facts_name_without_a_value_exits_1(
    test_id: str,
    name: str,
    groups: frozenset[str] | None,
    reason: str,
    home: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Nothing to print is a failure, as for ``git config --get``."""
    _on(monkeypatch, Machine(env={}, hostname="", username="", unix_groups=groups))

    assert _run(capsys, "facts", name) == (1, "", f"vcspull: {reason}\n")


def test_facts_takes_only_the_names_of_the_keys(
    home: pathlib.Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Another name is a usage error."""
    status, out, err = _run(capsys, "facts", "os")

    assert (status, out) == (2, "")
    assert "argument NAME: invalid choice: 'os'" in err


EVERYTHING = {
    "hostname": "workstation-2",
    "username": "ana",
    "unix_group": ["ana", "docker"],
    "env": {"CI": False, "VCSPULL_ROLE": True},
}


class Json(t.NamedTuple):
    """A JSON mode, and what it prints."""

    test_id: str
    argv: str
    output: str


JSON = [
    Json("json", "--json", json.dumps(EVERYTHING, indent=2)),
    Json("ndjson", "--ndjson", json.dumps(EVERYTHING)),
    Json("both", "--json --ndjson", json.dumps(EVERYTHING)),
    Json("name", "hostname --json", '{\n  "hostname": "workstation-2"\n}'),
    Json("name-first", "--ndjson unix_group", '{"unix_group": ["ana", "docker"]}'),
    Json("env", "env --ndjson", '{"env": {"CI": false, "VCSPULL_ROLE": true}}'),
]


@pytest.mark.parametrize(list(Json._fields), JSON, ids=[case.test_id for case in JSON])
def test_facts_json_is_one_object(
    test_id: str,
    argv: str,
    output: str,
    home: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """``--ndjson`` is the object of ``--json`` on one line."""
    _on(monkeypatch, WORKSTATION)
    write_config(home / ".vcspull.yaml", _entry("flask", "{VCSPULL_ROLE: x, CI: x}"))

    assert _run(capsys, "facts", *argv.split()) == (0, f"{output}\n", "")


def test_facts_json_has_null_for_what_this_machine_lacks(
    home: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """A script reads the key, not a comment; no variable is an empty object."""
    _on(monkeypatch, Machine(env={}, hostname="", username="", unix_groups=None))

    assert _run(capsys, "facts", "--ndjson") == (
        0,
        '{"hostname": null, "username": null, "unix_group": null, "env": {}}\n',
        "",
    )
    assert _run(capsys, "facts", "unix_group", "--ndjson") == (
        0,
        '{"unix_group": null}\n',
        "",
    )


class Broken(t.NamedTuple):
    """A file that cannot be used, and the reason the warning gives."""

    test_id: str
    filename: str
    content: bytes
    reason: str


BROKEN = [
    Broken("yaml", "broken.yaml", b"a: [\n", "invalid YAML at line 2, column 1: "),
    Broken("json", "broken.json", b"{", "invalid JSON: "),
    Broken("encoding", "broken.yaml", b"\xff", "not UTF-8 text"),
    Broken("shape", "broken.yaml", b"- a\n", "expected workspace roots such as "),
    Broken(
        "condition",
        "broken.yaml",
        b"~/c/:\n  a: {repo: git+https://e.com/a, if: {host: x, env: {NO: x}}}\n",
        "'~/c/' -> 'a'.if.host: unknown condition; ",
    ),
]


@pytest.mark.parametrize(
    list(Broken._fields), BROKEN, ids=[case.test_id for case in BROKEN]
)
@pytest.mark.parametrize("explicit", [False, True], ids=["stack", "file"])
def test_facts_works_when_a_file_cannot_be_used(
    explicit: bool,
    test_id: str,
    filename: str,
    content: bytes,
    reason: str,
    home: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """The facts are printed, the file is named, and the other files count."""
    _on(monkeypatch, WORKSTATION)
    broken = home / ".config" / "vcspull" / filename
    broken.write_bytes(content)
    write_config(home / ".vcspull.yaml", _entry("flask", "{VCSPULL_ROLE: x}"))
    argv = ["facts", "--file", str(broken)] if explicit else ["facts"]

    status, out, err = _run(capsys, *argv)

    assert status == 0
    assert out.startswith("hostname: workstation-2\nusername: ana\n")
    assert ("# env: VCSPULL_ROLE is set\n" in out) is not explicit
    assert "NO" not in out
    [warning] = err.splitlines()
    assert warning.startswith(
        f"~/.config/vcspull/{filename} could not be read ({reason}"
    )
    assert warning.endswith("); variables in its conditions are not listed")

    status, out, err = _run(capsys, *argv, "--json")

    assert (status, err) == (0, "")
    assert json.loads(out)["hostname"] == "workstation-2"


@pytest.mark.parametrize("fact", ["hostname", "username", "unix_group"])
def test_facts_of_the_machine_need_no_configuration(
    fact: str,
    home: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """A script that asks for one value is not told about a broken file."""
    _on(monkeypatch, WORKSTATION)
    write_config(home / ".vcspull.yaml", "~/code/: [\n")

    status, out, err = _run(capsys, "facts", fact)

    assert (status, err) == (0, "")
    assert out


def test_facts_works_with_two_home_files(
    home: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Which files are in effect is unknown, but the machine is not."""
    _on(monkeypatch, WORKSTATION)
    write_config(home / ".vcspull.yaml", "{}\n")
    write_config(home / ".vcspull.json", "{}\n")

    status, out, err = _run(capsys, "facts")

    assert status == 0
    assert out.startswith("hostname: workstation-2\n")
    assert err == (
        "found both ~/.vcspull.yaml and ~/.vcspull.json; merge them into one, or "
        "pass one with --file; variables in conditions are not listed\n"
    )
    assert _run(capsys, "facts", "--ndjson")[::2] == (0, "")


def test_facts_works_without_configuration(
    home: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """A first condition is written before there is anything to warn about."""
    _on(monkeypatch, WORKSTATION)

    assert _run(capsys, "facts") == (
        0,
        "hostname: workstation-2\nusername: ana\nunix_group: [ana, docker]\n",
        "",
    )


class Missing(t.NamedTuple):
    """An explicit file that does not exist."""

    test_id: str
    argv: str
    error: str


MISSING = [
    Missing("yaml", "facts -f no.yaml", "no.yaml: No such file or directory"),
    Missing("json", "facts --json -f no.yaml", "no.yaml: No such file or directory"),
    Missing("name", "facts hostname -f no.yaml", "no.yaml: No such file or directory"),
    Missing("suffix", "facts -f a.txt", "a.txt: expected a .yaml, .yml, or .json file"),
    Missing("home", "facts -f ~/no.yaml", "~/no.yaml: No such file or directory"),
]


@pytest.mark.parametrize(
    list(Missing._fields), MISSING, ids=[case.test_id for case in MISSING]
)
def test_facts_missing_file_is_an_error(
    test_id: str,
    argv: str,
    error: str,
    home: pathlib.Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """``--file`` with a typo fails as it does for ``list``."""
    assert _run(capsys, *argv.split()) == (1, "", f"vcspull: {error}\n")


def test_facts_file_replaces_the_stack(
    home: pathlib.Path,
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Only its variables are named, also if a project could not use them."""
    _on(monkeypatch, WORKSTATION)
    write_config(home / ".vcspull.yaml", _entry("flask", "{OF_HOME: x}"))
    write_config(tmp_path / "server.yaml", _entry("flask", "{OF_FILE: x}"))
    monkeypatch.setenv("DOTFILES", str(tmp_path))

    for spelling in ("--file", "-f"):
        assert _run(capsys, "facts", "env", spelling, "$DOTFILES/server.yaml") == (
            0,
            "OF_FILE: not set\n",
            "",
        )


@pytest.mark.parametrize(
    "argv",
    ["--no-project facts", "facts --no-project"],
    ids=["before", "after"],
)
def test_facts_no_project_leaves_project_files_unread(
    argv: str,
    home: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """A project file that would be warned about is not looked at."""
    project = home / "work"
    project.mkdir()
    write_config(project / ".vcspull.yaml", "a: [\n")
    monkeypatch.chdir(project)

    _status, _out, err = _run(capsys, "facts")
    assert err.startswith("~/work/.vcspull.yaml could not be read (")

    status, _out, err = _run(capsys, *argv.split())
    assert (status, err) == (0, "")


class _Terminal(io.StringIO):
    """A text stream that says it is a terminal."""

    def isatty(self) -> bool:
        """Return ``True``, as a terminal does."""
        return True


class Color(t.NamedTuple):
    """A ``--color`` choice, where the output goes, and whether it is colored."""

    test_id: str
    argv: str
    terminal: bool
    no_color: bool
    colored: bool


COLORS = [
    Color("terminal", "facts", True, False, True),
    Color("pipe", "facts", False, False, False),
    Color("no-color", "facts", True, True, False),
    Color("never", "facts --color never", True, False, False),
    Color("always", "facts --color always", False, True, True),
]


@pytest.mark.parametrize(
    list(Color._fields), COLORS, ids=[case.test_id for case in COLORS]
)
def test_facts_colors_only_where_asked(
    test_id: str,
    argv: str,
    terminal: bool,
    no_color: bool,
    colored: bool,
    home: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Without its colors the output is the same YAML."""
    _on(monkeypatch, WORKSTATION)
    write_config(home / ".vcspull.yaml", _entry("flask", "{VCSPULL_ROLE: x}"))
    monkeypatch.delenv("NO_COLOR", raising=False)
    if no_color:
        monkeypatch.setenv("NO_COLOR", "1")
    stdout = _Terminal() if terminal else io.StringIO()
    monkeypatch.setattr(sys, "stdout", stdout)

    cli(argv.split())

    output = stdout.getvalue()
    assert ("\x1b[" in output) is colored
    assert re.sub(r"\x1b\[[0-9;]*m", "", output) == (
        "hostname: workstation-2\n"
        "username: ana\n"
        "unix_group: [ana, docker]\n"
        "# env: VCSPULL_ROLE is set\n"
    )


class Help(t.NamedTuple):
    """A way to ask for help, and lines the answer has."""

    test_id: str
    argv: list[str]
    lines: list[str]


HELP = [
    Help("command", ["facts", "--help"], ["examples:", "  vcspull facts hostname"]),
    Help("root", [], ["facts examples:", "  vcspull facts hostname"]),
]


@pytest.mark.parametrize(list(Help._fields), HELP, ids=[case.test_id for case in HELP])
def test_facts_help_shows_examples(
    test_id: str,
    argv: list[str],
    lines: list[str],
    home: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """``vcspull facts --help`` and plain ``vcspull`` show how to call it."""
    monkeypatch.setenv("NO_COLOR", "1")

    _status, out, _err = _run(capsys, *argv)

    assert set(lines) <= set(out.splitlines())
