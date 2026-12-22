"""A yes/no question answered with one key press at the person's terminal.

The caller makes sure there is one: stdin is a terminal and this process is
its foreground job (cli._person_at_keyboard).
"""

from __future__ import annotations

import os
import sys
from typing import Callable

_CTRL_C, _CTRL_D, _CTRL_Z, _ESC = "\x03", "\x04", "\x1a", "\x1b"
_PASTE, _PASTE_END = "\x1b[200~", "\x1b[201~"


class _PlainKeys:
    """Tells the keys pressed on their own from the bytes of a longer input:
    an arrow, Alt-n, a keypad key (ESC O n), a bracketed paste, the terminal's
    own reply. Their letters are no answer. An input can be split anywhere
    between two reads, so what has begun is kept until it ends: after Escape
    alone, the next key counts as part of it."""

    def __init__(self) -> None:
        self._begun = ""

    def plain(self, char: str) -> bool:
        if not self._begun:
            self._begun = _ESC if char == _ESC else ""
            return not self._begun
        if char == _ESC and not self._begun.startswith(_PASTE):
            self._begun = _ESC      # starts over
            return False
        self._begun += char
        if self._ended(char):
            self._begun = ""
        return False

    def _ended(self, char: str) -> bool:
        if self._begun.startswith(_PASTE):
            return self._begun.endswith(_PASTE_END)
        kind = self._begun[1]
        if len(self._begun) == 2:
            return kind not in "[O]PX^_"
        if char < " ":      # Enter and the like: in none of these
            return True
        return kind in "[O" and "@" <= char <= "~"      # a reply (]PX^_) ends at a control character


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
    # Ctrl-C is read as a key too (no ISIG): a signal landing just before the
    # read blocks would go unnoticed until the next key.
    single[3] &= ~(termios.ICANON | termios.ECHO | termios.ISIG)
    single[6][termios.VMIN], single[6][termios.VTIME] = 1, 0
    try:
        termios.tcsetattr(fd, termios.TCSAFLUSH, single)    # drops the type-ahead as it switches
        ask()
        keys = _PlainKeys()
        while typed := os.read(fd, 1024):
            for key in typed.decode("latin-1"):
                if key == _CTRL_C:      # whatever it follows
                    raise KeyboardInterrupt
                if not keys.plain(key):
                    continue
                if key in "yYnN":
                    return key in "yY"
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
