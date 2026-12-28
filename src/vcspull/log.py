"""Log utilities for formatting CLI output in vcspull.

This module containers special formatters for processing the additional context
information from :class:`libvcs.base.RepoLoggingAdapter`.

Colorized formatters for generic logging inside the application is also
provided.
"""

from __future__ import annotations

import contextlib
import importlib
import logging
import os
import pathlib
import pkgutil
import re
import sys
import tempfile
import time
import typing as t
from datetime import datetime
from functools import lru_cache

from colorama import Fore, Style

from vcspull._internal.private_path import mask_passwords
from vcspull.util import discard_stdout

LEVEL_COLORS = {
    "DEBUG": Fore.BLUE,  # Blue
    "INFO": Fore.GREEN,  # Green
    "WARNING": Fore.YELLOW,
    "ERROR": Fore.RED,
    "CRITICAL": Fore.RED,
}


_STYLE_RE = re.compile(r"\x1b\[[0-9;]*m")


def _plain(text: str) -> str:
    r"""Return *text* without its color codes.

    Examples
    --------
    >>> _plain("\x1b[32m✓\x1b[0m done")
    '✓ done'
    """
    return _STYLE_RE.sub("", text)


@lru_cache(maxsize=1)
def get_cli_logger_names(include_self: bool = True) -> list[str]:
    """Return logger names under ``vcspull.cli``."""
    names: set[str] = set()
    exclude = {"vcspull.cli._formatter"}
    cli_module = importlib.import_module("vcspull.cli")
    if include_self:
        names.add(cli_module.__name__)

    if hasattr(cli_module, "__path__"):
        for module_info in pkgutil.walk_packages(
            cli_module.__path__,
            prefix="vcspull.cli.",
        ):
            if module_info.name in exclude:
                continue
            names.add(module_info.name)

    return sorted(names)


def _libvcs_stream_level(verbosity: int) -> int:
    """Return the libvcs StreamHandler level for a given ``-v`` count.

    Reporter expectation: at the default verbosity, libvcs's chatty
    ``log.info("Updating to '%s'.")`` and ``log.debug("git_tag: ...")``
    crumb lines should NOT print on the terminal -- only WARNING+ does.
    ``-v`` lifts that to INFO; ``-vv`` to DEBUG. The debug log file
    (``setup_file_logger``) is always DEBUG regardless of this knob.
    """
    if verbosity >= 2:
        return logging.DEBUG
    if verbosity >= 1:
        return logging.INFO
    return logging.WARNING


def setup_logger(
    log: logging.Logger | None = None,
    level: t.Literal["DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"] = "INFO",
    verbosity: int = 0,
    *,
    color: bool = True,
    stderr_color: bool = True,
    to_stderr: bool = False,
) -> None:
    """Configure the vcspull logging hierarchy once and reuse it everywhere.

    The ``level`` argument governs the *vcspull* logger and its CLI
    submodules; existing callers and ``--log-level`` users see no change.

    The ``verbosity`` argument (``-v`` count from the sync subcommand) drives
    the *libvcs* StreamHandler level via :func:`_libvcs_stream_level`.
    Setting it as a *per-handler* filter -- not a logger-level filter -- is
    deliberate: ``setup_file_logger`` later raises both loggers to DEBUG so
    the debug file captures the full trace, and without per-handler levels
    on the StreamHandlers that bump would also open the terminal floodgate.
    See ``tests/test_log.py::test_setup_file_logger_does_not_open_stream_floodgate``
    for the regression guard.

    Warnings and errors go to standard error, and so do the lines of libvcs. What
    a command reports goes to standard output, or with ``to_stderr`` to standard
    error too, which leaves standard output to the command's JSON. ``color`` and
    ``stderr_color`` keep the color codes on the two streams.
    """
    resolved_level = getattr(logging, level.upper(), logging.INFO)
    libvcs_stream_level = _libvcs_stream_level(verbosity)

    vcspull_logger = logging.getLogger("vcspull")
    formatter_class = (
        DebugLogFormatter if resolved_level <= logging.DEBUG else SimpleLogFormatter
    )

    # ``vcspull`` installs a NullHandler at import time so library consumers don't
    # see "No handler could be found" warnings.  When running the CLI we need a
    # real stream handler though, so treat a NullHandler-only configuration the
    # same as "no handlers" and replace it with our formatter-aware handler.
    existing_handlers = [
        handler
        for handler in vcspull_logger.handlers
        if not isinstance(handler, logging.NullHandler)
    ]
    if not existing_handlers:
        for handler in list(vcspull_logger.handlers):
            vcs_handler_is_null = isinstance(handler, logging.NullHandler)
            if vcs_handler_is_null:
                vcspull_logger.removeHandler(handler)
        existing_handlers = [CliHandler(problems=False), CliHandler(problems=True)]
        for handler in existing_handlers:
            vcspull_logger.addHandler(handler)
    # The streams and the format may differ from those of an earlier call.
    for handler in existing_handlers:
        if isinstance(handler, logging.FileHandler):
            continue
        on_stderr = to_stderr or (isinstance(handler, CliHandler) and handler.problems)
        if isinstance(handler, logging.StreamHandler):
            with contextlib.suppress(ValueError):
                handler.flush()
            handler.stream = sys.stderr if on_stderr else sys.stdout
        handler.setFormatter(
            formatter_class(color=stderr_color if on_stderr else color)
        )

    # Pin a per-handler level on every vcspull StreamHandler. This is what
    # keeps ``setup_file_logger``'s logger-level bump to DEBUG from leaking
    # into the terminal: even when the logger accepts DEBUG records, the
    # handler's own filter still drops them.
    for handler in existing_handlers:
        if isinstance(handler, logging.StreamHandler) and not isinstance(
            handler,
            logging.FileHandler,
        ):
            handler.setLevel(resolved_level)

    vcspull_logger.setLevel(resolved_level)
    vcspull_logger.propagate = True

    # Ensure CLI modules bubble up to the main vcspull logger instead of
    # attaching their own handlers, which keeps output centralized and
    # prevents duplicate streams in tests.
    for logger_name in get_cli_logger_names(include_self=True):
        cli_logger = logging.getLogger(logger_name)
        for handler in list(cli_logger.handlers):
            if isinstance(handler, logging.StreamHandler) and isinstance(
                handler.formatter,
                (SimpleLogFormatter, DebugLogFormatter),
            ):
                cli_logger.removeHandler(handler)
        cli_logger.setLevel(resolved_level)
        cli_logger.propagate = True

    # Configure libvcs logger with repo formatting but keep propagation for caplog
    repo_logger = logging.getLogger("libvcs")
    if not repo_logger.handlers:
        repo_channel = logging.StreamHandler()
        repo_channel.addFilter(RepoFilter())
        repo_logger.addHandler(repo_channel)
    # Pin the libvcs StreamHandler's per-handler level using the verbosity
    # ladder. Default WARNING means the chatty ``|git| (repo) Updating to
    # 'main'.`` traffic stays out of the terminal; ``-v`` opens INFO, ``-vv``
    # opens DEBUG. FileHandlers (debug log) keep their own level (DEBUG).
    for handler in repo_logger.handlers:
        if isinstance(handler, logging.StreamHandler) and not isinstance(
            handler,
            logging.FileHandler,
        ):
            handler.setLevel(libvcs_stream_level)
            handler.setFormatter(RepoLogFormatter(color=stderr_color))
    # The libvcs *logger* level is the floor for everything attached to it,
    # including any FileHandler we install later. Keep it low enough that
    # both the StreamHandler and the eventual FileHandler still see records
    # at their own per-handler thresholds. ``min(libvcs_stream_level, DEBUG)``
    # is just DEBUG, which means the file logger always wins -- which is the
    # behaviour we want.
    repo_logger.setLevel(min(libvcs_stream_level, logging.DEBUG))
    repo_logger.propagate = True

    target_logger = log or vcspull_logger
    target_logger.setLevel(resolved_level)
    target_logger.propagate = True

    # Keep root logger at least aware of the desired level for debugging tools
    root_logger = logging.getLogger()
    if not root_logger.handlers:
        root_logger.setLevel(resolved_level)


class LogFormatter(logging.Formatter):
    """Log formatting for vcspull."""

    def template(self, record: logging.LogRecord) -> str:
        """Return the prefix for the log message. Template for Formatter.

        Parameters
        ----------
        record : :py:class:`logging.LogRecord`
            Passed in from inside the :py:meth:`logging.Formatter.format` record.
        """
        reset = [Style.RESET_ALL]
        levelname = [
            LEVEL_COLORS.get(record.levelname, ""),
            Style.BRIGHT,
            "(%(levelname)s)",
            Style.RESET_ALL,
            " ",
        ]
        asctime = [
            "[",
            Fore.BLACK,
            Style.DIM,
            Style.BRIGHT,
            "%(asctime)s",
            Fore.RESET,
            Style.RESET_ALL,
            "]",
        ]
        name = [
            " ",
            Fore.WHITE,
            Style.DIM,
            Style.BRIGHT,
            "%(name)s",
            Fore.RESET,
            Style.RESET_ALL,
            " ",
        ]

        return "".join(reset + levelname + asctime + name + reset)

    def __init__(
        self,
        color: bool = True,
        fmt: str | None = None,
        datefmt: str | None = None,
        style: t.Literal["%", "{", "$"] = "%",
        validate: bool = True,
        defaults: t.Mapping[str, object] | None = None,
    ) -> None:
        logging.Formatter.__init__(
            self,
            fmt=fmt,
            datefmt=datefmt,
            style=style,
            validate=validate,
            defaults=defaults,
        )
        self.color = color

    def format(self, record: logging.LogRecord) -> str:
        """Format log record."""
        try:
            record.message = record.getMessage()
        except Exception as e:
            record.message = f"Bad message ({e!r}): {record.__dict__!r}"

        date_format = "%H:%M:%S"
        formatting = self.converter(record.created)
        record.asctime = time.strftime(date_format, formatting)
        prefix = self.template(record) % record.__dict__

        formatted = prefix + " " + record.message
        if record.exc_info and not record.exc_text:
            record.exc_text = self.formatException(record.exc_info)
        if record.exc_text:
            formatted += "\n" + record.exc_text
        formatted = mask_passwords(formatted).replace("\n", "\n    ")
        return formatted if self.color else _plain(formatted)


class DebugLogFormatter(LogFormatter):
    """Provides greater technical details than standard log Formatter."""

    def template(self, record: logging.LogRecord) -> str:
        """Return the prefix for the log message. Template for Formatter.

        Parameters
        ----------
        record : :class:`logging.LogRecord`
            Passed from inside the :py:meth:`logging.Formatter.format` record.
        """
        reset = [Style.RESET_ALL]
        levelname = [
            LEVEL_COLORS.get(record.levelname, ""),
            Style.BRIGHT,
            "(%(levelname)1.1s)",
            Style.RESET_ALL,
            " ",
        ]
        asctime = [
            "[",
            Fore.BLACK,
            Style.DIM,
            Style.BRIGHT,
            "%(asctime)s",
            Fore.RESET,
            Style.RESET_ALL,
            "]",
        ]
        name = [
            " ",
            Fore.WHITE,
            Style.DIM,
            Style.BRIGHT,
            "%(name)s",
            Fore.RESET,
            Style.RESET_ALL,
            " ",
        ]
        module_func_name = [Fore.GREEN, Style.BRIGHT, "%(module)s.%(funcName)s()"]
        lineno = [
            Fore.BLACK,
            Style.DIM,
            Style.BRIGHT,
            ":",
            Style.RESET_ALL,
            Fore.CYAN,
            "%(lineno)d",
        ]

        return "".join(
            reset + levelname + asctime + name + module_func_name + lineno + reset,
        )


class RepoLogFormatter(LogFormatter):
    """Log message for VCS repository."""

    def template(self, record: logging.LogRecord) -> str:
        """Template for logging vcs bin name, along with a contextual hint."""
        record.message = (
            f"{Fore.MAGENTA}{Style.BRIGHT}{record.message}{Fore.RESET}{Style.RESET_ALL}"
        )
        if not hasattr(record, "bin_name") or not hasattr(record, "keyword"):
            msg = "A repository log record requires bin_name and keyword"
            raise AttributeError(msg)
        return (
            f"{Fore.GREEN + Style.DIM}|{record.bin_name}| "
            f"{Style.NORMAL}{Fore.YELLOW}({record.keyword}) {Fore.RESET}"
        )


class SimpleLogFormatter(logging.Formatter):
    """Simple formatter that outputs only the message, like print()."""

    def __init__(self, *, color: bool = True) -> None:
        super().__init__()
        self.color = color

    def format(self, record: logging.LogRecord) -> str:
        """Format log record to just return the message."""
        message = record.getMessage()
        return message if self.color else _plain(message)


class CliHandler(logging.StreamHandler[t.TextIO]):
    """Handler for the warnings and errors of a command, or for its other lines."""

    def __init__(self, *, problems: bool) -> None:
        super().__init__(sys.stderr if problems else sys.stdout)
        self.problems = problems

    def emit(self, record: logging.LogRecord) -> None:
        """Write a record of this kind, and leave the others to the other handler."""
        if (record.levelno >= logging.WARNING) is self.problems:
            super().emit(record)

    def handleError(self, record: logging.LogRecord) -> None:  # noqa: N802
        """Drop later output if the pipe is closed, else report the error."""
        if self.stream is sys.stdout and isinstance(sys.exc_info()[1], BrokenPipeError):
            discard_stdout()
        else:
            super().handleError(record)


class RepoFilter(logging.Filter):
    """Only include repo logs for this type of record."""

    def filter(self, record: logging.LogRecord) -> bool:
        """Only return a record if a keyword object."""
        return "keyword" in record.__dict__


#: Format string for the debug log file. Verbose enough to trace a hang:
#: level, timestamp (to millisecond), logger, module:line, and the message.
_DEBUG_FILE_FORMAT = (
    "%(asctime)s.%(msecs)03d [%(levelname)s] %(name)s "
    "%(module)s:%(lineno)d -- %(message)s"
)

_DEBUG_FILE_DATE_FORMAT = "%Y-%m-%dT%H:%M:%S"


def default_debug_log_path() -> pathlib.Path:
    """Return the path where vcspull writes its per-invocation debug log.

    Mirrors the ``npm`` / ``pnpm`` convention of dropping a timestamped log
    file in the system temp directory on every run. The file is always created
    but its path is only surfaced to the user when something went wrong
    (failure or timeout), so clean runs stay quiet.

    Logs land under a ``vcspull/`` subdirectory of the system tempdir
    (e.g. ``/tmp/vcspull/debug-<ts>-<pid>.log``) so the dir name in
    ``/tmp/`` is self-describing instead of relying on a ``vcspull-``
    file prefix that gets lost in a busy tempdir. Under pytest
    (``PYTEST_CURRENT_TEST`` is set) the subdirectory is
    ``vcspull-test/`` instead -- an automatic safety net so tests that
    incidentally invoke this helper without redirecting ``TMPDIR``
    can't pollute the production log dir.

    Examples
    --------
    >>> path = default_debug_log_path()
    >>> path.name.startswith("debug-")
    True
    >>> path.suffix
    '.log'
    >>> path.parent.name in {"vcspull", "vcspull-test"}
    True
    >>> path.parent.parent == pathlib.Path(tempfile.gettempdir())
    True
    """
    stamp = datetime.now().astimezone().strftime("%Y%m%dT%H%M%S")
    pid = os.getpid()
    subdir = "vcspull-test" if "PYTEST_CURRENT_TEST" in os.environ else "vcspull"
    return pathlib.Path(tempfile.gettempdir()) / subdir / f"debug-{stamp}-{pid}.log"


class _DebugFileFormatter(logging.Formatter):
    """Format a record, its traceback included, without the passwords in URLs."""

    def format(self, record: logging.LogRecord) -> str:
        """Return the text of *record* for the debug log."""
        return mask_passwords(super().format(record))


def setup_file_logger(
    path: pathlib.Path,
    *,
    level: int = logging.DEBUG,
) -> logging.FileHandler:
    """Attach a file handler to the ``vcspull`` and ``libvcs`` loggers.

    Unlike :func:`setup_logger`, this handler is not tied to stdout -- it
    captures the full debug trace so a post-mortem (npm/pnpm/yarn style) has
    enough context to diagnose a timeout even when the CLI output was
    aggressively summarised.

    Parameters
    ----------
    path : pathlib.Path
        Destination file. Parent directories are created as needed. An
        existing file is appended to so a single session that sets up logging
        multiple times does not clobber earlier context.
    level : int
        Threshold for the file handler. Defaults to :data:`logging.DEBUG`
        because the file is consulted only when diagnosing a failure.
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    path.touch(mode=0o600)

    loggers = [logging.getLogger(name) for name in ("vcspull", "libvcs")]
    handler = next(
        (
            attached
            for logger in loggers
            for attached in logger.handlers
            if isinstance(attached, logging.FileHandler)
            and attached.baseFilename == os.path.abspath(path)  # noqa: PTH100
        ),
        None,
    ) or logging.FileHandler(path, mode="a", encoding="utf-8")
    handler.setLevel(level)
    handler.setFormatter(
        _DebugFileFormatter(_DEBUG_FILE_FORMAT, datefmt=_DEBUG_FILE_DATE_FORMAT),
    )

    # Attach to both loggers so libvcs's per-repo activity is captured alongside
    # vcspull's own structured events. A second call for one file returns the
    # handler that is already attached, and adding that one again does nothing.
    for logger in loggers:
        logger.addHandler(handler)
        # Ensure the logger itself lets DEBUG records through to the handler.
        #
        # Invariant: this raises the *logger* level to DEBUG, which would
        # ordinarily open the floodgate to every attached StreamHandler too.
        # ``setup_logger`` pins explicit per-handler levels on every
        # ``StreamHandler`` (default WARNING; ``-v`` INFO; ``-vv`` DEBUG)
        # so the bump here doesn't reach the terminal -- the StreamHandler's
        # own filter still drops records below its level. If anyone ever
        # "simplifies" ``setup_logger`` to drop the per-handler levels, this
        # block will silently re-open the libvcs DEBUG floodgate to stdout.
        # Regression-guarded by
        # ``test_setup_file_logger_does_not_open_stream_floodgate`` in
        # ``tests/test_log.py``.
        if logger.level == logging.NOTSET or logger.level > level:
            logger.setLevel(level)

    return handler


def teardown_file_logger(
    handler: logging.FileHandler, *, delete_empty: bool = False
) -> None:
    """Flush and detach ``handler`` from the vcspull/libvcs loggers.

    With *delete_empty*, a log that nothing was written to is deleted.
    """
    try:
        handler.flush()
        handler.close()
    except ValueError:
        # Handler already closed; nothing to do.
        pass
    for logger_name in ("vcspull", "libvcs"):
        logger = logging.getLogger(logger_name)
        if handler in logger.handlers:
            logger.removeHandler(handler)
    path = pathlib.Path(handler.baseFilename)
    if delete_empty and not has_content(path):
        with contextlib.suppress(OSError):
            path.unlink()


def has_content(path: pathlib.Path | None) -> t.TypeGuard[pathlib.Path]:
    """Return whether *path* is a file with something in it.

    >>> has_content(None), has_content(tmp_path / "missing.log")
    (False, False)
    """
    return path is not None and path.is_file() and path.stat().st_size > 0
