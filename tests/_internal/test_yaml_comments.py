"""Tests for keeping the comments of a YAML file that is rewritten."""

from __future__ import annotations

import textwrap
import typing as t

import pytest
import yaml

from vcspull._internal.yaml_comments import carry_comments


class CommentCase(t.NamedTuple):
    """The old text, the new one without comments, and the new one with them."""

    test_id: str
    old: str
    new: str
    expected: str
    lost: tuple[str, ...] = ()


_CASES = [
    CommentCase(
        "entries-are-sorted",
        """\
        ~/code/:  # work
          # fork, remove once merged
          #   see the pull request
          b: url
          a: url # slow
        """,
        """\
        ~/code/:
          a:
            repo: url
          b:
            repo: url
        """,
        """\
        ~/code/:  # work
          a:  # slow
            repo: url
          # fork, remove once merged
          #   see the pull request
          b:
            repo: url
        """,
    ),
    CommentCase(
        "disabled-entry-stays-at-the-end-of-its-root",
        """\
        ~/b/:
          y: url
          x: url
          # w: url
        # study
        ~/a/:
          z: url
            # note on z
        # the end
        """,
        "~/a/:\n  z: url\n~/b/:\n  v: url\n  x: url\n  y: url\n",
        """\
        # study
        ~/a/:
          z: url
            # note on z
        ~/b/:
          v: url
          x: url
          y: url
          # w: url
        # the end
        """,
    ),
    CommentCase(
        "settings-move-within-an-entry",
        """\
        ~/a/:
          x:
            url: u  # mirror
            rev: v1  # pinned
            options:
              # large
              depth: 1
        """,
        """\
        ~/a/:
          x:
            repo: u
            working_copy:
              rev: v1
            git:
              depth: 1
        """,
        """\
        ~/a/:
          # mirror
          x:
            repo: u
            working_copy:
              rev: v1  # pinned
            git:
              # large
              depth: 1
        """,
    ),
    CommentCase(
        "lists",
        """\
        ~/a/:
          x:
            groups: [work, oss]  # both
            worktrees:
              # stable
              - dir: ../x-1  # old
                tag: v1
              - {dir: ../x-2, tag: v2}  # new
              # - dir: ../x-3
        """,
        """\
        ~/a/:
          x:
            groups:
            - work
            - oss
            worktrees:
            - dir: ../x-1
              tag: v1
            - dir: ../x-2
              tag: v2
        """,
        """\
        ~/a/:
          x:
            groups:  # both
            - work
            - oss
            worktrees:
            # stable
            - dir: ../x-1  # old
              tag: v1
            - dir: ../x-2  # new
              tag: v2
            # - dir: ../x-3
        """,
    ),
    CommentCase(
        "root-is-spelled-in-another-way",
        "~/a:\n  # one\n  x: u\n~/a/: # two\n  y: u\n",
        "~/a/:\n  x: u\n  y: u\n",
        "~/a/:  # two\n  # one\n  x: u\n  y: u\n",
    ),
    CommentCase(
        "repeated-root",
        "~/a/: # one\n  x: u\n~/a/: # two\n  y: u\n",
        "~/a/:\n  x: u\n~/a/:\n  y: u\n",
        "~/a/:  # one\n  x: u\n~/a/:  # two\n  y: u\n",
    ),
    CommentCase(
        "value-over-several-lines",
        """a: "x\\ny" # note\n""",
        "a: 'x\n\n  y'\n",
        "# note\na: 'x\n\n  y'\n",
    ),
    CommentCase(
        "alias",
        "a: &x {b: 1} # one\nc: *x # two\nd: '#' # three\n",
        "a:\n  b: 1\nc:\n  b: 1\nd: '#'\n",
        "a:  # one\n  b: 1\nc:  # two\n  b: 1\nd: '#'  # three\n",
    ),
    CommentCase("alias-of-itself", "a: &x {b: *x} # one\n", "a: 1\n", "a: 1  # one\n"),
    CommentCase(
        "lines-that-follow-each-other",
        "b: 1\n  # one\n    # two\n# three\na: 1\n",
        "a: 1\nb: 1\n",
        "# three\na: 1\nb: 1\n  # one\n    # two\n",
    ),
    CommentCase(
        "schema",
        "# yaml-language-server: $schema=s\nb: 1\na: 1\n",
        "a: 1\nb: 1\n",
        "# yaml-language-server: $schema=s\na: 1\nb: 1\n",
    ),
    CommentCase(
        "top-of-the-file",
        "# yaml-language-server: $schema=s\n# mine\n\n# a\na: 1\n",
        "a: 1\nb: 2\n",
        "# yaml-language-server: $schema=s\n# mine\n\n# a\na: 1\nb: 2\n",
    ),
    CommentCase("comments-alone", "# mine\n", "a: 1\n", "# mine\na: 1\n"),
    CommentCase(
        "document-start", "---  # one\n# two\na: 1\n", "a: 1\n", "# one\n# two\na: 1\n"
    ),
    CommentCase(
        "entry-is-gone",
        "~/a/:\n  # one\n  x: u # two\n  y: u # three\n",
        "~/a/:\n  y: u\n",
        "~/a/:\n  y: u  # three\n",
        ("# one", "# two"),
    ),
]


@pytest.mark.parametrize(
    list(CommentCase._fields), _CASES, ids=[case.test_id for case in _CASES]
)
def test_comments_go_where_their_entry_is(
    test_id: str, old: str, new: str, expected: str, lost: tuple[str, ...]
) -> None:
    """Every comment stays with its entry, and none of them changes what is read."""
    old, new, expected = map(textwrap.dedent, (old, new, expected))

    def root(label: str) -> str:
        return label.rstrip("/")

    text, gone = carry_comments(old, new, root=root)

    assert text == expected
    assert tuple(gone) == lost
    assert yaml.safe_load(text) == yaml.safe_load(new)
    assert carry_comments(text, new, root=root) == (text, [])
