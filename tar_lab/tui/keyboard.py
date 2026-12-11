"""Extended Enter keys for the VT terminals used by the chat prompt."""

from collections.abc import Iterator
from contextlib import contextmanager

from prompt_toolkit.input.ansi_escape_sequences import ANSI_SEQUENCES
from prompt_toolkit.keys import Keys
from prompt_toolkit.output import Output
from prompt_toolkit.output.vt100 import Vt100_Output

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
