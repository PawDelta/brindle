"""Skip markers for tests of what native Windows lacks, each naming what is missing.

One place for the reasons, so a test of a macOS, Linux or WSL feature says so
the same way everywhere (``from platform_marks import no_login_shell``)."""

import os
import shutil
import sys

import pytest

WINDOWS = sys.platform == "win32"

# brindle.login_shell_env: no login shell is read there (pidctl.WINDOWS), whatever SHELL is.
no_login_shell = pytest.mark.skipif(WINDOWS, reason="Windows has no login shell to read: brindle.login_shell_env reads none there")

# brindle.spawn._load / fair_share.limit: the 'up to twice the cores while idle' headroom needs os.getloadavg.
no_load_average = pytest.mark.skipif(not hasattr(os, "getloadavg"),
                                     reason="Windows has no load average: the machine worker limit stays at the core count")

# The macOS app bundle: its launcher, quarantine marks, signature and the shell scripts that build and smoke-test it.
no_macos_app = pytest.mark.skipif(WINDOWS, reason="the macOS app bundle (.app, quarantine, codesign) does not exist on Windows")

# brindle.telemetry_region._system_zone: /etc/localtime and /etc/timezone are POSIX's; Windows reads the registry's zone.
no_etc_localtime = pytest.mark.skipif(WINDOWS, reason="Windows has no /etc/localtime link or tzdata posix/ and right/ trees: "
                                                      "its system zone comes from the registry")

# spawn._background: `nice` / `taskpolicy` give a read background priority; Windows has neither.
has_background_priority = bool(not WINDOWS and (sys.platform == "darwin" or shutil.which("nice")))
