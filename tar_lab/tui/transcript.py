"""Scrollable, width-aware history for the interactive terminal screen."""

from __future__ import annotations

from io import StringIO

from prompt_toolkit.formatted_text import ANSI, StyleAndTextTuples, to_formatted_text
from prompt_toolkit.formatted_text.utils import split_lines
from prompt_toolkit.layout.controls import UIContent, UIControl
from prompt_toolkit.mouse_events import MouseEvent, MouseEventType
from rich.console import Console, RenderableType
from rich.segment import Segment
from rich.text import Text


class Transcript(UIControl):
    def __init__(self) -> None:
        self.items: list[RenderableType] = []
        self._width = 0
        self._lines: dict[int, list[StyleAndTextTuples]] = {}
        self.page_height = 1
        self.open_question = ""
        self._end: int | None = None
        self._offset = 0

    def clear(self) -> None:
        self.items.clear()
        self._lines.clear()
        self._end = None
        self._offset = 0

    def scroll(self, rows: int) -> None:
        if self._end is None:
            self._end = len(self.items)
        self._offset = max(0, self._offset + rows)
        if self._offset == 0:
            self._end = None

    def mouse_handler(self, mouse_event: MouseEvent) -> None:
        if mouse_event.event_type == MouseEventType.SCROLL_UP:
            self.scroll(3)
        elif mouse_event.event_type == MouseEventType.SCROLL_DOWN:
            self.scroll(-3)

    def _render_item(self, index: int, width: int) -> list[StyleAndTextTuples]:
        stream = StringIO()
        console = Console(file=stream, width=width, height=self.page_height, force_terminal=True,
                          highlight=False)
        # Flowing chat blocks yield logical lines; tables and panels lay themselves
        # out at this width. Fold the former to physical rows, preserving Rich styles.
        for line in Segment.split_lines(console.render(self.items[index])):
            text = Text()
            for segment in line:
                if not segment.control:
                    text.append(segment.text, segment.style)
            console.print(text)
        return list(split_lines(to_formatted_text(ANSI(stream.getvalue()))))[:-1]

    def create_content(self, width: int, height: int) -> UIContent:
        if width != self._width:
            self._width = width
            self._lines.clear()
        self.page_height = max(1, height)
        end = len(self.items) if self._end is None else self._end
        rows: list[StyleAndTextTuples] = []
        for i in range(end - 1, -1, -1):
            if self.open_question and getattr(self.items[i], "question_id", None) == self.open_question:
                continue
            if i not in self._lines:
                self._lines[i] = self._render_item(i, max(1, width))
            rows.extend(reversed(self._lines[i]))
            if len(rows) >= height + self._offset:
                break
        self._offset = min(self._offset, max(0, len(rows) - height))
        if not self._offset:
            self._end = None
        page = rows[self._offset:self._offset + height][::-1] or [[]]
        return UIContent(get_line=page.__getitem__, line_count=len(page), show_cursor=False)
