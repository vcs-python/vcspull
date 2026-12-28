"""Pygments lexers for vcspull CLI sessions and for the examples on help pages.

A session combines shell command highlighting with semantic output highlighting.
An example is one command, coloured as ``--help`` prints it.
"""

from __future__ import annotations

import re
import typing as t

from pygments.lexer import Lexer
from pygments.lexers.shell import BashSessionLexer
from pygments.token import Generic, Text
from vcspull_frames import output_tokens, recorded_frame, style_token
from vcspull_output_lexer import VcspullOutputLexer

from vcspull.cli._formatter import VcspullHelpFormatter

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


class _HelpColors:
    """The colour that ``--help`` gives each kind of word, by name.

    The help formatter puts terminal codes around a word. These take their place.

    Examples
    --------
    >>> _HelpColors.prog.strip(_HelpColors.reset)
    'magenta'
    """

    reset = "\0"
    heading = "\0blue\0"
    prog = "\0magenta\0"
    action = "\0green\0"
    long_option = "\0cyan\0"
    short_option = "\0green\0"
    label = "\0yellow\0"


class VcspullExampleLexer(Lexer):
    """Lexer for an example command of a help page, coloured as ``--help`` prints it.

    The formatter behind ``--help`` says what each word is: only it knows which
    options take a value.

    Examples
    --------
    >>> lexer = VcspullExampleLexer()
    >>> for token, word in lexer.get_tokens("$ vcspull sync --file my.yaml"):
    ...     if word.strip():
    ...         print(token, word)
    Token.Generic.Prompt $
    Token.Vt.Magenta.Bold vcspull
    Token.Vt.Green.Bold sync
    Token.Vt.Cyan.Bold --file
    Token.Vt.Yellow.Bold my.yaml
    """

    name = "Vcspull Example"
    aliases = ["vcspull-example"]  # noqa: RUF012

    def get_tokens_unprocessed(
        self,
        text: str,
    ) -> Iterator[tuple[int, _TokenType, str]]:
        """Yield the prompt, then each word with its colour.

        Examples
        --------
        >>> list(VcspullExampleLexer().get_tokens_unprocessed("$ vcspull"))
        [(0, Token.Generic.Prompt, '$ '), (2, Token.Vt.Magenta.Bold, 'vcspull')]
        """
        command = text.removeprefix("$ ")
        start = len(text) - len(command)
        if start:
            yield 0, Generic.Prompt, text[:start]
        line = VcspullHelpFormatter("vcspull")._colorize_example_line(
            command, theme=_HelpColors(), expect_value=False
        )
        plain, *colored = line.text.split(_HelpColors.reset)
        words = [("", plain)]
        for color, word, after in zip(
            colored[::3], colored[1::3], colored[2::3], strict=True
        ):
            words += [(color, word), ("", after)]
        for color, word in words:
            if word:
                yield start, style_token(color, ["bold"]) if color else Text, word
                start += len(word)
