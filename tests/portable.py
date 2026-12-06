"""Command lines that cmd.exe (native Windows, where brindle runs checks) and
/bin/sh run the same way, for the checks and shell lines tests write: this
Python, by its full path, with code in double quotes (no ``$``, backticks or
``"`` in it), as scripts/repo_check.py makes this repo's own checks. Paths go
in raw strings, so a Windows path's backslashes stay as written.

``from portable import exists, py``"""

import sys

PYTHON = f'"{sys.executable}"'


def py(code: str) -> str:
    """``python -c code`` as one command line both shells read alike."""
    assert not set(code) & set('"$`%'), code
    return f'{PYTHON} -c "{code}"'


def exists(*paths) -> str:
    """A check that passes only while every one of ``paths`` exists (``test -f path``)."""
    return py(f"import os,sys; sys.exit(not all(os.path.exists(p) for p in [{', '.join(_raw(p) for p in paths)}]))")


def hold(seconds: int) -> str:
    """A command that runs for ``seconds`` and then passes, for a run to be cancelled or cut off."""
    return py(f"import threading; threading.Event().wait({seconds})")


def append(path, text: str) -> str:
    """A command that appends a line ``text`` to ``path`` (``echo text >> path``)."""
    return py(f"open({_raw(path)},'a').write('{text}' + chr(10))")


def _raw(path) -> str:
    return f"r'{path}'"
