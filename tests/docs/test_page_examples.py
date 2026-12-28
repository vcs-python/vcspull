"""Run the examples on documentation pages and compare what they print."""

from __future__ import annotations

import collections
import json
import os
import pathlib
import re
import shlex
import subprocess
import sys
import textwrap
import typing as t

import pytest

from tests.helpers import write_config
from vcspull._internal.machine import Machine
from vcspull.cli import SYNC_DESCRIPTION
from vcspull.config import load_configs
from vcspull.validator import CONDITIONS

DOCS = pathlib.Path(__file__).parents[2] / "docs"
FENCE = re.compile(
    r"^(?P<indent> *)```(?P<info>yaml|vcspull-console)\n(?P<body>.*?)^(?P=indent)```$",
    re.MULTILINE | re.DOTALL,
)
YAML_PATH = re.compile(r"`(?P<path>[^`\s]+\.yaml)`")


class Example(t.NamedTuple):
    """One command on a page with the files shown before it."""

    test_id: str
    files: dict[str, str]
    command: str
    output: str


def _examples(page: str) -> t.Iterator[Example]:
    """Yield the commands of *page*.

    A YAML block is the content of the first file named in the paragraph that
    introduces it. One without a file is only there to be read.
    """
    text = (DOCS / page).read_text(encoding="utf-8")
    files: dict[str, str] = {}
    for fence in FENCE.finditer(text):
        body = textwrap.dedent(fence["body"])
        if fence["info"] == "yaml":
            intro = text[: fence.start()].rstrip().rsplit("\n\n", 1)[-1]
            if named := YAML_PATH.search(intro):
                files[named["path"]] = body
            continue
        command, _, output = body.partition("\n")
        command = command.removeprefix("$ ")
        yield Example(f"{page}:{command}", dict(files), command, output)


# How many commands each page shows, so that a renamed fence stops the run.
PAGES = {
    "cli/facts.md": 4,
    "configuration/groups.md": 7,
    "project/adr/0003-repository-groups.md": 2,
    "configuration/conditions.md": 6,
    "project/adr/0004-per-machine-conditions.md": 3,
}
# The pages describe a machine named `laptop` and a user in no special group. Only
# the reading of the facts is replaced; every command compares them as usual.
RUN = """\
import os
from vcspull import config
from vcspull._internal.machine import Machine
from vcspull.cli import SYNC_DESCRIPTION
from vcspull.cli import cli, facts
config.read_machine = facts.read_machine = lambda: Machine(
    env=os.environ, hostname="laptop", username="ana", unix_groups=frozenset({"ana"})
)
cli()
"""
EXAMPLES = [example for page in PAGES for example in _examples(page)]
assert collections.Counter(e.test_id.partition(":")[0] for e in EXAMPLES) == PAGES


def _run(command: str, home: pathlib.Path) -> str:
    """Return what *command*, with any ``NAME=value`` before it, prints in *home*."""
    words = shlex.split(command)
    program = words.index("vcspull")
    result = subprocess.run(
        [sys.executable, "-c", RUN, *words[program + 1 :]],
        cwd=home,
        env={
            **{k: v for k, v in os.environ.items() if not k.startswith("VCSPULL_")},
            "HOME": str(home),
            "XDG_CONFIG_HOME": str(home / ".config"),
            "NO_COLOR": "1",
            **dict(word.split("=", 1) for word in words[:program]),
        },
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        check=False,
    )
    return result.stdout


@pytest.mark.parametrize(
    list(Example._fields), EXAMPLES, ids=[example.test_id for example in EXAMPLES]
)
def test_page_example_prints_what_the_page_shows(
    test_id: str,
    files: dict[str, str],
    command: str,
    output: str,
    tmp_path: pathlib.Path,
) -> None:
    """Each command prints the output shown under it."""
    for name, content in files.items():
        path = tmp_path / name.removeprefix("~/")
        path.parent.mkdir(parents=True, exist_ok=True)
        write_config(path, content)

    assert _run(command, tmp_path) == output


def test_fragment_on_the_conditions_page_does_what_the_page_says(
    tmp_path: pathlib.Path,
) -> None:
    """The ``if:`` without an entry applies on the machines named under it."""
    text = (DOCS / "configuration/conditions.md").read_text(encoding="utf-8")
    [body] = [f["body"] for f in FENCE.finditer(text) if f["body"].startswith("if:")]
    entry = textwrap.indent(body, "    ")
    path = write_config(
        tmp_path / "one.yaml",
        f"~/code/:\n  flask:\n    repo: git+https://github.com/pallets/flask.git\n{entry}",
    )

    def applies(hostname: str, group: str) -> bool:
        machine = Machine(
            env={}, hostname=hostname, username="ana", unix_groups=frozenset({group})
        )
        [repo] = load_configs([path], machine=machine)
        return "skip_reason" not in repo

    assert applies("workstation-2", "docker")
    assert applies("desktop", "docker")
    assert not applies("desktop", "ana")
    assert not applies("laptop", "docker")


def test_conditions_in_the_table_are_ones_an_entry_can_have(
    tmp_path: pathlib.Path,
) -> None:
    """Each condition in the table loads, and covers a key of its own."""
    text = (DOCS / "configuration/conditions.md").read_text(encoding="utf-8")
    table = text.partition("| Where the entry applies |")[2].partition("\n\n")[0]
    conditions = re.findall(r"^\| [^|]+ \| `([^`]+)`", table, re.MULTILINE)
    assert {c.partition(":")[0] for c in conditions} == set(CONDITIONS)

    for condition in conditions:
        path = write_config(
            tmp_path / "one.yaml",
            f"~/code/:\n  f:\n    repo: git+https://e.com/f\n    if: {{{condition}}}\n",
        )
        assert load_configs([path])


def test_commands_in_the_groups_table_select_from_the_example(
    tmp_path: pathlib.Path,
) -> None:
    """Each command in the table finds entries in the file at the top."""
    [first, *_] = _examples("configuration/groups.md")
    write_config(tmp_path / ".vcspull.yaml", first.files["~/.vcspull.yaml"])
    text = (DOCS / "configuration/groups.md").read_text(encoding="utf-8")
    commands = re.findall(r"^\| [^|]+ \| `(vcspull [^`]+)` \|$", text, re.MULTILINE)
    assert len(commands) == 7

    for command in commands:
        if "worktree" in command:
            assert _run(command, tmp_path).startswith("No repositories with worktrees")
            continue
        if command.startswith("vcspull sync"):
            command += " --dry-run"
        output = _run(command, tmp_path)
        assert "django" in output, command
        assert "requests" not in output, command


TIKTOKEN = "~/study/ai/: {tiktoken: git+https://github.com/openai/tiktoken.git}\n"
MEMBER = "~/code/: {NAME: {repo: git+https://github.com/ORG/NAME.git, groups: [web]}}\n"
FLASK = MEMBER.replace("NAME", "flask").replace("ORG", "pallets")
DJANGO = MEMBER.replace("NAME", "django").replace("ORG", "django")


DOCS_ENTRIES = """\
~/work/libtmux/:
  docs: {repo: git+https://github.com/tmux-python/libtmux-docs.git, alias: libtmux-docs}
~/study/python/: {docs: git+https://github.com/python/cpython-docs.git}
"""


def _json_shown(page: str, command: str) -> str:
    """Return the first JSON that *page* shows after *command*."""
    after = (DOCS / page).read_text(encoding="utf-8").partition(f"$ {command}\n")[2]
    start = re.search(r'^(\[\n|\{")', after, re.MULTILINE)
    assert start
    return after[start.start() :].partition("```")[0]


@pytest.mark.parametrize(
    ("page", "command", "content"),
    [
        ("cli/list.md", "vcspull list --json", TIKTOKEN + FLASK),
        ("cli/list.md", "vcspull list --ndjson", TIKTOKEN + FLASK),
        ("cli/search.md", "vcspull search --json django", DJANGO),
        ("configuration/aliases.md", "vcspull list --json docs", DOCS_ENTRIES),
    ],
    ids=["list-json", "list-ndjson", "search-json", "list-alias-json"],
)
def test_page_shows_the_json_a_command_prints(
    page: str,
    command: str,
    content: str,
    tmp_path: pathlib.Path,
) -> None:
    """The first JSON after the command is its output, to the character."""
    write_config(tmp_path / ".vcspull.yaml", content)

    assert _json_shown(page, command) == _run(command, tmp_path)


@pytest.mark.parametrize(
    ("page", "command", "content"),
    [
        ("cli/status.md", "vcspull status --json flask tiktoken", TIKTOKEN),
        ("cli/status.md", "vcspull status --ndjson flask tiktoken", TIKTOKEN),
        ("cli/sync.md", "vcspull sync --json --all", ""),
        ("cli/sync.md", "vcspull sync --dry-run --json --all", TIKTOKEN),
        ("cli/sync.md", "vcspull sync --dry-run --ndjson --all", TIKTOKEN),
    ],
    ids=["status-json", "status-ndjson", "sync-json", "plan-json", "plan-ndjson"],
)
def test_page_shows_the_json_about_a_checkout(
    page: str,
    command: str,
    content: str,
    tmp_path: pathlib.Path,
) -> None:
    """Each row is what the command prints, but for revisions and durations.

    ``status`` prints a row when its checkout is done, so the order can differ.
    """
    remote = tmp_path / "remote"
    author = ["-c", "user.name=ana", "-c", "user.email=ana@example.com"]
    subprocess.run(["git", "init", "--quiet", "-b", "main", str(remote)], check=True)
    subprocess.run(
        ["git", "-C", str(remote), *author, "commit", "-q", "--allow-empty", "-m", "a"],
        check=True,
    )
    write_config(
        tmp_path / ".vcspull.yaml",
        f"{content}~/code/: {{flask: 'git+file://{remote}'}}\n",
    )
    _run("vcspull sync flask", tmp_path)

    def rows(text: str) -> list[str]:
        text = re.sub(r'"[0-9a-f]{40}"|(?<="duration_ms": )\d+', "0", text)
        return sorted(re.split(r"^(?=(?:  )?\{)", text, flags=re.MULTILINE))

    assert rows(_json_shown(page, command)) == rows(_run(command, tmp_path))


def test_filters_on_the_status_page_find_the_missing_repository(
    tmp_path: pathlib.Path,
) -> None:
    """Each filter fits its output, and leaves out a skipped entry."""
    write_config(
        tmp_path / ".vcspull.yaml",
        f"{TIKTOKEN}{FLASK}~/work/: {{django: {{repo: "
        "git+https://github.com/django/django.git, if: {hostname: workstation}}}\n",
    )
    (tmp_path / "code" / "flask" / "not-a-checkout").mkdir(parents=True)
    rows = json.loads(_run("vcspull status --json", tmp_path))
    text = (DOCS / "cli/status.md").read_text(encoding="utf-8")
    filters = re.findall(
        r"--(json|ndjson)[\\\s]*\| jq (?:-r )?'(.*?)select\((.*?)\)", text, re.DOTALL
    )
    assert len(filters) == text.count("select(") > 0

    for output, unpack, selector in filters:
        assert unpack == {"json": ".[] | ", "ndjson": ""}[output]
        wanted = {
            field: json.loads(value)
            for field, value in re.findall(r"\.(\w+) == ([\w\"]+)", selector)
        }
        assert len(wanted) == selector.count("=="), selector
        found = [
            row.get("name")
            for row in rows
            if row["reason"] == wanted["reason"]
            and all(row[field] == value for field, value in wanted.items())
        ]
        assert found == ([None] if wanted == {"reason": "summary"} else ["tiktoken"])


def test_python_on_the_scopes_page_leaves_out_skipped_entries(
    tmp_path: pathlib.Path,
) -> None:
    """The snippet for API callers returns what ``sync`` would work on."""
    write_config(
        tmp_path / ".vcspull.yaml",
        f"{FLASK}~/work/: {{django: {{repo: "
        "git+https://github.com/django/django.git, if: {hostname: 'nowhere-*'}}}\n",
    )
    text = (DOCS / "configuration/scopes.md").read_text(encoding="utf-8")
    [snippet] = re.findall(r"^```python\n(.*?)^```$", text, re.MULTILINE | re.DOTALL)
    result = subprocess.run(
        [sys.executable, "-c", f"{snippet}\nprint([repo['name'] for repo in repos])"],
        cwd=tmp_path,
        env={**os.environ, "HOME": str(tmp_path), "XDG_CONFIG_HOME": str(tmp_path)},
        capture_output=True,
        text=True,
        check=True,
    )
    assert result.stdout == "['flask']\n"


def test_variable_set_for_the_example_file_is_the_one_it_compares() -> None:
    """``NAME=value vcspull`` selects something only with the name in the file."""
    root = DOCS.parent
    example = (root / "examples" / "conditions.yaml").read_text(encoding="utf-8")
    page = (root / "docs/configuration/index.md").read_text(encoding="utf-8")

    for text in (SYNC_DESCRIPTION, page):
        [assignment] = re.findall(r"(\w+=\w+) vcspull sync --all", text)
        name, _, value = assignment.partition("=")
        assert f"{name}: {value}" in example

    guide = (root / "docs/configuration/conditions.md").read_text(encoding="utf-8")
    [(name, value)] = re.findall(r"^\$ export (\w+)=(\w+)$", guide, re.MULTILINE)
    assert guide.count(f"{name}: {value}") == 2
