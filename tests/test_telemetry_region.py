import contextlib
import os
import plistlib
import sys
from pathlib import Path

import pytest

from brindle import telemetry_region as region
from platform_marks import no_etc_localtime

TZDATA = Path("/usr/share/zoneinfo")
ZONE_TAB = TZDATA / "zone.tab"          # tzdata's zone -> country table
ISO_TAB = TZDATA / "iso3166.tab"        # tzdata's list of assigned country codes


def _tab(path, key, value):
    rows = [line.split("\t") for line in path.read_text(encoding="utf-8").splitlines()
            if line and not line.startswith("#")]
    return {row[key]: row[value] for row in rows}


@pytest.mark.skipif(not (ZONE_TAB.is_file() and ISO_TAB.is_file()), reason="no system tzdata tables")
@pytest.mark.variant("a consent country's zone missing from the table or mapped to the wrong country, "
                     "or an assigned country code missing (its locales failing closed)")
def test_region_tables_match_tzdata():
    """Every zone tzdata places in a consent country is in the table with
    that country, every zone the table names that tzdata lists is tzdata's
    country, and the assigned codes are tzdata's (with Kosovo's XK)."""
    tab = _tab(ZONE_TAB, 2, 0)
    consent = {zone: country for zone, country in tab.items() if country in region.CONSENT_COUNTRIES}
    assert {zone: region.zone_country(zone) for zone in consent} == {
        zone: (country, True) for zone, country in consent.items()}
    assert {zone: c for zone, c in region.ZONES.items() if zone in tab} == {
        zone: tab[zone] for zone in region.ZONES if zone in tab}
    assert region.COUNTRIES == {*_tab(ISO_TAB, 0, 1), "XK"}


def _required(monkeypatch, zone, locales):
    """consent_required() as this machine would answer with ``zone`` and
    ``locales``, Windows having its Pacific zone installed."""
    monkeypatch.setattr(region, "_windows_zones", lambda: frozenset({"Pacific Standard Time"}))
    monkeypatch.delenv("TZ", raising=False)
    monkeypatch.setattr(region, "_system_zone", lambda: zone)
    monkeypatch.setattr(region, "_locale_names", lambda: locales)
    region.consent_required.cache_clear()
    try:
        return region.consent_required()
    finally:
        region.consent_required.cache_clear()


def _row(zone, locales, required, bug):
    return pytest.param(zone, locales, required, marks=pytest.mark.variant(bug))


@pytest.mark.parametrize("zone, locales, required", [
    _row("America/New_York", ["de_DE.UTF-8@euro"], True, "an EU locale region with a modifier outside an EU zone"),
    _row("Asia/Tokyo", ["el_EL"], True, "Greek's old EL code not read as Greece"),
    # Final privacy review, finding 3 (probes/p4_region.py): a placeless or
    # unreadable zone with an en_US locale counted as outside the EU.
    _row("Etc/UTC", ["en_US.UTF-8"], True, "a placeless zone with a US locale taken for outside the EU"),
    _row(None, ["en_US.UTF-8"], True, "an unreadable zone with a US locale taken for outside the EU"),
    _row(None, [], True, "nothing readable didn't fail closed"),
    _row(":/usr/share/zoneinfo/Europe/Dublin", [], True, "TZ given as a zoneinfo path"),
    # Present but saying nothing of a region: each must fail closed.
    _row("Etc/UTC", ["en"], True, "a language alone (LANG=en) taken for a country"),
    _row("CET-1CEST,M3.5.0/2,M10.5.0/3", [], True, "a POSIX TZ rule (it has a slash) taken for a place"),
    _row("Etc/UTC", ["en_JJ.UTF-8"], True, "an unassigned code taken for a country"),
    _row("Europe/Not_A_Zone", [], True, "a zone name tzdata doesn't have taken for a place"),
    _row("W. Europe Standard Time", ["en_US"], True,
         "a Windows EU zone not in the table, or a foreign locale outside the key's countries lifting it"),
    _row("Mauritius Standard Time", ["en_MU"], False,
         "a shared Windows key held though the locale names its non-consent country"),
    _row("Nowhere Standard Time", [], True, "a Windows-looking zone Windows doesn't have taken for a place"),
])
def test_region_requires_consent_by_zone_or_locale(monkeypatch, zone, locales, required):
    assert _required(monkeypatch, zone, locales) is required


class _FakeWinreg:
    """winreg with these time zone keys installed under HKLM."""
    HKEY_LOCAL_MACHINE = "HKLM"

    def __init__(self, keys):
        self.keys = sorted(keys)

    def OpenKey(self, root, path):
        assert (root, path) == ("HKLM", region.WINDOWS_ZONES_KEY)
        return contextlib.nullcontext("zones")

    def QueryInfoKey(self, handle):
        return len(self.keys), 0, 0

    def EnumKey(self, handle, index):
        return self.keys[index]


@pytest.mark.parametrize("zone, required", [
    pytest.param("Pacific Standard Time", False, marks=pytest.mark.variant(
        "the installed zones not read from the registry, so a real foreign Windows zone failed closed")),
    pytest.param("SA Eastern Standard Time", True, marks=pytest.mark.variant(
        "an installed Windows zone of a consent region (Cayenne, French Guiana) let through as foreign")),
])
def test_region_reads_the_installed_windows_zones(monkeypatch, zone, required):
    monkeypatch.setitem(sys.modules, "winreg", _FakeWinreg(["Pacific Standard Time", "SA Eastern Standard Time"]))
    monkeypatch.setattr(region, "_system_zone", lambda: zone)
    monkeypatch.setattr(region, "_locale_names", lambda: [])
    monkeypatch.setattr(region, "_bare_regions", lambda: [])
    region._windows_zones.cache_clear()
    region.consent_required.cache_clear()
    try:
        assert region.consent_required() is required
    finally:
        region._windows_zones.cache_clear()
        region.consent_required.cache_clear()


@pytest.mark.skipif("America/Denver" not in region._system_zones(), reason="no system tzdata")
@pytest.mark.variant("a real zone outside the table counted as unknown, so a US machine with no locale failed closed")
def test_region_a_real_zone_outside_the_table_needs_no_opt_in(monkeypatch):
    assert _required(monkeypatch, "America/Denver", ["C.UTF-8"]) is False


# The system zones the rows below use, as Windows's registry names them.
WINDOWS_KEYS = {"Europe/Berlin": "W. Europe Standard Time", "America/New_York": "Eastern Standard Time"}


def _give_system_zone(monkeypatch, tmp_path, system):
    """Make ``system`` (an IANA name; None: a copied file naming no zone) the
    system's own zone: through an /etc/localtime link where there is one, and
    as the registry's key name on Windows (no link, no locale of its own)."""
    if sys.platform == "win32":
        key = WINDOWS_KEYS.get(system)
        monkeypatch.setattr(region, "_system_zone", lambda: key)
        monkeypatch.setattr(region, "_windows_zones", lambda: frozenset(WINDOWS_KEYS.values()))
        monkeypatch.setattr(region, "_windows_value", lambda *args, **kwargs: None)
        assert region._system_zone() == key
        return
    link = tmp_path / "localtime"
    if system is None:
        link.write_bytes(b"TZif")
    else:
        target = tmp_path / "zoneinfo" / system
        target.parent.mkdir(parents=True)
        target.write_bytes(b"")
        link.symlink_to(target)
    monkeypatch.setattr(region, "LOCALTIME", link)
    monkeypatch.setattr(region, "TIMEZONE_FILE", tmp_path / "no-timezone")
    assert region._system_zone("linux") == system


@pytest.mark.parametrize("tz", [
    pytest.param("CET-1CEST,M3.5.0/2,M10.5.0/3", marks=pytest.mark.variant("a POSIX TZ rule hid the system zone")),
    pytest.param("Europe/Not_A_Zone", marks=pytest.mark.variant("a TZ naming no real zone hid the system's")),
])
def test_region_a_tz_naming_no_real_zone_never_hides_the_system_zone(monkeypatch, tmp_path, tz):
    """TZ that names no real zone (a POSIX rule, a made-up name) falls back
    to the system's zone (/etc/localtime, the registry's on Windows): here
    Berlin, so the opt-in is required though the locale says nothing."""
    _give_system_zone(monkeypatch, tmp_path, "Europe/Berlin")
    monkeypatch.setenv("TZ", tz)
    monkeypatch.setattr(region, "_locale_names", lambda: ["C.UTF-8"])
    region.consent_required.cache_clear()
    try:
        assert region.consent_required() is True
    finally:
        region.consent_required.cache_clear()


@pytest.mark.parametrize("env, system, required", [
    # Second reviewer (B), p3_region.py: TZ replaced the system's EU zone.
    pytest.param({"TZ": "America/New_York"}, "Europe/Berlin", True, marks=pytest.mark.variant(
        "a TZ naming a place outside the EU hid the system's EU zone")),
    # Review round 1: a TZ standing in for a system zone that names no place
    # (a copied /etc/localtime, here Berlin's, with no /etc/timezone).
    pytest.param({"TZ": "America/New_York", "LANG": "en_US.UTF-8"}, None, True, marks=pytest.mark.variant(
        "a TZ naming a place outside the EU turned the count on over an unknown system zone")),
    # Final review, finding 3: tzdata's posix/ and right/ trees, read as their zone
    # (unread, the zone names no place and an opt-in is asked for).
    # (Windows has no such trees: its zone is the registry's key.)
    pytest.param({"LANG": "en_US.UTF-8"}, "posix/America/New_York", False, marks=[no_etc_localtime, pytest.mark.variant(
        "an /etc/localtime link under zoneinfo/posix/ not read as its zone")]),
    pytest.param({"LANG": "en_US.UTF-8"}, "right/America/New_York", False, marks=[no_etc_localtime, pytest.mark.variant(
        "an /etc/localtime link under zoneinfo/right/ not read as its zone")]),
    # Second reviewer (B): only LC_ALL and LANG were read.
    pytest.param({"LANG": "en_US.UTF-8", "LC_TIME": "de_DE.UTF-8"}, "America/New_York", True,
                 marks=pytest.mark.variant("an EU LC_TIME (or another LC_ category) not read")),
    # Re-review (Fable): any LC_ name forced the opt-in on a US machine.
    pytest.param({"LANG": "en_US.UTF-8", "LC_PROJECT": "web-de", "LC_TERMINAL": "iTerm2"}, "America/New_York",
                 False, marks=pytest.mark.variant("an LC_ name that is no locale category was read")),
    pytest.param({"LANG": "C.UTF-8", "LANGUAGE": "de_DE:en"}, "America/New_York", True,
                 marks=pytest.mark.variant("LANGUAGE dropped where it is the only locale naming a region")),
    # Final review, item 2: every real locale category, and every LANGUAGE entry, is read.
    *[pytest.param({"LANG": "en_US.UTF-8", category: "fr_FR.UTF-8"}, "America/New_York", True,
                   id=category, marks=pytest.mark.variant(f"an EU {category} not read"))
      for category in ("LC_CTYPE", "LC_MESSAGES", "LC_COLLATE", "LC_ADDRESS", "LC_TELEPHONE", "LC_NAME",
                       "LC_IDENTIFICATION")],
    pytest.param({"LANG": "en_US.UTF-8", "LANGUAGE": "en_US:de_DE:en"}, "America/New_York", True,
                 marks=pytest.mark.variant(
                     "LANGUAGE's EU entry dropped beside a LANG with a region, or past its first entry")),
])
def test_region_reads_every_zone_and_locale_category(monkeypatch, tmp_path, env, system, required):
    """The system's zone as /etc/localtime's link names it (``system``; None:
    a copy, not a link), TZ and the locale categories as the environment
    gives them."""
    monkeypatch.setenv("HOME", str(tmp_path))       # no AppleLocale
    for name in [n for n in os.environ if n.startswith("LC_") or n in ("LANG", "LANGUAGE", "TZ")]:
        monkeypatch.delenv(name)
    for name, value in env.items():
        monkeypatch.setenv(name, value)
    _give_system_zone(monkeypatch, tmp_path, system)
    monkeypatch.setattr(region, "_bare_regions", lambda: [])
    region.consent_required.cache_clear()
    try:
        assert region.consent_required() is required
    finally:
        region.consent_required.cache_clear()


@pytest.mark.variant("macOS's AppleLocale not read from the binary preferences (also run on any host's own read)")
def test_region_reads_the_macos_locale(monkeypatch, tmp_path):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("LANG", "en_US.UTF-8")
    for name in [n for n in os.environ if n.startswith("LC_") or n == "LANGUAGE"]:
        monkeypatch.delenv(name)
    prefs = tmp_path / region.MAC_PREFERENCES
    prefs.parent.mkdir(parents=True)
    prefs.write_bytes(plistlib.dumps({"AppleLocale": "en_US@rg=fizzzz"}, fmt=plistlib.FMT_BINARY))
    assert region._locale_names("darwin") == ["en_US.UTF-8", "en_US@rg=fizzzz"]
    assert _required(monkeypatch, "America/Denver", region._locale_names("darwin")) is True     # Finland
