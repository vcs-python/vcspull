"""Deterministic ``libvt`` terminal and POSIX PTY invariants for CLI progress."""

from __future__ import annotations

import asyncio
import importlib.util
import io
import os
import pathlib
import shlex
import shutil
import signal
import subprocess
import sys
import time
import typing as t

import pytest

from vcspull.cli._colors import ColorMode, Colors
from vcspull.cli._output import PlanSummary
from vcspull.cli._progress import (
    _SYNC_END,
    _SYNC_START,
    SyncStatusIndicator,
    _SlotState,
)
from vcspull.cli.status import StatusProgressPrinter, StatusResult
from vcspull.cli.sync import PlanProgressPrinter
from vcspull.config import save_config_yaml

if t.TYPE_CHECKING:
    from libvt.contrib.pytest import PtyFactory, TerminalFactory
    from libvt.recorder import FlightRecorder
    from libvt.terminal import Terminal

_HAS_VT = importlib.util.find_spec("libvt") is not None

pytestmark = pytest.mark.skipif(
    not _HAS_VT,
    reason="requires libvt[pytest,syrupy] on Python >= 3.12",
)


class _TtyStringIO(io.StringIO):
    """In-memory text stream reporting ``isatty() == True``."""

    def isatty(self) -> bool:
        """Report terminal attachment for TTY progress paths."""
        return True


def _vcspull_pythonpath() -> str:
    """Return import root for the active ``vcspull`` package."""
    spec = importlib.util.find_spec("vcspull")
    assert spec is not None
    assert spec.origin is not None
    return str(pathlib.Path(spec.origin).resolve().parent.parent)


def _pty_cli_env(
    home_dir: pathlib.Path,
    *,
    prepend_bin: pathlib.Path | None = None,
) -> dict[str, str]:
    """Build an isolated environment so ``vcspull`` uses PTY dimensions and TTY."""
    env = dict(os.environ)
    for key in (
        "COLUMNS",
        "FORCE_COLOR",
        "LINES",
        "NO_COLOR",
        "ROWS",
        "TMUX",
        "TMUX_PANE",
        "VCSPULL_JOBS",
        "VCSPULL_PANEL_LINES",
        "VCSPULL_SYNC_TIMEOUT_SECONDS",
    ):
        env.pop(key, None)
    xdg_cfg = home_dir / ".config"
    xdg_cfg.mkdir(parents=True, exist_ok=True)
    env["HOME"] = str(home_dir)
    env["XDG_CONFIG_HOME"] = str(xdg_cfg)
    env["TERM"] = "xterm-256color"
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    src_root = _vcspull_pythonpath()
    existing_py = env.get("PYTHONPATH", "")
    env["PYTHONPATH"] = (
        f"{src_root}{os.pathsep}{existing_py}" if existing_py else src_root
    )
    if prepend_bin is not None:
        existing_path = env.get("PATH", "")
        env["PATH"] = (
            f"{prepend_bin}{os.pathsep}{existing_path}"
            if existing_path
            else str(prepend_bin)
        )
    return env


def _init_bare_git_remote(tmp_path: pathlib.Path, name: str) -> pathlib.Path:
    """Create a bare local git repository containing one initial commit."""
    real_git = shutil.which("git")
    assert real_git is not None
    remote_dir = tmp_path / f"{name}.git"
    seed_dir = tmp_path / f"{name}_seed"
    subprocess.run(
        [real_git, "init", "--bare", "--initial-branch=main", str(remote_dir)],
        check=True,
        capture_output=True,
    )
    subprocess.run(
        [real_git, "init", "--initial-branch=main", str(seed_dir)],
        check=True,
        capture_output=True,
    )
    (seed_dir / "README.md").write_text(f"# {name}\n", encoding="utf-8")
    git_env = {
        **os.environ,
        "GIT_AUTHOR_NAME": "Test",
        "GIT_AUTHOR_EMAIL": "test@example.com",
        "GIT_COMMITTER_NAME": "Test",
        "GIT_COMMITTER_EMAIL": "test@example.com",
    }
    subprocess.run(
        [real_git, "-C", str(seed_dir), "add", "README.md"],
        check=True,
        capture_output=True,
        env=git_env,
    )
    subprocess.run(
        [real_git, "-C", str(seed_dir), "commit", "-m", "initial"],
        check=True,
        capture_output=True,
        env=git_env,
    )
    subprocess.run(
        [real_git, "-C", str(seed_dir), "push", str(remote_dir), "main"],
        check=True,
        capture_output=True,
        env=git_env,
    )
    return remote_dir


def _install_gated_git_shim(
    bin_dir: pathlib.Path,
    *,
    gate_file: pathlib.Path,
) -> None:
    """Install a ``git`` shim emitting stderr progress and waiting on ``gate_file``."""
    real_git = shutil.which("git")
    assert real_git is not None
    bin_dir.mkdir(parents=True, exist_ok=True)
    helper = bin_dir / "_git_shim.py"
    helper.write_text(
        "import os, pathlib, sys, time\n"
        f"real_git = {real_git!r}\n"
        f"gate = pathlib.Path({str(gate_file)!r})\n"
        "args = sys.argv[1:]\n"
        "if 'clone' in args:\n"
        "    dest = pathlib.Path(args[-1]).name\n"
        "    sys.stderr.write(f\"Cloning into '{dest}'...\\n\")\n"
        "    sys.stderr.write('Receiving objects: 64% (32/50)\\r\\n')\n"
        "    sys.stderr.flush()\n"
        "    deadline = time.monotonic() + 8.0\n"
        "    while not gate.exists() and time.monotonic() < deadline:\n"
        "        time.sleep(0.02)\n"
        "    filtered = [a for a in args if a != '--progress']\n"
        "    clone_idx = filtered.index('clone')\n"
        "    filtered.insert(clone_idx + 1, '--quiet')\n"
        "    os.execv(real_git, [real_git, *filtered])\n"
        "os.execv(real_git, [real_git, *args])\n",
        encoding="utf-8",
    )
    py_exe = shlex.quote(sys.executable)
    helper_arg = shlex.quote(str(helper))
    shim = bin_dir / "git"
    shim.write_text(
        f'#!/bin/sh\nexec {py_exe} -u {helper_arg} "$@"\n',
        encoding="utf-8",
    )
    shim.chmod(0o755)


def _feed_sync_frames(term: Terminal, data: bytes) -> int:
    """Step ``data`` through ``term`` stopping on each ``?2026`` end boundary."""
    from libvt.terminal import Boundary

    offset = 0
    sync_frames = 0
    while offset < len(data):
        step = term.feed_until(
            data,
            offset=offset,
            stop=Boundary.SYNC_END,
        )
        assert step.offset > offset
        offset = step.offset
        if step.matched & Boundary.SYNC_END:
            sync_frames += 1
            assert term.sync_hold is None
    return sync_frames


class SyncHoldCase(t.NamedTuple):
    """Fixture case verifying DEC Mode ``?2026`` hold atomicity.

    Attributes
    ----------
    test_id : str
        Parametrize identifier.
    mode : t.Literal["seq_redraw", "seq_collapse", "par_redraw", "par_finish"]
        Indicator state transition to capture and bisect mid-frame.
    expected_after_substr : str
        Substring that must appear in ``term.frame.text`` once ``?2026l`` lands.
    """

    test_id: str
    mode: t.Literal["seq_redraw", "seq_collapse", "par_redraw", "par_finish"]
    expected_after_substr: str


SYNC_HOLD_CASES: list[SyncHoldCase] = [
    SyncHoldCase(
        test_id="sequential_panel_redraw",
        mode="seq_redraw",
        expected_after_substr="Resolving deltas: 100%",
    ),
    SyncHoldCase(
        test_id="sequential_stop_collapse",
        mode="seq_collapse",
        expected_after_substr="✓ Synced alpha → ~/code/alpha",
    ),
    SyncHoldCase(
        test_id="parallel_footer_redraw",
        mode="par_redraw",
        expected_after_substr="Receiving objects: 95%",
    ),
    SyncHoldCase(
        test_id="parallel_finish_compaction",
        mode="par_finish",
        expected_after_substr="✓ Synced repo-0 → ~/code/repo-0",
    ),
]


@pytest.mark.parametrize(
    list(SyncHoldCase._fields),
    SYNC_HOLD_CASES,
    ids=[case.test_id for case in SYNC_HOLD_CASES],
)
def test_sync_indicator_mode_2026_hold_atomicity(
    vt_factory: TerminalFactory,
    vt_recorder: FlightRecorder,
    test_id: str,
    mode: t.Literal["seq_redraw", "seq_collapse", "par_redraw", "par_finish"],
    expected_after_substr: str,
) -> None:
    """Partial ``?2026`` frames hold ``term.frame`` steady until ``?2026l``."""
    from libvt.terminal import Boundary

    stream = _TtyStringIO()
    colors = Colors(ColorMode.ALWAYS)
    term = vt_factory(rows=8, cols=80, recorder=vt_recorder)
    term.feed(b"\x1b[20h")

    if mode in {"seq_redraw", "seq_collapse"}:
        ind = SyncStatusIndicator(
            enabled=True,
            stream=stream,
            tty=True,
            colors=colors,
            output_lines=3,
            size_provider=lambda: (80, 8),
        )
        ind._active_repo = "alpha"
        ind.add_output_line("Cloning into 'alpha'...\nReceiving objects: 40%\n")
        ind._render_tty("⠋", "alpha", 0.2)
        first_bytes = stream.getvalue().encode("utf-8")
        assert _feed_sync_frames(term, first_bytes) == 1

        before_pos = len(stream.getvalue())
        if mode == "seq_redraw":
            ind.add_output_line("Resolving deltas: 100%\n")
            ind._render_tty("⠙", "alpha", 0.3)
        else:
            assert ind.stop_repo(final_line="✓ Synced alpha → ~/code/alpha") is True
        second_bytes = stream.getvalue()[before_pos:].encode("utf-8")
        ind.close()
    else:
        ind = SyncStatusIndicator(
            enabled=True,
            stream=stream,
            tty=True,
            colors=colors,
            slots=2,
            total_repos=2,
            size_provider=lambda: (80, 8),
        )
        now = time.monotonic() - 0.3
        ind._batch_started_at = now
        ind._slots[0] = _SlotState(
            name="repo-0",
            started_at=now,
            last_heartbeat_at=now,
            last_message="Receiving objects: 20%",
        )
        ind._slots[1] = _SlotState(
            name="repo-1",
            started_at=now,
            last_heartbeat_at=now,
            last_message="Receiving objects: 50%",
        )
        ind._render_multirow_tty("⠋")
        first_bytes = stream.getvalue().encode("utf-8")
        assert _feed_sync_frames(term, first_bytes) == 1

        before_pos = len(stream.getvalue())
        if mode == "par_redraw":
            assert ind._slots[0] is not None
            ind._slots[0].last_message = "Receiving objects: 95%"
            ind._render_multirow_tty("⠙")
        else:
            assert (
                ind.finish_slot(0, final_line="✓ Synced repo-0 → ~/code/repo-0") is True
            )
        second_bytes = stream.getvalue()[before_pos:].encode("utf-8")
        ind.close()

    prior_frame = term.frame
    assert any(line.strip() for line in prior_frame.lines)
    assert _SYNC_START.encode("utf-8") in second_bytes
    assert _SYNC_END.encode("utf-8") in second_bytes

    # Step to ?2026h, then feed only the erase prefix so the working grid is wiped.
    start_step = term.feed_until(second_bytes, stop=Boundary.SYNC_START)
    assert start_step.matched == Boundary.SYNC_START
    assert term.sync_hold is not None

    erase_cutoff = second_bytes.find(b"\x1b[2K", start_step.offset)
    assert erase_cutoff != -1
    mid_offset = erase_cutoff + len(b"\x1b[2K")
    assert mid_offset < len(second_bytes) - len(_SYNC_END)
    term.feed(second_bytes[start_step.offset : mid_offset])

    assert term.sync_hold is not None
    assert term.working_frame().lines != prior_frame.lines
    assert term.frame.lines == prior_frame.lines
    assert term.frame.cursor == prior_frame.cursor

    # Feed byte-by-byte up to SYNC_END; frame must stay pinned until ?2026l.
    end_marker_start = second_bytes.rfind(_SYNC_END.encode("utf-8"))
    for idx in range(mid_offset, end_marker_start):
        term.feed(second_bytes[idx : idx + 1])
        assert term.sync_hold is not None
        assert term.frame.lines == prior_frame.lines

    end_step = term.feed_until(
        second_bytes,
        offset=end_marker_start,
        stop=Boundary.SYNC_END,
    )
    assert end_step.matched == Boundary.SYNC_END
    assert term.sync_hold is None
    assert term.frame.lines == term.working_frame().lines
    assert expected_after_substr in term.frame.text


def test_sync_indicator_sequential_panel_dl_collapse_zero_gaps(
    vt_factory: TerminalFactory,
    vt_recorder: FlightRecorder,
) -> None:
    """Sequential ``--jobs 1`` 3-row panel ``DL`` collapse leaves zero blank gaps."""
    from libvt.testing import assert_box

    stream = _TtyStringIO()
    colors = Colors(ColorMode.ALWAYS)
    ind = SyncStatusIndicator(
        enabled=True,
        stream=stream,
        tty=True,
        colors=colors,
        output_lines=3,
        size_provider=lambda: (80, 10),
    )

    # Write ?25l upfront without spawning the background thread so frames stay exact.
    stream.write("\x1b[?25l")
    ind._cursor_hidden = True

    repos = ("alpha", "beta", "gamma")
    for repo_name in repos:
        ind._active_repo = repo_name
        ind._panel_buffer.clear()
        ind.add_output_line(f"From https://github.com/vcs-python/{repo_name}\n")
        ind._render_tty("⠋", repo_name, 0.1)
        ind.add_output_line("│ Receiving objects: 45% (18/40)\n")
        ind.add_output_line("│ Receiving objects: 100% (40/40), done.\n")
        ind._render_tty("⠙", repo_name, 0.2)
        ind.add_output_line("│ Resolving deltas: 100% (9/9), done.\n")
        ind._render_tty("⠹", repo_name, 0.3)

        permanent = (
            f"{colors.success('✓')} Synced {colors.info(repo_name)} "
            f"{colors.muted('→')} ~/code/{repo_name}"
        )
        assert ind.stop_repo(final_line=permanent) is True

    ind.close()

    term = vt_factory(rows=10, cols=80, recorder=vt_recorder)
    term.feed(b"\x1b[20h")
    raw = stream.getvalue().encode("utf-8")
    sync_count = _feed_sync_frames(term, raw)
    assert sync_count == len(repos) * 4

    snap = term.frame
    assert len(snap.history) == 0
    assert list(snap.history) == []
    assert snap.cursor is not None
    assert snap.cursor.visible is True
    for transient in (
        "Receiving objects",
        "Resolving deltas",
        "From https://",
        "Syncing",
    ):
        assert transient not in snap.text

    assert_box(
        term,
        f"""
        ┌{"─" * 80}┐
        │{"✓ Synced alpha → ~/code/alpha":<80}│
        │{"✓ Synced beta → ~/code/beta":<80}│
        │{"✓ Synced gamma → ~/code/gamma":<80}│
        │{"":<80}│
        │{"":<80}│
        │{"":<80}│
        │{"":<80}│
        │{"":<80}│
        │{"":<80}│
        │{"":<80}│
        └{"─" * 80}┘
        """,
        cursor=(3, 0),
    )


def test_sync_indicator_parallel_viewport_cap_and_compaction(
    vt_factory: TerminalFactory,
    vt_recorder: FlightRecorder,
) -> None:
    """``60x8`` parallel footer caps height with ``… +K more syncing`` and compacts."""
    stream = _TtyStringIO()
    colors = Colors(ColorMode.ALWAYS)
    ind = SyncStatusIndicator(
        enabled=True,
        stream=stream,
        tty=True,
        colors=colors,
        slots=6,
        total_repos=6,
        size_provider=lambda: (60, 8),
    )
    term = vt_factory(rows=8, cols=60, recorder=vt_recorder)
    term.feed(b"\x1b[20h")

    now = time.monotonic() - 0.4
    ind._batch_started_at = now
    for idx in range(6):
        ind._slots[idx] = _SlotState(
            name=f"repo-{idx}",
            started_at=now + idx * 0.001,
            last_heartbeat_at=now,
            last_message=f"Receiving objects: {10 * (idx + 1)}%",
        )

    fed = 0

    def _flush_to_term() -> None:
        nonlocal fed
        cur = stream.getvalue()
        chunk = cur[fed:].encode("utf-8")
        fed = len(cur)
        _feed_sync_frames(term, chunk)

    # 60x8 caps footer to min(8, 8 - 3) = 5 rows: header + 3 slots + "+3 more".
    ind._render_multirow_tty("⠋")
    _flush_to_term()

    mid_snap = term.frame
    assert len(mid_snap.history) == 0
    assert not any(mid_snap[r].wrapped for r in range(mid_snap.rows))
    assert "Syncing [0/6]" in mid_snap[0].text
    assert "repo-0" in mid_snap[1].text
    assert "repo-2" in mid_snap[3].text
    assert "repo-3" not in mid_snap.text
    assert mid_snap[4].text == "  … +3 more syncing"
    assert mid_snap[5].text == ""

    # Finish 2 slots -> 4 active slots fit inside 5 rows without overflow row.
    assert ind.finish_slot(0, final_line="✓ Synced repo-0 → ~/code/repo-0") is True
    _flush_to_term()
    assert "  … +2 more syncing" in term.frame.text

    assert ind.finish_slot(1, final_line="✓ Synced repo-1 → ~/code/repo-1") is True
    _flush_to_term()
    assert "more syncing" not in term.frame.text
    assert "Syncing [2/6]" in term.frame.text

    for idx in range(2, 6):
        assert (
            ind.finish_slot(idx, final_line=f"✓ Synced repo-{idx} → ~/code/repo-{idx}")
            is True
        )
        _flush_to_term()

    ind.close()
    _flush_to_term()

    final_snap = term.frame
    assert final_snap.cursor is not None
    assert final_snap.cursor.visible is True
    assert not any(final_snap[r].wrapped for r in range(final_snap.rows))
    combined_rows = [r.text for r in final_snap.history] + list(final_snap.lines)
    non_empty = [line for line in combined_rows if line]
    assert non_empty == [f"✓ Synced repo-{idx} → ~/code/repo-{idx}" for idx in range(6)]
    for row_text in combined_rows:
        assert "Syncing [" not in row_text
        assert "more syncing" not in row_text
        assert "Receiving objects" not in row_text


class CjkTruncationCase(t.NamedTuple):
    """Fixture case verifying CJK 2-cell width clamping and torn-chunk assembly.

    Attributes
    ----------
    test_id : str
        Parametrize identifier.
    parallel : bool
        Whether to exercise parallel multi-slot or sequential panel mode.
    """

    test_id: str
    parallel: bool


CJK_TRUNCATION_CASES: list[CjkTruncationCase] = [
    CjkTruncationCase(test_id="sequential_cjk_panel", parallel=False),
    CjkTruncationCase(test_id="parallel_cjk_slots", parallel=True),
]


@pytest.mark.parametrize(
    list(CjkTruncationCase._fields),
    CJK_TRUNCATION_CASES,
    ids=[case.test_id for case in CJK_TRUNCATION_CASES],
)
def test_sync_indicator_cjk_truncation_and_split_chunks_no_soft_wrap(
    vt_factory: TerminalFactory,
    vt_recorder: FlightRecorder,
    test_id: str,
    parallel: bool,
) -> None:
    """``80x24`` CJK double-width glyphs truncate cleanly without ``│W`` soft-wrap."""
    stream = _TtyStringIO()
    colors = Colors(ColorMode.ALWAYS)
    term = vt_factory(rows=24, cols=80, recorder=vt_recorder)
    term.feed(b"\x1b[20h")

    cjk_repo = (
        "日本語モノレポ基盤-共通ライブラリ統合テスト環境-超長大リポジトリ名称検証"
    )
    if parallel:
        ind = SyncStatusIndicator(
            enabled=True,
            stream=stream,
            tty=True,
            colors=colors,
            slots=2,
            total_repos=2,
            size_provider=lambda: (80, 24),
        )
        now = time.monotonic() - 0.5
        ind._batch_started_at = now
        ind._slots[0] = _SlotState(
            name=cjk_repo,
            started_at=now,
            last_heartbeat_at=now,
        )
        ind._slots[1] = _SlotState(
            name="core-cjk-worker",
            started_at=now,
            last_heartbeat_at=now,
        )
        # Feed torn multi-chunk CR/LF progress into slot 1; partial trailing text
        # without CR/LF must stay buffered rather than tearing onto screen.
        ind.update_slot(1, "オブジェクトを受")
        ind._render_multirow_tty("⠋")
        ind.update_slot(
            1,
            "信中: 35% (70/200)\rオブジェクトを受信中: 100% (200/200), "
            "完了 — 検証フェーズ実行中・差分チェック完了・整合性確認済\r未完フラグ",
        )
        ind._render_multirow_tty("⠙")

        _feed_sync_frames(term, stream.getvalue().encode("utf-8"))
        live_snap = term.frame
        assert not any(live_snap[r].wrapped for r in range(live_snap.rows))
        assert "100% (200/200)" in live_snap.text
        assert "未完フラグ" not in live_snap.text
        assert len(live_snap.history) == 0

        pos = len(stream.getvalue())
        assert ind.finish_slot(0, final_line="✓ Synced cjk-0 → ~/code/cjk-0") is True
        assert ind.finish_slot(1, final_line="✓ Synced cjk-1 → ~/code/cjk-1") is True
        ind.close()
        _feed_sync_frames(term, stream.getvalue()[pos:].encode("utf-8"))
    else:
        ind = SyncStatusIndicator(
            enabled=True,
            stream=stream,
            tty=True,
            colors=colors,
            output_lines=3,
            size_provider=lambda: (80, 24),
        )
        stream.write("\x1b[?25l")
        ind._cursor_hidden = True
        ind._active_repo = cjk_repo
        ind.add_output_line(
            "リモートからオブジェクトを取得しています: 100% (512/512), "
            "完了 — デルタ解決およびワークツリー検証フェーズを実行中\n"
        )
        ind._render_tty("⠋", cjk_repo, 1.2)
        _feed_sync_frames(term, stream.getvalue().encode("utf-8"))
        live_snap = term.frame
        assert not any(live_snap[r].wrapped for r in range(live_snap.rows))
        assert len(live_snap.history) == 0

        pos = len(stream.getvalue())
        assert ind.stop_repo(final_line="✓ Synced cjk-seq → ~/code/cjk-seq") is True
        ind.close()
        _feed_sync_frames(term, stream.getvalue()[pos:].encode("utf-8"))

    done_snap = term.frame
    assert done_snap.cursor is not None
    assert done_snap.cursor.visible is True
    assert len(done_snap.history) == 0
    assert not any(done_snap[r].wrapped for r in range(done_snap.rows))
    assert "オブジェクト" not in done_snap.text


def test_sync_indicator_mid_run_resize_reflow_no_zombie_rows(
    vt_factory: TerminalFactory,
    vt_recorder: FlightRecorder,
) -> None:
    """``100x24 -> 58x20`` mid-run narrowing reflow leaves zero zombie footer rows."""
    dims = [100, 24]
    stream = _TtyStringIO()
    colors = Colors(ColorMode.ALWAYS)
    ind = SyncStatusIndicator(
        enabled=True,
        stream=stream,
        tty=True,
        colors=colors,
        slots=3,
        total_repos=3,
        size_provider=lambda: (dims[0], dims[1]),
    )
    term = vt_factory(rows=24, cols=100, recorder=vt_recorder)
    term.feed(b"\x1b[20h")

    now = time.monotonic() - 0.5
    ind._batch_started_at = now
    for idx in range(3):
        ind._slots[idx] = _SlotState(
            name=f"service-repository-{idx}",
            started_at=now + idx * 0.001,
            last_heartbeat_at=now,
            last_message="Receiving objects: 64% (1280/2000), 14.20 MiB | 8.10 MiB/s",
        )

    fed = 0

    def _flush() -> None:
        nonlocal fed
        cur = stream.getvalue()
        chunk = cur[fed:].encode("utf-8")
        fed = len(cur)
        _feed_sync_frames(term, chunk)

    ind._render_multirow_tty("⠹")
    _flush()
    assert all(w > 58 for w in ind._prev_row_widths[1:])
    assert not any(term.frame[r].wrapped for r in range(term.frame.rows))

    # Narrow the terminal before slot 0 finishes; libvt reflows the 4 wide rows
    # into soft-wrapped physical rows, and finish_slot must pre-erase all of them.
    term.resize(rows=20, cols=58)
    dims[:] = [58, 20]
    assert any(term.frame[r].wrapped for r in range(term.frame.rows))

    assert ind.finish_slot(0, final_line="✓ Synced service-repository-0") is True
    _flush()
    ind._render_multirow_tty("⠸")
    _flush()
    assert not any(term.frame[r].wrapped for r in range(term.frame.rows))

    assert ind.finish_slot(1, final_line="✓ Synced service-repository-1") is True
    _flush()
    assert ind.finish_slot(2, final_line="✓ Synced service-repository-2") is True
    _flush()
    ind.close()
    _flush()

    snap = term.frame
    assert snap.cursor is not None
    assert snap.cursor.visible is True
    assert len(snap.history) == 0
    assert not any(snap[r].wrapped for r in range(snap.rows))
    assert snap.lines[:3] == (
        "✓ Synced service-repository-0",
        "✓ Synced service-repository-1",
        "✓ Synced service-repository-2",
    )
    assert all(line == "" for line in snap.lines[3:])
    for row in [*snap.history, *(snap[r] for r in range(snap.rows))]:
        assert "Syncing" not in row.text
        assert "Receiving objects" not in row.text
        assert "MiB/s" not in row.text


class ShrinkingPrinterCase(t.NamedTuple):
    r"""Fixture case testing ``\r`` space-padding on shrinking progress lines.

    Attributes
    ----------
    test_id : str
        Parametrize identifier.
    printer_kind : t.Literal["plan", "status"]
        Progress printer class under test.
    color_mode : ColorMode
        Palette mode to exercise ANSI-stripped width calculation.
    """

    test_id: str
    printer_kind: t.Literal["plan", "status"]
    color_mode: ColorMode


SHRINKING_PRINTER_CASES: list[ShrinkingPrinterCase] = [
    ShrinkingPrinterCase("plan_color_always", "plan", ColorMode.ALWAYS),
    ShrinkingPrinterCase("plan_color_never", "plan", ColorMode.NEVER),
    ShrinkingPrinterCase("status_color_always", "status", ColorMode.ALWAYS),
    ShrinkingPrinterCase("status_color_never", "status", ColorMode.NEVER),
]


@pytest.mark.parametrize(
    list(ShrinkingPrinterCase._fields),
    SHRINKING_PRINTER_CASES,
    ids=[case.test_id for case in SHRINKING_PRINTER_CASES],
)
def test_progress_printers_carriage_return_overwrite_padding(
    monkeypatch: pytest.MonkeyPatch,
    vt_factory: TerminalFactory,
    vt_recorder: FlightRecorder,
    test_id: str,
    printer_kind: t.Literal["plan", "status"],
    color_mode: ColorMode,
) -> None:
    r"""``PlanProgressPrinter`` and ``StatusProgressPrinter`` pad shrinking ``\r``."""
    from libvt.testing import assert_box

    stream = _TtyStringIO()
    # Both printers bind sys.stdout in __init__; redirect before instantiation.
    monkeypatch.setattr(sys, "stdout", stream)
    colors = Colors(color_mode)

    if printer_kind == "plan":
        plan_printer = PlanProgressPrinter(total=120, colors=colors, enabled=True)
        plan_printer.update(
            PlanSummary(clone=100, update=250, unchanged=300, blocked=45, errors=12),
            processed=120,
        )
        end = wide_len = plan_printer._last_render_len
        plan_printer.update(
            PlanSummary(clone=1, update=2, unchanged=3, blocked=0, errors=0),
            processed=6,
        )
        finish = plan_printer.finish
        expected_row = "Progress: 6/120 +:1 ~:2 ✓:3 ⚠:0 ✗:0"
    else:
        status_printer = StatusProgressPrinter(total=120, colors=colors, enabled=True)
        status_printer._counts.update(exists=104, missing=15)
        present = {"exists": True, "skip_reason": None}
        status_printer.update(t.cast("StatusResult", present))
        wide_len = status_printer._last_render_len
        status_printer._counts.clear()
        for changes in ({}, {}, {"exists": False}, {"skip_reason": "not here"}):
            status_printer.update(t.cast("StatusResult", {**present, **changes}))
        finish = status_printer.finish
        expected_row = "Progress: 4/120 ✓:2 ✗:1 -:1"
        end = len(expected_row)

    term = vt_factory(rows=3, cols=80, recorder=vt_recorder)
    term.feed(b"\x1b[20h" + stream.getvalue().encode("utf-8"))

    snap = term.frame
    assert len(snap.lines[0]) == wide_len
    assert snap.lines[0].rstrip() == expected_row
    assert snap.lines[1:] == ("", "")
    assert_box(
        term,
        f"""
        ┌{"─" * 80}┐
        │{expected_row:<80}│
        │{"":<80}│
        │{"":<80}│
        └{"─" * 80}┘
        """,
        cursor=(0, end),
    )

    finish()
    term = vt_factory(rows=3, cols=80, recorder=vt_recorder)
    term.feed(stream.getvalue().encode("utf-8"))
    assert [line.rstrip() for line in term.frame.lines] == ["", "", ""]


def test_sync_indicator_cursor_visibility_warm_grace_and_lifecycle(
    vt_factory: TerminalFactory,
    vt_recorder: FlightRecorder,
) -> None:
    """Warm ``<80ms`` runs keep ``?25h`` throughout; active runs hide then restore."""
    from libvt.modes import DecMode
    from libvt.terminal import Boundary

    # Warm parallel batch finishing inside _MULTIROW_GRACE_SECONDS must never emit ?25l.
    warm_stream = _TtyStringIO()
    warm_ind = SyncStatusIndicator(
        enabled=True,
        stream=warm_stream,
        tty=True,
        colors=Colors(ColorMode.ALWAYS),
        slots=2,
        total_repos=2,
        size_provider=lambda: (80, 10),
    )
    warm_ind.start_slot(0, "fast-a")
    warm_ind.start_slot(1, "fast-b")
    assert warm_ind.finish_slot(0, final_line="✓ Synced fast-a") is True
    assert warm_ind.finish_slot(1, final_line="✓ Synced fast-b") is True
    warm_ind.close()

    warm_term = vt_factory(rows=6, cols=80, recorder=vt_recorder)
    warm_bytes = b"\x1b[20h" + warm_stream.getvalue().encode("utf-8")
    offset = 0
    while offset < len(warm_bytes):
        step = warm_term.feed_until(
            warm_bytes,
            offset=offset,
            stop=Boundary.GROUND,
        )
        offset = step.offset
        assert warm_term.frame.cursor is not None
        assert warm_term.frame.cursor.visible is True
        assert DecMode.SHOW_CURSOR in warm_term.frame.modes

    assert warm_term.frame.lines[:2] == ("✓ Synced fast-a", "✓ Synced fast-b")

    # Active post-grace multi-row run hides cursor on first draw and restores on close.
    active_stream = _TtyStringIO()
    active_ind = SyncStatusIndicator(
        enabled=True,
        stream=active_stream,
        tty=True,
        colors=Colors(ColorMode.ALWAYS),
        slots=2,
        total_repos=2,
        size_provider=lambda: (80, 10),
    )
    past = time.monotonic() - 0.5
    active_ind._batch_started_at = past
    active_ind._slots[0] = _SlotState(
        name="slow-a",
        started_at=past,
        last_heartbeat_at=past,
    )
    active_ind._render_multirow_tty("⠋")

    active_term = vt_factory(rows=6, cols=80)
    active_term.feed(b"\x1b[20h" + active_stream.getvalue().encode("utf-8"))
    assert active_term.frame.cursor is not None
    assert active_term.frame.cursor.visible is False

    pos = len(active_stream.getvalue())
    assert active_ind.finish_slot(0, final_line="✓ Synced slow-a") is True
    active_ind.close()
    active_term.feed(active_stream.getvalue()[pos:].encode("utf-8"))
    assert active_term.frame.cursor is not None
    assert active_term.frame.cursor.visible is True
    assert active_term.sync_hold is None


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX PTY required")
def test_cli_sync_pty_live_resize_and_cleanup(
    tmp_path: pathlib.Path,
    vt_pty: PtyFactory,
) -> None:
    """Live ``vt_pty`` ``vcspull sync`` survives mid-sync resize cleanly."""
    fake_home = tmp_path / "home"
    ws_dir = fake_home / "code"
    ws_dir.mkdir(parents=True)
    bin_dir = tmp_path / "bin"
    gate_file = tmp_path / "release_resize.gate"
    _install_gated_git_shim(bin_dir, gate_file=gate_file)

    remote_a = _init_bare_git_remote(tmp_path, "service_alpha")
    remote_b = _init_bare_git_remote(tmp_path, "service_beta")
    cfg_file = fake_home / ".vcspull.yaml"
    save_config_yaml(
        cfg_file,
        {
            "~/code/": {
                "service-alpha-repo": {"repo": f"git+file://{remote_a}"},
                "service-beta-repo": {"repo": f"git+file://{remote_b}"},
            },
        },
    )

    argv = [
        sys.executable,
        "-u",
        "-c",
        "from vcspull.cli import cli; cli()",
        "sync",
        "--color",
        "always",
        "--jobs",
        "2",
        "--no-log-file",
        "--file",
        str(cfg_file),
        "--all",
    ]
    env = _pty_cli_env(fake_home, prepend_bin=bin_dir)

    async def _exercise() -> None:
        async with vt_pty(argv, rows=12, cols=76, env=env, tty_mode="cooked") as pty:
            mid_snap = await pty.wait_for(
                lambda snap: (
                    "Syncing [0/2]" in snap.text
                    and "service-alpha-repo" in snap.text
                    and snap.cursor is not None
                    and not snap.cursor.visible
                ),
                timeout=8.0,
            )
            assert mid_snap.cursor is not None
            assert mid_snap.cursor.visible is False

            await pty.resize(rows=20, cols=58)
            resized_snap = await pty.wait_for(
                lambda snap: (
                    snap.cols == 58 and snap.rows == 20 and "Syncing [0/2]" in snap.text
                ),
                timeout=8.0,
            )
            assert resized_snap.cols == 58
            assert resized_snap.rows == 20

            gate_file.write_text("go", encoding="utf-8")
            done_snap = await pty.wait_for(lambda _: pty.eof, timeout=10.0)
            rc = await pty.process.wait()
            assert rc == 0
            assert done_snap.cursor is not None
            assert done_snap.cursor.visible is True
            assert pty.terminal.synchronized is False
            assert "✓ Synced service-alpha-repo" in done_snap.text
            assert "✓ Synced service-beta-repo" in done_snap.text
            assert "Summary:" in done_snap.text
            for row_text in [r.text for r in done_snap.history] + list(done_snap.lines):
                assert "Syncing [" not in row_text
                assert "Receiving objects" not in row_text

    asyncio.run(_exercise())


class PtySigintCase(t.NamedTuple):
    r"""Fixture case verifying live ``SIGINT`` cleanup in ``vt_pty``.

    Attributes
    ----------
    test_id : str
        Parametrize identifier.
    jobs : int
        Concurrency passed to ``vcspull sync --jobs``.
    expected_mid_substr : str
        Live indicator substring awaited before sending ``\x03``.
    """

    test_id: str
    jobs: int
    expected_mid_substr: str


PTY_SIGINT_CASES: list[PtySigintCase] = [
    PtySigintCase(
        test_id="sequential_panel_sigint",
        jobs=1,
        expected_mid_substr="Receiving objects: 64%",
    ),
    PtySigintCase(
        test_id="parallel_footer_sigint",
        jobs=2,
        expected_mid_substr="Syncing [0/2]",
    ),
]


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX PTY required")
@pytest.mark.parametrize(
    list(PtySigintCase._fields),
    PTY_SIGINT_CASES,
    ids=[case.test_id for case in PTY_SIGINT_CASES],
)
def test_cli_sync_pty_sigint_restores_cursor_and_clears_panel(
    tmp_path: pathlib.Path,
    vt_pty: PtyFactory,
    test_id: str,
    jobs: int,
    expected_mid_substr: str,
) -> None:
    r"""Sending ``\x03`` mid-sync erases transient rows, restores cursor, and exits."""
    fake_home = tmp_path / f"home_{test_id}"
    ws_dir = fake_home / "code"
    ws_dir.mkdir(parents=True)
    bin_dir = tmp_path / f"bin_{test_id}"
    gate_file = tmp_path / f"hold_{test_id}.gate"
    _install_gated_git_shim(bin_dir, gate_file=gate_file)

    remote_a = _init_bare_git_remote(tmp_path, f"sig_a_{test_id}")
    remote_b = _init_bare_git_remote(tmp_path, f"sig_b_{test_id}")
    cfg_file = fake_home / ".vcspull.yaml"
    save_config_yaml(
        cfg_file,
        {
            "~/code/": {
                "alpha": {"repo": f"git+file://{remote_a}"},
                "beta": {"repo": f"git+file://{remote_b}"},
            },
        },
    )

    argv = [
        sys.executable,
        "-u",
        "-c",
        "from vcspull.cli import cli; cli()",
        "sync",
        "--color",
        "always",
        "--jobs",
        str(jobs),
        "--no-log-file",
        "--file",
        str(cfg_file),
        "--all",
    ]
    env = _pty_cli_env(fake_home, prepend_bin=bin_dir)

    async def _exercise() -> None:
        async with vt_pty(argv, rows=12, cols=76, env=env, tty_mode="cooked") as pty:
            mid_snap = await pty.wait_for(
                lambda snap: (
                    expected_mid_substr in snap.text
                    and snap.cursor is not None
                    and not snap.cursor.visible
                ),
                timeout=8.0,
            )
            assert mid_snap.cursor is not None
            assert mid_snap.cursor.visible is False

            await pty.send(b"\x03")
            final_snap = await pty.wait_for(lambda _: pty.eof, timeout=8.0)
            rc = await pty.process.wait()
            assert rc == -signal.SIGINT, f"rc={rc}\n{final_snap.text}"
            assert final_snap.cursor is not None
            assert final_snap.cursor.visible is True
            assert pty.terminal.frame.cursor is not None
            assert pty.terminal.frame.cursor.visible is True
            assert pty.terminal.synchronized is False
            assert "Interrupted by user." in final_snap.text
            for row_text in [r.text for r in final_snap.history] + list(
                final_snap.lines
            ):
                assert "Receiving objects" not in row_text
                assert "Cloning into" not in row_text
                assert "Syncing" not in row_text

    asyncio.run(_exercise())
