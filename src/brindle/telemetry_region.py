"""Whether this machine's region needs an explicit opt-in before telemetry.

In the EU and EEA (ePrivacy art. 5(3)) and the UK (PECR, which mirrors it),
the activity ping and its first-use steps go only after the person turns
them on (brindle.active_ping). Elsewhere they are on after the notice.

The region is read from this machine only, never the network: the system
time zones (TZ and the system's own: /etc/localtime, /etc/timezone, or the
Windows registry's) and the locale's region (LOCALE_VARIABLES: LC_ALL,
the locale categories that say where a person is, and LANG; macOS's
AppleLocale, Windows's geographic location and locale name; LANGUAGE only
when nothing else names a region). Any one of them in an EU/EEA/UK country requires consent;
so does a machine where no zone names a place (UTC, unreadable), whatever
its locale says (fail closed). Read once per process.
"""

from __future__ import annotations

import functools
import os
import plistlib
import re
import sys
from pathlib import Path

# The EU's 27, the EEA's other 3 and the UK (ISO 3166-1 alpha-2). The EU's
# outermost regions, which have codes of their own, are EU territory; the
# Crown Dependencies and Gibraltar keep GDPR-style laws of their own and
# are counted too, as are Åland (Finland) and Svalbard (Norway).
EU = frozenset({"AT", "BE", "BG", "HR", "CY", "CZ", "DK", "EE", "FI", "FR", "DE", "GR", "HU", "IE", "IT", "LV",
                "LT", "LU", "MT", "NL", "PL", "PT", "RO", "SK", "SI", "ES", "SE"})
EEA = frozenset({"IS", "LI", "NO"})
UK = frozenset({"GB"})
ATTACHED = frozenset({"GP", "GF", "MQ", "RE", "YT", "MF", "AX",    # outermost regions, Åland
                      "SJ", "GI", "JE", "GG", "IM"})                 # Svalbard, Gibraltar, Crown Dependencies
CONSENT_COUNTRIES = EU | EEA | UK | ATTACHED
# Locale codes that aren't ISO's: Greek locales once used EL, the UK one UK.
_COUNTRY_ALIASES = {"EL": "GR", "UK": "GB"}

# IANA zone -> country, for every zone (and legacy alias) of the countries above.
ZONES = {
    "Europe/Vienna": "AT", "Europe/Brussels": "BE", "Europe/Sofia": "BG", "Europe/Zagreb": "HR",
    "Asia/Nicosia": "CY", "Asia/Famagusta": "CY", "Europe/Nicosia": "CY", "Europe/Prague": "CZ",
    "Europe/Copenhagen": "DK", "Europe/Tallinn": "EE", "Europe/Helsinki": "FI", "Europe/Mariehamn": "AX",
    "Europe/Paris": "FR", "Europe/Berlin": "DE", "Europe/Busingen": "DE", "Europe/Athens": "GR",
    "Europe/Budapest": "HU", "Europe/Dublin": "IE", "Eire": "IE", "Europe/Rome": "IT", "Europe/Riga": "LV",
    "Europe/Vilnius": "LT", "Europe/Luxembourg": "LU", "Europe/Malta": "MT", "Europe/Amsterdam": "NL",
    "Europe/Warsaw": "PL", "Poland": "PL", "Europe/Lisbon": "PT", "Portugal": "PT", "Atlantic/Azores": "PT",
    "Atlantic/Madeira": "PT", "Europe/Bucharest": "RO", "Europe/Bratislava": "SK", "Europe/Ljubljana": "SI",
    "Europe/Madrid": "ES", "Africa/Ceuta": "ES", "Atlantic/Canary": "ES", "Europe/Stockholm": "SE",
    "America/Guadeloupe": "GP", "America/Cayenne": "GF", "America/Martinique": "MQ", "Indian/Reunion": "RE",
    "Indian/Mayotte": "YT", "America/Marigot": "MF",
    "Atlantic/Reykjavik": "IS", "Iceland": "IS", "Europe/Vaduz": "LI", "Europe/Oslo": "NO",
    "Arctic/Longyearbyen": "SJ", "Atlantic/Jan_Mayen": "SJ",
    "Europe/London": "GB", "Europe/Belfast": "GB", "GB": "GB", "GB-Eire": "GB", "Europe/Gibraltar": "GI",
    "Europe/Jersey": "JE", "Europe/Guernsey": "GG", "Europe/Isle_of_Man": "IM",
    # The old region-less names are now aliases of EU zones (tzdata 2024b).
    "CET": "BE", "MET": "BE", "EET": "GR", "WET": "PT",
}
# Windows time zone key names (TimeZoneKeyName) that CLDR's windowsZones.xml
# maps to any territory among the countries above, each with every territory
# it maps to. A key shared with other countries (Mauritius Standard Time:
# Mauritius, Réunion, Seychelles) is held unless a locale or Geo region names
# one of its other countries (zone_country).
WINDOWS_ZONES = {name: frozenset(territories.split()) for name, territories in {
    "GMT Standard Time": "ES FO GB GG IE IM JE PT",
    "Greenwich Standard Time": "BF CI GH GL GM GN GW IS LR ML MR SH SL SN TG",
    "W. Europe Standard Time": "AD AT CH DE GI IT LI LU MC MT NL NO SE SJ SM VA",
    "Central Europe Standard Time": "AL CZ HU ME RS SI SK",
    "Romance Standard Time": "BE DK ES FR",
    "Central European Standard Time": "BA HR MK PL",
    "GTB Standard Time": "CY GR RO",
    "FLE Standard Time": "AX BG EE FI LT LV UA",
    "Azores Standard Time": "GL PT",
    "Mauritius Standard Time": "MU RE SC",
    "E. Africa Standard Time": "AQ DJ ER ET KE KM MG SO TZ UG YT",
    "SA Western Standard Time": "AG AI AW BB BL BO BQ BR CA CW DM DO GD GP GY KN LC MF MQ MS PR SX TT VC VG VI",
    "SA Eastern Standard Time": "AQ BR FK GF SR",
}.items()}
# Every assigned ISO 3166-1 alpha-2 code (tzdata's iso3166.tab), and Kosovo's
# XK, which locales use: a code outside them names no country.
COUNTRIES = frozenset("""
AD AE AF AG AI AL AM AO AQ AR AS AT AU AW AX AZ BA BB BD BE BF BG BH BI BJ BL BM BN BO BQ BR BS BT BV BW BY BZ
CA CC CD CF CG CH CI CK CL CM CN CO CR CU CV CW CX CY CZ DE DJ DK DM DO DZ EC EE EG EH ER ES ET FI FJ FK FM FO FR
GA GB GD GE GF GG GH GI GL GM GN GP GQ GR GS GT GU GW GY HK HM HN HR HT HU ID IE IL IM IN IO IQ IR IS IT
JE JM JO JP KE KG KH KI KM KN KP KR KW KY KZ LA LB LC LI LK LR LS LT LU LV LY
MA MC MD ME MF MG MH MK ML MM MN MO MP MQ MR MS MT MU MV MW MX MY MZ NA NC NE NF NG NI NL NO NP NR NU NZ OM
PA PE PF PG PH PK PL PM PN PR PS PT PW PY QA RE RO RS RU RW
SA SB SC SD SE SG SH SI SJ SK SL SM SN SO SR SS ST SV SX SY SZ TC TD TF TG TH TJ TK TL TM TN TO TR TT TV TW TZ
UA UG UM US UY UZ VA VC VE VG VI VN VU WF WS YE YT ZA ZM ZW
""".split()) | {"XK"}
# An IANA name for a location: an area and a city ("America/Argentina/Salta"),
# or a legacy country-area alias ("US/Eastern"). Etc/ and POSIX rules aren't.
_LOCATION = re.compile(r"(?:Africa|America|Antarctica|Arctic|Asia|Atlantic|Australia|Europe|Indian|Pacific"
                       r"|US|Canada|Brazil|Chile|Mexico)(?:/[A-Za-z][A-Za-z0-9_+-]*)+")


@functools.cache
def _system_zones() -> frozenset[str]:
    """The zone names this machine's tzdata has (none without it: then only
    the table's zones are known, and the rest fail closed)."""
    import zoneinfo

    try:
        return frozenset(zoneinfo.available_timezones())
    except Exception:  # noqa: BLE001 - no readable tzdata
        return frozenset()


WINDOWS_ZONES_KEY = r"SOFTWARE\Microsoft\Windows NT\CurrentVersion\Time Zones"


@functools.cache
def _windows_zones() -> frozenset[str]:
    """The time zone key names Windows has installed (none elsewhere, or
    unreadable: then only the table's Windows zones are known)."""
    try:
        import winreg

        with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, WINDOWS_ZONES_KEY) as handle:
            return frozenset(winreg.EnumKey(handle, i) for i in range(winreg.QueryInfoKey(handle)[0]))
    except (ImportError, OSError):
        return frozenset()


def decide(zone_country: str | None, zone_known: bool, regions: list[str]) -> bool:
    """Consent is required when the zone's country or any locale region is
    one of CONSENT_COUNTRIES, or when no zone names a place (UTC, Etc/...,
    unreadable): a locale's region alone never places a machine outside
    them (an en_US locale is common across the EU). Pure: the table's
    whole rule, for one zone (consent_required weighs each one read)."""
    if zone_country in CONSENT_COUNTRIES or any(r in CONSENT_COUNTRIES for r in regions):
        return True
    return not zone_known


def zone_country(zone: str | None, regions: list[str] = ()) -> tuple[str | None, bool]:
    """``zone`` (an IANA name, or a Windows key name) as (its country in the
    table, or None; whether it names a place at all). A Windows key shared
    by a consent country and others is the other country a locale or Geo
    region in ``regions`` names, and else a consent country (held)."""
    if not zone:
        return None, False
    zone = zone.strip().lstrip(":")
    if "zoneinfo/" in zone:       # a path: TZ=:/usr/share/zoneinfo/Europe/Paris
        zone = zone.rsplit("zoneinfo/", 1)[1]
    for tree in ("posix/", "right/"):     # tzdata's copies of every zone: zoneinfo/posix/Europe/Berlin
        if zone.startswith(tree):
            zone = zone[len(tree):]
    if zone in ZONES:
        return ZONES[zone], True
    if zone in WINDOWS_ZONES:
        territories = WINDOWS_ZONES[zone]
        named = next((r for r in regions if r in territories and r not in CONSENT_COUNTRIES), None)
        return named or min(territories & CONSENT_COUNTRIES), True
    if (_LOCATION.fullmatch(zone) and zone in _system_zones()) or (
            zone.endswith(" Standard Time") and zone in _windows_zones()):
        return None, True       # a real place outside the table: an IANA location, an installed Windows zone
    # Placeless (UTC, Etc/..., Windows's "UTC"), a POSIX rule
    # ("CET-1CEST,M3.5.0/2,M10.5.0/3"), a name tzdata or Windows doesn't
    # have ("Europe/Not_A_Zone", "Nowhere Standard Time"), or anything else.
    return None, False


def country_code(value: str | None) -> str | None:
    """``value`` as an assigned ISO 3166-1 alpha-2 country (COUNTRIES; a
    locale's alias read as its country), or None: anything else."""
    if not value:
        return None
    code = value.strip().upper()
    code = _COUNTRY_ALIASES.get(code, code)
    return code if code in COUNTRIES else None


def locale_region(value: str | None) -> str | None:
    """The region of a locale name: "de_DE.UTF-8@euro", "en-GB", or a macOS
    one with a region override, "en_US@rg=gbzzzz" (the override wins).
    None for "C", "POSIX", "en" and the like: a language alone is no region."""
    if not value:
        return None
    override = re.search(r"rg=([A-Za-z]{2})", value)
    if override:
        return country_code(override.group(1))
    base = re.split(r"[.@]", value.strip(), maxsplit=1)[0]
    # language[_-script][_-REGION]: the region is a two-letter part after the language.
    return next((code for code in map(country_code, reversed(re.split(r"[_-]", base)[1:])) if code), None)


LOCALTIME = Path("/etc/localtime")      # a link into zoneinfo (macOS, most Linux)
TIMEZONE_FILE = Path("/etc/timezone")   # the zone's name (Debian and others)
MAC_PREFERENCES = "Library/Preferences/.GlobalPreferences.plist"    # under the home: AppleLocale


def _system_zone(platform: str = sys.platform) -> str | None:
    """The system's own zone name (/etc/localtime's link, /etc/timezone, or
    Windows's), whatever TZ says: TZ is read beside it (consent_required),
    never instead of it. A copied /etc/localtime with no /etc/timezone is
    None: unknown."""
    if platform == "win32":
        return _windows_value(r"SYSTEM\CurrentControlSet\Control\TimeZoneInformation", "TimeZoneKeyName", machine=True)
    try:
        link = os.readlink(LOCALTIME)
        if "zoneinfo/" in link:
            return link.rsplit("zoneinfo/", 1)[1]
    except OSError:
        pass
    try:
        return TIMEZONE_FILE.read_text(encoding="utf-8").strip() or None
    except OSError:
        return None


# The locale categories whose region says where a person is (dates, money,
# numbers, units, paper), and LANG. Other LC_ names are no locale category
# (LC_TERMINAL, an ssh SendEnv LC_PROJECT) or say little of a place
# (LC_MESSAGES, LC_CTYPE: a language or a charset), and aren't read.
LOCALE_VARIABLES = ("LC_ALL", "LC_TIME", "LC_MONETARY", "LC_NUMERIC", "LC_MEASUREMENT", "LC_PAPER", "LANG")


def _locale_names(platform: str = sys.platform) -> list[str]:
    """Every locale name this machine gives (language_REGION forms), each
    read for its region (locale_region): LOCALE_VARIABLES, and the
    system's own (macOS's AppleLocale, Windows's locale name). LANGUAGE's
    list (languages to translate into, in order) only when none of those
    names one."""
    names = [os.environ.get(name) for name in LOCALE_VARIABLES]
    if platform == "darwin":
        try:
            with open(Path.home() / MAC_PREFERENCES, "rb") as f:
                value = plistlib.load(f).get("AppleLocale")
            names.append(value if isinstance(value, str) else None)
        except (OSError, ValueError, plistlib.InvalidFileException):
            pass
    elif platform == "win32":
        names.append(_windows_value(r"Control Panel\International", "LocaleName"))
    names = [n for n in names if n]
    if not any(map(locale_region, names)):
        names += [n for n in (os.environ.get("LANGUAGE") or "").split(":") if n]
    return names


def _bare_regions(platform: str = sys.platform) -> list[str]:
    """Regions the system gives as a bare country code: Windows's geographic location."""
    if platform != "win32":
        return []
    code = country_code(_windows_value(r"Control Panel\International\Geo", "Name"))
    return [code] if code else []


def _windows_value(key: str, name: str, *, machine: bool = False) -> str | None:
    try:
        import winreg

        root = winreg.HKEY_LOCAL_MACHINE if machine else winreg.HKEY_CURRENT_USER
        with winreg.OpenKey(root, key) as handle:
            value, _ = winreg.QueryValueEx(handle, name)
        return value if isinstance(value, str) else None
    except (ImportError, OSError):
        return None


@functools.cache
def consent_required() -> bool:
    """Whether telemetry here waits for an explicit opt-in (see the module).
    Both TZ and the system's own zone are read: either one in a consent
    country requires it, and the system's own zone must name a place
    outside them (a TZ can't stand in for one that is unreadable or
    placeless). A read that fails counts as unknown."""
    try:
        regions = [r for r in map(locale_region, _locale_names()) if r] + _bare_regions()
    except Exception:  # noqa: BLE001 - unreadable: unknown
        regions = []
    read = []
    for zone in (lambda: os.environ.get("TZ"), _system_zone):
        try:
            read.append(zone_country(zone(), regions))
        except Exception:  # noqa: BLE001 - unreadable: unknown
            read.append((None, False))
    if any(decide(country, True, regions) for country, _ in read):
        return True     # a consent country's zone or locale
    _, system_known = read[1]
    return not system_known
