# Fixing a group of Windows test failures

Each group in `fix-groups.json` is a set of test files one worker owns. The task:
every test in those files passes on Windows, or is skipped there with its reason.

Where the failures are: `git show chore/win-suite-remeasure-2:scripts/windows/suite-triage.json`,
key `files[<path>].failures` (test, error, where, bucket), from whole-suite run 47608652122.
Read it with a small Python script; the file is large.

How to fix, by cause:

- A product bug on Windows gets a fix in `src/brindle`, at its root. The failing test is its
  regression test; add none unless a sibling of the same cause is uncovered.
- A test that assumes POSIX (a path spelling, a file mode, `sh`, a fake that answers as tmux)
  gets a Windows side. Assert the same behaviour; do not weaken an assertion to make it pass.
- Skip on Windows only what the product does not have there, with the reason in the skip. If
  you are unsure whether the product should have it, say so in your report and leave the test.
- Ask "is this Windows" the way the code around you does (`pidctl.WINDOWS` in product code).

Edit only your group's test files and the product files your fixes need. Do not edit
`tests/conftest.py`, `scripts/windows/*.json` or another group's test files: if a shared helper
has to change, message the supervisor with the exact change. In `tests/windows_known_failures.txt`,
only delete the lines of tests your fix makes pass (the test-windows job requires it); never add one.

Verify on GitHub's Windows runner, files only:

    git push origin <your branch>
    gh workflow run ci.yml --ref <your branch> -f windows_suite=true -f files="tests/a.py tests/b.py"

That job is green even when tests fail. Download the `windows-suite-0` artifact to a folder
outside the repo and read each file's `.json` (keys file, exit, tests, tail). Done means every
file of the group has exit 0 there. The same files must still pass on this machine.

Never a bare `git push`. Never put BRINDLE_AGENT_ID, --mcp-config or mcpServers on a shell
command line. Leave nothing untracked in the worktree when you report.

Report: the run id, per file passed/failed/skipped, each product fix in a line, each skip with
its reason, and anything you left open.
