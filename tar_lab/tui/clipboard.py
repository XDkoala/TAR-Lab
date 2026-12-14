"""Access the desktop clipboard on explicit copy/paste only. Never put text in argv."""

from __future__ import annotations

import os
import select
import shutil
import subprocess
import sys
import threading

# Ubuntu ships PyGObject for the system interpreter, outside the project venv.
# On X11 without a clipboard manager the owner must serve paste requests
# until another application takes ownership, just like xclip.
_GTK_INIT = """
import sys
import gi
gi.require_version("Gtk", "3.0")
gi.require_version("Gdk", "3.0")
from gi.repository import Gdk, Gtk
selection = Gdk.SELECTION_CLIPBOARD
clipboard = Gtk.Clipboard.get(selection)
"""
_GTK = _GTK_INIT + """
text = sys.stdin.buffer.read().decode("utf-8")
clipboard.set_text(text, -1)
clipboard.get_display().sync()
owner = Gdk.selection_owner_get(selection)
print("ready", flush=True)
clipboard.store()
if owner and Gdk.selection_owner_get(selection) == owner:
    def changed(*args):
        if Gdk.selection_owner_get(selection) != owner:
            Gtk.main_quit()
    clipboard.connect("owner-change", changed)
    Gtk.main()
"""

_GTK_PASTE = _GTK_INIT + """
text = clipboard.wait_for_text()
if text is not None:
    sys.stdout.buffer.write(text.encode("utf-8"))
"""


def paste_text() -> str | None:
    """Return plain text, preserving trailing newlines. No terminal injection."""
    commands: list[list[str]] = []
    if sys.platform == "darwin":
        commands.append(["pbpaste"])
    if os.environ.get("WAYLAND_DISPLAY"):
        commands.append(["wl-paste", "--no-newline", "--type", "text"])
    if os.environ.get("DISPLAY"):
        commands.extend([["xclip", "-selection", "clipboard", "-out"],
                         ["xsel", "--clipboard", "--output"]])
    if os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY"):
        commands.append(["/usr/bin/python3", "-I", "-c", _GTK_PASTE])
    for cmd in commands:
        if not shutil.which(cmd[0]):
            continue
        try:
            data = subprocess.check_output(cmd, stdin=subprocess.DEVNULL,
                                           stderr=subprocess.DEVNULL, timeout=3)
            return data.decode("utf-8")
        except (OSError, subprocess.SubprocessError, UnicodeDecodeError):
            continue
    return None


def _gtk_copy(text: bytes) -> bool:
    proc = subprocess.Popen(["/usr/bin/python3", "-I", "-c", _GTK], start_new_session=True,
                            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
    assert proc.stdin and proc.stdout
    ready = False
    try:
        with proc.stdin, proc.stdout:
            proc.stdin.write(text)
            proc.stdin.close()
            if select.select([proc.stdout], [], [], 3)[0]:
                ready = proc.stdout.readline() == b"ready\n"
        return ready
    finally:
        if ready:
            threading.Thread(target=proc.wait, daemon=True).start()
        else:
            proc.kill()
            proc.wait()


def copy_text(text: str) -> bool:
    commands: list[list[str]] = []
    if sys.platform == "darwin":
        commands.append(["pbcopy"])
    if os.environ.get("WAYLAND_DISPLAY"):
        commands.append(["wl-copy"])
    if os.environ.get("DISPLAY"):
        commands.extend([["xclip", "-selection", "clipboard"], ["xsel", "--clipboard", "--input"]])
    data = text.encode("utf-8")
    for cmd in commands:
        if not shutil.which(cmd[0]):
            continue
        try:
            subprocess.run(cmd, input=data, check=True, timeout=3,
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        except (OSError, subprocess.SubprocessError):
            continue
        return True
    if os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY"):
        try:
            return _gtk_copy(data)
        except OSError:
            return False
    return False
