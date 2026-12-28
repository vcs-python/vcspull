"""Tests for reading recorded terminal frames and colouring examples from them."""

from __future__ import annotations

import os
import textwrap
import typing as t

import pytest
import vcspull_frames
from pygments.token import Token
from sphinx.testing.util import SphinxTestApp
from vcspull_console_lexer import VcspullConsoleLexer

if t.TYPE_CHECKING:
    import pathlib

    from vcspull_frames import Style

STATUS = """\
libvt-frame 2 5x24
┌────────────────────────┐
│$ vcspull status        │
│✓ flask: up to date     │
│                        │
│Summary: 1 exist        │
│                        │
└────────────────────────┘
row 0 used=16 written=16
row 1 used=19 written=19
style 1,0:1 fg=ansi:green bg=default
style 1,2:7 fg=ansi:cyan bg=default
style 1,9:19 fg=ansi:green bg=default
row 3 used=16 written=16
style 3,0:8 fg=ansi:cyan bg=default bold
cursor 4,0 block visible
"""


class FrameFixture(t.NamedTuple):
    """A snapshot and the frame it holds."""

    test_id: str
    snapshot: str
    lines: tuple[str, ...] | None
    styles: tuple[tuple[Style, ...], ...]


FRAME_FIXTURES: list[FrameFixture] = [
    FrameFixture(
        test_id="colours_and_blank_rows",
        snapshot=STATUS,
        lines=("$ vcspull status", "✓ flask: up to date", "", "Summary: 1 exist"),
        styles=(
            (),
            (
                (0, 1, Token.Vt.Green),
                (2, 7, Token.Vt.Cyan),
                (9, 19, Token.Vt.Green),
            ),
            (),
            ((0, 8, Token.Vt.Cyan.Bold),),
        ),
    ),
    FrameFixture(
        test_id="wrapped_line_is_one_line",
        snapshot="""\
libvt-frame 2 3x8
┌────────┐
│✗ flask:│↪
│ missing│
│        │
└────────┘
row 0 used=8 written=8
style 0,0:1 fg=ansi:red bg=default
row 1 used=8 written=8
style 1,1:8 fg=ansi:red bg=default
""",
        lines=("✗ flask: missing",),
        styles=(((0, 1, Token.Vt.Red), (9, 16, Token.Vt.Red)),),
    ),
    FrameFixture(
        test_id="other_colours_are_default",
        snapshot="""\
libvt-frame 2 1x8
┌────────┐
│ab      │
└────────┘
style 0,0:1 fg=index:208 bg=default
style 0,1:2 fg=#ff0000 bg=default dim
""",
        lines=("ab",),
        styles=(((1, 2, Token.Vt.Default.Dim),),),
    ),
    FrameFixture(
        test_id="every_colour",
        snapshot="""\
libvt-frame 2 1x8
┌────────┐
│kRGYBMCw│
└────────┘
style 0,0:1 fg=ansi:black bg=default
style 0,1:2 fg=ansi:red bg=default
style 0,2:3 fg=ansi:green bg=default
style 0,3:4 fg=ansi:yellow bg=default
style 0,4:5 fg=ansi:blue bg=default
style 0,5:6 fg=ansi:magenta bg=default
style 0,6:7 fg=ansi:cyan bg=default
style 0,7:8 fg=ansi:white bg=default
""",
        lines=("kRGYBMCw",),
        styles=(
            (
                (0, 1, Token.Vt.Black),
                (1, 2, Token.Vt.Red),
                (2, 3, Token.Vt.Green),
                (3, 4, Token.Vt.Yellow),
                (4, 5, Token.Vt.Blue),
                (5, 6, Token.Vt.Magenta),
                (6, 7, Token.Vt.Cyan),
                (7, 8, Token.Vt.White),
            ),
        ),
    ),
    FrameFixture(
        test_id="attribute_without_a_colour",
        snapshot="""\
libvt-frame 2 1x8
┌────────┐
│ab      │
└────────┘
style 0,0:1 bold
style 0,1:2 underline=single
""",
        lines=("ab",),
        styles=(((0, 1, Token.Vt.Default.Bold),),),
    ),
    FrameFixture(
        test_id="style_of_a_missing_row",
        snapshot="libvt-frame 2 1x8\n┌────────┐\n│ab      │\n└────────┘\n"
        "style 1,0:1 fg=ansi:green bg=default\n",
        lines=None,
        styles=(),
    ),
    FrameFixture(
        test_id="wide_glyph",
        snapshot="""\
libvt-frame 2 1x8
┌────────┐
│漢 ok   │
└────────┘
cell 0,0 width=2 role=wide
cell 0,1 width=0 role=continuation
style 0,0:2 fg=ansi:green bg=default
""",
        lines=None,
        styles=(),
    ),
    FrameFixture(
        test_id="combining_mark",
        snapshot="libvt-frame 2 1x8\n┌────────┐\n│e\u0301 ok   │\n└────────┘\n",
        lines=None,
        styles=(),
    ),
    FrameFixture(
        test_id="vowel_sign_in_the_cell_of_its_letter",
        snapshot="libvt-frame 2 1x8\n┌────────┐\n│க\u0bbe red   │\n└────────┘\n",
        lines=None,
        styles=(),
    ),
    FrameFixture(
        test_id="another_kind_of_snapshot",
        snapshot="cursor: 3,61 block hidden -> 9,0 block visible\n",
        lines=None,
        styles=(),
    ),
]


@pytest.mark.parametrize(
    list(FrameFixture._fields),
    FRAME_FIXTURES,
    ids=[fixture.test_id for fixture in FRAME_FIXTURES],
)
def test_parse_frame(
    test_id: str,
    snapshot: str,
    lines: tuple[str, ...] | None,
    styles: tuple[tuple[Style, ...], ...],
) -> None:
    """A snapshot gives the lines of the screen and the styles of each."""
    frame = vcspull_frames.parse_frame(snapshot)

    if lines is None:
        assert frame is None
    else:
        assert frame == vcspull_frames.Frame(lines, styles)


def _record(path: pathlib.Path, *snapshots: str) -> None:
    """Write *snapshots* to *path* as syrupy stores them."""
    path.write_text(
        "# serializer version: 1\n"
        + "".join(
            f"# name: test_frame[{number}]\n{textwrap.indent(snapshot, '  ')}# ---\n"
            for number, snapshot in enumerate(snapshots)
        ),
        encoding="utf-8",
    )


@pytest.fixture
def recorded(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Record the ``STATUS`` session, beside a snapshot that is not a frame."""
    path = tmp_path / "frames.ambr"
    _record(path, STATUS, "cursor: 0,0 block hidden -> 1,0 block visible\n")
    monkeypatch.setattr(vcspull_frames, "FRAMES", path)


def test_read_frames_skips_other_snapshots(
    recorded: None,
) -> None:
    """Only the frames of a snapshot file are read."""
    frames = vcspull_frames.read_frames(vcspull_frames.FRAMES)

    assert list(frames) == [
        ("$ vcspull status", "✓ flask: up to date", "", "Summary: 1 exist")
    ]


def test_read_frames_without_a_file(tmp_path: pathlib.Path) -> None:
    """A checkout with no recordings has no frames."""
    assert vcspull_frames.read_frames(tmp_path / "missing.ambr") == {}


SESSION = "$ vcspull status\n✓ flask: up to date\n\nSummary: 1 exist\n"


def test_recorded_session_has_the_colours_of_its_frame(recorded: None) -> None:
    """The lexer gives a recorded session the styles the terminal showed."""
    tokens = list(VcspullConsoleLexer().get_tokens_unprocessed(SESSION))

    assert "".join(value for _, _, value in tokens) == SESSION
    assert all(SESSION.startswith(value, start) for start, _, value in tokens)
    assert [(token, value) for _, token, value in tokens[:2]] == [
        (Token.Generic.Prompt, "$ "),
        (Token.Text, "vcspull"),
    ]
    assert [(token, value) for _, token, value in tokens if token in Token.Vt] == [
        (Token.Vt.Green, "✓"),
        (Token.Vt.Cyan, "flask"),
        (Token.Vt.Green, "up to date"),
        (Token.Vt.Cyan.Bold, "Summary:"),
    ]


class UnrecordedFixture(t.NamedTuple):
    """A session that differs from the recorded one."""

    test_id: str
    session: str


UNRECORDED_FIXTURES: list[UnrecordedFixture] = [
    UnrecordedFixture("another_command", SESSION.replace("status", "status -v")),
    UnrecordedFixture("another_word", SESSION.replace("1 exist", "2 exist")),
    UnrecordedFixture("a_line_less", SESSION.rpartition("Summary")[0]),
    UnrecordedFixture("a_line_more", SESSION + "Tip: run sync\n"),
]


@pytest.mark.parametrize(
    list(UnrecordedFixture._fields),
    UNRECORDED_FIXTURES,
    ids=[fixture.test_id for fixture in UNRECORDED_FIXTURES],
)
def test_changed_session_is_coloured_by_pattern(
    test_id: str,
    session: str,
    recorded: None,
) -> None:
    """A session that is not word for word the recorded one has no frame."""
    tokens = list(VcspullConsoleLexer().get_tokens_unprocessed(session))

    assert "".join(value for _, _, value in tokens) == session
    assert not [token for _, token, _ in tokens if token in Token.Vt]
    assert (Token.Generic.Inserted, "✓") in [
        (token, value) for _, token, value in tokens
    ]


def test_trailing_blank_lines_keep_their_text(recorded: None) -> None:
    """Text after the last recorded line is passed through."""
    session = SESSION + "\n\n"

    tokens = list(VcspullConsoleLexer().get_tokens_unprocessed(session))

    assert "".join(value for _, _, value in tokens) == session
    assert all(session.startswith(value, start) for start, _, value in tokens)
    assert Token.Vt.Cyan.Bold in [token for _, token, _ in tokens]


@pytest.mark.parametrize(
    ("cells", "coloured"),
    [("0:6", ["✓ ok"]), ("6:8", [])],
    ids=["goes_on_past_it", "starts_past_it"],
)
def test_style_past_the_text_stops_at_the_end_of_the_line(
    cells: str,
    coloured: list[str],
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A run over blank cells colours neither the newline nor the next line."""
    path = tmp_path / "frames.ambr"
    _record(
        path,
        "libvt-frame 2 3x8\n┌────────┐\n│$ x     │\n│✓ ok    │\n│next    │\n"
        f"└────────┘\nstyle 1,{cells} fg=ansi:green bg=default\n",
    )
    monkeypatch.setattr(vcspull_frames, "FRAMES", path)
    session = "$ x\n✓ ok\nnext\n"

    tokens = list(VcspullConsoleLexer().get_tokens_unprocessed(session))

    assert "".join(value for _, _, value in tokens) == session
    assert all(session.startswith(value, start) for start, _, value in tokens)
    assert [value for _, token, value in tokens if token in Token.Vt] == coloured


def test_command_over_several_lines_is_typed_too(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Each line that a backslash continues has the colours of a command."""
    path = tmp_path / "frames.ambr"
    _record(
        path,
        "libvt-frame 2 4x12\n┌────────────┐\n│$ x \\       │\n│  --all \\   │\n"
        "│  'a*'      │\n│✓ ok        │\n└────────────┘\n"
        "style 3,0:1 fg=ansi:green bg=default\n",
    )
    monkeypatch.setattr(vcspull_frames, "FRAMES", path)
    session = "$ x \\\n  --all \\\n  'a*'\n✓ ok\n"

    tokens = list(VcspullConsoleLexer().get_tokens_unprocessed(session))

    assert "".join(value for _, _, value in tokens) == session
    assert [
        (token, value)
        for _, token, value in tokens
        if token in Token.Literal or token in Token.Vt
    ] == [
        (Token.Literal.String.Escape, "\\\n"),
        (Token.Literal.String.Escape, "\\\n"),
        (Token.Literal.String.Single, "'a*'"),
        (Token.Vt.Green, "✓"),
    ]


def test_line_that_changes_directory_is_typed_too(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Each leading ``$`` line is a command, and the styles start below them."""
    path = tmp_path / "frames.ambr"
    _record(
        path,
        "libvt-frame 2 3x12\n┌────────────┐\n│$ cd ~/work │\n│$ x         │\n"
        "│✓ ok        │\n└────────────┘\nstyle 2,0:1 fg=ansi:green bg=default\n",
    )
    monkeypatch.setattr(vcspull_frames, "FRAMES", path)
    session = "$ cd ~/work\n$ x\n✓ ok\n"

    tokens = list(VcspullConsoleLexer().get_tokens_unprocessed(session))

    assert "".join(value for _, _, value in tokens) == session
    assert all(session.startswith(value, start) for start, _, value in tokens)
    assert [value for _, token, value in tokens if token is Token.Generic.Prompt] == [
        "$ ",
        "$ ",
    ]
    assert [(token, value) for _, token, value in tokens if token in Token.Vt] == [
        (Token.Vt.Green, "✓")
    ]


def test_page_is_read_again_after_a_new_recording(
    recorded: None,
    tmp_path: pathlib.Path,
) -> None:
    """A page with a console example depends on the recordings, and no other does."""
    source = tmp_path / "docs"
    source.mkdir()
    (source / "conf.py").touch()
    (source / "index.rst").write_text(
        ".. code-block:: vcspull-console\n\n   $ vcspull status\n", encoding="utf-8"
    )
    (source / "other.rst").write_text(
        ":orphan:\n\n.. code-block:: console\n\n   $ vcspull status\n", encoding="utf-8"
    )
    app = SphinxTestApp("dummy", srcdir=source)
    app.connect("doctree-read", vcspull_frames.note_frames)
    app.build()
    assert app.env.get_outdated_files(config_changed=False)[1] == set()

    os.utime(vcspull_frames.FRAMES, (4102444800, 4102444800))

    assert app.env.get_outdated_files(config_changed=False)[1] == {"index"}
    app.cleanup()
