"""Subprocess-based tests asserting real ``WIFSIGNALED(SIGINT)`` termination."""

from __future__ import annotations

import contextlib
import importlib.util
import json
import os
import pathlib
import selectors
import shlex
import signal
import socket
import subprocess
import sys
import time
import typing as t

import pytest

from vcspull._internal.sync_process import CancelFlag, defer_sigint

if t.TYPE_CHECKING:
    from libvcs.sync.git import GitSync

    from vcspull.types import RepoEntryDict


_HOOK_CONNECT_TIMEOUT_SECONDS = 20.0
_HOOK_CHANNEL_TIMEOUT_SECONDS = 5.0
_CLI_EXIT_TIMEOUT_SECONDS = 15.0


def _accept_hook_connection(
    server: socket.socket,
    process: subprocess.Popen[bytes],
    *,
    timeout: float = _HOOK_CONNECT_TIMEOUT_SECONDS,
) -> socket.socket:
    """Accept the hook connection, failing immediately if the CLI exits early."""
    deadline = time.monotonic() + timeout
    with selectors.DefaultSelector() as selector:
        selector.register(server, selectors.EVENT_READ)
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                msg = f"timed out after {timeout:.1f}s waiting for post-checkout hook"
                raise TimeoutError(msg)
            if selector.select(min(remaining, 0.05)):
                connection, _ = server.accept()
                connection.settimeout(_HOOK_CHANNEL_TIMEOUT_SECONDS)
                return connection
            if process.poll() is not None:
                if selector.select(0):
                    connection, _ = server.accept()
                    connection.settimeout(_HOOK_CHANNEL_TIMEOUT_SECONDS)
                    return connection
                output, error = process.communicate(timeout=1)
                pytest.fail(
                    "CLI exited before post-checkout hook connected "
                    f"(returncode={process.returncode}, "
                    f"stdout={output!r}, stderr={error!r})"
                )


@pytest.mark.skipif(os.name != "posix", reason="POSIX process-group supervision")
@pytest.mark.parametrize("mode", ["main", "parallel_main", "included", "worktree"])
def test_sync_interrupt_stops_worker(
    git_repo: GitSync, tmp_path: pathlib.Path, mode: str
) -> None:
    """SIGINT stops an active native checkout and reports retained changes."""
    git_repo.run(["tag", "before-update"])
    git_repo.run(["commit", "--allow-empty", "-m", "advance"])
    from libvcs import GitSync

    checkout = git_repo
    entry: RepoEntryDict = {
        "repo": f"git+{git_repo.url}",
        "working_copy": {
            "tag": "before-update",
            "sync": {"dirty": "preserve"},
        },
    }
    arguments = ["sync", "--all", "--no-log-file", "--timeout", "30"]
    workspace_entries: dict[str, RepoEntryDict] = {git_repo.path.name: entry}
    if mode == "parallel_main":
        sibling_path = git_repo.path.parent / "sibling_repo"
        subprocess.run(
            ["git", "clone", str(git_repo.url), str(sibling_path)],
            check=True,
            capture_output=True,
        )
        workspace_entries["sibling_repo"] = {
            "repo": f"git+{git_repo.url}",
        }
        arguments.extend(["--jobs", "2"])
    elif mode != "main":
        path = tmp_path / "linked"
        git_repo.run(["worktree", "add", "--detach", str(path), "HEAD"])
        checkout = GitSync(url=git_repo.url, path=path)
        entry["working_copy"] = {
            "commit": git_repo.get_revision(),
            "sync": {"drift": "keep"},
        }
        entry["worktrees"] = [
            {"dir": str(path), "tag": "before-update", "sync": {"dirty": "preserve"}}
        ]
        if mode == "included":
            arguments.append("--include-worktrees")
        else:
            arguments = ["worktree", "sync", "--timeout", "30"]
    (checkout.path / "local.txt").write_text("retain this\n")
    address = str(tmp_path / "s")
    helper = tmp_path / "hook.py"
    helper.write_text(
        "import json, os, socket\n"
        "channel = socket.socket(socket.AF_UNIX)\n"
        f"channel.connect({address!r})\n"
        "channel.sendall(json.dumps({'group': os.getpgrp()}).encode() + b'\\n')\n"
        "channel.recv(1)\n"
    )
    hook = git_repo.path / ".git" / "hooks" / "post-checkout"
    hook.write_text(
        f"#!/bin/sh\nexec {shlex.quote(sys.executable)} -S {shlex.quote(str(helper))}\n"
    )
    hook.chmod(0o700)
    config = tmp_path / "repos.json"
    config.write_text(json.dumps({str(git_repo.path.parent): workspace_entries}))
    spec = importlib.util.find_spec("vcspull")
    assert spec is not None
    assert spec.origin is not None
    group = None
    with socket.socket(socket.AF_UNIX) as server:
        server.bind(address)
        server.listen()
        process = subprocess.Popen(
            [
                sys.executable,
                "-c",
                "from vcspull.cli import cli; cli()",
                *arguments,
                "--file",
                str(config),
                "--ndjson",
            ],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            env={
                **os.environ,
                "PYTHONPATH": str(pathlib.Path(spec.origin).parent.parent),
            },
            start_new_session=True,
        )
        try:
            connection = _accept_hook_connection(server, process)
            with connection, connection.makefile("rb") as stream:
                group = json.loads(stream.readline())["group"]
                assert group != process.pid
                process.send_signal(signal.SIGINT)
                output, error = process.communicate(timeout=_CLI_EXIT_TIMEOUT_SECONDS)
                assert process.returncode == -signal.SIGINT, (output, error)
                if mode == "worktree":
                    assert b"Interrupted by user." in error
                assert connection.recv(1) == b""
            events = [json.loads(line) for line in output.splitlines()]
            target_reason = "sync" if mode in {"main", "parallel_main"} else "worktree"
            event = next(
                item
                for item in events
                if item.get("reason") == target_reason
                and (
                    target_reason == "worktree"
                    or item.get("name") == git_repo.path.name
                )
            )
            assert event["status"] == "interrupted"
            assert event["update_state"] == "unknown"
            if mode not in {"main", "parallel_main"}:
                assert event["exists"] is None
                assert event["is_dirty"] is None
            retained = event["retained_recoveries"]
            assert len(retained) == 1
            discovered = checkout.list_recoveries()
            assert discovered[0].recovery is not None
            assert retained[0]["recovery"]["id"] == discovered[0].recovery.id
        finally:
            if group is not None:
                with contextlib.suppress(ProcessLookupError):
                    os.killpg(group, signal.SIGKILL)
            if process.poll() is None:
                process.kill()
            process.communicate(timeout=1)


# Run the CLI and send it SIGINT when a chosen call returns. That is when CPython
# runs signal handlers, so an exception from the handler discards the result.
_INTERRUPTING_CLI = """
import queue, signal, subprocess, sys, threading, types
from vcspull._internal import sync_process
from vcspull.cli import cli

moment = sys.argv.pop(1)
sync = sys.modules["vcspull.cli.sync"]
calls = 0


def interrupt(function, call=1, signals=1):
    def wrapper(*args, **kwargs):
        global calls
        result = function(*args, **kwargs)
        if threading.current_thread() is threading.main_thread():
            calls += 1
            if calls == call:
                for _ in range(signals):
                    signal.raise_signal(signal.SIGINT)
        return result

    return wrapper


class Queue:
    def __init__(self):
        real = queue.SimpleQueue()
        self.put = real.put
        self.get = interrupt(real.get, signals=2)


if moment == "second Ctrl-C as a result arrives":
    sync.queue = types.SimpleNamespace(SimpleQueue=Queue, Empty=queue.Empty)
elif moment == "result is being reported":
    sync._make_sync_event = interrupt(sync._make_sync_event)
elif moment == "second worker is starting":
    names = {**vars(subprocess), "Popen": interrupt(subprocess.Popen, call=2)}
    sync_process.subprocess = types.SimpleNamespace(**names)
signal.signal(signal.SIGINT, signal.default_int_handler)
cli()
"""


def _run_interrupted(moment: str, *arguments: str) -> list[dict[str, t.Any]]:
    """Return the events of a run that SIGINT ended at ``moment``."""
    process = subprocess.Popen(
        [sys.executable, "-c", _INTERRUPTING_CLI, moment, *arguments, "--ndjson"],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        start_new_session=True,
    )
    try:
        output, error = process.communicate(timeout=_CLI_EXIT_TIMEOUT_SECONDS)
    finally:
        if process.poll() is None:
            process.kill()
            process.communicate(timeout=1)
    assert process.returncode == -signal.SIGINT, (output, error)
    return [json.loads(line) for line in output.splitlines()]


class InterruptedSyncFixture(t.NamedTuple):
    """A moment at which Ctrl-C used to lose a repository."""

    test_id: str
    moment: str
    jobs: int


INTERRUPTED_SYNC_FIXTURES: list[InterruptedSyncFixture] = [
    InterruptedSyncFixture("handover", "second Ctrl-C as a result arrives", 2),
    InterruptedSyncFixture("report", "result is being reported", 2),
    InterruptedSyncFixture("start", "second worker is starting", 1),
]


@pytest.mark.skipif(os.name != "posix", reason="POSIX process-group supervision")
@pytest.mark.parametrize(
    list(InterruptedSyncFixture._fields),
    INTERRUPTED_SYNC_FIXTURES,
    ids=[fixture.test_id for fixture in INTERRUPTED_SYNC_FIXTURES],
)
def test_interrupted_sync_reports_every_repository(
    git_repo: GitSync,
    tmp_path: pathlib.Path,
    test_id: str,
    moment: str,
    jobs: int,
) -> None:
    """Ctrl-C ends a sync, and every repository it started is in the output."""
    sibling_path = git_repo.path.parent / "sibling_repo"
    subprocess.run(
        ["git", "clone", str(git_repo.url), str(sibling_path)],
        check=True,
        capture_output=True,
    )
    entries = {
        name: {"repo": f"git+{git_repo.url}"}
        for name in (git_repo.path.name, sibling_path.name)
    }
    config = tmp_path / "repos.json"
    config.write_text(json.dumps({str(git_repo.path.parent): entries}))

    events = _run_interrupted(
        moment,
        "sync",
        "--all",
        "--no-log-file",
        "--jobs",
        str(jobs),
        "--file",
        str(config),
    )

    reported = [event["name"] for event in events if event["reason"] == "sync"]
    assert sorted(reported) == sorted(entries)
    summaries = [event for event in events if event["reason"] == "summary"]
    assert [summary["total"] for summary in summaries] == [len(entries)]


@pytest.mark.skipif(os.name != "posix", reason="POSIX process-group supervision")
def test_interrupted_worktree_sync_reports_finished_worktrees(
    git_repo: GitSync, tmp_path: pathlib.Path
) -> None:
    """Ctrl-C between two worktrees does not drop the first from the output."""
    git_repo.run(["tag", "v1"])
    worktrees = [{"dir": str(tmp_path / name), "tag": "v1"} for name in ("one", "two")]
    entry = {"repo": f"git+{git_repo.url}", "worktrees": worktrees}
    config = tmp_path / "repos.json"
    config.write_text(
        json.dumps({str(git_repo.path.parent): {git_repo.path.name: entry}})
    )

    events = _run_interrupted(
        "second worker is starting", "worktree", "sync", "--file", str(config)
    )

    assert [pathlib.Path(event["worktree_path"]).name for event in events] == [
        "one",
        "two",
    ]
    assert (tmp_path / "one").is_dir()


def _sync_with_slow_hook(
    git_repo: GitSync, tmp_path: pathlib.Path, *arguments: str
) -> subprocess.Popen[bytes]:
    """Start a sync whose checkout hook records its process and then waits."""
    git_repo.run(["tag", "v1"])
    git_repo.run(["commit", "--allow-empty", "-m", "advance"])
    hook = git_repo.path / ".git" / "hooks" / "post-checkout"
    hook.write_text(f"#!/bin/sh\necho $$ > {tmp_path / 'hook'}\nexec sleep 60\n")
    hook.chmod(0o700)
    entry = {"repo": f"git+{git_repo.url}", "working_copy": {"tag": "v1"}}
    config = tmp_path / "repos.json"
    config.write_text(
        json.dumps({str(git_repo.path.parent): {git_repo.path.name: entry}})
    )
    process = subprocess.Popen(
        [
            *(sys.executable, "-c", "from vcspull.cli import cli; cli()"),
            *("sync", "--all", "--no-log-file", "--timeout", "30"),
            *("--file", str(config), *arguments),
        ],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        start_new_session=True,
    )
    _wait_until(lambda: (tmp_path / "hook").exists() and _hook_pid(tmp_path) > 0)
    return process


def _hook_pid(tmp_path: pathlib.Path) -> int:
    """Return the process that the slow hook recorded, or 0 before it did."""
    return int((tmp_path / "hook").read_text().strip() or 0)


def _is_running(pid: int) -> bool:
    """Return whether a process exists."""
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    return True


def _wait_until(condition: t.Callable[[], bool]) -> None:
    """Wait for a condition, and fail if it does not come true in time."""
    deadline = time.monotonic() + _CLI_EXIT_TIMEOUT_SECONDS
    while not condition():
        assert time.monotonic() < deadline
        time.sleep(0.02)


@pytest.mark.skipif(os.name != "posix", reason="POSIX process-group supervision")
@pytest.mark.parametrize(
    "signum",
    [signal.SIGTERM, signal.SIGHUP, signal.SIGKILL],
    ids=lambda value: value.name,
)
def test_worker_stops_when_vcspull_is_killed(
    git_repo: GitSync, tmp_path: pathlib.Path, signum: signal.Signals
) -> None:
    """A kill or a closed terminal leaves no sync running in the background."""
    process = _sync_with_slow_hook(git_repo, tmp_path)
    hook = _hook_pid(tmp_path)
    try:
        process.send_signal(signum)
        process.communicate(timeout=_CLI_EXIT_TIMEOUT_SECONDS)
        assert process.returncode == -signum
        _wait_until(lambda: not _is_running(hook))
    finally:
        if _is_running(hook):
            os.killpg(os.getpgid(hook), signal.SIGKILL)

    (git_repo.path / ".git" / "hooks" / "post-checkout").unlink()
    again = subprocess.run(
        [
            *(sys.executable, "-c", "from vcspull.cli import cli; cli()"),
            *("sync", "--all", "--no-log-file", "--exit-on-error"),
            *("--file", str(tmp_path / "repos.json")),
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert again.returncode == 0, again.stdout + again.stderr


@pytest.mark.skipif(os.name != "posix", reason="POSIX process-group supervision")
@pytest.mark.parametrize(
    ("jobs", "stop"),
    [("1", "SIGINT"), ("2", "SIGINT"), ("1", "SIGTERM"), ("2", "SIGHUP")],
)
def test_interrupted_sync_names_the_repository(
    git_repo: GitSync, tmp_path: pathlib.Path, jobs: str, stop: str
) -> None:
    """The text output says which repository a signal stopped, and counts it."""
    process = _sync_with_slow_hook(git_repo, tmp_path, "--jobs", jobs)
    process.send_signal(signal.Signals[stop])
    output, error = process.communicate(timeout=_CLI_EXIT_TIMEOUT_SECONDS)

    assert process.returncode == -signal.Signals[stop], (output, error)
    lines = output.decode().splitlines()
    name = git_repo.path.name
    assert [line for line in lines if line.startswith(f"- Interrupted {name} → ")]
    assert "Summary: 1 repos, 0 synced, 0 failed, 1 interrupted" in lines


@pytest.mark.skipif(os.name != "posix", reason="POSIX process-group supervision")
def test_kill_stops_a_background_job(git_repo: GitSync, tmp_path: pathlib.Path) -> None:
    """A shell script starts ``vcspull … &`` with SIGINT ignored."""
    previous = signal.signal(signal.SIGINT, signal.SIG_IGN)
    try:
        process = _sync_with_slow_hook(git_repo, tmp_path)
    finally:
        signal.signal(signal.SIGINT, previous)
    try:
        process.terminate()
        output, _error = process.communicate(timeout=_CLI_EXIT_TIMEOUT_SECONDS)
    finally:
        process.kill()

    assert process.returncode == -signal.SIGTERM
    assert b"Summary: 1 repos, 0 synced, 0 failed, 1 interrupted" in output
    _wait_until(lambda: not _is_running(_hook_pid(tmp_path)))


@pytest.mark.skipif(os.name != "posix", reason="POSIX process-group supervision")
@pytest.mark.parametrize("stop", [signal.SIGTERM, signal.SIGINT, signal.SIGQUIT])
def test_stopped_plan_leaves_no_fetch_running(
    git_repo: GitSync, tmp_path: pathlib.Path, stop: signal.Signals
) -> None:
    """Such a fetch changed the repository after vcspull had ended."""
    server = tmp_path / "server"
    server.write_text(f"#!/bin/sh\necho $$ > {tmp_path / 'hook'}\nexec sleep 60\n")
    server.chmod(0o700)
    git_repo.run(
        ["config", "--file", ".git/config", "remote.origin.uploadpack", str(server)]
    )
    config = tmp_path / "repos.json"
    config.write_text(
        json.dumps(
            {str(git_repo.path.parent): {git_repo.path.name: f"git+{git_repo.url}"}}
        )
    )
    process = subprocess.Popen(
        [
            *(sys.executable, "-c", "from vcspull.cli import cli; cli()"),
            *("sync", "--all", "--dry-run", "--fetch", "--timeout", "30"),
            *("--file", str(config)),
        ],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    _wait_until(lambda: (tmp_path / "hook").exists() and _hook_pid(tmp_path) > 0)
    fetch = _hook_pid(tmp_path)
    try:
        process.send_signal(stop)
        process.communicate(timeout=_CLI_EXIT_TIMEOUT_SECONDS)
        assert process.returncode == -stop
        _wait_until(lambda: not _is_running(fetch))
    finally:
        if _is_running(fetch):
            os.kill(fetch, signal.SIGKILL)


@pytest.mark.skipif(os.name != "posix", reason="POSIX signal exit status")
@pytest.mark.parametrize(
    ("command", "stop"),
    [
        ("status", "SIGINT"),
        ("list", "SIGINT"),
        ("search flask", "SIGINT"),
        ("status", "SIGTERM"),
        ("status", "SIGHUP"),
    ],
)
def test_interrupted_command_says_so(command: str, stop: str) -> None:
    """Each signal ends any command with one line, and the caller sees which."""
    name = command.split()[0]
    function = "search_repos" if name == "search" else f"{name}_repos"
    result = subprocess.run(
        [
            sys.executable,
            "-c",
            (
                "import signal\nfrom vcspull import cli\n"
                "def interrupted(*args, **kwargs):\n"
                "    print('shown before')\n"
                f"    signal.raise_signal(signal.{stop})\n"
                f"cli.{function} = interrupted\n"
                f"cli.cli({command.split()!r})\n"
            ),
        ],
        capture_output=True,
        text=True,
        timeout=_CLI_EXIT_TIMEOUT_SECONDS,
        check=False,
    )

    assert result.returncode == -signal.Signals[stop]
    assert result.stdout == "shown before\n"
    assert result.stderr == "\nInterrupted by user.\n"


def test_defer_sigint_interrupts_on_second_signal() -> None:
    """The first SIGINT sets the flag, and the second raises at once."""
    previous = signal.signal(signal.SIGINT, signal.default_int_handler)
    cancel_event = CancelFlag()
    try:
        with defer_sigint(cancel_event):
            signal.raise_signal(signal.SIGINT)
            assert cancel_event.is_set()
            with pytest.raises(KeyboardInterrupt):
                signal.raise_signal(signal.SIGINT)
        assert signal.getsignal(signal.SIGINT) is signal.default_int_handler
    finally:
        signal.signal(signal.SIGINT, previous)


def test_defer_sigint_keeps_other_handlers() -> None:
    """A handler that a caller installed stays in place."""
    previous = signal.signal(signal.SIGINT, signal.SIG_IGN)
    try:
        with defer_sigint(CancelFlag()):
            assert signal.getsignal(signal.SIGINT) is signal.SIG_IGN
    finally:
        signal.signal(signal.SIGINT, previous)


@pytest.mark.skipif(
    sys.platform == "win32",
    reason="POSIX signal semantics only; Windows uses exit-code 130",
)
def test_exit_on_sigint_produces_wifsignaled_sigint() -> None:
    """The exit helper preserves POSIX signal termination for shell command lists.

    Run it in a child interpreter so the real signal cannot kill pytest.
    """
    # Simulate Ctrl-C in a fresh interpreter, then route it through the
    # real helper. We install ``default_int_handler`` explicitly because
    # pytest's parent may have fiddled with SIGINT -- this child is a
    # fresh Python process, but being explicit removes one variable.
    runner = (
        "import signal\n"
        "signal.signal(signal.SIGINT, signal.default_int_handler)\n"
        "from vcspull.cli.sync import _exit_on_sigint\n"
        "try:\n"
        "    signal.raise_signal(signal.SIGINT)\n"
        "except KeyboardInterrupt:\n"
        "    _exit_on_sigint()\n"
    )

    # Pin the child's import path to wherever the parent loaded vcspull from.
    # The root conftest's autouse ``cwd_default`` chdirs every test into a
    # per-test ``tmp_path``, which the subprocess inherits as its CWD. Build
    # environments that hand vcspull to pytest via a *relative* ``PYTHONPATH``
    # entry (e.g. Arch's ``tmp_install/usr/lib/pythonX.Y/site-packages``)
    # would then resolve that entry against the tmp dir and fail to import
    # vcspull. Prepending the parent's resolved package dir keeps the child
    # importable regardless of the surrounding install style.
    vcspull_spec = importlib.util.find_spec("vcspull")
    assert vcspull_spec is not None
    assert vcspull_spec.origin is not None
    vcspull_parent = str(pathlib.Path(vcspull_spec.origin).resolve().parent.parent)
    env = {
        **os.environ,
        "PYTHONDONTWRITEBYTECODE": "1",
        "PYTHONPATH": os.pathsep.join(
            p for p in (vcspull_parent, os.environ.get("PYTHONPATH", "")) if p
        ),
    }

    proc = subprocess.run(
        [sys.executable, "-c", runner],
        env=env,
        capture_output=True,
        check=False,
        timeout=10,
    )

    assert proc.returncode == -signal.SIGINT, (
        f"expected WIFSIGNALED(SIGINT) (-{int(signal.SIGINT)}), "
        f"got returncode={proc.returncode}; stderr={proc.stderr!r}"
    )
