"""Tests for vcspull CLI color mode resolution."""

from __future__ import annotations

import sys
import typing as t

import pytest

from tests.helpers import write_config
from vcspull.cli import cli
from vcspull.cli._colors import ColorMode, Colors

if t.TYPE_CHECKING:
    import pathlib

    from _pytest.monkeypatch import MonkeyPatch


def test_color_mode_always_overrides_no_color(monkeypatch: MonkeyPatch) -> None:
    """An explicit color request wins over the NO_COLOR environment default."""
    monkeypatch.setenv("NO_COLOR", "1")

    colors = Colors(ColorMode.ALWAYS)

    assert colors._enabled
    assert colors.info("repo") != "repo"


def test_color_mode_auto_respects_no_color(monkeypatch: MonkeyPatch) -> None:
    """Automatic color mode still respects NO_COLOR."""
    monkeypatch.setenv("NO_COLOR", "1")

    colors = Colors(ColorMode.AUTO)

    assert not colors._enabled
    assert colors.info("repo") == "repo"


@pytest.mark.parametrize(
    ("terminal", "no_color", "colored"),
    [(True, "", True), (True, "1", False), (False, "", False)],
    ids=["terminal", "no-color", "pipe"],
)
@pytest.mark.parametrize("command", ["fmt", "migrate"])
def test_rewriters_color_only_terminals(
    command: str,
    terminal: bool,
    no_color: str,
    colored: bool,
    tmp_path: pathlib.Path,
    monkeypatch: MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """``fmt`` and ``migrate`` write plain text to a pipe or with NO_COLOR."""
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("NO_COLOR", no_color)
    monkeypatch.setattr(sys.stdout, "isatty", lambda: terminal)
    write_config(
        tmp_path / ".vcspull.yaml",
        "~/code/: {flask: 'git+https://github.com/pallets/flask.git'}\n",
    )

    cli([command])

    output = capsys.readouterr().out
    assert "~/.vcspull.yaml" in output
    assert ("\x1b[" in output) is colored
