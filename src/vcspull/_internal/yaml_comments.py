"""Carry the comments of a YAML file over to the text that replaces it.

PyYAML reads a file without its comments. Here each comment belongs to a key or a
list item, and goes where that key or item is in the new text.
"""

from __future__ import annotations

import itertools
import re
import typing as t

import yaml

if t.TYPE_CHECKING:
    import collections.abc

#: Keys and list indexes that lead to a key or a list item.
_Path: t.TypeAlias = tuple[str | int, ...]

#: What ends a line in YAML. ``str.splitlines`` also knows others.
_BREAK: t.Final = re.compile("\r\n|[\n\r\x85\u2028\u2029]")
_COMMENT: t.Final = re.compile("#[^\n\r\x85\u2028\u2029]*")
_SCHEMA: t.Final = "# yaml-language-server:"


class _Node(t.NamedTuple):
    """A key or a list item, and where it starts."""

    path: _Path
    line: int
    column: int


class _Comment(t.NamedTuple):
    """Comment lines that belong together, and where the first one starts."""

    line: int
    column: int
    lines: list[str]
    #: Whether it stands after something else on its line.
    beside: bool


def carry_comments(
    old: str, new: str, *, root: collections.abc.Callable[[str], str] = str
) -> tuple[str, list[str]]:
    r"""Return *new* with the comments of *old*, and those without a place in it.

    A comment moves with the key or the list item that it stands beside or above. One
    that is indented further than what follows stays at the end of the section above.
    Comments at the top of the file stay there if a blank line follows them, and so
    does the line that names the schema.

    *root* maps a key at the top level to what it means, so that a comment finds a
    workspace root that is spelled in another way now.

    Examples
    --------
    >>> old = "# mine\n\n~/a/:\n  # fork\n  y: u\n  x: v # slow\n  # z: w\n"
    >>> new, lost = carry_comments(old, "~/a/:\n  x: v\n  y:\n    repo: u\n")
    >>> print(new, end="")
    # mine
    <BLANKLINE>
    ~/a/:
      x: v  # slow
      # fork
      y:
        repo: u
      # z: w
    >>> lost
    []

    The comment on an entry that is gone has no place:

    >>> carry_comments("a: 1 # one\nb: 2 # two\n", "b: 2\n")
    ('b: 2  # two\n', ['# one'])
    """
    if "#" not in old:
        return new, []
    lines = _split(old)
    before, _ = _nodes(old, root)
    after, inside_text = _nodes(new, root)
    top = list(itertools.takewhile(lambda line: line.lstrip()[:1] in {"", "#"}, lines))
    blank = [index for index, line in enumerate(top) if not line.strip()]
    end = blank[-1] + 1 if blank else 0
    header = {
        index
        for index, line in enumerate(top)
        if index < end or not before or line.startswith(_SCHEMA)
    }

    rows = _split(new)
    places = _by_path(after)
    repeats = _by_path(before)
    # What to insert before each row: first what ends a section, then what is above.
    ends: dict[int, list[str]] = {}
    above: dict[int, list[str]] = {}
    beside: dict[int, str] = {}
    lost: list[str] = []
    for comment in _comments(old, lines, header):
        anchor, place = _anchor(comment, before)
        if anchor is None:
            ends.setdefault(len(rows), []).extend(comment.lines)
            continue
        path = before[anchor].path
        found, exact = _find(path, repeats[path].index(anchor), places, after)
        if found is None:
            lost.extend(line.strip() for line in comment.lines)
            continue
        node = after[found]
        if place == "end":
            row, indent = _section_end(found, after, rows)
            target = ends
        else:
            row, indent = node.line, _indent(rows[node.line])
            if place == "beside" and exact and row not in {*beside, *inside_text}:
                beside[row] = comment.lines[0]
                continue
            target = above
        target.setdefault(row, []).extend(indent + line for line in comment.lines)

    text = [lines[index] for index in sorted(header)]
    for index, row_text in enumerate([*rows, ""]):
        text += [f"{line}\n" for line in (*ends.get(index, ()), *above.get(index, ()))]
        if index in beside:
            row_text = f"{row_text.rstrip()}  {beside[index]}\n"
        text.append(row_text)
    return "".join(text), lost


def _split(text: str) -> list[str]:
    r"""Split *text* where YAML does, and keep what ends each line.

    >>> _split("a: 1\r\nb: 2")
    ['a: 1\r\n', 'b: 2']
    """
    starts = [0, *(found.end() for found in _BREAK.finditer(text)), len(text)]
    return [text[start:end] for start, end in itertools.pairwise(starts) if end > start]


def _indent(line: str) -> str:
    return line[: len(line) - len(line.lstrip(" "))]


def _nodes(
    text: str, root: collections.abc.Callable[[str], str]
) -> tuple[list[_Node], set[int]]:
    r"""Return each key and list item of *text* in order, and the lines inside a value.

    A comment at the end of one of those lines would be part of the value.

    >>> nodes, inside = _nodes("a: [x]\nb: |\n  y\n", str)
    >>> [node.path for node in nodes], inside
    ([('a',), ('a', 0), ('b',)], {1, 2})
    """
    nodes: list[_Node] = []
    inside: set[int] = set()
    seen: set[int] = set()

    def visit(node: yaml.Node, path: _Path) -> None:
        if id(node) in seen:
            # An alias is the node that it names, which is elsewhere.
            return
        seen.add(id(node))
        if isinstance(node, yaml.ScalarNode):
            inside.update(range(node.start_mark.line, node.end_mark.line))
        elif isinstance(node, yaml.SequenceNode):
            for index, item in enumerate(node.value):
                if id(item) not in seen:
                    add((*path, index), item)
                    visit(item, (*path, index))
        elif isinstance(node, yaml.MappingNode):
            for key, value in node.value:
                name = str(key.value)
                below = (*path, name) if path else (root(name),)
                add(below, key)
                visit(key, below)
                visit(value, below)

    def add(path: _Path, node: yaml.Node) -> None:
        nodes.append(_Node(path, node.start_mark.line, node.start_mark.column))

    if (document := yaml.compose(text, Loader=yaml.SafeLoader)) is not None:
        visit(document, ())
    return nodes, inside


def _comments(text: str, lines: list[str], skip: set[int]) -> list[_Comment]:
    r"""Return the comments of *text*, except for the lines to *skip*.

    Lines that follow each other are one comment, until one is indented less.

    >>> text = "a: '#'  # one\n  # two\n    # more\n# three\n"
    >>> [comment.lines for comment in _comments(text, _split(text), set())]
    [['# one'], ['# two', '  # more'], ['# three']]
    """
    starts = list(itertools.accumulate(map(len, lines), initial=0))
    comments: list[_Comment] = []
    line = position = 0
    for token in yaml.scan(text, Loader=yaml.SafeLoader):
        for found in _COMMENT.finditer(text, position, token.start_mark.index):
            while starts[line + 1] <= found.start():
                line += 1
            if line in skip:
                continue
            column = found.start() - starts[line]
            beside = bool(text[starts[line] : found.start()].strip())
            content = found.group().rstrip()
            last = comments[-1] if comments else None
            if (
                last is None
                or beside
                or last.beside
                or last.line + len(last.lines) != line
                or column < last.column
            ):
                comments.append(_Comment(line, column, [content], beside))
            else:
                last.lines.append(" " * (column - last.column) + content)
        position = token.end_mark.index
    return comments


def _anchor(
    comment: _Comment, nodes: list[_Node]
) -> tuple[int | None, t.Literal["beside", "above", "end"]]:
    """Return the index of the node that *comment* belongs to, and on which side.

    There is none for a comment at the end of the file.
    """
    following = next(
        (index for index, node in enumerate(nodes) if node.line > comment.line),
        len(nodes),
    )
    if comment.beside:
        for index in range(following):
            if nodes[index].line == comment.line:
                return index, "beside"
        if nodes:
            return max(following - 1, 0), "above"
    if following < len(nodes) and comment.column <= nodes[following].column:
        return following, "above"
    for index in reversed(range(following)):
        if nodes[index].column < comment.column:
            return index, "end"
    return None, "end"


def _by_path(nodes: list[_Node]) -> dict[_Path, list[int]]:
    """Return where each path is in *nodes*. A file may repeat a workspace root."""
    places: dict[_Path, list[int]] = {}
    for index, node in enumerate(nodes):
        places.setdefault(node.path, []).append(index)
    return places


def _find(
    path: _Path, repeat: int, places: dict[_Path, list[int]], nodes: list[_Node]
) -> tuple[int | None, bool]:
    """Return the index in *nodes* of what was at *path*, and whether it is the same.

    A setting may have moved within its entry. If it is gone, the entry stands for it.
    """
    if same := places.get(path):
        return same[min(repeat, len(same) - 1)], True
    entry = places.get(path[:2])
    if entry is None or len(path) <= 2:
        return None, False
    below = itertools.takewhile(
        lambda index: len(nodes[index].path) > 2, range(entry[0] + 1, len(nodes))
    )
    moved = [index for index in below if nodes[index].path[-1] == path[-1]]
    if isinstance(path[-1], str) and len(moved) == 1:
        return moved[0], True
    return entry[0], False


def _section_end(found: int, nodes: list[_Node], rows: list[str]) -> tuple[int, str]:
    """Return the row after everything below a node, and the indentation in there."""
    depth = len(nodes[found].path)
    end = next(
        (i for i in range(found + 1, len(nodes)) if len(nodes[i].path) <= depth),
        len(nodes),
    )
    row = nodes[end].line if end < len(nodes) else len(rows)
    first = nodes[found + 1].line if end > found + 1 else None
    if first is None or first == nodes[found].line:
        return row, " " * (nodes[found].column + 2)
    return row, _indent(rows[first])
