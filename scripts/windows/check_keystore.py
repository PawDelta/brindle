"""On Windows: save and load made-up credentials with the real ACLs, and show them.

Usage (from the repo root there): python scripts\\windows\\check_keystore.py

In a throwaway BRINDLE_HOME: a folder brindle makes itself, one that was there with the
ACL of a wide parent (and a file in it), the same owned by Administrators (as an elevated
process leaves it), one Python's mkdir(0o700) made, and one given to Everyone, which must
be refused. Then what a sign-in does around the save: the refresh
lock, the marker, the entitlement cache and the org choice. Exits 1 if any went wrong.
"""
import os
import subprocess
import sys
import tempfile
from pathlib import Path

CREDS = {"refresh_token": "made-up-not-a-secret"}


def icacls(*args) -> None:
    done = subprocess.run(["icacls", *map(str, args)], capture_output=True, text=True, errors="replace")
    print((done.stdout + done.stderr).strip())


def show_owners(*paths: Path) -> None:
    for path in paths:
        done = subprocess.run(["powershell", "-NoProfile", "-Command", f"(Get-Acl -LiteralPath '{path}').Owner"],
                              capture_output=True, text=True, errors="replace")
        print(f"owner of {path}: {(done.stdout + done.stderr).strip()}")


def round_trip(title: str, store) -> bool:
    from brindle.keystore import CredentialError

    try:
        store.save(CREDS)
        good = store.load() == CREDS
        print(f"\n== {title}: saved and loaded the same: {good} (modes {oct(os.stat(store.dir).st_mode)})")
    except CredentialError as e:
        good = False
        print(f"\n== {title}: CredentialError: {e}")
    icacls(store.dir, "/T")
    return good


def main() -> int:
    home = Path(tempfile.mkdtemp(prefix="brindle-keystore-"))
    os.environ["BRINDLE_HOME"] = str(home)
    os.environ["BRINDLE_NO_ACTIVE_PING"] = "1"
    from brindle import keystore
    from brindle.pro import auth, credentials, license, team_seat

    print("whoami:", subprocess.run(["whoami"], capture_output=True, text=True).stdout.strip(),
          "backend:", keystore.backend_name(), "python:", sys.version.split()[0])
    results = [round_trip("a folder brindle makes", keystore.default_store("fresh"))]

    wide = home / "wide"
    wide.mkdir()
    icacls(wide, "/grant", "*S-1-1-0:(OI)(CI)R")
    old = keystore.FileStore(wide / "pro")
    old.dir.mkdir()
    (old.dir / "older.json").write_text("{}")
    icacls(old.dir, "/setowner", os.environ["USERNAME"], "/T")
    print("\n== before, a folder that inherits from a wide parent:")
    icacls(old.dir, "/T")
    results.append(round_trip("that folder, tightened", old))

    elevated = keystore.FileStore(wide / "elevated")
    elevated.dir.mkdir()
    (elevated.dir / "older.json").write_text("{}")
    print("\n== before, the same as this process leaves it (elevated: Administrators'):")
    show_owners(home, elevated.dir, elevated.dir / "older.json")
    icacls(elevated.dir, "/setowner", "*S-1-5-32-544", "/T")
    show_owners(elevated.dir)
    icacls(elevated.dir, "/T")
    results.append(round_trip("that folder, taken over and tightened", elevated))
    show_owners(elevated.dir, elevated.path)

    python = keystore.FileStore(home / "python")
    python.dir.mkdir(mode=0o700)
    icacls(python.dir, "/setowner", os.environ["USERNAME"])
    results.append(round_trip("a folder Python's mkdir(0o700) made", python))

    given = keystore.default_store("given")
    given.save(CREDS)
    icacls(given.dir, "/grant", "*S-1-1-0:R")
    results.append(not round_trip("a folder given to Everyone (must be refused)", given))

    store = credentials.default_store()
    with auth.refresh_lock():
        auth._write_marker()
        store.save(CREDS)
    license.clear_cache()
    team_seat.remember_personal("someone")
    with team_seat._locked() as path:
        kept = team_seat._read(path)
    results.append(store.load() == CREDS and kept == {"someone": {"personal": True}})
    print(f"\n== around a sign-in's save: {results[-1]}")
    icacls(store.dir, "/T")
    keystore.set_key("ANTHROPIC_API_KEY", "made-up-model-key")
    results.append(keystore.get_key("ANTHROPIC_API_KEY") == "made-up-model-key")
    print(f"\n== a model key, set and got (keystore.set_key, get_key): {results[-1]}")
    icacls(home / keystore.KEYS_SERVICE, "/T")
    print("\nresults:", results)
    return 0 if all(results) else 1


if __name__ == "__main__":
    sys.exit(main())
