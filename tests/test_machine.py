"""Tests for the facts that ``when:`` conditions are compared with."""

from __future__ import annotations

import dataclasses
import subprocess

import pytest

from vcspull._internal.machine import read_machine

LOGIN_NAMES = ("LOGNAME", "USER", "LNAME", "USERNAME")


@pytest.mark.parametrize(
    ("variables", "username"),
    [
        ({"LOGNAME": "ana", "USER": "ben"}, "ana"),
        ({"LOGNAME": "", "USER": "ben", "LNAME": "cy"}, "ben"),
        ({"LNAME": "cy", "USERNAME": "di"}, "cy"),
        ({"USERNAME": "di"}, "di"),
        ({}, None),
    ],
    ids=["first", "empty-is-skipped", "third", "last", "password-database"],
)
def test_facts_are_the_ones_the_system_prints(
    variables: dict[str, str],
    username: str | None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """``hostname``, ``id -un``, and ``id -Gn`` show what a condition is up against."""

    def prints(*command: str) -> list[str]:
        result = subprocess.run(command, stdout=subprocess.PIPE, text=True, check=False)
        return result.stdout.split()

    for name in LOGIN_NAMES:
        monkeypatch.delenv(name, raising=False)
    for name, value in variables.items():
        monkeypatch.setenv(name, value)

    machine = read_machine()

    assert [machine.hostname] == prints("uname", "-n")
    # `id` prints the number of a user or group without a name, as in a container.
    [login] = prints("id", "-un")
    assert machine.username == (username or ("" if login.isdecimal() else login))
    groups = {name for name in prints("id", "-Gn") if not name.isdecimal()}
    assert machine.unix_groups == groups


def test_facts_do_not_change_after_they_are_read(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Two entries with the same condition get the same answer."""
    monkeypatch.setenv("VCSPULL_ROLE", "web")
    machine = read_machine()
    monkeypatch.setenv("VCSPULL_ROLE", "db")

    assert machine.env["VCSPULL_ROLE"] == "web"
    with pytest.raises(dataclasses.FrozenInstanceError):
        machine.hostname = "laptop"  # ty: ignore[invalid-assignment]
