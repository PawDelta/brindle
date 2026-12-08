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
    # A hook's command line carries the Claude account's ids hex-encoded (`_with-env hex:NAME:<hex>`), cut off
    # in the middle of the value too, and the ids may also be given plainly.
    seen = {"line": '--user-data-dir="C:\\Users\\Quen',
            "observed": "{'476 x.exe': 'C:\\\\Users\\\\Quen', '480 y.exe': 'z'}",
            "hook": "{'7 python.exe': 'python.exe -m brindle _with-env hex:BRINDLE_CLAUDE_USAGE_IDENTITY:5b2230313233', "
                    "'8 bash.exe': 'bash -c \"python.exe _with-env hex:OTHER_ENV:6a6f65 -- _hook\"'}",
            "plain": 'BRINDLE_CLAUDE_USAGE_IDENTITY=[\\"aaaa-bbbb\\", \\"cccc-dddd\\"] -- _hook'}
    assert real_machine_proof.scrub(seen, ["Quentin"]) == {
        "line": '--user-data-dir="C:\\Users\\<user>',
        "observed": "{'476 x.exe': 'C:\\\\Users\\\\<user>', '480 y.exe': 'z'}",
        "hook": "{'7 python.exe': 'python.exe -m brindle _with-env hex:BRINDLE_CLAUDE_USAGE_IDENTITY:<redacted>', "
                "'8 bash.exe': 'bash -c \"python.exe _with-env hex:OTHER_ENV:<redacted> -- _hook\"'}",
        "plain": "BRINDLE_CLAUDE_USAGE_IDENTITY=<redacted> -- _hook"}
