"""Tests for vcspull_console_lexer Pygments extension."""

from __future__ import annotations

import sys
import typing as t

import pytest
from pygments.token import Token
from vcspull_console_lexer import VcspullConsoleLexer, VcspullExampleLexer
from vcspull_frames import parse_frame

from tests.helpers import walk_parsers
from vcspull.cli import create_parser

# --- Console session tests ---


class ConsoleSessionFixture(t.NamedTuple):
    """Test fixture for console session patterns."""

    test_id: str
    input_text: str
    expected_tokens: list[tuple[t.Any, str]]


CONSOLE_SESSION_FIXTURES: list[ConsoleSessionFixture] = [
    ConsoleSessionFixture(
        test_id="command_with_list_output",
        input_text="$ vcspull list\n• flask → ~/code/flask\n",
        expected_tokens=[
            (Token.Generic.Prompt, "$ "),
            (Token.Text, "vcspull"),  # BashLexer tokenizes as Text
            (Token.Comment, "•"),
            (Token.Name.Function, "flask"),
            (Token.Comment, "→"),
            (Token.Name.Variable, "~/code/flask"),
        ],
    ),
    ConsoleSessionFixture(
        test_id="command_with_status_output",
        input_text="$ vcspull status\n✓ flask: up to date\n",
        expected_tokens=[
            (Token.Generic.Prompt, "$ "),
            (Token.Text, "vcspull"),  # BashLexer tokenizes as Text
            (Token.Generic.Inserted, "✓"),
            (Token.Name.Function, "flask"),
            (Token.Punctuation, ":"),
            (Token.Generic.Inserted, "up to date"),
        ],
    ),
    ConsoleSessionFixture(
        test_id="command_with_sync_output",
        input_text="$ vcspull sync\n+ new-repo ~/code/new-repo\n",
        expected_tokens=[
            (Token.Generic.Prompt, "$ "),
            (Token.Text, "vcspull"),  # BashLexer tokenizes as Text
            (Token.Generic.Inserted, "+"),
            (Token.Name.Function, "new-repo"),
            (Token.Name.Variable, "~/code/new-repo"),
        ],
    ),
    ConsoleSessionFixture(
        test_id="tree_view_with_workspace_header",
        input_text="$ vcspull list --tree\n~/code/\n  • flask → ~/code/flask\n",
        expected_tokens=[
            (Token.Generic.Prompt, "$ "),
            (Token.Text, "vcspull"),  # BashLexer tokenizes as Text
            (Token.Generic.Subheading, "~/code/"),
            (Token.Comment, "•"),
            (Token.Name.Function, "flask"),
            (Token.Comment, "→"),
            (Token.Name.Variable, "~/code/flask"),
        ],
    ),
]


@pytest.mark.parametrize(
    ConsoleSessionFixture._fields,
    CONSOLE_SESSION_FIXTURES,
    ids=[f.test_id for f in CONSOLE_SESSION_FIXTURES],
)
def test_console_session(
    test_id: str,
    input_text: str,
    expected_tokens: list[tuple[t.Any, str]],
) -> None:
    """Test console session tokenization."""
    lexer = VcspullConsoleLexer()
    tokens = [(t, v) for t, v in lexer.get_tokens(input_text) if v.strip()]
    for expected_token, expected_value in expected_tokens:
        assert (expected_token, expected_value) in tokens, (
            f"Expected ({expected_token}, {expected_value!r}) not found in tokens"
        )


# --- Prompt handling tests ---


def test_prompt_detection() -> None:
    """Test that shell prompts are detected and tokenized."""
    lexer = VcspullConsoleLexer()
    text = "$ vcspull list\n• flask → ~/code/flask\n"
    tokens = list(lexer.get_tokens(text))

    # Check that prompt is detected
    prompt_tokens = [(t, v) for t, v in tokens if t == Token.Generic.Prompt]
    assert len(prompt_tokens) == 1
    assert prompt_tokens[0][1] == "$ "


def test_multiline_output() -> None:
    """Test multiline vcspull output tokenization."""
    text = """$ vcspull list --tree
~/work/python/
  • flask → ~/work/python/flask
  • requests → ~/work/python/requests
"""
    lexer = VcspullConsoleLexer()
    tokens = [(t, v) for t, v in lexer.get_tokens(text) if v.strip()]

    # Check key tokens
    assert (Token.Generic.Prompt, "$ ") in tokens
    assert (Token.Generic.Subheading, "~/work/python/") in tokens
    assert (Token.Name.Function, "flask") in tokens
    assert (Token.Name.Function, "requests") in tokens


def test_warning_and_error_output() -> None:
    """Test warning and error symbols in output."""
    text = """$ vcspull status
✓ good-repo: up to date
⚠ dirty-repo: dirty
✗ missing-repo: missing
"""
    lexer = VcspullConsoleLexer()
    tokens = [(t, v) for t, v in lexer.get_tokens(text) if v.strip()]

    # Check success
    assert (Token.Generic.Inserted, "✓") in tokens
    assert (Token.Generic.Inserted, "up to date") in tokens

    # Check warning
    assert (Token.Name.Exception, "⚠") in tokens
    assert (Token.Name.Exception, "dirty") in tokens

    # Check error
    assert (Token.Generic.Error, "✗") in tokens
    assert (Token.Generic.Error, "missing") in tokens


def test_command_only_no_output() -> None:
    """Test command without output."""
    text = "$ vcspull list django flask\n"
    lexer = VcspullConsoleLexer()
    tokens = [(t, v) for t, v in lexer.get_tokens(text) if v.strip()]

    # Should have prompt and command tokens
    assert (Token.Generic.Prompt, "$ ") in tokens
    assert (Token.Text, "vcspull") in tokens  # BashLexer tokenizes as Text


def test_continuation_and_output_offsets() -> None:
    """Keep shell prompts distinct from output and preserve their source positions."""
    text = "(env) $ echo \\\n> ok\n\u276f output\n✓ repo: synced\n"
    tokens = list(VcspullConsoleLexer().get_tokens_unprocessed(text))

    assert "".join(value for _, _, value in tokens) == text
    assert all(text[start : start + len(value)] == value for start, _, value in tokens)
    assert [
        (start, value)
        for start, kind, value in tokens
        if kind in (Token.Generic.Prompt, Token.Generic.Prompt.VirtualEnv)
    ] == [
        (0, "(env)"),
        (6, "$ "),
        (15, "> "),
    ]
    assert (20, Token.Text, "\u276f") in tokens
    assert (29, Token.Generic.Inserted, "✓") in tokens
    assert (31, Token.Name.Function, "repo") in tokens


@pytest.mark.skipif(
    sys.version_info < (3, 14), reason="argparse prints colours on Python >= 3.14"
)
def test_examples_have_the_colors_of_help(monkeypatch: pytest.MonkeyPatch) -> None:
    """A help page shows each example as ``--help`` does on a terminal."""
    import libvt
    from libvt.testing import serialize_vt_snapshot

    monkeypatch.delenv("NO_COLOR", raising=False)
    monkeypatch.setenv("FORCE_COLOR", "1")
    monkeypatch.setenv("COLUMNS", "200")
    compared = set()
    for parser in walk_parsers(create_parser()):
        text = parser.format_help()
        terminal = libvt.Terminal(rows=text.count("\n") + 1, cols=200)
        terminal.feed_text(text.replace("\n", "\r\n"))
        frame = parse_frame(serialize_vt_snapshot(terminal))
        assert frame is not None
        for line, styles in zip(frame.lines, frame.styles, strict=True):
            example = line.lstrip()
            if example == line or "vcspull " not in example.partition("  ")[0]:
                continue
            prompt = 2
            indent = len(line) - len(example)
            colored = [
                (start - prompt + indent, start - prompt + indent + len(word), token)
                for start, token, word in VcspullExampleLexer().get_tokens_unprocessed(
                    f"$ {example}"
                )
                if token in Token.Vt
            ]
            assert colored == list(styles), example
            compared.add(example)
    assert len(compared) >= 20
