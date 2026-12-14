from pathlib import Path

import pytest
from prompt_toolkit.data_structures import Point
from prompt_toolkit.layout.screen import Char, Screen
from prompt_toolkit.mouse_events import MouseButton, MouseEvent, MouseEventType

from tar_lab.tui import clipboard
from tar_lab.tui.selection import Selection


def _event(kind: MouseEventType, x: int, y: int) -> MouseEvent:
    return MouseEvent(Point(x, y), kind, MouseButton.LEFT, frozenset())


def _screen() -> Screen:
    screen = Screen()
    for y, cells in enumerate((["a", "字", "", "x"], ["b", "c", "d"])):
        for i, ch in enumerate(cells):
            screen.data_buffer[y][i] = Char(ch, "bold")
    return screen


@pytest.mark.parametrize("reverse", [False, True])
def test_drag_mixed_cells_and_refresh(reverse: bool) -> None:
    screen = _screen()
    selection = Selection()
    a, b = (2, 0), (1, 1)
    if reverse:
        a, b = b, a
    selection.drag(_event(MouseEventType.MOUSE_DOWN, *a), screen, 8, 2)
    assert not selection.active
    selection.drag(_event(MouseEventType.MOUSE_MOVE, *b), screen, 8, 2)
    new = Screen()
    selection.draw(new, 8, 2)
    assert new.data_buffer[0][1].char == "字"
    assert "drag-selection" in new.data_buffer[0][1].style
    assert "drag-selection" not in new.data_buffer[0][0].style
    selection.drag(_event(MouseEventType.MOUSE_UP, *b), new, 8, 2)
    assert selection.text() == "字x\nbc"
    assert not selection.dragging
    selection.draw(Screen(), 10, 2)
    assert not selection.active and selection.frame is None


def test_single_click_and_reselect_do_not_keep_old_highlight() -> None:
    s = Selection()
    screen = _screen()
    for x in (0, 1):
        s.drag(_event(MouseEventType.MOUSE_DOWN, x, 0), screen, 8, 2)
        s.drag(_event(MouseEventType.MOUSE_UP, 3, 0), screen, 8, 2)
        s.draw(screen, 8, 2)
    assert s.text() == "字x"
    assert screen.data_buffer[0][0].style == "bold"
    for kind in (MouseEventType.MOUSE_DOWN, MouseEventType.MOUSE_UP):
        s.drag(_event(kind, 1, 1), screen, 8, 2)
    assert not s.active and s.frame is None


def test_copy_through_stdin_only(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("WAYLAND_DISPLAY", "fake")
    monkeypatch.setenv("PATH", str(tmp_path))
    tool = tmp_path / "wl-copy"
    target = tmp_path / "test.clip"
    tool.write_text(f"#!/bin/sh\ntest $# = 0 || exit 1\n/bin/cat > '{target}'\n")
    tool.chmod(0o700)
    payload = "中文 ABC\n$HOME; 'abc'"
    assert clipboard.copy_text(payload)
    assert target.read_text() == payload


def test_clipboard_unavailable(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("WAYLAND_DISPLAY", raising=False)
    monkeypatch.delenv("DISPLAY", raising=False)
    monkeypatch.setenv("PATH", "")
    assert not clipboard.copy_text("example")
    assert clipboard.paste_text() is None


def test_paste_preserves_exact_text(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("WAYLAND_DISPLAY", "fake")
    monkeypatch.setenv("PATH", str(tmp_path))
    tool = tmp_path / "wl-paste"
    tool.write_text("#!/bin/sh\ntest \"$1\" = --no-newline || exit 1\nprintf '中文\\nabc\\n'\n")
    tool.chmod(0o700)
    assert clipboard.paste_text() == "中文\nabc\n"
