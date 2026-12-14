"""Mouse selection over the read-only part of the terminal, in display cells."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from types import NotImplementedType

from prompt_toolkit.data_structures import Point
from prompt_toolkit.layout import Container, HSplit
from prompt_toolkit.layout.controls import UIControl
from prompt_toolkit.layout.mouse_handlers import MouseHandlers
from prompt_toolkit.layout.screen import Char, Screen, WritePosition
from prompt_toolkit.mouse_events import MouseButton, MouseEvent, MouseEventType


@dataclass
class Selection:
    anchor: Point | None = None
    tip: Point | None = None
    dragging: bool = False
    frame: list[list[Char]] | None = None

    def clear(self) -> None:
        self.anchor = self.tip = self.frame = None
        self.dragging = False

    @property
    def active(self) -> bool:
        return self.anchor is not None and self.tip is not None

    def drag(self, event: MouseEvent, screen: Screen, width: int, height: int) -> None:
        pos = event.position
        if event.event_type == MouseEventType.MOUSE_DOWN:
            original = self.frame
            self.clear()
            if event.button in (MouseButton.LEFT, MouseButton.UNKNOWN):
                # Keep the original text stable while new messages arrive.
                self.frame = original or [[screen.data_buffer[y][x] for x in range(width)]
                                          for y in range(height)]
                self.anchor = pos
                self.dragging = True
        elif self.dragging:
            self.tip = pos if pos != self.anchor else None
            if event.event_type == MouseEventType.MOUSE_UP:
                self.dragging = False
                if not self.text().strip():
                    self.clear()

    def spans(self) -> list[tuple[int, int, int]]:
        if not self.frame or self.anchor is None or self.tip is None:
            return []
        a, b = sorted((self.anchor, self.tip), key=lambda p: (p.y, p.x))
        spans = []
        for y in range(a.y, b.y + 1):
            line = self.frame[y]
            start = a.x if y == a.y else 0
            # The trailing cell of a wide character has an empty placeholder.
            if start and not line[start].char:
                start -= 1
            end = b.x + 1 if y == b.y else len(line)
            spans.append((y, start, end))
        return spans

    def text(self) -> str:
        if not self.frame:
            return ""
        return "\n".join("".join(c.char for c in self.frame[y][start:end]).rstrip()
                         for y, start, end in self.spans())

    def draw(self, screen: Screen, width: int, height: int) -> None:
        if not self.frame:
            return
        if len(self.frame) != height or len(self.frame[0]) != width:
            self.clear()
            return
        for y, row in enumerate(self.frame):
            screen.data_buffer[y].update(enumerate(row))
        for y, start, end in self.spans():
            for x in range(start, end):
                char = self.frame[y][x]
                if char.char:
                    screen.data_buffer[y][x] = Char(char.char, char.style + " class:drag-selection")


class SelectableLayout(HSplit):
    """The transcript, live rows and question card share one selection surface.

    Capture real screen coordinates before Window converts them to string
    offsets. Leave the editable buffers and completion menus to prompt_toolkit.
    """

    def __init__(self, children: list[Container], selection: Selection,
                 selectable: tuple[UIControl, ...], picker: UIControl,
                 scroll: Callable[[int], None]) -> None:
        super().__init__(children)
        self.selection = selection
        self.selectable = selectable
        self.picker = picker
        self.scroll = scroll

    def write_to_screen(self, screen: Screen, mouse_handlers: MouseHandlers,
                        write_position: WritePosition, parent_style: str,
                        erase_bg: bool, z_index: int | None) -> None:
        super().write_to_screen(screen, mouse_handlers, write_position, parent_style,
                                erase_bg, z_index)
        # Keep the question footer live: it displays the copy hint.
        height = max((p.ypos + p.height - int(w.content is self.picker)
                      for w, p in screen.visible_windows_to_write_positions.items()
                      if p.height and (w.content in self.selectable or w.content is self.picker)),
                     default=0)
        width = write_position.width
        self.selection.draw(screen, width, height)

        def mouse(event: MouseEvent) -> NotImplementedType | None:
            if event.event_type in (MouseEventType.SCROLL_UP, MouseEventType.SCROLL_DOWN):
                self.scroll(3 if event.event_type == MouseEventType.SCROLL_UP else -3)
            elif event.button != MouseButton.NONE:
                self.selection.drag(event, screen, width, height)
            else:
                return NotImplemented
            return None

        mouse_handlers.set_mouse_handler_for_range(0, width, 0, height, mouse)
        if self.selection.dragging and height:
            # A release below the last live row should still finish the drag.
            def below(event: MouseEvent) -> NotImplementedType | None:
                if event.event_type == MouseEventType.MOUSE_UP:
                    last = MouseEvent(Point(width - 1, height - 1), event.event_type,
                                      event.button, event.modifiers)
                    self.selection.drag(last, screen, width, height)
                    return None
                if event.event_type == MouseEventType.MOUSE_DOWN:
                    self.selection.clear()
                return NotImplemented

            mouse_handlers.set_mouse_handler_for_range(0, width, height, write_position.height, below)
