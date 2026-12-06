"""Tests for vcspull utilities."""

from __future__ import annotations

import typing as t

from vcspull._internal import scopes
from vcspull._internal.private_path import PrivatePath
from vcspull.util import get_config_dir

if t.TYPE_CHECKING:
    import pathlib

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


def test_user_config_dirs_ignores_empty_and_relative_env_vars(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Empty or relative VCSPULL_CONFIGDIR and XDG_CONFIG_HOME never select cwd."""
    home = tmp_path / "home"
    home.mkdir()
    dirs = scopes._user_config_dirs(
        home=home,
        environ={"VCSPULL_CONFIGDIR": ".", "XDG_CONFIG_HOME": "relative/cfg"},
    )
    assert dirs == (home / ".config" / "vcspull", home / ".vcspull")
    assert scopes._resolve_home(None, {"HOME": str(home)}) == home
    assert scopes._resolve_home(None, {"HOME": "   "}).is_absolute()
    assert scopes._expand_home(tmp_path / "x", home) == tmp_path / "x"

    monkeypatch.setenv("HOME", "   ")
    assert str(PrivatePath(tmp_path / "repo")) == str(tmp_path / "repo")


def test_private_path_collapses_symlinked_home_realpath(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """PrivatePath collapses both $HOME and its resolved realpath to ~."""
    real_home = tmp_path / "var" / "home" / "u"
    real_home.mkdir(parents=True)
    link_home = tmp_path / "home" / "u"
    link_home.parent.mkdir(parents=True)
    link_home.symlink_to(real_home, target_is_directory=True)

    monkeypatch.setenv("HOME", str(link_home))
    assert str(PrivatePath(link_home / ".vcspull.yaml")) == "~/.vcspull.yaml"
    assert str(PrivatePath(real_home / ".vcspull.yaml")) == "~/.vcspull.yaml"
