"""The shared entry point's start-up: stdio encoding on Windows."""
import io

import pytest

from brindle import entry


def _legacy_stream() -> io.TextIOWrapper:
    """A text stream as Python opens stdout on a Windows pipe or legacy console."""
    return io.TextIOWrapper(io.BytesIO(), encoding="cp1252", errors="strict")


def test_windows_stdio_is_reconfigured_to_utf8_with_replace():
    stdout, stderr = _legacy_stream(), _legacy_stream()

    entry.configure_stdio(platform="win32", streams=(stdout, stderr))

    stdout.write("✓")
    stdout.flush()
    stdout.buffer.seek(0)
    assert stdout.buffer.read().decode("utf-8") == "✓"
    assert stdout.encoding == stderr.encoding == "utf-8"
    stderr.write("\udc80")  # lone surrogate: strict UTF-8 would refuse it
    stderr.flush()


@pytest.mark.variant("the platform check is lost and POSIX streams are reconfigured too")
def test_posix_stdio_is_left_alone():
    stdout = _legacy_stream()

    entry.configure_stdio(platform="darwin", streams=(stdout,))

    assert stdout.encoding == "cp1252"
