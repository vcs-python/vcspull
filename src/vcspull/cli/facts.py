"""Show what ``if:`` conditions compare on this machine."""

from __future__ import annotations

import argparse
import glob
import json
import sys
import typing as t

import yaml

from vcspull import exc
from vcspull._internal.machine import read_machine
from vcspull.config import condition_variables
from vcspull.util import write_stdout

from ._colors import Colors, get_color_mode
from ._output import OutputMode, get_output_mode

if t.TYPE_CHECKING:
    import pathlib
    from collections.abc import Iterable

    from vcspull._internal.machine import Machine

FactName = t.Literal["hostname", "username", "unix_group", "env"]
"""A key of ``if:``."""

FACT_NAMES: t.Final[tuple[FactName, ...]] = t.get_args(FactName)


class Facts(t.TypedDict):
    """What ``if:`` compares on this machine, as ``--json`` prints it."""

    hostname: str | None
    """Name of the machine, ``None`` when it has none."""
    username: str | None
    """Name of the current user, ``None`` when it cannot be found."""
    unix_group: list[str] | None
    """Sorted names of the Unix groups, ``None`` on a system without them."""
    env: dict[str, bool]
    """Whether each variable that a condition compares is set; never its value."""


def create_facts_subparser(parser: argparse.ArgumentParser) -> None:
    """Create ``vcspull facts`` argument subparser.

    Parameters
    ----------
    parser : argparse.ArgumentParser
        The parser to configure

    Examples
    --------
    >>> parser = argparse.ArgumentParser()
    >>> create_facts_subparser(parser)
    >>> parser.parse_args(["hostname", "--json"]).fact
    'hostname'
    """
    parser.add_argument(
        "fact",
        metavar="NAME",
        nargs="?",
        choices=FACT_NAMES,
        help="print the value of one key of if: (%(choices)s)",
    )
    parser.add_argument(
        "-f",
        "--file",
        dest="config",
        metavar="FILE",
        help="path to config file (replaces the resolved scope stack)",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        dest="output_json",
        help="output as JSON",
    )
    parser.add_argument(
        "--ndjson",
        action="store_true",
        dest="output_ndjson",
        help="output as NDJSON (one JSON per line)",
    )
    parser.add_argument(
        "--color",
        choices=["auto", "always", "never"],
        default="auto",
        help="when to use colors (default: auto)",
    )


def _gather_facts(machine: Machine, variables: Iterable[str]) -> Facts:
    """Return the facts of *machine* and whether each of the *variables* is set.

    Examples
    --------
    >>> from vcspull._internal.machine import Machine
    >>> server = Machine(
    ...     env={"ROLE": "web"},
    ...     hostname="web-1",
    ...     username="",
    ...     unix_groups=frozenset({"www", "docker"}),
    ... )
    >>> _gather_facts(server, ["CI", "ROLE"])
    {'hostname': 'web-1', 'username': None, 'unix_group': ['docker', 'www'],
    'env': {'CI': False, 'ROLE': True}}
    """
    groups = machine.unix_groups
    return {
        "hostname": machine.hostname or None,
        "username": machine.username or None,
        "unix_group": None if groups is None else sorted(groups),
        "env": {name: name in machine.env for name in variables},
    }


def _why_empty(fact: FactName, found: Facts) -> str:
    """Return why there is nothing to print for *fact*.

    Examples
    --------
    >>> found: Facts = {
    ...     "hostname": None, "username": None, "unix_group": None, "env": {}
    ... }
    >>> _why_empty("unix_group", found)
    'this system has no Unix groups'
    >>> found["unix_group"] = []
    >>> _why_empty("unix_group", found)
    'not in any Unix group'
    """
    if fact == "unix_group" and found["unix_group"] is not None:
        return "not in any Unix group"
    return {
        "hostname": "this machine has no hostname",
        "username": "the username cannot be found",
        "unix_group": "this system has no Unix groups",
        "env": "no condition compares an environment variable",
    }[fact]


def _printable(name: str) -> str:
    r"""Return *name*, quoted if it would not stay on its line.

    Examples
    --------
    >>> _printable("VCSPULL_ROLE")
    'VCSPULL_ROLE'
    >>> print(_printable("VCSPULL\nROLE"))
    'VCSPULL\nROLE'
    """
    return name if name.isprintable() else repr(name)


def _yaml_line(fact: FactName, value: str | list[str]) -> str:
    """Return the line to paste under ``if:`` that *value* matches.

    A condition is a glob, so ``*``, ``?``, and ``[`` are escaped to stand for
    themselves.

    Examples
    --------
    >>> _yaml_line("hostname", "on")
    "hostname: 'on'"
    >>> _yaml_line("unix_group", ["123", "docker"])
    "unix_group: ['123', docker]"
    >>> _yaml_line("username", "ana[1]")
    'username: ana[[]1]'
    """
    pattern = (
        [glob.escape(each) for each in value]
        if isinstance(value, list)
        else glob.escape(value)
    )
    dumped = yaml.safe_dump(
        {fact: pattern},
        allow_unicode=True,
        # A list is written as [ana, docker], a single name after its key.
        default_flow_style=None if isinstance(value, list) else False,
        width=sys.maxsize,
    )
    return dumped.rstrip("\n")


def _yaml_lines(found: Facts, colors: Colors) -> list[str]:
    """Return the facts as YAML, with what cannot be pasted as comments.

    Examples
    --------
    >>> from vcspull.cli._colors import ColorMode
    >>> found: Facts = {
    ...     "hostname": "laptop",
    ...     "username": "ana",
    ...     "unix_group": None,
    ...     "env": {"CI": False},
    ... }
    >>> print(*_yaml_lines(found, Colors(ColorMode.NEVER)), sep=chr(10))
    hostname: laptop
    username: ana
    # unix_group: this system has no Unix groups
    # env: CI is not set
    """
    lines: list[str] = []
    for fact in ("hostname", "username", "unix_group"):
        if value := found[fact]:
            key, colon, rest = _yaml_line(fact, value).partition(":")
            lines.append(f"{colors.info(key)}{colon}{rest}")
        else:
            lines.append(colors.muted(f"# {fact}: {_why_empty(fact, found)}"))
    lines.extend(
        colors.muted(f"# env: {_printable(name)} is {'set' if is_set else 'not set'}")
        for name, is_set in found["env"].items()
    )
    return lines


def _bare_lines(fact: FactName, found: Facts) -> list[str]:
    """Return the values of one *fact* for a script, one per line.

    Examples
    --------
    >>> found: Facts = {
    ...     "hostname": "laptop",
    ...     "username": None,
    ...     "unix_group": ["ana", "docker"],
    ...     "env": {"CI": False},
    ... }
    >>> [_bare_lines(fact, found) for fact in FACT_NAMES]
    [['laptop'], [], ['ana', 'docker'], ['CI: not set']]
    """
    if fact == "env":
        return [
            f"{_printable(name)}: {'set' if is_set else 'not set'}"
            for name, is_set in found["env"].items()
        ]
    if fact == "unix_group":
        return found["unix_group"] or []
    value = found[fact]
    return [value] if value else []


def show_facts(
    fact: FactName | None,
    config_path: pathlib.Path | None,
    output_json: bool,
    output_ndjson: bool,
    color: str,
    include_project: bool = True,
) -> None:
    """Print what ``if:`` conditions compare on this machine.

    The machine's facts are printed also when a configuration file cannot be
    used; only the names of its environment variables are then missing.

    Parameters
    ----------
    fact : FactName | None
        Print the bare value of this key only, or all of them as YAML.
    config_path : pathlib.Path | None
        Path to config file, or None to auto-discover
    output_json : bool
        Output one JSON object
    output_ndjson : bool
        Output the JSON object on one line
    color : str
        Color mode (auto, always, never)
    include_project : bool
        Include ``.vcspull.*`` files found above the working directory

    Raises
    ------
    vcspull.exc.VCSPullError
        When *config_path* does not exist, or when there is no text to print for
        *fact*.

    Examples
    --------
    >>> config_file = tmp_path / "repos.yaml"
    >>> _ = config_file.write_text(
    ...     "/c/: {jq: {repo: git+https://example.com/jq.git,"
    ...     " if: {env: {VCSPULL_ROLE: work}}}}",
    ...     encoding="utf-8",
    ... )
    >>> getfixture("monkeypatch").delenv("VCSPULL_ROLE", raising=False)
    >>> show_facts("env", config_file, False, False, "never")
    VCSPULL_ROLE: not set
    >>> show_facts("env", config_file, False, True, "never")
    {"env": {"VCSPULL_ROLE": false}}
    """
    mode = get_output_mode(output_json, output_ndjson)
    variables: list[str] = []
    # A script that asks for the hostname needs no configuration, broken or not.
    if fact in (None, "env") or config_path is not None:
        variables = condition_variables(
            config_path,
            include_project=include_project,
            report=mode is OutputMode.HUMAN,
        )
    found = _gather_facts(read_machine(), variables)
    if mode is not OutputMode.HUMAN:
        shown = found if fact is None else {fact: found[fact]}
        indent = 2 if mode is OutputMode.JSON else None
        write_stdout(json.dumps(shown, indent=indent) + "\n")
        return
    if fact is None:
        lines = _yaml_lines(found, Colors(get_color_mode(color)))
    elif not (lines := _bare_lines(fact, found)):
        raise exc.VCSPullError(_why_empty(fact, found))
    write_stdout("".join(f"{line}\n" for line in lines))
