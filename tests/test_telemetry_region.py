import plistlib
from pathlib import Path

import pytest

from brindle import telemetry_region as region

ZONE_TAB = Path("/usr/share/zoneinfo/zone.tab")     # tzdata's zone -> country table


@pytest.mark.skipif(not ZONE_TAB.is_file(), reason="no system tzdata zone table")
@pytest.mark.variant("a consent country's zone missing from the table, or mapped to the wrong country")
def test_region_zone_table_matches_tzdata():
    """Every zone tzdata places in a consent country is in the table with
    that country, and every zone the table names that tzdata lists is
    tzdata's country: a missing zone sends without the opt-in, a wrong one
    is held or let go for the wrong place."""
    tab = {}
    for line in ZONE_TAB.read_text(encoding="utf-8").splitlines():
        if line and not line.startswith("#"):
            country, _, zone, *_ = line.split("\t")
            tab[zone] = country
    consent = {zone: country for zone, country in tab.items() if country in region.CONSENT_COUNTRIES}
    assert {zone: region.zone_country(zone) for zone in consent} == {
        zone: (country, True) for zone, country in consent.items()}
    assert {zone: c for zone, c in region.ZONES.items() if zone in tab} == {
        zone: tab[zone] for zone in region.ZONES if zone in tab}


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
    _row("Etc/GMT-1", ["en_ZZ.UTF-8"], True, "a user-assigned code taken for a country"),
    _row("W. Europe Standard Time", [], True, "a Windows EU zone not in the table"),
    _row("Pacific Standard Time", [], False, "another Windows zone counted as unknown"),
])
def test_region_requires_consent_by_zone_or_locale(monkeypatch, zone, locales, required):
    monkeypatch.setattr(region, "_system_zone", lambda: zone)
    monkeypatch.setattr(region, "_locale_names", lambda: locales)
    region.consent_required.cache_clear()
    try:
        assert region.consent_required() is required
    finally:
        region.consent_required.cache_clear()


@pytest.mark.variant("the system zone's link or macOS's AppleLocale not read (both also run on any host's own read)")
def test_region_reads_the_system_zone_and_macos_locale(monkeypatch, tmp_path):
    """The readers: /etc/localtime's link (a TZ that names no place doesn't
    hide it), then AppleLocale from the macOS preferences, end to end
    through consent_required."""
    zoneinfo = tmp_path / "zoneinfo" / "America"
    zoneinfo.mkdir(parents=True)
    (zoneinfo / "Denver").write_bytes(b"")
    link = tmp_path / "localtime"
    link.symlink_to(zoneinfo / "Denver")
    monkeypatch.setattr(region, "LOCALTIME", link)
    monkeypatch.setenv("TZ", "CET-1CEST,M3.5.0/2,M10.5.0/3")
    assert region._system_zone("linux") == "America/Denver"

    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("LANG", "en_US.UTF-8")
    monkeypatch.delenv("LC_ALL", raising=False)
    prefs = tmp_path / region.MAC_PREFERENCES
    prefs.parent.mkdir(parents=True)
    prefs.write_bytes(plistlib.dumps({"AppleLocale": "en_US@rg=fizzzz"}, fmt=plistlib.FMT_BINARY))
    assert region._locale_names("darwin") == ["en_US.UTF-8", "en_US@rg=fizzzz"]

    monkeypatch.setattr(region, "_locale_names", lambda: ["en_US.UTF-8", "en_US@rg=fizzzz"])
    region.consent_required.cache_clear()
    try:
        assert region.consent_required() is True    # Finland, by the macOS region alone
    finally:
        region.consent_required.cache_clear()
