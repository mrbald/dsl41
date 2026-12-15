"""Frozen output and bounded client clipboard requests (DL-604)."""

from __future__ import annotations

from collections import deque
from collections.abc import Sequence
from dataclasses import dataclass

from textual.binding import Binding
from textual.widgets import Static, TextArea

SNAPSHOT_BYTES = 6 * 1024 * 1024
TRANSFER_BYTES = 32 * 1024
_CONTROLS = dict.fromkeys((*range(9), *range(11, 32), *range(127, 160)))
_TOO_LARGE = "Copy exceeds 6 MiB or 10,000 lines."
_GAP = "Partial entry, 6 MiB limit or missing plain text."


@dataclass(frozen=True)
class Snapshot:
    text: str
    heading: str
    row: int
    column: int


def snapshot(
    lines: Sequence[str],
    source: str,
    scope: str,
    top: int,
    left: int,
    *,
    advice: str = "Narrow the pager with &.",
) -> Snapshot | str:
    """Check input before joining. Only LF separates lines, including empty ones (DL-604)."""
    if not lines:
        return "No displayed text to copy."
    size = len(lines) - 1
    if len(lines) > 10_000 or sum(map(len, lines)) + size > SNAPSHOT_BYTES:
        return f"{_TOO_LARGE} {advice}"
    for line in lines:
        size += len(line.encode("utf-8"))
        if size > SNAPSHOT_BYTES:
            return f"{_TOO_LARGE} {advice}"
    text = "\n".join(lines).translate(_CONTROLS)
    if not text:
        return "No displayed text to copy."
    count = text.count("\n") + 1
    if count > 10_000:
        return f"{_TOO_LARGE} {advice}"
    # TextArea builds a separate expansion record for every tab (DL-604).
    if text.count("\t") > 65536:
        return f"Copy exceeds 65,536 tabs. {advice}"
    heading = f"Frozen {source}   {count} lines   {len(text.encode('utf-8'))} bytes\n{scope}"
    return Snapshot(text, heading, min(top, count - 1), left)


@dataclass(frozen=True)
class _Write:
    first: int
    end: int
    text: str
    size: int


class ConsoleText:
    """The complete suffix of writes within both the rendered and byte bounds (DL-604)."""

    def __init__(self) -> None:
        self._writes: deque[_Write] = deque()
        self._size = 0

    def record(self, text: str | None, first: int, end: int, floor: int) -> None:
        """A partial or unavailable write ends the previous copyable run."""
        if text is None or len(text) > SNAPSHOT_BYTES or first < floor:
            self._writes.clear()
            self._size = 0
            return
        size = len(text.encode("utf-8"))
        self._writes.append(_Write(first, end, text, size))
        self._size += size
        while self._writes and (
            self._writes[0].first < floor or self._size + len(self._writes) - 1 > SNAPSHOT_BYTES
        ):
            self._size -= self._writes.popleft().size

    def freeze(self, floor: int, rows: int, top: int, left: int) -> Snapshot | str:
        if not self._writes:
            if rows:
                return f"No complete event text to copy. {_GAP}"
            return "No displayed events to copy."
        gap = self._writes[0].first - floor
        scope = "Last 10,000 rendered rows at most. Complete writes within 6 MiB."
        if gap:
            scope += f"\nOmitted {gap} leading rows. {_GAP}"
        row = sum(1 + entry.text.count("\n") for entry in self._writes if entry.end <= floor + top)
        return snapshot(
            [entry.text for entry in self._writes],
            "console events",
            scope,
            row,
            left,
            advice="Try the terminal's own selection and Copy command.",
        )


class CopyArea(TextArea):
    """Keep TextArea selection and consume even a refused copy (DL-604)."""

    BINDINGS = [
        Binding("ctrl+a", "select_all", show=False),
        Binding("enter", "copy", show=False),
    ]

    def __init__(self, text: str) -> None:
        # Document splits on Unicode line separators. Keep their positions in the original
        # logical line and restore them before layout, including final empty lines (DL-604).
        layout = text.replace("\u2028", " ").replace("\u2029", " ")
        super().__init__(layout, read_only=True, soft_wrap=False, show_line_numbers=False)
        if layout != text:
            self.document.lines[:] = text.split("\n")

    def on_unmount(self) -> None:
        # Textual 8.2.8 keeps the area and document in the app's theme watchers until
        # the next theme change. It has no public unwatch. Remove only this area (DL-604).
        watchers = getattr(self.app, "__watchers", {}).get("theme", [])
        watchers[:] = [entry for entry in watchers if entry[0] is not self]

    def action_copy(self) -> None:
        text = self.selected_text
        if not text:
            message = "Select text first. Clipboard unchanged."
        elif len(text) > TRANSFER_BYTES or (size := len(text.encode("utf-8"))) > TRANSFER_BYTES:
            message = "Over 32 KiB. Select less text. Clipboard unchanged."
        else:
            self.app.copy_to_clipboard(text)
            message = f"Requested {size} bytes. Check the paste in your client."
        self.screen.query_one("#copy-result", Static).update(message)
