"""Output formatting utilities for vcspull CLI."""

from __future__ import annotations

import collections.abc
import contextlib
import json
import sys
import typing as t
from dataclasses import dataclass, field
from enum import Enum

from vcspull.exc import VCSPullError
from vcspull.util import write_stdout

JsonPrimitive: t.TypeAlias = str | int | float | bool | None
JsonValue: t.TypeAlias = JsonPrimitive | dict[str, "JsonValue"] | list["JsonValue"]
JsonObject: t.TypeAlias = t.Mapping[str, JsonValue]
OutputPayload: t.TypeAlias = "JsonObject | PlanEntryPayload | PlanSummaryPayload"


def repo_label(name: str, alias: str | None = None) -> str:
    """Format a repository name with its optional alias for human output.

    Examples
    --------
    >>> repo_label("docs")
    'docs'
    >>> repo_label("docs", "libtmux-docs")
    'docs (alias libtmux-docs)'
    """
    return f"{name} (alias {alias})" if alias else name


def skip_note(reason: str | None) -> str:
    """Return the note after an entry that does not apply on this machine.

    Examples
    --------
    >>> skip_note("username 'ana' does not match 'deploy'")
    " (skipped here: username 'ana' does not match 'deploy')"
    >>> skip_note(None)
    ''
    """
    return f" (skipped here: {reason})" if reason else ""


class _PlanEntryPayloadRequired(t.TypedDict):
    """Required keys for a plan-entry JSON payload."""

    format_version: str
    type: str
    name: str
    alias: str | None
    path: str
    workspace_root: str
    action: str


class PlanEntryPayload(_PlanEntryPayloadRequired, total=False):
    """Typed JSON payload for a plan entry (optional keys omitted when unset)."""

    detail: str
    url: str
    branch: str
    remote_branch: str
    current_rev: str
    target_rev: str
    ahead: int
    behind: int
    dirty: bool
    error: str
    diagnostics: list[str]


class _PlanSummaryPayloadRequired(t.TypedDict):
    """Required keys for a plan-summary JSON payload."""

    format_version: str
    type: str
    clone: int
    update: int
    unchanged: int
    blocked: int
    errors: int
    skipped: int
    unmatched: int
    total: int


class PlanSummaryPayload(_PlanSummaryPayloadRequired, total=False):
    """Typed JSON payload for a plan summary (optional keys omitted when unset)."""

    duration_ms: int


class OutputMode(Enum):
    """Output format modes."""

    HUMAN = "human"
    JSON = "json"
    NDJSON = "ndjson"


class PlanAction(Enum):
    """Supported plan actions for repository synchronization."""

    CLONE = "clone"
    UPDATE = "update"
    UNCHANGED = "unchanged"
    BLOCKED = "blocked"
    ERROR = "error"
    SKIPPED = "skipped"
    """The entry's ``if:`` does not match this machine, so nothing is planned."""


@dataclass
class PlanEntry:
    """Represents a single planned action for a repository.

    Attributes
    ----------
    name : str
        Repository name as keyed in the config file.
    path : str
        Checkout location on disk. Human and JSON output contract the home
        directory to ``~``.
    workspace_root : str
        Workspace root the repository is grouped under; ``""`` when the config
        entry carries none, which human output groups as ``(no workspace)``.
    action : PlanAction
        Action the plan resolved for this repository.
    detail : str | None
        Short explanation of the action, such as ``"missing"`` or
        ``"behind 2"``; ``None`` when no explanation applies.
    url : str | None
        VCS URL to clone or pull from; ``None`` when the entry carries no URL.
    branch : str | None
        Branch currently checked out; ``None`` when the checkout is absent or
        the branch could not be read.
    remote_branch : str | None
        Upstream tracking branch, such as ``"origin/main"``; ``None`` when
        unknown.
    current_rev : str | None
        Revision the checkout sits at; ``None`` when unknown.
    target_rev : str | None
        Revision a sync would move the checkout to; ``None`` when unknown.
    ahead : int | None
        Commits the local branch holds that the upstream lacks; ``None`` when
        the comparison is unavailable, as for a missing or non-git checkout.
    behind : int | None
        Commits the upstream holds that the local branch lacks; ``None`` when
        the comparison is unavailable.
    dirty : bool | None
        ``True`` when the working tree has uncommitted changes; ``None`` when
        cleanliness could not be determined.
    error : str | None
        Message describing why planning failed for this repository; ``None``
        when planning succeeded.
    diagnostics : list[str]
        Extra messages carried into the serialised payload; empty when there
        are none, and then omitted from the payload.
    alias : str | None
        Configured repository ``alias`` handle; ``None`` when unset.
    """

    name: str
    path: str
    workspace_root: str
    action: PlanAction
    detail: str | None = None
    url: str | None = None
    branch: str | None = None
    remote_branch: str | None = None
    current_rev: str | None = None
    target_rev: str | None = None
    ahead: int | None = None
    behind: int | None = None
    dirty: bool | None = None
    error: str | None = None
    diagnostics: list[str] = field(default_factory=list)
    alias: str | None = None

    def to_payload(self) -> PlanEntryPayload:
        """Convert the plan entry into a serialisable payload.

        Examples
        --------
        >>> entry = PlanEntry(
        ...     name="myrepo",
        ...     path="/home/user/repos/myrepo",
        ...     workspace_root="/home/user/repos",
        ...     action=PlanAction.CLONE,
        ...     url="git+https://github.com/user/myrepo.git",
        ... )
        >>> payload = entry.to_payload()
        >>> payload["name"]
        'myrepo'
        >>> payload["alias"] is None
        True
        >>> payload["action"]
        'clone'
        >>> payload["format_version"]
        '1'
        """
        payload: PlanEntryPayload = {
            "format_version": "1",
            "type": "operation",
            "name": self.name,
            "alias": self.alias,
            "path": self.path,
            "workspace_root": self.workspace_root,
            "action": self.action.value,
        }
        if self.detail:
            payload["detail"] = self.detail
        if self.url:
            payload["url"] = self.url
        if self.branch:
            payload["branch"] = self.branch
        if self.remote_branch:
            payload["remote_branch"] = self.remote_branch
        if self.current_rev:
            payload["current_rev"] = self.current_rev
        if self.target_rev:
            payload["target_rev"] = self.target_rev
        if isinstance(self.ahead, int):
            payload["ahead"] = self.ahead
        if isinstance(self.behind, int):
            payload["behind"] = self.behind
        if isinstance(self.dirty, bool):
            payload["dirty"] = self.dirty
        if self.error:
            payload["error"] = self.error
        if self.diagnostics:
            payload["diagnostics"] = list(self.diagnostics)
        return payload


@dataclass
class PlanSummary:
    """Aggregate summary for a synchronization plan.

    Attributes
    ----------
    clone : int
        Repositories with no checkout yet, to be cloned.
    update : int
        Repositories with upstream work to pull.
    unchanged : int
        Repositories already up to date.
    blocked : int
        Repositories held back by local state: a dirty working tree,
        local-only commits, or divergence from the upstream.
    errors : int
        Repositories that could not be planned, such as when refreshing
        remotes failed.
    skipped : int
        Repositories whose ``if:`` does not match this machine. They are not
        planned, so :meth:`total` leaves them out.
    unmatched : int
        Terms of the command that match no repository.
    duration_ms : int | None
        Wall-clock time spent building the plan, in milliseconds; ``None``
        when no timing was recorded, and then omitted from the payload.
    """

    clone: int = 0
    update: int = 0
    unchanged: int = 0
    blocked: int = 0
    errors: int = 0
    skipped: int = 0
    unmatched: int = 0
    duration_ms: int | None = None

    def total(self) -> int:
        """Return the total number of repositories accounted for.

        Examples
        --------
        >>> summary = PlanSummary(clone=2, update=3, unchanged=1)
        >>> summary.total()
        6
        """
        return self.clone + self.update + self.unchanged + self.blocked + self.errors

    def to_payload(self) -> PlanSummaryPayload:
        """Convert the summary to a serialisable payload.

        Examples
        --------
        >>> summary = PlanSummary(clone=1, update=2)
        >>> payload = summary.to_payload()
        >>> payload["type"]
        'summary'
        >>> payload["total"]
        3
        """
        payload: PlanSummaryPayload = {
            "format_version": "1",
            "type": "summary",
            "clone": self.clone,
            "update": self.update,
            "unchanged": self.unchanged,
            "blocked": self.blocked,
            "errors": self.errors,
            "skipped": self.skipped,
            "unmatched": self.unmatched,
            "total": self.total(),
        }
        if isinstance(self.duration_ms, int):
            payload["duration_ms"] = self.duration_ms
        return payload


@dataclass
class PlanRenderOptions:
    """Rendering options for human plan output.

    Attributes
    ----------
    show_unchanged : bool
        Keep repositories whose action is ``UNCHANGED`` in the rendered rows
        (``--show-unchanged``); they are dropped otherwise.
    summary_only : bool
        Print the summary line alone and skip per-repository rows
        (``--summary-only``).
    long : bool
        Show the extended block under each row with URL, ahead/behind counts,
        and error text (``--long``).
    verbosity : int
        Repeated ``-v`` count, clamped to 0-2. At 1 or above, rows gain inline
        detail extras; at 2 they gain the extended block.
    relative_paths : bool
        Render paths relative to the workspace root (``--relative-paths``)
        instead of contracting the home directory to ``~``.
    fetched : bool
        Whether the plan asked the remotes (``--fetch``) or was told not to
        (``--offline``). If neither, the plan ends with a note about ``--fetch``.
    """

    show_unchanged: bool = False
    has_explicit_patterns: bool = False
    summary_only: bool = False
    long: bool = False
    verbosity: int = 0
    relative_paths: bool = False
    fetched: bool = False


@dataclass
class PlanResult:
    """Container for plan entries and their summary.

    Attributes
    ----------
    entries : list[PlanEntry]
        One entry per repository the plan evaluated, in the order evaluation
        finished; rendering sorts them by action and name.
    summary : PlanSummary
        Action counts tallied across ``entries``.
    """

    entries: list[PlanEntry]
    summary: PlanSummary


class OutputFormatter:
    """Manages output formatting for different modes (human, JSON, NDJSON)."""

    def __init__(self, mode: OutputMode = OutputMode.HUMAN) -> None:
        """Initialize the output formatter.

        Parameters
        ----------
        mode : OutputMode
            The output mode to use (human, json, ndjson)

        Examples
        --------
        >>> formatter = OutputFormatter(OutputMode.JSON)
        >>> formatter.mode
        <OutputMode.JSON: 'json'>
        """
        self.mode = mode
        self._json_buffer: list[OutputPayload] = []
        self._text_sink: collections.abc.Callable[[str], None] | None = None

    @contextlib.contextmanager
    def redirect_text(
        self,
        sink: collections.abc.Callable[[str], None] | None,
    ) -> collections.abc.Generator[None]:
        r"""Route human-mode ``emit_text`` writes through ``sink`` while active.

        Examples
        --------
        >>> seen: list[str] = []
        >>> fmt = OutputFormatter(OutputMode.HUMAN)
        >>> with fmt.redirect_text(seen.append):
        ...     fmt.emit_text("hello")
        >>> seen
        ['hello\n']
        """
        previous = self._text_sink
        self._text_sink = sink
        try:
            yield
        finally:
            self._text_sink = previous

    def emit(self, data: OutputPayload | PlanEntry | PlanSummary) -> None:
        """Emit a data event.

        Parameters
        ----------
        data : OutputPayload | PlanEntry | PlanSummary
            Event data to emit. PlanEntry and PlanSummary instances are serialised
            automatically.
        """
        payload: OutputPayload
        if isinstance(data, (PlanEntry, PlanSummary)):
            payload = data.to_payload()
        else:
            payload = data

        if self.mode == OutputMode.NDJSON:
            # Stream one JSON object per line immediately
            write_stdout(json.dumps(payload) + "\n")
        elif self.mode == OutputMode.JSON:
            # Buffer for later output as single array
            self._json_buffer.append(payload)
        # Human mode: handled by specific command implementations

    def emit_text(self, text: str) -> None:
        """Emit human-readable text (only in HUMAN mode).

        Parameters
        ----------
        text : str
            Text to output
        """
        if self.mode == OutputMode.HUMAN:
            if self._text_sink is not None:
                self._text_sink(text + "\n")
            else:
                write_stdout(text + "\n")

    def finalize(self) -> None:
        """Finalize output (flush JSON buffer if needed)."""
        if self.mode == OutputMode.JSON:
            write_stdout(json.dumps(self._json_buffer, indent=2) + "\n")
            self._json_buffer.clear()


def stdin_is_terminal() -> bool:
    """Return whether someone can type an answer on standard input.

    Examples
    --------
    >>> import io
    >>> monkeypatch = getfixture("monkeypatch")
    >>> monkeypatch.setattr("sys.stdin", io.StringIO("a line of a script"))
    >>> stdin_is_terminal()
    False

    Python has no standard input at all after ``<&-``:

    >>> monkeypatch.setattr("sys.stdin", None)
    >>> stdin_is_terminal()
    False
    """
    return sys.stdin is not None and bool(sys.stdin.isatty())


def ask(prompt: str, *, hint: str = "use --yes to skip the question") -> str:
    r"""Show *prompt* and return the answer typed after it.

    Input that does not come from a terminal is left unread. It may be the list
    that a shell loop reads, or a pipe that never sends anything.

    Parameters
    ----------
    prompt : str
        The question.
    hint : str
        What to type instead, for the error message.

    Raises
    ------
    EOFError
        When the terminal ends the input before an answer, as Ctrl-D does.
    vcspull.exc.VCSPullError
        When standard input is not a terminal, or when nobody can see the
        question because the reader of standard output closed the pipe.

    Examples
    --------
    >>> import io
    >>> class Terminal(io.StringIO):
    ...     def isatty(self) -> bool:
    ...         return True
    >>> monkeypatch = getfixture("monkeypatch")
    >>> monkeypatch.setattr("sys.stdin", Terminal("y\n"))
    >>> ask("Import? [y/N]: ")
    Import? [y/N]: 'y'

    >>> monkeypatch.setattr("sys.stdin", io.StringIO("y\n"))
    >>> ask("Import? [y/N]: ")
    Traceback (most recent call last):
    ...
    vcspull.exc.VCSPullError: cannot ask for confirmation, because standard
    input is not a terminal; use --yes to skip the question
    """
    if not stdin_is_terminal():
        msg = (
            "cannot ask for confirmation, because standard input is not a "
            f"terminal; {hint}"
        )
        raise VCSPullError(msg)
    if not sys.stdout.isatty():
        # input() does not say that its prompt could not be written.
        if not write_stdout(prompt):
            msg = (
                "cannot ask for confirmation, because the reader of the output "
                f"closed the pipe; {hint}"
            )
            raise VCSPullError(msg)
        prompt = ""
    return input(prompt)


def get_output_mode(json_flag: bool, ndjson_flag: bool) -> OutputMode:
    """Determine output mode from command flags.

    Parameters
    ----------
    json_flag : bool
        Whether --json was specified
    ndjson_flag : bool
        Whether --ndjson was specified

    Returns
    -------
    OutputMode
        The determined output mode (NDJSON takes precedence over JSON)

    Examples
    --------
    >>> get_output_mode(json_flag=False, ndjson_flag=False)
    <OutputMode.HUMAN: 'human'>
    >>> get_output_mode(json_flag=True, ndjson_flag=False)
    <OutputMode.JSON: 'json'>
    >>> get_output_mode(json_flag=True, ndjson_flag=True)
    <OutputMode.NDJSON: 'ndjson'>
    """
    if ndjson_flag:
        return OutputMode.NDJSON
    if json_flag:
        return OutputMode.JSON
    return OutputMode.HUMAN
