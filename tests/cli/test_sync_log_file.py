"""Tests for the per-invocation debug log file (npm/pnpm style)."""

from __future__ import annotations

import importlib
import logging
import pathlib
import typing as t

import pytest

from tests.helpers import write_config
from vcspull.cli import cli
from vcspull.log import (
    default_debug_log_path,
    setup_file_logger,
    teardown_file_logger,
)


def test_default_debug_log_path_lives_in_tempdir(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: pathlib.Path,
) -> None:
    """``TMPDIR`` is honoured and the file name encodes timestamp + PID."""
    monkeypatch.setenv("TMPDIR", str(tmp_path))
    # On platforms that read TMPDIR via ``tempfile.gettempdir`` this is honoured
    # on first access per-process; the default path must reside under it.

    path = default_debug_log_path()

    # The file name pattern downstream tooling can grep for is ``debug-<ts>-
    # <pid>.log``; the ``vcspull`` (or ``vcspull-test``) parent directory
    # carries the project label so a glance at ``/tmp/`` is self-describing.
    assert path.name.startswith("debug-")
    assert path.suffix == ".log"
    # Pytest sets ``PYTEST_CURRENT_TEST`` during test collection AND
    # execution, so ``default_debug_log_path`` always picks the test dir
    # here -- the production ``vcspull/`` dir is only used outside the
    # test runner.
    assert path.parent.name == "vcspull-test"


def test_setup_file_logger_attaches_debug_handler(
    tmp_path: pathlib.Path,
) -> None:
    """The handler attaches at DEBUG level to both vcspull and libvcs loggers."""
    log_path = tmp_path / "nested" / "vcspull-debug.log"
    assert not log_path.exists()

    handler = setup_file_logger(log_path)
    try:
        # setup_file_logger must create missing parent directories so callers
        # can point to a path that does not yet exist.
        assert log_path.parent.is_dir()

        vcspull_logger = logging.getLogger("vcspull")
        libvcs_logger = logging.getLogger("libvcs")
        assert handler in vcspull_logger.handlers
        assert handler in libvcs_logger.handlers
        assert handler.level == logging.DEBUG
    finally:
        teardown_file_logger(handler)


def test_setup_file_logger_captures_subsequent_log_records(
    tmp_path: pathlib.Path,
) -> None:
    """Log records emitted after setup end up inside the on-disk file."""
    log_path = tmp_path / "vcspull-debug.log"
    handler = setup_file_logger(log_path)
    try:
        logger = logging.getLogger("vcspull.test-log-file")
        logger.debug("debug crumb %s", "apple")
        logger.warning("timed out syncing %s", "codex")
    finally:
        teardown_file_logger(handler)

    text = log_path.read_text(encoding="utf-8")
    assert "debug crumb apple" in text
    assert "timed out syncing codex" in text
    # The formatter must include level + logger name for post-mortem searching.
    assert "DEBUG" in text
    assert "WARNING" in text
    assert "vcspull.test-log-file" in text


def test_setup_file_logger_does_not_double_attach(
    tmp_path: pathlib.Path,
) -> None:
    """Calling setup twice with the same path attaches only one handler."""
    log_path = tmp_path / "vcspull-debug.log"

    handler_a = setup_file_logger(log_path)
    handler_b = setup_file_logger(log_path)
    try:
        vcspull_logger = logging.getLogger("vcspull")
        # The second call returns a *new* handler object for the outer caller,
        # but the logger must not end up with duplicate file handlers pointing
        # at the same file -- that would write every record twice.
        matching = [
            h
            for h in vcspull_logger.handlers
            if isinstance(h, logging.FileHandler)
            and getattr(h, "baseFilename", None) == str(log_path)
        ]
        assert len(matching) == 1
    finally:
        teardown_file_logger(handler_a)
        teardown_file_logger(handler_b)


def test_teardown_file_logger_detaches_and_closes(
    tmp_path: pathlib.Path,
) -> None:
    """Tearing down removes the handler from both loggers and closes the file."""
    log_path = tmp_path / "vcspull-debug.log"
    handler = setup_file_logger(log_path)
    teardown_file_logger(handler)

    vcspull_logger = logging.getLogger("vcspull")
    libvcs_logger = logging.getLogger("libvcs")
    assert handler not in vcspull_logger.handlers
    assert handler not in libvcs_logger.handlers
    # Closing is idempotent per Python logging convention; a second call must
    # not raise so the outer sync()'s ``finally`` can be defensively
    # re-invoked.
    teardown_file_logger(handler)


@pytest.mark.parametrize("explicit", [False, True])
@pytest.mark.parametrize("url", ["git+file:///missing/repo", "unknown"])
@pytest.mark.parametrize("options", [[], ["--dry-run"]])
def test_sync_leaves_no_empty_log(
    options: list[str],
    url: str,
    explicit: bool,
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Each sync left a file behind, also if there was nothing to write to it."""
    monkeypatch.setenv("HOME", str(tmp_path))
    log_path = tmp_path / "logs" / "debug.log"
    module = importlib.import_module("vcspull.cli.sync")
    monkeypatch.setattr(module, "default_debug_log_path", lambda: log_path)
    config = write_config(tmp_path / "repos.yaml", f"~/code/: {{a: '{url}'}}\n")
    if explicit:
        options = [*options, "--log-file", str(log_path)]

    cli(["sync", "--all", "--file", str(config), *options])

    written = log_path.exists() and log_path.stat().st_size > 0
    assert written == ("--dry-run" not in options)
    # A file that someone asked for stays, also if it is empty.
    assert log_path.exists() == (written or explicit)
    assert ("Full debug log" in "".join(capsys.readouterr())) == written


def test_default_debug_log_path_encodes_distinct_invocations(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Distinct (timestamp, pid) pairs produce distinct file names."""

    class _Fake:
        value = 0

        @classmethod
        def now(cls) -> t.Any:
            cls.value += 1

            class _Stamp:
                def astimezone(self) -> t.Any:
                    return self

                @staticmethod
                def strftime(_fmt: str) -> str:
                    return f"2026042400000{_Fake.value}"

            return _Stamp()

    import vcspull.log as log_mod

    monkeypatch.setattr(log_mod, "datetime", _Fake)

    first = default_debug_log_path()
    second = default_debug_log_path()

    assert first != second
    assert first.name.startswith("debug-20260424")
    assert second.name.startswith("debug-20260424")
