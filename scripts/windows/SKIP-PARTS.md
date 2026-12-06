# Porting a part of the Windows skip audit

Shared brief for workers given one `could-run` part of `scripts/windows/skip-audit.json`.

The instruction behind this work: a test is skipped on Windows only when what it tests does not
exist there by design. Your part's tests cover behaviour that exists on Windows, or should.

1. Read your part in `skip-audit.json` (`parts`, and the `tests` whose `part` is yours): each test,
   its skip reason and the one line on what porting takes.
2. Make every test of the part run and pass on Windows, with the same assertions as elsewhere.
   Remove its skip marker. Do not replace a skip with another skip, an early return or an xfail.
   If one truly cannot run there, stop on that test and say exactly why in your report: it is then
   reclassified by the supervisor, not by you.
3. Where the test fails because the product is wrong or missing on Windows, fix the product. A product
   fix needs its test to fail on base on Windows. macOS and Linux behaviour must not change.
4. Verify on GitHub's Windows runner: push your task branch by name, then
   `gh workflow run ci.yml --repo PawDelta/brindle --ref <branch> -f windows_suite=true -f files="<your test files>"`.
   That job is green even when tests fail: read the per-file results in its artifacts and quote
   passed, failed and skipped for each file.
5. Update your tests' entries in `skip-audit.json` (class `ported`, the run id) and keep
   `uv run python scripts/windows/skip_audit.py --check scripts/windows/skip-audit.json` passing.

Rules: no added line may match `sleep`, `retry` or `timeout.*=.*[0-9]+`; a new process starts only
through `brindle.spawn`; nothing personal (names, home paths) in commits or logs you paste; never put
BRINDLE_AGENT_ID, --mcp-config or mcpServers in a shell command line; never a bare `git push`; do not
delete remote branches; do not edit `.github/workflows/ci.yml`, `tests/conftest.py` or
`src/brindle/private_file.py` (other workers own them): if you need one changed, say what and why.
