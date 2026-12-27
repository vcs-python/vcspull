"""Tests for the per-repo sync watchdog and rerun-recipe emitter."""

from __future__ import annotations

import contextlib
import importlib
import json
import os
import pathlib
import signal
import socket
import sys
import textwrap
import threading
import time
import types
import typing as t

import pytest

from vcspull._internal import sync_process
from vcspull.cli import cli
from vcspull.cli._colors import ColorMode, Colors
from vcspull.cli._output import OutputFormatter, OutputMode
from vcspull.cli.sync import (
    _DEFAULT_REPO_TIMEOUT_SECONDS,
    _emit_rerun_recipe,
    _resolve_repo_timeout,
    _sync_repo_with_watchdog,
    _TimedOutRepo,
)

# ``vcspull.cli.__init__`` re-exports the ``sync`` function, which shadows the
# submodule of the same name in normal attribute access. Grab the module
# object directly so monkeypatch.setattr can install stubs on it.
sync_module = importlib.import_module("vcspull.cli.sync")

if t.TYPE_CHECKING:
    import collections.abc
    import datetime as dt
    import queue

    from libvcs.sync.git import GitSync
    from libvcs.sync.svn import SvnSync

    from vcspull.cli.sync import ProgressCallback, _WorkerDone
    from vcspull.types import ConfigDict, WorktreeConfigDict


def _noop_progress(output: str, timestamp: t.Any) -> None:
    """Swallow libvcs progress output in tests."""
    return


def test_resolve_repo_timeout_prefers_cli_flag(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """CLI ``--timeout`` should win over the env var and the default."""
    monkeypatch.setenv("VCSPULL_SYNC_TIMEOUT_SECONDS", "99")

    assert _resolve_repo_timeout(5) == 5


def test_resolve_repo_timeout_falls_back_to_env_var(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Without a CLI flag, ``VCSPULL_SYNC_TIMEOUT_SECONDS`` takes over."""
    monkeypatch.setenv("VCSPULL_SYNC_TIMEOUT_SECONDS", "42")

    assert _resolve_repo_timeout(None) == 42


def test_resolve_repo_timeout_uses_default_when_unset(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The module-level default applies when neither override is present."""
    monkeypatch.delenv("VCSPULL_SYNC_TIMEOUT_SECONDS", raising=False)

    assert _resolve_repo_timeout(None) == _DEFAULT_REPO_TIMEOUT_SECONDS


def test_resolve_repo_timeout_ignores_bogus_env_value(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A non-integer env value is logged and ignored; default applies."""
    monkeypatch.setenv("VCSPULL_SYNC_TIMEOUT_SECONDS", "forever")

    assert _resolve_repo_timeout(None) == _DEFAULT_REPO_TIMEOUT_SECONDS


@pytest.fixture
def worker_command(monkeypatch: pytest.MonkeyPatch) -> t.Any:
    """Inject deterministic fresh-interpreter workers at the launch boundary."""

    def install(body: str) -> None:
        prefix = """import datetime, json, os, pathlib, signal, subprocess, sys
fd = int(sys.argv[1])
os.set_inheritable(fd, False)
protocol = os.fdopen(fd, 'w')
def send(frame):
    protocol.write(json.dumps(frame) + '\\n')
    protocol.flush()
request = json.load(sys.stdin)
if request['operation'] == 'inspect':
    send({'event': 'result', 'ok': True,
          'recoveries': request['repo'].get('retained', [])})
else:
"""
        source = prefix + textwrap.indent(textwrap.dedent(body), "    ")
        monkeypatch.setattr(
            sync_process,
            "_worker_command",
            lambda fd, _: [sys.executable, "-u", "-c", source, str(fd)],
        )

    return install


def test_worker_ignores_modules_in_the_current_folder(
    git_repo: GitSync, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Syncing from inside a project never runs that project's Python files."""
    folder = tmp_path / "project"
    folder.mkdir()
    ran = tmp_path / "ran"
    source = f"open({str(ran)!r}, 'w').close()\n"
    for name in ("json", "types", "logging"):
        (folder / f"{name}.py").write_text(source, encoding="utf-8")
    monkeypatch.chdir(folder)

    outcome = _sync_repo_with_watchdog(
        t.cast(
            "t.Any",
            {"name": "ok", "vcs": "git", "path": git_repo.path, "url": git_repo.url},
        ),
        progress_callback=_noop_progress,
        timeout=30,
        is_human=False,
    )

    assert not ran.exists()
    assert outcome.status == "synced"


@pytest.mark.parametrize("human", [False, True])
def test_watchdog_returns_synced_outcome_on_success(
    git_repo: GitSync, human: bool
) -> None:
    """A native worker returns its result without replacing parent streams."""
    stdout, stderr = sys.stdout, sys.stderr
    outcome = _sync_repo_with_watchdog(
        t.cast(
            "t.Any",
            {"name": "ok", "vcs": "git", "path": git_repo.path, "url": git_repo.url},
        ),
        progress_callback=_noop_progress,
        timeout=5,
        is_human=human,
    )
    assert outcome.status == "synced", (outcome.error, outcome.captured_output)
    assert outcome.result is not None
    assert outcome.result.ok
    assert sys.stdout is stdout
    assert sys.stderr is stderr


def test_watchdog_returns_timed_out_on_slow_update(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    worker_command: t.Any,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Sequential timeouts stop a TERM-resistant descendant and retain stdout."""
    child = """import os, pathlib, signal, socket, sys
signal.signal(signal.SIGTERM, signal.SIG_IGN)
root = pathlib.Path(sys.argv[1])
server = socket.socket(socket.AF_UNIX)
server.bind(str(root / 'late.sock'))
server.listen()
print('ready', flush=True)
connection, _ = server.accept()
(root / 'late-write').write_text('too late')
"""
    worker_command(f"""
root = pathlib.Path(request['repo']['path'])
child = subprocess.Popen(
    [sys.executable, '-u', '-c', {child!r}, str(root)], stdout=subprocess.PIPE
)
assert child.stdout.readline().strip() == b'ready'
send({{'event': 'progress', 'text': 'ready',
      'time': datetime.datetime.now().isoformat()}})
signal.pause()
""")
    offset = 0.0
    clock = time.monotonic
    monkeypatch.setattr(
        sync_process, "time", types.SimpleNamespace(monotonic=lambda: clock() + offset)
    )

    def ready(*args: t.Any) -> None:
        nonlocal offset
        offset += 100

    stdout, stderr = sys.stdout, sys.stderr
    for index in range(2):
        directory = tmp_path / str(index)
        directory.mkdir()
        outcome = _sync_repo_with_watchdog(
            t.cast("t.Any", {"name": "blocked", "path": directory}),
            progress_callback=ready,
            timeout=5,
            is_human=False,
        )
        assert outcome.status == "timed_out"
        assert outcome.result is not None
        assert outcome.result.update_state == "unknown"
        assert sys.stdout is stdout
        assert sys.stderr is stderr
        with socket.socket(socket.AF_UNIX) as probe:
            probe.settimeout(0.2)
            with pytest.raises(ConnectionRefusedError):
                probe.connect(str(directory / "late.sock"))
        assert not (directory / "late-write").exists()
        print(json.dumps({"event": "timeout", "index": index}))
    assert len([json.loads(line) for line in capsys.readouterr().out.splitlines()]) == 2


def test_watchdog_preserves_failed_outcome(tmp_path: pathlib.Path) -> None:
    """Native failure messages and ordered result errors cross the worker boundary."""
    outcome = _sync_repo_with_watchdog(
        t.cast(
            "t.Any",
            {
                "name": "missing",
                "vcs": "git",
                "path": tmp_path / "checkout",
                "url": str(tmp_path / "missing"),
            },
        ),
        progress_callback=_noop_progress,
        timeout=5,
        is_human=False,
    )
    assert outcome.status == "failed"
    assert "does not exist" in str(outcome.error)
    assert outcome.result is not None
    assert not outcome.result.ok
    assert outcome.result.errors[0].step == "obtain"


@pytest.mark.parametrize("failed", [False, True])
def test_watchdog_drains_output_and_retains_split_result(
    worker_command: t.Any, failed: bool, tmp_path: pathlib.Path
) -> None:
    """Pipe-sized output cannot hide a split UTF-8 result or its recovery token."""
    from libvcs import RecoveryToken, SyncConflict, SyncResult

    expected = SyncResult(
        recovery=RecoveryToken("owned-é", "git", str(tmp_path / "retained")),
        update_state="completed",
        preservation_state="restored",
    )
    if failed:
        expected.preservation_state = "conflicted"
        expected.conflicts = (SyncConflict("résumé.txt", "text"),)
        expected.add_error("update", "first error")
        expected.add_error("restore", "second error")
    data = sync_process._result_data(expected)
    worker_command(f"""
data = {data!r}
frame = json.dumps(
    {{'event': 'result', 'ok': {not failed!r},
      'error': {"conflict" if failed else None!r}, 'result': data}},
    ensure_ascii=False,
).encode() + b'\\n'
split = frame.index('é'.encode()) + 1
os.write(fd, frame[:split])
sys.stdout.write('O' * 131072)
sys.stdout.flush()
sys.stderr.write('E' * 131072)
sys.stderr.flush()
os.write(fd, frame[split:])
""")
    outcome = _sync_repo_with_watchdog(
        t.cast("t.Any", {"name": "streamed"}),
        progress_callback=_noop_progress,
        timeout=5,
        is_human=False,
    )
    assert outcome.status == ("failed" if failed else "synced")
    assert outcome.result == expected
    assert outcome.captured_output is not None
    assert outcome.captured_output.count("O") == 131072
    assert outcome.captured_output.count("E") == 131072


@pytest.mark.parametrize("fault", ["exit", "no-result", "partial-timeout"])
def test_watchdog_faults_retain_inspection(
    worker_command: t.Any, fault: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Exit/protocol failures retain complete tokens and still inspect owned records."""
    from libvcs import RecoveryToken, SyncResult

    expected = SyncResult(recovery=RecoveryToken("retained", "svn", "/retained/token"))
    data = sync_process._result_data(expected)
    if fault == "exit":
        body = (
            f"send({{'event': 'result', 'ok': True, 'result': {data!r}}})\nos._exit(17)"
        )
    elif fault == "no-result":
        body = "send({'event': 'result', 'ok': True})"
    else:
        body = """
frame = json.dumps({'event': 'progress', 'text': 'ready',
                   'time': datetime.datetime.now().isoformat()}).encode()
os.write(fd, frame + b'\\n' + b'{"event":')
signal.pause()
"""
    worker_command(body)
    offset = 0.0
    clock = time.monotonic
    monkeypatch.setattr(
        sync_process, "time", types.SimpleNamespace(monotonic=lambda: clock() + offset)
    )

    def ready(*args: t.Any) -> None:
        nonlocal offset
        offset += 100

    outcome = _sync_repo_with_watchdog(
        t.cast("t.Any", {"name": "fault", "retained": [data]}),
        progress_callback=ready,
        timeout=5,
        is_human=False,
    )
    assert outcome.status == ("timed_out" if fault == "partial-timeout" else "failed")
    assert outcome.retained_recoveries == (expected,)
    assert outcome.result is not None
    if fault == "exit":
        assert outcome.result.recovery == expected.recovery
    else:
        assert outcome.result.update_state == "unknown"
    if fault == "partial-timeout":
        assert any("incomplete" in error.message for error in outcome.result.errors)


def test_watchdog_missing_result_stays_unknown(worker_command: t.Any) -> None:
    """Worker death cannot fabricate successful or restored state."""
    worker_command("os._exit(7)")
    outcome = _sync_repo_with_watchdog(
        t.cast("t.Any", {"name": "died"}),
        progress_callback=_noop_progress,
        timeout=5,
        is_human=False,
    )
    assert outcome.status == "failed"
    assert outcome.result is not None
    assert outcome.result.update_state == "unknown"
    assert outcome.result.preservation_state == "unknown"


@pytest.mark.parametrize("worker_event", [False, True])
def test_watchdog_propagates_interrupt_during_inspection(
    monkeypatch: pytest.MonkeyPatch, worker_event: bool
) -> None:
    """Inspection cannot swallow either a parent or worker interrupt."""
    exchanges = iter(
        [
            sync_process._Exchange(None, "", True, -signal.SIGTERM, False, None),
            sync_process._Exchange(
                {"event": "interrupted"} if worker_event else None,
                "",
                False,
                0,
                not worker_event,
                None,
            ),
        ]
    )
    # The native signal test covers termination; isolate the two-exchange decision.
    monkeypatch.setattr(sync_process, "_exchange", lambda *a, **kw: next(exchanges))
    with pytest.raises(sync_process.SyncInterrupted) as caught:
        _sync_repo_with_watchdog(
            t.cast("t.Any", {"name": "interrupted-inspection"}),
            progress_callback=_noop_progress,
            timeout=5,
            is_human=False,
        )
    assert caught.value.outcome.result is not None
    assert caught.value.outcome.result.update_state == "unknown"
    assert any(
        error.step == "recovery-inspection"
        for error in caught.value.outcome.result.errors
    )


def test_worktree_timeout_retains_token_and_stops_same_repository(
    worker_command: t.Any, monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path
) -> None:
    """A stopped worktree retains inspection results and prevents sibling writes."""
    from libvcs import RecoveryToken, SyncResult

    from vcspull._internal.worktree_sync import sync_all_worktrees

    retained = SyncResult(
        recovery=RecoveryToken("worktree-token", "git", str(tmp_path / "retained"))
    )
    worker_command("""
send({'event': 'progress', 'text': 'ready',
      'time': datetime.datetime.now().isoformat()})
signal.pause()
""")
    clock = time.monotonic
    offset = 0.0
    monkeypatch.setattr(
        sync_process, "time", types.SimpleNamespace(monotonic=lambda: clock() + offset)
    )

    def ready(*args: t.Any) -> None:
        nonlocal offset
        offset += 100

    exchange = sync_process._exchange

    def with_ready(request: dict[str, t.Any], **kwargs: t.Any) -> t.Any:
        if request["operation"] == "worktree":
            kwargs["progress_callback"] = ready
        return exchange(request, **kwargs)

    # Advance the deadline only after the fresh worker reports its readiness.
    monkeypatch.setattr(sync_process, "_exchange", with_ready)
    result = sync_all_worktrees(
        tmp_path,
        [{"dir": "one", "commit": "HEAD"}, {"dir": "two", "commit": "HEAD"}],
        tmp_path,
        repo_config={"retained": [sync_process._result_data(retained)]},
        timeout=5,
    )
    assert result.errors == 1
    assert len(result.entries) == 1
    entry = result.entries[0]
    assert entry.status == "timed_out"
    assert entry.result is not None
    assert entry.result.update_state == "unknown"
    assert entry.retained_recoveries == (retained,)


@pytest.mark.parametrize(
    "invalid", ["exists", "ref_value", "path", "position", "check", "selector"]
)
def test_worktree_rejects_malformed_metadata_with_known_token(
    monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path, invalid: str
) -> None:
    """Malformed worker metadata cannot count a checkout as successfully created."""
    from libvcs import RecoveryToken, SyncResult

    from vcspull._internal.worktree_sync import (
        WorktreeAction,
        WorktreePlanEntry,
        sync_all_worktrees,
        worktree_entry_data,
    )

    token = RecoveryToken("known-token", "git", str(tmp_path / "retained"))
    native = SyncResult(recovery=token, update_state="completed")
    data = worktree_entry_data(
        WorktreePlanEntry(tmp_path / "linked", "commit", "HEAD", WorktreeAction.CREATE)
    )
    if invalid == "exists":
        data["exists"] = "not-a-bool"
    elif invalid == "ref_value":
        data["ref_value"] = {"not": "scalar"}
    elif invalid == "path":
        data["worktree_path"] = str(tmp_path / "different")
    elif invalid == "selector":
        data["ref_type"] = "tag"
        data["ref_value"] = "wrong-target"
    elif invalid == "position":
        data["position"] = {
            "revision": "abc",
            "ref_name": "main",
            "ref_kind": "branch",
            "follows": "false",
            "mixed": False,
            "switched": False,
        }
    else:
        data["checks"] = [{"name": "native", "passed": "yes", "detail": "done"}]
    # Framing is tested separately; inject the decoded worker's scalar payload.
    monkeypatch.setattr(
        sync_process,
        "run_sync_process",
        lambda *args, **kwargs: sync_process.SyncOutcome(
            "synced", result=native, worktree=data
        ),
    )
    result = sync_all_worktrees(
        tmp_path, [{"dir": "linked", "commit": "HEAD"}], tmp_path, timeout=1
    )
    assert result.created == 0
    assert result.errors == 1
    entry = result.entries[0]
    assert entry.error is not None
    assert "invalid worktree result" in entry.error
    assert entry.result is not None
    assert entry.result.recovery == token


def test_worktree_timeout_option_preserves_unconfigured_remotes(
    git_repo: GitSync, tmp_path: pathlib.Path
) -> None:
    """Adding process supervision cannot manufacture authoritative remote settings."""
    from vcspull._internal.worktree_sync import sync_all_worktrees

    path = tmp_path / "linked"
    git_repo.run(["worktree", "add", "--detach", str(path), "HEAD"])
    original_url = git_repo.run(["remote", "get-url", "origin"])
    result = sync_all_worktrees(
        git_repo.path,
        [{"dir": str(path), "commit": git_repo.get_revision()}],
        tmp_path,
        timeout=5,
    )
    assert result.errors == 0, result.entries
    assert git_repo.run(["remote", "get-url", "origin"]) == original_url


def test_recovery_inspection_finds_svn_after_source_loss(svn_repo: SvnSync) -> None:
    """The subprocess inspector retains SVN's source-independent recovery scope."""
    import shutil

    from libvcs import SyncPolicy, SyncTarget

    (svn_repo.path / "local").write_text("retained\n")
    result = svn_repo.update_repo(
        target=SyncTarget(rev=svn_repo.get_position().revision),
        policy=SyncPolicy(dirty="preserve"),
    )
    assert result.ok, result.errors
    assert result.recovery is not None
    shutil.rmtree(svn_repo.path)
    exchange = sync_process._exchange(
        {
            "operation": "inspect",
            "repo": {"vcs": "svn", "path": str(svn_repo.path), "url": svn_repo.url},
        },
        timeout=5,
        progress_callback=_noop_progress,
        is_human=False,
    )
    assert not exchange.timed_out
    assert exchange.returncode == 0
    assert exchange.terminal is not None
    assert exchange.terminal["recoveries"][0]["recovery"]["id"] == result.recovery.id
    assert not svn_repo.path.exists()


@pytest.mark.parametrize("vcs", ["git", "hg"])
def test_recovery_inspection_of_an_unfinished_clone_finds_nothing(
    vcs: str, tmp_path: pathlib.Path
) -> None:
    """Ctrl-C before a clone has begun is not followed by an error about it."""
    repo = {"vcs": vcs, "path": str(tmp_path / "clone"), "url": f"{vcs}+file:///x"}
    exchange = sync_process._exchange(
        {"operation": "inspect", "repo": repo},
        timeout=5,
        progress_callback=_noop_progress,
        is_human=False,
    )
    assert exchange.terminal == {"event": "result", "ok": True, "recoveries": []}


def test_watchdog_inspection_tolerates_slow_worker_startup(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: pathlib.Path,
) -> None:
    """Post-failure recovery inspection survives >1s interpreter startup under load."""
    from libvcs import RecoveryToken, SyncResult

    expected = SyncResult(recovery=RecoveryToken("retained", "git", "/retained/token"))
    data = sync_process._result_data(expected)
    clock = time.monotonic
    offset = 0.0
    launches = 0
    frame = json.dumps({"event": "result", "ok": True, "recoveries": [data]})
    inspect_source = (
        "import json, os, sys\n"
        "fd = int(sys.argv[1])\n"
        "os.set_inheritable(fd, False)\n"
        "json.load(sys.stdin)\n"
        "with os.fdopen(fd, 'w') as protocol:\n"
        f"    protocol.write({frame!r} + '\\n')\n"
        "    protocol.flush()\n"
    )

    def launch_worker(control_fd: int, lifeline_fd: int) -> list[str]:
        nonlocal launches, offset
        launches += 1
        if launches == 1:
            return [sys.executable, "-S", "-c", "import os; os._exit(7)"]
        # _exchange snapshots its deadline before calling _worker_command.
        offset += 1.5
        return [sys.executable, "-S", "-u", "-c", inspect_source, str(control_fd)]

    monkeypatch.setattr(
        sync_process,
        "time",
        types.SimpleNamespace(monotonic=lambda: clock() + offset),
    )
    monkeypatch.setattr(sync_process, "_worker_command", launch_worker)

    repo: ConfigDict = {
        "name": "slow-inspect",
        "vcs": "git",
        "path": tmp_path,
        "url": "git+https://example.com/repo.git",
        "workspace_root": str(tmp_path),
    }
    outcome = _sync_repo_with_watchdog(
        repo,
        progress_callback=_noop_progress,
        timeout=5,
        is_human=False,
    )
    assert outcome.status == "failed"
    assert outcome.retained_recoveries == (expected,)


def test_rerun_recipe_emits_one_line_per_workspace(
    capsys: pytest.CaptureFixture[str],
    tmp_path: pathlib.Path,
) -> None:
    """Repositories are grouped by workspace root in the suggested rerun."""
    formatter = OutputFormatter(OutputMode.HUMAN)
    colors = Colors(ColorMode.NEVER)

    rust_workspace = tmp_path / "rust"
    otel_workspace = tmp_path / "otel"
    rust_workspace.mkdir()
    otel_workspace.mkdir()

    timed_out = [
        _TimedOutRepo(
            name="codex",
            path=str(rust_workspace / "codex"),
            workspace_root=str(rust_workspace),
            duration=10.2,
        ),
        _TimedOutRepo(
            name="rust",
            path=str(rust_workspace / "rust"),
            workspace_root=str(rust_workspace),
            duration=10.5,
        ),
        _TimedOutRepo(
            name="opentelemetry-rust",
            path=str(otel_workspace / "opentelemetry-rust"),
            workspace_root=str(otel_workspace),
            duration=10.1,
        ),
    ]
    for repo in timed_out[:2]:
        (pathlib.Path(repo.path) / ".git").mkdir(parents=True)

    _emit_rerun_recipe(
        formatter,
        colors,
        timed_out_repos=timed_out,
        timeout=10,
    )
    formatter.finalize()

    captured = capsys.readouterr().out
    # One rerun command per distinct workspace root, with the repo names
    # appended as positional args -- this is what the user copy-pastes.
    assert "vcspull sync --workspace" in captured
    assert "codex" in captured
    assert "rust" in captured
    assert "opentelemetry-rust" in captured
    # Suggest 10x the current timeout, clamped to 120 s minimum.
    assert "--timeout 120" in captured
    # Include a verbose-logging variant for diagnosis.
    assert "-vv" in captured
    # Include a manual git probe so the user can isolate the failure mode,
    # except where nothing was cloned yet.
    assert captured.count("GIT_TERMINAL_PROMPT=0 timeout 10 git -C") == 2
    # The rerun recipe itself must stay emoji-free -- plain ASCII markers
    # only. Clock/stopwatch emoji had shipped as the prior prefix; guard it.
    assert "⏱" not in captured


def test_rerun_recipe_is_noop_when_no_timeouts(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """A clean run with no timeouts emits nothing extra."""
    formatter = OutputFormatter(OutputMode.HUMAN)
    colors = Colors(ColorMode.NEVER)

    _emit_rerun_recipe(
        formatter,
        colors,
        timed_out_repos=[],
        timeout=10,
    )
    formatter.finalize()

    captured = capsys.readouterr().out
    assert "Timed out" not in captured
    assert "vcspull sync" not in captured


def test_rerun_recipe_reads_the_same_configuration(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    tmp_path: pathlib.Path,
) -> None:
    """The rerun finds the repository only with the options of this run."""
    monkeypatch.setenv("HOME", str(tmp_path))
    config = tmp_path / "my repos.yaml"
    config.write_text("~/code/:\n  slow: git+file:///slow\n", encoding="utf-8")
    outcome = sync_process.SyncOutcome(status="timed_out", duration=2.5)
    monkeypatch.setattr(
        sync_module, "_sync_repo_with_watchdog", lambda *_args, **_kwargs: outcome
    )

    options = ["--no-project", "--include-worktrees"]
    cli(["sync", "--file", str(config), *options, "--timeout", "2", "slow"])
    out = "".join(capsys.readouterr())
    rerun = "vcspull sync --file ~/'my repos.yaml' --no-project --include-worktrees"
    assert f"{rerun} --workspace ~/code --timeout 120 slow\n" in out
    assert f"{rerun} --workspace ~/code --timeout 120 -vv slow\n" in out


def test_rerun_recipe_scales_timeout_suggestion(
    capsys: pytest.CaptureFixture[str],
    tmp_path: pathlib.Path,
) -> None:
    """When the user already passed a long timeout, we suggest 10x it."""
    formatter = OutputFormatter(OutputMode.HUMAN)
    colors = Colors(ColorMode.NEVER)

    _emit_rerun_recipe(
        formatter,
        colors,
        timed_out_repos=[
            _TimedOutRepo(
                name="huge",
                path=str(tmp_path / "huge"),
                workspace_root=str(tmp_path),
                duration=60.0,
            ),
        ],
        timeout=30,
    )
    formatter.finalize()

    captured = capsys.readouterr().out
    # max(120, 30 * 10) = 300
    assert "--timeout 300" in captured


def test_watchdog_propagates_keyboard_interrupt_from_worker(
    worker_command: t.Any,
) -> None:
    """An interrupted worker stops the batch after process cleanup."""
    worker_command("send({'event': 'interrupted'})")
    with pytest.raises(KeyboardInterrupt):
        _sync_repo_with_watchdog(
            t.cast("t.Any", {"name": "interrupted"}),
            progress_callback=_noop_progress,
            timeout=5,
            is_human=True,
        )


@pytest.fixture
def _fake_sigint_escalation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Convert ``_exit_on_sigint`` into ``SystemExit(130)`` for in-process tests.

    The real implementation re-raises SIGINT under ``SIG_DFL`` so the
    parent shell sees ``WIFSIGNALED(SIGINT)``. Running that in-process
    would kill the pytest runner. Unit tests that only want to verify the
    control flow through the ``except KeyboardInterrupt`` clauses opt in
    to this fixture; the real signal semantics live in a subprocess test
    (``tests/cli/test_sync_sigint.py``).
    """

    def _fake() -> t.NoReturn:
        raise SystemExit(130)

    monkeypatch.setattr(sync_module, "_exit_on_sigint", _fake)


@pytest.mark.usefixtures("_fake_sigint_escalation")
def test_sync_handles_keyboard_interrupt_during_config_load(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Ctrl-C during pre-loop work (e.g. YAML parse) exits cleanly with 130.

    Regression for the observed traceback where a KeyboardInterrupt raised
    inside ``load_scoped_configs`` escaped all the way through ``cli.sync`` and
    out to the top-level ``sys.exit`` as an unhandled exception, dumping
    the entire yaml parser stack to the terminal. The outer ``sync()``
    entry point must catch the interrupt, emit a short notice, and exit
    via ``_exit_on_sigint()``. The ``_fake_sigint_escalation`` fixture
    swaps the real ``_exit_on_sigint`` (which re-raises SIGINT under
    ``SIG_DFL`` and would kill the test runner) for a plain
    ``SystemExit(130)``.
    """
    from vcspull.cli.sync import sync as sync_fn

    def _raising_load(*_args: t.Any, **_kwargs: t.Any) -> t.Any:
        raise KeyboardInterrupt

    monkeypatch.setattr(sync_module, "load_scoped_configs", _raising_load)

    with pytest.raises(SystemExit) as excinfo:
        sync_fn(
            repo_patterns=[],
            config=None,
            workspace_root=None,
            dry_run=False,
            output_json=False,
            output_ndjson=False,
            color="never",
            exit_on_error=False,
            show_unchanged=False,
            summary_only=False,
            long_view=False,
            relative_paths=False,
            fetch=False,
            offline=False,
            verbosity=0,
            sync_all=True,
        )

    assert excinfo.value.code == 130
    err = capsys.readouterr().err
    assert "Interrupted by user." in err


@pytest.mark.usefixtures("_fake_sigint_escalation")
@pytest.mark.parametrize("command", ["sync --all", "worktree sync"])
def test_interrupt_with_closed_stderr_keeps_the_exit_status(
    command: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Ctrl-C after ``2>&1 | head`` has ended is still an interrupt."""

    def interrupt(*_args: object, **_kwargs: object) -> t.NoReturn:
        raise KeyboardInterrupt

    # Interrupt each command at its first step that it guards against Ctrl-C.
    monkeypatch.setattr(sync_module, "load_scoped_configs", interrupt)
    monkeypatch.setattr("vcspull.cli.worktree._handle_sync", interrupt)
    reader, writer = os.pipe()
    os.close(reader)

    with (
        os.fdopen(writer, "w", encoding="utf-8") as stream,
        contextlib.redirect_stderr(stream),
        pytest.raises(SystemExit) as excinfo,
    ):
        cli(command.split())

    assert excinfo.value.code == 130


def test_exit_on_sigint_posix_installs_sig_dfl_and_raises(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """``_exit_on_sigint`` installs SIG_IGN, then SIG_DFL, then self-SIGINTs.

    Locks in the order from git's ``sigchain.h:20-34`` pattern and proves
    the helper would make the kernel deliver SIGINT to ourselves -- which
    is what the parent shell's ``WIFSIGNALED`` check keys off to abort a
    ``;`` chain. We can't let ``raise_signal`` actually fire (it would
    take pytest down with us), so we intercept both stdlib calls and
    assert on the recorded sequence.
    """
    monkeypatch.setattr(sys, "platform", "linux")

    calls: list[tuple[str, t.Any, t.Any]] = []

    def _fake_signal(sig: int, handler: t.Any) -> t.Any:
        calls.append(("signal", sig, handler))
        return None

    def _fake_raise(sig: int) -> None:
        calls.append(("raise_signal", sig, None))
        # Simulate ``SIG_DFL`` termination by exiting -- the real call
        # never returns on POSIX; here we just prove the ordering.
        raise SystemExit(130)

    monkeypatch.setattr(signal, "signal", _fake_signal)
    monkeypatch.setattr(signal, "raise_signal", _fake_raise)

    with pytest.raises(SystemExit) as excinfo:
        sync_module._exit_on_sigint()

    assert excinfo.value.code == 130
    assert calls == [
        ("signal", signal.SIGINT, signal.SIG_IGN),
        ("signal", signal.SIGINT, signal.SIG_DFL),
        ("raise_signal", signal.SIGINT, None),
    ]


def test_exit_on_sigint_windows_fallback(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Windows falls back to ``SystemExit(130)`` without touching signals.

    ``signal.raise_signal(SIGINT)`` under ``SIG_DFL`` on Windows raises
    ``KeyboardInterrupt`` back at the caller instead of terminating, so
    the POSIX re-raise would get us nowhere. The helper must short-circuit
    on ``sys.platform == "win32"`` and leave the signal handlers
    completely untouched.
    """
    monkeypatch.setattr(sys, "platform", "win32")

    def _fail_if_called(sig: int) -> None:
        msg = "raise_signal must not be called on the Windows fallback path"
        raise AssertionError(msg)

    def _fail_signal(sig: int, handler: t.Any) -> t.Any:
        msg = "signal.signal must not be called on the Windows fallback path"
        raise AssertionError(msg)

    monkeypatch.setattr(signal, "raise_signal", _fail_if_called)
    monkeypatch.setattr(signal, "signal", _fail_signal)

    with pytest.raises(SystemExit) as excinfo:
        sync_module._exit_on_sigint()

    assert excinfo.value.code == 130


def test_resolve_panel_lines_prefers_cli_flag(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """``--panel-lines N`` wins over the env var and the default."""
    from vcspull.cli.sync import _resolve_panel_lines

    monkeypatch.setenv("VCSPULL_PROGRESS_LINES", "9")
    assert _resolve_panel_lines(5) == 5


def test_resolve_panel_lines_falls_back_to_env(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Without a flag, ``VCSPULL_PROGRESS_LINES`` is honoured."""
    from vcspull.cli.sync import _resolve_panel_lines

    monkeypatch.setenv("VCSPULL_PROGRESS_LINES", "5")
    assert _resolve_panel_lines(None) == 5


def test_resolve_panel_lines_accepts_zero_and_negative(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """``0`` (hide panel) and ``-1`` (unbounded) must round-trip cleanly."""
    from vcspull.cli.sync import _resolve_panel_lines

    monkeypatch.delenv("VCSPULL_PROGRESS_LINES", raising=False)
    assert _resolve_panel_lines(0) == 0
    assert _resolve_panel_lines(-1) == -1


def test_resolve_panel_lines_default_is_three(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Default panel height matches tmuxp's ``DEFAULT_OUTPUT_LINES``."""
    from vcspull.cli.sync import _resolve_panel_lines

    monkeypatch.delenv("VCSPULL_PROGRESS_LINES", raising=False)
    assert _resolve_panel_lines(None) == 3


def test_resolve_panel_lines_ignores_bogus_env_value(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A non-integer env value is logged and ignored; default applies."""
    from vcspull.cli.sync import _resolve_panel_lines

    monkeypatch.setenv("VCSPULL_PROGRESS_LINES", "many")
    assert _resolve_panel_lines(None) == 3


def test_watchdog_does_not_pollute_child_pythonpath(
    git_repo: GitSync,
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Worker bootstrap does not leak PYTHONPATH into native VCS child processes."""
    monkeypatch.delenv("PYTHONPATH", raising=False)
    git_repo.run(["tag", "v1"])
    git_repo.run(["commit", "--allow-empty", "-m", "advance"])
    probe = tmp_path / "hook-pythonpath.txt"
    hook = git_repo.path / ".git" / "hooks" / "post-checkout"
    hook.write_text(
        f'#!/bin/sh\nprintf "%s" "${{PYTHONPATH:-<unset>}}" > "{probe}"\n',
        encoding="utf-8",
    )
    hook.chmod(0o755)

    outcome = _sync_repo_with_watchdog(
        t.cast(
            "t.Any",
            {
                "name": "ok",
                "vcs": "git",
                "path": git_repo.path,
                "url": git_repo.url,
                "working_copy": {"tag": "v1"},
            },
        ),
        progress_callback=_noop_progress,
        timeout=5,
        is_human=False,
    )

    assert outcome.status == "synced", (outcome.error, outcome.captured_output)
    assert probe.read_text(encoding="utf-8") == "<unset>"


def test_resolve_jobs_precedence_and_warnings(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """``--jobs`` overrides ``VCSPULL_JOBS``; invalid env values warn and fall back."""
    import logging
    import os

    from vcspull.cli.sync import _resolve_jobs

    expected_default = min(8, (os.cpu_count() or 4) * 2)
    monkeypatch.setenv("VCSPULL_JOBS", "6")
    assert _resolve_jobs(3) == 3
    assert _resolve_jobs(None) == 6

    monkeypatch.delenv("VCSPULL_JOBS", raising=False)
    assert _resolve_jobs(None) == expected_default

    for bad in ("0", "-4", "many"):
        caplog.clear()
        monkeypatch.setenv("VCSPULL_JOBS", bad)
        with caplog.at_level(logging.WARNING, logger="vcspull.cli.sync"):
            assert _resolve_jobs(None) == expected_default
        assert "VCSPULL_JOBS" in caplog.text


@pytest.mark.parametrize("bad_jobs", ["0", "-2", "abc"])
def test_cli_rejects_invalid_jobs_values(bad_jobs: str) -> None:
    """``-j`` / ``--jobs`` rejects zero, negative, and non-integer inputs at parse."""
    from vcspull.cli import create_parser

    parser = create_parser(return_subparsers=False)
    with pytest.raises(SystemExit) as excinfo:
        parser.parse_args(["sync", "--all", "--jobs", bad_jobs])
    assert excinfo.value.code == 2


def _run_sync_all(
    *,
    color: str = "never",
    exit_on_error: bool = False,
    output_ndjson: bool = False,
    include_worktrees: bool = False,
    timeout: int | None = None,
    jobs: int | None = None,
    yes: bool = False,
) -> None:
    """Invoke ``vcspull.cli.sync.sync`` with ``--all --no-log-file`` defaults."""
    from vcspull.cli.sync import sync as sync_fn

    sync_fn(
        repo_patterns=[],
        config=None,
        workspace_root=None,
        dry_run=False,
        output_json=False,
        output_ndjson=output_ndjson,
        color=color,
        exit_on_error=exit_on_error,
        show_unchanged=False,
        summary_only=False,
        long_view=False,
        relative_paths=False,
        fetch=False,
        offline=False,
        verbosity=0,
        sync_all=True,
        no_log_file=True,
        include_worktrees=include_worktrees,
        timeout=timeout,
        jobs=jobs,
        yes=yes,
    )


def test_parallel_human_mode_six_repos_jobs_two(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    tmp_path: pathlib.Path,
) -> None:
    """``jobs=2`` across 6 repos bounds peak concurrency to 2 and syncs all 6."""
    import threading

    from libvcs import SyncResult

    repos = [
        {
            "name": f"repo-{idx}",
            "path": str(tmp_path / f"repo-{idx}"),
            "url": f"git+https://example.com/repo-{idx}.git",
            "workspace_root": str(tmp_path),
        }
        for idx in range(6)
    ]
    monkeypatch.setattr(sync_module, "load_scoped_configs", lambda *_a, **_kw: repos)

    state_lock = threading.Lock()
    active = 0
    peak = 0
    both_entered = threading.Event()

    def _fake_watchdog(
        repo: ConfigDict,
        *,
        progress_callback: collections.abc.Callable[[str, dt.datetime | None], None],
        timeout: float,
        is_human: bool,
        yes: bool = False,
        cancel_event: sync_process.CancelFlag | None = None,
    ) -> sync_process.SyncOutcome:
        del timeout, is_human, yes, cancel_event
        nonlocal active, peak
        with state_lock:
            active += 1
            peak = max(peak, active)
            if active >= 2:
                both_entered.set()
        both_entered.wait(timeout=0.2)
        progress_callback(f"Cloning {repo['name']}\n", None)
        time.sleep(0.02)
        with state_lock:
            active -= 1
        return sync_process.SyncOutcome(status="synced", result=SyncResult())

    monkeypatch.setattr(sync_module, "_sync_repo_with_watchdog", _fake_watchdog)
    _run_sync_all(color="auto", jobs=2)

    out = capsys.readouterr().out
    assert peak == 2
    for idx in range(6):
        assert f"Synced repo-{idx}" in out
    assert "Summary: 6 repos, 6 synced, 0 failed" in out


@pytest.mark.parametrize("jobs", [1, 2, 8])
def test_a_checkout_is_synced_before_the_ones_inside_it(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    tmp_path: pathlib.Path,
    jobs: int,
) -> None:
    """An inner checkout waits, as its clone would create the outer folder."""
    from libvcs import SyncResult

    names = ("app/plugin", "zlib", "app", "flask")
    repos = [
        {
            "name": name,
            "path": str(tmp_path / name),
            "url": f"git+https://example.com/{name}.git",
            "workspace_root": str(tmp_path),
        }
        for name in names
    ]
    monkeypatch.setattr(sync_module, "load_scoped_configs", lambda *_a, **_kw: repos)
    events: list[tuple[str, str]] = []

    def _fake_watchdog(repo: ConfigDict, **_kwargs: object) -> sync_process.SyncOutcome:
        events.append(("start", str(repo["name"])))
        time.sleep(0.05)
        events.append(("end", str(repo["name"])))
        return sync_process.SyncOutcome(status="synced", result=SyncResult())

    monkeypatch.setattr(sync_module, "_sync_repo_with_watchdog", _fake_watchdog)
    _run_sync_all(jobs=jobs)

    assert events.index(("end", "app")) < events.index(("start", "app/plugin"))
    assert "Summary: 4 repos, 4 synced, 0 failed" in capsys.readouterr().out


def test_parallel_exit_on_error_stops_dispatch_and_skips_post_failure_worktrees(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    tmp_path: pathlib.Path,
) -> None:
    """``--exit-on-error`` stops dispatching, drains in-flight, and skips worktrees."""
    import threading

    from libvcs import SyncResult

    from vcspull.cli.sync import SyncFailedError

    repos = [
        {
            "name": f"repo-{idx}",
            "path": str(tmp_path / f"repo-{idx}"),
            "url": f"git+https://example.com/repo-{idx}.git",
            "workspace_root": str(tmp_path),
            "worktrees": [{"dir": f"../wt-{idx}", "branch": "main"}],
        }
        for idx in range(5)
    ]
    monkeypatch.setattr(sync_module, "load_scoped_configs", lambda *_a, **_kw: repos)
    monkeypatch.setattr(
        sync_module, "require_worktree_authorization", lambda *_a, **_kw: None
    )

    wt_calls: list[str] = []
    monkeypatch.setattr(
        sync_module,
        "sync_all_worktrees",
        lambda repo_path, *_a, **_kw: wt_calls.append(str(repo_path)),
    )

    attempted: list[str] = []
    attempted_lock = threading.Lock()
    both_started = threading.Event()
    repo0_done = threading.Event()

    def _fake_watchdog(
        repo: ConfigDict,
        *,
        progress_callback: ProgressCallback,
        timeout: float,
        is_human: bool,
        yes: bool = False,
        cancel_event: sync_process.CancelFlag | None = None,
    ) -> sync_process.SyncOutcome:
        del progress_callback, timeout, is_human, yes, cancel_event
        name = str(repo["name"])
        with attempted_lock:
            attempted.append(name)
            if len(attempted) >= 2:
                both_started.set()
        both_started.wait(timeout=1.0)
        if name == "repo-0":
            res = SyncResult()
            res.add_error("dirty", "working copy has local changes")
            repo0_done.set()
            return sync_process.SyncOutcome(
                status="failed",
                result=res,
                error=SyncFailedError(name, res),
            )
        repo0_done.wait(timeout=1.0)
        time.sleep(0.03)
        return sync_process.SyncOutcome(status="synced", result=SyncResult())

    monkeypatch.setattr(sync_module, "_sync_repo_with_watchdog", _fake_watchdog)

    with pytest.raises(SystemExit, match="exit-on-error"):
        _run_sync_all(exit_on_error=True, include_worktrees=True, jobs=2)

    out = "".join(capsys.readouterr())
    assert set(attempted) == {"repo-0", "repo-1"}
    assert wt_calls == []
    assert "✗ Failed syncing repo-0: dirty: working copy has local changes" in out
    assert "Sync failed for repo-0" not in out


def test_parallel_include_worktrees_syncs_worktrees(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    tmp_path: pathlib.Path,
) -> None:
    """``--include-worktrees`` runs worktree sync with ``cancel_event`` in parallel."""
    from libvcs import SyncResult

    from vcspull._internal.worktree_sync import (
        WorktreeAction,
        WorktreePlanEntry,
        WorktreeSyncResult,
    )

    repos = [
        {
            "name": f"repo-{idx}",
            "path": str(tmp_path / f"repo-{idx}"),
            "url": f"git+https://example.com/repo-{idx}.git",
            "workspace_root": str(tmp_path),
            "worktrees": [{"dir": f"../wt-{idx}", "branch": "main"}],
        }
        for idx in range(3)
    ]
    monkeypatch.setattr(sync_module, "load_scoped_configs", lambda *_a, **_kw: repos)
    monkeypatch.setattr(
        sync_module, "require_worktree_authorization", lambda *_a, **_kw: None
    )
    monkeypatch.setattr(
        sync_module,
        "_sync_repo_with_watchdog",
        lambda *_a, **_kw: sync_process.SyncOutcome(
            status="synced", result=SyncResult()
        ),
    )

    seen_cancel_events: list[sync_process.CancelFlag | None] = []

    def _fake_wt(
        repo_path: pathlib.Path,
        worktrees_config: list[WorktreeConfigDict],
        workspace_root: pathlib.Path,
        *,
        dry_run: bool = False,
        allow_discard: bool = False,
        repo_config: ConfigDict | None = None,
        timeout: float | None = None,
        cancel_event: sync_process.CancelFlag | None = None,
    ) -> WorktreeSyncResult:
        del (
            worktrees_config,
            workspace_root,
            dry_run,
            allow_discard,
            repo_config,
            timeout,
        )
        seen_cancel_events.append(cancel_event)
        entry = WorktreePlanEntry(
            worktree_path=repo_path.parent / f"wt-{repo_path.name}",
            ref_type="branch",
            ref_value="main",
            action=WorktreeAction.CREATE,
            detail="created configured worktree",
        )
        return WorktreeSyncResult(entries=[entry], created=1)

    monkeypatch.setattr(sync_module, "sync_all_worktrees", _fake_wt)
    _run_sync_all(include_worktrees=True, jobs=2)

    out = capsys.readouterr().out
    assert len(seen_cancel_events) == 3
    assert all(ev is not None for ev in seen_cancel_events)
    assert "worktrees: 3 created" in out


@pytest.mark.usefixtures("_fake_sigint_escalation")
def test_parallel_sigint_drains_workers_via_exchange_wakeup(
    worker_command: collections.abc.Callable[[str], None],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    tmp_path: pathlib.Path,
) -> None:
    """``SIGINT`` sets ``cancel_event``, wakes ``_exchange`` in 50ms, and exits 130."""
    import threading

    worker_command("""
send({'event': 'progress', 'text': 'ready\\n',
      'time': datetime.datetime.now().isoformat()})
signal.pause()
""")
    repos = [
        {
            "name": f"hang-{idx}",
            "path": str(tmp_path / f"hang-{idx}"),
            "url": f"git+https://example.com/hang-{idx}.git",
            "workspace_root": str(tmp_path),
        }
        for idx in range(4)
    ]
    monkeypatch.setattr(sync_module, "load_scoped_configs", lambda *_a, **_kw: repos)

    ready_count = 0
    ready_lock = threading.Lock()
    both_ready = threading.Event()
    orig_watchdog = sync_module._sync_repo_with_watchdog

    def _counting_watchdog(
        repo: ConfigDict,
        *,
        progress_callback: ProgressCallback,
        timeout: float,
        is_human: bool,
        yes: bool = False,
        cancel_event: sync_process.CancelFlag | None = None,
    ) -> sync_process.SyncOutcome:
        def _wrapped_cb(text: str, ts: dt.datetime) -> None:
            nonlocal ready_count
            with ready_lock:
                ready_count += 1
                if ready_count >= 2:
                    both_ready.set()
            progress_callback(text, ts)

        return orig_watchdog(
            repo,
            progress_callback=_wrapped_cb,
            timeout=timeout,
            is_human=is_human,
            yes=yes,
            cancel_event=cancel_event,
        )

    monkeypatch.setattr(sync_module, "_sync_repo_with_watchdog", _counting_watchdog)

    orig_simple_queue = sync_module.queue.SimpleQueue

    class _InterruptingDoneQueue:
        def __init__(self) -> None:
            self._inner: queue.SimpleQueue[_WorkerDone] = orig_simple_queue()
            self._raised = False

        def put(self, item: _WorkerDone) -> None:
            self._inner.put(item)

        def get(self, timeout: float | None = None) -> _WorkerDone:
            if not self._raised and both_ready.wait(timeout=0.05):
                self._raised = True
                raise KeyboardInterrupt
            return self._inner.get(timeout=timeout)

    call_idx = 0

    def _make_queue() -> (
        queue.SimpleQueue[tuple[int, ConfigDict] | None] | _InterruptingDoneQueue
    ):
        nonlocal call_idx
        call_idx += 1
        if call_idx == 2:
            return _InterruptingDoneQueue()
        return orig_simple_queue()

    monkeypatch.setattr(sync_module.queue, "SimpleQueue", _make_queue)

    started = time.monotonic()
    with pytest.raises(SystemExit) as excinfo:
        _run_sync_all(output_ndjson=True, timeout=30, jobs=2)
    elapsed = time.monotonic() - started
    assert excinfo.value.code == 130
    assert elapsed < 4.0

    events = [json.loads(line) for line in capsys.readouterr().out.splitlines()]
    interrupted_events = [e for e in events if e.get("status") == "interrupted"]
    assert len(interrupted_events) == 2
    summary_event = next(e for e in events if e.get("reason") == "summary")
    assert summary_event["interrupted"] == 2
    assert summary_event["total"] == 2


def test_parallel_color_never_streams_buffered_lines_and_timeouts(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    tmp_path: pathlib.Path,
) -> None:
    """``--color never`` parallel mode buffers partial lines and records timeouts."""
    from libvcs import SyncResult

    repos = [
        {
            "name": "repo-ok",
            "path": str(tmp_path / "repo-ok"),
            "url": "git+https://example.com/repo-ok.git",
            "workspace_root": str(tmp_path),
        },
        {
            "name": "repo-slow",
            "path": str(tmp_path / "repo-slow"),
            "url": "git+https://example.com/repo-slow.git",
            "workspace_root": str(tmp_path),
        },
    ]
    monkeypatch.setattr(sync_module, "load_scoped_configs", lambda *_a, **_kw: repos)

    def _fake_watchdog(
        repo: ConfigDict,
        *,
        progress_callback: collections.abc.Callable[[str, dt.datetime | None], None],
        timeout: float,
        is_human: bool,
        yes: bool = False,
        cancel_event: sync_process.CancelFlag | None = None,
    ) -> sync_process.SyncOutcome:
        del timeout, is_human, yes, cancel_event
        progress_callback("", None)
        if repo["name"] == "repo-ok":
            progress_callback("\x1b[32mCloning ", None)
            progress_callback("repo-ok\x1b[0m\nTrailing partial", None)
            return sync_process.SyncOutcome(status="synced", result=SyncResult())
        return sync_process.SyncOutcome(
            status="timed_out",
            duration=2.5,
            captured_output="hanging on remote",
        )

    monkeypatch.setattr(sync_module, "_sync_repo_with_watchdog", _fake_watchdog)
    _run_sync_all(color="never", jobs=2, timeout=2)

    out = "".join(capsys.readouterr())
    assert "Cloning repo-ok\n" in out
    assert "Trailing partial\n" in out
    assert "Timed out repo-slow after 2.5s" in out
    assert "--timeout" in out


def test_parallel_worker_vcspull_error_and_fatal_exception(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    tmp_path: pathlib.Path,
) -> None:
    """Parallel workers record ``VCSPullError`` failures and re-raise bugs."""
    from libvcs import SyncResult

    from vcspull import exc

    repos = [
        {
            "name": "bad-auth",
            "path": str(tmp_path / "bad-auth"),
            "url": "git+https://example.com/bad-auth.git",
            "workspace_root": str(tmp_path),
            "worktrees": [
                {"dir": "../wt", "branch": "main", "sync": {"dirty": "discard"}}
            ],
        },
        {
            "name": "good-repo",
            "path": str(tmp_path / "good-repo"),
            "url": "git+https://example.com/good-repo.git",
            "workspace_root": str(tmp_path),
        },
    ]
    monkeypatch.setattr(sync_module, "load_scoped_configs", lambda *_a, **_kw: repos)
    monkeypatch.setattr(
        sync_module,
        "_sync_repo_with_watchdog",
        lambda *_a, **_kw: sync_process.SyncOutcome(
            status="synced", result=SyncResult()
        ),
    )

    def _auth_check(wts: list[WorktreeConfigDict], *, allow_discard: bool) -> None:
        if wts and not allow_discard:
            msg = "worktree discard requires --yes"
            raise exc.VCSPullError(msg)

    monkeypatch.setattr(sync_module, "require_worktree_authorization", _auth_check)
    _run_sync_all(include_worktrees=True, jobs=2, yes=False)
    out = "".join(capsys.readouterr())
    assert "Failed syncing bad-auth: worktree discard requires --yes" in out
    assert "Synced good-repo" in out

    def _boom(
        repo: ConfigDict,
        *,
        progress_callback: ProgressCallback,
        timeout: float,
        is_human: bool,
        yes: bool = False,
        cancel_event: sync_process.CancelFlag | None = None,
    ) -> sync_process.SyncOutcome:
        del repo, progress_callback, timeout, is_human, yes, cancel_event
        msg = "unexpected bug"
        raise RuntimeError(msg)

    monkeypatch.setattr(sync_module, "_sync_repo_with_watchdog", _boom)
    monkeypatch.setattr(
        sync_module, "require_worktree_authorization", lambda *_a, **_kw: None
    )
    with pytest.raises(RuntimeError, match="unexpected bug"):
        _run_sync_all(jobs=2)


@pytest.mark.usefixtures("_fake_sigint_escalation")
def test_parallel_worktree_failure_and_interrupt(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: pathlib.Path,
) -> None:
    """Parallel worktree errors honor ``--exit-on-error`` and ``SIGINT``."""
    from libvcs import SyncResult

    from vcspull._internal.worktree_sync import WorktreeInterrupted, WorktreeSyncResult

    repos = [
        {
            "name": f"repo-{idx}",
            "path": str(tmp_path / f"repo-{idx}"),
            "url": f"git+https://example.com/repo-{idx}.git",
            "workspace_root": str(tmp_path),
            "worktrees": [{"dir": f"../wt-{idx}", "branch": "main"}],
        }
        for idx in range(3)
    ]
    monkeypatch.setattr(sync_module, "load_scoped_configs", lambda *_a, **_kw: repos)
    monkeypatch.setattr(
        sync_module, "require_worktree_authorization", lambda *_a, **_kw: None
    )
    monkeypatch.setattr(
        sync_module,
        "_sync_repo_with_watchdog",
        lambda *_a, **_kw: sync_process.SyncOutcome(
            status="synced", result=SyncResult()
        ),
    )

    monkeypatch.setattr(
        sync_module,
        "sync_all_worktrees",
        lambda *_a, **_kw: WorktreeSyncResult(entries=[], errors=1),
    )
    with pytest.raises(SystemExit, match="exit-on-error"):
        _run_sync_all(include_worktrees=True, exit_on_error=True, jobs=2)

    def _interrupt_wt(
        repo_path: pathlib.Path,
        worktrees_config: list[WorktreeConfigDict],
        workspace_root: pathlib.Path,
        *,
        dry_run: bool = False,
        allow_discard: bool = False,
        repo_config: ConfigDict | None = None,
        timeout: float | None = None,
        cancel_event: sync_process.CancelFlag | None = None,
    ) -> WorktreeSyncResult:
        del (
            repo_path,
            worktrees_config,
            workspace_root,
            dry_run,
            allow_discard,
            repo_config,
            timeout,
            cancel_event,
        )
        raise WorktreeInterrupted(WorktreeSyncResult(entries=[]))

    monkeypatch.setattr(sync_module, "sync_all_worktrees", _interrupt_wt)
    with pytest.raises(SystemExit) as excinfo:
        _run_sync_all(include_worktrees=True, jobs=2)
    assert excinfo.value.code == 130


def test_parallel_sync_includes_worktrees(
    monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path
) -> None:
    """``--jobs`` covers worktrees: two repositories update theirs at once."""
    from libvcs import SyncResult

    from vcspull._internal.worktree_sync import WorktreeSyncResult

    repos = [
        {
            "name": name,
            "path": str(tmp_path / name),
            "url": f"git+https://example.com/{name}.git",
            "workspace_root": str(tmp_path),
            "worktrees": [{"dir": f"{name}-main", "branch": "main"}],
        }
        for name in ("flask", "django")
    ]
    monkeypatch.setattr(sync_module, "load_scoped_configs", lambda *_a, **_kw: repos)
    monkeypatch.setattr(
        sync_module,
        "_sync_repo_with_watchdog",
        lambda *_a, **_kw: sync_process.SyncOutcome(
            status="synced", result=SyncResult()
        ),
    )
    both = threading.Barrier(2, timeout=10)

    def update(*_args: object, **_kwargs: object) -> WorktreeSyncResult:
        both.wait()
        return WorktreeSyncResult(entries=[], updated=1)

    monkeypatch.setattr(sync_module, "sync_all_worktrees", update)
    _run_sync_all(include_worktrees=True, jobs=2)
    assert not both.broken


def test_rerun_recipe_bounds_large_timeout_batches(
    capsys: pytest.CaptureFixture[str],
    tmp_path: pathlib.Path,
) -> None:
    """Rerun recipe caps timed-out rows at 10 and workspace/probe commands at 5."""
    formatter = OutputFormatter(OutputMode.HUMAN)
    colors = Colors(ColorMode.NEVER)

    timed_out = [
        _TimedOutRepo(
            name=f"repo-{idx:02d}",
            path=str(tmp_path / f"ws-{idx % 7}" / f"repo-{idx:02d}"),
            workspace_root=str(tmp_path / f"ws-{idx % 7}"),
            duration=10.5,
        )
        for idx in range(14)
    ]
    for repo in timed_out:
        (pathlib.Path(repo.path) / ".git").mkdir(parents=True)

    _emit_rerun_recipe(
        formatter,
        colors,
        timed_out_repos=timed_out,
        timeout=10,
    )
    formatter.finalize()

    out = capsys.readouterr().out
    assert "… and 4 more repositories" in out
    assert "# … and 2 more workspaces; or rerun all:" in out
    assert "vcspull sync --all --timeout 120" in out
    assert "vcspull sync --all --timeout 120 -vv" in out
    assert "# … and 9 more repositories" in out


def test_rerun_recipe_aligns_visible_columns_with_ansi_colors(
    capsys: pytest.CaptureFixture[str],
    tmp_path: pathlib.Path,
) -> None:
    """Colored timeout recipe rows pad visible repo width before SGR wrapping."""
    import re

    formatter = OutputFormatter(OutputMode.HUMAN)
    colors = Colors(ColorMode.ALWAYS)
    names = ("codex", "opentelemetry-rust-contrib")
    timed_out = [
        _TimedOutRepo(
            name=name,
            path=str(tmp_path / name),
            workspace_root=str(tmp_path),
            duration=10.2,
        )
        for name in names
    ]

    _emit_rerun_recipe(
        formatter,
        colors,
        timed_out_repos=timed_out,
        timeout=10,
    )
    formatter.finalize()

    raw_out = capsys.readouterr().out
    ansi_re = re.compile(r"\x1b\[[0-9;]*m")
    bullet_lines = [
        line for line in raw_out.splitlines() if "elapsed)" in ansi_re.sub("", line)
    ]
    assert len(bullet_lines) == 2
    assert all("\x1b[" in line for line in bullet_lines)

    arrow_offsets = [ansi_re.sub("", line).index("→") for line in bullet_lines]
    assert arrow_offsets == [37, 37]
