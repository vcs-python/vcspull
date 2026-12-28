"""Record what each page example leaves on a terminal, for the pages to colour.

``docs/_ext/vcspull_frames.py`` reads the snapshots of this module.
"""

from __future__ import annotations

import asyncio
import importlib.util
import pathlib
import sys
import typing as t

import pytest
from test_page_examples import (
    EXAMPLES,
    RUN,
    Example,
    Scene,
    _environment,
    _prepare,
    _words,
)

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
    scene: Scene,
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

    _prepare(files, scene, tmp_path)

    settings, args = _words(command)
    typed = f"$ {command}" if cwd == "~" else f"$ cd {cwd}\n$ {command}"
    argv = [sys.executable, "-c", f"print({typed!r})\n{RUN}", *args]
    env = {
        key: value
        for key, value in _environment(settings, tmp_path).items()
        if key not in {"NO_COLOR", "FORCE_COLOR", "COLUMNS", "LINES"}
    } | {"TERM": "xterm-256color"}
    where = tmp_path / cwd.removeprefix("~").lstrip("/")
    # A command that draws its progress needs room for it below its lines.
    rows = f"{typed}\n{output}".count("\n") + (2 if scene.answers is None else 12)

    async def record() -> None:
        async with vt_pty(
            argv, rows=rows, cols=COLS, env=env, cwd=where, tty_mode="cooked"
        ) as pty:
            asked = 0
            for answer in scene.answers or ():
                asked = output.index(f": {answer}\n", asked) + 2
                question = output[:asked].rpartition("\n")[2]
                await pty.wait_for(lambda frame, q=question: q in frame.text)
                await pty.send_line(answer)
            await pty.wait_for(lambda _: pty.eof, timeout=30.0)
            await pty.process.wait()
            frame = parse_frame(serialize_vt_snapshot(pty.terminal))
            assert frame is not None, "a character is not one column wide"
            assert frame.lines == tuple(f"{typed}\n{output}".rstrip("\n").split("\n"))
            assert pty.terminal == vt_snapshot

    asyncio.run(record())
