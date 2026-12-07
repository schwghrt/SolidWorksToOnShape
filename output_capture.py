"""Copy everything a script prints (errors included) to the clipboard when it exits.

Used by sw_extract.py and onshape_rebuild.py so their output can be pasted
without selecting it in the terminal. Pass --no-clipboard to turn it off.
"""

from __future__ import annotations

import atexit
import io
import subprocess
import sys


class _Tee(io.TextIOBase):
    def __init__(self, stream, buffer):
        self.stream, self.buffer = stream, buffer

    def write(self, s):
        self.buffer.write(s)
        return self.stream.write(s)

    def flush(self):
        self.stream.flush()

    def isatty(self):
        return self.stream.isatty()

    @property
    def encoding(self):
        return getattr(self.stream, "encoding", "utf-8")


def copy_to_clipboard(text: str) -> bool:
    if sys.platform == "win32":
        try:
            # clip.exe reads UTF-16 with a byte-order mark, so non-ASCII text survives.
            subprocess.run(["clip"], input=text.encode("utf-16"), check=True)
            return True
        except Exception:
            pass
    try:
        import tkinter as tk
        root = tk.Tk()
        root.withdraw()
        root.clipboard_clear()
        root.clipboard_append(text)
        root.update()
        root.destroy()
        return True
    except Exception:
        return False


def capture_output_to_clipboard(argv=None) -> None:
    argv = sys.argv if argv is None else argv
    if "--no-clipboard" in argv:
        argv.remove("--no-clipboard")
        return
    buffer = io.StringIO()
    sys.stdout = _Tee(sys.stdout, buffer)
    sys.stderr = _Tee(sys.stderr, buffer)

    def _copy():
        text = buffer.getvalue()
        if text.strip() and copy_to_clipboard(text):
            sys.__stdout__.write("\n(Output copied to the clipboard.)\n")
            sys.__stdout__.flush()

    atexit.register(_copy)
