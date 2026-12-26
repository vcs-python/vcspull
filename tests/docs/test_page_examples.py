"""Run the examples on documentation pages and compare what they print."""

from __future__ import annotations

import collections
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
    "configuration/groups.md": 7,
    "project/adr/0003-repository-groups.md": 2,
}
EXAMPLES = [example for page in PAGES for example in _examples(page)]
assert collections.Counter(e.test_id.partition(":")[0] for e in EXAMPLES) == PAGES


def _run(command: str, home: pathlib.Path) -> str:
    """Return what *command* prints in *home*."""
    program, *arguments = shlex.split(command)
    assert program == "vcspull"
    result = subprocess.run(
        [sys.executable, "-c", "from vcspull.cli import cli; cli()", *arguments],
        cwd=home,
        env={
            **{k: v for k, v in os.environ.items() if not k.startswith("VCSPULL_")},
            "HOME": str(home),
            "XDG_CONFIG_HOME": str(home / ".config"),
            "NO_COLOR": "1",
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
