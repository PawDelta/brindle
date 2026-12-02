import contextlib
import plistlib
import sys
from pathlib import Path

import pytest

from brindle import telemetry_region as region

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
    _row("UTC", ["en_US"], False, "a placeless zone hid a known locale region"),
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


@pytest.mark.parametrize("tz", [
    pytest.param("CET-1CEST,M3.5.0/2,M10.5.0/3", marks=pytest.mark.variant("a POSIX TZ rule hid the system zone")),
    pytest.param("Europe/Not_A_Zone", marks=pytest.mark.variant("a TZ naming no real zone hid the system's")),
])
def test_region_a_tz_naming_no_real_zone_never_hides_the_system_zone(monkeypatch, tmp_path, tz):
    """TZ that names no real zone (a POSIX rule, a made-up name) falls back
    to /etc/localtime: here Berlin, so the opt-in is required though the
    locale says nothing."""
    zoneinfo = tmp_path / "zoneinfo" / "Europe"
    zoneinfo.mkdir(parents=True)
    (zoneinfo / "Berlin").write_bytes(b"")
    link = tmp_path / "localtime"
    link.symlink_to(zoneinfo / "Berlin")
    monkeypatch.setattr(region, "LOCALTIME", link)
    monkeypatch.setenv("TZ", tz)
    assert region._system_zone("linux") == "Europe/Berlin"
    monkeypatch.setattr(region, "_locale_names", lambda: ["C.UTF-8"])
    region.consent_required.cache_clear()
    try:
        assert region.consent_required() is True
    finally:
        region.consent_required.cache_clear()


@pytest.mark.variant("macOS's AppleLocale not read from the binary preferences (also run on any host's own read)")
def test_region_reads_the_macos_locale(monkeypatch, tmp_path):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("LANG", "en_US.UTF-8")
    monkeypatch.delenv("LC_ALL", raising=False)
    prefs = tmp_path / region.MAC_PREFERENCES
    prefs.parent.mkdir(parents=True)
    prefs.write_bytes(plistlib.dumps({"AppleLocale": "en_US@rg=fizzzz"}, fmt=plistlib.FMT_BINARY))
    assert region._locale_names("darwin") == ["en_US.UTF-8", "en_US@rg=fizzzz"]
    assert _required(monkeypatch, "America/Denver", region._locale_names("darwin")) is True     # Finland
