import plistlib

import pytest

from brindle import telemetry_region as region


@pytest.mark.variant("a zone in the table mapped to a country that doesn't require the opt-in (a typo'd code)")
def test_region_table_names_only_consent_countries():
    """Every zone in the table (IANA and Windows) belongs to a country that
    requires the opt-in: a typo'd or stray code would let that zone send."""
    assert {*region.ZONES.values(), *region.WINDOWS_ZONES.values()} <= region.CONSENT_COUNTRIES


def _row(zone, locales, required, bug):
    return pytest.param(zone, locales, required, marks=pytest.mark.variant(bug))


@pytest.mark.parametrize("zone, locales, required", [
    _row("Europe/Berlin", [], True, "an EU zone alone didn't require the opt-in"),
    _row("America/New_York", ["en_US.UTF-8"], False, "a US zone and locale required it"),
    _row("America/New_York", ["de_DE.UTF-8@euro"], True, "an EU locale region outside an EU zone"),
    _row("America/Chicago", ["en_US@rg=gbzzzz"], True, "macOS's region override lost to the language's country"),
    _row("Asia/Tokyo", ["el_GR"], True, "Greek's old EL code not read as Greece"),
    _row("Etc/UTC", ["C.UTF-8"], True, "a placeless zone and no locale region didn't fail closed"),
    _row("UTC", ["en_US"], False, "a placeless zone hid a known locale region"),
    _row(None, [], True, "nothing readable didn't fail closed"),
    _row(":/usr/share/zoneinfo/Europe/Dublin", [], True, "TZ given as a zoneinfo path"),
    _row("CET-1CEST", ["ja_JP"], False, "a POSIX TZ rule taken for a place"),
    _row("W. Europe Standard Time", ["US"], True, "a Windows EU zone not in the table"),
    _row("Pacific Standard Time", [], False, "another Windows zone counted as unknown"),
])
def test_region_requires_consent_by_zone_or_locale(zone, locales, required):
    country, known = region.zone_country(zone)
    regions = [r for r in (region._region(name) for name in locales) if r]
    assert region.decide(country, known, regions) is required


@pytest.mark.variant("the system zone's link or macOS's AppleLocale not read (both also run on any host's own read)")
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
