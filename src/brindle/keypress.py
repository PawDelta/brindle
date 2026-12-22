"""A yes/no question answered with one key press at the person's terminal.

The caller makes sure there is one: stdin is a terminal and this process is
its foreground job (cli._person_at_keyboard).
"""

from __future__ import annotations

import os
import re
import sys
from typing import Callable

# One key can send several bytes (an arrow, Alt-n, a keypad key: ESC O n):
# its letters are no answer, so each sequence is dropped whole.
_ESCAPE = re.compile(r"\x1b(?:\[[0-?]*[ -/]*[@-~]|O.|.)?", re.DOTALL)
_CTRL_C, _CTRL_D, _CTRL_Z = "\x03", "\x04", "\x1a"


def yes_no(ask: Callable[[], object]) -> bool | None:
    """Drop what was typed before, show the question (``ask``) and wait for y
    or n, in either case; every other key, Enter too, is ignored. None when
    the input ended (Ctrl-D, Ctrl-Z on Windows, a terminal that went away) or
    the terminal can't give single keys. Ctrl-C raises KeyboardInterrupt.
    The terminal is as it was before, however this ends."""
    if sys.platform == "win32":
        return _yes_no_windows(ask)
    import termios

    fd = 0
    try:
        before, single = termios.tcgetattr(fd), termios.tcgetattr(fd)
    except termios.error:
        return None
    single[3] = single[3] & ~(termios.ICANON | termios.ECHO) | termios.ISIG    # Ctrl-C stays a signal
    single[6][termios.VMIN], single[6][termios.VTIME] = 1, 0
    try:
        termios.tcsetattr(fd, termios.TCSAFLUSH, single)    # drops the type-ahead as it switches
        ask()
        while typed := os.read(fd, 1024):
            for key in _ESCAPE.sub("", typed.decode("latin-1")).lower():
                if key in "yn":
                    return key == "y"
                if key == _CTRL_D:
                    return None
        return None
    except (OSError, termios.error):
        return None
    finally:
        try:
            termios.tcsetattr(fd, termios.TCSAFLUSH, before)
        except termios.error:       # the terminal went away
            pass


def _yes_no_windows(ask: Callable[[], object]) -> bool | None:
    # getwch reads the console with no Enter and no echo, and puts its mode
    # back after each key; Ctrl-C can reach it as a key.
    import msvcrt

    while msvcrt.kbhit():  # type: ignore[attr-defined]
        msvcrt.getwch()  # type: ignore[attr-defined]
    ask()
    while True:
        key = msvcrt.getwch()  # type: ignore[attr-defined]
        if key in ("\x00", "\xe0"):     # an arrow or function key: its code follows, and can be "y" or "n"
            msvcrt.getwch()  # type: ignore[attr-defined]
        elif key == _CTRL_C:
            raise KeyboardInterrupt
        elif key == _CTRL_Z:
            return None
        elif key in ("y", "Y", "n", "N"):
            return key in ("y", "Y")
