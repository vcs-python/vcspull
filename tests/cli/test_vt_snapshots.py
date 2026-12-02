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
import subprocess
import sys
import time
import types
import typing as t

import pytest

from vcspull.cli import SYNC_DESCRIPTION, cli
from vcspull.cli._colors import ColorMode, Colors, get_color_mode
from vcspull.cli._formatter import VcspullHelpFormatter
from vcspull.cli._progress import SyncStatusIndicator, _SlotState
from vcspull.cli.sync import create_sync_subparser
from vcspull.config import save_config_yaml
from vcspull.log import SimpleLogFormatter, get_cli_logger_names, setup_logger

if t.TYPE_CHECKING:
    from libvt.pytest_plugin import PtyFactory, TerminalFactory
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


@pytest.fixture(autouse=True)
def _reset_cli_loggers() -> t.Iterator[None]:
    """Reset ``vcspull`` and ``libvcs`` logger handlers around each test."""
    managed = [
        "",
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
    if no_color_env:
        monkeypatch.setenv("NO_COLOR", "1")
    else:
        monkeypatch.delenv("NO_COLOR", raising=False)
    monkeypatch.delenv("FORCE_COLOR", raising=False)

    stream: io.StringIO = _TtyStringIO() if is_tty else io.StringIO()
    monkeypatch.setattr(sys, "stdout", stream)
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
    assert term_mid.committed.cursor.visible is False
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
    assert term_done.committed.cursor.visible is True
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
    assert term_mid.committed.cursor.visible is False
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
    assert term_done.committed.cursor.visible is True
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
    assert ("\nstyles:\n" in rendered) is expect_styles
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
    assert ("\nstyles:\n" in rendered) is expect_styles
    assert term == vt_snapshot


def test_cli_status_concurrent_tty_progress_vt_snapshot(
    workspace_seed_dir: pathlib.Path,
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    vt_factory: TerminalFactory,
    vt_snapshot: SnapshotAssertion,
) -> None:
    """Concurrent ``vcspull status --detailed`` on a TTY renders ``Progress:`` row."""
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
    assert "Progress: 1/1" in term.committed[0].text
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
    assert ("\nstyles:\n" in rendered) is expect_styles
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
    assert ("\nstyles:\n" in rendered) is expect_styles
    if expect_styles:
        assert "r0[2..9]: fg=cyan" in rendered
        assert "r0[9..13]: fg=magenta" in rendered
        assert "r0[13..23]: fg=cyan" in rendered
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
    assert ("\nstyles:\n" in rendered) is expect_styles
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
    assert ("\nstyles:\n" in rendered) is themed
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
                    and not snap.cursor.visible
                ),
                timeout=8.0,
            )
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
            assert done_snap.cursor.visible is True
            assert pty.terminal.synchronized is False
            assert vt_screen(done_snap, scrubbers=_SYNC_SCRUBBERS) == vt_snapshot(
                name=f"sync_pty_done_{width_label}"
            )

    asyncio.run(_exercise())
    assert (ws_dir / "alpha" / ".git").exists()
    assert (ws_dir / "opentelemetry-service" / ".git").exists()
