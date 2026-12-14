"""Terminal key decoding and editing shortcuts shared by the text prompts."""

import ctypes
import os
from collections.abc import Callable, Iterator
from contextlib import contextmanager

from prompt_toolkit.filters import buffer_has_focus
from prompt_toolkit.input.ansi_escape_sequences import ANSI_SEQUENCES
from prompt_toolkit.key_binding import KeyBindings, KeyPressEvent
from prompt_toolkit.key_binding.bindings.mouse import load_mouse_bindings
from prompt_toolkit.keys import Keys
from prompt_toolkit.output import Output
from prompt_toolkit.output.vt100 import Vt100_Output

from .clipboard import paste_text

# prompt_toolkit reports both xterm modified Enters as ControlM but retains
# the original bytes in KeyPress.data. Recognize the equivalent CSI u forms.
SHIFT_ENTER = ("\x1b[27;2;13~", "\x1b[13;2u")
CTRL_ENTER = ("\x1b[27;5;13~", "\x1b[13;5u")
for sequence in (*SHIFT_ENTER, *CTRL_ENTER):
    ANSI_SEQUENCES.setdefault(sequence, Keys.ControlM)

# Extended keyboards can encode ordinary shortcuts too (Ctrl+A, Ctrl+C, etc.).
for letter in range(ord("a"), ord("z") + 1):
    control = ANSI_SEQUENCES[chr(letter - 96)]
    ANSI_SEQUENCES.setdefault(f"\x1b[{letter};5u", control)
    ANSI_SEQUENCES.setdefault(f"\x1b[27;5;{letter}~", control)
ANSI_SEQUENCES.setdefault("\x1b[27u", Keys.Escape)

# CSI u uses the unshifted key. Some xterm variants encode uppercase Z.
for sequence in ("\x1b[122;6u", "\x1b[90;6u", "\x1b[122:90;6u",
                 "\x1b[27;6;122~", "\x1b[27;6;90~"):
    ANSI_SEQUENCES.setdefault(sequence, Keys.ControlY)


def _shift_for_legacy_z() -> bool:
    """Old local VTE sends ^Z for both shortcuts. Check Shift only for that event."""
    if (os.environ.get("XDG_SESSION_TYPE") != "x11" or not os.environ.get("DISPLAY")
            or os.environ.get("SSH_CONNECTION") or not os.isatty(0)):
        return False
    try:
        x11 = ctypes.CDLL("libX11.so.6")
        x11.XOpenDisplay.restype = ctypes.c_void_p
        display = ctypes.c_void_p(x11.XOpenDisplay(None))
        if not display:
            return False
        try:
            # XkbStateRec (XKBstr.h): group fields, modifiers, pointer buttons.
            class State(ctypes.Structure):
                _fields_ = [("groups", ctypes.c_ushort * 3), ("mods", ctypes.c_ubyte),
                            ("base_mods", ctypes.c_ubyte), ("other_mods", ctypes.c_ubyte * 8),
                            ("buttons", ctypes.c_ushort)]

            state = State()
            result = x11.XkbGetState(display, 0x100, ctypes.byref(state))  # XkbUseCoreKbd
            return result == 0 and bool(state.base_mods & 1)  # ShiftMask
        finally:
            x11.XCloseDisplay(display)
    except (OSError, AttributeError):
        return False


def bind_editing(kb: KeyBindings, paste_failed: Callable[[], None] | None = None) -> None:
    # The default key processor snapshots even non-editing commands, which
    # discards redo history on mouse movement between Ctrl+Z and Ctrl+Shift+Z.
    for binding in load_mouse_bindings().get_bindings_for_keys((Keys.Vt100MouseEvent,)):
        kb.add(Keys.Vt100MouseEvent, save_before=lambda _: False)(binding.handler)

    @kb.add("c-z", filter=buffer_has_focus, eager=True, save_before=lambda _: False)
    @kb.add("c-y", filter=buffer_has_focus, eager=True, save_before=lambda _: False)
    def _history(event: KeyPressEvent) -> None:
        key = event.key_sequence[-1]
        if key.key == Keys.ControlY or (key.data == "\x1a" and _shift_for_legacy_z()):
            event.current_buffer.redo()
        else:
            event.current_buffer.undo()

    @kb.add("c-v", filter=buffer_has_focus, eager=True, save_before=lambda _: False)
    @kb.add(Keys.BracketedPaste, filter=buffer_has_focus, save_before=lambda _: False)
    def _paste(event: KeyPressEvent) -> None:
        text = event.data if event.key_sequence[-1].key == Keys.BracketedPaste else paste_text()
        if not text:
            if paste_failed:
                paste_failed()
            else:
                event.app.output.bell()
            return
        buffer = event.current_buffer
        buffer.save_to_undo_stack()
        if buffer.selection_state:
            buffer.cut_selection()
        buffer.insert_text(text.replace("\r\n", "\n").replace("\r", "\n"), fire_event=False)


CANCEL_KEYS = KeyBindings()
bind_editing(CANCEL_KEYS)


@CANCEL_KEYS.add("escape", eager=True)
def _cancel_dialog(event: KeyPressEvent) -> None:
    """Use the dialog's normal cancellation path without accepting its default."""
    event.app.exit(exception=KeyboardInterrupt())


@contextmanager
def chat_keyboard(output: Output) -> Iterator[None]:
    if not isinstance(output, Vt100_Output):
        yield
        return
    # Push kitty disambiguation. Terminals using xterm's modifyOtherKeys
    # instead recognize the second request. Restore before any other prompt.
    output.write_raw("\x1b[>1u\x1b[>4;2m")
    output.flush()
    try:
        yield
    finally:
        output.write_raw("\x1b[>4m\x1b[<u")
        output.flush()
