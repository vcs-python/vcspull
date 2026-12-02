"""Tests for vcspull utilities."""

from __future__ import annotations

import pathlib
import typing as t

from vcspull.util import expand_home, get_config_dir, user_config_dirs

if t.TYPE_CHECKING:
    import pytest


def test_vcspull_configdir_env_var(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Test retrieving config directory with VCSPULL_CONFIGDIR set."""
    monkeypatch.setenv("VCSPULL_CONFIGDIR", str(tmp_path))

    assert get_config_dir() == tmp_path


def test_vcspull_configdir_xdg_config_dir(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Test retrieving config directory with XDG_CONFIG_HOME set."""
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))
    vcspull_dir = tmp_path / "vcspull"
    vcspull_dir.mkdir()

    assert get_config_dir() == vcspull_dir


def test_vcspull_configdir_no_xdg(monkeypatch: pytest.MonkeyPatch) -> None:
    """Test retrieving config directory without XDG_CONFIG_HOME set."""
    monkeypatch.delenv("XDG_CONFIG_HOME")
    assert get_config_dir()


def test_expand_home_against_explicit_home(tmp_path: pathlib.Path) -> None:
    """expand_home expands ~ and ~/... against the supplied home path."""
    home = tmp_path / "custom-home"
    assert expand_home(pathlib.Path("~"), home) == home
    assert expand_home(pathlib.Path("~/.vcspull.yaml"), home) == home / ".vcspull.yaml"
    assert expand_home(pathlib.Path("/etc/vcspull"), home) == pathlib.Path(
        "/etc/vcspull"
    )


def test_user_config_dirs_ignores_empty_and_whitespace_env(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Empty VCSPULL_CONFIGDIR and XDG_CONFIG_HOME never resolve to cwd."""
    home = tmp_path / "home"
    work = tmp_path / "work"
    home.mkdir()
    work.mkdir()
    monkeypatch.chdir(work)

    env = {"VCSPULL_CONFIGDIR": "   ", "XDG_CONFIG_HOME": ""}
    dirs = user_config_dirs(home=home, environ=env)
    assert dirs == (home / ".config" / "vcspull", home / ".vcspull")
    assert get_config_dir(home=home, environ=env) == home / ".vcspull"
