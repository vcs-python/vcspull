"""Tests for vcspull logging utilities."""

from __future__ import annotations

import io
import logging
import pathlib
import time
import typing as t

import pytest
from colorama import Fore, Style

from vcspull.log import (
    LEVEL_COLORS,
    DebugLogFormatter,
    LogFormatter,
    RepoFilter,
    RepoLogFormatter,
    SimpleLogFormatter,
    get_cli_logger_names,
    setup_logger,
)

if t.TYPE_CHECKING:
    from _pytest.logging import LogCaptureFixture


@pytest.fixture(autouse=True)
def cleanup_loggers() -> t.Iterator[None]:
    """Clean up logger configuration after each test."""
    managed_loggers = [
        "",
        "vcspull",
        *get_cli_logger_names(include_self=True),
        "libvcs",
        "test_logger",
    ]

    for logger_name in managed_loggers:
        logger = logging.getLogger(logger_name)
        logger.handlers.clear()
        logger.setLevel(logging.NOTSET)
        logger.propagate = True

    yield

    for logger_name in managed_loggers:
        logger = logging.getLogger(logger_name)
        logger.handlers.clear()
        logger.setLevel(logging.NOTSET)
        logger.propagate = True


def test_level_colors_defined() -> None:
    """Test that all standard log levels have color mappings."""
    expected_levels = ["DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"]
    for level in expected_levels:
        assert level in LEVEL_COLORS


def test_level_color_values() -> None:
    """Test that color values are correct colorama constants."""
    assert LEVEL_COLORS["DEBUG"] == Fore.BLUE
    assert LEVEL_COLORS["INFO"] == Fore.GREEN
    assert LEVEL_COLORS["WARNING"] == Fore.YELLOW
    assert LEVEL_COLORS["ERROR"] == Fore.RED
    assert LEVEL_COLORS["CRITICAL"] == Fore.RED


class LogFormatterTestCase(t.NamedTuple):
    """Test case for log formatter behavior."""

    test_id: str
    level: str
    message: str
    logger_name: str
    expected_contains: list[str]
    expected_not_contains: list[str] = []  # noqa: RUF012


LOG_FORMATTER_TEST_CASES: list[LogFormatterTestCase] = [
    LogFormatterTestCase(
        test_id="info_level",
        level="INFO",
        message="test info message",
        logger_name="test.logger",
        expected_contains=["(INFO)", "test info message", "test.logger"],
    ),
    LogFormatterTestCase(
        test_id="debug_level",
        level="DEBUG",
        message="debug information",
        logger_name="debug.logger",
        expected_contains=["(DEBUG)", "debug information", "debug.logger"],
    ),
    LogFormatterTestCase(
        test_id="warning_level",
        level="WARNING",
        message="warning message",
        logger_name="warn.logger",
        expected_contains=["(WARNING)", "warning message", "warn.logger"],
    ),
    LogFormatterTestCase(
        test_id="error_level",
        level="ERROR",
        message="error occurred",
        logger_name="error.logger",
        expected_contains=["(ERROR)", "error occurred", "error.logger"],
    ),
]


def test_log_formatter_template_includes_required_elements() -> None:
    """Test that template includes all required formatting elements."""
    formatter = LogFormatter()
    record = logging.LogRecord(
        name="test.logger",
        level=logging.INFO,
        pathname="/test/path.py",
        lineno=42,
        msg="test message",
        args=(),
        exc_info=None,
    )

    template = formatter.template(record)

    # Should include levelname, asctime, and name placeholders
    assert "%(levelname)" in template
    assert "%(asctime)s" in template
    assert "%(name)s" in template


def test_log_formatter_basic_message() -> None:
    """Test formatting a basic log message."""
    formatter = LogFormatter()
    record = logging.LogRecord(
        name="test.logger",
        level=logging.INFO,
        pathname="/test/path.py",
        lineno=42,
        msg="test message",
        args=(),
        exc_info=None,
    )

    result = formatter.format(record)

    assert "test message" in result
    assert "test.logger" in result
    assert "(INFO)" in result


def test_log_formatter_handles_newlines() -> None:
    """Test that multiline messages are properly indented."""
    formatter = LogFormatter()
    record = logging.LogRecord(
        name="test.logger",
        level=logging.INFO,
        pathname="/test/path.py",
        lineno=42,
        msg="line 1\nline 2\nline 3",
        args=(),
        exc_info=None,
    )

    result = formatter.format(record)

    # Newlines should be replaced with newline + indent
    assert "\n    line 2" in result
    assert "\n    line 3" in result


def test_log_formatter_handles_bad_message() -> None:
    """Test formatter handles malformed log messages gracefully."""
    formatter = LogFormatter()

    # Create a record that will cause getMessage() to fail
    record = logging.LogRecord(
        name="test.logger",
        level=logging.INFO,
        pathname="/test/path.py",
        lineno=42,
        msg="bad format %s %s",  # Two placeholders
        args=("only_one_arg",),  # But only one argument
        exc_info=None,
    )

    result = formatter.format(record)

    assert "Bad message" in result


@pytest.mark.parametrize(
    list(LogFormatterTestCase._fields),
    LOG_FORMATTER_TEST_CASES,
    ids=[test.test_id for test in LOG_FORMATTER_TEST_CASES],
)
def test_log_formatter_levels(
    test_id: str,
    level: str,
    message: str,
    logger_name: str,
    expected_contains: list[str],
    expected_not_contains: list[str],
) -> None:
    """Test formatter with different log levels."""
    formatter = LogFormatter()
    level_int = getattr(logging, level)

    record = logging.LogRecord(
        name=logger_name,
        level=level_int,
        pathname="/test/path.py",
        lineno=42,
        msg=message,
        args=(),
        exc_info=None,
    )

    result = formatter.format(record)

    for expected in expected_contains:
        assert expected in result

    for not_expected in expected_not_contains:
        assert not_expected not in result


def test_debug_formatter_template_includes_debug_elements() -> None:
    """Debug template should include module and function info."""
    formatter = DebugLogFormatter()
    record = logging.LogRecord(
        name="test.logger",
        level=logging.INFO,
        pathname="/test/module.py",
        lineno=42,
        msg="test message",
        args=(),
        exc_info=None,
    )
    record.module = "test_module"
    record.funcName = "test_function"

    template = formatter.template(record)

    assert "%(module)s.%(funcName)s()" in template
    assert "%(lineno)d" in template


def test_debug_formatter_output_includes_debug_info() -> None:
    """Formatting should include debug metadata when level is DEBUG."""
    formatter = DebugLogFormatter()
    record = logging.LogRecord(
        name="test.logger",
        level=logging.DEBUG,
        pathname="/test/module.py",
        lineno=123,
        msg="debug message",
        args=(),
        exc_info=None,
    )
    record.module = "test_module"
    record.funcName = "test_function"

    result = formatter.format(record)

    assert "debug message" in result
    assert "test_module.test_function()" in result
    assert "123" in result
    assert "(D)" in result


def test_simple_formatter_returns_only_message() -> None:
    """Simple formatter should return only the message."""
    formatter = SimpleLogFormatter()
    record = logging.LogRecord(
        name="test.logger",
        level=logging.INFO,
        pathname="/test/path.py",
        lineno=42,
        msg="simple message",
        args=(),
        exc_info=None,
    )

    result = formatter.format(record)

    assert result == "simple message"


def test_simple_formatter_handles_arguments() -> None:
    """Simple formatter should expand arguments."""
    formatter = SimpleLogFormatter()
    record = logging.LogRecord(
        name="test.logger",
        level=logging.INFO,
        pathname="/test/path.py",
        lineno=42,
        msg="message with %s and %d",
        args=("text", 42),
        exc_info=None,
    )

    result = formatter.format(record)

    assert result == "message with text and 42"


def test_simple_formatter_excludes_metadata() -> None:
    """Simple formatter should exclude metadata such as logger name."""
    formatter = SimpleLogFormatter()
    record = logging.LogRecord(
        name="very.long.logger.name",
        level=logging.WARNING,
        pathname="/very/long/path/to/module.py",
        lineno=999,
        msg="clean message",
        args=(),
        exc_info=None,
    )

    result = formatter.format(record)

    assert "very.long.logger.name" not in result
    assert "WARNING" not in result
    assert "/very/long/path" not in result
    assert "999" not in result
    assert result == "clean message"


def test_repo_formatter_template_references_repo_info() -> None:
    """Repo template should inject bin_name and keyword values."""
    formatter = RepoLogFormatter()
    record = logging.LogRecord(
        name="libvcs.sync.git",
        level=logging.INFO,
        pathname="/libvcs/sync/git.py",
        lineno=42,
        msg="git operation",
        args=(),
        exc_info=None,
    )
    record.bin_name = "git"
    record.keyword = "clone"
    record.message = "git operation"  # RepoLogFormatter expects this

    template = formatter.template(record)

    assert "git" in template
    assert "clone" in template


def test_repo_formatter_formats_message() -> None:
    """Formatted repo log should include bin_name, keyword, and message."""
    formatter = RepoLogFormatter()
    record = logging.LogRecord(
        name="libvcs.sync.git",
        level=logging.INFO,
        pathname="/libvcs/sync/git.py",
        lineno=42,
        msg="Cloning repository",
        args=(),
        exc_info=None,
    )
    record.bin_name = "git"
    record.keyword = "clone"

    result = formatter.format(record)

    assert "git" in result
    assert "clone" in result
    assert "Cloning repository" in result


def test_repo_filter_accepts_repo_records() -> None:
    """Filter should accept records with keyword attribute."""
    repo_filter = RepoFilter()
    record = logging.LogRecord(
        name="libvcs.sync.git",
        level=logging.INFO,
        pathname="/libvcs/sync/git.py",
        lineno=42,
        msg="repo message",
        args=(),
        exc_info=None,
    )
    record.keyword = "clone"

    assert repo_filter.filter(record) is True


def test_repo_filter_rejects_non_repo_records() -> None:
    """Filter should reject records without keyword attribute."""
    repo_filter = RepoFilter()
    record = logging.LogRecord(
        name="regular.logger",
        level=logging.INFO,
        pathname="/regular/module.py",
        lineno=42,
        msg="regular message",
        args=(),
        exc_info=None,
    )

    assert repo_filter.filter(record) is False


def test_repo_filter_handles_keyword_in_dict() -> None:
    """Filter should honor keyword set directly on record dict."""
    repo_filter = RepoFilter()
    record = logging.LogRecord(
        name="libvcs.sync.git",
        level=logging.INFO,
        pathname="/libvcs/sync/git.py",
        lineno=42,
        msg="repo message",
        args=(),
        exc_info=None,
    )
    record.__dict__["keyword"] = "pull"

    assert repo_filter.filter(record) is True


def test_get_cli_logger_names_includes_base() -> None:
    """Helper returns expected CLI modules including base package."""
    names = get_cli_logger_names(include_self=True)
    expected = [
        "vcspull.cli",
        "vcspull.cli._colors",
        "vcspull.cli._output",
        "vcspull.cli._progress",
        "vcspull.cli._workspaces",
        "vcspull.cli.add",
        "vcspull.cli.config",
        "vcspull.cli.discover",
        "vcspull.cli.facts",
        "vcspull.cli.fmt",
        "vcspull.cli.import_cmd",
        "vcspull.cli.import_cmd._common",
        "vcspull.cli.import_cmd.codeberg",
        "vcspull.cli.import_cmd.codecommit",
        "vcspull.cli.import_cmd.forgejo",
        "vcspull.cli.import_cmd.gitea",
        "vcspull.cli.import_cmd.github",
        "vcspull.cli.import_cmd.gitlab",
        "vcspull.cli.list",
        "vcspull.cli.migrate",
        "vcspull.cli.search",
        "vcspull.cli.status",
        "vcspull.cli.sync",
        "vcspull.cli.worktree",
    ]
    assert names == expected


def test_get_cli_logger_names_without_base() -> None:
    """Helper omits base package when include_self is False."""
    names = get_cli_logger_names(include_self=False)
    assert "vcspull.cli" not in names
    assert all(name.startswith("vcspull.cli.") for name in names)


def test_setup_logger_default_behavior(caplog: LogCaptureFixture) -> None:
    """setup_logger should configure vcspull logger once at INFO level."""
    test_logger = logging.getLogger("test_logger")
    test_logger.handlers.clear()

    setup_logger(test_logger, level="INFO")

    vcspull_logger = logging.getLogger("vcspull")
    assert len(vcspull_logger.handlers) > 0
    assert vcspull_logger.propagate is True
    handler = vcspull_logger.handlers[0]
    assert isinstance(handler.formatter, SimpleLogFormatter)


def test_setup_logger_custom_level(caplog: LogCaptureFixture) -> None:
    """setup_logger should honor a DEBUG log level."""
    setup_logger(level="DEBUG")

    vcspull_logger = logging.getLogger("vcspull")
    assert vcspull_logger.level == logging.DEBUG
    handler = vcspull_logger.handlers[0]
    assert isinstance(handler.formatter, DebugLogFormatter)


def test_setup_logger_initializes_vcspull_logger(caplog: LogCaptureFixture) -> None:
    """Vcspull logger should exist with a simple formatter."""
    setup_logger(level="INFO")

    vcspull_logger = logging.getLogger("vcspull")
    assert len(vcspull_logger.handlers) > 0
    assert vcspull_logger.propagate is True
    handler = vcspull_logger.handlers[0]
    assert isinstance(handler.formatter, SimpleLogFormatter)


def test_setup_logger_leaves_cli_loggers_propagating(caplog: LogCaptureFixture) -> None:
    """CLI loggers should propagate without their own handlers."""
    setup_logger(level="INFO")

    for logger_name in [
        "vcspull.cli.add",
        "vcspull.cli.config",
        "vcspull.cli.sync",
    ]:
        logger = logging.getLogger(logger_name)
        assert logger.propagate is True
        assert len(logger.handlers) == 0


def test_setup_logger_configures_libvcs_logger(caplog: LogCaptureFixture) -> None:
    """Libvcs logger should receive RepoLogFormatter handler."""
    setup_logger(level="INFO")

    libvcs_logger = logging.getLogger("libvcs")
    assert len(libvcs_logger.handlers) > 0
    assert libvcs_logger.propagate is True
    handler = libvcs_logger.handlers[0]
    assert isinstance(handler.formatter, RepoLogFormatter)


def test_setup_logger_avoids_duplicate_handlers(caplog: LogCaptureFixture) -> None:
    """setup_logger should not add handlers to the provided logger."""
    test_logger = logging.getLogger("test_logger")
    test_logger.handlers.clear()

    setup_logger(test_logger, level="INFO")
    assert len(test_logger.handlers) == 0

    setup_logger(test_logger, level="INFO")
    assert len(test_logger.handlers) == 0


def test_setup_logger_with_none_creates_root_logger(
    caplog: LogCaptureFixture,
) -> None:
    """When no logger is provided, vcspull logger should be configured."""
    setup_logger(log=None, level="WARNING")

    vcspull_logger = logging.getLogger("vcspull")
    assert len(vcspull_logger.handlers) > 0
    assert vcspull_logger.level == logging.WARNING


def test_simple_formatter_integration(caplog: LogCaptureFixture) -> None:
    """Simple formatter should integrate with logging.Logger."""
    logger = logging.getLogger("test_simple")
    logger.handlers.clear()

    handler = logging.StreamHandler()
    handler.setFormatter(SimpleLogFormatter())
    logger.addHandler(handler)
    logger.setLevel(logging.INFO)

    logger.info("clean message")

    assert "clean message" in caplog.text


def test_debug_formatter_integration(caplog: LogCaptureFixture) -> None:
    """Debug formatter should output debug metadata."""
    logger = logging.getLogger("test_debug")
    logger.handlers.clear()

    handler = logging.StreamHandler()
    handler.setFormatter(DebugLogFormatter())
    logger.addHandler(handler)
    logger.setLevel(logging.DEBUG)

    logger.debug("debug message")

    assert "debug message" in caplog.text


def test_debug_formatter_shows_time_and_traceback() -> None:
    """Debug output has the time of day and the stack of a logged exception."""
    with pytest.raises(ValueError, match="many") as caught:
        int("many")
    record = logging.LogRecord(
        "vcspull",
        logging.DEBUG,
        "cli.py",
        1,
        "failed",
        (),
        (caught.type, caught.value, caught.tb),
    )
    record.created = time.mktime((2026, 12, 27, 14, 35, 52, 0, 0, -1))

    first, *stack = DebugLogFormatter(color=False).format(record).splitlines()

    assert first.startswith("(D) [14:35:52] vcspull ")
    assert stack[0] == "    Traceback (most recent call last):"
    assert stack[-1].startswith("    ValueError: invalid literal for int()")


def test_repo_formatter_color() -> None:
    """The repository name is not dimmed, and ``color=False`` gives plain text."""
    record = logging.LogRecord(
        "libvcs.sync.git", logging.WARNING, "git.py", 1, "target drifted", (), None
    )
    record.bin_name = "git"
    record.keyword = "flask"

    dimmed, _, rest = RepoLogFormatter().format(record).partition("|git| ")
    assert Style.DIM in dimmed
    assert rest.startswith(Style.NORMAL)
    assert RepoLogFormatter(color=False).format(record) == (
        "|git| (flask)  target drifted"
    )


def test_repo_filter_integration(caplog: LogCaptureFixture) -> None:
    """RepoFilter should pass repo logs and ignore others."""
    logger = logging.getLogger("test_repo")
    logger.handlers.clear()
    logger.propagate = False

    handler = logging.StreamHandler()
    handler.setFormatter(RepoLogFormatter())
    handler.addFilter(RepoFilter())
    logger.addHandler(handler)
    logger.setLevel(logging.INFO)

    record = logging.LogRecord(
        name="test_repo",
        level=logging.INFO,
        pathname="test.py",
        lineno=1,
        msg="repo operation",
        args=(),
        exc_info=None,
    )
    record.bin_name = "git"
    record.keyword = "clone"
    record.message = "repo operation"  # RepoLogFormatter expects this

    logger.handle(record)

    logger.info("regular message")

    repo_filter = RepoFilter()
    assert repo_filter.filter(record) is True

    regular_record = logging.LogRecord(
        name="test_repo",
        level=logging.INFO,
        pathname="test.py",
        lineno=1,
        msg="regular message",
        args=(),
        exc_info=None,
    )
    assert repo_filter.filter(regular_record) is False


def test_setup_logger_default_libvcs_stream_level_is_warning() -> None:
    """At ``-v`` count 0, the libvcs StreamHandler drops INFO and DEBUG.

    Regression for the user-reported flood of ``|git| (repo) ...`` lines
    that should not appear unless the user opts into ``-v``.
    """
    setup_logger(level="INFO", verbosity=0)
    libvcs_logger = logging.getLogger("libvcs")
    stream_handlers = [
        h
        for h in libvcs_logger.handlers
        if isinstance(h, logging.StreamHandler)
        and not isinstance(h, logging.FileHandler)
    ]
    assert stream_handlers, "libvcs logger should have a StreamHandler"
    assert all(h.level == logging.WARNING for h in stream_handlers)


def test_setup_logger_v_lifts_libvcs_stream_to_info() -> None:
    """``-v`` (verbosity=1) opens libvcs INFO on the terminal."""
    setup_logger(level="INFO", verbosity=1)
    libvcs_logger = logging.getLogger("libvcs")
    stream_handlers = [
        h
        for h in libvcs_logger.handlers
        if isinstance(h, logging.StreamHandler)
        and not isinstance(h, logging.FileHandler)
    ]
    assert stream_handlers
    assert all(h.level == logging.INFO for h in stream_handlers)


def test_setup_logger_vv_lifts_libvcs_stream_to_debug() -> None:
    """``-vv`` (verbosity>=2) opens libvcs DEBUG on the terminal."""
    setup_logger(level="INFO", verbosity=2)
    libvcs_logger = logging.getLogger("libvcs")
    stream_handlers = [
        h
        for h in libvcs_logger.handlers
        if isinstance(h, logging.StreamHandler)
        and not isinstance(h, logging.FileHandler)
    ]
    assert stream_handlers
    assert all(h.level == logging.DEBUG for h in stream_handlers)


def test_setup_logger_pins_vcspull_stream_to_resolved_level() -> None:
    """The vcspull StreamHandler gets a per-handler level (not just logger)."""
    setup_logger(level="INFO", verbosity=0)
    vcspull_logger = logging.getLogger("vcspull")
    stream_handlers = [
        h
        for h in vcspull_logger.handlers
        if isinstance(h, logging.StreamHandler)
        and not isinstance(h, logging.FileHandler)
    ]
    assert stream_handlers
    assert all(h.level == logging.INFO for h in stream_handlers)


def test_setup_file_logger_does_not_open_stream_floodgate(
    tmp_path: pathlib.Path,
) -> None:
    """``setup_file_logger`` must not open the terminal StreamHandler floodgate.

    Regression for the floodgate bug: prior versions of ``setup_logger``
    left the StreamHandler with no per-handler level, so when the file
    logger bumped the parent logger to DEBUG (so the FileHandler could
    capture full traces), the terminal handler also accepted DEBUG and
    spammed ``|git| (repo) head_sha: ...`` style lines into the user's
    terminal.
    """
    import vcspull.log as log_mod

    setup_logger(level="INFO", verbosity=0)
    libvcs_logger = logging.getLogger("libvcs")
    stream_handlers_before = [
        h
        for h in libvcs_logger.handlers
        if isinstance(h, logging.StreamHandler)
        and not isinstance(h, logging.FileHandler)
    ]
    levels_before = [h.level for h in stream_handlers_before]

    handler = log_mod.setup_file_logger(tmp_path / "vcspull-debug.log")
    try:
        # The file handler must accept DEBUG so the npm-style log captures
        # the full trace.
        assert handler.level == logging.DEBUG
        # The libvcs logger may now sit at DEBUG (so DEBUG records reach the
        # FileHandler) -- but the StreamHandler levels MUST be unchanged.
        stream_handlers_after = [
            h
            for h in libvcs_logger.handlers
            if isinstance(h, logging.StreamHandler)
            and not isinstance(h, logging.FileHandler)
        ]
        levels_after = [h.level for h in stream_handlers_after]
        assert levels_after == levels_before, (
            f"setup_file_logger must not change StreamHandler levels: "
            f"before={levels_before} after={levels_after}"
        )
    finally:
        log_mod.teardown_file_logger(handler)


def test_setup_twice_keeps_one_debug_log(tmp_path: pathlib.Path) -> None:
    """A second run in one process does not open the file again or take it over."""
    import vcspull.log as log_mod

    setup_logger()
    path = tmp_path / "debug.log"
    handler = log_mod.setup_file_logger(path)
    try:
        assert log_mod.setup_file_logger(path) is handler
        setup_logger()
        logging.getLogger("vcspull").warning("kept")
        handler.flush()
        assert "[WARNING] vcspull" in path.read_text(encoding="utf-8")
        assert logging.getLogger("vcspull").handlers.count(handler) == 1
    finally:
        log_mod.teardown_file_logger(handler)


def test_setup_logger_can_leave_stdout_to_json(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Warnings never go to standard output, and with ``to_stderr`` no line does."""

    def log_lines() -> tuple[str, str]:
        logging.getLogger("vcspull").info("added")
        logging.getLogger("vcspull").warning("careful")
        return capsys.readouterr()

    setup_logger(to_stderr=True)
    assert log_lines() == ("", "added\ncareful\n")
    setup_logger()
    assert log_lines() == ("added\n", "careful\n")


def test_indicator_preserves_target_drift_warnings(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Default verbosity retains policy warnings and suppresses duplicate failures."""
    from vcspull.cli._progress import SyncStatusIndicator
    from vcspull.cli.sync import _install_indicator_log_diverter

    original = io.StringIO()
    terminal = io.StringIO()
    handler = logging.StreamHandler(original)
    handler.setLevel(logging.WARNING)
    logger = logging.getLogger("libvcs")
    # Isolate handler state from application logging configured by other tests.
    monkeypatch.setattr(logger, "handlers", [handler])
    monkeypatch.setattr(logger, "propagate", False)
    previous_level = logger.level
    logger.setLevel(logging.WARNING)
    indicator = SyncStatusIndicator(enabled=True, stream=terminal, tty=True)
    restore = _install_indicator_log_diverter(indicator)
    try:
        logger.warning("target changed", extra={"vcs_event": "target_drift"})
        logger.error("duplicate failure")
    finally:
        restore()
        indicator.close()
        logger.setLevel(previous_level)
    assert "target changed" in terminal.getvalue()
    assert "duplicate failure" not in terminal.getvalue()
    assert handler.stream is original
    assert handler.level == logging.WARNING
    assert not handler.filters


def test_indicator_log_diverter_respects_verbose_user() -> None:
    """At ``-v``/``-vv``, the diverter leaves libvcs StreamHandler alone.

    Users who explicitly asked for libvcs INFO (``-v``) or DEBUG
    (``-vv``) want to see what libvcs is doing; silencing them
    defeats the purpose of the verbosity flag. Only the default
    (WARNING) gets filtered.
    """
    from vcspull.cli._progress import build_indicator
    from vcspull.cli.sync import _install_indicator_log_diverter

    setup_logger(level="INFO", verbosity=1)
    libvcs_logger = logging.getLogger("libvcs")
    handlers = [
        h
        for h in libvcs_logger.handlers
        if isinstance(h, logging.StreamHandler)
        and not isinstance(h, logging.FileHandler)
    ]
    assert handlers
    levels_before = [h.level for h in handlers]
    assert all(level == logging.INFO for level in levels_before)

    indicator = build_indicator(human=True, color="always", tty=True)
    try:
        restore = _install_indicator_log_diverter(indicator)
        try:
            levels_during = [h.level for h in handlers]
            assert levels_during == levels_before, (
                f"diverter must not change level when user is at -v/-vv; "
                f"got {levels_during}"
            )
        finally:
            restore()
    finally:
        indicator.close()
