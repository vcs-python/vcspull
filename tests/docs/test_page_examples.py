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
import types
import typing as t

import pytest
import yaml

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
HOME_FILE = "~/.vcspull.yaml"


class Checkout(t.NamedTuple):
    """A Git checkout that a command finds, as a clone of *url* left it.

    It is *behind* its remote by that many commits. *dirty* changes a tracked
    file, *inside* is another checkout below it, and each of *worktrees* is a
    folder with the tag or branch checked out there.
    """

    path: str
    url: str = ""
    behind: int = 0
    dirty: bool = False
    inside: str = ""
    tags: tuple[str, ...] = ()
    branches: tuple[str, ...] = ()
    worktrees: tuple[tuple[str, str], ...] = ()


class Scene(t.NamedTuple):
    """What a command needs that its page does not show.

    *files* are those the page describes in words, and *without* are parts of
    the home file that the command runs before. *remotes* are URLs to clone
    from. With *answers*, the command runs only on a terminal: a pipe gets other
    lines from it, or it asks a question and each answer is typed. *replies*
    are what a service lists at each path of its API.
    """

    files: t.Mapping[str, str] = types.MappingProxyType({})
    without: tuple[str, ...] = ()
    replies: t.Mapping[str, list[dict[str, object]]] = types.MappingProxyType({})
    checkouts: tuple[Checkout, ...] = ()
    remotes: tuple[str, ...] = ()
    answers: tuple[str, ...] | None = None


class Example(t.NamedTuple):
    """One command on a page with the files shown before it."""

    test_id: str
    files: dict[str, str]
    scene: Scene
    cwd: str
    command: str
    output: str


def _examples(page: str) -> t.Iterator[Example]:
    """Yield the commands of *page* that run here.

    A YAML block is the content of the first file named in the paragraph that
    introduces it. One without a file is only there to be read. A command runs
    in the home directory, or in the one a ``$ cd`` line above it names.
    """
    text = (DOCS / page).read_text(encoding="utf-8")
    files: dict[str, str] = {}
    scenes = dict(SCENES.get(page, {}))
    seen: collections.Counter[str] = collections.Counter()
    for fence in FENCE.finditer(text):
        body = textwrap.dedent(fence["body"])
        if fence["info"] == "yaml":
            intro = text[: fence.start()].rstrip().rsplit("\n\n", 1)[-1]
            if named := YAML_PATH.search(intro):
                files[named["path"]] = body
            continue
        cwd = "~"
        if body.startswith("$ cd "):
            first, _, body = body.partition("\n")
            cwd = first.removeprefix("$ cd ")
        command, _, output = re.split(r"((?<!\\)\n)", body, maxsplit=1)
        command = command.removeprefix("$ ")
        name = " ".join(command.replace("\\\n", " ").split())
        seen[name] += 1
        if seen[name] > 1:
            name += f" ({seen[name]})"
        scene = scenes.pop(name, Scene())
        used = {**files, **scene.files}
        for part in scene.without:
            assert part in used[HOME_FILE], f"{page} no longer shows {part!r}"
            used[HOME_FILE] = used[HOME_FILE].replace(part, "")
        yield Example(f"{page}:{name}", used, scene, cwd, command, output)
    assert not scenes, f"{page} no longer runs {sorted(scenes)}"


def _entry(name: str, alias: str | None = None, org: str = "tmux-python") -> str:
    """Return the entry of a repository on GitHub, with *alias* if given."""
    fields = f"repo: git+https://github.com/{org}/{name}.git"
    if alias:
        fields += f", alias: {alias}"
    return f"  {name}: {{{fields}}}\n"


# A repository that the home file and the project's file both list.
OVERRIDE = {
    "~/.vcspull.yaml": (
        f"~/code/:\n{_entry('click', org='pallets')}"
        f"~/work/proj/vendor/:\n{_entry('flask', org='pallets')}"
    ),
    "~/work/proj/.vcspull.yaml": f"./vendor/:\n{_entry('flask', org='pallets')}",
}
# Three files with one alias shared, one ignored, and one lost.
AUDIT = {
    "~/.config/vcspull/base.yaml": (
        "~/work/libtmux/:\n"
        + _entry("docs", "libtmux-docs")
        + _entry("assets", "old-assets")
    ),
    "~/.vcspull.yaml": (
        "~/work/libtmux/:\n"
        + _entry("assets")
        + _entry("libtmux-haskell", "shared-lt")
        + "~/study/tmux/:\n"
        + _entry("manual", "shared-lt")
    ),
    "~/work/libtmux/.vcspull.yaml": "./:\n" + _entry("docs", "project-docs"),
}
FMT_DEMO = {
    "~/fmt-demo.yaml": (
        "~/work/libtmux/:\n"
        + _entry("docs", "docs")
        + _entry("assets", "shared-docs")
        + "~/study/tmux/:\n"
        + _entry("manual", "shared-docs")
    )
}
GITHUB = "https://github.com/"
FLASK_CLONE = Checkout("~/code/flask", f"{GITHUB}pallets/flask.git")
DJANGO_CLONE = Checkout("~/code/django", f"{GITHUB}django/django.git", behind=1)
REQUESTS_CLONE = Checkout("~/code/requests", f"{GITHUB}psf/requests.git")
DOCS_CLONE = Checkout("~/work/libtmux/docs", f"{GITHUB}tmux-python/libtmux-docs.git")
CPYTHON_CLONE = Checkout("~/study/python/docs", f"{GITHUB}python/cpython-docs.git")
STRAY_CLONE = Checkout(
    "~/study/python/libtmux-assets", f"{GITHUB}tmux-python/libtmux-assets.git"
)
# Lines of the aliases page's file that a command there adds.
ASSETS_ALIAS = "    alias: libtmux-assets\n"
LIBTMUX_DOCS = (
    "  docs:\n    repo: git+https://github.com/tmux-python/libtmux-docs.git\n"
    "    alias: libtmux-docs\n"
)
STUDY_DOCS = (
    "~/study/python/:\n  docs:\n"
    "    repo: git+https://github.com/python/cpython-docs.git\n"
)
VCS_PYTHON = tuple(
    Checkout(f"~/code/{name}", f"{GITHUB}vcs-python/{name}.git")
    for name in ("libvcs", "vcspull")
)


def _listed(name: str, owner: str, **fields: object) -> dict[str, object]:
    """Return what GitHub's API lists for a repository."""
    return {
        "name": name,
        "clone_url": f"{GITHUB}{owner}/{name}.git",
        "ssh_url": f"git@github.com:{owner}/{name}.git",
        "owner": {"login": owner},
        **fields,
    }


# Repositories of an organization that a file already has.
KNOWN = ["api-server", "billing", "docs", "gateway", "infra", "mobile", "website"]
IMPORTED = "{imported_from: 'github:myorg'}"
# The same after an import, with one old URL and one repository that is gone.
IMPORTED_URLS = {
    name: f"git+git@github.com:myorg/{name}.git" for name in (*KNOWN, "old-tool")
} | {"api-server": f"git+{GITHUB}myorg/api-server.git"}
# A checkout with a tag and a second branch to make worktrees of.
TAGGED = FLASK_CLONE._replace(tags=("v1.0",), branches=("develop",))
# One checkout up to date, one behind, and one with a changed file.
CHECKED_OUT = Scene(
    checkouts=(FLASK_CLONE, DJANGO_CLONE, REQUESTS_CLONE._replace(dirty=True))
)
# What a command needs that its page does not show.
SCENES: dict[str, dict[str, Scene]] = {
    "cli/add.md": {
        "vcspull add ~/study/python/pytest-docker": Scene(
            checkouts=(
                Checkout(
                    "~/study/python/pytest-docker", f"{GITHUB}avast/pytest-docker"
                ),
            ),
            answers=("y",),
        ),
        "vcspull add https://github.com/pallets/flask.git": Scene(answers=("y",)),
        "vcspull add ~/study/python/docs --alias python-docs --yes": Scene(
            checkouts=(CPYTHON_CLONE,)
        ),
        "vcspull add ~/code/django": Scene(checkouts=(DJANGO_CLONE,)),
    },
    "cli/config.md": {"vcspull config ls (2)": Scene(AUDIT)},
    "cli/discover.md": {
        "vcspull discover ~/code": Scene(checkouts=VCS_PYTHON, answers=("y",)),
        "vcspull discover ~/code --recursive --yes": Scene(checkouts=VCS_PYTHON),
        "vcspull discover ~/code (2)": Scene(
            checkouts=(Checkout("~/code/local-project"),)
        ),
    },
    "cli/import/index.md": {
        "vcspull import github myuser --workspace ~/code/": Scene(
            {"~/.vcspull.yaml": "~/code/:\n" + _entry("flask", org="pallets")},
            replies={
                "/users/myuser/repos": [
                    _listed("project-a", "myuser", language="Python"),
                    _listed(
                        "project-b", "myuser", language="Rust", stargazers_count=42
                    ),
                    *(_listed(f"project-{letter}", "myuser") for letter in "cdefghi"),
                    *(
                        _listed(name, "myuser")
                        for name in ("dotfiles", "notes", "site")
                    ),
                ]
            },
            answers=("y",),
        ),
        "vcspull import gh myorg --mode org --workspace ~/code/": Scene(
            {
                "~/.vcspull.yaml": "~/code/:\n"
                + "".join(_entry(name, org="myorg") for name in KNOWN)
            },
            replies={
                "/orgs/myorg/repos": [
                    _listed("new-project", "myorg", language="Python"),
                    *(_listed(name, "myorg") for name in KNOWN),
                ]
            },
            answers=("y",),
        ),
        "vcspull import gh myorg --mode org --workspace ~/code/ --sync": Scene(
            {
                "~/.vcspull.yaml": "~/code/:\n"
                + "".join(
                    f"  {name}: {{repo: '{url}', metadata: {IMPORTED}}}\n"
                    for name, url in IMPORTED_URLS.items()
                )
                + "  internal-fork:\n"
                "    repo: git+ssh://git@corp.example.com/team/internal-fork.git\n"
                "    pin: {import: true}\n"
                "    pin_reason: pinned to company mirror — update manually\n"
            },
            replies={
                "/orgs/myorg/repos": [
                    _listed(name, "myorg") for name in ("internal-fork", *KNOWN)
                ]
            },
            answers=("y",),
        ),
    },
    "cli/import/gitlab.md": {
        "vcspull import gl my-group --mode org --workspace ~/code/"
        " --sync --dry-run": Scene(
            replies={
                "/api/v4/groups/my-group/projects": [
                    {
                        "path": "core",
                        "ssh_url_to_repo": "git@gitlab.com:my-group/core.git",
                        "namespace": {"full_path": "my-group"},
                        "path_with_namespace": "my-group/core",
                    }
                ],
            }
        )
    },
    "cli/status.md": {
        "vcspull status": CHECKED_OUT,
        "vcspull status flask '~/study/*'": CHECKED_OUT,
        "vcspull status --detailed django": CHECKED_OUT,
    },
    "cli/sync.md": {
        "vcspull sync --all": Scene(
            checkouts=(FLASK_CLONE, DJANGO_CLONE, REQUESTS_CLONE),
            remotes=(f"{GITHUB}openai/tiktoken.git",),
            answers=(),
        ),
        "vcspull sync --dry-run --all": CHECKED_OUT,
        "vcspull sync --dry-run flask": Scene(
            checkouts=(FLASK_CLONE._replace(url=f"{GITHUB}mitsuhiko/flask.git"),)
        ),
        "vcspull sync --dry-run flask (2)": Scene(
            checkouts=(FLASK_CLONE._replace(inside="trees/fix-cache"),)
        ),
    },
    "cli/worktree/list.md": {
        "vcspull worktree list": Scene(
            checkouts=(TAGGED._replace(worktrees=(("../flask-1.0", "v1.0"),)),)
        )
    },
    "cli/worktree/prune.md": {
        "vcspull worktree prune --dry-run '*'": Scene(
            checkouts=(TAGGED._replace(worktrees=(("../../flask-dev", "develop"),)),)
        )
    },
    "cli/worktree/sync.md": {
        "vcspull worktree sync '*'": Scene(
            checkouts=(TAGGED._replace(worktrees=(("../flask-dev", "develop"),)),)
        )
    },
    "configuration/scopes.md": {
        "vcspull config ls": Scene(OVERRIDE),
        "vcspull add https://github.com/pallets/flask.git --workspace ~/code/": Scene(
            {
                f"~/.config/vcspull/{name}.yaml": "~/code/:\n" + _entry(name)
                for name in ("personal", "work")
            }
        ),
    },
    "configuration/aliases.md": {
        "vcspull list --file ~/invalid.yaml": Scene(
            {"~/invalid.yaml": "~/work/libtmux/:\n" + _entry("docs", "libtmux/docs")}
        ),
        "vcspull list --file ~/multi.yaml": Scene(
            {
                "~/multi.yaml": "~/work/libtmux/:\n"
                + _entry("docs", "[lt-docs, libtmux-docs]")
            }
        ),
        "vcspull list --file ~/fmt-demo.yaml docs": Scene(FMT_DEMO),
        "vcspull fmt --file ~/fmt-demo.yaml": Scene(FMT_DEMO),
        "vcspull list --file ~/fmt-demo.yaml shared-docs": Scene(FMT_DEMO),
        "vcspull list --file ~/fmt-demo.yaml": Scene(FMT_DEMO),
        "vcspull config ls": Scene(AUDIT),
        "vcspull list old-assets": Scene(AUDIT),
        "vcspull list libtmux-docs": Scene(AUDIT),
        "vcspull list project-docs": Scene(AUDIT),
        "vcspull sync --dry-run 'libtmux*'": Scene(checkouts=(DOCS_CLONE,)),
        "vcspull worktree list libtmux-docs": Scene(
            {
                "~/.vcspull.yaml": "~/work/libtmux/:\n  docs:\n"
                "    repo: git+https://github.com/tmux-python/libtmux-docs.git\n"
                "    alias: libtmux-docs\n"
                "    worktrees: [{dir: ~/work/docs-v1, tag: v1.0.0}]\n"
            },
            checkouts=(DOCS_CLONE._replace(tags=("v1.0.0",)),),
        ),
        "vcspull add ~/study/tmux/manual --alias libtmux-docs": Scene(
            checkouts=(Checkout("~/study/tmux/manual", f"{GITHUB}tmux/manual.git"),)
        ),
        "vcspull discover ~/study/python --yes": Scene(
            checkouts=(CPYTHON_CLONE, STRAY_CLONE)
        ),
        "vcspull add ~/study/python/docs --alias project-docs --yes": Scene(
            {"~/work/libtmux/.vcspull.yaml": AUDIT["~/work/libtmux/.vcspull.yaml"]},
            without=(LIBTMUX_DOCS, STUDY_DOCS),
            checkouts=(CPYTHON_CLONE,),
        ),
        "vcspull add ~/study/python/docs --alias python-docs --yes": Scene(
            without=(STUDY_DOCS,), checkouts=(CPYTHON_CLONE,)
        ),
        "vcspull add ~/work/libtmux/assets --alias libtmux-assets --dry-run": Scene(
            without=(ASSETS_ALIAS,)
        ),
        "vcspull add ~/work/libtmux/assets --alias libtmux-assets --yes": Scene(
            without=(ASSETS_ALIAS,)
        ),
        "vcspull add ~/work/libtmux/assets --alias libtmux-assets --pin v1.0.0": Scene(
            without=(ASSETS_ALIAS,)
        ),
        "vcspull status --no-concurrent": Scene(checkouts=(DOCS_CLONE,)),
        "vcspull sync --color never libtmux-docs": Scene(checkouts=(DOCS_CLONE,)),
    },
}
# How many commands of each page run, so that a renamed fence stops the run.
PAGES = {
    "cli/add.md": 5,
    "cli/config.md": 2,
    "cli/discover.md": 3,
    "cli/facts.md": 4,
    "cli/import/gitlab.md": 1,
    "cli/import/index.md": 3,
    "cli/list.md": 6,
    "cli/search.md": 3,
    "cli/status.md": 3,
    "cli/sync.md": 5,
    "cli/worktree/list.md": 1,
    "cli/worktree/prune.md": 1,
    "cli/worktree/sync.md": 1,
    "configuration/aliases.md": 26,
    "configuration/conditions.md": 7,
    "configuration/groups.md": 7,
    "configuration/scopes.md": 2,
    "project/adr/0003-repository-groups.md": 2,
    "project/adr/0004-per-machine-conditions.md": 3,
}
# The pages describe a machine named `laptop`, with a user in no special group and
# no system files. That is replaced, and what a service answers over HTTP; every
# command works with them as usual.
RUN = """\
import io, json, os, pathlib, urllib.parse, urllib.request
from vcspull import config
from vcspull._internal import scopes
from vcspull._internal.machine import Machine
from vcspull.cli import cli, facts
scopes.SYSTEM_CONFIG_DIR = pathlib.Path.home() / ".etc"
config.read_machine = facts.read_machine = lambda: Machine(
    env=os.environ, hostname="laptop", username="ana", unix_groups=frozenset({"ana"})
)
class Reply(io.BytesIO):
    def getheaders(self):
        return []
def urlopen(request, timeout=None):
    replies = json.loads((pathlib.Path.home() / ".replies.json").read_text())
    path = urllib.parse.urlsplit(request.full_url).path
    return Reply(json.dumps(replies[path]).encode())
urllib.request.urlopen = urlopen
cli()
"""
EXAMPLES = [example for page in PAGES for example in _examples(page)]
assert collections.Counter(e.test_id.partition(":")[0] for e in EXAMPLES) == PAGES


def _git(home: pathlib.Path, where: pathlib.Path, *args: str) -> None:
    """Run ``git`` in *where* as the user of *home*, who commits at a fixed time."""
    person = {"NAME": "ana", "EMAIL": "ana@example.com", "DATE": "2026-01-01T00:00Z"}
    subprocess.run(
        ["git", *args],
        cwd=where,
        env={
            "PATH": os.environ["PATH"],
            "HOME": str(home),
            "GIT_CONFIG_NOSYSTEM": "1",
            **{f"GIT_AUTHOR_{key}": value for key, value in person.items()},
            **{f"GIT_COMMITTER_{key}": value for key, value in person.items()},
        },
        check=True,
        capture_output=True,
    )


def _remote(home: pathlib.Path, checkout: Checkout) -> None:
    """Create the repository that ``git`` in *home* reaches at the checkout's URL."""
    where = home / ".remotes" / checkout.url.removeprefix(GITHUB)
    where.mkdir(parents=True)
    _git(home, where, "init", "--quiet", "--initial-branch=main")
    for number in range(1 + checkout.behind):
        (where / "README").write_text(f"{where.stem} {number}\n", encoding="utf-8")
        _git(home, where, "add", "README")
        _git(home, where, "commit", "--quiet", "--message", f"Change {number}")
    for tag in checkout.tags:
        _git(home, where, "tag", tag)
    for branch in checkout.branches:
        _git(home, where, "branch", branch)


def _checkout(home: pathlib.Path, checkout: Checkout) -> None:
    """Create *checkout* below *home*."""
    where = home / checkout.path.removeprefix("~/")
    where.parent.mkdir(parents=True, exist_ok=True)
    if checkout.url:
        _remote(home, checkout)
        _git(home, home, "clone", "--quiet", checkout.url, str(where))
    else:
        _git(home, home, "init", "--quiet", "--initial-branch=main", str(where))
    if checkout.behind:
        _git(home, where, "reset", "--quiet", "--hard", f"HEAD~{checkout.behind}")
    if checkout.dirty:
        (where / "README").write_text("changed\n", encoding="utf-8")
    if checkout.inside:
        _git(home, where, "init", "--quiet", checkout.inside)
    for folder, ref in checkout.worktrees:
        _git(home, where, "worktree", "add", "--quiet", folder, ref)


def _prepare(files: dict[str, str], scene: Scene, home: pathlib.Path) -> None:
    """Write *files*, named from ``~``, and create what *scene* has, below *home*.

    ``git`` in *home* reaches each GitHub URL of the scene in a folder there, so
    that nothing asks the network.
    """
    for name, content in files.items():
        path = home / name.removeprefix("~/")
        path.parent.mkdir(parents=True, exist_ok=True)
        write_config(path, content)
    if scene.replies:
        replies = json.dumps(dict(scene.replies))
        (home / ".replies.json").write_text(replies, encoding="utf-8")
    _git(home, home, "config", "--global", f"url.{home}/.remotes/.insteadOf", GITHUB)
    for url in scene.remotes:
        _remote(home, Checkout("", url))
    for checkout in scene.checkouts:
        _checkout(home, checkout)


def _environment(words: list[str], home: pathlib.Path) -> dict[str, str]:
    """Return the environment of a command in *home*.

    *words* are the ``NAME=value`` before ``vcspull``. A sync runs one repository
    at a time, so that its lines come in the order of the file. ``git`` reads no
    settings of this machine: they could name another repository, or a server.
    """
    return {
        **{
            key: value
            for key, value in os.environ.items()
            if not key.startswith(("GIT_", "VCSPULL_")) and not key.endswith("_TOKEN")
        },
        "HOME": str(home),
        "XDG_CONFIG_HOME": str(home / ".config"),
        "TMPDIR": str(home),
        "GIT_CONFIG_NOSYSTEM": "1",
        "VCSPULL_JOBS": "1",
        "VCSPULL_SYNC_TIMEOUT_SECONDS": "30",
        **dict(word.split("=", 1) for word in words),
    }


def _words(command: str) -> tuple[list[str], list[str]]:
    """Return the words before ``vcspull`` in *command*, and those after it."""
    words = shlex.split(command.replace("\\\n", ""))
    program = words.index("vcspull")
    return words[:program], words[program + 1 :]


def _run(command: str, home: pathlib.Path, cwd: str = "~") -> str:
    """Return what *command* prints in *cwd*, a directory named from *home*.

    A ``NAME=value`` before ``vcspull`` is set for the command.
    """
    settings, args = _words(command)
    result = subprocess.run(
        [sys.executable, "-c", RUN, *args],
        cwd=home / cwd.removeprefix("~").lstrip("/"),
        env={**_environment(settings, home), "NO_COLOR": "1"},
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        check=False,
    )
    return result.stdout


def test_every_console_example_is_found() -> None:
    """A page has no example but those counted, however its fence is written."""
    named = {
        path.relative_to(DOCS).as_posix(): count
        for path in DOCS.rglob("*.md")
        if "_build" not in path.relative_to(DOCS).parts
        and (count := path.read_text(encoding="utf-8").count("vcspull-console"))
    }

    assert named == PAGES


@pytest.mark.parametrize(
    list(Example._fields), EXAMPLES, ids=[example.test_id for example in EXAMPLES]
)
def test_page_example_prints_what_the_page_shows(
    test_id: str,
    files: dict[str, str],
    scene: Scene,
    cwd: str,
    command: str,
    output: str,
    tmp_path: pathlib.Path,
) -> None:
    """Each command prints the output shown under it."""
    if scene.answers is not None:
        pytest.skip("runs on a terminal only, in test_page_frames.py")
    _prepare(files, scene, tmp_path)

    assert _run(command, tmp_path, cwd) == output


def test_example_leaves_the_repository_of_a_git_hook_alone(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """While ``git`` runs a hook, ``GIT_DIR`` names the repository it runs for."""
    [example] = _examples("cli/worktree/sync.md")
    home, other = tmp_path / "home", tmp_path / "other"
    home.mkdir()
    _git(home, tmp_path, "init", "--quiet", str(other))
    before = sorted(other.rglob("*"))
    monkeypatch.setenv("GIT_DIR", str(other / ".git"))
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", os.devnull)

    _prepare(example.files, example.scene, home)

    assert _run(example.command, home, example.cwd) == example.output
    assert sorted(other.rglob("*")) == before


def test_fragment_on_the_conditions_page_does_what_the_page_says(
    tmp_path: pathlib.Path,
) -> None:
    """The ``if:`` without an entry applies on the machines named under it."""
    text = (DOCS / "configuration/conditions.md").read_text(encoding="utf-8")
    bodies = [f["body"] for f in FENCE.finditer(text) if f["info"] == "yaml"]
    [body] = [body for body in bodies if list(yaml.safe_load(body)) == ["if"]]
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


def _file_shown(page: str) -> str:
    """Return the ``~/.vcspull.yaml`` that *page* shows above its first command."""
    return next(_examples(page)).files["~/.vcspull.yaml"]


def _json_shown(page: str, command: str) -> str:
    """Return the first JSON that *page* shows after *command*."""
    after = (DOCS / page).read_text(encoding="utf-8").partition(f"$ {command}\n")[2]
    start = re.search(r'^(\[\n|\{")', after, re.MULTILINE)
    assert start
    return after[start.start() :].partition("```")[0]


@pytest.mark.parametrize(
    ("page", "command", "content"),
    [
        ("cli/list.md", "vcspull list --json", _file_shown("cli/list.md")),
        ("cli/list.md", "vcspull list --ndjson", _file_shown("cli/list.md")),
        ("cli/search.md", "vcspull search --json django", _file_shown("cli/search.md")),
    ],
    ids=["list-json", "list-ndjson", "search-json"],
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
    _git(tmp_path, tmp_path, "init", "--quiet", "--initial-branch=main", str(remote))
    _git(tmp_path, remote, "commit", "--quiet", "--allow-empty", "--message", "a")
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
