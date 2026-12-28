"""Tests for ``if:`` conditions on repository entries."""

from __future__ import annotations

import contextlib
import dataclasses
import json
import logging
import pathlib
import re
import subprocess
import sys
import textwrap
import typing as t

import jsonschema
import pytest
import yaml

from tests.helpers import write_config
from vcspull import config, exc
from vcspull._internal.machine import Machine
from vcspull._internal.remotes import ImportOptions, RemoteRepo
from vcspull.cli import cli
from vcspull.cli.import_cmd._common import _run_import
from vcspull.config import in_active_stack, load_configs, load_scoped_configs

FLASK = "git+https://github.com/pallets/flask.git"
DJANGO = "git+https://github.com/django/django.git"
RIPGREP = "git+https://github.com/BurntSushi/ripgrep.git"
ROOT = pathlib.Path(__file__).parents[1]
SCHEMA = jsonschema.Draft202012Validator(
    json.loads((ROOT / "docs/_static/schemas/vcspull.schema.json").read_text())
)
CONDITIONS = list(SCHEMA.schema["$defs"]["ConditionsDict"]["properties"])
RESERVED = ["if", *CONDITIONS]
ADVICE = "conditions go under 'if', on an entry or at the top of the file"
LAPTOP = Machine(
    env={"ROLE": "web", "EMPTY": ""},
    hostname="Laptop.local",
    username="ana",
    unix_groups=frozenset({"ana", "docker"}),
)
"""A machine to compare with, so no test depends on the one it runs on."""


@pytest.fixture
def home(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> pathlib.Path:
    """Return a home of its own, used by the user ``ana``."""
    home = tmp_path / "home"
    (home / ".config" / "vcspull").mkdir(parents=True)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(home / ".config"))
    monkeypatch.setenv("LOGNAME", "ana")
    for name in ("VCSPULL_CONFIGDIR", "VCSPULL_NO_PROJECT", "VCSPULL_ROLE"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.chdir(home)
    return home


@pytest.fixture
def remote(tmp_path: pathlib.Path) -> pathlib.Path:
    """Return a Git repository with one commit under two tags."""
    path = tmp_path / "remote"
    subprocess.run(["git", "init", "--quiet", str(path)], check=True)
    for command in (
        ["commit", "--quiet", "--allow-empty", "--message", "first"],
        ["tag", "3.0.0"],
        ["tag", "3.1.0"],
    ):
        subprocess.run(["git", "-C", str(path), *command], check=True)
    return path


def _reason(
    conditions: str, tmp_path: pathlib.Path, machine: Machine = LAPTOP
) -> str | None:
    """Return why an entry with these *conditions* in YAML is skipped."""
    path = write_config(
        tmp_path / "repos.yaml",
        f"~/code/:\n  flask: {{repo: {FLASK}, if: {conditions}}}\n",
    )
    [repo] = load_configs([path], machine=machine)
    return repo.get("skip_reason")


class Comparison(t.NamedTuple):
    """An ``if:`` value and why ``LAPTOP`` does not meet it, if so."""

    test_id: str
    conditions: str
    reason: str | None


COMPARISONS = [
    Comparison("exact", "{username: ana}", None),
    Comparison("glob", "{hostname: 'laptop*'}", None),
    Comparison(
        "whole-value",
        "{hostname: laptop}",
        "hostname 'Laptop.local' does not match 'laptop'",
    ),
    Comparison("hostname-ignores-case", "{hostname: LAPTOP.local}", None),
    Comparison(
        "username-keeps-case",
        "{username: Ana}",
        "username 'ana' does not match 'Ana'",
    ),
    Comparison("negated-set", "{username: '[!w]*'}", None),
    Comparison(
        "caret-is-ordinary",
        "{username: '[^w]*'}",
        "username 'ana' does not match '[^w]*'",
    ),
    Comparison("list-any", "{username: [root, ana]}", None),
    Comparison(
        "list-none",
        "{hostname: [Web-*, db-*]}",
        "hostname 'Laptop.local' does not match 'Web-*' or 'db-*'",
    ),
    Comparison("every-key", "{username: ana, unix_group: docker}", None),
    Comparison(
        "one-key-fails",
        "{username: ana, unix_group: wheel}",
        "not in the Unix group 'wheel'",
    ),
    Comparison(
        "group-keeps-case",
        "{unix_group: Docker}",
        "not in the Unix group 'Docker'",
    ),
    Comparison(
        "each-failure-is-named",
        "{username: root, env: {ROLE: db}}",
        "env ROLE does not match 'db'; username 'ana' does not match 'root'",
    ),
    Comparison("env", "{env: {ROLE: [web, all]}}", None),
    Comparison("env-keeps-case", "{env: {ROLE: WEB}}", "env ROLE does not match 'WEB'"),
    Comparison("env-any-value", "{env: {ROLE: '*', EMPTY: '*'}}", None),
    Comparison(
        "env-every-name",
        "{env: {ROLE: web, CI: '*'}}",
        "env CI is not set",
    ),
]


@pytest.mark.parametrize(
    list(Comparison._fields),
    COMPARISONS,
    ids=[case.test_id for case in COMPARISONS],
)
def test_condition_is_compared_with_the_machine(
    test_id: str,
    conditions: str,
    reason: str | None,
    tmp_path: pathlib.Path,
) -> None:
    """Every key must match, any pattern in a list may, and the reason says which."""
    assert _reason(conditions, tmp_path) == reason


def test_unix_group_never_matches_without_unix_groups(tmp_path: pathlib.Path) -> None:
    """A system without groups cannot meet the condition, whatever the pattern."""
    windows = dataclasses.replace(LAPTOP, unix_groups=None)

    assert (
        _reason("{unix_group: '*'}", tmp_path, windows)
        == "this system has no Unix groups"
    )


class BadConditions(t.NamedTuple):
    """An invalid ``if:`` and the message after the entry's name."""

    test_id: str
    conditions: str
    message: str


BAD_CONDITIONS = [
    BadConditions(
        "unknown-key",
        "{host: laptop}",
        ".host: unknown condition; expected one of env, hostname, username, unix_group",
    ),
    BadConditions("empty", "{}", ": expected a mapping such as {hostname: laptop}, "),
    BadConditions(
        "empty-env",
        "{env: {}}",
        ".env: expected variable names with their values, ",
    ),
    BadConditions(
        "null", "{hostname: }", ".hostname: expected a pattern or a list of "
    ),
    BadConditions(
        "text", "laptop", ": expected a mapping such as {hostname: laptop}, "
    ),
    BadConditions(
        "expression",
        "hostname == 'laptop'",
        ": expected a mapping such as {hostname: laptop}, not an expression; "
        "it takes one or more of env, hostname, username, unix_group",
    ),
    BadConditions(
        "boolean",
        "{env: {CI: true}}",
        ".env.CI: read as True, not as text; put the value in quotes, "
        "or use '*' to accept any value",
    ),
    BadConditions(
        "number-in-list",
        "{username: [ana, 7]}",
        ".username: read as 7, not as text; put the value in quotes",
    ),
    BadConditions(
        "empty-list",
        "{hostname: []}",
        ".hostname: expected a pattern or a list of patterns",
    ),
    BadConditions(
        "negation",
        "{hostname: {not: laptop}}",
        ".hostname: expected a pattern or a list of patterns",
    ),
    BadConditions(
        "env-text",
        "{env: CI}",
        ".env: expected variable names with their values, "
        "for example env: {VCSPULL_ROLE: web}",
    ),
    BadConditions("env-name", "{env: {A=B: x}}", ".env: 'A=B' is not a variable name"),
    BadConditions("env-no-name", "{env: {'': x}}", ".env: '' is not a variable name"),
]


@pytest.mark.parametrize(
    list(BadConditions._fields),
    BAD_CONDITIONS,
    ids=[case.test_id for case in BAD_CONDITIONS],
)
def test_bad_condition_names_the_file_the_entry_and_the_fix(
    test_id: str,
    conditions: str,
    message: str,
    tmp_path: pathlib.Path,
) -> None:
    """A condition that cannot be read stops the load, and fails the schema."""
    with pytest.raises(exc.VCSPullError) as error:
        _reason(conditions, tmp_path)

    path = tmp_path / "repos.yaml"
    assert str(error.value).startswith(f"{path}: '~/code/' -> 'flask'.if{message}")
    assert not SCHEMA.is_valid(yaml.safe_load(path.read_text(encoding="utf-8")))


@pytest.mark.parametrize(
    ("key", "hint"),
    [
        ("hostname", "; conditions go under 'if'"),
        ("group", "; did you mean 'groups'?"),
        ("colour", ""),
    ],
)
def test_unknown_key_says_what_to_write(
    key: str, hint: str, tmp_path: pathlib.Path
) -> None:
    """An entry has no key called ``hostname``, but it has a place for one."""
    path = write_config(
        tmp_path / "repos.yaml",
        f"~/code/: {{flask: {{repo: {FLASK}, {key}: laptop}}}}\n",
    )
    with pytest.raises(exc.VCSPullError) as error:
        load_configs([path])
    assert str(error.value) == (
        f"{path}: '~/code/' -> 'flask'.{key}: unknown key{hint}"
    )


def test_env_name_read_as_a_boolean_is_an_error(tmp_path: pathlib.Path) -> None:
    """YAML reads a bare ``ON`` as true, which no variable is named."""
    with pytest.raises(exc.VCSPullError, match="True is not a variable name"):
        _reason("{env: {ON: '1'}}", tmp_path)


@pytest.mark.parametrize(
    ("content", "place"),
    [
        ("env: {{ROLE: web}}\n~/code/: {{flask: {url}}}\n", "'env'"),
        ("hostname: laptop\n~/code/: {{flask: {url}}}\n", "'hostname'"),
        (
            ".laptop: &on {{hostname: laptop}}\n~/code/: {{flask: {{if: *on}}}}\n",
            "'.laptop' -> 'hostname'",
        ),
        (
            "~/code/: {{if: {{host: laptop}}, flask: {url}}}\n",
            "'~/code/' -> 'if'",
        ),
        (
            "~/code/: {{hostname: laptop, flask: {url}}}\n",
            "'~/code/' -> 'hostname'",
        ),
        (
            "~/code/: {{flask: {url}}}\n~/code/: {{if: {{username: ana}}}}\n",
            "'~/code/' -> 'if'",
        ),
        (
            "env: {{PATH: '/bin:/sbin'}}\n~/code/: {{flask: {url}}}\n",
            "'env'",
        ),
    ],
    ids=[
        "file-bare",
        "file-text",
        "anchor",
        "workspace-root",
        "workspace-root-bare",
        "repeated-root",
        "value-with-a-colon",
    ],
)
def test_condition_in_the_wrong_place_is_an_error(
    content: str,
    place: str,
    home: pathlib.Path,
    caplog: pytest.LogCaptureFixture,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Read as a workspace root, it would hold back nothing in the file.

    ``add`` with only a URL picks the first root, and would write into it.
    """
    path = write_config(home / ".vcspull.yaml", content.format(url=FLASK))
    before = path.read_text(encoding="utf-8")
    problem = f"{place}: {ADVICE}"

    with pytest.raises(exc.VCSPullError) as error:
        load_configs([path])
    message = str(error.value)
    assert message.startswith(f"~/.vcspull.yaml: {problem}; ")
    assert not SCHEMA.is_valid(yaml.safe_load(before))

    for command in ("fmt", "migrate"):
        caplog.clear()
        with pytest.raises(SystemExit):
            cli([command, "--write"])
        assert message in caplog.messages
    remote = ["remote", "add", "origin", RIPGREP.removeprefix("git+")]
    checkout = str(home / "code" / "ripgrep")
    subprocess.run(["git", "init", "--quiet", checkout], check=True)
    subprocess.run(["git", "-C", checkout, *remote], check=True)
    for arguments in (
        ["discover", "~/code", "--yes"],
        ["add", "~/code/ripgrep", "--url", RIPGREP, "--yes"],
        ["add", RIPGREP, "--yes"],
    ):
        with pytest.raises(SystemExit) as stopped:
            cli(arguments)
        assert stopped.value.code == 1
        output = capsys.readouterr()
        assert f"vcspull: {message}\n" in output.err
    assert output.out == "", "it must not offer the conditions as a workspace root"
    with pytest.raises(exc.VCSPullError, match="conditions go under 'if'"):
        _import_flask(path)
    assert path.read_text(encoding="utf-8") == before


@pytest.mark.parametrize(
    "command",
    [
        ["fmt", "--write"],
        ["migrate", "--write"],
        ["discover", ".", "--yes"],
        ["add", RIPGREP, "--yes"],
    ],
    ids=["fmt", "migrate", "discover", "add"],
)
def test_writers_find_a_misplaced_condition_in_json(
    command: list[str],
    home: pathlib.Path,
    capsys: pytest.CaptureFixture[str],
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A JSON file is read another way, and holds the same mistakes."""
    path = home / ".vcspull.json"
    content = json.dumps({"hostname": "laptop", "~/code/": {"flask": FLASK}})
    path.write_text(content, encoding="utf-8")
    subprocess.run(["git", "init", "-q", str(home / "code" / "ripgrep")], check=True)

    with pytest.raises(SystemExit):
        cli([*command, "--file", str(path)])

    problem = f"~/.vcspull.json: 'hostname': {ADVICE}"
    assert problem in caplog.text + capsys.readouterr().err
    assert path.read_text(encoding="utf-8") == content
    with contextlib.suppress(SystemExit):
        cli(["config", "ls"])
    assert "user  ~/.vcspull.json  0 repos" in capsys.readouterr().out


@pytest.mark.parametrize(
    "command",
    [
        ["fmt", "--write"],
        ["migrate", "--write"],
        ["discover", ".", "--yes"],
        ["add", RIPGREP, "--yes"],
        ["add", RIPGREP, "--workspace", "~/code/", "--yes"],
        ["import"],
    ],
    ids=["fmt", "migrate", "discover", "add", "add-to-root", "import"],
)
def test_writers_find_a_misplaced_condition_in_an_earlier_section(
    command: list[str],
    home: pathlib.Path,
    capsys: pytest.CaptureFixture[str],
    caplog: pytest.LogCaptureFixture,
) -> None:
    """YAML keeps the last of two sections, but every one of them is written back."""
    content = (
        f"~/code/: {{hostname: laptop, django: {DJANGO}}}\n"
        f"~/code/: {{flask: {FLASK}}}\n"
    )
    path = write_config(home / ".vcspull.yaml", content)
    problem = "'~/code/' -> 'hostname': conditions go under 'if'"

    if command == ["import"]:
        with pytest.raises(exc.VCSPullError, match=problem):
            _import_flask(path)
    else:
        with contextlib.suppress(SystemExit):
            cli(command)
        output = capsys.readouterr()
        assert problem in caplog.text + output.err
        if "--workspace" not in command:
            assert "workspace:" not in output.out + caplog.text
    assert path.read_text(encoding="utf-8") == content
    with contextlib.suppress(SystemExit):
        cli(["config", "ls"])
    assert "user  ~/.vcspull.yaml  0 repos" in capsys.readouterr().out


@pytest.mark.parametrize("name", RESERVED)
def test_no_repository_or_root_has_the_name_of_a_condition(
    name: str,
    tmp_path: pathlib.Path,
) -> None:
    """What the value looks like does not decide what the key means."""
    path = tmp_path / "repos.yaml"
    root, entry = f"{name!r}: {ADVICE}; ", f"'~/code/' -> {name!r}: {ADVICE}; "
    if name == "if":
        root = "if"  # Read as the condition of the file, and none of these is one.
    for content, problem in (
        (f"{name}: {{flask: {FLASK}}}\n", root),
        (f"{name}: {{DOCKER_HOST: 'unix:///run/docker.sock'}}\n", root),
        (f"{name}: {{}}\n", root),
        (f"~/code/: {{{name}: {FLASK}}}\n", entry),
        (f"~/code/: {{{name}: {{repo: {FLASK}}}}}\n", entry),
        (f"~/code/: {{{name}: 'ssh://git@example.com/a.git'}}\n", entry),
        (f"~/code/: {{{name}: /srv/git/a.git, flask: {FLASK}}}\n", entry),
        (f"~/code/: {{{name}: {{CI: '1'}}, flask: {FLASK}}}\n", entry),
        (f"~/code/: {{{name}: }}\n", entry),
    ):
        write_config(path, content)
        with pytest.raises(exc.VCSPullError) as error:
            load_configs([path])
        assert f"/repos.yaml: {problem}" in str(error.value), content
        assert not SCHEMA.is_valid(yaml.safe_load(content)), content


@pytest.mark.parametrize("name", RESERVED)
def test_a_checkout_and_a_folder_keep_the_name_of_a_condition(
    name: str,
    home: pathlib.Path,
) -> None:
    """What the errors advise loads, and leads to the same folders."""
    for content, checkout in (
        (
            f"~/code/: {{tool: {{repo: {FLASK}, path: ~/code/{name}}}}}\n",
            home / "code" / name,
        ),
        (f"./{name}/: {{flask: {FLASK}}}\n", home / name / "flask"),
    ):
        path = write_config(home / ".vcspull.yaml", content)
        [repo] = load_configs([path])
        assert repo["path"] == checkout
        assert SCHEMA.is_valid(yaml.safe_load(content)), content


@pytest.mark.parametrize("name", RESERVED)
def test_no_command_writes_the_name_of_a_condition(
    name: str,
    home: pathlib.Path,
    capsys: pytest.CaptureFixture[str],
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A file with it could not be read back, by any command."""
    path = home / ".vcspull.yaml"
    for folder in (name, "flask"):
        checkout = str(home / "code" / folder)
        subprocess.run(["git", "init", "--quiet", checkout], check=True)
        url = f"https://example.com/{folder}.git"
        subprocess.run(
            ["git", "-C", checkout, "remote", "add", "origin", url], check=True
        )
    problem = f"{name!r} is the name of a condition"

    for source in (f"~/code/{name}", f"git+https://example.com/{name}.git"):
        with pytest.raises(SystemExit) as stopped:
            cli(["add", source, "--workspace", "~/code/", "--yes"])
        assert stopped.value.code == 1
        assert f"{problem}; choose another with --name" in caplog.text
        assert not path.exists()
        caplog.clear()

    cli(["discover", "~/code", "--yes"])
    assert f"Skipping {name!r} at ~/code/{name}: {problem}" in caplog.text
    assert list(yaml.safe_load(path.read_text())["~/code/"]) == ["flask"]

    path.unlink()
    write_config(path, "~/code/: {}\n")
    capsys.readouterr()
    for output_json in (False, True):
        caplog.clear()
        assert _import_flask(path, output_json=output_json, also=name) == 0
        assert f"Skipping {name}: {problem}" in caplog.text
        assert list(yaml.safe_load(path.read_text())["~/code/"]) == ["flask"]
    rows = json.loads(capsys.readouterr().out.partition("[")[2].join(("[", "")))
    assert {row["name"]: row["action"] for row in rows}[name] == "skip_reserved"

    # Under another name, the same checkout is not found a second time.
    write_config(
        path,
        f"~/code/: {{tool: {{repo: 'git+https://example.com/{name}.git', "
        f"path: ~/code/{name}}}, flask: {FLASK}}}\n",
    )
    before = path.read_text()
    caplog.clear()
    cli(["discover", "~/code", "--yes"])
    assert problem not in caplog.text
    assert path.read_text() == before


def test_example_file_selects_what_its_comments_say() -> None:
    """``examples/conditions.yaml`` lists what each machine syncs."""
    example = ROOT / "examples" / "conditions.yaml"
    text = example.read_text(encoding="utf-8")
    assert SCHEMA.is_valid(yaml.safe_load(text))
    laptop = Machine(env={}, hostname="laptop", username="ana", unix_groups=frozenset())
    machines = {
        "laptop": laptop,
        "workstation-2": dataclasses.replace(laptop, hostname="workstation-2"),
        "laptop, with VCSPULL_ROLE=web": dataclasses.replace(
            laptop, env={"VCSPULL_ROLE": "web"}
        ),
        "ci-7, as the user deploy": dataclasses.replace(
            laptop, hostname="ci-7", username="deploy"
        ),
        "laptop, in the Unix group docker": dataclasses.replace(
            laptop, unix_groups=frozenset({"docker"})
        ),
    }

    printed = re.findall(r"(?m)^#   on (.+?) +-> (.+)$", text)
    assert [name for name, _ in printed] == list(machines)
    for name, repositories in printed:
        selected = {
            repo["name"]
            for repo in load_configs([example], machine=machines[name])
            if "skip_reason" not in repo
        }
        assert selected == set(repositories.split(", ")), name


@pytest.mark.parametrize(
    ("hidden", "login", "django"),
    [
        ("yes", True, " (skipped here: this system has no Unix groups)"),
        ("yes", False, " (skipped here: this system has no Unix groups)"),
        ("", False, ""),
    ],
    ids=["without-pwd-and-grp", "without-any-username", "with-pwd-and-grp"],
)
def test_facts_need_no_unix_modules_and_no_command(
    hidden: str,
    login: bool,
    django: str,
    home: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Where ``pwd`` and ``grp`` exist they are asked, and never a command.

    A second process, because hiding the modules here would affect other tests.
    ``socket.gethostname`` asks the local system for its name and sends nothing.
    """
    if not login:
        for name in ("LOGNAME", "USER", "LNAME", "USERNAME"):
            monkeypatch.delenv(name, raising=False)
    write_config(
        home / ".vcspull.yaml",
        f"""\
~/code/:
  django: {{repo: {DJANGO}, if: {{unix_group: '*'}}}}
  flask: {{repo: {FLASK}, if: {{username: '*', hostname: '*', env: {{HOME: '*'}}}}}}
""",
    )
    script = """\
        import os
        import sys

        def refuse(event, args):
            if event == "socket.gethostname":
                return
            if event.startswith(("subprocess.", "os.exec", "os.fork", "os.system",
                                 "os.posix_spawn", "socket.")):
                sys.stderr.write(f"{event} {args}")
                os._exit(1)

        hidden = bool(sys.argv.pop())
        if hidden:
            sys.modules["pwd"] = sys.modules["grp"] = None
        from vcspull._internal.scopes import _resolve_home
        from vcspull.cli import cli

        sys.addaudithook(refuse)
        cli(["list"])
        assert not hidden or str(_resolve_home(None, {})) == "/nonexistent-home"
    """
    result = subprocess.run(
        [sys.executable, "-c", textwrap.dedent(script), hidden],
        capture_output=True,
        text=True,
        check=False,
    )
    assert (result.returncode, result.stderr) == (0, "")
    assert result.stdout == (
        f"• django → ~/code/django{django}\n• flask → ~/code/flask\n"
    )


@pytest.mark.parametrize(
    ("condition", "reads"),
    [("", 0), ("if: {username: ana}", 1)],
    ids=["without-conditions", "with-conditions"],
)
def test_facts_are_read_once_and_only_for_conditions(
    condition: str,
    reads: int,
    home: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Two files with conditions share one reading, and ``config ls`` does too."""
    count = 0

    def read() -> Machine:
        nonlocal count
        count += 1
        return LAPTOP

    # Counts readings of vcspull's own function; the facts stay a plain value.
    monkeypatch.setattr("vcspull.config.read_machine", read)
    for name in ("a.yaml", "b.yaml"):
        write_config(
            home / ".config" / "vcspull" / name,
            f"~/{name}/:\n  flask: {{repo: {FLASK}, {condition}}}\n",
        )

    for command in (
        ["list"],
        ["status"],
        ["search", "flask"],
        ["sync", "--dry-run", "--all"],
        ["worktree", "list"],
        ["config", "ls"],
    ):
        count = 0
        cli(command)
        assert count == reads, command


CONDITIONAL = f"""\
~/code/:
  django: {{repo: {DJANGO}, if: {{env: {{VCSPULL_ROLE: web}}}}}}
  flask: {{repo: {FLASK}, if: {{username: ana}}}}
  ripgrep: {RIPGREP}
"""


@pytest.mark.parametrize(
    "arguments",
    [
        ["list", "--json"],
        ["list", "--tree", "--json"],
        ["search", "--json", "github"],
        ["status", "--json"],
    ],
    ids=["list", "list-tree", "search", "status"],
)
def test_reporting_commands_show_the_reason(
    arguments: list[str],
    home: pathlib.Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """A skipped entry stays visible, and every row says whether it applies."""
    write_config(home / ".vcspull.yaml", CONDITIONAL)

    cli(arguments)

    rows = json.loads(capsys.readouterr().out)
    assert {row["name"]: row["skip_reason"] for row in rows if "name" in row} == {
        "django": "env VCSPULL_ROLE is not set",
        "flask": None,
        "ripgrep": None,
    }
    if arguments[0] == "status":
        assert rows[-1]["missing"] == 2
        assert rows[-1]["skipped"] == 1

    cli([argument for argument in arguments if argument != "--json"])
    output = capsys.readouterr().out
    assert output.count("skipped here: env VCSPULL_ROLE is not set") == 1
    if arguments[0] == "status":
        assert "Summary: 3 repositories, 0 exist, 2 missing, 1 skipped" in output


@pytest.mark.parametrize(
    "arguments", [["--all"], ["django", "flask", "ripgrep"]], ids=["all", "named"]
)
def test_sync_selects_entries_that_apply(
    arguments: list[str],
    home: pathlib.Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Naming an entry does not lift its condition; meeting the condition does."""
    write_config(home / ".vcspull.yaml", CONDITIONAL)

    def planned() -> dict[str, str]:
        cli(["sync", "--dry-run", "--json", *arguments])
        rows = json.loads(capsys.readouterr().out)
        assert {row["path"] for row in rows if row["type"] == "operation"} == {
            f"~/code/{name}" for name in ("django", "flask", "ripgrep")
        }
        return {
            row["name"]: row["detail"] if row["action"] == "skipped" else row["action"]
            for row in rows
            if row["type"] == "operation"
        }

    others = {"flask": "clone", "ripgrep": "clone"}
    assert planned() == {**others, "django": "env VCSPULL_ROLE is not set"}

    monkeypatch.setenv("VCSPULL_ROLE", "web")
    assert planned() == {**others, "django": "clone"}


@pytest.mark.parametrize(
    ("arguments", "summary"),
    [
        (["--all"], "Summary: 0 repos, 0 synced, 0 failed, 1 skipped"),
        (["flask"], "Summary: 0 repos, 0 synced, 0 failed, 1 skipped"),
        (["--all", "--dry-run", "--summary-only"], "0 errors (✗), 1 skipped (-)"),
    ],
    ids=["sync", "named", "plan"],
)
def test_summary_counts_skipped_entries(
    arguments: list[str],
    summary: str,
    home: pathlib.Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """A run where nothing applies says so and succeeds, in text and in JSON."""
    write_config(
        home / ".vcspull.yaml",
        f"~/code/:\n  flask: {{repo: {FLASK}, alias: fl, if: {{username: root}}}}\n",
    )
    cli(["sync", "--exit-on-error", *arguments])
    output = capsys.readouterr().out
    assert summary in output
    assert "No repositories matched" not in output
    assert ("username 'ana'" in output) == ("--summary-only" not in arguments)

    cli(["sync", "--json", *arguments])
    first, *_, last = json.loads(capsys.readouterr().out)
    assert (last["total"], last["skipped"]) == (0, 1)
    assert first["alias"] == "fl"
    reason = "username 'ana' does not match 'root'"
    if "--dry-run" in arguments:
        assert (first["action"], first["detail"]) == ("skipped", reason)
    else:
        assert (first["status"], first["skip_reason"]) == ("skipped", reason)

    # A skipped entry does not make up for a term that matches nothing.
    with pytest.raises(SystemExit) as stopped:
        cli(["sync", "--exit-on-error", "flask", "django"])
    assert stopped.value.code == 1


def test_sync_leaves_a_skipped_checkout_alone(
    home: pathlib.Path,
    remote: pathlib.Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Once the condition stops matching, the checkout stays and is not updated."""
    write_config(
        home / ".vcspull.yaml",
        f"~/code/:\n  django: git+file://{remote}\n"
        f"  flask:\n    repo: git+file://{remote}\n"
        "    if: {env: {VCSPULL_ROLE: web}}\n",
    )

    cli(["sync", "--all"])
    assert [path.name for path in (home / "code").iterdir()] == ["django"]
    output = capsys.readouterr().out
    assert "skipped ~/code/flask: env VCSPULL_ROLE is not set" in output
    assert "Summary: 1 repos, 1 synced, 0 failed, 1 skipped" in output

    with monkeypatch.context() as patch:
        patch.setenv("VCSPULL_ROLE", "web")
        cli(["sync", "--all"])
    revision = ["git", "-C", str(home / "code" / "flask"), "rev-parse", "HEAD"]
    before = subprocess.check_output(revision)
    subprocess.run(
        ["git", "-C", str(remote), "commit", "--allow-empty", "--message", "next"],
        check=True,
    )
    capsys.readouterr()

    cli(["sync", "--all"])
    assert subprocess.check_output(revision) == before
    (home / "code" / "flask" / "notes.txt").touch()
    cli(["status"])
    output = capsys.readouterr().out
    assert "(its checkout is still here)" in output
    assert "Summary: 2 repositories, 1 exist, 0 missing, 1 skipped" in output
    cli(["status", "--json", "flask"])
    row = json.loads(capsys.readouterr().out)[0]
    assert (row["exists"], row["vcs"], row["clean"]) == (True, "git", None)


def test_value_of_a_variable_is_never_printed(
    home: pathlib.Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Output ends up in logs, and a variable may hold a secret."""
    monkeypatch.setenv("VCSPULL_ROLE", "hunter2")
    write_config(home / ".vcspull.yaml", CONDITIONAL)

    for command in (
        ["list"],
        ["status"],
        ["search", "github"],
        ["sync", "--dry-run", "--all"],
        ["config", "ls"],
    ):
        cli(command)
    captured = capsys.readouterr()

    assert "env VCSPULL_ROLE does not match 'web'" in captured.out
    assert "hunter2" not in captured.out + captured.err


@pytest.fixture
def worktrees(home: pathlib.Path, remote: pathlib.Path) -> pathlib.Path:
    """Return the home of a clone whose two worktrees only apply with a variable.

    The condition is added last, so that only the tests load it.
    """
    write_config(
        home / ".config" / "vcspull" / "base.yaml",
        f"~/code/:\n  flask: git+file://{remote}\n",
    )
    config_path = home / ".vcspull.yaml"
    entry = f"""\
~/code/:
  flask:
    repo: git+file://{remote}
    worktrees: [{{dir: ../flask-3.0, tag: 3.0.0}}, {{dir: ../flask-3.1, tag: 3.1.0}}]
"""
    write_config(config_path, entry)
    cli(["sync", "--all"])
    cli(["worktree", "sync"])
    assert (home / "flask-3.0").is_dir()
    write_config(config_path, f"{entry}    if: {{env: {{VCSPULL_ROLE: web}}}}\n")
    return home


def test_worktree_prune_keeps_what_a_skipped_definition_names(
    worktrees: pathlib.Path,
) -> None:
    """The definition that applies names no worktree, and none is deleted for it."""
    cli(["worktree", "prune", "--yes"])
    assert {path.name for path in worktrees.glob("flask-*")} == {
        "flask-3.0",
        "flask-3.1",
    }

    # A worktree that no definition names is still an orphan.
    config_path = worktrees / ".vcspull.yaml"
    content = config_path.read_text(encoding="utf-8")
    config_path.write_text(content.replace("{dir: ../flask-3.0, tag: 3.0.0}, ", ""))
    cli(["worktree", "prune", "--yes"])
    assert {path.name for path in worktrees.glob("flask-*")} == {"flask-3.1"}

    # So is one named only by a definition that applies and is overridden.
    base = worktrees / ".config" / "vcspull" / "base.yaml"
    config_path.write_text(base.read_text(encoding="utf-8"))
    base.write_text(content.replace("    if: {env: {VCSPULL_ROLE: web}}\n", ""))
    cli(["worktree", "prune", "--yes"])
    assert not list(worktrees.glob("flask-*"))


def test_worktree_prune_keeps_what_every_skipped_definition_names(
    worktrees: pathlib.Path,
) -> None:
    """Two files each name one worktree for some other machine."""
    config_path = worktrees / ".vcspull.yaml"
    first, second = "{dir: ../flask-3.0, tag: 3.0.0}", "{dir: ../flask-3.1, tag: 3.1.0}"
    content = config_path.read_text(encoding="utf-8")
    config_path.write_text(content.replace(f"{first}, ", ""))
    write_config(
        worktrees / ".config" / "vcspull" / "more.yaml",
        content.replace(f", {second}", ""),
    )

    cli(["worktree", "prune", "--yes"])

    assert len(list(worktrees.glob("flask-*"))) == 2


def test_worktree_prune_keeps_what_a_skipped_entry_of_another_name_names(
    worktrees: pathlib.Path,
) -> None:
    """Two entries can share a checkout, and with it the worktrees of its clone."""
    config_path = worktrees / ".vcspull.yaml"
    content = config_path.read_text(encoding="utf-8")
    content = content.replace("  flask:\n", "  flask-dev:\n    path: ~/code/flask\n")
    config_path.write_text(content)

    cli(["worktree", "prune", "--yes"])
    assert len(list(worktrees.glob("flask-*"))) == 2

    # A `dir:` starts at the workspace root, wherever `path:` puts the checkout.
    deeper = content.replace("~/code/:", "~/work/python/:").replace("../f", "../../f")
    config_path.write_text(deeper)
    cli(["worktree", "prune", "--yes"])
    assert len(list(worktrees.glob("flask-*"))) == 2

    config_path.write_text(content.replace("~/code/flask\n", "~/code/other\n"))
    cli(["worktree", "prune", "--yes"])
    assert not list(worktrees.glob("flask-*"))


@pytest.mark.parametrize("whole_file", [False, True], ids=["entry", "file"])
def test_worktree_prune_keeps_what_a_skipped_project_file_names(
    whole_file: bool,
    home: pathlib.Path,
    remote: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The file may not use ``env``, which must not cost it a worktree."""
    user = f"~/proj/vendor/:\n  flask: git+file://{remote}\n"
    write_config(home / ".vcspull.yaml", user)
    entry = f"""\
./vendor/:
  flask:
    repo: git+file://{remote}
    worktrees: [{{dir: ../flask-3.0, tag: 3.0.0}}]
"""
    (home / "proj").mkdir()
    project = write_config(home / "proj" / ".vcspull.yaml", entry)
    monkeypatch.chdir(home / "proj")
    cli(["sync", "--all", "--include-worktrees"])
    worktree = home / "proj" / "flask-3.0"
    assert worktree.is_dir()

    condition = "if: {env: {VCSPULL_ROLE: web}}"
    tool = f"  tool: {{repo: {DJANGO}, {condition}}}\n"
    write_config(project, f"{entry}{condition if whole_file else tool}\n")
    cli(["worktree", "prune", "--yes"])
    assert worktree.is_dir()

    # Nothing names it any more, so it is an orphan.
    project.unlink()
    cli(["worktree", "prune", "--yes"])
    assert not worktree.exists()


def test_worktree_prune_works_beside_a_root_in_an_unknown_home(
    home: pathlib.Path,
    remote: pathlib.Path,
) -> None:
    """The skipped definition names a worktree that can only be elsewhere."""
    entry = f"repo: git+file://{remote}, worktrees: [{{dir: ../old, tag: 3.0.0}}]"
    base = home / ".config" / "vcspull" / "base.yaml"
    write_config(base, f"~/code/: {{flask: {{{entry}}}}}\n")
    cli(["sync", "--all", "--include-worktrees"])
    write_config(base, f"~/code/: {{flask: git+file://{remote}}}\n")
    write_config(
        home / ".vcspull.yaml",
        f"~nosuchuser/code/: {{flask: {{{entry}, path: ~/code/flask, "
        "if: {username: nosuchuser}}}\n",
    )
    assert (home / "old").is_dir()

    cli(["worktree", "prune", "--yes"])

    assert not (home / "old").exists()


@pytest.mark.parametrize("action", ["list", "sync", "prune"])
def test_worktree_commands_skip_an_entry_that_does_not_apply(
    action: str,
    worktrees: pathlib.Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """With no definition left that applies, the reason is all there is to print."""
    (worktrees / ".config" / "vcspull" / "base.yaml").unlink()
    capsys.readouterr()

    cli(["worktree", action])

    output = capsys.readouterr().out
    assert output == "- skipped ~/code/flask: env VCSPULL_ROLE is not set\n"
    assert (worktrees / "flask-3.0").is_dir()

    cli(["worktree", action, "--json"])
    assert "flask" not in capsys.readouterr().out


@pytest.mark.parametrize(
    "command",
    [
        "sync --all --include-worktrees",
        "sync --all --dry-run --include-worktrees",
        "worktree list",
        "worktree sync",
        "worktree prune",
    ],
)
def test_skipped_entry_can_be_in_the_home_of_another_machines_user(
    command: str,
    home: pathlib.Path,
    remote: pathlib.Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """The user a condition asks for exists only on the machines that match."""
    write_config(
        home / ".vcspull.yaml",
        f"~/code/:\n  django: git+file://{remote}\n"
        f"  flask:\n    repo: git+file://{remote}\n"
        "    path: ~nosuchuser/flask\n"
        "    worktrees: [{dir: ~nosuchuser/flask-3.0, tag: 3.0.0}]\n"
        "    if: {username: nosuchuser}\n",
    )

    cli(command.split())

    reason = "username 'ana' does not match 'nosuchuser'"
    assert f"skipped ~nosuchuser/flask: {reason}" in capsys.readouterr().out
    assert not (home / "~nosuchuser").exists()


@pytest.mark.parametrize("unreadable", [".", "flask"], ids=["home", "checkout"])
def test_status_reports_a_skipped_entry_in_a_home_that_may_not_be_read(
    unreadable: str,
    home: pathlib.Path,
    tmp_path: pathlib.Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Python before 3.14 raises an error when asked if such a path exists."""
    other = tmp_path / "bob"
    (other / "flask").mkdir(parents=True)
    write_config(
        home / ".vcspull.yaml",
        f"~/code/:\n  django: {DJANGO}\n"
        f"  flask: {{repo: {FLASK}, path: {other}/flask, if: {{username: bob}}}}\n",
    )
    (other / unreadable).chmod(0)
    try:
        cli(["status"])
    finally:
        (other / unreadable).chmod(0o700)

    output = capsys.readouterr().out
    assert "username 'ana' does not match 'bob'" in output
    assert "django" in output


def test_commands_that_write_accept_the_home_of_another_machines_user(
    home: pathlib.Path,
    caplog: pytest.LogCaptureFixture,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """One entry for another machine does not stop work on the others."""
    entry = f"  app: {{repo: {DJANGO}, path: ~nosuchuser/app"
    path = write_config(
        home / ".vcspull.yaml",
        f"~/code/:\n{entry}, alias: web, if: {{username: nosuchuser}}}}\n",
    )
    for name, url in (("ripgrep", RIPGREP), ("jq", "git+https://github.com/jqlang/jq")):
        checkout = str(home / "code" / name)
        subprocess.run(["git", "init", "--quiet", checkout], check=True)
        subprocess.run(
            ["git", "-C", checkout, "remote", "add", "origin", url[4:]], check=True
        )

    cli(["add", "~/code/ripgrep", "--alias", "rg", "--yes"])
    cli(["discover", "~/code", "--yes"])
    assert _import_flask(path) == 0

    section = yaml.safe_load(path.read_text(encoding="utf-8"))["~/code/"]
    assert section.keys() == {"app", "flask", "jq", "ripgrep"}
    assert section["ripgrep"]["alias"] == "rg"

    # Its alias is still taken, and without a condition its home is a mistake.
    with pytest.raises(SystemExit, match="1"):
        cli(["add", "~/code/jq", "--alias", "web", "--yes"])
    assert "alias 'web' equals the alias of '~nosuchuser/app'" in caplog.text
    write_config(path, f"~/code/:\n{entry}}}\n")
    with pytest.raises(SystemExit):
        cli(["discover", "~/code", "--yes"])
    assert "'app' -> path: no home directory for '~nosuch" in capsys.readouterr().err


@pytest.mark.parametrize(
    ("root", "entries", "commands"),
    [
        (
            "~/code/",
            (
                f"django: {{repo: {DJANGO}, path: ~nosuchuser/django}}, "
                f"flask: {{repo: {FLASK}, worktrees: [{{dir: ../f, tag: 3.0.0}}]{{}}}}"
            ),
            ["list", "status", "search o"],
        ),
        (
            "~nosuchuser/code/",
            (
                f"django: {{repo: {DJANGO}, path: ~/django}}, "
                f"flask: {{repo: {FLASK}, path: ~/flask{{}}}}"
            ),
            ["list", "status"],
        ),
    ],
    ids=["path-of-another-entry", "root-with-paths"],
)
def test_condition_does_not_stop_a_command_over_an_unknown_home(
    root: str,
    entries: str,
    commands: list[str],
    home: pathlib.Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """These commands show an entry in such a home, with or without ``if:``."""
    path = home / ".vcspull.yaml"
    for condition in ("", ", if: {username: nosuchuser}"):
        write_config(path, f"{root}: {{{entries.replace('{}', condition)}}}\n")
        for command in commands:
            cli(command.split())
            output = capsys.readouterr().out
            assert "django" in output
            assert "flask" in output


def test_unknown_home_is_reported_in_the_definition_that_applies(
    home: pathlib.Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """A stronger definition for another machine is not the one to correct."""
    entry = f"~/code/:\n  flask:\n    repo: {FLASK}\n    path: ~nosuchuser/flask\n"
    write_config(home / ".config" / "vcspull" / "base.yaml", entry)
    write_config(
        home / ".vcspull.yaml", f"{entry}    if: {{env: {{VCSPULL_ROLE: web}}}}\n"
    )

    with pytest.raises(SystemExit) as error:
        cli(["sync", "--all"])

    assert error.value.code == 1
    assert capsys.readouterr().err == (
        "vcspull: ~/.config/vcspull/base.yaml: '~/code/' -> 'flask' -> path: "
        "no home directory for '~nosuchuser/flask'\n"
    )

    # Asked about another machine, it is the file with the definition for that one.
    web = dataclasses.replace(LAPTOP, env={"VCSPULL_ROLE": "web"})
    repos = load_scoped_configs(machine=web)
    with pytest.raises(exc.VCSPullError, match=r"^~/\.vcspull\.yaml: "):
        config.check_entry_homes(repos, worktrees=False, machine=web)


@pytest.mark.parametrize(
    ("role", "url"),
    [("web", "git+https://github.com/ana/flask.git"), ("db", FLASK)],
)
def test_stronger_definition_wins_only_where_it_applies(
    role: str,
    url: str,
    home: pathlib.Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A fork for one machine leaves the original in place on the others."""
    write_config(
        home / ".config" / "vcspull" / "base.yaml", f"~/code/:\n  flask: {FLASK}\n"
    )
    write_config(
        home / ".vcspull.yaml",
        "~/code/:\n  flask:\n    repo: git+https://github.com/ana/flask.git\n"
        "    if: {env: {VCSPULL_ROLE: web}}\n",
    )
    monkeypatch.setenv("VCSPULL_ROLE", role)

    [repo] = load_scoped_configs()
    assert repo["url"] == url
    assert "skip_reason" not in repo

    cli(["config", "ls"])
    rows = capsys.readouterr().out.splitlines()
    assert ("(1 overridden)" in rows[0], "(1 skipped here)" in rows[1]) == (
        role == "web",
        role != "web",
    )
    assert "1 repository in effect." in rows
    reason = "  ~/code/flask in ~/.vcspull.yaml: env VCSPULL_ROLE does not match 'web'"
    assert (reason in rows) == (role != "web")


@pytest.mark.parametrize(
    ("difference", "announced"),
    [
        ("", False),
        ("git: {depth: 1}", False),
        ("repo: 'git+https://github.com/example/flask.git'", True),
        ("working_copy: {tag: 3.0.0}", True),
        ("alias: fl", True),
    ],
    ids=["same", "depth", "url", "target", "alias"],
)
def test_falling_back_to_another_checkout_is_announced(
    difference: str,
    announced: bool,
    home: pathlib.Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A forgotten variable must not silently change the checkout or its name."""
    entry = difference if "repo:" in difference else f"repo: {FLASK}, {difference}"
    write_config(
        home / ".config" / "vcspull" / "base.yaml", f"~/code/: {{flask: {FLASK}}}\n"
    )
    write_config(
        home / ".vcspull.yaml",
        f"~/code/:\n  flask: {{{entry.rstrip(', ')}, if: {{username: root}}}}\n",
    )
    warning = (
        "~/.vcspull.yaml does not override ~/.config/vcspull/base.yaml for "
        "'~/code/flask' here: username 'ana' does not match 'root' "
        "(url, vcs, target, or alias differs)"
    )

    cli(["sync", "--dry-run", "--all"])
    assert caplog.messages == ([warning] if announced else [])

    # A weaker definition for another machine was never in use here.
    caplog.clear()
    base = home / ".config" / "vcspull" / "base.yaml"
    (home / ".vcspull.yaml").rename(base)
    write_config(home / ".vcspull.yaml", f"~/code/: {{flask: {FLASK}}}\n")
    cli(["sync", "--dry-run", "--all"])
    assert caplog.messages == []


@pytest.mark.parametrize("winner", ["", ", if: {username: ana}"], ids=["any", "here"])
@pytest.mark.parametrize("fork", [True, False], ids=["other-url", "same-url"])
def test_only_a_stronger_skipped_definition_is_announced(
    fork: bool,
    winner: str,
    home: pathlib.Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A definition that would lose anyway changes nothing by being skipped."""
    url = "git+https://github.com/example/flask.git" if fork else FLASK
    configs = home / ".config" / "vcspull"
    write_config(configs / "base.yaml", f"~/code/: {{flask: {FLASK}}}\n")
    write_config(
        configs / "laptop.yaml",
        "~/code/: {flask: {repo: /srv/flask, vcs: git, if: {username: root}}}\n",
    )
    write_config(
        configs / "server.yaml",
        "~/code/: {flask: {repo: /opt/flask, vcs: git, if: {username: root}}}\n",
    )

    cli(["list"])
    assert [text.partition(" for ")[0] for text in caplog.messages] == [
        f"~/.config/vcspull/{name}.yaml does not override ~/.config/vcspull/base.yaml"
        for name in ("laptop", "server")
    ]

    caplog.clear()
    write_config(
        configs / "workstation.yaml",
        f"~/code/: {{flask: {{repo: '{url}'{winner}}}}}\n",
    )
    cli(["list"])
    overrides = (
        "~/.config/vcspull/workstation.yaml overrides ~/.config/vcspull/base.yaml "
        "for '~/code/flask' (url or vcs differs)"
    )
    assert caplog.messages == ([overrides] if fork else [])


def _groups_here(
    home: pathlib.Path, capsys: pytest.CaptureFixture[str], *definitions: str
) -> list[str]:
    """Return the groups of ``flask``, defined in these files, weakest first."""
    names = [".config/vcspull/base.yaml", ".vcspull.yaml", "code/.vcspull.yaml"]
    for name, definition in zip(names, definitions, strict=False):
        root = "./" if name.startswith("code/") else "~/code/"
        content = f"{root}: {{flask: {{repo: {FLASK}{definition}}}}}\n"
        (home / name).parent.mkdir(parents=True, exist_ok=True)
        write_config(home / name, content)
    cli(["list", "--json"])
    [row] = json.loads(capsys.readouterr().out)
    return list(row["groups"])


HERE, ELSEWHERE = ", if: {username: ana}", ", if: {username: root}"
WEB = ", groups: [web]"


@pytest.mark.parametrize(
    ("definitions", "groups"),
    [
        ([f", groups: [web]{ELSEWHERE}", ""], []),
        ([f", groups: [web]{ELSEWHERE}", ", groups: [docs]"], ["docs"]),
        ([f", groups: [web]{HERE}", ""], ["web"]),
        ([", groups: [web]", f", groups: [docs]{ELSEWHERE}"], ["web"]),
        ([", groups: [web]", f", groups: []{ELSEWHERE}"], ["web"]),
        ([", groups: [web]", f", groups: [web]{ELSEWHERE}"], ["web"]),
        ([f", groups: [web]{ELSEWHERE}", ELSEWHERE], ["web"]),
        ([f", groups: [web]{ELSEWHERE}", "", ", groups: [docs]"], ["docs"]),
        ([", groups: [web]", "", f", groups: [docs]{ELSEWHERE}"], ["web"]),
    ],
    ids=[
        "weaker-skipped",
        "weaker-skipped-stronger-states",
        "weaker-applies",
        "stronger-skipped",
        "emptied-elsewhere",
        "same-elsewhere",
        "both-skipped",
        "project-adds",
        "project-skipped",
    ],
)
def test_groups_come_from_definitions_that_apply(
    definitions: list[str],
    groups: list[str],
    home: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A definition for another machine neither gives groups nor takes them."""
    (home / "code").mkdir()
    monkeypatch.chdir(home / "code")

    assert _groups_here(home, capsys, *definitions) == groups

    for group in groups:
        cli(["list", "--group", group])
        assert "flask" in capsys.readouterr().out
    assert "not in the group" not in caplog.text
    cli(["config", "ls"])
    assert "groups lost" not in capsys.readouterr().out
    assert "left out of the group" not in caplog.text


@pytest.mark.parametrize("command", ["sync --dry-run", "list", "status", "search o"])
def test_group_named_only_for_another_machine_is_no_error(
    command: str,
    home: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    caplog: pytest.LogCaptureFixture,
) -> None:
    """One script works on every machine, and a typo still stops it."""
    (home / "code").mkdir()
    monkeypatch.chdir(home / "code")
    weakest = f"{WEB}, if: {{username: bob}}"
    _groups_here(home, capsys, weakest, f"{WEB}{ELSEWHERE}", ", groups: [docs]")

    cli([*command.split(), "--group", "web"])
    assert "No repositories" in capsys.readouterr().out
    reason = (
        "~/code/flask: not in the group 'web' here, because the definition in "
        "~/.vcspull.yaml is skipped: username 'ana' does not match 'root'"
    )
    assert caplog.messages == [reason]

    with pytest.raises(SystemExit) as stopped:
        cli([*command.split(), "--group", "wbe"])
    assert stopped.value.code == 1
    assert "'wbe'; groups in effect: docs\n" in capsys.readouterr().err


@pytest.mark.parametrize(
    "definitions",
    [
        [f", groups: [web]{HERE}", f", groups: [docs]{ELSEWHERE}"],
        [WEB, f", groups: [docs]{ELSEWHERE}"],
        [WEB, f", groups: []{ELSEWHERE}"],
        [f", groups: [web]{HERE}", "", ", groups: [docs]"],
        ["", "", f", groups: [web]{HERE}"],
    ],
    ids=[
        "one-definition-each",
        "taken-out-on-one",
        "emptied-on-one",
        "project-adds",
        "project-only",
    ],
)
@pytest.mark.parametrize("user", ["ana", "root", "bob"])
def test_one_group_works_on_every_machine(
    user: str,
    definitions: list[str],
    home: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Where the entry is not in the group, a line says why and nothing stops."""
    monkeypatch.setenv("LOGNAME", user)
    (home / "code").mkdir()
    monkeypatch.chdir(home / "code")
    in_web = "web" in _groups_here(home, capsys, *definitions)
    assert in_web == (user == "ana" or (user == "bob" and definitions[0] == WEB))

    cli(["sync", "--dry-run", "--group", "web"])

    output = "".join(capsys.readouterr())
    assert ("1 to clone" if in_web else "0 to clone") in output
    assert ("~/code/flask: " in output) != in_web
    assert "the definition in \n" not in output
    emptied = user == "root" and "groups: []" in definitions[-1]
    assert ("has 'groups: []'" in output) == emptied


@pytest.mark.parametrize("user", ["ana", "root"])
@pytest.mark.parametrize(
    ("sections", "known"),
    [
        (["", f", groups: [docs]{HERE}"], True),
        ([f", groups: [docs]{HERE}", ", groups: []"], False),
    ],
    ids=["one-machine-leaves", "every-machine-leaves"],
)
def test_two_sections_decide_the_same_on_every_machine(
    sections: list[str],
    known: bool,
    user: str,
    home: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A section without ``if:`` that states groups replaces them everywhere."""
    monkeypatch.setenv("LOGNAME", user)
    write_config(
        home / ".config" / "vcspull" / "base.yaml",
        f"~/code/: {{flask: {{repo: {FLASK}{WEB}}}}}\n",
    )
    write_config(
        home / ".vcspull.yaml",
        "".join(
            f"{root}: {{flask: {{repo: {FLASK}{section}}}}}\n"
            for root, section in zip(["~/code/", "$HOME/code/"], sections, strict=True)
        ),
    )

    with contextlib.nullcontext() if known else pytest.raises(SystemExit):
        cli(["list", "--group", "web"])


@pytest.mark.parametrize("arguments", [[], ["--file", ".vcspull.yaml"]])
def test_each_section_has_its_own_reason(
    arguments: list[str],
    home: pathlib.Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """One file can put an entry in two groups, each on another machine."""
    write_config(
        home / ".vcspull.yaml",
        f"~/code/: {{flask: {{repo: {FLASK}, groups: [web]{ELSEWHERE}}}}}\n"
        f"$HOME/code/: {{flask: {{repo: {FLASK}, groups: [docs], "
        "if: {env: {VCSPULL_ROLE: docs}}}}\n"
        f"~/code: {{flask: {{repo: {FLASK}, groups: [api]}}}}\n",
    )

    cli(["list", "--group", "web", "--group", "docs", *arguments])

    web, docs = caplog.messages
    assert "'web' here" in web
    assert "username 'ana' does not match 'root'" in web
    assert "'docs' here" in docs
    assert "env VCSPULL_ROLE is not set" in docs


def test_group_of_an_entry_that_applies_nowhere_here_is_explained(
    home: pathlib.Path,
    capsys: pytest.CaptureFixture[str],
    caplog: pytest.LogCaptureFixture,
) -> None:
    """The stronger definition empties the groups, but on another machine."""
    laptop = ", if: {hostname: no-such-laptop}"
    _groups_here(home, capsys, f", groups: [web]{laptop}", f", groups: []{ELSEWHERE}")

    cli(["list", "--group", "web"])

    assert "No repositories" in capsys.readouterr().out
    [message] = caplog.messages
    assert "~/code/flask: not in the group 'web' here" in message
    assert "does not match 'no-such-laptop'" in message


def test_group_that_no_machine_gets_is_unknown(
    home: pathlib.Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """A stronger list that applies everywhere replaces the skipped one for good."""
    _groups_here(home, capsys, f", groups: [web]{ELSEWHERE}", "")
    cli(["list", "--group", "web"])
    assert "No repositories" in capsys.readouterr().out

    _groups_here(home, capsys, f", groups: [web]{ELSEWHERE}", ", groups: [docs]")
    with pytest.raises(SystemExit) as stopped:
        cli(["list", "--group", "web"])
    assert stopped.value.code == 1


def test_sections_of_one_file_add_up_only_where_they_apply(
    home: pathlib.Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Two spellings of a root are two definitions, each with its condition."""
    write_config(
        home / ".vcspull.yaml",
        f"~/code/: {{flask: {{repo: {FLASK}, groups: [web]}}}}\n"
        f"$HOME/code/: {{flask: {{repo: {FLASK}, groups: [docs]{ELSEWHERE}}}}}\n",
    )

    cli(["list", "--json"])

    [row] = json.loads(capsys.readouterr().out)
    assert row["groups"] == ["web"]


def test_falling_back_to_another_vcs_is_announced(
    home: pathlib.Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A URL that does not name its VCS is valid with each of them."""
    write_config(
        home / ".config" / "vcspull" / "base.yaml",
        "~/code/: {flask: {repo: /srv/flask, vcs: git}}\n",
    )
    write_config(
        home / ".vcspull.yaml",
        "~/code/: {flask: {repo: /srv/flask, vcs: hg, if: {username: root}}}\n",
    )

    cli(["sync", "--dry-run", "--all"])

    assert "~/.vcspull.yaml does not override" in caplog.text


def test_new_condition_must_be_compared(tmp_path: pathlib.Path) -> None:
    """A name that is accepted and never compared would match every machine."""
    nowhere = Machine(env={}, hostname="", username="", unix_groups=frozenset())
    for name in CONDITIONS:
        conditions = f"{{{name}: {'{ROLE: web}' if name == 'env' else 'web'}}}"
        assert _reason(conditions, tmp_path, nowhere), name


def test_skip_line_tells_entries_of_one_name_apart(
    home: pathlib.Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Two roots can hold a ``docs``, and only one of them is skipped here."""
    write_config(
        home / ".vcspull.yaml",
        f"~/work/: {{docs: {{repo: {FLASK}, if: {{username: root}}}}}}\n"
        f"~/code/: {{docs: {DJANGO}}}\n",
    )

    cli(["sync", "--dry-run", "docs"])
    assert "- skipped ~/work/docs: username 'ana'" in capsys.readouterr().out
    cli(["config", "ls"])
    assert "  ~/work/docs in ~/.vcspull.yaml: username" in capsys.readouterr().out


def test_entries_skipped_for_one_reason_are_all_named(
    home: pathlib.Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Most conditions are used more than once, and share a line."""
    write_config(
        home / ".vcspull.yaml",
        f"~/code/:\n  django: {{repo: {DJANGO}, if: &on {{username: root}}}}\n"
        f"  flask: {{repo: {FLASK}, alias: fl, if: *on}}\n",
    )
    reason = "username 'ana' does not match 'root'"

    cli(["sync", "--all"])
    line = f"- skipped ~/code/django, ~/code/flask (alias fl): {reason}\n"
    assert line in capsys.readouterr().out
    cli(["config", "ls"])
    line = f"  ~/code/django, ~/code/flask (alias fl) in ~/.vcspull.yaml: {reason}\n"
    assert line in capsys.readouterr().out


def test_strongest_definition_is_reported_when_none_applies(
    home: pathlib.Path,
) -> None:
    """The reason to act on is the one in the file read last."""
    for path, user in (
        (home / ".config" / "vcspull" / "base.yaml", "root"),
        (home / ".vcspull.yaml", "deploy"),
    ):
        write_config(
            path,
            f"~/code/:\n  flask: {{repo: {FLASK}, if: {{username: {user}}}}}\n",
        )

    [repo] = load_scoped_configs()
    assert repo["skip_reason"] == "username 'ana' does not match 'deploy'"


def test_condition_does_not_carry_over_to_a_stronger_definition(
    home: pathlib.Path,
) -> None:
    """The stronger entry leaves ``if:`` out, so it applies everywhere."""
    write_config(
        home / ".config" / "vcspull" / "base.yaml",
        f"~/code/:\n  flask: {{repo: {FLASK}, if: {{username: root}}}}\n",
    )
    write_config(home / ".vcspull.yaml", f"~/code/:\n  flask: {FLASK}\n")

    [repo] = load_scoped_configs()
    assert "skip_reason" not in repo


@pytest.mark.parametrize(
    ("options", "reason"),
    [("", "username 'ana' does not match 'root'"), (", options: {pin: true}", None)],
    ids=["first", "pinned"],
)
def test_sections_of_one_file_are_joined_before_conditions_are_checked(
    options: str,
    reason: str | None,
    home: pathlib.Path,
) -> None:
    """The first definition is kept, unless a later one is pinned."""
    path = write_config(
        home / ".vcspull.yaml",
        f"""\
~/code/:
  flask: {{repo: {FLASK}, if: {{username: root}}}}
~/code/:
  flask: {{repo: {FLASK}{options}}}
""",
    )
    [repo] = load_configs([path], machine=LAPTOP)
    assert repo.get("skip_reason") == reason


def test_project_file_cannot_ask_about_variables(
    home: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """A project file that uses ``env`` is skipped unless ``--file`` names it."""
    project = home / "clone"
    project.mkdir()
    monkeypatch.chdir(project)
    monkeypatch.setenv("API_TOKEN", "hunter2")
    name = "{root.__init__.__globals__[os].environ[API_TOKEN]}"
    path = write_config(
        project / ".vcspull.yaml",
        f"""\
./vendor/:
  "{name}": {{repo: {FLASK}, rev: main, if: {{env: {{HOME: '*'}}}}}}
  django: {{repo: {DJANGO}, if: {{hostname: nowhere}}}}
""",
    )
    before = path.read_text(encoding="utf-8")

    assert load_scoped_configs() == []
    cli(["config", "ls"])
    output = capsys.readouterr().out
    assert "(env condition, skipped)" in output
    assert "Skipped project configs use if.env; pass '-f FILE'" in output
    assert "django" not in output, "none of its entries is in use on any machine"
    cli(["fmt", "--all", "--write"])
    cli(["migrate", "--all", "--write"])
    messages = [record.getMessage() for record in caplog.records]
    reason = f"project configs cannot use if.env, as '{name}' does"
    assert sum(reason in text for text in messages) >= 3

    checkout = str(project / "vendor" / "ripgrep")
    remote = ["remote", "add", "origin", RIPGREP.removeprefix("git+")]
    subprocess.run(["git", "init", "--quiet", checkout], check=True)
    subprocess.run(["git", "-C", checkout, *remote], check=True)
    for command in (
        ["add", "./vendor/ripgrep", "--url", RIPGREP, "--yes"],
        ["discover", "./vendor", "--yes"],
    ):
        caplog.clear()
        with contextlib.suppress(SystemExit):
            cli(command)
        assert reason in caplog.text + capsys.readouterr().err, command
    assert path.read_text(encoding="utf-8") == before

    repo, _django = load_scoped_configs(path)
    assert "skip_reason" not in repo


def test_project_file_can_use_other_conditions(
    home: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Only variables can hold a secret."""
    project = home / "clone"
    project.mkdir()
    monkeypatch.chdir(project)
    path = write_config(
        project / ".vcspull.yaml",
        f"./vendor/:\n  flask: {{repo: {FLASK}, if: {{hostname: laptop.local}}}}\n",
    )
    for config_path in (None, path):
        [repo] = load_scoped_configs(config_path, machine=LAPTOP)
        assert "skip_reason" not in repo


@pytest.mark.parametrize("weaker", [False, True], ids=["alone", "over-weaker"])
def test_alias_stays_protected_while_its_definition_is_skipped(
    weaker: bool,
    home: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """The project entry gets the alias of the definition it replaces."""
    if weaker:
        write_config(
            home / ".config" / "vcspull" / "base.yaml",
            f"~/clone/vendor/: {{flask: {FLASK}}}\n",
        )
    write_config(
        home / ".vcspull.yaml",
        "~/clone/vendor/:\n"
        f"  flask: {{repo: {FLASK}, alias: fl, if: {{username: root}}}}\n",
    )
    (home / "clone").mkdir()
    monkeypatch.chdir(home / "clone")
    write_config(home / "clone" / ".vcspull.yaml", f"./vendor/: {{flask: {FLASK}}}\n")

    cli(["list"])

    alias = "" if weaker else " (alias fl)"
    row = capsys.readouterr().out.splitlines()[-1]
    assert row == f"• flask{alias} → ~/clone/vendor/flask"


def _skipped_in(path: pathlib.Path) -> set[str]:
    """Return the entries of one file that do not apply on this machine."""
    return {repo["name"] for repo in load_configs([path]) if "skip_reason" in repo}


SKIPPED = {"env": {"VCSPULL_ROLE": ["web", "all"]}, "hostname": "nowhere-*"}


class Writer(t.NamedTuple):
    """A command that rewrites ``~/.vcspull.yaml``."""

    test_id: str
    arguments: list[str]


WRITERS = [
    Writer("fmt", ["fmt", "--write"]),
    Writer("fmt-concise", ["fmt", "--write", "--style", "concise"]),
    Writer("fmt-verbose", ["fmt", "--write", "--style", "verbose"]),
    Writer("migrate", ["migrate", "--write"]),
    Writer("add", ["add", "~/code/ripgrep", "--url", RIPGREP, "--yes"]),
    Writer("discover", ["discover", "~/code", "--yes"]),
]


@pytest.mark.parametrize(
    list(Writer._fields),
    WRITERS,
    ids=[case.test_id for case in WRITERS],
)
def test_writers_treat_a_skipped_entry_as_configured(
    test_id: str,
    arguments: list[str],
    home: pathlib.Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """``flask`` keeps its conditions and is not added a second time."""
    path = write_config(
        home / ".vcspull.yaml",
        f"""\
~/code/:
  flask:
    repo: {FLASK}
    rev: main
    if: {{env: {{VCSPULL_ROLE: [web, all]}}, hostname: 'nowhere-*'}}
  django: {{repo: {DJANGO}, if: {{username: root}}}}
""",
    )
    before = path.read_text(encoding="utf-8")
    for name, url in (("flask", FLASK), ("ripgrep", RIPGREP)):
        checkout = str(home / "code" / name)
        subprocess.run(["git", "init", "--quiet", checkout], check=True)
        subprocess.run(
            ["git", "-C", checkout, "remote", "add", "origin", url[4:]], check=True
        )

    cli(arguments)

    assert path.read_text(encoding="utf-8") != before
    written = yaml.safe_load(path.read_text(encoding="utf-8"))
    entries = [
        (name, entry.get("if") if isinstance(entry, dict) else None)
        for section in written.values()
        for name, entry in section.items()
        if name != "ripgrep"
    ]
    assert sorted(entries, key=lambda entry: entry[0]) == [
        ("django", {"username": "root"}),
        ("flask", SKIPPED),
    ]
    assert _skipped_in(path) == {"django", "flask"}
    # `django` holds nothing a bare URL would lose, so no style warns about it.
    assert not [r for r in caplog.records if "'django' has" in r.getMessage()]


def test_add_does_not_repeat_a_skipped_entry(home: pathlib.Path) -> None:
    """The entry is configured, whatever machine ``add`` runs on."""
    path = write_config(
        home / ".vcspull.yaml",
        f"~/code/:\n  flask: {{repo: {FLASK}, if: {{hostname: 'nowhere-*'}}}}\n",
    )
    before = path.read_text(encoding="utf-8")
    subprocess.run(["git", "init", "-q", str(home / "code" / "flask")], check=True)

    cli(["add", "~/code/flask", "--url", FLASK, "--yes"])

    assert path.read_text(encoding="utf-8") == before
    assert _skipped_in(path) == {"flask"}


def test_add_alias_counts_entries_of_other_machines(
    home: pathlib.Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A skipped entry can get an alias, and holds the one it has."""
    path = write_config(
        home / ".vcspull.yaml",
        f"""\
~/code/:
  flask: {{repo: {FLASK}, if: {{username: root}}}}
  django: {{repo: {DJANGO}, alias: web, if: {{username: root}}}}
""",
    )
    subprocess.run(["git", "init", "-q", str(home / "code" / "flask")], check=True)

    with contextlib.suppress(SystemExit):
        cli(["add", "~/code/flask", "--url", FLASK, "--alias", "web", "--yes"])
    assert "alias 'web' equals the alias of '~/code/django'" in caplog.text
    cli(["add", "~/code/flask", "--url", FLASK, "--alias", "fl", "--yes"])

    entry = yaml.safe_load(path.read_text(encoding="utf-8"))["~/code/"]["flask"]
    assert entry == {"repo": FLASK, "alias": "fl", "if": {"username": "root"}}


@pytest.mark.parametrize("target", [".vcspull.yaml", ".config/vcspull/new.yaml"])
def test_add_alias_counts_a_definition_that_a_condition_hands_over_to(
    target: str,
    home: pathlib.Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A stronger definition for another machine does not free the alias here."""
    write_config(
        home / ".config" / "vcspull" / "base.yaml",
        f"~/code/: {{flask: {{repo: {FLASK}, alias: fl}}}}\n",
    )
    stronger = write_config(
        home / ".vcspull.yaml",
        f"~/code/:\n  flask: {{repo: {FLASK}, rev: main, if: {{username: root}}}}\n",
    )
    [in_use] = load_scoped_configs()
    assert "rev" not in in_use
    subprocess.run(["git", "init", "-q", str(home / "code" / "jq")], check=True)
    add = ["add", "~/code/jq", "--url", RIPGREP, "--alias", "fl", "--yes"]
    add += ["--file", str(home / target)]

    # With two such definitions, the weakest is still the one in use here.
    second = write_config(
        home / ".config" / "vcspull" / "conditional.yaml",
        f"~/code/:\n  flask: {{repo: {FLASK}, if: {{username: deploy}}}}\n",
    )
    with pytest.raises(SystemExit, match="1"):
        cli(add)
    assert (
        "alias 'fl' equals the alias of '~/code/flask' "
        "(alias, ~/.config/vcspull/base.yaml (user scope))"
    ) in caplog.text
    second.unlink()
    caplog.clear()
    with pytest.raises(SystemExit, match="1"):
        cli(add)
    assert "alias 'fl' equals the alias of '~/code/flask'" in caplog.text

    # A definition above both that has no condition frees the alias everywhere.
    stronger.rename(home / ".config" / "vcspull" / "middle.yaml")
    write_config(stronger, f"~/code/: {{flask: {FLASK}}}\n")
    cli(add)
    assert "alias: fl" in (home / target).read_text(encoding="utf-8")


def test_add_alias_warns_about_a_project_that_hands_over_to_the_alias(
    home: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Inside the project the alias selects two entries on this machine."""
    entry = f"flask: {{repo: {FLASK}"
    project = home / "clone"
    (project / "sub").mkdir(parents=True)
    write_config(
        project / ".vcspull.yaml", f"~/clone/sub/vendor/: {{{entry}, alias: fl}}}}\n"
    )
    write_config(
        project / "sub" / ".vcspull.yaml",
        f"./vendor/: {{{entry}, rev: main, if: {{username: root}}}}}}\n",
    )
    subprocess.run(["git", "init", "-q", str(home / "code" / "jq")], check=True)
    monkeypatch.chdir(project / "sub")
    user = write_config(home / ".vcspull.yaml", "~/code/: {}\n")
    [in_use] = load_scoped_configs()
    assert "rev" not in in_use

    add = ["add", "~/code/jq", "--url", RIPGREP, "--alias", "fl", "--yes"]
    cli([*add, "--file", str(user)])

    assert "alias 'fl' equals the alias of '~/clone/sub/vendor/flask'" in caplog.text
    assert "will select both from inside that project" in caplog.text
    assert "alias: fl" in user.read_text(encoding="utf-8")


def test_add_alias_edits_the_strongest_definition_and_says_it_is_conditional(
    home: pathlib.Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """``add`` does the same on every machine, so it cannot say which one is used."""
    caplog.set_level(logging.INFO)
    weaker = write_config(
        home / ".config" / "vcspull" / "base.yaml", f"~/code/: {{flask: {FLASK}}}\n"
    )
    stronger = write_config(
        home / ".vcspull.yaml",
        f"~/code/:\n  flask: {{repo: {FLASK}, if: {{username: root}}}}\n",
    )
    subprocess.run(["git", "init", "-q", str(home / "code" / "flask")], check=True)
    add = ["add", "~/code/flask", "--alias", "fl", "--yes"]

    with contextlib.suppress(SystemExit):
        cli([*add, "--file", str(weaker)])
    assert (
        "the strongest definition is '~/code/flask' (name, ~/.vcspull.yaml "
        "(user scope)), not the one in ~/.config/vcspull/base.yaml"
    ) in caplog.text

    cli(add)
    assert "applies only where its 'if:' matches" in caplog.text
    assert "alias: fl" in stronger.read_text(encoding="utf-8")

    caplog.clear()
    stronger.write_text(f"~/code/: {{flask: {{repo: {FLASK}}}}}\n", encoding="utf-8")
    cli(add)
    assert "file: ~/.vcspull.yaml" in caplog.text
    assert "applies only where" not in caplog.text


@pytest.mark.parametrize(
    ("root", "username", "options", "keeps_condition"),
    [
        ("{home}/code", "ana", "", True),
        ("{home}/code", "nobody-here", "", False),
        ("~/code/", "ana", "", False),
        ("~/code/", "ana", ", options: {pin: true}", True),
    ],
    ids=["other-spelling", "other-machine", "same-spelling", "pinned"],
)
def test_fmt_says_how_to_keep_two_definitions(
    root: str,
    username: str,
    options: str,
    keeps_condition: bool,
    home: pathlib.Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Joining two sections for a root leaves one of the definitions out."""
    path = write_config(
        home / ".vcspull.yaml",
        f"~/code/: {{flask: {FLASK}}}\n"
        f"{root.format(home=home)}: "
        f"{{flask: {{repo: {FLASK}, if: {{username: {username}}}{options}}}}}\n",
    )

    cli(["fmt", "--write"])

    [section] = yaml.safe_load(path.read_text(encoding="utf-8")).values()
    assert ("if" in section["flask"]) is keeps_condition
    advice = "for 'if:' to choose between two definitions, put them in two files"
    assert advice in caplog.text


class _Forge:
    """Importer that lists its repositories without a network."""

    service_name = "GitHub"

    def __init__(self, also: str | None = None) -> None:
        self.names = [name for name in (also, "flask") if name is not None]

    def fetch_repos(self, options: ImportOptions) -> t.Iterator[RemoteRepo]:
        """Yield each repository under its current URL."""
        for name in self.names:
            yield RemoteRepo(
                name=name,
                clone_url=f"https://github.com/pallets/{name}.git",
                ssh_url=f"git@github.com:pallets/{name}.git",
                html_url=f"https://github.com/pallets/{name}",
                description=None,
                language=None,
                topics=(),
                stars=0,
                is_fork=False,
                is_archived=False,
                default_branch="main",
                owner="pallets",
            )


def _import_flask(
    path: pathlib.Path,
    *,
    include_project: bool = True,
    output_json: bool = False,
    also: str | None = None,
) -> int:
    """Run ``vcspull import`` for ``flask`` and *also* into ``~/code/``."""
    return _run_import(
        _Forge(also),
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
        output_json=output_json,
        output_ndjson=False,
        color="never",
        sync=True,
        include_project=include_project,
    )


def test_import_keeps_conditions(home: pathlib.Path) -> None:
    """``import --sync`` updates the URL of a skipped entry and keeps ``if:``."""
    path = write_config(
        home / ".vcspull.yaml",
        "~/code/:\n  flask:\n    repo: git+https://github.com/mitsuhiko/flask.git\n"
        "    if: {hostname: 'nowhere-*'}\n",
    )
    assert _import_flask(path) == 0

    [entry] = yaml.safe_load(path.read_text(encoding="utf-8"))["~/code/"].values()
    assert "pallets" in entry["repo"]
    assert entry["if"] == {"hostname": "nowhere-*"}
    assert _skipped_in(path) == {"flask"}


@pytest.mark.parametrize(
    "arguments",
    [
        ["add", "~/code/flask", "--yes"],
        ["add", "~/code/flask", "--yes", "--no-merge"],
        ["add", FLASK, "--workspace", "~/code/", "--yes"],
        ["discover", "~/code", "--yes"],
        ["discover", "~/code/flask/..", "--yes"],
        ["import"],
    ],
    ids=["add", "add-no-merge", "add-url", "discover", "discover-dots", "import"],
)
@pytest.mark.parametrize("hidden", [False, True], ids=["in-use", "replaced-here"])
def test_writers_do_not_lift_a_condition_in_another_file(
    arguments: list[str],
    hidden: bool,
    home: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A copy without ``if:`` would put the repository on every machine.

    That also goes where a project replaces the entry, because the copy would
    apply outside the project. The file to edit is the stronger of two.
    """
    caplog.set_level(logging.INFO)
    for name in ("base", "work"):
        write_config(
            home / ".config" / "vcspull" / f"{name}.yaml",
            f"~/code/: {{flask: {{repo: {FLASK}, if: {{hostname: {name}}}}}}}\n",
        )
    path = write_config(home / ".vcspull.yaml", f"~/code/: {{django: {DJANGO}}}\n")
    before = path.read_text(encoding="utf-8")
    checkout = str(home / "code" / "flask")
    subprocess.run(["git", "init", "-q", checkout], check=True)
    subprocess.run(
        ["git", "-C", checkout, "remote", "add", "origin", FLASK[4:]], check=True
    )
    if hidden:
        write_config(home / "code" / ".vcspull.yaml", f"./: {{flask: {FLASK}}}\n")
        monkeypatch.chdir(home / "code")

    if arguments == ["import"]:
        assert _import_flask(path) == 0
    else:
        target = ["--file", str(path)] if hidden else []
        cli([*arguments, *target])
        assert "in ~/.config/vcspull/work.yaml" in caplog.text

    assert path.read_text(encoding="utf-8") == before


def test_add_finds_a_conditional_entry_by_its_checkout(home: pathlib.Path) -> None:
    """It can have another name, and the file to write need not exist yet."""
    write_config(
        home / ".config" / "vcspull" / "work.yaml",
        f"~/code/: {{flask-dev: {{repo: {FLASK}, path: ~/code/flask, "
        "if: {hostname: nowhere}}}\n",
    )
    checkout = home / "code" / "flask"
    subprocess.run(["git", "init", "-q", str(checkout)], check=True)

    cli(["add", str(checkout), "--url", FLASK, "--name", "web", "--yes"])

    assert not (home / ".vcspull.yaml").exists()


@pytest.mark.parametrize(
    "entry",
    [
        "{0}-dev: {{repo: {1}, path: ~/code/{0}, if: {{username: root}}}}",
        "{0}-dev: {{repo: {1}, name: {0}, if: {{username: root}}}}",
        "{0}: {{url: {1}, if: {{username: root}}}}",
        "{0}: {{rep: {1}, if: {{username: root}}}}",
        "{0}: {{repo: 5, if: {{username: root}}}}",
        "{2}: {{repo: {1}, name: {0}, if: {{username: root}}}}",
    ],
    ids=["path", "name", "url", "no-url", "bad-url", "number"],
)
@pytest.mark.parametrize("mistaken", ["flask", "django"], ids=["same", "other"])
@pytest.mark.parametrize("command", ["add", "discover", "import"])
def test_mistake_in_a_file_hides_no_condition(
    command: str,
    mistaken: str,
    entry: str,
    home: pathlib.Path,
) -> None:
    """``user`` is no condition, so the file does not load until it is corrected."""
    entries = [
        entry.format(name, url, number).replace(
            "username", "user" if name == mistaken else "username"
        )
        for number, (name, url) in enumerate((("flask", FLASK), ("django", DJANGO)))
    ]
    write_config(
        home / ".config" / "vcspull" / "work.yaml",
        f"~/code/: {{gif: /srv/if/path.git, {', '.join(entries)}}}\n",
    )
    path = write_config(home / ".vcspull.yaml", "{}\n")
    checkout = str(home / "code" / "flask")
    subprocess.run(["git", "init", "-q", checkout], check=True)
    subprocess.run(
        ["git", "-C", checkout, "remote", "add", "origin", FLASK[4:]], check=True
    )

    if command == "import":
        assert _import_flask(path) == 0
    else:
        cli([command, checkout if command == "add" else "~/code", "--yes"])

    assert "flask" not in path.read_text(encoding="utf-8")


def test_add_does_not_depend_on_other_files_that_do_not_load(
    home: pathlib.Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """They stop the commands that use them, and adding elsewhere is not one."""
    others = home / ".config" / "vcspull"
    write_config(others / "broken.yaml", "~/code/: {app: [\n")
    write_config(
        others / "home.yaml",
        f"~/code/: {{app: {{repo: {DJANGO}, path: ~nosuchuser/app}}}}\n",
    )
    write_config(
        others / "mistake.yaml",
        f"~/code/: {{app: {{repo: {DJANGO}, if: {{user: ana}}}}, "
        f"flask: {{repo: {FLASK}{WEB}}}}}\n",
    )
    path = write_config(home / ".vcspull.yaml", f"~/code/: {{django: {DJANGO}}}\n")

    cli(["add", FLASK, "--workspace", "~/code/", "--yes"])

    assert [repo["name"] for repo in load_configs([path])] == ["django", "flask"]
    [warning] = [text for text in caplog.messages if "not checked" in text]
    assert warning.startswith("~/.config/vcspull/broken.yaml could not be read (")


@pytest.mark.parametrize("as_json", [False, True])
def test_import_keeps_a_warning_out_of_json(
    as_json: bool,
    home: pathlib.Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """The warning goes to standard output, where JSON has to parse."""
    write_config(home / ".config" / "vcspull" / "broken.yaml", "~/code/: {app: [\n")

    path = write_config(home / ".vcspull.yaml", "{}\n")
    assert _import_flask(path, output_json=as_json) == 0

    warned = any("conditions in it were not checked" in m for m in caplog.messages)
    assert warned != as_json


def test_import_checks_the_entries_of_other_files(
    home: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """One has a checkout under another name, and one overrides the new entry."""
    write_config(
        home / ".config" / "vcspull" / "web.yaml",
        f"~/code/: {{web: {{repo: {DJANGO}, path: ~/code/django}}}}\n",
    )
    path = write_config(home / ".vcspull.yaml", "{}\n")
    project = home / "code"
    project.mkdir(exist_ok=True)
    write_config(project / ".vcspull.yaml", f"./: {{flask: {DJANGO}}}\n")
    monkeypatch.chdir(project)

    assert _import_flask(path, also="django") == 0

    assert [repo["name"] for repo in load_configs([path])] == ["flask"]
    [note] = [text for text in caplog.messages if "has no effect here" in text]
    assert note == (
        "! 'flask' has no effect here: ~/code/.vcspull.yaml overrides it, "
        f"with the URL {DJANGO}"
    )


@pytest.mark.parametrize("command", ["add", "discover", "import"])
@pytest.mark.parametrize(
    "new", [".vcspull.yaml", ".config/vcspull/new.yaml", "code/.vcspull.yaml"]
)
def test_naming_a_new_file_does_not_lift_a_condition(
    new: str,
    command: str,
    home: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """The file is not in use yet, and will be as soon as it is written."""
    write_config(
        home / ".config" / "vcspull" / "work.yaml",
        f"~/code/: {{flask: {{repo: {FLASK}{ELSEWHERE}}}}}\n",
    )
    checkout = home / "code" / "flask"
    subprocess.run(["git", "init", "-q", str(checkout)], check=True)
    subprocess.run(
        ["git", "-C", str(checkout), "remote", "add", "origin", FLASK[4:]], check=True
    )
    monkeypatch.chdir(home / "code")

    def write(file: pathlib.Path) -> None:
        if command == "import":
            assert _import_flask(file) == 0
            return
        target = str(checkout if command == "add" else checkout.parent)
        cli([command, target, "--file", str(file), "--yes"])

    write(home / new)
    [flask] = load_scoped_configs()
    assert "skip_reason" in flask
    if command == "add":
        assert "will be created" not in caplog.text

    # Only a file that stays out of use can have a definition of its own.
    write(home / "server.yaml")
    assert "flask" in (home / "server.yaml").read_text(encoding="utf-8")


@pytest.mark.parametrize("command", ["add", "discover", "import"])
@pytest.mark.parametrize("exists", [True, False], ids=["there", "not-yet"])
@pytest.mark.parametrize("link", [".vcspull.yaml", ".config/vcspull/dotfiles.yaml"])
def test_naming_a_linked_file_does_not_lift_a_condition(
    link: str,
    exists: bool,
    command: str,
    home: pathlib.Path,
) -> None:
    """Dotfiles are often edited where the link in the home directory leads."""
    write_config(
        home / ".config" / "vcspull" / "work.yaml",
        f"~/code/: {{flask: {{repo: {FLASK}{ELSEWHERE}}}}}\n",
    )
    target = home / "dotfiles" / "vcspull.yaml"
    target.parent.mkdir()
    if exists:
        write_config(target, "{}\n")
    (home / link).symlink_to(target)
    checkout = str(home / "code" / "flask")
    subprocess.run(["git", "init", "-q", checkout], check=True)
    subprocess.run(
        ["git", "-C", checkout, "remote", "add", "origin", FLASK[4:]], check=True
    )

    if command == "import":
        assert _import_flask(target) == 0
    else:
        source = checkout if command == "add" else "~/code"
        cli([command, source, "--file", str(target), "--yes"])

    [flask] = load_scoped_configs()
    assert "skip_reason" in flask


def test_project_file_named_without_project_files_is_not_in_use(
    home: pathlib.Path,
) -> None:
    """``--no-project`` leaves it out, so ``--file`` reads it on its own."""
    (home / "code").mkdir()
    project = write_config(home / "code" / ".vcspull.yaml", "{}\n")

    for path in (project, home / "code" / ".vcspull.json"):
        assert in_active_stack(path, cwd=project.parent)
        assert not in_active_stack(path, cwd=project.parent, include_project=False)


@pytest.mark.parametrize("option", ["--file", "--no-project"])
@pytest.mark.parametrize("command", ["add", "discover", "import"])
def test_writers_ignore_conditions_of_files_not_in_use(
    command: str,
    option: str,
    home: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A file read on its own is never combined with the entry that has ``if:``."""
    checkout = home / "code" / "flask"
    subprocess.run(["git", "init", "-q", str(checkout)], check=True)
    subprocess.run(
        ["git", "-C", str(checkout), "remote", "add", "origin", FLASK[4:]], check=True
    )
    monkeypatch.chdir(home / "code")
    conditional, root = home / ".config" / "vcspull" / "work.yaml", "~/code/"
    if option == "--no-project":
        conditional, root = home / "code" / ".vcspull.yaml", "./"
    write_config(
        conditional,
        f"{root}: {{flask: {{repo: {FLASK}, if: {{hostname: 'nowhere-*'}}}}}}\n",
    )
    in_use = write_config(home / ".vcspull.yaml", "{}\n")
    alone = in_use
    if option == "--file":
        alone = write_config(home / "server.yaml", "{}\n")

    def write(path: pathlib.Path, *, include_project: bool) -> None:
        if command == "import":
            assert _import_flask(path, include_project=include_project) == 0
            return
        arguments = [] if include_project else ["--no-project"]
        if path != in_use:
            arguments += ["--file", str(path)]
        target = str(checkout if command == "add" else checkout.parent)
        cli([command, target, *arguments, "--yes"])

    write(in_use, include_project=True)
    assert in_use.read_text(encoding="utf-8") == "{}\n"

    write(alone, include_project=option != "--no-project")
    assert [repo["name"] for repo in load_configs([alone])] == ["flask"]


def test_alias_is_shared_only_between_entries_that_apply(
    home: pathlib.Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A machine that uses one of two entries has no clash to report."""
    path = write_config(
        home / ".vcspull.yaml",
        f"""\
~/code/:
  flask: {{repo: {FLASK}, alias: web}}
  django: {{repo: {DJANGO}, alias: web, if: {{username: root}}}}
""",
    )
    for username, clashes in (("ana", 0), ("root", 1)):
        machine = dataclasses.replace(LAPTOP, username=username)
        notices: list[config.HandleNotice] = []
        load_configs([path], machine=machine, notices_out=notices)
        assert len(notices) == clashes, username

        monkeypatch.setenv("LOGNAME", username)
        cli(["config", "ls"])
        assert capsys.readouterr().out.count("handle 'web'") == clashes


FILE = f"""\
# The workstation has the disk for these.
if:
  # its name
  hostname: nowhere-*
~/code/:
  flask: {FLASK}
  django: {{repo: {DJANGO}, if: {{username: ana}}}}
"""
"""A file with a condition of its own, which no machine meets."""


@pytest.mark.parametrize(
    ("of_file", "of_entry", "reason"),
    [
        ("{username: ana}", "{unix_group: docker}", None),
        ("{username: ana}", "{unix_group: wheel}", "not in the Unix group 'wheel'"),
        ("{username: bo}", "{unix_group: docker}", "username 'ana' does not match"),
        ("{username: bo}", "{unix_group: wheel}", "username 'ana' does not match"),
    ],
    ids=["both", "file-only", "entry-only", "neither"],
)
def test_condition_of_a_file_adds_to_those_of_its_entries(
    of_file: str,
    of_entry: str,
    reason: str | None,
    tmp_path: pathlib.Path,
) -> None:
    """An entry applies where its file does, and there its own condition decides."""
    path = write_config(
        tmp_path / "repos.yaml",
        f"~/code/:\n  flask: {{repo: {FLASK}, if: {of_entry}}}\n  django: {DJANGO}\n"
        f"if: {of_file}\n",
    )
    assert SCHEMA.is_valid(yaml.safe_load(path.read_text(encoding="utf-8")))

    flask, django = load_configs([path], machine=LAPTOP)

    found = flask.get("skip_reason")
    assert found is reason is None or (found or "").startswith(str(reason))
    assert ("skip_reason" in django) == ("bo" in of_file)


@pytest.mark.parametrize(
    ("content", "problem"),
    [
        (
            "if: {{host: laptop}}\n{}",
            "if.host: unknown condition; expected one of",
        ),
        ("if:\n{}", "if: expected a mapping such as {hostname: laptop}"),
        ("if: hostname == laptop\n{}", "if: expected a mapping such as {hostname"),
        ("if: {{flask: here}}\n{}", "if.flask: unknown condition"),
        ("if: {{username: a}}\n{}if: {{username: b}}\n", "'if' is there twice"),
    ],
    ids=["misspelled", "empty", "expression", "repository", "twice"],
)
def test_bad_condition_of_a_file_stops_every_command(
    content: str,
    problem: str,
    home: pathlib.Path,
    capsys: pytest.CaptureFixture[str],
    caplog: pytest.LogCaptureFixture,
) -> None:
    """No command guesses where the file applies, and none writes it."""
    path = write_config(
        home / ".vcspull.yaml", content.format(f"~/code/: {{flask: {FLASK}}}\n")
    )
    before = path.read_text(encoding="utf-8")
    subprocess.run(["git", "init", "-q", str(home / "code" / "ripgrep")], check=True)

    for arguments in (
        ["list"],
        ["sync", "--all"],
        ["fmt", "--write"],
        ["migrate", "--write"],
        ["discover", "~/code", "--yes"],
        ["add", "~/code/ripgrep", "--url", RIPGREP, "--yes"],
    ):
        caplog.clear()
        with pytest.raises((SystemExit, exc.VCSPullError)) as stopped:
            cli(arguments)
        output = capsys.readouterr().err + caplog.text + str(stopped.value)
        assert f"~/.vcspull.yaml: {problem}" in output, arguments
    assert _import_flask(path) == 1
    assert path.read_text(encoding="utf-8") == before


def test_json_file_has_one_condition(tmp_path: pathlib.Path) -> None:
    """JSON readers keep the last of two members, which would hide the first."""
    path = tmp_path / "repos.json"
    path.write_text(
        '{"if": {"username": "bo"}, "~/code/": {}, "if": {"username": "ana"}}'
    )
    with pytest.raises(exc.VCSPullError, match="'if' is there twice at the top"):
        load_configs([path], machine=LAPTOP)


def test_commands_name_a_file_that_does_not_apply(
    home: pathlib.Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """``sync`` and ``config ls`` need one line for it, however much it holds."""
    monkeypatch.setattr("socket.gethostname", lambda: "laptop")
    write_config(home / ".config" / "vcspull" / "big.yaml", FILE)
    write_config(home / ".vcspull.yaml", f"~/code/: {{ripgrep: {RIPGREP}}}\n")
    reason = "hostname 'laptop' does not match 'nowhere-*'"

    cli(["sync", "--all", "--dry-run"])
    output = capsys.readouterr().out
    assert f"- skipped 2 repositories in ~/.config/vcspull/big.yaml: {reason}" in output
    assert "~/code/django" not in output

    cli(["sync", "flask", "--dry-run"])
    assert f"- skipped ~/code/flask: {reason}" in capsys.readouterr().out

    cli(["sync", "--all", "--dry-run", "--json"])
    rows = json.loads(capsys.readouterr().out)
    skipped = {row["name"]: row["detail"] for row in rows if "skipped" in row.values()}
    assert skipped == {"flask": reason, "django": reason}

    cli(["config", "ls"])
    output = capsys.readouterr().out
    assert f"big.yaml  2 repos (skipped here: {reason})\n" in output
    assert "1 repository in effect." in output
    assert "definitions skipped here" not in output, "the file's line says it all"

    cli(["list"])
    assert capsys.readouterr().out.count(f"(skipped here: {reason})") == 2


@pytest.mark.parametrize(
    "arguments",
    [
        *(case.arguments for case in WRITERS),
        ["add", "~/code/ripgrep", "--url", RIPGREP, "--yes", "--no-merge"],
        ["add", "~/code/flask", "--alias", "fl", "--yes"],
        ["discover", "~/code", "--yes", "--no-merge"],
        ["import"],
    ],
    ids=[
        *(case.test_id for case in WRITERS),
        "add-no-merge",
        "add-alias",
        "discover-no-merge",
        "import",
    ],
)
@pytest.mark.parametrize("suffix", ["yaml", "json"])
def test_writers_keep_the_condition_of_a_file(
    suffix: str,
    arguments: list[str],
    home: pathlib.Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Without it, a file for one machine would apply on all of them."""
    path = home / f".vcspull.{suffix}"
    content = FILE.replace("{repo:", "{shallow: true, repo:")
    if suffix == "json":
        content = json.dumps(yaml.safe_load(content), indent=2)
    path.write_text(content, encoding="utf-8")
    for name, url in (("flask", FLASK), ("ripgrep", RIPGREP)):
        checkout = str(home / "code" / name)
        subprocess.run(["git", "init", "--quiet", checkout], check=True)
        subprocess.run(
            ["git", "-C", checkout, "remote", "add", "origin", url[4:]], check=True
        )

    if arguments == ["import"]:
        assert _import_flask(path, also="click") == 0
    else:
        cli(arguments)

    text = path.read_text(encoding="utf-8")
    assert text != content
    written = yaml.safe_load(text)
    assert next(iter(written.items())) == ("if", {"hostname": "nowhere-*"})
    assert set(written) == {"if", "~/code/"}, "it is not taken for a workspace root"
    if suffix == "yaml":
        assert text.startswith(FILE[: FILE.index("~/code/")])
    adds = arguments[0] in {"add", "discover", "import"}
    warning = f"vcspull skips ~/.vcspull.{suffix} on this machine, with all you add"
    assert (warning in caplog.text) == adds


def test_saving_a_file_keeps_its_condition(tmp_path: pathlib.Path) -> None:
    """A caller that says nothing about it keeps it, and one that does changes it."""
    path = write_config(tmp_path / "repos.yaml", FILE)
    condition = {"hostname": "nowhere-*"}

    config.save_config(path, {})
    assert yaml.safe_load(path.read_text(encoding="utf-8")) == {"if": condition}
    config.save_config_items(path, [("~/a/", {"x": FLASK}), ("~/a/", {"y": DJANGO})])
    config.save_config(path, {"~/a/": {}, "if": {"username": "ana"}})
    assert yaml.safe_load(path.read_text(encoding="utf-8")) == {
        "if": {"username": "ana"},
        "~/a/": {},
    }
    assert path.read_text(encoding="utf-8").count("if:") == 1


@pytest.mark.parametrize(
    "arguments",
    [
        ["add", "~/code/flask", "--yes"],
        ["discover", "~/code", "--yes"],
        ["import"],
    ],
    ids=["add", "discover", "import"],
)
@pytest.mark.parametrize("broken", [False, True], ids=["loads", "does-not-load"])
def test_writers_do_not_lift_the_condition_of_another_file(
    broken: bool,
    arguments: list[str],
    home: pathlib.Path,
) -> None:
    """The repository is configured, if only for the machines of that file."""
    content = FILE.replace("username", "user") if broken else FILE
    write_config(home / ".config" / "vcspull" / "big.yaml", content)
    path = write_config(home / ".vcspull.yaml", f"~/code/: {{ripgrep: {RIPGREP}}}\n")
    before = path.read_text(encoding="utf-8")
    checkout = str(home / "code" / "flask")
    subprocess.run(["git", "init", "-q", checkout], check=True)
    subprocess.run(
        ["git", "-C", checkout, "remote", "add", "origin", FLASK[4:]], check=True
    )

    if arguments == ["import"]:
        assert _import_flask(path) == 0
    else:
        cli(arguments)

    assert path.read_text(encoding="utf-8") == before


def test_weaker_file_is_used_where_a_whole_file_does_not_apply(
    home: pathlib.Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """The entries hand over as if each had the condition, and so do their groups."""
    fork = "git+https://github.com/ana/flask.git"
    write_config(
        home / ".config" / "vcspull" / "base.yaml",
        f"~/code/: {{flask: {{repo: {fork}, groups: [web]}}}}\n",
    )
    write_config(
        home / ".vcspull.yaml",
        "if: {username: root}\n"
        f"~/code/: {{flask: {{repo: {FLASK}, groups: [work]}}}}\n",
    )

    [flask] = load_scoped_configs()
    assert (flask["url"], flask["groups"]) == (fork, ["web"])
    assert "~/.vcspull.yaml does not override ~/.config/vcspull/" in caplog.text
    cli(["sync", "--group", "work", "--dry-run"])

    here = dataclasses.replace(LAPTOP, username="root")
    [flask] = load_scoped_configs(machine=here)
    assert (flask["url"], flask["groups"]) == (FLASK, ["work"])


def test_worktree_prune_keeps_what_a_file_for_other_machines_names(
    worktrees: pathlib.Path,
) -> None:
    """A checkout from when the file applied keeps its worktrees."""
    path = worktrees / ".vcspull.yaml"
    condition = "if: {env: {VCSPULL_ROLE: web}}\n"
    entries = path.read_text(encoding="utf-8").replace(f"    {condition}", "")
    path.write_text(condition + entries)

    cli(["worktree", "prune", "--yes"])

    assert len(list(worktrees.glob("flask-*"))) == 2


def test_file_for_another_user_may_name_a_home_that_is_not_here(
    home: pathlib.Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """The user exists only on the machines that the file is for."""
    write_config(
        home / ".vcspull.yaml",
        "if: {username: nosuchuser}\n"
        f"~/code/: {{flask: {{repo: {FLASK}, path: ~nosuchuser/flask}}}}\n",
    )
    cli(["sync", "--all"])
    assert "- skipped ~nosuchuser/flask: username 'ana'" in capsys.readouterr().out


def test_project_file_cannot_ask_about_variables_at_its_top(
    home: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """The limit of project files covers every place that a condition can have."""
    (home / "clone").mkdir()
    monkeypatch.chdir(home / "clone")
    path = write_config(
        home / "clone" / ".vcspull.yaml",
        f"if: {{env: {{HOME: '*'}}}}\n./vendor/: {{flask: {FLASK}}}\n",
    )
    before = path.read_text(encoding="utf-8")

    assert load_scoped_configs() == []
    assert "project configs cannot use if.env (pass" in caplog.text
    cli(["config", "ls"])
    assert "1 repo (env condition, skipped)" in capsys.readouterr().out
    cli(["fmt", "--all", "--write"])
    assert path.read_text(encoding="utf-8") == before

    [flask] = load_scoped_configs(path)
    assert "skip_reason" not in flask
    path.write_text(before.replace("env: {HOME: '*'}", "username: root"))
    [flask] = load_scoped_configs()
    assert flask["skip_reason"] == "username 'ana' does not match 'root'"


def test_facts_list_the_variables_of_a_whole_file(home: pathlib.Path) -> None:
    """``vcspull facts`` prints what the files ask about, wherever they do."""
    write_config(
        home / ".vcspull.yaml",
        "if: {env: {VCSPULL_ROLE: web}}\n"
        f"~/code/: {{flask: {{repo: {FLASK}, if: {{env: {{CI: '1'}}}}}}}}\n",
    )
    assert config.condition_variables() == ["CI", "VCSPULL_ROLE"]


def test_add_accepts_a_file_with_the_home_of_another_machines_user(
    home: pathlib.Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """The home need not exist here, and an alias in the file is still taken."""
    entry = f"~/code/: {{app: {{repo: {DJANGO}, path: ~nosuchuser/app, alias: web}}}}\n"
    path = write_config(home / ".vcspull.yaml", f"if: {{username: bob}}\n{entry}")
    checkout = home / "code" / "ripgrep"
    subprocess.run(["git", "init", "-q", str(checkout)], check=True)
    add = ["add", str(checkout), "--url", RIPGREP, "--yes", "--alias"]

    with pytest.raises(SystemExit, match="1"):
        cli([*add, "web"])
    assert "alias 'web' equals the alias of '~nosuchuser/app'" in caplog.text
    cli([*add, "rg"])

    section = yaml.safe_load(path.read_text(encoding="utf-8"))["~/code/"]
    assert section["ripgrep"]["alias"] == "rg"


def test_whole_file_for_another_machine_replaces_nothing_here(
    home: pathlib.Path,
    capsys: pytest.CaptureFixture[str],
    caplog: pytest.LogCaptureFixture,
) -> None:
    """The alias and the groups that weaker files give stay known."""
    write_config(
        home / ".config" / "vcspull" / "base.yaml",
        f"~/code/:\n  flask: {{repo: {FLASK}, alias: fl}}\n"
        f"  django: {{repo: {DJANGO}, groups: [web], if: {{username: bob}}}}\n",
    )
    write_config(
        home / ".vcspull.yaml",
        f"if: {{username: root}}\n~/code/:\n  flask: {FLASK}\n"
        f"  django: {{repo: {DJANGO}, groups: [docs]}}\n",
    )

    cli(["list", "--group", "web"])
    assert "No repositories" in capsys.readouterr().out
    assert "not in the group 'web' here" in caplog.text

    subprocess.run(["git", "init", "-q", str(home / "code" / "jq")], check=True)
    with pytest.raises(SystemExit, match="1"):
        cli(["add", "~/code/jq", "--url", RIPGREP, "--alias", "fl", "--yes"])
    assert "alias 'fl' equals the alias of '~/code/flask'" in caplog.text
