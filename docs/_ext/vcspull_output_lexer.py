"""Pygments lexer for vcspull CLI output.

This module provides a custom Pygments lexer for highlighting vcspull command
output (list, status, sync, search) with semantic colors matching the CLI.
"""

from __future__ import annotations

import typing as t

from pygments.lexer import RegexLexer, bygroups
from pygments.token import (
    Comment,
    Generic,
    Name,
    Number,
    Punctuation,
    Text,
    Whitespace,
)

if t.TYPE_CHECKING:
    from collections.abc import Callable, Iterator, Sequence
    from re import Match

    from pygments.token import _TokenType

    _GroupAction = Callable[
        [RegexLexer, Match[str]], Iterator[tuple[int, _TokenType, str]]
    ]


# These rules assign one token to each of three regex capture groups.
_groups: Callable[[_TokenType, _TokenType, _TokenType], _GroupAction] = bygroups


class VcspullOutputLexer(RegexLexer):
    """Lexer for vcspull CLI output.

    Highlights vcspull command output including list, status, sync, and search
    results with semantic coloring.

    Token mapping to vcspull semantic colors:
    - SUCCESS (green): Generic.Inserted - checkmarks, "up to date", "synced"
    - WARNING (yellow): Name.Exception - warning symbols, "dirty", "behind"
    - ERROR (red): Generic.Error - error symbols, "missing", "error"
    - INFO (cyan): Name.Function - repository names
    - HIGHLIGHT (magenta): Generic.Subheading - workspace headers
    - MUTED (blue/gray): Comment - bullets, arrows, labels

    Examples
    --------
    >>> from pygments.token import Token
    >>> lexer = VcspullOutputLexer()
    >>> tokens = list(lexer.get_tokens("• flask → ~/code/flask"))
    >>> tokens[0]
    (Token.Comment, '•')
    >>> tokens[2]
    (Token.Name.Function, 'flask')
    >>> [tok for tok in lexer.get_tokens("vcspull config") if tok[1].strip()]
    [(Token.Name.Builtin, 'vcspull'), (Token.Name.Builtin, 'config')]

    A summary has the symbol right before its count:

    >>> next(lexer.get_tokens("~0 updated"))
    (Token.Name.Exception, '~')
    """

    name = "vcspull Output"
    aliases = ["vcspull-output", "vcspull"]  # noqa: RUF012
    filenames: t.ClassVar[Sequence[str]] = []
    mimetypes = ["text/x-vcspull-output"]  # noqa: RUF012

    tokens = {  # noqa: RUF012
        "root": [
            # Newlines
            (r"\n", Whitespace),
            # Workspace header - path ending with / at start of line or after newline
            # Matched by looking for ~/path/ or /path/ pattern as a whole line
            (r"(~?/[-a-zA-Z0-9_.~/+]+/)(?=\s*$|\s*\n)", Generic.Subheading),
            # Success symbol with repo name (green) - for sync output like "✓ repo"
            (
                r"(✓)(\s+)([a-zA-Z][-a-zA-Z0-9_.]+)(?=\s+[~/]|:|\s*$)",
                _groups(Generic.Inserted, Whitespace, Name.Function),
            ),
            # Success symbol standalone (green)
            (r"✓", Generic.Inserted),
            # Warning symbol with repo name (yellow)
            (
                r"(⚠)(\s+)([a-zA-Z][-a-zA-Z0-9_.]+)(?=\s+[~/]|:|\s*$)",
                _groups(Name.Exception, Whitespace, Name.Function),
            ),
            # Warning symbol standalone (yellow)
            (r"⚠", Name.Exception),
            # Error symbol with repo name (red)
            (
                r"(✗)(\s+)([a-zA-Z][-a-zA-Z0-9_.]+)(?=\s+[~/]|:|\s*$)",
                _groups(Generic.Error, Whitespace, Name.Function),
            ),
            # Error symbol standalone (red)
            (r"✗", Generic.Error),
            # Clone/add symbol with repo name (green)
            (
                r"(\+)(\s+)([a-zA-Z][-a-zA-Z0-9_.]+)",
                _groups(Generic.Inserted, Whitespace, Name.Function),
            ),
            # Clone/add symbol standalone (green) - e.g. plan legend "(+)"
            (r"\+", Generic.Inserted),
            # Update/change symbol with repo name (yellow)
            (
                r"(~)(\s+)([a-zA-Z][-a-zA-Z0-9_.]+)",
                _groups(Name.Exception, Whitespace, Name.Function),
            ),
            # Update/change symbol standalone (yellow) - must not eat "~/" paths
            (r"~(?![/a-zA-Z_])", Name.Exception),
            # Bullet (muted)
            (r"•", Comment),
            # Arrow (muted)
            (r"→", Comment),
            # Status messages - success (green) - must be at word boundary
            (r"\bup to date\b", Generic.Inserted),
            (r"\bsynced\b", Generic.Inserted),
            (r"\bexists?\b", Generic.Inserted),
            (r"\bahead by \d+\b", Generic.Inserted),
            # Status messages - warning (yellow)
            (r"\bdirty\b", Name.Exception),
            (r"\bbehind(?: by \d+)?\b", Name.Exception),
            (r"\bdiverged\b", Name.Exception),
            (r"\bnot a git repo\b", Name.Exception),
            # Status messages - error (red)
            (r"(?<=: )missing\b", Generic.Error),  # "missing" after colon
            (r"\berror\b", Generic.Error),
            (r"\bfailed\b", Generic.Error),
            # Labels (muted) - common vcspull output labels
            (
                (
                    r"(Summary:|Progress:|Path:|Branch:|url:|workspace:|Ahead/Behind:|"
                    r"Remote:|Repository:|Note:|Usage:|Plan:|Tip:)"
                ),
                Generic.Heading,
            ),
            # vcspull command and subcommands (for pretty docs)
            (r"\bvcspull\b", Name.Builtin),
            (
                (
                    r"\b(sync|list|add|status|search|discover|fmt|"
                    r"migrate|import|worktree|config|facts)\b(?=\s|$)"
                ),
                Name.Builtin,
            ),
            # Git URLs (with git+ prefix)
            (r"git\+https?://[^\s]+", Name.Tag),
            # Plain HTTPS/HTTP URLs (without git+ prefix)
            (r"https?://[^\s()]+", Name.Tag),
            # Interactive prompt options like [y/N], [Y/n]
            (r"\[[yYnN]/[yYnN]\]", Comment),
            # Question mark prompt indicator
            (r"\?", Generic.Prompt),
            # Paths with ~/ - include + for c++ directories
            (r"~?/[-a-zA-Z0-9_.~/+]+(?![\w/+])", Name.Variable),
            # Repository names followed by arrow (muted arrow)
            # Only match repo name when followed by arrow - avoids false positives
            (
                r"([a-zA-Z][-a-zA-Z0-9_.]+)(\s*)(→)",
                _groups(Name.Function, Whitespace, Comment),
            ),
            # Note: Removed generic "name:" pattern as it caused false positives
            # (matching "add:" in "Would add:", "complete:" in "Dry run complete:")
            # Repo names are matched via symbol-prefixed patterns (✓, ✗, ⚠, etc.)
            # Count labels in summaries
            (
                r"(\d+)(\s+)(repositories|repos|exist|missing|synced|failed|blocked|errors)",
                _groups(Number.Integer, Whitespace, Name.Label),
            ),
            # Numbers
            (r"\d+", Number.Integer),
            # Whitespace
            (r"[ \t]+", Whitespace),
            # Punctuation
            (r"[,():]", Punctuation),
            # Fallback - any other text
            (r"[^\s•→✓✗⚠+~:,()]+", Text),
        ],
    }


def tokenize_output(text: str) -> list[tuple[str, str]]:
    """Tokenize vcspull output and return list of (token_type, value) tuples.

    Parameters
    ----------
    text : str
        vcspull CLI output text to tokenize.

    Returns
    -------
    list[tuple[str, str]]
        List of (token_type_name, text_value) tuples.

    Examples
    --------
    >>> result = tokenize_output("• flask → ~/code/flask")
    >>> result[0]
    ('Token.Comment', '•')
    >>> result[2]
    ('Token.Name.Function', 'flask')
    """
    lexer = VcspullOutputLexer()
    return [
        (str(tok_type), tok_value) for tok_type, tok_value in lexer.get_tokens(text)
    ]
