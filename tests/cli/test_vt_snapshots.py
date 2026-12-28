"""``libvt`` and ``syrupy`` ``.ambr`` screen and ``SGR`` snapshots for CLI output."""

from __future__ import annotations

import argparse
import asyncio
import importlib.util
import io
import logging
import os
import pathlib
import shlex
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import types
import typing as t

import pytest
from libvcs import RecoveryToken, SyncConflict, SyncResult

from vcspull._internal.machine import Machine
from vcspull._internal.sync_process import SyncOutcome
from vcspull.cli import SYNC_DESCRIPTION, cli
from vcspull.cli._colors import ColorMode, Colors, get_color_mode
from vcspull.cli._formatter import VcspullHelpFormatter
from vcspull.cli._output import OutputFormatter, OutputMode
from vcspull.cli._progress import SyncStatusIndicator, _SlotState
from vcspull.cli.sync import (
    SyncFailedError,
    _install_indicator_log_diverter,
    _record_repo_outcome,
    create_sync_subparser,
)
from vcspull.config import save_config_yaml
from vcspull.log import SimpleLogFormatter, get_cli_logger_names, setup_logger
from vcspull.types import ConfigDict

if t.TYPE_CHECKING:
    from libvt.contrib.pytest import PtyFactory, TerminalFactory
    from syrupy.assertion import SnapshotAssertion

    from vcspull.cli._formatter import _HelpTheme

_HAS_VT = importlib.util.find_spec("libvt") is not None

pytestmark = pytest.mark.skipif(
    not _HAS_VT,
    reason="requires libvt[pytest,syrupy] on Python >= 3.12",
)

_SYNC_SCRUBBERS: list[tuple[str, str]] = [
    (r"[⠋⠙⠹⠸⠼⠴⠦⠧⠇⠏]", "⠋"),
    (r"\.\.\.\s+\d+\.\ds", "...  0.1s"),
    (r"·\s*\d+\.\ds", "· 0.1s"),
    (r"(?<=  )\d+\.\ds", "0.1s"),
    (r"\(\d+(?:\.\d+)?s\)", "(0.1s)"),
]


class _TtyStringIO(io.StringIO):
    """In-memory text stream reporting ``isatty() == True``."""

    def isatty(self) -> bool:
        """Report terminal attachment for TTY color and progress paths."""
        return True


@pytest.fixture
def short_home(tmp_path: pathlib.Path) -> t.Iterator[pathlib.Path]:
    """Provide a short home path so scrubbed paths stay on one captured row."""
    short_root = pathlib.Path(os.sep, "tmp")
    if short_root.is_dir() and os.access(short_root, os.W_OK):
        with tempfile.TemporaryDirectory(prefix="v", dir=short_root) as raw_dir:
            yield pathlib.Path(raw_dir).resolve()
            return
    home = tmp_path / "home"
    home.mkdir(parents=True, exist_ok=True)
    yield home


@pytest.fixture(autouse=True)
def _reset_cli_loggers() -> t.Iterator[None]:
    """Reset ``vcspull`` and ``libvcs`` logger handlers around each test."""
    managed = [
        "vcspull",
        *get_cli_logger_names(include_self=True),
        "libvcs",
    ]
    yield
    for name in managed:
        logger = logging.getLogger(name)
        logger.handlers.clear()
        logger.setLevel(logging.NOTSET)
        logger.propagate = True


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
    """Build a clean environment so ``vcspull`` uses PTY dimensions and TTY."""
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
        "VCSPULL_PROGRESS_LINES",
        "VCSPULL_SYNC_TIMEOUT_SECONDS",
        "VCSPULL_YES",
    ):
        env.pop(key, None)
    xdg_cfg = home_dir / ".config"
    xdg_state = home_dir / ".local" / "state"
    xdg_cfg.mkdir(parents=True, exist_ok=True)
    xdg_state.mkdir(parents=True, exist_ok=True)
    env["HOME"] = str(home_dir)
    env["XDG_CONFIG_HOME"] = str(xdg_cfg)
    env["XDG_STATE_HOME"] = str(xdg_state)
    env["LC_MESSAGES"] = "C"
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


def _git_env(timestamp: str = "2025-01-01T00:00:00+00:00") -> dict[str, str]:
    """Return deterministic git author and committer metadata."""
    return {
        **os.environ,
        "GIT_AUTHOR_NAME": "VCSPull Test",
        "GIT_AUTHOR_EMAIL": "test@vcspull.invalid",
        "GIT_AUTHOR_DATE": timestamp,
        "GIT_COMMITTER_NAME": "VCSPull Test",
        "GIT_COMMITTER_EMAIL": "test@vcspull.invalid",
        "GIT_COMMITTER_DATE": timestamp,
        "GIT_TERMINAL_PROMPT": "0",
    }


def _build_workspace_seed(base_dir: pathlib.Path) -> None:
    """Populate ``base_dir`` with up-to-date, behind, and missing git repos."""
    real_git = shutil.which("git")
    assert real_git is not None

    fake_home = base_dir / "home"
    ws_dir = fake_home / "code"
    xdg_dir = fake_home / ".config"
    remotes_dir = base_dir / "remotes"
    ws_dir.mkdir(parents=True)
    xdg_dir.mkdir(parents=True)
    remotes_dir.mkdir(parents=True)

    # Build alpha: cloned at v1.0.0 / main up to date (0/0).
    alpha_bare = remotes_dir / "alpha.git"
    alpha_seed = remotes_dir / "alpha_seed"
    subprocess.run(
        [real_git, "init", "--bare", "--initial-branch=main", str(alpha_bare)],
        check=True,
        capture_output=True,
    )
    subprocess.run(
        [real_git, "init", "--initial-branch=main", str(alpha_seed)],
        check=True,
        capture_output=True,
    )
    (alpha_seed / "README.md").write_text("# alpha\n", encoding="utf-8")
    subprocess.run(
        [real_git, "-C", str(alpha_seed), "add", "README.md"],
        check=True,
        capture_output=True,
        env=_git_env("2025-01-01T00:00:00+00:00"),
    )
    subprocess.run(
        [real_git, "-C", str(alpha_seed), "commit", "-m", "initial alpha"],
        check=True,
        capture_output=True,
        env=_git_env("2025-01-01T00:00:00+00:00"),
    )
    subprocess.run(
        [real_git, "-C", str(alpha_seed), "tag", "v1.0.0"],
        check=True,
        capture_output=True,
        env=_git_env("2025-01-01T00:00:00+00:00"),
    )
    subprocess.run(
        [
            real_git,
            "-C",
            str(alpha_seed),
            "push",
            "--tags",
            str(alpha_bare),
            "main",
        ],
        check=True,
        capture_output=True,
        env=_git_env("2025-01-01T00:00:00+00:00"),
    )
    alpha_checkout = ws_dir / "alpha"
    subprocess.run(
        [real_git, "clone", "--quiet", str(alpha_bare), str(alpha_checkout)],
        check=True,
        capture_output=True,
        env=_git_env(),
    )
    subprocess.run(
        [
            real_git,
            "-C",
            str(alpha_checkout),
            "remote",
            "set-url",
            "origin",
            "https://github.com/vcs-python/alpha.git",
        ],
        check=True,
        capture_output=True,
    )

    # Build beta: cloned, then upstream advances by 1 commit and beta fetches it (0/1).
    beta_bare = remotes_dir / "beta.git"
    beta_seed = remotes_dir / "beta_seed"
    subprocess.run(
        [real_git, "init", "--bare", "--initial-branch=main", str(beta_bare)],
        check=True,
        capture_output=True,
    )
    subprocess.run(
        [real_git, "init", "--initial-branch=main", str(beta_seed)],
        check=True,
        capture_output=True,
    )
    (beta_seed / "README.md").write_text("# beta v1\n", encoding="utf-8")
    subprocess.run(
        [real_git, "-C", str(beta_seed), "add", "README.md"],
        check=True,
        capture_output=True,
        env=_git_env("2025-01-02T00:00:00+00:00"),
    )
    subprocess.run(
        [real_git, "-C", str(beta_seed), "commit", "-m", "initial beta"],
        check=True,
        capture_output=True,
        env=_git_env("2025-01-02T00:00:00+00:00"),
    )
    subprocess.run(
        [real_git, "-C", str(beta_seed), "push", str(beta_bare), "main"],
        check=True,
        capture_output=True,
        env=_git_env("2025-01-02T00:00:00+00:00"),
    )
    beta_checkout = ws_dir / "beta"
    subprocess.run(
        [real_git, "clone", "--quiet", str(beta_bare), str(beta_checkout)],
        check=True,
        capture_output=True,
        env=_git_env(),
    )
    (beta_seed / "README.md").write_text("# beta v2\n", encoding="utf-8")
    subprocess.run(
        [real_git, "-C", str(beta_seed), "add", "README.md"],
        check=True,
        capture_output=True,
        env=_git_env("2025-01-03T00:00:00+00:00"),
    )
    subprocess.run(
        [real_git, "-C", str(beta_seed), "commit", "-m", "advance beta"],
        check=True,
        capture_output=True,
        env=_git_env("2025-01-03T00:00:00+00:00"),
    )
    subprocess.run(
        [real_git, "-C", str(beta_seed), "push", str(beta_bare), "main"],
        check=True,
        capture_output=True,
        env=_git_env("2025-01-03T00:00:00+00:00"),
    )
    subprocess.run(
        [real_git, "-C", str(beta_checkout), "fetch", "--quiet", "origin"],
        check=True,
        capture_output=True,
        env=_git_env(),
    )
    subprocess.run(
        [
            real_git,
            "-C",
            str(beta_checkout),
            "remote",
            "set-url",
            "origin",
            "https://github.com/vcs-python/beta.git",
        ],
        check=True,
        capture_output=True,
    )

    cfg_file = fake_home / ".vcspull.yaml"
    save_config_yaml(
        cfg_file,
        {
            "~/code/": {
                "alpha": {
                    "repo": "git+https://github.com/vcs-python/alpha.git",
                    "worktrees": [
                        {"dir": "../wt-alpha-v1", "tag": "v1.0.0"},
                    ],
                },
                "beta": {"repo": "git+https://github.com/vcs-python/beta.git"},
                "gamma": {"repo": "git+https://github.com/vcs-python/gamma.git"},
            },
        },
    )


@pytest.fixture(scope="module")
def workspace_seed_dir(tmp_path_factory: pytest.TempPathFactory) -> pathlib.Path:
    """Build deterministic git checkouts once per module for fast snapshot copies."""
    seed_root = tmp_path_factory.mktemp("vt_ws_seed")
    _build_workspace_seed(seed_root)
    return seed_root


def _copy_deterministic_workspace(
    seed_root: pathlib.Path,
    tmp_path: pathlib.Path,
) -> tuple[pathlib.Path, pathlib.Path]:
    """Copy ``seed_root/home`` into ``tmp_path/home`` and return ``(home, cfg)``."""
    fake_home = tmp_path / "home"
    shutil.copytree(seed_root / "home", fake_home)
    return fake_home, fake_home / ".vcspull.yaml"


class ColorModeCase(t.NamedTuple):
    """CLI color permutation across ``--color`` flags and ``NO_COLOR``.

    Attributes
    ----------
    test_id : str
        Parametrize identifier.
    color_flag : str
        ``--color`` argument passed to the subcommand.
    is_tty : bool
        Whether ``sys.stdout`` reports ``isatty() == True``.
    no_color_env : bool
        Whether ``NO_COLOR=1`` is set in the environment.
    expect_styles : bool
        Whether ``SGR`` color runs must appear in the rendered terminal.
    """

    test_id: str
    color_flag: str
    is_tty: bool
    no_color_env: bool
    expect_styles: bool


COLOR_MODE_CASES: list[ColorModeCase] = [
    ColorModeCase(
        test_id="color_auto_tty",
        color_flag="auto",
        is_tty=True,
        no_color_env=False,
        expect_styles=True,
    ),
    ColorModeCase(
        test_id="color_always_pipe",
        color_flag="always",
        is_tty=False,
        no_color_env=True,
        expect_styles=True,
    ),
    ColorModeCase(
        test_id="color_never_tty",
        color_flag="never",
        is_tty=True,
        no_color_env=False,
        expect_styles=False,
    ),
    ColorModeCase(
        test_id="color_auto_no_color_env",
        color_flag="auto",
        is_tty=True,
        no_color_env=True,
        expect_styles=False,
    ),
]


def _run_cli_into_stream(
    monkeypatch: pytest.MonkeyPatch,
    *,
    fake_home: pathlib.Path,
    argv: list[str],
    is_tty: bool,
    no_color_env: bool,
) -> bytes:
    """Invoke ``vcspull.cli.cli(argv)`` against ``fake_home`` and return UTF-8 bytes."""
    monkeypatch.setenv("HOME", str(fake_home))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(fake_home / ".config"))
    monkeypatch.setenv("XDG_STATE_HOME", str(fake_home / ".local" / "state"))
    monkeypatch.setenv("LC_MESSAGES", "C")
    if no_color_env:
        monkeypatch.setenv("NO_COLOR", "1")
    else:
        monkeypatch.delenv("NO_COLOR", raising=False)
    monkeypatch.delenv("FORCE_COLOR", raising=False)
    monkeypatch.delenv("VCSPULL_YES", raising=False)

    stream: io.StringIO = _TtyStringIO() if is_tty else io.StringIO()
    monkeypatch.setattr(sys, "stdout", stream)
    monkeypatch.setattr(sys, "stderr", stream)
    cli(argv)
    return stream.getvalue().encode("utf-8")


def test_sync_indicator_sequential_vt_snapshots(
    vt_factory: TerminalFactory,
    vt_snapshot: SnapshotAssertion,
) -> None:
    """Sequential ``SyncStatusIndicator`` renders 3-row panel, collapses, and diffs."""
    from libvt.testing import vt_screen

    stream = _TtyStringIO()
    colors = Colors(ColorMode.ALWAYS)
    ind = SyncStatusIndicator(
        enabled=True,
        stream=stream,
        tty=True,
        colors=colors,
        output_lines=3,
        size_provider=lambda: (68, 7),
    )
    stream.write("\x1b[?25l")
    ind._cursor_hidden = True
    ind._active_repo = "libvcs"
    ind.add_output_line("From https://github.com/vcs-python/libvcs\n")
    ind.add_output_line("│ Receiving objects: 100% (42/42), done.\n")
    ind.add_output_line("│ Resolving deltas: 100% (14/14), done.\n")
    ind._render_tty("⠹", "libvcs", 0.4)
    mid_bytes = stream.getvalue().encode("utf-8")

    term_mid = vt_factory(rows=7, cols=68)
    term_mid.feed(b"\x1b[20h" + mid_bytes)
    assert term_mid.frame.cursor is not None
    assert term_mid.frame.cursor.visible is False
    assert vt_screen(term_mid, scrubbers=_SYNC_SCRUBBERS) == vt_snapshot(
        name="seq_mid_sync"
    )

    permanent_1 = (
        f"{colors.success('✓')} Synced {colors.info('libvcs')} "
        f"{colors.muted('→')} ~/code/libvcs"
    )
    assert ind.stop_repo(final_line=permanent_1) is True

    ind._active_repo = "vcspull"
    ind.add_output_line("Already up to date.\n")
    ind._render_tty("⠸", "vcspull", 0.2)
    permanent_2 = (
        f"{colors.success('✓')} Synced {colors.info('vcspull')} "
        f"{colors.muted('→')} ~/code/vcspull"
    )
    assert ind.stop_repo(final_line=permanent_2) is True
    ind.close()

    term_done = vt_factory(rows=7, cols=68)
    term_done.feed(b"\x1b[20h" + stream.getvalue().encode("utf-8"))
    assert term_done.frame.cursor is not None
    assert term_done.frame.cursor.visible is True
    assert vt_screen(term_done, scrubbers=_SYNC_SCRUBBERS) == vt_snapshot(
        name="seq_after_stop"
    )
    assert vt_screen(
        term_done,
        diff=term_mid,
        scrubbers=_SYNC_SCRUBBERS,
    ) == vt_snapshot(name="seq_collapse_delta")


def test_sync_indicator_parallel_vt_snapshots(
    vt_factory: TerminalFactory,
    vt_snapshot: SnapshotAssertion,
) -> None:
    """Parallel ``SyncStatusIndicator`` snapshots overflow, compaction, and exit."""
    from libvt.testing import vt_screen

    stream = _TtyStringIO()
    colors = Colors(ColorMode.ALWAYS)
    ind = SyncStatusIndicator(
        enabled=True,
        stream=stream,
        tty=True,
        colors=colors,
        slots=4,
        total_repos=5,
        size_provider=lambda: (72, 7),
    )
    now = time.monotonic() - 0.4
    ind._batch_started_at = now
    slot_specs = (
        ("libvcs", "Receiving objects: 84% (42/50)"),
        ("vcspull", "Resolving deltas: 50% (7/14)"),
        ("tmuxp", "Fetching origin"),
        ("libtmux", "Counting objects: 12"),
    )
    for idx, (repo_name, msg) in enumerate(slot_specs):
        ind._slots[idx] = _SlotState(
            name=repo_name,
            started_at=now + idx * 0.001,
            last_heartbeat_at=now,
            last_message=msg,
        )

    # 72x7 caps footer to min(8, 7 - 3) = 4 rows: header + 2 slots + "+2 more".
    ind._render_multirow_tty("⠹")
    mid_bytes = stream.getvalue().encode("utf-8")

    term_mid = vt_factory(rows=7, cols=72)
    term_mid.feed(b"\x1b[20h" + mid_bytes)
    assert term_mid.frame.cursor is not None
    assert term_mid.frame.cursor.visible is False
    assert vt_screen(term_mid, scrubbers=_SYNC_SCRUBBERS) == vt_snapshot(
        name="par_mid_overflow"
    )

    for idx, repo_name in ((0, "libvcs"), (1, "vcspull")):
        perm = (
            f"{colors.success('✓')} Synced {colors.info(repo_name)} "
            f"{colors.muted('→')} ~/code/{repo_name}"
        )
        assert ind.finish_slot(idx, final_line=perm) is True

    compacted_bytes = stream.getvalue().encode("utf-8")
    term_compacted = vt_factory(rows=7, cols=72)
    term_compacted.feed(b"\x1b[20h" + compacted_bytes)
    assert vt_screen(term_compacted, scrubbers=_SYNC_SCRUBBERS) == vt_snapshot(
        name="par_compacted_step"
    )
    assert vt_screen(
        term_compacted,
        diff=term_mid,
        scrubbers=_SYNC_SCRUBBERS,
    ) == vt_snapshot(name="par_compaction_delta")

    for idx, repo_name in ((2, "tmuxp"), (3, "libtmux")):
        perm = (
            f"{colors.success('✓')} Synced {colors.info(repo_name)} "
            f"{colors.muted('→')} ~/code/{repo_name}"
        )
        assert ind.finish_slot(idx, final_line=perm) is True
    ind.close()

    term_done = vt_factory(rows=7, cols=72)
    term_done.feed(b"\x1b[20h" + stream.getvalue().encode("utf-8"))
    assert term_done.frame.cursor is not None
    assert term_done.frame.cursor.visible is True
    assert vt_screen(term_done, scrubbers=_SYNC_SCRUBBERS) == vt_snapshot(
        name="par_done"
    )


@pytest.mark.parametrize(
    list(ColorModeCase._fields),
    COLOR_MODE_CASES,
    ids=[case.test_id for case in COLOR_MODE_CASES],
)
def test_cli_sync_dry_run_color_modes_vt_snapshots(
    workspace_seed_dir: pathlib.Path,
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    vt_factory: TerminalFactory,
    vt_snapshot: SnapshotAssertion,
    test_id: str,
    color_flag: str,
    is_tty: bool,
    no_color_env: bool,
    expect_styles: bool,
) -> None:
    """``vcspull sync --dry-run`` renders plan rows and palette modes accurately."""
    from libvt.testing import serialize_vt_snapshot

    fake_home, cfg_file = _copy_deterministic_workspace(workspace_seed_dir, tmp_path)
    raw = _run_cli_into_stream(
        monkeypatch,
        fake_home=fake_home,
        argv=[
            "sync",
            "--dry-run",
            "--offline",
            "--no-log-file",
            "--color",
            color_flag,
            "--file",
            str(cfg_file),
            "--all",
        ],
        is_tty=is_tty,
        no_color_env=no_color_env,
    )

    term = vt_factory(rows=11, cols=78)
    term.feed(b"\x1b[20h" + raw)
    rendered = serialize_vt_snapshot(term)
    assert ("\nstyle " in rendered) is expect_styles
    assert term == vt_snapshot


class DryRunFlagCase(t.NamedTuple):
    """Flag permutation for ``vcspull sync --dry-run`` human output.

    Attributes
    ----------
    test_id : str
        Parametrize identifier.
    extra_args : list[str]
        Additional flags appended to ``vcspull sync --dry-run --offline``.
    rows : int
        Terminal viewport height sized to capture the full rendered plan.
    """

    test_id: str
    extra_args: list[str]
    rows: int


DRY_RUN_FLAG_CASES: list[DryRunFlagCase] = [
    DryRunFlagCase(
        test_id="show_unchanged",
        extra_args=["--show-unchanged", "--all"],
        rows=10,
    ),
    DryRunFlagCase(
        test_id="long_view",
        extra_args=["--long", "--show-unchanged", "--all"],
        rows=15,
    ),
    DryRunFlagCase(
        test_id="relative_paths",
        extra_args=["--relative-paths", "--show-unchanged", "--all"],
        rows=10,
    ),
    DryRunFlagCase(
        test_id="summary_only",
        extra_args=["--summary-only", "--all"],
        rows=5,
    ),
    DryRunFlagCase(
        test_id="include_worktrees",
        extra_args=["--include-worktrees", "--show-unchanged", "--all"],
        rows=12,
    ),
]


@pytest.mark.parametrize(
    list(DryRunFlagCase._fields),
    DRY_RUN_FLAG_CASES,
    ids=[case.test_id for case in DRY_RUN_FLAG_CASES],
)
def test_cli_sync_dry_run_flags_vt_snapshots(
    workspace_seed_dir: pathlib.Path,
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    vt_factory: TerminalFactory,
    vt_snapshot: SnapshotAssertion,
    test_id: str,
    extra_args: list[str],
    rows: int,
) -> None:
    """``vcspull sync --dry-run`` flag permutations snapshot visual layout and SGR."""
    fake_home, cfg_file = _copy_deterministic_workspace(workspace_seed_dir, tmp_path)
    raw = _run_cli_into_stream(
        monkeypatch,
        fake_home=fake_home,
        argv=[
            "sync",
            "--dry-run",
            "--offline",
            "--no-log-file",
            "--color",
            "always",
            "--file",
            str(cfg_file),
            *extra_args,
        ],
        is_tty=False,
        no_color_env=False,
    )

    term = vt_factory(rows=rows, cols=82)
    term.feed(b"\x1b[20h" + raw)
    assert term == vt_snapshot


@pytest.mark.parametrize(
    list(ColorModeCase._fields),
    COLOR_MODE_CASES,
    ids=[case.test_id for case in COLOR_MODE_CASES],
)
def test_cli_status_detailed_vt_snapshots(
    workspace_seed_dir: pathlib.Path,
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    vt_factory: TerminalFactory,
    vt_snapshot: SnapshotAssertion,
    test_id: str,
    color_flag: str,
    is_tty: bool,
    no_color_env: bool,
    expect_styles: bool,
) -> None:
    """``vcspull status --detailed`` snapshots clean, behind, and missing checkouts."""
    from libvt.testing import serialize_vt_snapshot

    fake_home, cfg_file = _copy_deterministic_workspace(workspace_seed_dir, tmp_path)
    # --sequential preserves config order deterministically while testing all 3 repos;
    # single-repo concurrent TTY progress is covered alongside below.
    raw = _run_cli_into_stream(
        monkeypatch,
        fake_home=fake_home,
        argv=[
            "status",
            "--detailed",
            "--sequential",
            "--color",
            color_flag,
            "--file",
            str(cfg_file),
        ],
        is_tty=is_tty,
        no_color_env=no_color_env,
    )

    term = vt_factory(rows=14, cols=74)
    term.feed(b"\x1b[20h" + raw)
    rendered = serialize_vt_snapshot(term)
    assert ("\nstyle " in rendered) is expect_styles
    assert term == vt_snapshot


def test_cli_status_concurrent_tty_progress_vt_snapshot(
    workspace_seed_dir: pathlib.Path,
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    vt_factory: TerminalFactory,
    vt_snapshot: SnapshotAssertion,
) -> None:
    """The ``Progress:`` row of ``vcspull status`` makes way for the results."""
    fake_home, cfg_file = _copy_deterministic_workspace(workspace_seed_dir, tmp_path)
    raw = _run_cli_into_stream(
        monkeypatch,
        fake_home=fake_home,
        argv=[
            "status",
            "--detailed",
            "--color",
            "auto",
            "--file",
            str(cfg_file),
            "beta",
        ],
        is_tty=True,
        no_color_env=False,
    )

    term = vt_factory(rows=8, cols=74)
    term.feed(b"\x1b[20h" + raw)
    assert b"Progress: 1/1" in raw
    assert not any("Progress" in row.text for row in term.frame)
    assert term == vt_snapshot


@pytest.mark.parametrize(
    list(ColorModeCase._fields),
    COLOR_MODE_CASES,
    ids=[case.test_id for case in COLOR_MODE_CASES],
)
def test_cli_list_tree_worktrees_vt_snapshots(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    vt_factory: TerminalFactory,
    vt_snapshot: SnapshotAssertion,
    test_id: str,
    color_flag: str,
    is_tty: bool,
    no_color_env: bool,
    expect_styles: bool,
) -> None:
    """``vcspull list --tree --include-worktrees`` snapshots grouped workspaces."""
    from libvt.testing import serialize_vt_snapshot

    fake_home = tmp_path / "home"
    (fake_home / ".config").mkdir(parents=True)
    cfg_file = fake_home / ".vcspull.yaml"
    save_config_yaml(
        cfg_file,
        {
            "~/code/": {
                "libvcs": {
                    "repo": "git+https://github.com/vcs-python/libvcs.git",
                    "worktrees": [
                        {"dir": "../wt-libvcs-v048", "tag": "v0.48.0"},
                        {"dir": "../wt-libvcs-next", "branch": "next"},
                    ],
                },
                "vcspull": {"repo": "git+https://github.com/vcs-python/vcspull.git"},
            },
            "~/study/": {
                "tmuxp": {"repo": "git+https://github.com/tmux-python/tmuxp.git"},
            },
        },
    )

    raw = _run_cli_into_stream(
        monkeypatch,
        fake_home=fake_home,
        argv=[
            "list",
            "--tree",
            "--include-worktrees",
            "--color",
            color_flag,
            "--file",
            str(cfg_file),
        ],
        is_tty=is_tty,
        no_color_env=no_color_env,
    )

    term = vt_factory(rows=11, cols=74)
    term.feed(b"\x1b[20h" + raw)
    rendered = serialize_vt_snapshot(term)
    assert ("\nstyle " in rendered) is expect_styles
    assert term == vt_snapshot


@pytest.mark.parametrize(
    list(ColorModeCase._fields),
    COLOR_MODE_CASES,
    ids=[case.test_id for case in COLOR_MODE_CASES],
)
def test_cli_search_mid_token_highlight_vt_snapshots(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    vt_factory: TerminalFactory,
    vt_snapshot: SnapshotAssertion,
    test_id: str,
    color_flag: str,
    is_tty: bool,
    no_color_env: bool,
    expect_styles: bool,
) -> None:
    """``vcspull search`` preserves nested ``cyan -> magenta -> cyan`` mid-token SGR."""
    from libvt.testing import serialize_vt_snapshot

    fake_home = tmp_path / "home"
    (fake_home / ".config").mkdir(parents=True)
    cfg_file = fake_home / ".vcspull.yaml"
    save_config_yaml(
        cfg_file,
        {
            "~/code/": {
                "django-rest-framework": {
                    "repo": "git+https://github.com/encode/django-rest-framework.git",
                },
                "flask": {
                    "repo": "git+https://github.com/pallets/flask.git",
                },
            },
        },
    )

    raw = _run_cli_into_stream(
        monkeypatch,
        fake_home=fake_home,
        argv=[
            "search",
            "--color",
            color_flag,
            "--file",
            str(cfg_file),
            "rest",
        ],
        is_tty=is_tty,
        no_color_env=no_color_env,
    )

    term = vt_factory(rows=4, cols=74)
    term.feed(b"\x1b[20h" + raw)
    rendered = serialize_vt_snapshot(term)
    assert ("\nstyle " in rendered) is expect_styles
    if expect_styles:
        assert "style 0,2:9 fg=ansi:cyan" in rendered
        assert "style 0,9:13 fg=ansi:magenta" in rendered
        assert "style 0,13:23 fg=ansi:cyan" in rendered
    assert term == vt_snapshot


@pytest.mark.parametrize(
    list(ColorModeCase._fields),
    COLOR_MODE_CASES,
    ids=[case.test_id for case in COLOR_MODE_CASES],
)
def test_cli_facts_vt_snapshots(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    vt_factory: TerminalFactory,
    vt_snapshot: SnapshotAssertion,
    test_id: str,
    color_flag: str,
    is_tty: bool,
    no_color_env: bool,
    expect_styles: bool,
) -> None:
    """``vcspull facts`` sets keys apart from what stays a comment."""
    from libvt.testing import serialize_vt_snapshot

    fake_home = tmp_path / "home"
    (fake_home / ".config").mkdir(parents=True)
    cfg_file = fake_home / ".vcspull.yaml"
    cfg_file.write_text(
        "~/code/:\n  flask:\n    repo: git+https://github.com/pallets/flask.git\n"
        "    if: {env: {VCSPULL_ROLE: work, CI: '*'}}\n",
        encoding="utf-8",
    )
    # A made-up machine, so the snapshot does not hold the one that runs it.
    machine = Machine(
        env={"VCSPULL_ROLE": "work"},
        hostname="workstation-2",
        username="ana",
        unix_groups=frozenset({"ana", "docker"}),
    )
    monkeypatch.setattr("vcspull.cli.facts.read_machine", lambda: machine)

    raw = _run_cli_into_stream(
        monkeypatch,
        fake_home=fake_home,
        argv=["facts", "--color", color_flag, "--file", str(cfg_file)],
        is_tty=is_tty,
        no_color_env=no_color_env,
    )

    term = vt_factory(rows=6, cols=74)
    term.feed(b"\x1b[20h" + raw)
    rendered = serialize_vt_snapshot(term)
    assert ("\nstyle " in rendered) is expect_styles
    assert term == vt_snapshot


@pytest.mark.parametrize(
    list(ColorModeCase._fields),
    COLOR_MODE_CASES,
    ids=[case.test_id for case in COLOR_MODE_CASES],
)
def test_simple_log_formatter_vt_snapshots(
    monkeypatch: pytest.MonkeyPatch,
    vt_factory: TerminalFactory,
    vt_snapshot: SnapshotAssertion,
    test_id: str,
    color_flag: str,
    is_tty: bool,
    no_color_env: bool,
    expect_styles: bool,
) -> None:
    """``SimpleLogFormatter`` emits CLI log lines with palette-governed SGR spans."""
    from libvt.testing import serialize_vt_snapshot

    if no_color_env:
        monkeypatch.setenv("NO_COLOR", "1")
    else:
        monkeypatch.delenv("NO_COLOR", raising=False)
    monkeypatch.delenv("FORCE_COLOR", raising=False)

    stream: io.StringIO = _TtyStringIO() if is_tty else io.StringIO()
    monkeypatch.setattr(sys, "stdout", stream)
    monkeypatch.setattr(sys, "stderr", stream)

    cli_logger = logging.getLogger("vcspull.cli.sync")
    setup_logger(log=cli_logger, level="INFO")
    vcspull_root = logging.getLogger("vcspull")
    assert any(
        isinstance(h.formatter, SimpleLogFormatter) for h in vcspull_root.handlers
    )

    colors = Colors(get_color_mode(color_flag))
    cli_logger.info(
        "%s Synced %s %s ~/code/libvcs",
        colors.success("✓"),
        colors.info("libvcs"),
        colors.muted("→"),
    )
    cli_logger.warning("%s", colors.warning("repository checkout is behind upstream"))
    cli_logger.error(
        "%s Failed syncing %s: %s",
        colors.error("✗"),
        colors.info("broken"),
        colors.error("vcs command failed"),
    )

    term = vt_factory(rows=4, cols=68)
    term.feed(b"\x1b[20h" + stream.getvalue().encode("utf-8"))
    rendered = serialize_vt_snapshot(term)
    assert ("\nstyle " in rendered) is expect_styles
    assert term == vt_snapshot


class HelpThemeCase(t.NamedTuple):
    """Fixture case for ``VcspullHelpFormatter`` example-block colorization.

    Attributes
    ----------
    test_id : str
        Parametrize identifier.
    themed : bool
        Whether ANSI ``_HelpTheme`` codes are active (versus ``NO_COLOR=1``).
    """

    test_id: str
    themed: bool


HELP_THEME_CASES: list[HelpThemeCase] = [
    HelpThemeCase(test_id="ansi_theme", themed=True),
    HelpThemeCase(test_id="no_color_plain", themed=False),
]


@pytest.mark.parametrize(
    list(HelpThemeCase._fields),
    HELP_THEME_CASES,
    ids=[case.test_id for case in HELP_THEME_CASES],
)
def test_vcspull_help_formatter_vt_snapshots(
    vt_factory: TerminalFactory,
    vt_snapshot: SnapshotAssertion,
    test_id: str,
    themed: bool,
) -> None:
    """``VcspullHelpFormatter`` colorizes headings, prog, actions, flags, and args."""
    from libvt.testing import serialize_vt_snapshot

    # Pin CPython's argparse ANSI SGR palette explicitly so snapshots match
    # across Python 3.12-3.15 regardless of stdlib _colorize availability.
    ansi_theme = (
        types.SimpleNamespace(
            heading="\x1b[1;34m",
            reset="\x1b[0m",
            label="\x1b[1;33m",
            long_option="\x1b[1;36m",
            short_option="\x1b[1;32m",
            prog="\x1b[1;35m",
            action="\x1b[1;32m",
        )
        if themed
        else types.SimpleNamespace(
            heading="",
            reset="",
            label="",
            long_option="",
            short_option="",
            prog="",
            action="",
        )
    )

    class _DeterministicHelpFormatter(VcspullHelpFormatter):
        def __init__(self, prog: str) -> None:
            super().__init__(prog=prog, width=76)

        def _example_theme(self) -> _HelpTheme | None:
            return t.cast("_HelpTheme", ansi_theme)

    parser = argparse.ArgumentParser(
        prog="vcspull sync",
        description=SYNC_DESCRIPTION,
        formatter_class=_DeterministicHelpFormatter,
        add_help=False,
    )
    create_sync_subparser(parser)
    # Render the description + examples block formatted via VcspullHelpFormatter.
    fmt = _DeterministicHelpFormatter("vcspull sync")
    desc_text = fmt._fill_text(SYNC_DESCRIPTION, width=76, indent="")

    term = vt_factory(rows=14, cols=76)
    term.feed(b"\x1b[20h" + desc_text.encode("utf-8"))
    rendered = serialize_vt_snapshot(term)
    assert ("\nstyle " in rendered) is themed
    assert term == vt_snapshot


class PtyWidthCase(t.NamedTuple):
    """Viewport width case for end-to-end ``vt_pty`` ``vcspull sync`` snapshots.

    Attributes
    ----------
    cols : int
        Terminal width in columns.
    width_label : str
        Human-readable label used in snapshot names.
    """

    cols: int
    width_label: str


PTY_WIDTH_CASES: list[PtyWidthCase] = [
    PtyWidthCase(cols=76, width_label="normal"),
    PtyWidthCase(cols=48, width_label="narrow"),
]


def _install_selective_git_shim(
    bin_dir: pathlib.Path,
    *,
    hold_repo_name: str,
    gate_file: pathlib.Path,
) -> tuple[pathlib.Path, pathlib.Path]:
    """Create 2 bare remotes and a ``git`` shim holding ``hold_repo_name`` mid-clone."""
    real_git = shutil.which("git")
    assert real_git is not None
    bin_dir.mkdir(parents=True, exist_ok=True)

    remotes: list[pathlib.Path] = []
    for name in ("alpha", hold_repo_name):
        bare = bin_dir.parent / f"{name}.git"
        seed = bin_dir.parent / f"{name}_seed"
        subprocess.run(
            [real_git, "init", "--bare", "--initial-branch=main", str(bare)],
            check=True,
            capture_output=True,
        )
        subprocess.run(
            [real_git, "init", "--initial-branch=main", str(seed)],
            check=True,
            capture_output=True,
        )
        (seed / "README.md").write_text(f"# {name}\n", encoding="utf-8")
        subprocess.run(
            [real_git, "-C", str(seed), "add", "README.md"],
            check=True,
            capture_output=True,
            env=_git_env(),
        )
        subprocess.run(
            [real_git, "-C", str(seed), "commit", "-m", "initial"],
            check=True,
            capture_output=True,
            env=_git_env(),
        )
        subprocess.run(
            [real_git, "-C", str(seed), "push", str(bare), "main"],
            check=True,
            capture_output=True,
            env=_git_env(),
        )
        remotes.append(bare)

    helper = bin_dir / "_git_pty_shim.py"
    helper.write_text(
        "import os, pathlib, sys, time\n"
        f"real_git = {real_git!r}\n"
        f"hold_name = {hold_repo_name!r}\n"
        f"gate = pathlib.Path({str(gate_file)!r})\n"
        "args = sys.argv[1:]\n"
        "if 'clone' in args:\n"
        "    dest = pathlib.Path(args[-1]).name\n"
        "    if dest == hold_name:\n"
        "        msg = (\n"
        "            f\"Cloning into '{dest}'...\\n\"\n"
        '            "Receiving objects: 64% (32/50)\\r\\n"\n'
        "        ).encode('utf-8')\n"
        "        os.write(2, msg)\n"
        "        deadline = time.monotonic() + 8.0\n"
        "        while not gate.exists() and time.monotonic() < deadline:\n"
        "            time.sleep(0.02)\n"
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
    return remotes[0], remotes[1]


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX PTY required")
@pytest.mark.parametrize(
    list(PtyWidthCase._fields),
    PTY_WIDTH_CASES,
    ids=[case.width_label for case in PTY_WIDTH_CASES],
)
def test_cli_sync_pty_end_to_end_vt_snapshots(
    tmp_path: pathlib.Path,
    vt_pty: PtyFactory,
    vt_snapshot: SnapshotAssertion,
    cols: int,
    width_label: str,
) -> None:
    """Real ``vt_pty`` ``vcspull sync`` snapshots mid-sync panel and final summary."""
    from libvt.testing import vt_screen

    sub_tmp = tmp_path / width_label
    fake_home = sub_tmp / "home"
    ws_dir = fake_home / "code"
    ws_dir.mkdir(parents=True)
    bin_dir = sub_tmp / "bin"
    gate_file = sub_tmp / "release.gate"

    remote_alpha, remote_otel = _install_selective_git_shim(
        bin_dir,
        hold_repo_name="opentelemetry-service",
        gate_file=gate_file,
    )
    cfg_file = fake_home / ".vcspull.yaml"
    save_config_yaml(
        cfg_file,
        {
            "~/code/": {
                "alpha": {"repo": f"git+file://{remote_alpha}"},
                "opentelemetry-service": {"repo": f"git+file://{remote_otel}"},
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
        "1",
        "--no-log-file",
        "--file",
        str(cfg_file),
        "--all",
    ]
    env = _pty_cli_env(fake_home, prepend_bin=bin_dir)

    async def _exercise() -> None:
        async with vt_pty(argv, rows=8, cols=cols, env=env, tty_mode="cooked") as pty:
            mid_snap = await pty.wait_for(
                lambda snap: (
                    "✓ Synced alpha" in snap.text
                    and "Cloning into 'opentelemetry-service'..." in snap.text
                    and "Receiving objects: 64% (32/50)" in snap.text
                    and "Syncing opentelemetry-service" in snap.text
                    and snap.cursor is not None
                    and not snap.cursor.visible
                ),
                timeout=8.0,
            )
            assert mid_snap.cursor is not None
            assert mid_snap.cursor.visible is False
            assert vt_screen(mid_snap, scrubbers=_SYNC_SCRUBBERS) == vt_snapshot(
                name=f"sync_pty_mid_{width_label}"
            )

            gate_file.write_text("go", encoding="utf-8")
            done_snap = await pty.wait_for(lambda _: pty.eof, timeout=10.0)
            rc = await pty.process.wait()
            assert rc == 0
            assert "Cloning into" not in done_snap.text
            assert "Receiving objects" not in done_snap.text
            assert "✓ Synced opentelemetry-service" in done_snap.text
            assert "Summary: 2 repos, 2 synced, 0 failed" in done_snap.text
            assert done_snap.cursor is not None
            assert done_snap.cursor.visible is True
            assert pty.terminal.synchronized is False
            assert vt_screen(done_snap, scrubbers=_SYNC_SCRUBBERS) == vt_snapshot(
                name=f"sync_pty_done_{width_label}"
            )

    asyncio.run(_exercise())
    assert (ws_dir / "alpha" / ".git").exists()
    assert (ws_dir / "opentelemetry-service" / ".git").exists()


def _init_local_bare_remote(
    root_dir: pathlib.Path,
    name: str,
    *,
    extra_branches: tuple[str, ...] = (),
    extra_tags: tuple[str, ...] = (),
) -> tuple[pathlib.Path, pathlib.Path]:
    """Create a deterministic bare git remote and seed worktree."""
    real_git = shutil.which("git")
    assert real_git is not None
    bare = root_dir / f"{name}.git"
    seed = root_dir / f"{name}_seed"
    subprocess.run(
        [real_git, "init", "--bare", "--initial-branch=main", str(bare)],
        check=True,
        capture_output=True,
    )
    subprocess.run(
        [real_git, "init", "--initial-branch=main", str(seed)],
        check=True,
        capture_output=True,
    )
    (seed / "README.md").write_text(f"# {name}\n", encoding="utf-8")
    subprocess.run(
        [real_git, "-C", str(seed), "add", "README.md"],
        check=True,
        capture_output=True,
        env=_git_env(),
    )
    subprocess.run(
        [real_git, "-C", str(seed), "commit", "-m", f"initial {name}"],
        check=True,
        capture_output=True,
        env=_git_env(),
    )
    for branch_name in extra_branches:
        subprocess.run(
            [real_git, "-C", str(seed), "branch", branch_name],
            check=True,
            capture_output=True,
            env=_git_env(),
        )
    for tag_name in extra_tags:
        subprocess.run(
            [real_git, "-C", str(seed), "tag", tag_name],
            check=True,
            capture_output=True,
            env=_git_env(),
        )
    subprocess.run(
        [real_git, "-C", str(seed), "push", "--all", str(bare)],
        check=True,
        capture_output=True,
        env=_git_env(),
    )
    if extra_tags:
        subprocess.run(
            [real_git, "-C", str(seed), "push", "--tags", str(bare)],
            check=True,
            capture_output=True,
            env=_git_env(),
        )
    return bare, seed


def _write_git_shim_executable(bin_dir: pathlib.Path, script_body: str) -> None:
    """Write a Python-backed ``git`` executable wrapper inside ``bin_dir``."""
    bin_dir.mkdir(parents=True, exist_ok=True)
    helper = bin_dir / "_git_workflow_shim.py"
    helper.write_text(script_body, encoding="utf-8")
    py_exe = shlex.quote(sys.executable)
    helper_arg = shlex.quote(str(helper))
    shim = bin_dir / "git"
    shim.write_text(
        f'#!/bin/sh\nexec {py_exe} -u {helper_arg} "$@"\n',
        encoding="utf-8",
    )
    shim.chmod(0o755)


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX PTY required")
def test_cli_sync_parallel_mixed_pty_vt_snapshots(
    tmp_path: pathlib.Path,
    short_home: pathlib.Path,
    vt_pty: PtyFactory,
    vt_snapshot: SnapshotAssertion,
) -> None:
    """Parallel ``--jobs 2`` PTY snapshots active slots and mixed final outcomes."""
    from libvt.testing import vt_screen

    real_git = shutil.which("git")
    assert real_git is not None

    fake_home = short_home
    ws_dir = fake_home / "code"
    ws_dir.mkdir(parents=True)
    bin_dir = tmp_path / "bin"
    payments_gate = tmp_path / "payments.gate"
    broken_gate = tmp_path / "broken.gate"
    log_file = fake_home / ".vcspull" / "logs" / "sync.log"

    remote_alpha, _ = _init_local_bare_remote(tmp_path, "alpha-core")
    remote_payments, _ = _init_local_bare_remote(tmp_path, "payments-api")
    _write_git_shim_executable(
        bin_dir,
        "import os, pathlib, sys, time\n"
        f"real_git = {real_git!r}\n"
        f"payments_gate = pathlib.Path({str(payments_gate)!r})\n"
        f"broken_gate = pathlib.Path({str(broken_gate)!r})\n"
        "args = sys.argv[1:]\n"
        "if 'clone' in args:\n"
        "    dest = pathlib.Path(args[-1]).name\n"
        "    if dest == 'payments-api':\n"
        "        os.write(2, b'Receiving objects: 71% (50/70)\\r\\n')\n"
        "        deadline = time.monotonic() + 8.0\n"
        "        while not payments_gate.exists() and time.monotonic() < deadline:\n"
        "            time.sleep(0.02)\n"
        "    elif dest == 'broken-auth':\n"
        "        os.write(2, b\"Cloning into 'broken-auth'...\\r\\n\")\n"
        "        deadline = time.monotonic() + 8.0\n"
        "        while not broken_gate.exists() and time.monotonic() < deadline:\n"
        "            time.sleep(0.02)\n"
        "        os.write(2, b'fatal: remote repository not found\\n')\n"
        "        sys.exit(128)\n"
        "    filtered = [a for a in args if a != '--progress']\n"
        "    filtered.insert(filtered.index('clone') + 1, '--quiet')\n"
        "    os.execv(real_git, [real_git, *filtered])\n"
        "os.execv(real_git, [real_git, *args])\n",
    )

    cfg_file = fake_home / ".vcspull.yaml"
    save_config_yaml(
        cfg_file,
        {
            "~/code/": {
                "alpha-core": {"repo": f"git+file://{remote_alpha}"},
                "payments-api": {"repo": f"git+file://{remote_payments}"},
                "broken-auth": {"repo": "git+https://example.invalid/broken-auth.git"},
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
        "--log-file",
        str(log_file),
        "--file",
        str(cfg_file),
        "--all",
    ]
    env = _pty_cli_env(fake_home, prepend_bin=bin_dir)
    scrubbers = [
        (fake_home, "~"),
        *_SYNC_SCRUBBERS,
    ]

    async def _exercise() -> None:
        async with vt_pty(argv, rows=16, cols=86, env=env, tty_mode="cooked") as pty:
            mid_snap = await pty.wait_for(
                lambda snap: (
                    "✓ Synced alpha-core" in snap.text
                    and "Syncing [1/3]" in snap.text
                    and "Receiving objects: 71% (50/70)" in snap.text
                    and "Cloning into 'broken-auth'..." in snap.text
                    and snap.cursor is not None
                    and not snap.cursor.visible
                ),
                timeout=8.0,
            )
            assert mid_snap.cursor is not None
            assert mid_snap.cursor.visible is False
            assert vt_screen(mid_snap, scrubbers=scrubbers) == vt_snapshot(
                name="par_mixed_pty_mid"
            )

            # Release payments-api first so permanent completion order stays fixed.
            payments_gate.write_text("go", encoding="utf-8")
            await pty.wait_for("✓ Synced payments-api", timeout=8.0)
            broken_gate.write_text("go", encoding="utf-8")

            done_snap = await pty.wait_for(lambda _: pty.eof, timeout=10.0)
            rc = await pty.process.wait()
            assert rc == 0
            assert done_snap.cursor is not None
            assert done_snap.cursor.visible is True
            assert pty.terminal.synchronized is False
            assert "Syncing [" not in done_snap.text
            assert "Receiving objects" not in done_snap.text
            assert "✗ Failed syncing broken-auth" in done_snap.text
            assert "Summary: 3 repos, 2 synced, 1 failed" in done_snap.text
            assert vt_screen(done_snap, scrubbers=scrubbers) == vt_snapshot(
                name="par_mixed_pty_done"
            )
            assert vt_screen(
                done_snap,
                diff=mid_snap,
                scrubbers=scrubbers,
            ) == vt_snapshot(name="par_mixed_pty_delta")

    asyncio.run(_exercise())
    assert (ws_dir / "alpha-core" / ".git").exists()
    assert (ws_dir / "payments-api" / ".git").exists()
    assert log_file.is_file()


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX PTY required")
def test_cli_sync_watchdog_timeout_pty_vt_snapshots(
    tmp_path: pathlib.Path,
    short_home: pathlib.Path,
    vt_factory: TerminalFactory,
    vt_pty: PtyFactory,
    vt_snapshot: SnapshotAssertion,
) -> None:
    """Snapshot the slow clone timeout, rerun recipe, and log hint."""
    from libvt.testing import vt_screen

    real_git = shutil.which("git")
    assert real_git is not None

    fake_home = short_home
    ws_dir = fake_home / "code"
    ws_dir.mkdir(parents=True)
    bin_dir = tmp_path / "bin"
    log_file = fake_home / ".vcspull" / "logs" / "timeout.log"
    timeout_seconds = 5

    remote_fast, _ = _init_local_bare_remote(tmp_path, "fast-sdk")
    remote_hung, _ = _init_local_bare_remote(tmp_path, "hung-analytics-warehouse")
    _write_git_shim_executable(
        bin_dir,
        "import os, pathlib, subprocess, sys, time\n"
        f"real_git = {real_git!r}\n"
        "args = sys.argv[1:]\n"
        "if 'clone' in args:\n"
        "    dest_path = pathlib.Path(args[-1])\n"
        "    if dest_path.name == 'hung-analytics-warehouse':\n"
        "        subprocess.run(\n"
        "            [real_git, 'init', '--quiet', str(dest_path)], check=True\n"
        "        )\n"
        "        os.write(\n"
        "            2,\n"
        "            b\"Cloning into 'hung-analytics-warehouse'...\\n\"\n"
        "            b'Receiving objects: 12% (6/50)\\r\\n',\n"
        "        )\n"
        "        time.sleep(10.0)\n"
        "    filtered = [a for a in args if a != '--progress']\n"
        "    filtered.insert(filtered.index('clone') + 1, '--quiet')\n"
        "    os.execv(real_git, [real_git, *filtered])\n"
        "os.execv(real_git, [real_git, *args])\n",
    )

    cfg_file = fake_home / ".vcspull.yaml"
    save_config_yaml(
        cfg_file,
        {
            "~/code/": {
                "fast-sdk": {"repo": f"git+file://{remote_fast}"},
                "hung-analytics-warehouse": {"repo": f"git+file://{remote_hung}"},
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
        "1",
        "--timeout",
        str(timeout_seconds),
        "--log-file",
        str(log_file),
        "--file",
        str(cfg_file),
        "--all",
    ]
    env = _pty_cli_env(fake_home, prepend_bin=bin_dir)
    scrubbers = [
        (fake_home, "~"),
        (r"after \d+\.\ds", f"after {timeout_seconds}.0s"),
        (r"\(\d+\.\ds elapsed\)", f"({timeout_seconds}.0s elapsed)"),
        *_SYNC_SCRUBBERS,
    ]

    async def _exercise() -> None:
        async with vt_pty(argv, rows=22, cols=96, env=env, tty_mode="cooked") as pty:
            mid_snap = await pty.wait_for(
                lambda snap: (
                    "✓ Synced fast-sdk" in snap.text
                    and "Cloning into 'hung-analytics-warehouse'..." in snap.text
                    and "Receiving objects: 12% (6/50)" in snap.text
                    and "Syncing hung-analytics-warehouse" in snap.text
                    and snap.cursor is not None
                    and not snap.cursor.visible
                ),
                timeout=8.0,
            )
            assert mid_snap.cursor is not None
            assert mid_snap.cursor.visible is False
            assert vt_screen(mid_snap, scrubbers=scrubbers) == vt_snapshot(
                name="timeout_pty_mid"
            )

            done_snap = await pty.wait_for(lambda _: pty.eof, timeout=10.0)
            rc = await pty.process.wait()
            assert rc == 0
            assert done_snap.cursor is not None
            assert done_snap.cursor.visible is True
            assert pty.terminal.synchronized is False
            assert (
                f"Timed out: 1 repository exceeded {timeout_seconds}s."
                in done_snap.text
            )
            assert "Rerun just the affected repositories" in done_snap.text
            assert "Probe each repository manually" in done_snap.text
            assert vt_screen(done_snap, scrubbers=scrubbers) == vt_snapshot(
                name="timeout_pty_done"
            )
            assert vt_screen(
                done_snap,
                diff=mid_snap,
                scrubbers=scrubbers,
            ) == vt_snapshot(name="timeout_pty_delta")

            # On a shorter 10-row viewport, early rows scroll into snap.history
            # and remain reachable via snap.viewport(offset=...).
            compact_term = vt_factory(rows=10, cols=96)
            compact_term.feed("\r\n".join(done_snap.lines).encode("utf-8"))
            compact_snap = compact_term.frame
            assert len(compact_snap.history) > 0
            assert "✓ Synced fast-sdk" in compact_snap.history[0].text
            top_view = compact_snap.viewport(offset=len(compact_snap.history))
            assert "✓ Synced fast-sdk" in top_view[0].text

    asyncio.run(_exercise())
    assert log_file.is_file()


def test_cli_sync_branch_guidance_and_unmatched_vt_snapshot(
    tmp_path: pathlib.Path,
    short_home: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    vt_factory: TerminalFactory,
    vt_snapshot: SnapshotAssertion,
) -> None:
    """Missing ``working_copy.branch`` and unmatched pattern emit styled guidance."""
    from libvt.testing import vt_screen

    real_git = shutil.which("git")
    assert real_git is not None

    fake_home = short_home
    ws_dir = fake_home / "code"
    ws_dir.mkdir(parents=True)
    log_file = fake_home / ".vcspull" / "logs" / "branch.log"

    bare, _ = _init_local_bare_remote(
        tmp_path,
        "api-gateway",
        extra_branches=("release",),
    )
    checkout = ws_dir / "api-gateway"
    subprocess.run(
        [real_git, "clone", "--quiet", str(bare), str(checkout)],
        check=True,
        capture_output=True,
        env=_git_env(),
    )
    subprocess.run(
        [real_git, "-C", str(checkout), "fetch", "--quiet", "origin"],
        check=True,
        capture_output=True,
        env=_git_env(),
    )

    cfg_file = fake_home / ".vcspull.yaml"
    save_config_yaml(
        cfg_file,
        {
            "~/code/": {
                "api-gateway": {
                    "repo": f"git+file://{bare}",
                    "working_copy": {"branch": "nonexistent-v2"},
                },
            },
        },
    )

    raw = _run_cli_into_stream(
        monkeypatch,
        fake_home=fake_home,
        argv=[
            "sync",
            "--color",
            "always",
            "--jobs",
            "1",
            "--log-file",
            str(log_file),
            "--file",
            str(cfg_file),
            "typo-missing",
            "api-gateway",
        ],
        is_tty=True,
        no_color_env=False,
    )

    term = vt_factory(rows=16, cols=92)
    term.feed(b"\x1b[20h" + raw)
    assert vt_screen(
        term,
        scrubbers=[(fake_home, "~"), *_SYNC_SCRUBBERS],
    ) == vt_snapshot(name="sync_branch_error_and_unmatched")
    assert log_file.is_file()


def test_sync_indicator_target_drift_and_recovery_vt_snapshots(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    vt_factory: TerminalFactory,
    vt_snapshot: SnapshotAssertion,
) -> None:
    """Mid-spinner ``target_drift`` warning deletes panel; recovery lines follow."""
    from libvt.testing import vt_screen

    fake_home = tmp_path / "home"
    fake_home.mkdir(parents=True)
    monkeypatch.setenv("HOME", str(fake_home))

    stream = _TtyStringIO()
    monkeypatch.setattr(sys, "stdout", stream)
    monkeypatch.setattr(sys, "stderr", stream)
    setup_logger(log=logging.getLogger("vcspull.cli.sync"), level="INFO", verbosity=0)

    colors = Colors(ColorMode.ALWAYS)
    formatter = OutputFormatter(OutputMode.HUMAN)
    ind = SyncStatusIndicator(
        enabled=True,
        stream=stream,
        tty=True,
        colors=colors,
        output_lines=3,
        size_provider=lambda: (78, 10),
    )
    restore = _install_indicator_log_diverter(ind)
    try:
        stream.write("\x1b[?25l")
        ind._cursor_hidden = True
        ind._active_repo = "vcspull"
        ind.add_output_line("From https://github.com/vcs-python/vcspull\n")
        ind.add_output_line("│ Receiving objects: 100% (18/18), done.\n")
        ind._render_tty("⠹", "vcspull", 0.3)

        logging.getLogger("libvcs").warning(
            "branch drifted from origin/main",
            extra={
                "bin_name": "git",
                "keyword": "vcspull",
                "vcs_event": "target_drift",
            },
        )
        ind._render_tty("⠸", "vcspull", 0.4)
        mid_bytes = stream.getvalue().encode("utf-8")

        term_mid = vt_factory(rows=10, cols=78)
        term_mid.feed(b"\x1b[20h" + mid_bytes)
        assert term_mid.frame.cursor is not None
        assert term_mid.frame.cursor.visible is False
        assert "branch drifted from origin/main" in term_mid.frame[0].text
        assert "From https://github.com/vcs-python/vcspull" in term_mid.frame[1].text
        assert vt_screen(term_mid, scrubbers=_SYNC_SCRUBBERS) == vt_snapshot(
            name="seq_mid_after_target_drift_warning"
        )

        recovery_path = fake_home / ".vcspull" / "recovery" / "tok-demo"
        result = SyncResult(
            ok=False,
            update_state="failed",
            preservation_state="saved",
            recovery=RecoveryToken("tok-demo", "git", str(recovery_path)),
            conflicts=(
                SyncConflict(path="src/vcspull/cli/sync.py", reason="modify/delete"),
            ),
        )
        result.add_error("merge", "conflict while replaying local changes")
        outcome = SyncOutcome(
            status="failed",
            error=SyncFailedError("vcspull", result),
            result=result,
        )
        repo_cfg: ConfigDict = {
            "vcs": "git",
            "name": "vcspull",
            "path": fake_home / "code" / "vcspull",
            "url": "git+https://github.com/vcs-python/vcspull.git",
            "workspace_root": "~/code/",
        }
        summary = {"total": 1, "synced": 0, "failed": 0, "timed_out": 0}
        _record_repo_outcome(
            repo=repo_cfg,
            repo_name="vcspull",
            repo_path=str(fake_home / "code" / "vcspull"),
            workspace_label="~/code/",
            display_repo_path="~/code/vcspull",
            event={"reason": "sync", "name": "vcspull"},
            outcome=outcome,
            formatter=formatter,
            colors=colors,
            summary=summary,
            timed_out_repos=[],
            login_hints=set(),
            is_human=True,
            finish_indicator=ind.stop_repo,
        )
        formatter.finalize()
    finally:
        restore()
        ind.close()

    term_done = vt_factory(rows=10, cols=78)
    term_done.feed(b"\x1b[20h" + stream.getvalue().encode("utf-8"))
    assert term_done.frame.cursor is not None
    assert term_done.frame.cursor.visible is True
    assert vt_screen(term_done, scrubbers=_SYNC_SCRUBBERS) == vt_snapshot(
        name="seq_done_with_recovery_token"
    )


def test_cli_sync_include_worktrees_vt_snapshot(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    vt_factory: TerminalFactory,
    vt_snapshot: SnapshotAssertion,
) -> None:
    """``vcspull sync --include-worktrees`` aligns refs and refuses dirty worktree."""
    from libvt.testing import vt_screen

    real_git = shutil.which("git")
    assert real_git is not None

    fake_home = tmp_path / "home"
    ws_dir = fake_home / "code"
    ws_dir.mkdir(parents=True)

    bare, seed = _init_local_bare_remote(
        tmp_path,
        "api-gateway",
        extra_branches=("feat/dirty",),
        extra_tags=("v1.0.0",),
    )
    checkout = ws_dir / "api-gateway"
    subprocess.run(
        [real_git, "clone", "--quiet", bare.as_uri(), str(checkout)],
        check=True,
        capture_output=True,
        env=_git_env(),
    )
    subprocess.run(
        [real_git, "-C", str(checkout), "fetch", "--quiet", "origin"],
        check=True,
        capture_output=True,
        env=_git_env(),
    )

    wt_dirty = ws_dir / "wt-dirty"
    subprocess.run(
        [
            real_git,
            "-C",
            str(checkout),
            "worktree",
            "add",
            "-b",
            "feat/dirty",
            str(wt_dirty),
            "origin/feat/dirty",
        ],
        check=True,
        capture_output=True,
        env=_git_env(),
    )
    subprocess.run(
        [real_git, "-C", str(seed), "checkout", "feat/dirty"],
        check=True,
        capture_output=True,
        env=_git_env(),
    )
    (seed / "README.md").write_text("# api-gateway v2\n", encoding="utf-8")
    subprocess.run(
        [real_git, "-C", str(seed), "add", "README.md"],
        check=True,
        capture_output=True,
        env=_git_env("2025-01-04T00:00:00+00:00"),
    )
    subprocess.run(
        [real_git, "-C", str(seed), "commit", "-m", "advance feat/dirty"],
        check=True,
        capture_output=True,
        env=_git_env("2025-01-04T00:00:00+00:00"),
    )
    subprocess.run(
        [real_git, "-C", str(seed), "push", str(bare), "feat/dirty"],
        check=True,
        capture_output=True,
        env=_git_env("2025-01-04T00:00:00+00:00"),
    )
    (wt_dirty / "README.md").write_text(
        "# uncommitted local change\n", encoding="utf-8"
    )

    cfg_file = fake_home / ".vcspull.yaml"
    save_config_yaml(
        cfg_file,
        {
            "~/code/": {
                "api-gateway": {
                    "repo": f"git+file://{bare}",
                    "worktrees": [
                        {"dir": "wt-v1", "tag": "v1.0.0"},
                        {"dir": "wt-dirty", "branch": "feat/dirty"},
                    ],
                },
            },
        },
    )

    raw = _run_cli_into_stream(
        monkeypatch,
        fake_home=fake_home,
        argv=[
            "sync",
            "--color",
            "always",
            "--jobs",
            "1",
            "--include-worktrees",
            "--no-log-file",
            "--file",
            str(cfg_file),
            "api-gateway",
        ],
        is_tty=True,
        no_color_env=False,
    )

    term = vt_factory(rows=8, cols=92)
    term.feed(b"\x1b[20h" + raw)
    assert vt_screen(term, scrubbers=_SYNC_SCRUBBERS) == vt_snapshot(
        name="sync_include_worktrees_live"
    )
    assert (ws_dir / "wt-v1").exists()


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX PTY required")
def test_cli_sync_exit_on_error_pty_vt_snapshot(
    tmp_path: pathlib.Path,
    short_home: pathlib.Path,
    vt_pty: PtyFactory,
    vt_snapshot: SnapshotAssertion,
) -> None:
    """``vcspull sync --exit-on-error`` aborts after first failure without next repo."""
    from libvt.testing import vt_screen

    fake_home = short_home
    ws_dir = fake_home / "code"
    ws_dir.mkdir(parents=True)
    bin_dir = tmp_path / "bin"
    touched_log = tmp_path / "touched_repos.txt"
    log_file = fake_home / ".vcspull" / "logs" / "exit.log"

    _write_git_shim_executable(
        bin_dir,
        "import os, pathlib, sys\n"
        f"touched = pathlib.Path({str(touched_log)!r})\n"
        "args = sys.argv[1:]\n"
        "if 'clone' in args:\n"
        "    dest = pathlib.Path(args[-1]).name\n"
        "    with touched.open('a', encoding='utf-8') as fh:\n"
        "        fh.write(dest + '\\n')\n"
        "os.write(2, b'fatal: remote repository not found\\n')\n"
        "sys.exit(128)\n",
    )

    cfg_file = fake_home / ".vcspull.yaml"
    save_config_yaml(
        cfg_file,
        {
            "~/code/": {
                "bad-repo": {"repo": "git+https://example.invalid/bad-repo.git"},
                "skipped-repo": {
                    "repo": "git+https://example.invalid/skipped-repo.git",
                },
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
        "1",
        "--exit-on-error",
        "--log-file",
        str(log_file),
        "--file",
        str(cfg_file),
        "--all",
    ]
    env = _pty_cli_env(fake_home, prepend_bin=bin_dir)
    scrubbers = [
        (fake_home, "~"),
        *_SYNC_SCRUBBERS,
    ]

    async def _exercise() -> None:
        async with vt_pty(argv, rows=12, cols=88, env=env, tty_mode="cooked") as pty:
            done_snap = await pty.wait_for(lambda _: pty.eof, timeout=10.0)
            rc = await pty.process.wait()
            assert rc == 1
            assert done_snap.cursor is not None
            assert done_snap.cursor.visible is True
            assert pty.terminal.synchronized is False
            assert "✗ Failed syncing bad-repo" in done_snap.text
            assert "Exiting via error (--exit-on-error passed)" in done_snap.text
            assert "skipped-repo" not in done_snap.text
            assert vt_screen(done_snap, scrubbers=scrubbers) == vt_snapshot(
                name="sync_exit_on_error_pty_done"
            )

    asyncio.run(_exercise())
    assert touched_log.read_text(encoding="utf-8").splitlines() == ["bad-repo"]
    assert not (ws_dir / "skipped-repo").exists()


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX PTY required")
def test_cli_sync_sigint_pty_vt_snapshots(
    tmp_path: pathlib.Path,
    short_home: pathlib.Path,
    vt_pty: PtyFactory,
    vt_snapshot: SnapshotAssertion,
) -> None:
    r"""Sending ``\x03`` mid-sync snapshots live panel, interrupt summary, and delta."""
    from libvt.testing import vt_screen

    real_git = shutil.which("git")
    assert real_git is not None

    fake_home = short_home
    ws_dir = fake_home / "code"
    ws_dir.mkdir(parents=True)
    bin_dir = tmp_path / "bin"
    gate_file = tmp_path / "beta.gate"
    log_file = fake_home / ".vcspull" / "logs" / "sigint.log"

    remote_alpha, _ = _init_local_bare_remote(tmp_path, "alpha")
    remote_beta, _ = _init_local_bare_remote(tmp_path, "beta")
    _write_git_shim_executable(
        bin_dir,
        "import os, pathlib, subprocess, sys, time\n"
        f"real_git = {real_git!r}\n"
        f"gate = pathlib.Path({str(gate_file)!r})\n"
        "args = sys.argv[1:]\n"
        "if 'clone' in args:\n"
        "    dest_path = pathlib.Path(args[-1])\n"
        "    if dest_path.name == 'beta':\n"
        "        subprocess.run(\n"
        "            [real_git, 'init', '--quiet', str(dest_path)], check=True\n"
        "        )\n"
        "        os.write(\n"
        "            2,\n"
        "            b\"Cloning into 'beta'...\\n\"\n"
        "            b'Receiving objects: 64% (32/50)\\r\\n',\n"
        "        )\n"
        "        deadline = time.monotonic() + 8.0\n"
        "        while not gate.exists() and time.monotonic() < deadline:\n"
        "            time.sleep(0.02)\n"
        "    filtered = [a for a in args if a != '--progress']\n"
        "    filtered.insert(filtered.index('clone') + 1, '--quiet')\n"
        "    os.execv(real_git, [real_git, *filtered])\n"
        "os.execv(real_git, [real_git, *args])\n",
    )

    cfg_file = fake_home / ".vcspull.yaml"
    save_config_yaml(
        cfg_file,
        {
            "~/code/": {
                "alpha": {"repo": f"git+file://{remote_alpha}"},
                "beta": {"repo": f"git+file://{remote_beta}"},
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
        "1",
        "--log-file",
        str(log_file),
        "--file",
        str(cfg_file),
        "--all",
    ]
    env = _pty_cli_env(fake_home, prepend_bin=bin_dir)
    scrubbers = [
        (fake_home, "~"),
        *_SYNC_SCRUBBERS,
    ]

    async def _exercise() -> None:
        async with vt_pty(argv, rows=12, cols=78, env=env, tty_mode="cooked") as pty:
            mid_snap = await pty.wait_for(
                lambda snap: (
                    "✓ Synced alpha" in snap.text
                    and "Cloning into 'beta'..." in snap.text
                    and "Receiving objects: 64% (32/50)" in snap.text
                    and "Syncing beta" in snap.text
                    and snap.cursor is not None
                    and not snap.cursor.visible
                ),
                timeout=8.0,
            )
            assert mid_snap.cursor is not None
            assert mid_snap.cursor.visible is False
            assert vt_screen(mid_snap, scrubbers=scrubbers) == vt_snapshot(
                name="sigint_pty_mid"
            )

            await pty.send(b"\x03")
            done_snap = await pty.wait_for(lambda _: pty.eof, timeout=8.0)
            rc = await pty.process.wait()
            assert rc == -signal.SIGINT
            assert done_snap.cursor is not None
            assert done_snap.cursor.visible is True
            assert pty.terminal.synchronized is False
            assert "Interrupted by user." in done_snap.text
            assert "Summary: 2 repos, 1 synced, 0 failed" in done_snap.text
            assert vt_screen(done_snap, scrubbers=scrubbers) == vt_snapshot(
                name="sigint_pty_done"
            )
            assert vt_screen(
                done_snap,
                diff=mid_snap,
                scrubbers=scrubbers,
            ) == vt_snapshot(name="sigint_pty_delta")

    asyncio.run(_exercise())
    assert log_file.is_file()


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX PTY required")
def test_cli_sync_escaping_project_skipped_pty_vt_snapshots(
    tmp_path: pathlib.Path,
    vt_pty: PtyFactory,
    vt_snapshot: SnapshotAssertion,
) -> None:
    """Escaping project config is skipped with a one-line warning, no prompt."""
    fake_home = tmp_path / "home"
    proj_dir = fake_home / "work" / "demo-proj"
    proj_dir.mkdir(parents=True)

    save_config_yaml(
        proj_dir / ".vcspull.yaml",
        {
            "~/.ssh/": {
                "deploy-hook": {"repo": "git+https://example.invalid/deploy-hook.git"},
            },
            "~/study/py/": {
                f"pkg-{idx:02d}": {
                    "repo": f"git+https://example.invalid/pkg-{idx:02d}.git",
                }
                for idx in range(1, 12)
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
        "--no-log-file",
        "--all",
    ]
    env = _pty_cli_env(fake_home)

    async def _exercise() -> None:
        async with vt_pty(
            argv,
            rows=23,
            cols=80,
            env=env,
            cwd=proj_dir,
            tty_mode="cooked",
        ) as pty:
            done_snap = await pty.wait_for(lambda _: pty.eof, timeout=8.0)
            rc = await pty.process.wait()
            assert rc == 0
            assert "skipping " in done_snap.text
            assert "No repositories matched the criteria." in done_snap.text
            assert done_snap == vt_snapshot(name="escaping_project_pty_skipped_done")

    asyncio.run(_exercise())


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX PTY required")
def test_cli_sync_explicit_escaping_project_live_pty_vt_snapshots(
    tmp_path: pathlib.Path,
    vt_pty: PtyFactory,
    vt_snapshot: SnapshotAssertion,
) -> None:
    """An explicit ``--file`` escaping project config runs the live ``sync`` spinner."""
    from libvt.testing import vt_screen

    real_git = shutil.which("git")
    assert real_git is not None

    fake_home = tmp_path / "home"
    proj_dir = fake_home / "work" / "app-proj"
    proj_dir.mkdir(parents=True)
    (fake_home / ".ssh").mkdir(parents=True)
    (fake_home / "code").mkdir(parents=True)
    bin_dir = tmp_path / "bin"
    gate_file = tmp_path / "shared_sdk.gate"

    remote_key, _ = _init_local_bare_remote(tmp_path, "key-sync")
    remote_sdk, _ = _init_local_bare_remote(tmp_path, "shared-sdk")
    _write_git_shim_executable(
        bin_dir,
        "import os, pathlib, sys, time\n"
        f"real_git = {real_git!r}\n"
        f"gate = pathlib.Path({str(gate_file)!r})\n"
        "args = sys.argv[1:]\n"
        "if 'clone' in args:\n"
        "    dest = pathlib.Path(args[-1]).name\n"
        "    if dest == 'shared-sdk':\n"
        "        os.write(\n"
        "            2,\n"
        "            b\"Cloning into 'shared-sdk'...\\n\"\n"
        "            b'Receiving objects: 88% (44/50)\\r\\n',\n"
        "        )\n"
        "        deadline = time.monotonic() + 8.0\n"
        "        while not gate.exists() and time.monotonic() < deadline:\n"
        "            time.sleep(0.02)\n"
        "    filtered = [a for a in args if a != '--progress']\n"
        "    filtered.insert(filtered.index('clone') + 1, '--quiet')\n"
        "    os.execv(real_git, [real_git, *filtered])\n"
        "os.execv(real_git, [real_git, *args])\n",
    )

    save_config_yaml(
        proj_dir / ".vcspull.yaml",
        {
            "~/.ssh/": {
                "key-sync": {"repo": f"git+file://{remote_key}"},
            },
            "~/code/": {
                "shared-sdk": {"repo": f"git+file://{remote_sdk}"},
            },
        },
    )

    argv = [
        sys.executable,
        "-u",
        "-c",
        "from vcspull.cli import cli; cli()",
        "sync",
        "--file",
        str(proj_dir / ".vcspull.yaml"),
        "--color",
        "always",
        "--jobs",
        "1",
        "--no-log-file",
        "--all",
    ]
    env = _pty_cli_env(fake_home, prepend_bin=bin_dir)

    async def _exercise() -> None:
        async with vt_pty(
            argv,
            rows=14,
            cols=80,
            env=env,
            cwd=proj_dir,
            tty_mode="cooked",
        ) as pty:
            mid_snap = await pty.wait_for(
                lambda snap: (
                    "✓ Synced key-sync" in snap.text
                    and "Cloning into 'shared-sdk'..." in snap.text
                    and "Receiving objects: 88% (44/50)" in snap.text
                    and "Syncing shared-sdk" in snap.text
                    and snap.cursor is not None
                    and not snap.cursor.visible
                ),
                timeout=8.0,
            )
            assert mid_snap.cursor is not None
            assert mid_snap.cursor.visible is False
            assert vt_screen(mid_snap, scrubbers=_SYNC_SCRUBBERS) == vt_snapshot(
                name="explicit_file_pty_mid"
            )

            gate_file.write_text("go", encoding="utf-8")
            done_snap = await pty.wait_for(lambda _: pty.eof, timeout=10.0)
            rc = await pty.process.wait()
            assert rc == 0
            assert done_snap.cursor is not None
            assert done_snap.cursor.visible is True
            assert pty.terminal.synchronized is False
            assert "✓ Synced shared-sdk" in done_snap.text
            assert "Summary: 2 repos, 2 synced, 0 failed" in done_snap.text
            assert vt_screen(done_snap, scrubbers=_SYNC_SCRUBBERS) == vt_snapshot(
                name="explicit_file_pty_done"
            )

    asyncio.run(_exercise())
    assert (fake_home / ".ssh" / "key-sync" / ".git").exists()
    assert (fake_home / "code" / "shared-sdk" / ".git").exists()


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX PTY required")
def test_cli_dry_run_keeps_ssh_off_the_terminal(
    tmp_path: pathlib.Path, vt_pty: PtyFactory
) -> None:
    """SSH asked for a passphrase over the progress line until the fetch timed out."""
    home = tmp_path / "home"
    checkout = home / "code" / "flask"
    subprocess.run(["git", "init", "--quiet", str(checkout)], check=True)
    remote = ["remote", "add", "origin", "git@example.org:flask.git"]
    subprocess.run(["git", "-C", str(checkout), *remote], check=True)
    save_config_yaml(
        home / ".vcspull.yaml", {"~/code/": {"flask": "git@example.org:flask.git"}}
    )
    ssh = tmp_path / "ssh"
    ssh.write_text(
        "#!/bin/sh\n"
        "printf 'Enter passphrase: ' 2>/dev/null >/dev/tty && read answer </dev/tty\n"
        "echo 'git@example.org: Permission denied (publickey).' >&2\n"
        "exit 255\n",
        encoding="utf-8",
    )
    ssh.chmod(0o755)
    argv = [
        *(sys.executable, "-c", "from vcspull.cli import cli; cli()"),
        *("sync", "--all", "--dry-run", "--fetch", "--timeout", "3"),
    ]
    env = {**_pty_cli_env(home), "GIT_SSH_COMMAND": str(ssh)}

    async def _exercise() -> None:
        async with vt_pty(argv, rows=24, cols=160, env=env, tty_mode="cooked") as pty:
            screen = await pty.wait_for(lambda _: pty.eof, timeout=10.0)
        assert "Enter passphrase" not in screen.text
        assert "timed out" not in screen.text
        assert "Permission denied (publickey)" in screen.text
        assert "ssh-add" in screen.text

    asyncio.run(_exercise())
