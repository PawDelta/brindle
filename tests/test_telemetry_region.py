import plistlib

import pytest

from brindle import telemetry_region as region


def test_region_table_names_only_consent_countries():
    """Every zone in the table (IANA and Windows) belongs to a country that
    requires the opt-in: a typo'd or stray code would let that zone send."""
    assert {*region.ZONES.values(), *region.WINDOWS_ZONES.values()} <= region.CONSENT_COUNTRIES


@pytest.mark.parametrize("zone, locales, required", [
    ("Europe/Berlin", [], True),
    ("America/New_York", ["en_US.UTF-8"], False),
    pytest.param("America/New_York", ["de_DE.UTF-8@euro"], True, marks=pytest.mark.variant(
        "an EU locale region outside an EU zone")),
    # macOS's region override wins over the language's country.
    ("America/Chicago", ["en_US@rg=gbzzzz"], True),
    ("Asia/Tokyo", ["el_GR"], True),            # Greek, once written EL
    # Placeless zones say nothing of the region: the locale decides, and with none, fail closed.
    ("Etc/UTC", ["C.UTF-8"], True),
    pytest.param("UTC", ["en_US"], False, marks=pytest.mark.variant("a placeless zone hid a known locale region")),
    (None, [], True),
    pytest.param(":/usr/share/zoneinfo/Europe/Dublin", [], True, marks=pytest.mark.variant(
        "TZ given as a zoneinfo path")),
    ("CET-1CEST", ["ja_JP"], False),            # a POSIX rule names no place
    ("W. Europe Standard Time", ["US"], True),  # Windows zone, Windows geo name
    pytest.param("Pacific Standard Time", [], False, marks=pytest.mark.variant(
        "another Windows zone counted as unknown")),
])
def test_region_requires_consent_by_zone_or_locale(zone, locales, required):
    country, known = region.zone_country(zone)
    regions = [r for r in (region._region(name) for name in locales) if r]
    assert region.decide(country, known, regions) is required


def test_region_reads_the_system_zone_and_macos_locale(monkeypatch, tmp_path):
    """The readers: /etc/localtime's link, then AppleLocale from the macOS
    preferences, end to end through consent_required."""
    zoneinfo = tmp_path / "zoneinfo" / "America"
    zoneinfo.mkdir(parents=True)
    (zoneinfo / "Denver").write_bytes(b"")
    link = tmp_path / "localtime"
    link.symlink_to(zoneinfo / "Denver")
    monkeypatch.setattr(region, "LOCALTIME", link)
    monkeypatch.delenv("TZ", raising=False)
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
