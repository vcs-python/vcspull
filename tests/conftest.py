"""Shared pytest fixtures for snapshot testing."""

from __future__ import annotations

import logging
import os
import typing as t

import pytest
from syrupy.extensions.json import JSONSnapshotExtension
from syrupy.extensions.single_file import SingleFileSnapshotExtension, WriteMode

if t.TYPE_CHECKING:
    from syrupy.assertion import SnapshotAssertion


class YamlSnapshotExtension(SingleFileSnapshotExtension):
    """Snapshot extension that persists plain-text YAML files."""

    _file_extension = "yaml"  # syrupy 4.x compatibility
    file_extension = "yaml"  # syrupy 5.x+
    _write_mode = WriteMode.TEXT


@pytest.fixture
def snapshot_json(snapshot: SnapshotAssertion) -> SnapshotAssertion:
    """JSON-formatted snapshot assertions."""
    return snapshot.with_defaults(extension_class=JSONSnapshotExtension)


@pytest.fixture
def snapshot_yaml(snapshot: SnapshotAssertion) -> SnapshotAssertion:
    """YAML-formatted snapshot assertions."""
    return snapshot.with_defaults(extension_class=YamlSnapshotExtension)


@pytest.fixture(autouse=True)
def _restore_loggers() -> t.Iterator[None]:
    """Undo what a command did to the loggers, so tests can run in any order."""
    names = [
        name
        for name in logging.root.manager.loggerDict
        if name.partition(".")[0] in {"vcspull", "libvcs"}
    ]
    loggers = [logging.root, *map(logging.getLogger, names)]
    before = [(log.level, log.propagate, list(log.handlers)) for log in loggers]
    yield
    for log, (level, propagate, handlers) in zip(loggers, before, strict=True):
        log.setLevel(level)
        log.propagate = propagate
        log.handlers[:] = handlers


@pytest.fixture(autouse=True)
def _default_serial_sync_jobs(monkeypatch: pytest.MonkeyPatch) -> None:
    """Default ``VCSPULL_JOBS=1`` and a 30s sync budget for contended test hosts."""
    monkeypatch.setenv("VCSPULL_JOBS", "1")
    if "VCSPULL_SYNC_TIMEOUT_SECONDS" not in os.environ:
        monkeypatch.setenv("VCSPULL_SYNC_TIMEOUT_SECONDS", "30")
