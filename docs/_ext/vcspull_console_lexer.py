"""Pygments lexer for vcspull CLI sessions (command + output).

This module provides a custom Pygments lexer for highlighting vcspull command
sessions, combining shell command highlighting with semantic output highlighting.
"""

from __future__ import annotations

import re
import typing as t

from pygments.lexer import Lexer
from pygments.lexers.shell import BashSessionLexer
from pygments.token import Generic
from vcspull_frames import output_tokens, recorded_frame
from vcspull_output_lexer import VcspullOutputLexer

if t.TYPE_CHECKING:
    from collections.abc import Iterator, Sequence

    from pygments.token import _TokenType


class VcspullConsoleLexer(Lexer):
    r"""Lexer for vcspull CLI sessions with semantic output highlighting.

    BashSessionLexer recognizes shell commands and continuations.
    VcspullOutputLexer highlights the output between those commands.
    A session recorded in a terminal has the colours it had there instead.

    Examples
    --------
    Test prompt detection on a simple command line:

    >>> from pygments.token import Token
    >>> lexer = VcspullConsoleLexer()
    >>> tokens = list(lexer.get_tokens("$ vcspull list"))
    >>> any(t == Token.Generic.Prompt for t, v in tokens)
    True
    """

    name = "Vcspull Console"
    aliases = ["vcspull-console"]  # noqa: RUF012
    filenames: t.ClassVar[Sequence[str]] = []
    mimetypes = ["text/x-vcspull-console"]  # noqa: RUF012

    _ps1rgx = re.compile(
        r"^((?:(?:\[.*?\])|(?:\(\S+\))?(?:| |sh\S*?|\w+\S+[@:]\S+(?:\s+\S+)"
        r"?|\[\S+[@:][^\n]+\].+))\s*[$#%]\s*)(.*\n?)"
    )

    def get_tokens_unprocessed(
        self,
        text: str,
    ) -> Iterator[tuple[int, _TokenType, str]]:
        """Tokenize text with shell commands and vcspull output.

        Parameters
        ----------
        text : str
            The text to tokenize.

        Yields
        ------
        tuple[int, TokenType, str]
            Tuples of (index, token_type, value).

        Note
        ----
        Use the inherited ``get_tokens()`` method for simpler (token, value) tuples.
        This method yields (index, token_type, value) for Pygments internal use.
        """
        session = BashSessionLexer(**self.options)
        session._ps1rgx = self._ps1rgx
        shell: Lexer = session
        if (frame := recorded_frame(text)) is not None:
            lines = text.splitlines(keepends=True)
            typed = 0
            while typed < len(lines) and (
                lines[typed].startswith("$ ")
                or (typed and lines[typed - 1].endswith("\\\n"))
            ):
                typed += 1
            commands = "".join(lines[:typed])
            yield from shell.get_tokens_unprocessed(commands)
            yield from output_tokens(
                frame.styles[typed:], text[len(commands) :], len(commands)
            )
            return
        output = VcspullOutputLexer(**self.options)
        for start, token, value in shell.get_tokens_unprocessed(text):
            if token is Generic.Output:
                for offset, kind, fragment in output.get_tokens_unprocessed(value):
                    yield start + offset, kind, fragment
            else:
                yield start, token, value
