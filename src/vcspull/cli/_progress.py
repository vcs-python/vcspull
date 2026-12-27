"""Live status indicator for ``vcspull sync``.

Shows the user which repository is currently being synced and how long it has
been running. In a TTY a single-line braille spinner refreshes every ~100 ms
(or a compacted active-row footer with a 1-line summary header when ``slots > 1``);
elsewhere (pipes, CI logs) a once-on-start line is followed by periodic
"still syncing" heartbeats so the output stream keeps moving without flooding
the log.

Inspired by ``tmuxp``'s spinner module -- stdlib + ANSI only, no ``rich``
dependency.
"""

from __future__ import annotations

import atexit
import collections
import collections.abc
import dataclasses
import datetime as dt
import io
import itertools
import logging
import os
import re
import shutil
import sys
import threading
import time
import typing as t
import unicodedata

from ._colors import ColorMode, Colors, get_color_mode

if t.TYPE_CHECKING:
    import types
    from typing import Self

log = logging.getLogger(__name__)


# ANSI escape sequences
_HIDE_CURSOR = "\033[?25l"
_SHOW_CURSOR = "\033[?25h"
_ERASE_LINE = "\033[2K"
_CURSOR_TO_COL0 = "\r"
#: Synchronized-output bracket -- modern terminals (kitty, iTerm2, WezTerm,
#: recent xterm) buffer everything between these markers and flip to the
#: new state atomically. Terminals that don't recognise the sequence ignore
#: it, so this is a safe belt-and-braces against mid-frame tearing when the
#: spinner redraws while ``progress_cb`` writes from another thread.
_SYNC_START = "\x1b[?2026h"
_SYNC_END = "\x1b[?2026l"

#: Braille spinner frames -- same glyphs tmuxp uses; modern terminals
#: render them crisply and the rotation reads cleaner than the
#: ASCII ``|/-\`` set. On exotic terminals that can't render Unicode the
#: cells fall back to their Braille block without breaking output.
_SPINNER_FRAMES = "⠋⠙⠹⠸⠼⠴⠦⠧⠇⠏"

#: Default panel height for the live trail above the spinner. Same value
#: tmuxp uses for ``before_script`` script output (see
#: ``~/work/python/tmuxp/src/tmuxp/cli/_progress.py:42``). 3 rows is enough
#: to give the user "what just happened" + a couple of lines of context
#: without dominating the screen. ``0`` hides the panel entirely.
_DEFAULT_OUTPUT_LINES = 3

#: How often to refresh the spinner line in the TTY path.
_TTY_REFRESH_INTERVAL = 0.1

#: Initial grace period in parallel TTY mode before painting the footer, so
#: already-current local batches finish without a 1-frame spinner flash.
_MULTIROW_GRACE_SECONDS = 0.08

#: How often to emit a "still syncing" heartbeat line in the non-TTY path.
_HEARTBEAT_INTERVAL = 30.0

_ANSI_CSI_RE = re.compile(r"\x1b\[[0-9;?]*[ -/]*[@-~]")

# Track indicators that have hidden the cursor so we can restore it on atexit
# even if the interpreter crashes mid-sync and no ``finally`` block fires.
_ACTIVE_INDICATORS: set[SyncStatusIndicator] = set()


def _char_width(ch: str) -> int:
    """Return terminal column width for a single Unicode character."""
    code = ord(ch)
    if code < 32 or code == 0x7F:
        return 0
    if unicodedata.category(ch) in {"Mn", "Me", "Cf"}:
        return 0
    if unicodedata.east_asian_width(ch) in {"W", "F"}:
        return 2
    return 1


def strip_colors(text: str) -> str:
    r"""Return *text* without its color codes.

    Examples
    --------
    >>> strip_colors("\x1b[31m✗\x1b[0m Failed")
    '✗ Failed'
    """
    return _ANSI_CSI_RE.sub("", text)


def _display_width(text: str) -> int:
    r"""Return visible terminal cell width of ``text`` stripped of ANSI CSI codes.

    Examples
    --------
    >>> _display_width("\x1b[36mcodex\x1b[0m")
    5
    >>> _display_width("⠹ Syncing [4/16] · 1.2s")
    23
    """
    plain = _ANSI_CSI_RE.sub("", text)
    return sum(_char_width(ch) for ch in plain)


def _truncate_to_width(text: str, max_width: int) -> str:
    """Truncate plain ``text`` to at most ``max_width`` terminal cells with ``…``.

    Examples
    --------
    >>> _truncate_to_width("short", 10)
    'short'
    >>> _truncate_to_width("very-long-repository-name", 10)
    'very-long…'
    """
    if max_width <= 0:
        return ""
    if _display_width(text) <= max_width:
        return text
    if max_width == 1:
        return "…"
    budget = max_width - 1
    out: list[str] = []
    used = 0
    for ch in text:
        w = _char_width(ch)
        if used + w > budget:
            break
        out.append(ch)
        used += w
    return "".join(out).rstrip() + "…"


def _reflow_physical_rows(
    row_widths: collections.abc.Sequence[int],
    cur_cols: int,
    cur_lines: int | None = None,
) -> int:
    """Compute physical rows occupied by ``row_widths`` after narrowing to ``cur_cols``.

    Examples
    --------
    >>> _reflow_physical_rows([23, 72, 65, 31], 100)
    4
    >>> _reflow_physical_rows([23, 72, 65, 31], 58)
    6
    >>> _reflow_physical_rows([23, 72, 65, 31], 58, cur_lines=4)
    4
    """
    cols = max(1, cur_cols)
    phys = sum(max(1, (max(1, w) + cols - 1) // cols) for w in row_widths)
    if cur_lines is not None:
        return min(phys, max(1, cur_lines))
    return phys


def _erase_footer_seq(
    row_widths: collections.abc.Sequence[int],
    cur_cols: int,
    cur_lines: int | None = None,
) -> str:
    r"""Build upward pre-erase ANSI sequence for ``row_widths`` at ``cur_cols``.

    Examples
    --------
    >>> _erase_footer_seq([], 80)
    ''
    >>> _erase_footer_seq([72], 58) == "\r\x1b[2K\x1b[1A\r\x1b[2K"
    True
    """
    if not row_widths:
        return ""
    phys_rows = _reflow_physical_rows(row_widths, cur_cols, cur_lines)
    return "\r\x1b[2K" + ("\x1b[1A\r\x1b[2K" * (phys_rows - 1))


def _sanitize_progress_snippet(text: str) -> str:
    r"""Extract the most recent single-line progress snippet from worker output.

    Examples
    --------
    >>> _sanitize_progress_snippet("Receiving objects: 10%\rReceiving objects: 64%\r")
    'Receiving objects: 64%'
    """
    plain = _ANSI_CSI_RE.sub("", text)
    segments = [seg.strip() for seg in re.split(r"[\r\n]+", plain) if seg.strip()]
    if not segments:
        return ""
    return " ".join(segments[-1].split())


def _consume_progress_frames(buf: str, chunk: str) -> tuple[str, str]:
    r"""Buffer partial reads up to ``\r`` or ``\n``; return ``(remainder, latest)``.

    Examples
    --------
    >>> rem, snippet = _consume_progress_frames("", "Receiving o")
    >>> (rem, snippet)
    ('Receiving o', '')
    >>> _consume_progress_frames(rem, "bjects: 100% (4/4), done.\r")
    ('', 'Receiving objects: 100% (4/4), done.')
    """
    combined = buf + chunk
    last_sep = max(combined.rfind("\r"), combined.rfind("\n"))
    if last_sep == -1:
        return combined, ""
    return combined[last_sep + 1 :], _sanitize_progress_snippet(combined[:last_sep])


def drain_complete_lines(
    buf: str,
    chunk: str,
    *,
    flush_all: bool = False,
    strip_ansi: bool = False,
) -> tuple[str, list[str]]:
    r"""Buffer partial chunks into complete ``\n``-terminated lines without ``\r``.

    Examples
    --------
    >>> rem, lines = drain_complete_lines("", "Cloning into ")
    >>> lines
    []
    >>> rem, lines = drain_complete_lines(rem, "'repo'...\n")
    >>> (rem, lines)
    ('', ["Cloning into 'repo'..."])

    A chunk can end after a ``\r``, before the text that replaces the line:

    >>> rem, lines = drain_complete_lines("", "Receiving: 75%\r")
    >>> drain_complete_lines(rem, "Receiving: 100%, done.\n")
    ('', ['Receiving: 100%, done.'])
    """
    combined = buf + chunk
    parts = combined.split("\n")
    remainder = "" if flush_all else parts.pop()
    if "\r" in remainder and not flush_all:
        # The next chunk replaces the text before a final "\r", so keep both.
        redrawn = "\r" if remainder.endswith("\r") else ""
        r_parts = [p for p in remainder.split("\r") if p.strip()]
        remainder = r_parts[-1] + redrawn if r_parts else ""
    lines: list[str] = []
    for raw in parts:
        cleaned = _ANSI_CSI_RE.sub("", raw) if strip_ansi else raw
        r_segs = [p.rstrip() for p in cleaned.split("\r") if p.strip()]
        if r_segs:
            lines.append(r_segs[-1])
    return remainder, lines


class PlainProgress:
    r"""Write a command's output as whole lines, where nothing can be redrawn.

    A redrawn line is written once, as it ends up, and an empty one not at all.

    Examples
    --------
    >>> written: list[str] = []
    >>> progress = PlainProgress(written.append)
    >>> for chunk in ("Counting: 50%\r", "Counting: 100%, done.\n", "\r", "\r\n", "Up"):
    ...     progress(chunk, dt.datetime.now())
    >>> written
    ['Counting: 100%, done.\n']
    >>> progress.finish()
    >>> written[-1]
    'Up\n'
    """

    def __init__(self, write: collections.abc.Callable[[str], object]) -> None:
        self._write = write
        self._lock = threading.Lock()
        self._rest = ""

    def __call__(self, output: str, timestamp: dt.datetime) -> None:
        """Take one chunk of output, which may end within a line."""
        self._drain(output)

    def finish(self) -> None:
        """Write a last line that has no newline."""
        self._drain("", flush_all=True)

    def _drain(self, output: str, *, flush_all: bool = False) -> None:
        with self._lock:
            self._rest, lines = drain_complete_lines(
                self._rest, output, flush_all=flush_all, strip_ansi=True
            )
            if lines:
                self._write("".join(f"{line}\n" for line in lines))


@dataclasses.dataclass(slots=True)
class _SlotState:
    """In-flight repository state for one worker slot.

    Attributes
    ----------
    name : str
        Repository display name.
    started_at : float
        Monotonic timestamp when the slot started.
    last_heartbeat_at : float
        Monotonic timestamp of the slot's last non-TTY heartbeat.
    last_message : str
        Latest sanitized progress message from the worker subprocess.
    line_buf : str
        Buffered partial line for non-TTY line-serialized progress output.
    """

    name: str
    started_at: float
    last_heartbeat_at: float
    last_message: str = ""
    line_buf: str = ""


def _restore_cursors_on_exit() -> None:
    """Restore the cursor for every indicator that still has it hidden."""
    for indicator in list(_ACTIVE_INDICATORS):
        # atexit handlers that raise are swallowed by the interpreter, so we
        # log-and-swallow here to leave a breadcrumb for debugging without
        # masking other shutdown tasks.
        _close_indicator_quietly(indicator)


def _close_indicator_quietly(indicator: SyncStatusIndicator) -> None:
    try:
        indicator.close()
    except Exception as exc_obj:
        log.debug("Error restoring spinner cursor: %s", exc_obj)


atexit.register(_restore_cursors_on_exit)


class SyncStatusIndicator:
    """Owns the "which repo is running now" UI for a sync session.

    In sequential mode (``slots == 1``), callers drive the indicator with
    :meth:`start_repo` / :meth:`stop_repo`, or via the context manager
    returned by :meth:`repo`. In parallel mode (``slots > 1``), callers drive
    worker slots with :meth:`start_slot`, :meth:`update_slot`, and
    :meth:`finish_slot`.
    """

    def __init__(
        self,
        *,
        enabled: bool = True,
        stream: t.TextIO | None = None,
        tty: bool | None = None,
        colors: Colors | None = None,
        output_lines: int = _DEFAULT_OUTPUT_LINES,
        slots: int = 1,
        total_repos: int = 0,
        size_provider: collections.abc.Callable[[], tuple[int, int]] | None = None,
    ) -> None:
        self._stream = stream if stream is not None else sys.stdout
        # Respect the explicit tty override (tests, ``--color=never``) but
        # default to whatever the stream actually reports.
        self._tty = (
            tty
            if tty is not None
            else bool(getattr(self._stream, "isatty", lambda: False)())
        )
        # A disabled indicator is a no-op -- it still honours the public API so
        # callers don't need if/else ladders around every sync.
        self._enabled = enabled
        # Default to a NEVER-colour palette so a caller that builds an
        # indicator without wiring in the shared ``Colors`` still gets sane
        # plain-text output -- nothing worse than ANSI codes leaking into
        # captured streams in tests.
        self._colors = colors if colors is not None else Colors(ColorMode.NEVER)
        self._size_provider = size_provider

        # Live-trail panel above the spinner. ``0`` disables the panel and
        # ``add_output_line`` falls back to plain ``write()`` semantics.
        # ``-1`` means unbounded -- rare; useful when piping ``-vv`` output
        # through a pager.
        self._output_lines = output_lines
        if output_lines > 0:
            self._panel_buffer: collections.deque[str] = collections.deque(
                maxlen=output_lines,
            )
        elif output_lines < 0:
            self._panel_buffer = collections.deque()
        else:
            # Zero-capacity sentinel so ``maxlen == 0`` is the disabled signal.
            self._panel_buffer = collections.deque(maxlen=0)
        # Number of panel rows physically rendered last tick. The next
        # render walks back this many lines (plus one for the spinner) to
        # erase the previous frame.
        self._panel_visible_lines = 0

        self._num_slots = max(1, slots)
        self._total_repos = max(0, total_repos)
        self._completed_repos = 0
        self._batch_started_at: float | None = None
        self._slots: list[_SlotState | None] = [None] * self._num_slots
        self._prev_row_widths: list[int] = []
        self._multirow_drawn_once = False
        self._current_frame = _SPINNER_FRAMES[0]

        self._lock = threading.Lock()
        self._thread: threading.Thread | None = None
        self._stop_event = threading.Event()
        self._active_repo: str | None = None
        self._repo_started_at: float | None = None
        self._last_heartbeat_at: float | None = None
        self._last_line_len = 0
        self._cursor_hidden = False

    # ------------------------------------------------------------------
    # Public API
    # ------------------------------------------------------------------

    def start_repo(self, name: str) -> None:
        """Mark ``name`` as the currently-running repository.

        Examples
        --------
        >>> import io
        >>> from vcspull.cli._progress import SyncStatusIndicator
        >>> indicator = SyncStatusIndicator(
        ...     enabled=True, stream=io.StringIO(), tty=False
        ... )
        >>> indicator.start_repo("clap")
        >>> indicator._active_repo
        'clap'
        >>> indicator.close()
        """
        if not self._enabled:
            return

        with self._lock:
            self._active_repo = name
            now = time.monotonic()
            self._repo_started_at = now
            self._last_heartbeat_at = now
            # Fresh trail per repo: drop any leftover panel lines from
            # the previous repository so the user only sees activity for
            # the active one.
            self._panel_buffer.clear()

        if self._tty:
            self._ensure_tty_thread(hide_cursor_now=True)
        else:
            # Emit a single start line so even log-collecting CI shows which
            # repo is in flight. Capital ``Syncing`` matches the permanent
            # ``Synced``/``Timed out`` leading-cap pattern.
            self._emit_line(f"Syncing {name}")

    def stop_repo(self, final_line: str | None = None) -> bool:
        """Stop the active-repo indicator and collapse the panel.

        When ``final_line`` is provided AND the indicator is actively
        rendering on a TTY, write ``final_line`` *as the spinner-erase*
        in one atomic ANSI write (under the same lock the render loop
        holds). The spinner row morphs in place into the permanent
        line; panel rows above are erased; cursor advances to the row
        below. Returns ``True`` when the line was written by the
        indicator, so the caller can skip its own ``formatter.emit_text``
        and avoid the double-print artefact reporters have seen.

        Returns ``False`` when:
        - the indicator is disabled (``--color=never``, JSON output);
        - we're running headless (non-TTY pipe / CI / capsys);
        - no ``final_line`` was provided (caller will emit_text itself).

        In every False case the caller is responsible for printing its
        own permanent line through the formatter as before.

        Examples
        --------
        >>> import io
        >>> from vcspull.cli._progress import SyncStatusIndicator
        >>> indicator = SyncStatusIndicator(
        ...     enabled=True, stream=io.StringIO(), tty=False
        ... )
        >>> indicator.start_repo("clap")
        >>> indicator.stop_repo()
        False
        >>> indicator.stop_repo(final_line="ignored on non-TTY")
        False
        >>> indicator.close()
        """
        if not self._enabled:
            return False

        with self._lock:
            self._active_repo = None
            self._repo_started_at = None
            self._last_heartbeat_at = None
            panel_visible = self._panel_visible_lines
            had_render = self._last_line_len > 0 or panel_visible > 0
            self._panel_buffer.clear()

            if not self._tty:
                # Headless: nothing was drawn to erase, and the caller
                # still needs to surface ``final_line`` themselves.
                self._panel_visible_lines = 0
                self._last_line_len = 0
                return False

            # Build the atomic clear (and optional replacement) under the
            # lock so a concurrent spinner tick can't squeeze a stale
            # frame in. Layout:
            #
            #   <walk up panel_visible rows from spinner>
            #   <CR>
            #   <DL panel_visible>     # physically remove panel rows
            #   <erase + final_line + \n>      # spinner row replaced
            #
            # DL (``\x1b[Pn M``) deletes lines and scrolls subsequent
            # rows up to fill, so the spinner row's content lands at the
            # cursor row (where the first panel row used to be) and we
            # erase+replace it with ``final_line``. The earlier
            # ``\x1b[2K\n`` per-panel-row pattern only erased *content*;
            # the rows stayed in scrollback as blanks, leaving visible
            # gaps between successive ``✓ Synced ...`` lines.
            parts: list[str] = [_SYNC_START]
            if had_render:
                if panel_visible > 0:
                    parts.append(f"\x1b[{panel_visible}A")
                    parts.append(_CURSOR_TO_COL0)
                    parts.append(f"\x1b[{panel_visible}M")
                else:
                    parts.append(_CURSOR_TO_COL0)
                if final_line is not None:
                    parts.append(_ERASE_LINE + final_line + "\n")
                else:
                    parts.append(_ERASE_LINE)
            parts.append(_SYNC_END)
            try:
                self._stream.write("".join(parts))
                self._stream.flush()
                self._last_line_len = 0
                self._panel_visible_lines = 0
            except (OSError, ValueError):
                return False

        return final_line is not None and had_render

    def add_output_line(self, text: str) -> None:
        r"""Push streamed subprocess output into the live trail panel.

        ``text`` may contain multiple newline-separated lines (libvcs's
        progress callback delivers chunks, not whole lines). We split,
        drop blank-only fragments, and append each non-blank line to the
        bounded deque. The spinner thread redraws on its own cadence, so
        a chatty subprocess doesn't pace itself against the terminal.

        When the panel is disabled (``output_lines=0``) or the indicator
        is disabled (non-TTY, JSON output, ``--color=never``), fall back
        to :meth:`write` so the bytes still appear -- just without the
        in-place rewriting.

        Examples
        --------
        >>> import io
        >>> from vcspull.cli._progress import SyncStatusIndicator
        >>> indicator = SyncStatusIndicator(
        ...     enabled=True, stream=io.StringIO(), tty=True, output_lines=2
        ... )
        >>> indicator.add_output_line("From github.com/foo/bar\n")
        >>> indicator.add_output_line("   abc..def main -> origin/main\n")
        >>> list(indicator._panel_buffer)
        ['From github.com/foo/bar', '   abc..def main -> origin/main']
        >>> indicator.close()
        """
        if not text:
            return
        # The panel only makes sense in a TTY where the spinner thread
        # actually renders the deque. When the indicator is disabled
        # (JSON / NDJSON / colour=never), or running headless (pipe, CI,
        # capsys), or when the panel is explicitly hidden
        # (``output_lines=0``), fall through to the plain ``write()``
        # path so the bytes still reach the user / test capture.
        if not self.has_panel:
            payload = text if text.endswith("\n") else text + "\n"
            self.write(payload)
            return
        # Whitespace-only chunks (e.g. a stray ``\n`` between progress
        # frames) contribute nothing to the deque -- the inner loop's
        # ``if stripped`` would skip every fragment. Returning here saves
        # the lock acquire + ``splitlines`` call on what is a relatively
        # common pattern from libvcs's progress callback.
        if not text.strip():
            return
        with self._lock:
            for line in text.splitlines():
                stripped = line.rstrip()
                if stripped:
                    self._panel_buffer.append(stripped)

    # ------------------------------------------------------------------
    # Parallel compacted multi-row API
    # ------------------------------------------------------------------

    def start_slot(self, slot_id: int, name: str) -> None:
        """Activate ``slot_id`` for ``name`` in compacted multi-row mode.

        Examples
        --------
        >>> import io
        >>> buf = io.StringIO()
        >>> ind = SyncStatusIndicator(
        ...     enabled=True, stream=buf, tty=False, slots=2, total_repos=4
        ... )
        >>> ind.start_slot(0, "alpha")
        >>> "Syncing alpha" in buf.getvalue()
        True
        >>> ind.close()
        """
        if not self._enabled:
            return

        now = time.monotonic()
        with self._lock:
            if self._batch_started_at is None:
                self._batch_started_at = now
            self._slots[slot_id] = _SlotState(
                name=name,
                started_at=now,
                last_heartbeat_at=now,
            )
            if not self._tty:
                self._write_raw_locked(f"Syncing {name}\n")

        if self._tty:
            self._ensure_tty_thread(hide_cursor_now=False)

    def update_slot(self, slot_id: int, text: str) -> None:
        r"""Record streamed progress ``text`` for ``slot_id``.

        Examples
        --------
        >>> import io
        >>> ind = SyncStatusIndicator(
        ...     enabled=True, stream=io.StringIO(), tty=True, slots=2
        ... )
        >>> ind.start_slot(0, "alpha")
        >>> ind.update_slot(0, "Receiving objects: 42%\r")
        >>> ind._slots[0].last_message if ind._slots[0] else ""
        'Receiving objects: 42%'
        >>> ind.close()
        """
        if not text or not self._enabled:
            return

        with self._lock:
            if not (0 <= slot_id < len(self._slots)):
                return
            slot = self._slots[slot_id]
            if slot is None:
                return
            if self._tty:
                if self._output_lines == 0:
                    return
                slot.line_buf, snippet = _consume_progress_frames(slot.line_buf, text)
                if snippet:
                    slot.last_message = snippet
                return
            slot.line_buf, lines = drain_complete_lines(slot.line_buf, text)
            if lines:
                self._write_raw_locked("".join(line + "\n" for line in lines))

    def finish_slot(self, slot_id: int, final_line: str | None = None) -> bool:
        """Clear ``slot_id``, pre-erase any reflowed footer, and emit ``final_line``.

        Returns ``True`` when ``final_line`` was written atomically on a TTY.

        Examples
        --------
        >>> import io
        >>> buf = io.StringIO()
        >>> ind = SyncStatusIndicator(
        ...     enabled=True, stream=buf, tty=False, slots=2, total_repos=2
        ... )
        >>> ind.start_slot(0, "alpha")
        >>> ind.finish_slot(0, final_line="✓ Synced alpha")
        False
        >>> ind.close()
        """
        if not self._enabled:
            return False

        with self._lock:
            slot = self._slots[slot_id] if 0 <= slot_id < len(self._slots) else None
            if 0 <= slot_id < len(self._slots):
                self._slots[slot_id] = None
            if slot is not None:
                self._completed_repos += 1

            if not self._tty:
                if slot is not None and slot.line_buf:
                    _, trailing = drain_complete_lines(
                        slot.line_buf, "", flush_all=True
                    )
                    if trailing:
                        self._write_raw_locked(
                            "".join(line + "\n" for line in trailing)
                        )
                return False

            cols, term_lines = self._get_terminal_size()
            now = time.monotonic()
            erase = _erase_footer_seq(self._prev_row_widths, cols, term_lines)
            rows = (
                self._build_multirow_rows_locked(
                    self._current_frame, now, cols, term_lines
                )
                if self._multirow_drawn_once and not self._stop_event.is_set()
                else []
            )
            if not erase and final_line is None and not rows:
                self._prev_row_widths = []
                return False

            parts: list[str] = [_SYNC_START]
            if erase:
                parts.append(erase)
            if final_line is not None:
                parts.append(final_line + "\n")
            if rows:
                parts.append("\n".join(_ERASE_LINE + coloured for _, coloured in rows))
            parts.append(_SYNC_END)
            try:
                self._stream.write("".join(parts))
                self._stream.flush()
                self._prev_row_widths = [max(1, w) for w, _ in rows]
            except (OSError, ValueError):
                return False

        return final_line is not None

    def repo(self, name: str) -> _RepoContext:
        """Context manager form of :meth:`start_repo` / :meth:`stop_repo`."""
        return _RepoContext(self, name)

    @property
    def has_panel(self) -> bool:
        """Return whether output lines are shown above the spinner."""
        return self._enabled and self._tty and self._panel_buffer.maxlen != 0

    @property
    def enabled(self) -> bool:
        """Whether the indicator is drawing (TTY + human output + colour)."""
        return self._enabled

    def write(self, text: str) -> None:
        r"""Emit ``text`` without clobbering (or being clobbered by) the spinner.

        When the spinner's TTY loop has drawn a frame, the cursor sits at the
        end of that line and a raw write from another thread would either
        tack onto the spinner line or race the next redraw. Hold the redraw
        lock, delete any rendered panel and spinner rows, write ``text``, then
        let the next tick redraw cleanly below it.

        Examples
        --------
        >>> import io
        >>> stream = io.StringIO()
        >>> indicator = SyncStatusIndicator(enabled=True, stream=stream, tty=True)
        >>> indicator._panel_visible_lines = 2
        >>> indicator.write("logged mid-sync\n")
        >>> stream.getvalue() == "\x1b[2A\r\x1b[3Mlogged mid-sync\n"
        True
        """
        if not text:
            return
        with self._lock:
            try:
                if self._tty and self._num_slots > 1:
                    if self._prev_row_widths:
                        cols, term_lines = self._get_terminal_size()
                        erase = _erase_footer_seq(
                            self._prev_row_widths, cols, term_lines
                        )
                        payload = text if text.endswith("\n") else text + "\n"
                        rows = (
                            self._build_multirow_rows_locked(
                                self._current_frame,
                                time.monotonic(),
                                cols,
                                term_lines,
                            )
                            if self._multirow_drawn_once
                            and not self._stop_event.is_set()
                            else []
                        )
                        parts = [_SYNC_START, erase, payload]
                        if rows:
                            parts.append(
                                "\n".join(
                                    _ERASE_LINE + coloured for _, coloured in rows
                                )
                            )
                        parts.append(_SYNC_END)
                        self._stream.write("".join(parts))
                        self._stream.flush()
                        self._prev_row_widths = [max(1, w) for w, _ in rows]
                        return
                    self._stream.write(text)
                    self._stream.flush()
                    return

                if self._tty:
                    self._clear_seq_block_locked()
                self._stream.write(text)
                self._stream.flush()
                self._last_line_len = 0
                self._panel_visible_lines = 0
            except (OSError, ValueError):
                self._last_line_len = 0
                self._panel_visible_lines = 0

    def close(self) -> None:
        """Stop the background thread and release the TTY cursor.

        Safe to call multiple times; calls after the first are no-ops. Always
        invoked on interpreter shutdown via :mod:`atexit`.
        """
        if not self._enabled:
            return

        self._stop_event.set()
        thread = self._thread
        self._thread = None
        try:
            if thread is not None and thread is not threading.current_thread():
                thread.join(timeout=1.0)
        finally:
            # Erase the whole frame (panel + spinner, or multi-row footer) on
            # close, not just the bottom row -- otherwise leftover rows linger
            # in scrollback when the indicator is closed mid-repo (e.g. on
            # KeyboardInterrupt before ``stop_repo`` / ``finish_slot``).
            self._clear_block()
            if self._cursor_hidden:
                try:
                    self._stream.write(_SHOW_CURSOR)
                    self._stream.flush()
                except (OSError, ValueError):
                    pass
                self._cursor_hidden = False
            _ACTIVE_INDICATORS.discard(self)

    # ------------------------------------------------------------------
    # Internals
    # ------------------------------------------------------------------

    def _get_terminal_size(self) -> tuple[int, int]:
        if self._size_provider is not None:
            cols, lines = self._size_provider()
            return (max(1, cols), max(1, lines))
        try:
            fd = self._stream.fileno()
        except (AttributeError, OSError, ValueError):
            return (80, 24)
        try:
            sz = os.get_terminal_size(fd)
            if sz.columns > 0 and sz.lines > 0:
                return (sz.columns, sz.lines)
        except OSError:
            pass
        fallback = shutil.get_terminal_size((80, 24))
        return (max(1, fallback.columns), max(1, fallback.lines))

    def _write_raw_locked(self, text: str) -> None:
        try:
            self._stream.write(text)
            self._stream.flush()
        except (OSError, ValueError):
            pass

    def _ensure_tty_thread(self, *, hide_cursor_now: bool = True) -> None:
        if self._thread is not None and self._thread.is_alive():
            return

        if hide_cursor_now and not self._cursor_hidden:
            try:
                self._stream.write(_HIDE_CURSOR)
                self._stream.flush()
            except (OSError, ValueError):
                return
            self._cursor_hidden = True
            _ACTIVE_INDICATORS.add(self)

        self._stop_event.clear()
        self._thread = threading.Thread(
            target=self._tty_loop,
            daemon=True,
            name="vcspull-sync-indicator",
        )
        self._thread.start()

    def _tty_loop(self) -> None:
        frames = itertools.cycle(_SPINNER_FRAMES)
        if self._num_slots > 1:
            if self._stop_event.wait(_MULTIROW_GRACE_SECONDS):
                return
            while not self._stop_event.is_set():
                frame = next(frames)
                self._render_multirow_tty(frame)
                self._stop_event.wait(_TTY_REFRESH_INTERVAL)
            return

        while not self._stop_event.is_set():
            frame = next(frames)
            with self._lock:
                name = self._active_repo
                started = self._repo_started_at
            if name is not None and started is not None:
                elapsed = time.monotonic() - started
                self._render_tty(frame, name, elapsed)
            else:
                self._clear_line()
            self._stop_event.wait(_TTY_REFRESH_INTERVAL)

    def _format_slot_row(
        self,
        frame: str,
        slot: _SlotState,
        now: float,
        max_cols: int,
    ) -> tuple[int, str]:
        elapsed = max(0.0, now - slot.started_at)
        elapsed_str = f"{elapsed:4.1f}s"
        clean_name = " ".join(slot.name.splitlines()).replace("\t", " ")
        base_plain = f"{frame} Syncing {clean_name} {elapsed_str}"
        base_w = _display_width(base_plain)
        coloured_frame = self._colors.info(frame)

        if base_w <= max_cols:
            coloured_name = self._colors.info(clean_name)
            base_col = f"{coloured_frame} Syncing {coloured_name} {elapsed_str}"
            if slot.last_message:
                avail_msg = max_cols - base_w - 3
                if avail_msg >= 10:
                    trunc_msg = _truncate_to_width(slot.last_message, avail_msg)
                    msg_w = _display_width(trunc_msg)
                    if msg_w > 0:
                        full_w = base_w + 3 + msg_w
                        full_col = (
                            f"{base_col} {self._colors.muted('·')} "
                            f"{self._colors.muted(trunc_msg)}"
                        )
                        return (max(1, full_w), full_col)
            return (max(1, base_w), base_col)

        prefix_plain = f"{frame} Syncing "
        suffix_plain = f" {elapsed_str}"
        avail_name = (
            max_cols - _display_width(prefix_plain) - _display_width(suffix_plain)
        )
        if avail_name >= 2:
            trunc_name = _truncate_to_width(clean_name, avail_name)
            row_plain = f"{frame} Syncing {trunc_name} {elapsed_str}"
            row_col = (
                f"{coloured_frame} Syncing {self._colors.info(trunc_name)} "
                f"{elapsed_str}"
            )
            return (max(1, _display_width(row_plain)), row_col)

        fallback = _truncate_to_width(
            f"{frame} Syncing {clean_name} {elapsed_str}", max_cols
        )
        return (max(1, _display_width(fallback)), self._colors.info(fallback))

    def _build_multirow_rows_locked(
        self,
        frame: str,
        now: float,
        cols: int,
        term_lines: int,
    ) -> list[tuple[int, str]]:
        eligible = sorted(
            (
                s
                for s in self._slots
                if s is not None
                and (
                    self._multirow_drawn_once
                    or (now - s.started_at) >= _MULTIROW_GRACE_SECONDS
                )
            ),
            key=lambda s: s.started_at,
        )
        if not eligible:
            return []

        max_cols = max(1, cols - 2)
        max_rows = max(1, min(8, term_lines - 3))

        batch_elapsed = max(0.0, now - (self._batch_started_at or now))
        all_active = sum(1 for s in self._slots if s is not None)
        total = max(self._total_repos, self._completed_repos + all_active)
        count_badge = f"[{self._completed_repos}/{total}]"
        header_plain = f"{frame} Syncing {count_badge} · {batch_elapsed:.1f}s"
        if _display_width(header_plain) <= max_cols:
            header_vis = _display_width(header_plain)
            header_col = (
                f"{self._colors.info(frame)} Syncing "
                f"{self._colors.muted(count_badge)} "
                f"{self._colors.muted('·')} {batch_elapsed:.1f}s"
            )
        else:
            clamped = _truncate_to_width(header_plain, max_cols)
            header_vis = _display_width(clamped)
            header_col = self._colors.info(clamped)

        if max_rows == 1:
            return [(max(1, header_vis), header_col)]

        n_active = len(eligible)
        if 1 + n_active <= max_rows:
            shown_slots = eligible
            overflow_count = 0
        else:
            shown_count = max_rows - 2
            shown_slots = eligible[:shown_count]
            overflow_count = n_active - shown_count

        rows: list[tuple[int, str]] = [(max(1, header_vis), header_col)]
        rows.extend(
            self._format_slot_row(frame, slot, now, max_cols) for slot in shown_slots
        )

        if overflow_count > 0:
            ov_plain = f"  … +{overflow_count} more syncing"
            if _display_width(ov_plain) <= max_cols:
                ov_vis = _display_width(ov_plain)
                ov_col = self._colors.muted(ov_plain)
            else:
                clamped_ov = _truncate_to_width(ov_plain, max_cols)
                ov_vis = _display_width(clamped_ov)
                ov_col = self._colors.muted(clamped_ov)
            rows.append((max(1, ov_vis), ov_col))

        return rows

    def _render_multirow_tty(self, frame: str) -> None:
        with self._lock:
            if self._stop_event.is_set():
                return
            self._current_frame = frame
            cols, term_lines = self._get_terminal_size()
            now = time.monotonic()
            rows = self._build_multirow_rows_locked(frame, now, cols, term_lines)
            if not rows:
                if self._prev_row_widths:
                    erase = _erase_footer_seq(self._prev_row_widths, cols, term_lines)
                    try:
                        self._stream.write(f"{_SYNC_START}{erase}{_SYNC_END}")
                        self._stream.flush()
                    except (OSError, ValueError):
                        pass
                    self._prev_row_widths = []
                return

            prefix = ""
            if not self._cursor_hidden:
                prefix = _HIDE_CURSOR
                self._cursor_hidden = True
                _ACTIVE_INDICATORS.add(self)

            self._multirow_drawn_once = True
            erase = _erase_footer_seq(self._prev_row_widths, cols, term_lines)
            body = "\n".join(_ERASE_LINE + coloured for _, coloured in rows)
            try:
                self._stream.write(f"{prefix}{_SYNC_START}{erase}{body}{_SYNC_END}")
                self._stream.flush()
                self._prev_row_widths = [max(1, w) for w, _ in rows]
            except (OSError, ValueError):
                pass

    def _render_tty(self, frame: str, name: str, elapsed: float) -> None:
        # Colour the spinner cell AND the repo name so the in-flight line
        # matches the visual rhythm of the permanent ``✓ Synced <name>``
        # line emitted on completion (which uses ``colors.info(name)``).
        # The ``Syncing`` verb stays capitalised for the same reason: on
        # screen ``Syncing flume`` reads as a status badge alongside
        # ``Synced fish-shell`` and ``Timed out codex`` -- consistent
        # leading-cap on the status word.
        coloured_frame = self._colors.info(frame)

        # Hold the lock for the entire render -- snapshot through write --
        # so a concurrent ``stop_repo`` can't tear the frame mid-flight.
        # Rich does the same (see ``rich/live.py`` ``_RefreshThread.run``
        # which acquires ``self.live._lock`` around every refresh and
        # re-checks ``done.is_set()`` inside the lock). The race we're
        # closing: spinner thread captures ``name`` outside the lock, then
        # main thread enters ``stop_repo`` and clears the screen, then the
        # spinner thread (still mid-build) writes a stale frame on top of
        # the new state -- producing the duplicate ``✓ Synced <repo>``
        # artefact reporters have seen.
        with self._lock:
            # Re-check the active repo under the lock. If ``stop_repo``
            # already cleared it, this tick is stale; skip the write so
            # the next tick starts from a clean state.
            if self._active_repo != name:
                return
            cols, term_lines = self._get_terminal_size()
            max_cols = max(1, cols - 2)
            max_panel_rows = max(0, term_lines - 2)

            visible = f"{frame} Syncing {name} ... {elapsed:4.1f}s"
            vis_w = _display_width(visible)
            if vis_w <= max_cols:
                coloured_name = self._colors.info(name)
                line = f"{coloured_frame} Syncing {coloured_name} ... {elapsed:4.1f}s"
            else:
                avail_name = (
                    max_cols
                    - _display_width(f"{frame} Syncing ")
                    - _display_width(f" ... {elapsed:4.1f}s")
                )
                if avail_name >= 2:
                    trunc_name = _truncate_to_width(name, avail_name)
                    visible = f"{frame} Syncing {trunc_name} ... {elapsed:4.1f}s"
                    vis_w = _display_width(visible)
                    line = (
                        f"{coloured_frame} Syncing {self._colors.info(trunc_name)} "
                        f"... {elapsed:4.1f}s"
                    )
                else:
                    visible = _truncate_to_width(visible, max_cols)
                    vis_w = _display_width(visible)
                    line = self._colors.info(visible)

            panel_lines = list(self._panel_buffer)
            cap = self._panel_buffer.maxlen
            if cap and cap > 0 and len(panel_lines) > cap:
                panel_lines = panel_lines[-cap:]
            if len(panel_lines) > max_panel_rows:
                panel_lines = (
                    panel_lines[-max_panel_rows:] if max_panel_rows > 0 else []
                )
            clamped_panel = [
                _truncate_to_width(_ANSI_CSI_RE.sub("", pl), max_cols)
                if _display_width(pl) > max_cols
                else pl
                for pl in panel_lines
            ]
            new_panel_height = len(clamped_panel)
            pad = min(
                max(self._last_line_len - vis_w, 0),
                max(max_cols - vis_w, 0),
            )

            # Build the frame as a single string so the synchronized-output
            # bracket wraps the whole region atomically. Layout:
            #
            #   <move cursor up to top-of-previous-frame>
            #   <erase + panel row 1>\n
            #   <erase + panel row 2>\n
            #   ...
            #   <erase + spinner line>   (no trailing newline; cursor stays)
            parts: list[str] = [_SYNC_START]
            if self._panel_visible_lines:
                # Cursor sits at the spinner row; walk up to the first
                # panel row of the previous frame.
                parts.append(f"\x1b[{self._panel_visible_lines}A")
            parts.append(_CURSOR_TO_COL0)
            parts.extend(
                _ERASE_LINE + panel_line + "\n" for panel_line in clamped_panel
            )
            parts.append(_ERASE_LINE + line + (" " * pad))
            parts.append(_SYNC_END)
            try:
                self._stream.write("".join(parts))
                self._stream.flush()
                # Track the *visible* column count (not the string length
                # with ANSI codes), so the next frame's padding clears
                # exactly the on-screen cells the previous frame occupied.
                self._last_line_len = vis_w
                self._panel_visible_lines = new_panel_height
            except (OSError, ValueError):
                pass

    def _emit_line(self, line: str) -> None:
        with self._lock:
            self._write_raw_locked(line + "\n")

    def _clear_line(self) -> None:
        """Erase only the spinner row (legacy; ``write()`` calls this)."""
        if not self._tty or self._last_line_len == 0:
            return
        try:
            self._stream.write(_CURSOR_TO_COL0 + _ERASE_LINE)
            self._stream.flush()
        except (OSError, ValueError):
            pass
        self._last_line_len = 0

    def _clear_seq_block_locked(self) -> None:
        r"""Delete any rendered sequential panel and spinner rows under ``_lock``.

        Examples
        --------
        >>> import io
        >>> stream = io.StringIO()
        >>> indicator = SyncStatusIndicator(enabled=True, stream=stream, tty=True)
        >>> indicator._panel_visible_lines = 2
        >>> with indicator._lock:
        ...     indicator._clear_seq_block_locked()
        >>> stream.getvalue() == "\x1b[2A\r\x1b[3M"
        True
        """
        if not self._last_line_len and not self._panel_visible_lines:
            return
        total = self._panel_visible_lines + 1
        if self._panel_visible_lines:
            self._stream.write(f"\x1b[{self._panel_visible_lines}A")
        self._stream.write(f"{_CURSOR_TO_COL0}\x1b[{total}M")
        self._last_line_len = 0
        self._panel_visible_lines = 0

    def _clear_block(self) -> None:
        r"""Delete the spinner row and any rendered panel rows above it.

        Used by :meth:`close` to collapse an active sequential panel+spinner
        or parallel multi-row footer via DL (``\x1b[Pn M``) so no blank rows
        remain in scrollback. No-op when nothing is currently rendered on
        screen.

        Examples
        --------
        >>> import io
        >>> stream = io.StringIO()
        >>> indicator = SyncStatusIndicator(enabled=True, stream=stream, tty=True)
        >>> indicator._clear_block()
        >>> stream.getvalue()
        ''
        >>> indicator._panel_visible_lines = 1
        >>> indicator._clear_block()
        >>> stream.getvalue() == "\x1b[1A\r\x1b[2M"
        True
        """
        if not self._tty:
            return
        with self._lock:
            if self._num_slots > 1:
                if not self._prev_row_widths:
                    return
                cols, term_lines = self._get_terminal_size()
                erase = _erase_footer_seq(self._prev_row_widths, cols, term_lines)
                try:
                    self._stream.write(f"{_SYNC_START}{erase}{_SYNC_END}")
                    self._stream.flush()
                except (OSError, ValueError):
                    pass
                self._prev_row_widths = []
                return

            if not self._last_line_len and not self._panel_visible_lines:
                return
            try:
                self._clear_seq_block_locked()
                self._stream.flush()
            except (OSError, ValueError):
                self._last_line_len = 0
                self._panel_visible_lines = 0

    def heartbeat(self) -> None:
        """Emit a non-TTY heartbeat if enough time has passed.

        Called from the main sync loop whenever the caller wants to give the
        user a "still working" signal (e.g. between repositories, or during
        the watchdog poll). The TTY path ignores this because the spinner
        refresh already provides the signal.
        """
        if not self._enabled or self._tty:
            return

        now = time.monotonic()
        if self._num_slots > 1:
            with self._lock:
                lines: list[str] = []
                for slot in self._slots:
                    if slot is None:
                        continue
                    if now - slot.last_heartbeat_at >= _HEARTBEAT_INTERVAL:
                        elapsed = now - slot.started_at
                        lines.append(
                            f"... still syncing {slot.name} ({elapsed:.0f}s elapsed)\n"
                        )
                        slot.last_heartbeat_at = now
                if lines:
                    self._write_raw_locked("".join(lines))
            return

        with self._lock:
            name = self._active_repo
            started = self._repo_started_at
            last = self._last_heartbeat_at
        if name is None or started is None or last is None:
            return
        if now - last < _HEARTBEAT_INTERVAL:
            return

        elapsed = now - started
        self._emit_line(f"... still syncing {name} ({elapsed:.0f}s elapsed)")
        with self._lock:
            self._last_heartbeat_at = now


class _RepoContext:
    """Context-manager helper returned by :meth:`SyncStatusIndicator.repo`."""

    __slots__ = ("_indicator", "_name")

    def __init__(self, indicator: SyncStatusIndicator, name: str) -> None:
        self._indicator = indicator
        self._name = name

    def __enter__(self) -> Self:
        self._indicator.start_repo(self._name)
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: types.TracebackType | None,
    ) -> None:
        self._indicator.stop_repo()


def build_indicator(
    *,
    human: bool,
    color: str,
    stream: t.TextIO | io.StringIO | None = None,
    tty: bool | None = None,
    colors: Colors | None = None,
    output_lines: int = _DEFAULT_OUTPUT_LINES,
    slots: int = 1,
    total_repos: int = 0,
    size_provider: collections.abc.Callable[[], tuple[int, int]] | None = None,
) -> SyncStatusIndicator:
    """Return a ``SyncStatusIndicator`` configured for the current session.

    Disabled when output is non-human (JSON/NDJSON) or when colours are turned
    off -- the latter implies the user wants quiet, machine-friendly output.

    ``output_lines`` controls the live-trail panel above the spinner:
    ``3`` (default) shows the last 3 streamed lines; ``0`` hides the
    panel entirely; ``-1`` is unbounded.
    """
    enabled = human and color != "never"
    # io.StringIO satisfies the TextIO protocol at runtime; tests use this to
    # capture spinner output without wrestling with subclassing.
    concrete_stream: t.Any = stream
    # Resolve the palette from the CLI ``--color`` string when the caller
    # didn't hand us a shared ``Colors`` instance -- keeps ``build_indicator``
    # usable without threading colours through every call site.
    resolved_colors = colors if colors is not None else Colors(get_color_mode(color))
    return SyncStatusIndicator(
        enabled=enabled,
        stream=concrete_stream,
        tty=tty,
        colors=resolved_colors,
        output_lines=output_lines,
        slots=slots,
        total_repos=total_repos,
        size_provider=size_provider,
    )
