"""Record what each page example leaves on a terminal, for the pages to colour.

``docs/_ext/vcspull_frames.py`` reads the snapshots of this module.
"""

from __future__ import annotations

import asyncio
import importlib.util
import os
import pathlib
import shlex
import sys
import typing as t

import pytest
from test_page_examples import EXAMPLES, RUN, Example, _write

if t.TYPE_CHECKING:
    from libvt.contrib.pytest import PtyFactory
    from syrupy.assertion import SnapshotAssertion

pytestmark = [
    pytest.mark.skipif(
        importlib.util.find_spec("libvt") is None,
        reason="requires libvt[pytest,syrupy] on Python >= 3.12",
    ),
    pytest.mark.skipif(sys.platform == "win32", reason="POSIX PTY required"),
]

docs_ext_path = pathlib.Path(__file__).parents[2] / "docs" / "_ext"
if str(docs_ext_path) not in sys.path:
    sys.path.insert(0, str(docs_ext_path))

# Wider than the lines on a page, which a pipe does not wrap either.
COLS = 200


@pytest.mark.parametrize(
    list(Example._fields), EXAMPLES, ids=[example.test_id for example in EXAMPLES]
)
def test_page_example_frame(
    test_id: str,
    files: dict[str, str],
    cwd: str,
    command: str,
    output: str,
    tmp_path: pathlib.Path,
    vt_pty: PtyFactory,
    vt_snapshot: SnapshotAssertion,
) -> None:
    """Each command leaves its line and the page's output on a terminal."""
    from libvt.testing import serialize_vt_snapshot
    from vcspull_frames import parse_frame

    _write(files, tmp_path)

    words = shlex.split(command)
    program = words.index("vcspull")
    typed = [f"$ {command}"] if cwd == "~" else [f"$ cd {cwd}", f"$ {command}"]
    shown = f"print({chr(10).join(typed)!r})\n"
    argv = [sys.executable, "-c", shown + RUN, *words[program + 1 :]]
    env = {
        **{
            key: value
            for key, value in os.environ.items()
            if not key.startswith("VCSPULL_")
            and key not in {"NO_COLOR", "FORCE_COLOR", "COLUMNS", "LINES"}
        },
        "HOME": str(tmp_path),
        "XDG_CONFIG_HOME": str(tmp_path / ".config"),
        "TERM": "xterm-256color",
        **dict(word.split("=", 1) for word in words[:program]),
    }
    where = tmp_path / cwd.removeprefix("~").lstrip("/")
    rows = len(typed) + output.count("\n") + 2

    async def record() -> None:
        async with vt_pty(
            argv, rows=rows, cols=COLS, env=env, cwd=where, tty_mode="cooked"
        ) as pty:
            await pty.wait_for(lambda _: pty.eof, timeout=30.0)
            await pty.process.wait()
            frame = parse_frame(serialize_vt_snapshot(pty.terminal))
            assert frame is not None, "a character is not one column wide"
            assert frame.lines == (*typed, *output.rstrip("\n").split("\n"))
            assert pty.terminal == vt_snapshot

    asyncio.run(record())
