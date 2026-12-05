from dataclasses import replace
from types import SimpleNamespace

import pytest

from brindle import permissions


@pytest.mark.parametrize("decision, profile", [
    pytest.param("deny", False, id="deny", marks=pytest.mark.variant("deny rules bind possible expansions (base case of the bypass)")),
    pytest.param("ask", False, id="ask", marks=pytest.mark.variant("ask rules also bind possible expansions")),
    pytest.param("deny", True, id="profile", marks=pytest.mark.variant("profile glob denies also bind possible expansions")),
])
def test_unmatched_glob_cannot_bypass_an_overlapping_restriction(tmp_path, decision, profile):
    here = str(tmp_path)
    req = permissions.Request("claude", "bash", "Bash", here, here, here, command="gh api bl?cked?")
    rules = (permissions.profile_rules(SimpleNamespace(permission_denies=["bash glob gh api blocked*"]))
             if profile else [permissions.Rule("bash", "gh api blocked*", "glob", decision)])
    # No file matches yet, but blockedX could appear before the shell runs.
    assert permissions.rule_matches(rules[0], replace(req, command="gh api blockedX"))
    assert permissions.decide(req, rules=rules, unmatched="allow", saved=[], groups={}).decision in ("ask", "deny")


def test_unmatched_query_glob_keeps_the_prompted_api_read_literal(tmp_path):
    # Permission history, 2026-11-13 15:43:42 UTC: this read prompted.
    command = (
        'gh api repos/loro-dev/loro-py/commits?per_page=5 '
        r'--jq ".[] | .commit.committer.date + \" \" + (.commit.message | split(\"\n\")[0])"'
    )
    here = str(tmp_path)
    req = permissions.Request("claude", "bash", "Bash", here, here, here, command=command)
    permissions.apply_preset("standard")
    decision = permissions.decide(req)
    assert decision.decision == "allow", decision.reason

    # A literal argument is still subject to the person's own restrictions.
    permissions.add_rule("bash", "gh api repos/loro-dev/loro-py/commits?per_page=5", "deny", "prefix")
    assert permissions.decide(req).decision == "deny"


def test_query_globs_still_require_proof_when_the_shell_can_change_arguments(tmp_path):
    here = str(tmp_path)
    req = permissions.Request("claude", "bash", "Bash", here, here, here,
                              command="gh api commits?per_page=5")
    permissions.apply_preset("standard")
    (tmp_path / "commitsXper_page=5").touch()
    assert permissions.decide(req).decision == "deny"

    # A preceding command may create a match that does not exist at check time.
    assert permissions.decide(replace(req, command="touch new; gh api missing?match")).decision == "deny"

    # zsh's recursive glob can match zero directories, unlike the bounded matcher.
    (tmp_path / "blocked").touch()
    permissions.add_rule("bash", "gh api blocked", "deny", "prefix")
    assert permissions.decide(replace(req, command="gh api blocked")).decision == "deny"
    assert permissions.decide(replace(req, command="gh api **/blocked")).decision == "deny"
    permissions.add_rule("read", str(tmp_path / "blocked"), "deny", "exact")
    assert permissions.decide(replace(req, command="pytest **/blocked")).decision != "allow"

    # nullglob removes an unmatched argument, bringing a denied prefix together.
    permissions.apply_preset("autonomous")
    permissions.add_rule("bash", "gh api blocked", "deny", "prefix")
    req = replace(req, command="bash -O nullglob -c 'gh api missing?match blocked'")
    assert permissions.decide(req).decision != "allow"


@pytest.mark.parametrize("command, protected, expected", [
    pytest.param(
        '.venv/bin/python -m brindle baseline --base HEAD -- python -m pytest '
        'tests/test_efficiency_review.py::test_review_stall_stops_only_repeated_findings_past_cap[True] -q',
        False, "allow", id="pytest-selector",
        marks=pytest.mark.variant("a literal pytest selector has a bounded bracket class")),
    pytest.param("uv run pytest tests/test_*.py -q", False, "allow", id="pytest-files",
                 marks=pytest.mark.variant("replayed pytest file globs use their bounded matches")),
    pytest.param("uv run pytest tests/test_*.py -q", True, "deny", id="pytest-denied-file",
                 marks=pytest.mark.variant("a resolved pytest filename still matches a bash deny")),
    pytest.param("strings {root}/app/*", False, "allow", id="strings-files",
                 marks=pytest.mark.variant("replayed strings over application binaries uses a read snapshot")),
    pytest.param("file renders/*.png", False, "allow", id="file-glob",
                 marks=pytest.mark.variant("replayed file inspection uses a read snapshot")),
    pytest.param('for f in tests/*.py; do echo "$f"; head "$f"; done', False, "allow", id="read-loop",
                 marks=pytest.mark.variant("a glob loop can snapshot when every body command only reads")),
    pytest.param('for f in tests/*.py; do strings "$f"; done', False, "deny", id="loop-iteration-deny",
                 marks=pytest.mark.variant("a deny on the second glob iteration sees its individual invocation")),
    pytest.param('for f in renders/*.png; do file "$f" "$f"; done', False, "deny", id="loop-repeated-binding",
                 marks=pytest.mark.variant("each quoted reference keeps the same individual filename with spaces")),
    pytest.param('for f in tests/*.py; do echo "$f"; touch marker; done', False, "restricted", id="write-loop",
                 marks=pytest.mark.variant("a write anywhere in the loop prevents its read snapshot")),
    pytest.param("cp tests/test_*.py output/", False, "restricted", id="writer",
                 marks=pytest.mark.variant("filesystem snapshot proof is restricted to reads and test runs")),
    pytest.param("gh api bl[ox]cked", False, "restricted", id="bracket-overlap",
                 marks=pytest.mark.variant("a finite bracket class may still form a denied argument")),
    pytest.param("git status && D=/tmp/example; git worktree add $D main", False, "restricted", id="chain-escape",
                 marks=pytest.mark.variant("a conditional assignment is unknown after its success chain ends")),
    pytest.param("git status && D=$(pwd) && git worktree add $D main", False, "restricted", id="chain-computed",
                 marks=pytest.mark.variant("a success chain never guesses substitution output")),
    pytest.param("git fetch -q origin main && D=/tmp/example && git worktree add -q --detach $D origin/main",
                 False, "allow", id="chain-literal",
                 marks=pytest.mark.variant("a literal assignment is known along its success chain")),
    pytest.param("git status && D=~/.aws && cat $D/credentials", False, "deny", id="chain-credential",
                 marks=pytest.mark.variant("a success chain still denies a resolved credential path")),
    pytest.param("git status && D=blocked && gh api $D", False, "deny", id="chain-rule",
                 marks=pytest.mark.variant("a normal bash deny sees the resolved success-path value")),
    pytest.param('git status && D=allowed && N=D && read "$N" && gh api $D', False, "restricted", id="chain-setter",
                 marks=pytest.mark.variant("an indirect variable setter invalidates success-path literals")),
    pytest.param("git status && D=allowed && D=blocked : && gh api $D", False, "restricted", id="chain-prefix",
                 marks=pytest.mark.variant("a special builtin may retain its leading environment assignment")),
    pytest.param('git status && D= && echo "${D:=blocked}" && gh api $D', False, "restricted", id="chain-parameter",
                 marks=pytest.mark.variant("a parameter operator can set a value even as a plain command argument")),
    # Reduced, anonymised commands from the seven-day replay ending November 20.
    pytest.param("D={root}; S=tests; git add $D/$S/test_*.py", False, "allow", id="literal-paths-stage",
                 marks=pytest.mark.variant("literal absolute and relative variables compose a staging glob")),
    pytest.param("D={root}; S=tests; git add $D/$S/test_*.py", True, "deny", id="literal-paths-denied",
                 marks=pytest.mark.variant("resolved variable paths cannot hide a protected staging match")),
    pytest.param('cd "$PWD"; wc -l tests/*.py 2>/dev/null | head -40', False, "allow", id="pwd-tail",
                 marks=pytest.mark.variant("the replayed PWD cd preserves the cwd for glob reads and tails")),
    pytest.param('read PWD; cd "$PWD"; cat test_public.py', False, "restricted", id="pwd-setter",
                 marks=pytest.mark.variant("a changed PWD cannot be mistaken for the initial directory")),
    pytest.param('cd {root}/tests; git ls-files test_*.py 2>&1 | tail -2 || true; echo done', False, "allow", id="cd-tail",
                 marks=pytest.mark.variant("glob reads after a literal cd are checked in both possible directories")),
    pytest.param('cd {root}/tests; git ls-files test_*.py 2>&1 | tail -2 || true; echo done', True, "restricted", id="cd-tail-denied",
                 marks=pytest.mark.variant("a protected glob match at the cd destination survives a harmless tail")),
    pytest.param("git ls-files web/content/*.json && cat web/package.json", False, "allow", id="git-files",
                 marks=pytest.mark.variant("the replayed git ls-files glob uses a filesystem snapshot")),
    pytest.param("git ls-files web/content/*.json && cat web/package.json", True, "deny", id="git-files-read-deny",
                 marks=pytest.mark.variant("a custom read deny binds a git snapshot's expanded file")),
    pytest.param("git add -- web/content/*.json", True, "deny", id="git-pathspec-read-deny",
                 marks=pytest.mark.variant("explicit pathspec syntax cannot bypass a protected staging match")),
    pytest.param("git checkout --theirs tests/test_*.py", False, "allow", id="git-checkout-glob",
                 marks=pytest.mark.variant("conflict checkout snapshots only literal path operands")),
    pytest.param("git checkout --theirs tests/test_*.py", True, "deny", id="git-checkout-denied",
                 marks=pytest.mark.variant("conflict checkout still denies protected expanded paths")),
    pytest.param("git add tests/test_*.py 2>&1 | tail -2; git status | grep public || true; echo done",
                 False, "allow", id="stage-tails",
                 marks=pytest.mark.variant("staging snapshots compose with redirects, pipes and fallback tails")),
    pytest.param("mv tests/test_*.py app/ 2>/dev/null || true; echo done", False, "restricted", id="move-tail",
                 marks=pytest.mark.variant("a harmless tail never turns moving glob matches into a snapshot read")),
    pytest.param("rm -rf tests/test_* 2>&1 | head", False, "restricted", id="delete-tail",
                 marks=pytest.mark.variant("deleting glob matches still requires a prompt")),
    pytest.param("sed -i '' 's/a/b/' tests/test_*.py | head", False, "restricted", id="edit-tail",
                 marks=pytest.mark.variant("editing glob matches still requires a prompt")),
    pytest.param('git add "$(rm -rf tests/test_*)"', False, "restricted", id="write-substitution",
                 marks=pytest.mark.variant("a destructive glob inside a substitution still needs its own permission")),
])
def test_replayed_shell_constructs_keep_restrictions(tmp_path, command, protected, expected):
    (tmp_path / "tests").mkdir()
    (tmp_path / "tests" / ("test_daemon.json.py" if protected else "test_public.py")).touch()
    (tmp_path / "tests" / "test_second.py").touch()
    (tmp_path / "app").mkdir()
    (tmp_path / "app" / "binary").touch()
    (tmp_path / "renders").mkdir()
    (tmp_path / "renders" / "one.png").touch()
    (tmp_path / "renders" / "two words.png").touch()
    (tmp_path / "web" / "content").mkdir(parents=True)
    (tmp_path / "web" / "content" / "public.json").touch()
    if protected:
        (tmp_path / "web" / "content" / "private.json").touch()
    (tmp_path / "web" / "package.json").touch()
    here = str(tmp_path)
    command = command.replace("{root}", tmp_path.as_posix())    # C:/x on Windows, as bash takes it
    req = permissions.Request("claude", "bash", "Bash", here, here, here, command=command)
    rules = [*permissions.preset_rules("autonomous"), permissions.Rule("bash", "gh api blocked", "exact", "deny"),
             permissions.Rule("read", str(tmp_path / "web" / "content" / "private.json"), "exact", "deny"),
             permissions.Rule("bash", "strings tests/test_second.py", "exact", "deny"),
             permissions.Rule("bash", "file renders/two words.png renders/two words.png", "exact", "deny")]
    got = permissions.decide(req, rules=rules, unmatched="allow", saved=[], groups={})
    assert got.decision in (("ask", "deny") if expected == "restricted" else (expected,)), got.reason


def test_shell_replay_recovers_full_source_without_guessing_truncated_requests(tmp_path):
    import importlib.util
    import json
    import sqlite3
    from pathlib import Path

    spec = importlib.util.spec_from_file_location(
        "replay_shell_syntax", Path(__file__).resolve().parent.parent / "scripts/replay_shell_syntax.py")
    replay = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(replay)

    command = "printf 'first\nsecond'"
    req = permissions.Request("claude", "bash", "Bash", command=command)
    rows = [{"id": 1, "request_id": "tool-1", "summary": "Bash: printf…"},
            {"id": 2, "request_id": "missing", "summary": "Bash: missing…"},
            {"id": 3, "request_id": "ambiguous", "summary": req.summary()}]
    folder = tmp_path / "project"
    folder.mkdir()
    entries = [{"type": "assistant", "timestamp": "2026-11-20T12:00:00Z", "cwd": cwd,
                "message": {"content": [{"type": "tool_use", "id": tool_id, "name": "Bash",
                                          "input": {"command": command}}]}}
               for tool_id, cwd in [("tool-1", "/one"), ("tool-2", "/two")]]
    (folder / "session.jsonl").write_text("\n".join(map(json.dumps, entries)))
    db = sqlite3.connect(":memory:")
    db.execute("CREATE TABLE permission_requests (agent_id TEXT, tool_use_id TEXT, request TEXT)")
    try:
        found = replay.recover(db, rows, [tmp_path], 0, float("inf"))
    finally:
        db.close()
    assert list(found) == [1]
    assert (found[1].command, found[1].cwd) == (command, "/one")


OWNER_COMMAND = ("W=~/Projects/pawdelta-web; git -C $W branch --show-current; "
                 "git -C $W log origin/main -1 --format='%h %ci' ; "
                 "git -C $W show origin/main:backend/pro_api/analysis_share_links.py > /dev/null && echo exists-on-main")


@pytest.mark.parametrize("command, decision, rule", [
    # Permission history, 2026-11-20: a worker's read-only command went to the
    # owner as a d-shell-syntax ask, since W's value started with ~.
    pytest.param(OWNER_COMMAND, "allow", None,
                 marks=pytest.mark.variant("the owner's reported command: ~ in a value, redirect and && echo")),
    pytest.param("W=$HOME/p; git -C $W push origin HEAD:feature", "allow", None,
                 marks=pytest.mark.variant("$HOME in a value, where a push rule is in force")),
    pytest.param('W=$HOME/p; git -C $W push origin HEAD:feature; echo "$USER" "$(pwd)"', "allow", None,
                 marks=pytest.mark.variant("an argument only the run knows can't change HOME")),
    pytest.param("W=$HOME/p; git -C $W push origin HEAD:feature; echo alias read; git log --grep=export",
                 "allow", None, marks=pytest.mark.variant("a setter's name as an argument is only data")),
    pytest.param("D=~/p; rm -rf $D/build", "allow", None,
                 marks=pytest.mark.variant("~ in a value, where the rm rule is in force")),
    # What the substituted value names is still checked like the literal path.
    pytest.param("H=~; rm -rf $H", "deny", "d-rm",
                 marks=pytest.mark.variant("substitution of ~ reveals a destructive rm of the home")),
    pytest.param("H=$HOME; rm -rf $H", "deny", "d-rm",
                 marks=pytest.mark.variant("substitution of $HOME reveals a destructive rm of the home")),
    # A quoted ~ is not the home: the value stays unknown, so a possible deny still holds it.
    pytest.param("W='~'; rm -rf $W", "deny", "d-shell-syntax",
                 marks=pytest.mark.variant("a quoted tilde is never resolved")),
])
def test_a_variable_assigned_a_home_path_is_checked_as_its_value(tmp_path, command, decision, rule):
    here = str(tmp_path)
    permissions.apply_preset("autonomous")
    got = permissions.decide(permissions.Request("claude", "bash", "Bash", here, here, here, command=command))
    assert (got.decision, got.rule.id if got.rule else None) == (decision, rule), got.reason


@pytest.mark.parametrize("command", [
    pytest.param('HOME=blocked; git commit -m "$(gh api $HOME)"', id="reassigned",
                 marks=pytest.mark.variant("a substitution re-read alone must not take $HOME for the home")),
    pytest.param('HOME=$(pwd); git commit -m "$(gh api $HOME)"', id="computed",
                 marks=pytest.mark.variant("a home only the run knows stays unknown in a nested script")),
    pytest.param('read HOME; git commit -m "$(gh api $HOME)"', id="read",
                 marks=pytest.mark.variant("a builtin that may set HOME")),
    pytest.param('n=HOME; eval "$n=blocked"; git commit -m "$(gh api $HOME)"', id="eval",
                 marks=pytest.mark.variant("an eval may set HOME under a built-up name")),
    pytest.param('HOM\\\nE=blocked; git commit -m "$(gh api $HOME)"', id="continuation",
                 marks=pytest.mark.variant("a line continuation splits the name as written")),
    pytest.param("n=HO'ME'; re'ad' \"$n\"; git commit -m \"$(gh api $HOME)\"", id="quoted",
                 marks=pytest.mark.variant("quotes split a setter's and the variable's names as written")),
    pytest.param('c=re; n=HO; ${c}ad ${n}ME; git commit -m "$(gh api $HOME)"', id="computed-name",
                 marks=pytest.mark.variant("a command name only the run knows may be a setter")),
    pytest.param('c=a; n=HO; re${c}d ${n}ME <<< blocked; git commit -m "$(gh api $HOME)"', id="mid-word",
                 marks=pytest.mark.variant("an expansion inside a command name")),
    pytest.param('c=re; n=HO; command -p ${c}ad ${n}ME; git commit -m "$(gh api $HOME)"', id="wrapper-option",
                 marks=pytest.mark.variant("a computed command name after a wrapper's option")),
    pytest.param('git commit -m "$(c=re; a=ad; n=HO; m=ME; $c$a $n$m <<< blocked; gh api $HOME)"',
                 id="inside-a-substitution",
                 marks=pytest.mark.variant("a computed setter inside a substitution given as an argument")),
    pytest.param('c=$(printf re)ad; n=$(printf HO)ME; cat <($c -r $n <<< blocked; gh api $HOME)',
                 id="process-substitution",
                 marks=pytest.mark.variant("a process substitution's first word names a command")),
    pytest.param('shopt -s expand_aliases; c=$(printf re)ad; alias r=$c\nr $(printf HO)ME <<< blocked; '
                 'git commit -m "$(gh api $HOME)"', id="alias",
                 marks=pytest.mark.variant("an alias makes a literal word a setter")),
    pytest.param('n=$(echo HO)ME; 2>/dev/null read "$n" <<< blocked; git commit -m "$(gh api $HOME)"',
                 id="fd-redirect", marks=pytest.mark.variant("a numbered redirect before the command name")),
    pytest.param('n=$(echo HO)ME; function f { read "$n" <<< blocked; }; f; git commit -m "$(gh api $HOME)"',
                 id="function-keyword", marks=pytest.mark.variant("a function's body opened after its name")),
    pytest.param('n=$(echo HO)ME; time -p read "$n" <<< blocked; git commit -m "$(gh api $HOME)"',
                 id="time-option", marks=pytest.mark.variant("time's option before the command name")),
    pytest.param('c=re; c+=ad; n=$(echo HO)ME; $c "$n" <<< blocked; git commit -m "$(gh api $HOME)"',
                 id="append", marks=pytest.mark.variant("+= changes a variable's known value")),
    pytest.param('c=x; true && c=read; n=$(echo HO)ME; $c "$n" <<< blocked; git commit -m "$(gh api $HOME)"',
                 id="conditional-reassign", marks=pytest.mark.variant("an assignment that may run leaves a value unknown")),
    pytest.param('c=x; for c in read; do n=$(echo HO)ME; $c "$n" <<< blocked; git commit -m "$(gh api $HOME)"; done',
                 id="loop-variable", marks=pytest.mark.variant("a for loop sets its variable")),
    pytest.param('{re,}ad {HO,}ME; git commit -m "$(gh api $HOME)"', id="braces",
                 marks=pytest.mark.variant("brace expansion builds a setter and HOME")),
])
def test_home_the_command_may_change_stays_unknown_in_its_substitutions(tmp_path, command):
    here = str(tmp_path)
    rules = [permissions.Rule("bash", "gh api blocked", "prefix", "deny")]
    req = permissions.Request("claude", "bash", "Bash", here, here, here, command=command)
    assert permissions.decide(req, rules=rules, unmatched="allow", saved=[], groups={}).decision == "deny"
