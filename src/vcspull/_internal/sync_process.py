"""Own CLI sync workers, native descendants, and streamed output."""

from __future__ import annotations

import codecs
import collections.abc
import contextlib
import dataclasses
import datetime as dt
import json
import logging
import os
import pathlib
import selectors
import signal
import subprocess
import sys
import threading
import time
import types
import typing as t

from libvcs import RecoveryToken, SyncConflict, SyncResult, WorkingCopyPosition
from libvcs.sync.git import GitRemote
from libvcs.sync.hg import HgRemote

from vcspull._internal.private_path import mask_passwords
from vcspull._internal.sync import sync_result_data

_INSPECTION_TIMEOUT_SECONDS = 5.0


@dataclasses.dataclass(slots=True)
class SyncOutcome:
    """Keep completed results separate from forced termination and inspection.

    Attributes
    ----------
    status : {"synced", "failed", "timed_out"}
        Terminal watchdog classification for the worker run.
    captured_output : str | None
        Buffered worker stdout/stderr when running in machine-readable mode.
    error : BaseException | None
        Synthesized failure exception when ``status == "failed"``.
    duration : float
        Elapsed wall-clock seconds spent in the worker run.
    result : SyncResult | None
        Deserialized synchronization result from the worker, if reported.
    retained_recoveries : tuple[SyncResult, ...]
        Retained recovery records discovered by post-failure inspection.
    worktree : dict[str, t.Any] | None
        Serialized worktree plan entry returned by a ``"worktree"`` worker.
    left_commits : tuple[tuple[str, str], ...]
        Hash and subject of commits that no branch or tag holds, which the sync
        moved away from.
    drift : str | None
        How the checkout differs from the config, if ``drift: warn`` left it so.
    changes : tuple[str, ...]
        What else the sync changed, such as the URL of a remote.
    before, after : WorkingCopyPosition | None
        Where the checkout was and is, as far as the worker could read it.
    """

    status: t.Literal["synced", "failed", "timed_out"]
    captured_output: str | None = None
    error: BaseException | None = None
    duration: float = 0.0
    result: SyncResult | None = None
    retained_recoveries: tuple[SyncResult, ...] = ()
    worktree: dict[str, t.Any] | None = None
    left_commits: tuple[tuple[str, str], ...] = ()
    drift: str | None = None
    changes: tuple[str, ...] = ()
    before: WorkingCopyPosition | None = None
    after: WorkingCopyPosition | None = None


class CancelFlag:
    """Ask running workers to stop.

    A signal handler may set it. ``threading.Event`` takes a lock to do that,
    which deadlocks if the handler interrupts the thread that holds it.
    """

    def __init__(self) -> None:
        self._requests = 0

    def is_set(self) -> bool:
        """Return whether a stop was requested."""
        return self._requests > 0

    def is_urgent(self) -> bool:
        """Return whether a stop was requested again, to skip the clean-up."""
        return self._requests > 1

    def set(self) -> None:
        """Request a stop."""
        self._requests += 1


@contextlib.contextmanager
def defer_sigint(cancel_event: CancelFlag) -> collections.abc.Generator[None]:
    """Let the first Ctrl-C set ``cancel_event`` and the next one interrupt.

    ``KeyboardInterrupt`` can surface between any two steps, such as counting a
    repository and reporting it. The caller checks ``cancel_event`` where it is
    safe to stop instead. A SIGINT handler other than Python's own stays in place.

    Examples
    --------
    >>> import signal
    >>> cancel_event = CancelFlag()
    >>> with defer_sigint(cancel_event):
    ...     signal.raise_signal(signal.SIGINT)
    ...     cancel_event.is_set()
    True
    """
    if (
        threading.current_thread() is not threading.main_thread()
        or signal.getsignal(signal.SIGINT) is not signal.default_int_handler
    ):
        yield
        return

    def on_sigint(signum: int, frame: types.FrameType | None) -> None:
        cancel_event.set()
        if cancel_event.is_urgent():
            signal.default_int_handler(signum, frame)

    signal.signal(signal.SIGINT, on_sigint)
    try:
        yield
    finally:
        signal.signal(signal.SIGINT, signal.default_int_handler)


class SyncInterrupted(KeyboardInterrupt):
    """Carry retained recovery information through CLI interrupt cleanup."""

    def __init__(self, outcome: SyncOutcome) -> None:
        self.outcome = outcome
        super().__init__()


@dataclasses.dataclass(slots=True)
class _Exchange:
    terminal: dict[str, t.Any] | None
    output: str
    timed_out: bool
    returncode: int | None
    interrupted: bool
    protocol_error: str | None


def _result_from_data(data: dict[str, t.Any]) -> SyncResult:
    if (
        type(data["ok"]) is not bool
        or data["update_state"] not in ("not-started", "completed", "failed", "unknown")
        or data["preservation_state"]
        not in ("not-needed", "saved", "restored", "conflicted", "failed", "unknown")
    ):
        message = "invalid sync result state"
        raise ValueError(message)
    result = SyncResult(
        ok=data["ok"],
        update_state=data["update_state"],
        preservation_state=data["preservation_state"],
        recovery=RecoveryToken(**data["recovery"]) if data["recovery"] else None,
        conflicts=tuple(SyncConflict(**item) for item in data["conflicts"]),
    )
    for error in data["errors"]:
        result.add_error(error["step"], error["message"])
    return result


def _position_data(position: WorkingCopyPosition | None) -> dict[str, t.Any] | None:
    return dataclasses.asdict(position) if position is not None else None


def _position_from_data(data: dict[str, t.Any] | None) -> WorkingCopyPosition | None:
    return WorkingCopyPosition(**data) if data is not None else None


def _result_data(result: SyncResult) -> dict[str, t.Any]:
    return {"ok": result.ok, **sync_result_data(result)}


def _worker_command(control_fd: int, lifeline_fd: int) -> list[str]:
    return [
        sys.executable,
        # Without -P, -c imports a json.py from the folder the user is in.
        "-P",
        "-u",
        "-c",
        (
            "import sys; sys.path.insert(0, sys.argv.pop(1)); "
            "from vcspull._internal.sync_process import _main; _main()"
        ),
        str(pathlib.Path(__file__).resolve().parents[2]),
        str(control_fd),
        str(lifeline_fd),
    ]


def _json_default(value: t.Any) -> str | dict[str, t.Any]:
    if isinstance(value, os.PathLike):
        return str(os.fspath(value))
    if isinstance(value, (GitRemote, HgRemote)):
        return {"fetch_url": value.fetch_url, "push_url": value.push_url}
    message = f"sync request contains unsupported {type(value).__name__}"
    raise TypeError(message)


def _stop_process(process: subprocess.Popen[bytes]) -> None:
    """Stop the owned session before reaping its leader or returning to the batch."""
    # On Darwin/XNU, os.killpg against an exiting/zombie process group raises EPERM.
    with contextlib.suppress(ProcessLookupError, PermissionError):
        os.killpg(process.pid, signal.SIGTERM)
    try:
        process.wait(timeout=0.2)
    except subprocess.TimeoutExpired:
        pass
    finally:
        # Descendants can outlive a leader that handles TERM promptly.
        with contextlib.suppress(ProcessLookupError, PermissionError):
            os.killpg(process.pid, signal.SIGKILL)
    try:
        process.wait(timeout=0.5)
    except subprocess.TimeoutExpired as error:
        message = "sync worker could not be stopped; repository state is unknown"
        raise RuntimeError(message) from error


_sessions: set[subprocess.Popen[str]] = set()


@contextlib.contextmanager
def tracked_session(
    process: subprocess.Popen[str],
) -> collections.abc.Generator[None, None, None]:
    """Let :func:`stop_sessions` find *process*, which leads a session of its own.

    Ctrl-C in the terminal does not reach it there.
    """
    _sessions.add(process)
    try:
        yield
    finally:
        _sessions.discard(process)


def stop_session(process: subprocess.Popen[str]) -> None:
    """Kill the session that *process* leads, also without a ``ps`` program."""
    stop_descendants(process.pid)
    if sys.platform == "win32":
        process.kill()
    elif process.poll() is None:
        with contextlib.suppress(ProcessLookupError):
            os.killpg(process.pid, signal.SIGKILL)


def stop_sessions() -> None:
    """Kill each session that :func:`tracked_session` knows."""
    for process in tuple(_sessions):
        stop_session(process)


def stop_descendants(pid: int) -> None:
    """Kill every process below *pid*, such as the helpers of a hung ``git fetch``.

    Most share the process group of *pid*, so there is no group to signal without it.
    Without a ``ps`` program, as in small container images, they end on their own.
    """
    try:
        listing = subprocess.run(
            ["ps", "-A", "-o", "pid=", "-o", "ppid="],
            capture_output=True,
            text=True,
            check=False,
        ).stdout
    except OSError:
        return
    children: dict[int, list[int]] = {}
    for line in listing.splitlines():
        child, parent = map(int, line.split())
        children.setdefault(parent, []).append(child)
    found = list(children.get(pid, []))
    for child in found:
        found.extend(children.get(child, []))
    for child in found:
        with contextlib.suppress(ProcessLookupError, PermissionError):
            os.kill(child, signal.SIGKILL)


def _exchange(
    request: dict[str, t.Any],
    *,
    timeout: float,
    progress_callback: collections.abc.Callable[[str, dt.datetime], None],
    is_human: bool,
    cancelled: collections.abc.Callable[[], bool] | None = None,
    cloning: bool = False,
) -> _Exchange:
    payload = memoryview(json.dumps(request, default=_json_default).encode())
    read_fd, write_fd = os.pipe()
    # Nothing is written here: it closes with this process, however that ends.
    lifeline_read_fd, lifeline_write_fd = os.pipe()
    control = bytearray()
    captured: list[str] = []
    terminal: dict[str, t.Any] | None = None
    timed_out = False
    stopped = False
    interrupted = False
    protocol_error: str | None = None
    deadline = time.monotonic() + timeout
    try:
        process = subprocess.Popen(
            _worker_command(write_fd, lifeline_read_fd),
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            start_new_session=True,
            pass_fds=(write_fd, lifeline_read_fd),
        )
    except BaseException:
        os.close(read_fd)
        os.close(lifeline_write_fd)
        raise
    finally:
        os.close(write_fd)
        os.close(lifeline_read_fd)
    assert process.stdin is not None
    assert process.stdout is not None
    assert process.stderr is not None
    decoders = {
        "stdout": codecs.getincrementaldecoder("utf-8")("replace"),
        "stderr": codecs.getincrementaldecoder("utf-8")("replace"),
    }

    def accept(frame: dict[str, t.Any]) -> None:
        nonlocal terminal
        event = frame["event"]
        if event == "progress":
            if not timed_out:
                progress_callback(
                    frame["text"], dt.datetime.fromisoformat(frame["time"])
                )
        elif event == "log":
            record = logging.makeLogRecord(frame["record"])
            logger: logging.Logger | None = logging.getLogger(record.name)
            assert logger is not None
            if is_human and logger.isEnabledFor(record.levelno):
                logger.handle(record)
            elif not is_human:
                if record.levelno >= logging.WARNING:
                    captured.append(record.getMessage() + "\n")
                while logger is not None:
                    for handler in logger.handlers:
                        if (
                            isinstance(handler, logging.FileHandler)
                            and record.levelno >= handler.level
                        ):
                            handler.handle(record)
                    logger = logger.parent if logger.propagate else None
        elif event in {"result", "interrupted"}:
            if terminal is not None:
                message = "sync worker sent more than one terminal result"
                raise ValueError(message)
            terminal = frame
        else:
            message = f"unknown sync worker event: {event}"
            raise ValueError(message)

    try:
        with selectors.DefaultSelector() as selector:
            for stream, name in (
                (read_fd, "control"),
                (process.stdout, "stdout"),
                (process.stderr, "stderr"),
                (process.stdin, "request"),
            ):
                descriptor = stream if isinstance(stream, int) else stream.fileno()
                os.set_blocking(descriptor, False)
                selector.register(
                    stream,
                    selectors.EVENT_WRITE
                    if name == "request"
                    else selectors.EVENT_READ,
                    name,
                )
            while selector.get_map():
                if cancelled is not None and cancelled():
                    interrupted = True
                    break
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    if stopped:
                        message = (
                            "sync descendants retained output pipes after termination"
                        )
                        raise RuntimeError(message)
                    timed_out = True
                    _stop_process(process)
                    stopped = True
                    deadline = time.monotonic() + 0.2
                    remaining = 0.2
                wait_time = min(remaining, 0.05) if cancelled is not None else remaining
                for key, _ in selector.select(wait_time):
                    name = key.data
                    if name == "request":
                        try:
                            count = os.write(key.fd, payload)
                        except BrokenPipeError:
                            payload = memoryview(b"")
                        else:
                            payload = payload[count:]
                        if not payload:
                            selector.unregister(key.fileobj)
                            process.stdin.close()
                        continue
                    chunk = os.read(key.fd, 65536)
                    if not chunk:
                        selector.unregister(key.fileobj)
                    elif cloning and not stopped:
                        # How long a clone takes depends on the size of the
                        # repository; it hangs if it stops reporting progress.
                        deadline = time.monotonic() + timeout
                    if name == "control":
                        control.extend(chunk)
                        while b"\n" in control:
                            line, _, rest = control.partition(b"\n")
                            control[:] = rest
                            try:
                                accept(json.loads(line))
                            except (ValueError, TypeError, KeyError) as error:
                                protocol_error = str(error)
                        if not chunk and control:
                            protocol_error = (
                                "sync worker ended with an incomplete result frame"
                            )
                        if protocol_error and not stopped:
                            _stop_process(process)
                            stopped = True
                            deadline = time.monotonic() + 0.2
                    else:
                        output = decoders[name].decode(chunk, final=not chunk)
                        if output:
                            captured.append(output)
                            if is_human:
                                progress_callback(output, dt.datetime.now(dt.UTC))
            if not stopped and not interrupted:
                try:
                    process.wait(timeout=max(0, deadline - time.monotonic()))
                except subprocess.TimeoutExpired:
                    timed_out = True
    except KeyboardInterrupt:
        interrupted = True
    finally:
        try:
            if not stopped:
                _stop_process(process)
        finally:
            os.close(read_fd)
            os.close(lifeline_write_fd)
            with contextlib.suppress(BrokenPipeError, OSError):
                process.stdin.close()
            with contextlib.suppress(BrokenPipeError, OSError):
                process.stdout.close()
            with contextlib.suppress(BrokenPipeError, OSError):
                process.stderr.close()
    return _Exchange(
        terminal,
        "".join(captured),
        timed_out,
        process.returncode,
        interrupted,
        protocol_error,
    )


def _is_checkout(path: pathlib.Path) -> bool:
    """Return whether *path* is a checkout, as far as the current user may see.

    Examples
    --------
    >>> _is_checkout(tmp_path)
    False
    >>> (tmp_path / ".hg").mkdir()
    >>> _is_checkout(tmp_path)
    True
    """
    try:
        return any((path / name).exists() for name in (".git", ".hg", ".svn"))
    except OSError:
        return False


def run_sync_process(
    repo: collections.abc.Mapping[str, t.Any],
    *,
    progress_callback: collections.abc.Callable[[str, dt.datetime], None],
    timeout: float,
    is_human: bool,
    yes: bool = False,
    worktree: collections.abc.Mapping[str, t.Any] | None = None,
    cancel_event: CancelFlag | None = None,
) -> SyncOutcome:
    """Run one owned mutation process; inspect retained records after a timeout.

    Parameters
    ----------
    repo : ConfigDict | Mapping
        Normalized repository entry to synchronize.
    progress_callback : collections.abc.Callable[[str, datetime.datetime], None]
        Callback receiving streamed subprocess output chunks.
    timeout : float
        Wall-clock deadline in seconds for this process group. For a first clone, it
        starts again with each output.
    is_human : bool
        Whether human-facing log and progress routing is active.
    yes : bool
        Whether configured ``dirty: discard`` policies are authorized.
    worktree : WorktreeConfigDict | Mapping | None
        Optional single linked worktree entry when running a worktree sync.
    cancel_event : CancelFlag | None
        Optional cooperative cancellation flag polled every 50 ms on ``SIGINT``.
        Set twice, it also stops the inspection of retained records.

    Returns
    -------
    SyncOutcome
        Structured status, result, duration, and retained recovery records.

    Raises
    ------
    SyncInterrupted
        Raised when the worker is interrupted by ``SIGINT`` or ``cancel_event``.
    RuntimeError
        Raised on non-POSIX platforms or wedged descendant pipes.
    """
    if os.name != "posix":
        message = "bounded CLI sync requires POSIX process-group ownership"
        raise RuntimeError(message)
    started = time.monotonic()
    exchange = _exchange(
        {
            "repo": dict(repo),
            "yes": yes,
            "operation": "worktree" if worktree is not None else "sync",
            "worktree": dict(worktree) if worktree is not None else None,
        },
        timeout=timeout,
        progress_callback=progress_callback,
        is_human=is_human,
        cancelled=cancel_event.is_set if cancel_event is not None else None,
        cloning=worktree is None
        and not _is_checkout(pathlib.Path(str(repo.get("path", "")))),
    )
    terminal = exchange.terminal or {}
    interrupted = exchange.interrupted or terminal.get("event") == "interrupted"
    diagnostics = []
    result = None
    if terminal.get("result") is not None:
        try:
            result = _result_from_data(terminal["result"])
        except (TypeError, ValueError, KeyError) as error:
            diagnostics.append(f"invalid sync result: {error}")
    if exchange.protocol_error:
        diagnostics.append(exchange.protocol_error)
    if exchange.returncode != 0:
        diagnostics.append(f"sync worker exited with status {exchange.returncode}")
    if terminal.get("error"):
        diagnostics.append(str(terminal["error"]))
    if result is None and not terminal.get("error"):
        diagnostics.append("sync worker did not report a complete result")
    successful = (
        not interrupted
        and not exchange.timed_out
        and not diagnostics
        and terminal.get("ok") is True
        and result is not None
        and result.ok
    )
    retained: tuple[SyncResult, ...] = ()
    if (
        interrupted
        or exchange.timed_out
        or result is None
        or exchange.protocol_error
        or exchange.returncode != 0
    ):
        if result is None:
            result = SyncResult(update_state="unknown", preservation_state="unknown")
        for message in diagnostics:
            result.add_error("worker", message)
        if interrupted or exchange.timed_out:
            result.add_error(
                "interrupt" if interrupted else "timeout", "sync worker stopped"
            )
        inspection = _exchange(
            {"repo": dict(repo), "operation": "inspect"},
            timeout=_INSPECTION_TIMEOUT_SECONDS,
            progress_callback=lambda *args: None,
            is_human=False,
            cancelled=cancel_event.is_urgent if cancel_event is not None else None,
        )
        report = inspection.terminal or {}
        interrupted = (
            interrupted
            or inspection.interrupted
            or report.get("event") == "interrupted"
        )
        if (
            inspection.timed_out
            or inspection.interrupted
            or inspection.returncode != 0
            or inspection.protocol_error
        ):
            result.add_error(
                "recovery-inspection", "retained recovery inspection did not complete"
            )
        elif report.get("error"):
            result.add_error("recovery-inspection", report["error"])
        elif report.get("ok") is not True:
            result.add_error(
                "recovery-inspection", "inspection returned no complete result"
            )
        else:
            try:
                retained = tuple(
                    _result_from_data(item) for item in report["recoveries"]
                )
            except (TypeError, ValueError, KeyError) as error:
                result.add_error("recovery-inspection", str(error))
    status: t.Literal["synced", "failed", "timed_out"] = (
        "timed_out" if exchange.timed_out else "synced" if successful else "failed"
    )
    outcome = SyncOutcome(
        status=status,
        captured_output=exchange.output if not is_human else None,
        error=RuntimeError("; ".join(diagnostics) or "sync worker failed")
        if status == "failed"
        else None,
        duration=time.monotonic() - started,
        result=result,
        retained_recoveries=retained,
        worktree=terminal.get("worktree"),
        left_commits=tuple(
            (commit, subject) for commit, subject in terminal.get("left_commits", ())
        ),
        drift=terminal.get("drift"),
        changes=tuple(terminal.get("changes", ())),
        before=_position_from_data(terminal.get("before")),
        after=_position_from_data(terminal.get("after")),
    )
    if interrupted:
        raise SyncInterrupted(outcome)
    return outcome


def _stop_with_parent(lifeline_fd: int) -> None:
    """Wait until vcspull is gone, then stop this worker and what it started.

    A signal or a closed terminal ends vcspull without its clean-up. The worker
    has its own session, so without this it would go on past its deadline and hold
    the repository's lock.
    """
    os.read(lifeline_fd, 1)
    os.killpg(0, signal.SIGTERM)


def _main() -> None:
    descriptor, lifeline = int(sys.argv[1]), int(sys.argv[2])
    os.set_inheritable(descriptor, False)
    os.set_inheritable(lifeline, False)
    threading.Thread(target=_stop_with_parent, args=(lifeline,), daemon=True).start()
    with os.fdopen(descriptor, "w", encoding="utf-8") as protocol:

        def send(data: dict[str, t.Any]) -> None:
            protocol.write(json.dumps(data) + "\n")
            protocol.flush()

        class LogHandler(logging.Handler):
            def emit(self, record: logging.LogRecord) -> None:
                data = {
                    key: value
                    for key, value in record.__dict__.items()
                    if value is None or isinstance(value, (str, int, float, bool))
                }
                if record.exc_info:
                    data["exc_text"] = logging.Formatter().formatException(
                        record.exc_info
                    )
                data.update(msg=record.getMessage(), args=None, exc_info=None)
                send({"event": "log", "record": data})

        for name in ("libvcs", "vcspull"):
            logger = logging.getLogger(name)
            logger.handlers[:] = [LogHandler()]
            logger.setLevel(logging.DEBUG)
            logger.propagate = False
        request = json.load(sys.stdin)
        sync_failure_type: type[SyncFailedError] | None = None
        try:
            if request["operation"] == "worktree":
                from vcspull._internal.worktree_sync import (
                    WorktreeAction,
                    sync_worktree,
                    worktree_entry_data,
                )

                settings = request["worktree"]
                entry = sync_worktree(
                    pathlib.Path(settings["repo_path"]),
                    settings["config"],
                    pathlib.Path(settings["workspace_root"]),
                    allow_discard=request["yes"],
                    repo_config=settings["repo_config"],
                )
                worktree_result = (
                    entry.result if entry.result is not None else SyncResult()
                )
                if (
                    entry.action in (WorktreeAction.ERROR, WorktreeAction.BLOCKED)
                    and worktree_result.ok
                ):
                    worktree_result.add_error(
                        "worktree", entry.error or entry.detail or "worktree failed"
                    )
                send(
                    {
                        "event": "result",
                        "ok": worktree_result.ok,
                        "error": entry.error,
                        "result": _result_data(worktree_result),
                        "worktree": worktree_entry_data(entry),
                    }
                )
                return
            if request["operation"] == "inspect":
                from vcspull._internal.sync import create_sync_project
                from vcspull.validator import match_vcs_url

                repo = request["repo"]
                vcs = repo.get("vcs")
                if vcs is None:
                    matches = match_vcs_url(repo.get("url", repo.get("pip_url", "")))
                    vcs = matches[0] if len(matches) == 1 else None
                checkout = pathlib.Path(repo["path"])
                if vcs is None or (
                    vcs in {"git", "hg"} and not (checkout / f".{vcs}").exists()
                ):
                    # These keep changes in the checkout, which is not there yet.
                    recoveries: tuple[SyncResult, ...] = ()
                else:
                    recoveries = create_sync_project(repo, vcs=vcs).list_recoveries()
                send(
                    {
                        "event": "result",
                        "ok": True,
                        "recoveries": [_result_data(item) for item in recoveries],
                    }
                )
                return

            from vcspull._internal.worktree_sync import unreferenced_commits
            from vcspull.cli.status import check_repo_status, describe_position
            from vcspull.cli.sync import SyncFailedError, update_repo

            sync_failure_type = SyncFailedError
            execution = update_repo(
                request["repo"],
                progress_callback=lambda output, timestamp: send(
                    {
                        "event": "progress",
                        "text": mask_passwords(output),
                        "time": timestamp.isoformat(),
                    }
                ),
                yes=request["yes"],
            )
            before = execution.before
            checkout = pathlib.Path(request["repo"]["path"])
            policy = (request["repo"].get("working_copy") or {}).get("sync", {})
            status = (
                check_repo_status(request["repo"])
                if policy.get("drift") == "warn"
                else None
            )
            send(
                {
                    "event": "result",
                    "ok": True,
                    "result": _result_data(execution.result),
                    "changes": execution.changes,
                    "left_commits": unreferenced_commits(checkout, before.revision)
                    if before and not before.follows and (checkout / ".git").exists()
                    else [],
                    "drift": describe_position(status)
                    if status and status["drifted"]
                    else None,
                    "before": _position_data(execution.before),
                    "after": _position_data(execution.after),
                }
            )
        except KeyboardInterrupt:
            send({"event": "interrupted"})
        except BaseException as error:
            logging.getLogger("vcspull").debug("sync failed", exc_info=True)
            result = (
                error.result
                if sync_failure_type is not None
                and isinstance(error, sync_failure_type)
                else None
            )
            send(
                {
                    "event": "result",
                    "ok": False,
                    "error": str(error),
                    "result": _result_data(result) if result is not None else None,
                }
            )


if __name__ == "__main__":
    _main()
