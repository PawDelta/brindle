"""scripts/windows/real_machine_proof.py: the scrub that keeps the VM account's name out of release-proof.json."""

import importlib.util
from pathlib import Path

SPEC = importlib.util.spec_from_file_location(
    "real_machine_proof", Path(__file__).resolve().parents[1] / "scripts" / "windows" / "real_machine_proof.py")
real_machine_proof = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(real_machine_proof)


def test_scrub_redacts_a_name_cut_short():
    # Command lines kept to their first characters, cut in the middle of the name: at the end of the text,
    # and inside a quoted string (a dict of command lines written into an observed text).
    seen = {"line": '--user-data-dir="C:\\Users\\Quen',
            "observed": "{'476 x.exe': 'C:\\\\Users\\\\Quen', '480 y.exe': 'z'}"}
    assert real_machine_proof.scrub(seen, ["Quentin"]) == {
        "line": '--user-data-dir="C:\\Users\\<user>',
        "observed": "{'476 x.exe': 'C:\\\\Users\\\\<user>', '480 y.exe': 'z'}"}
