"""Colours of the examples on documentation pages, as a terminal showed them.

``tests/docs/test_page_frames.py`` runs each example in a terminal and stores
what it leaves there as a ``libvt`` frame: the text of each row and the style
of each run of cells. The console lexer colours an example from its frame, so
that a page shows the colours the terminal did.
"""

from __future__ import annotations

import dataclasses
import functools
import pathlib
import re
import typing as t
import unicodedata

from docutils import nodes
from pygments.token import Token

if t.TYPE_CHECKING:
    from collections.abc import Iterator, Sequence

    from pygments.token import _TokenType
    from sphinx.application import Sphinx

    #: The columns a style starts and stops at in its line, and its token.
    Style: t.TypeAlias = tuple[int, int, _TokenType]

#: The frames recorded for the examples on the pages.
FRAMES = (
    pathlib.Path(__file__).parents[2]
    / "tests"
    / "docs"
    / "__snapshots__"
    / "test_page_frames.ambr"
)
#: A row of the screen. The mark after it says its line goes on in the next row.
_ROW = re.compile(r"│(.*)│(↪)?")
#: The cells of a run, and its colours if it has any, then its attributes.
_STYLE = re.compile(r"style (\d+),(\d+):(\d+)(?: fg=(\S+) bg=\S+)?(.*)")
_COLORS: dict[str, _TokenType] = {
    "black": Token.Vt.Black,
    "red": Token.Vt.Red,
    "green": Token.Vt.Green,
    "yellow": Token.Vt.Yellow,
    "blue": Token.Vt.Blue,
    "magenta": Token.Vt.Magenta,
    "cyan": Token.Vt.Cyan,
    "white": Token.Vt.White,
}
#: Characters that can share the column of the one before them.
_NO_COLUMN = frozenset({"Mn", "Mc", "Me", "Cf"})


def style_token(foreground: str, attributes: Sequence[str]) -> _TokenType:
    """Return the token for a run in *foreground* with *attributes*.

    Pygments names the CSS class of a token after it: ``Token.Vt.Green.Bold``
    gets ``-Vt``, ``-Vt-Green``, and ``-Vt-Green-Bold``.

    Examples
    --------
    >>> style_token("ansi:green", ["bold"])
    Token.Vt.Green.Bold
    >>> style_token("default", ["bold"])
    Token.Vt.Default.Bold
    >>> style_token("default", [])
    Token.Text
    """
    token = _COLORS.get(foreground.removeprefix("ansi:"), Token.Vt.Default)
    if "bold" in attributes:
        token = token.Bold
    if "dim" in attributes:
        token = token.Dim
    return Token.Text if token is Token.Vt.Default else token


@dataclasses.dataclass(frozen=True)
class Frame:
    """The lines a terminal showed, and the styled runs of each line.

    Attributes
    ----------
    lines : tuple[str, ...]
        The text of each line, without trailing blanks.
    styles : tuple[tuple[Style, ...], ...]
        The styled runs of each line, from left to right.
    """

    lines: tuple[str, ...]
    styles: tuple[tuple[Style, ...], ...]


def parse_frame(text: str) -> Frame | None:
    r"""Return the frame *text* describes.

    A line the terminal wrapped is one line again. The result is ``None`` for
    another kind of snapshot, and for a frame with a character that is not one
    column wide: its columns would not be positions in the text.

    Examples
    --------
    >>> frame = parse_frame(
    ...     "libvt-frame 2 2x8\n┌────────┐\n│✓ flask │\n│        │\n└────────┘\n"
    ...     "row 0 used=7 written=7\nstyle 0,0:1 fg=ansi:green bg=default\n"
    ... )
    >>> frame.lines
    ('✓ flask',)
    >>> frame.styles
    (((0, 1, Token.Vt.Green),),)
    """
    rows = text.splitlines()
    if not rows or not rows[0].startswith("libvt-frame 2 "):
        return None
    if any(row.startswith("cell ") for row in rows):
        return None
    lines: list[str] = []
    #: The line each row of the screen belongs to, and where the row starts in it.
    places: list[tuple[int, int]] = []
    joined = False
    for row in rows:
        if not row.startswith("│"):
            continue
        if not (match := _ROW.fullmatch(row)):
            return None
        wrapped = match[2] is not None
        shown = match[1] if wrapped else match[1].rstrip()
        if joined:
            places.append((len(lines) - 1, len(lines[-1])))
            lines[-1] += shown
        else:
            places.append((len(lines), 0))
            lines.append(shown)
        joined = wrapped
    while lines and not lines[-1]:
        lines.pop()
    if any(unicodedata.category(char) in _NO_COLUMN for char in "".join(lines)):
        return None
    styles: list[list[Style]] = [[] for _ in lines]
    for row in rows:
        if not (match := _STYLE.fullmatch(row)):
            continue
        if int(match[1]) >= len(places):
            return None
        line, start = places[int(match[1])]
        token = style_token(match[4] or "default", match[5].split())
        if line < len(lines) and token is not Token.Text:
            styles[line].append((start + int(match[2]), start + int(match[3]), token))
    return Frame(tuple(lines), tuple(tuple(sorted(line)) for line in styles))


def read_frames(path: pathlib.Path) -> dict[tuple[str, ...], Frame]:
    """Return the frames in the syrupy snapshot file at *path*, by their lines.

    Examples
    --------
    >>> all(lines[0].startswith("$ ") for lines in read_frames(FRAMES))
    True
    >>> read_frames(FRAMES.with_name("missing.ambr"))
    {}
    """
    frames: dict[tuple[str, ...], Frame] = {}
    if not path.exists():
        return frames
    for snapshot in path.read_text(encoding="utf-8").split("\n# name: ")[1:]:
        body = snapshot.partition("\n")[2].split("\n# ---")[0]
        frame = parse_frame("\n".join(row[2:] for row in body.splitlines()))
        if frame is not None:
            frames.setdefault(frame.lines, frame)
    return frames


@functools.cache
def _frames(path: pathlib.Path) -> dict[tuple[str, ...], Frame]:
    """Return the frames at *path*, and read them once.

    Examples
    --------
    >>> _frames(FRAMES) is _frames(FRAMES)
    True
    """
    return read_frames(path)


def recorded_frame(session: str) -> Frame | None:
    r"""Return the frame of *session*: the lines typed, then all they printed.

    The frame is the one whose lines are the session's, so an example that no
    longer says what its command prints has none.

    Examples
    --------
    >>> recorded_frame("$ vcspull list\nnot what it prints\n") is None
    True
    """
    lines = tuple(line.rstrip() for line in session.rstrip("\n").split("\n"))
    return _frames(FRAMES).get(lines)


def output_tokens(
    styles: Sequence[tuple[Style, ...]], output: str, start: int
) -> Iterator[tuple[int, _TokenType, str]]:
    """Yield *output* with the *styles* of its lines.

    *start* is where *output* begins in the text being tokenized.

    Examples
    --------
    >>> list(output_tokens([((0, 1, Token.Vt.Green),)], "✓ flask", 0))
    [(0, Token.Vt.Green, '✓'), (1, Token.Text, ' flask')]
    """
    rows = output.splitlines(keepends=True)
    for row, runs in zip(rows, styles, strict=False):
        width = len(row.rstrip("\n"))
        column = 0
        for first, last, token in runs:
            begin, end = min(first, width), min(last, width)
            if row[column:begin]:
                yield start + column, Token.Text, row[column:begin]
            if row[begin:end]:
                yield start + begin, token, row[begin:end]
            column = end
        if row[column:]:
            yield start + column, Token.Text, row[column:]
        start += len(row)
    if rest := "".join(rows[len(styles) :]):
        yield start, Token.Text, rest


def note_frames(app: Sphinx, doctree: nodes.document) -> None:
    """Have Sphinx read a page with a console example again after a new recording.

    Examples
    --------
    >>> from types import SimpleNamespace
    >>> from docutils.utils import new_document
    >>> page = new_document("page")
    >>> page += nodes.literal_block(language="vcspull-console")
    >>> noted = []
    >>> env = SimpleNamespace(note_dependency=noted.append)
    >>> note_frames(SimpleNamespace(env=env), page)
    >>> noted == [FRAMES]
    True
    """
    if any(
        block.get("language") == "vcspull-console"
        for block in doctree.findall(nodes.literal_block)
    ):
        app.env.note_dependency(FRAMES)
