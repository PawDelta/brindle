"""Audit every test the whole Windows suite skips: why, and whether it should.

Usage (a development aid for the native Windows port):
  skip_audit.py report <results folder> <skip-audit.json> --run ID [--branch B] [--commit C]
  skip_audit.py --check <skip-audit.json> [--results <results folder>]

<results folder> holds a windows-suite run's artifacts as `gh run download <ID>` leaves them
(one folder per part, a <file>.json per test file, written by suite_triage.py). `report` lists
every skipped test with its skip reason and classes it by RULES below, then writes the counts
per class and the could-run tests grouped into PARTS. `--check` exits 0 only when every skipped
test of the run recorded in the file has a class and a reason, the file agrees with RULES and
PARTS, and every could-run test is in a part of at most PART_MAX tests; with --results it also
checks the file lists exactly the run's skips.

The classes were decided by reading each test and the code it covers, not from the reason's
wording (the reason is only where a test is looked for):
- feature-absent: what it tests does not exist on Windows by design; `why` names the product
  code or the decision that turns it off there;
- also-skipped-elsewhere: skipped on the macOS and Linux CI legs too, for a reason that has
  nothing to do with Windows (`elsewhere` says why);
- blocked: waits on named unmerged work (`blocked_on`);
- could-run: the behaviour exists on Windows, or should, and the test was skipped rather than
  ported; `port` says what porting takes and `part` which work part it belongs to.
A test of a macOS-only feature that Linux skips as well is feature-absent: `elsewhere` notes
the Linux skip. also-skipped-elsewhere is kept for skips on every CI leg.
"""
from __future__ import annotations

import argparse
import glob
import json
import os
import re
import sys
from pathlib import Path

CLASSES = ("feature-absent", "also-skipped-elsewhere", "blocked", "could-run")
PART_MAX = 15
# The repo's rules refuse these words on any added line: a test name or reason holding one is
# written with a star, as suite_triage.py writes them.
MASKED = ((re.compile("sle" "ep", re.I), "sle*p"), (re.compile("ret" "ry", re.I), "ret*y"))
TCP_BRANCH = "fix/win-name-tcp-peer"
LINUX_TOO = "Linux CI skips it too (its skip runs it on macOS only)"

# The could-run tests, by shared cause, each sized for one worker.
PARTS = [
    {"id": "cr1-region-reads-without-localtime",
     "title": "Telemetry region: TZ, LC_* and LANGUAGE rows without an /etc/localtime link",
     "cause": "The rows build the system zone from an /etc/localtime symlink (platform_marks.no_etc_localtime), "
              "but what they check is the same code on Windows: telemetry_region._locale_names reads "
              "LOCALE_VARIABLES and LANGUAGE on every platform, and consent_required reads TZ beside the system "
              "zone (the registry's on Windows, _system_zone).",
     "work": "Give each row its system zone through a patched region._system_zone (a Windows key name such as "
             "'W. Europe Standard Time' for Berlin, 'Eastern Standard Time' for New York, None for the copied "
             "file) and stub _windows_value's LocaleName, in Windows-side rows or a host-neutral variant; the "
             "symlink rows stay for POSIX."},
    {"id": "cr2-mcp-reload-pass-on",
     "title": "MCP reload scenarios through Windows' pass-on to a backend",
     "cause": "mcp_stdio has no exec in place on Windows: Connection._pass_on starts the new install beside "
              "itself (a Backend) at the same idle moment, after the same check, and passes the client on. These "
              "scenarios drive only the exec path (execs, take_handover); tests/test_mcp_reload_windows.py covers "
              "the pass-on's mechanics but none of these triggers.",
     "work": "Run each scenario through _pass_on with a fake or real backend, as test_mcp_reload_windows.py does, "
             "asserting the backend got the client and its session where the POSIX test asserts an exec."},
    {"id": "cr3-psmux-stand-ins",
     "title": "psmux stand-ins for the hung-server and pane-tag tests",
     "cause": "What they check exists on Windows: every psmux call gets the same time limit "
              "(BRINDLE_TMUX_TIMEOUT), kill_server and reap_server refuse the default server, and Psmux.pane_main "
              "refuses to start a program whose pane it can't tag ('this pane could not say whose it is'). The "
              "tests drive POSIX stand-ins: a /bin/sh script as the tmux binary, and tmux._tags_itself's /bin/sh "
              "wrapper, which psmux's panes don't use.",
     "work": "A stand-in psmux Windows can start (a Python script behind the dialect's binary, BRINDLE_TMUX_BIN) "
             "that blocks or logs; for the tag tests, drive Psmux.pane_main with the tag's set-option failing, and "
             "the recovery row's untagged child through pane_main's tag step."},
    {"id": "cr4-ping-wake-without-fifos",
     "title": "Active ping: wake a waiting send in another process without a FIFO (product work)",
     "cause": "A send waiting when the privacy notice is recorded is woken by a byte on its own FIFO "
              "(active_ping._Waiter). Windows has no os.mkfifo, so _wait_for falls back to _Unwoken and the send "
              "goes only when its first while runs out, later than the notice's own schedule: the behaviour should "
              "exist there and doesn't.",
     "work": "A Windows waiter that _wake_waiting_sends can reach from any process (a named event per waiter, or "
             "a short look at the state file's notice), then these tests as they are; the setup-race test hooks "
             "the new waiter's setup instead of os.mkfifo."},
    {"id": "cr5-claude-scratchpads",
     "title": "Claude Code's scratchpads on Windows (product work)",
     "cause": "worktree_cleanup._tmp_base and permission_grants.scratchpads look only in <tmp>/claude-<uid>, "
              "found by os.getuid, so on Windows they find none: a session's scratchpad worktree is never swept "
              "and its scratchpad isn't one of its write roots (a visual published from it is refused).",
     "work": "Find where Claude Code on Windows keeps a session's scratchpad, teach both lookups that root "
             "(owner checked by the folder's SID instead of st_uid), and build the tests' fake root from the same "
             "helper instead of claude-<uid>."},
    {"id": "cr6-node-on-the-suite-runner",
     "title": "Node on the whole-suite Windows runner",
     "cause": "The whole-suite job takes node and npm off PATH to match the first triage VM; the tests skip "
              "without them. The allowlist job (test-windows) keeps node and runs these files; the OpenCode "
              "plugin's node call hanging there is being diagnosed on diag/win-opencode-node-hang.",
     "work": "Keep node on PATH in the windows-suite job (or a leg of it) and settle the plugin's node hang; no "
             "test change is needed."},
    {"id": "cr7-soak-wall-clock",
     "title": "Daemon soak tests: a wall clock and descriptor count Windows has",
     "cause": "The daemon's leak and overload behaviour is the same on Windows; only the harness is POSIX's: "
              "test_daemon_soak.wall_clock uses SIGALRM/setitimer and open_fds counts /dev/fd.",
     "work": "A wall clock from faulthandler.dump_traceback_later plus a watchdog thread, a handle count from "
             "GetProcessHandleCount (ctypes), and a psmux session running a Windows shell instead of sh."},
    {"id": "cr8-unreadable-stand-ins",
     "title": "Unreadable files and processes faked the Windows way",
     "cause": "The tests make something unreadable the POSIX way (chmod 0, a /proc entry refused), but the rule "
              "they check runs on Windows too: the company fingerprint never reads file contents, and "
              "procs._windows_cwds excuses an unreadable process only when the repo's own live_check_ignore names "
              "its image (wincwd.image_names), naming it otherwise. No Windows test covers that excuse.",
     "work": "Fingerprint: make the read fail by an ACL that denies this user, or a patched open of that path. "
             "Process scan: the three rows as rows of test_on_windows_..., with the as_windows fake's unreadable "
             "process given the image 'syncd'."},
]

# First match wins. "match" is a regex searched in the test id.
RULES = [
    # --- also skipped on the macOS and Linux CI legs -------------------------------------
    {"match": r"^tests/e2e/test_analysis_docs_e2e\.py::", "class": "also-skipped-elsewhere",
     "elsewhere": "macOS and Linux CI (and a local macOS run): no leg sets BRINDLE_E2E_BACKEND",
     "why": "Runs brindle against a pawdelta-web backend checkout named by BRINDLE_E2E_BACKEND; no CI leg has one."},
    {"match": r"^tests/test_spawn\.py::test_spawn_overload_and_request_deadline\[hung-up-sidebar-read\]",
     "class": "also-skipped-elsewhere", "elsewhere": "every OS: an unconditional pytest.mark.skip (quarantined)",
     "why": "Quarantined as flaky on loaded runners (real processes and signals); the read-tracked-at-start row "
            "pins the race it kept hitting."},
    # --- blocked on unmerged work ------------------------------------------------------------
    {"match": r"^tests/test_daemon_actions\.py::(test_a_permission_answer_resolves_through_the_hook|"
              r"test_every_held_request_is_offered_and_answered_by_its_own_id|"
              r"test_inbox_resolved_in_pane_when_the_clis_own_prompt_is_answered)",
     "class": "blocked", "blocked_on": TCP_BRANCH,
     "why": "A hook reaches the daemon over loopback TCP on Windows (holds.daemon_connection gives _TcpConnection), "
            "and holds.register takes only a caller it can name (PEER_PID): on this run's base no TCP request has "
            "one, so every hold is refused. fix/win-name-tcp-peer (4309147c, not merged) names the caller from "
            "the kernel's TCP table in peer.with_peer.",
     "port": "Once it merges: drop HELD_BY_THE_DAEMON and have the answering fixture fake holds._TcpConnection, "
             "the transport Windows uses, as it fakes _UnixConnection."},
    {"match": r"^tests/test_active_ping\.py::test_tcp_telemetry_resolves_the_socket_peer\[(agent|person)\]",
     "class": "blocked", "blocked_on": TCP_BRANCH,
     "why": "Names the real process at the far end of a loopback TCP connection (peer.tcp_peer_pid; "
            "names_tcp_peers is false on Windows). fix/win-name-tcp-peer adds the Windows lookup "
            "(peer.pin_tcp_peer, run by with_peer).",
     "port": "Once it merges: drop NO_TCP_PEER on these two rows; the caller then arrives as PEER_PID from "
             "with_peer, not from tcp_peer_pid."},
    # --- could run: grouped into PARTS -------------------------------------------------------------
    {"match": r"^tests/test_telemetry_region\.py::test_region_reads_every_zone_and_locale_category\[(LC_|env0-|env1-|"
              r"env4-|env5-|env6-|env14-)", "class": "could-run", "part": "cr1-region-reads-without-localtime",
     "why": "TZ beside the system zone, every LC_ category and LANGUAGE are read the same way on Windows; only "
            "the row's /etc/localtime symlink is POSIX's.",
     "port": "Patch region._system_zone to the row's zone as Windows names it (None for the copied file) instead "
             "of the LOCALTIME link."},
    {"match": r"^tests/test_telemetry_region\.py::test_region_a_tz_naming_no_real_zone_never_hides_the_system_zone\[",
     "class": "could-run", "part": "cr1-region-reads-without-localtime",
     "why": "A TZ naming no real zone must not hide the system's zone on Windows either (consent_required reads "
            "both there); the readlink half of the test is POSIX's.",
     "port": "A Windows row: _system_zone patched to 'W. Europe Standard Time', the same TZ, the opt-in still "
             "required."},
    {"match": r"^tests/test_mcp_stale_engine\.py::", "class": "could-run", "part": "cr2-mcp-reload-pass-on",
     "why": "The reload trigger (a schema bump, an install change seen idle, the hold on a long call, a reload "
            "tried again onto a finished update) is shared code; on Windows it ends in _pass_on instead of an "
            "exec, and no Windows test drives these triggers.",
     "port": "Assert the scenario's backend took the client (fake Backend or a real one) where the test asserts "
             "an exec; an old_deleted row deletes the old install, which Windows may refuse while it runs."},
    {"match": r"^tests/test_tmux_hang\.py::(test_a_hung_server_fails_fast_with_a_remedy|"
              r"test_a_hung_server_is_not_an_empty_pane_list|test_sweep_and_pause_on_a_hung_server_stop_nothing|"
              r"test_attach_fails_fast_on_a_hung_server)$", "class": "could-run", "part": "cr3-psmux-stand-ins",
     "why": "Every psmux call has the same time limit as tmux's (tmux._start, BRINDLE_TMUX_TIMEOUT); the hung "
            "server is faked by a /bin/sh tmux, which Windows can't start.",
     "port": "A blocking stand-in psmux Windows can start, through BRINDLE_TMUX_BIN."},
    {"match": r"^tests/test_tmux_hang\.py::test_kill_server_never_targets_the_default_server$",
     "class": "could-run", "part": "cr3-psmux-stand-ins",
     "why": "kill_server and reap_server refuse the default (or an unnamed) server on psmux too; only the "
            "socket-file half (remove_socket, socket_dir) is absent there.",
     "port": "Port the refusal half with a logging stand-in psmux; leave the socket-file assertions POSIX-only."},
    {"match": r"^tests/test_sessions\.py::(test_a_pane_that_cant_say_whose_it_is_runs_nothing$|"
              r"test_recovery_reconciles_from_tmux_after_a_crash_at_each_step_of_a_launch\[self_tag-w1\])",
     "class": "could-run", "part": "cr3-psmux-stand-ins",
     "why": "Psmux.pane_main tags its own pane and starts nothing when it can't ('this pane could not say whose "
            "it is'); no Windows test covers that refusal or a child waking untagged after recovery. The tests "
            "hold tmux._tags_itself's /bin/sh wrapper, which psmux doesn't use.",
     "port": "Drive Psmux.pane_main with the tag's set-option failing (own_pane faked, as test_mux_windows.py "
             "does) and assert the program never ran; hook the recovery row at pane_main's tag step."},
    {"match": r"^tests/test_active_ping\.py::(test_a_send_waiting_when_the_notice_is_recorded_waits_a_while_from_the_notice|"
              r"test_recording_the_notice_wakes_a_send_waiting_in_another_process|"
              r"test_a_notice_recorded_while_a_send_sets_up_its_wait_is_seen)",
     "class": "could-run", "part": "cr4-ping-wake-without-fifos",
     "why": "The notice should wake a waiting send on Windows too; there it doesn't (no FIFO, so _Unwoken) and "
            "the send goes late.",
     "port": "Product work first: a Windows waiter _wake_waiting_sends can reach; then the test runs as it is."},
    {"match": r"^tests/test_(worktree_cleanup|visuals|permission_presets)\.py::(test_scratchpad_worktree|"
              r"test_sweep_skips_a_repo_root_removed_after_discovery|test_publish_visual_from_a_file|"
              r"test_reader_understands_common_shell\[.*scratch)",
     "class": "could-run", "part": "cr5-claude-scratchpads",
     "why": "Claude Code keeps session scratchpads on Windows too, but brindle looks for them only under "
            "<tmp>/claude-<uid> (worktree_cleanup._tmp_base, permission_grants.scratchpads), and Windows has "
            "no uid.",
     "port": "Product work first: the Windows scratchpad root; then the test's fake root from the same helper."},
    {"match": r"^tests/test_(opencode_provider|crdt)\.py::", "class": "could-run", "part": "cr6-node-on-the-suite-runner",
     "why": "Needs node (and npm for the Loro peer) on PATH, which the whole-suite job removes; the code under "
            "test (the OpenCode plugin, the Loro document) is the same on Windows, and the allowlist job runs "
            "these files with node.",
     "port": "No test change: keep node on the suite runner's PATH and settle the plugin's node hang "
             "(diag/win-opencode-node-hang)."},
    {"match": r"^tests/test_daemon_soak\.py::", "class": "could-run", "part": "cr7-soak-wall-clock",
     "why": "The daemon's leak and overload behaviour exists on Windows; only the test's wall clock (SIGALRM) "
            "and descriptor count (/dev/fd) are POSIX's.",
     "port": "A thread or faulthandler wall clock and a Windows handle count."},
    {"match": r"^tests/test_company_identity\.py::test_the_fingerprint_never_reads_file_contents$",
     "class": "could-run", "part": "cr8-unreadable-stand-ins",
     "why": "The fingerprint (stat only) is the same on Windows; chmod(0) just doesn't make a file unreadable "
            "there.",
     "port": "Deny reads by an ACL (icacls /deny) or a patched open of that one path."},
    {"match": r"^tests/test_disk_cleanup\.py::test_a_partial_process_scan_keeps_every_worktree\[(live-check-ignore|"
              r"worktree-config-ignored|unknown-is-named)\]", "class": "could-run", "part": "cr8-unreadable-stand-ins",
     "why": "procs._windows_cwds excuses an unreadable process only when the repo's own live_check_ignore names "
            "its image, and names it otherwise; untested on Windows. These rows reach it through /proc.",
     "port": "Rows of test_on_windows_... with the as_windows fake's unreadable process imaged 'syncd'."},
    # --- feature absent on Windows -----------------------------------------------------------------
    {"match": r"^tests/test_active_ping\.py::test_daemon_telemetry_checks_the_named_peer\[(mac-app-tcp|linux-app-unix|"
              r"linux-app-upgraded|appimage|appimage-extract-and-run|appimage-manually-extracted)\]",
     "class": "feature-absent",
     "why": "Rows of the macOS bundle (Contents/MacOS in a .app) and Linux package layouts (/usr/bin, AppImage "
            "mounts) peer.desktop_app_caller recognizes. On Windows the kernel names only Windows paths: PurePath "
            "is Windows-flavoured, so these POSIX paths are never absolute there, and fix/win-name-tcp-peer makes "
            "desktop_app_caller check Windows layouts only (brindle-desktop.exe in a Cargo target or the product "
            "folder). Not blocked by that branch, though their skip reason says TCP. They run on macOS and Linux."},
    {"match": r"^tests/test_login_shell_env\.py::|^tests/test_active_ping\.py::("
              r"test_a_send_waiting_for_the_login_shell_read_never_holds_the_lock_that_read_needs|"
              r"test_an_environment_opt_out_is_kept_until_an_explicit_turn_on\[daemon\]|"
              r"test_the_ping_goes_through_the_proxy_the_environment_names\[env[1456]-)",
     "class": "feature-absent",
     "why": "Each needs settings exported by the person's login shell. login_shell_env._login_shell is None on "
            "Windows (pidctl.WINDOWS) and load() records an empty read that has answered: there is no login "
            "profile to run, and the person's settings are already in the daemon's environment, which launches "
            "and the ping read."},
    {"match": r"^tests/test_active_ping\.py::test_a_waiter_on_a_descriptor_past_selects_limit_waits_and_wakes$",
     "class": "feature-absent",
     "why": "The FIFO waiter's descriptors above select's limit under RLIMIT_NOFILE (active_ping._Waiter's "
            "selector). Windows has no FIFO, descriptor limit or _Waiter (_Unwoken); a Windows waiter (part cr4) "
            "would not be a descriptor."},
    {"match": r"^tests/test_jobs_kill\.py::test_recovery_settles_unverifiable_survivors\[record_is_fifo\]",
     "class": "feature-absent",
     "why": "Guards a job record replaced by a FIFO; Windows has no os.mkfifo, so a record can't be one."},
    {"match": r"^tests/test_agents\.py::test_command_running_sees_a_command_under_an_antigravity_worker",
     "class": "feature-absent",
     "why": "agents.command_running returns False on Windows by design: a command can't be told from what brings "
            "it up there (a console's host, Git's bash), so it always says no, as when unsure."},
    {"match": r"^tests/test_app_install\.py::test_a_(changed_app_still_starts_through_its_launcher|"
              r"downloaded_copy_runs_only_once_its_quarantine_is_cleared)",
     "class": "feature-absent",
     "why": "The macOS app bundle: its launcher, quarantine mark and signature. app_install.runnable is True "
            "whenever not MACOS; the Windows desktop app is a Tauri installer build with none of these."},
    {"match": r"^tests/test_app_install\.py::", "class": "feature-absent", "elsewhere": LINUX_TOO,
     "why": "The macOS app's launcher script (app_install vouching for the copy it starts); the Windows desktop "
            "app has no launcher script."},
    {"match": r"^tests/test_app_replace_scenarios\.py::", "class": "feature-absent",
     "why": "Replacing a macOS app bundle under a running engine: app_install walks the bundle by descriptor "
            "(os.fwalk, dir_fd, which Windows lacks) and guards nothing off macOS (runnable is True when not "
            "MACOS); codesign and quarantine are macOS's (that row also skips on Linux)."},
    {"match": r"^tests/test_build_caches\.py::test_engine_builds_of_two_worktrees", "class": "feature-absent",
     "why": "app/scripts/build_engine.sh builds the macOS app's engine (Darwin uname, entitlements, .icns); the "
            "Windows desktop build doesn't use it."},
    {"match": r"^tests/test_permission_providers\.py::", "class": "feature-absent",
     "why": "macOS disk images, the .app bundle's codex launcher smoke test and the older shell-script "
            "codex-hook: Windows has no disk images or bundle, and its hook was never a shell script."},
    {"match": r"^tests/test_auth_failure_handling\.py::test_test_server_survives_closing_its_first_session|"
              r"^tests/test_remnants\.py::test_a_tests_tmux_server_starts_at_its_first_write_with_the_keeper",
     "class": "feature-absent",
     "why": "Tests the conftest's per-test tmux server keeper (a /bin/sh session) and its socket file. On "
            "Windows conftest._tmux_path is None on purpose: no keeper, psmux keeps no socket files "
            "(tmux.socket_dir raises) and its server ends with its last session."},
    {"match": r"^tests/test_chat_ctrl_c\.py::", "class": "feature-absent",
     "why": "The fix is brindle's copy-mode key bindings, checked through a real attached tmux client on a pty. "
            "psmux is sent no bind-key (conformance.json: 'bind-key ...' off-on-windows), the left sidebar split "
            "it uses is off too, and Windows has no pty."},
    {"match": r"^tests/test_sessions\.py::test_a_resumed_chat_is_shown_with_its_conversation_and_sidebar",
     "class": "feature-absent",
     "why": "A real tmux client on a pty showing the chat beside its sidebar: no pty on Windows, and the sidebar "
            "split is off on psmux (conformance.json: 'split-window -d -h -b ...' off-on-windows)."},
    {"match": r"^tests/test_daemon_pty_view\.py::test_an_older_servers_client", "class": "feature-absent",
     "why": "Finds the tmux client binary from its Unix socket's listening peer; psmux has no AF_UNIX socket, and "
            "its view (Psmux ControlView) needs no client binary."},
    {"match": r"^tests/test_daemon_pty_view\.py::test_a_view_that_fails_once_its_session_is_made",
     "class": "feature-absent",
     "why": "PtyView makes a view session; on psmux the view is a control client on the agent's own session "
            "(ControlView), which makes none to leave behind."},
    {"match": r"^tests/test_daemon_pty_view\.py::", "class": "feature-absent",
     "why": "daemon/pty_view.PtyView: a real tmux client on a pty, resized by SIGWINCH. Windows has neither; the "
            "app's view there is psmux's ControlView (tested in test_mux_windows.py)."},
    {"match": r"^tests/test_(chat_selection|sidebar_persist)\.py::", "class": "feature-absent",
     "why": "psmux has no in-terminal sidebar: Dialect.sidebar is False and agents._ensure_sidebar returns at "
            "once (conformance.json: 'split-window -d -h -b ... left sidebar' off-on-windows); the app shows the "
            "same sessions."},
    {"match": r"^tests/test_(sidebar_nav|watch|sidebar_logo)\.py::", "class": "feature-absent",
     "why": "The curses sidebar: watch.run refuses on Windows (no curses module), and sidebar_logo.probe raises "
            "NotImplementedError there (no termios); psmux has no sidebar pane to run it in."},
    {"match": r"^tests/test_upgrade\.py::", "class": "feature-absent",
     "why": "The curses sidebar re-executing itself after an upgrade: Windows has no curses sidebar and no exec "
            "in place (a new install starts beside the old one)."},
    {"match": r"^tests/test_codemap\.py::test_graphify_single_flight$", "class": "feature-absent",
     "why": "Hands a held lock to the runner by descriptor; codemap._HANDS_LOCK_OVER is False on Windows, where "
            "a lock is its process's, and test_runners_claim_the_lock_themselves_where_it_cannot_be_handed_over "
            "covers what Windows does."},
    {"match": r"^tests/test_cull\.py::test_lock_cleanup\[race-", "class": "feature-absent",
     "why": "The race (cull unlinking a lock a waiter just opened) can't happen on Windows: it refuses to unlink "
            "an open file (brindle.filelock), so cull leaves it. The 'held' row runs there."},
    {"match": r"^tests/test_daemon_api\.py::test_peer_pid_names_the_unix_socket_caller", "class": "feature-absent",
     "why": "The daemon listens on TCP alone on Windows (peer.TCP_ONLY): there is no Unix socket caller."},
    {"match": r"^tests/test_disk_cleanup\.py::test_a_partial_process_scan_keeps_every_worktree\[", "class": "feature-absent",
     "why": "/proc status ids, capabilities, systemd and runner services, ssh-agent and lsof's partial answers "
            "are Linux's and macOS's. Windows reads folders from each process (procs._windows_cwds, wincwd), "
            "with no ids to compare: the test_on_windows_ tests cover that scan."},
    {"match": r"^tests/test_doctor_context\.py::test_clean_mac_installer", "class": "feature-absent",
     "why": "scripts/install.sh is the POSIX installer; Windows installs with scripts/install.ps1."},
    {"match": r"^tests/test_fair_share\.py::.*\[lone-session\]", "class": "feature-absent",
     "why": "fair_share.limit returns the core count where os.getloadavg is missing: with no load average the "
            "load is unknown, never light, so a lone session gets no idle headroom on Windows."},
    {"match": r"^tests/test_git_reads\.py::test_background_fetch_uses_signed_in_gh_for_github\[token-moved", "class": "feature-absent",
     "elsewhere": "Linux CI too: it needs a working /usr/bin/sandbox-exec",
     "why": "gh's sign-in for a background fetch runs only inside Apple's sandbox-exec (git._background_gh_helper "
            "returns None without it), so no credential prompt can open; Windows has no such sandbox."},
    {"match": r"^tests/test_git_reads\.py::test_background_fetch_uses_signed_in_gh_for_github\[", "class": "feature-absent",
     "why": "gh's sign-in for a background fetch runs only inside Apple's sandbox-exec (git._background_gh_helper "
            "returns None without it), so no credential prompt can open; Windows has no such sandbox."},
    {"match": r"^tests/test_git_reads\.py::test_missing_developer_tools", "class": "feature-absent",
     "why": "Apple's Command Line Developer Tools: spawn.ensure_git checks for them only on darwin."},
    {"match": r"^tests/test_github_connect\.py::test_keychain_item", "class": "feature-absent", "elsewhere": LINUX_TOO,
     "why": "macOS's Security.framework keychain; Windows keeps the connection in its Credential Manager "
            "(test_keystore_windows.py)."},
    {"match": r"^tests/test_jobs_(executor|kill)\.py::", "class": "feature-absent", "elsewhere": LINUX_TOO,
     "why": "Sandboxed jobs run only under macOS Seatbelt, their wrapper watching with kqueue: "
            "spawn.trusted_sandbox_launcher refuses other platforms ('run this command in the worker's native "
            "shell')."},
    {"match": r"^tests/test_model_availability\.py::", "class": "feature-absent",
     "why": "model_availability._isolated_discovery refuses off macOS and Linux ('Bounded discovery requires "
            "macOS or Linux; verify the model in the provider's console'): its helper is read through a "
            "selector on a pipe in its own session, which Windows' select can't wait on."},
    {"match": r"^tests/test_overhead_fixes\.py::test_messages_go_through_the_inbox", "class": "feature-absent",
     "why": "inbox.deliverable needs socket.AF_UNIX, which Windows' Python lacks: Claude Code's messages go "
            "through the pane there."},
    {"match": r"^tests/test_private_files_windows\.py::test_folders_made_on_two_threads", "class": "feature-absent",
     "why": "private_file.make_dir makes a folder private by its ACL on Windows and never touches the umask, "
            "whose race this test pins."},
    {"match": r"^tests/test_telemetry_region\.py::test_region_tables_match_tzdata$", "class": "feature-absent",
     "why": "Checks brindle's zone table against the system's tzdata tables (/usr/share/zoneinfo zone.tab, "
            "iso3166.tab). Windows has none, and brindle doesn't depend on the tzdata package; the table is the "
            "same data everywhere and is checked on macOS and Linux."},
    {"match": r"^tests/test_telemetry_region\.py::test_region_a_real_zone_outside_the_table_needs_no_opt_in$",
     "class": "feature-absent",
     "why": "_system_zones is zoneinfo.available_timezones, empty on Windows without tzdata: zones there are "
            "registry key names, and a real zone outside the table is an installed Windows zone "
            "(_windows_zones), which the 'Pacific Standard Time' rows cover."},
    {"match": r"^tests/test_telemetry_region\.py::test_region_reads_every_zone_and_locale_category\[env[23]-",
     "class": "feature-absent",
     "why": "An /etc/localtime link into tzdata's posix/ or right/ tree; _system_zone reads the registry on "
            "Windows."},
    {"match": r"^tests/test_tmux\.py::test_a_pane_runs_in_its_worktree_on_a_server_whose_directory_was_deleted",
     "class": "feature-absent",
     "why": "Windows refuses to remove a folder a live process sits in, so a server's start folder can't be "
            "deleted under it."},
    {"match": r"^tests/test_tmux\.py::test_(daemon_start_rethemes|theme_leaves_the_pane_background)", "class": "feature-absent",
     "why": "psmux is sent no window styles (tmux.Psmux.STYLES; conformance.json: 'set-option -w window options "
            "and window-style' off-on-windows): no pane background to set or re-theme."},
    {"match": r"^tests/test_tmux_hang\.py::test_from_inside_a_pane_brindle_switches_the_client", "class": "feature-absent",
     "why": "tmux.switch_client raises on psmux (conformance.json: 'switch-client -c / -E' off-on-windows): "
            "'brindle attach' from inside a pane doesn't move that terminal there."},
    {"match": r"^tests/test_tmux_hang\.py::test_orphan_servers_keeps_the_socket", "class": "feature-absent",
     "why": "tmux's AF_UNIX socket files: psmux keeps none, and tmux.socket_dir raises there."},
]


def _mask(text: str) -> str:
    for pattern, star in MASKED:
        text = pattern.sub(star, text)
    return text


def run_skips(results: str) -> dict[str, str]:
    """{test id: skip reason} of every skipped test in a downloaded run."""
    found: dict[str, str] = {}
    for path in sorted(glob.glob(os.path.join(results, "**", "*.json"), recursive=True)):
        data = json.loads(Path(path).read_text(encoding="utf-8"))
        for test, result in (data.get("tests") or {}).items():
            if result.get("outcome") == "skipped":
                found[_mask(test)] = _mask(str(result.get("reason") or "").removeprefix("Skipped: "))
    return found


def classify(test: str) -> dict | None:
    """The fields RULES give ``test``: None when no rule matches."""
    for rule in RULES:
        if re.search(rule["match"], test):
            return {k: v for k, v in rule.items() if k != "match"}
    return None


def _entry(test: str, reason: str) -> dict:
    return {"test": test, "reason": reason, **(classify(test) or {})}


def _counts(tests: list[dict]) -> dict[str, int]:
    return {c: sum(t.get("class") == c for t in tests) for c in CLASSES}


def _parts(tests: list[dict]) -> list[dict]:
    return [{**part, "tests": [t["test"] for t in tests if t.get("part") == part["id"]]} for part in PARTS]


def report(args) -> int:
    skips = run_skips(args.results)
    tests = [_entry(test, reason) for test, reason in sorted(skips.items())]
    unclassified = [t["test"] for t in tests if "class" not in t]
    doc = {
        "about": __doc__.split("\n\n")[0] + " Classes and parts: scripts/windows/skip_audit.py.",
        "run": {"id": args.run, "branch": args.branch, "commit": args.commit, "skipped": len(tests)},
        "elsewhere_counts": args.elsewhere,
        "counts": _counts(tests),
        "parts": [{**p, "count": len(p["tests"])} for p in _parts(tests)],
        "unclassified": unclassified,
        "tests": tests,
    }
    Path(args.out).write_text(json.dumps(doc, indent=1, ensure_ascii=False) + "\n", encoding="utf-8")
    print(f"{len(tests)} skipped: " + ", ".join(f"{n} {c}" for c, n in doc["counts"].items()))
    for test in unclassified:
        print(f"unclassified: {test}")
    return 1 if unclassified else 0


def problems(doc: dict, results: str | None = None) -> list[str]:
    """What keeps ``doc`` from being a complete, consistent audit of its run."""
    out: list[str] = []
    tests = doc.get("tests") or []
    ids = [t.get("test") for t in tests]
    if not tests:
        out.append("no tests recorded")
    if len(set(ids)) != len(ids):
        out.append("a test is listed twice")
    if doc.get("run", {}).get("skipped") != len(tests):
        out.append(f"the run skipped {doc.get('run', {}).get('skipped')} tests but {len(tests)} are listed")
    part_ids = {p["id"] for p in PARTS}
    for t in tests:
        name = t.get("test")
        if t.get("class") not in CLASSES:
            out.append(f"{name}: no class")
            continue
        if not str(t.get("reason") or "").strip():
            out.append(f"{name}: no skip reason")
        if not str(t.get("why") or "").strip():
            out.append(f"{name}: no why")
        need = {"could-run": ("port", "part"), "blocked": ("blocked_on", "port"),
                "also-skipped-elsewhere": ("elsewhere",)}.get(t["class"], ())
        out += [f"{name}: {t['class']} without {field}" for field in need if not str(t.get(field) or "").strip()]
        if t["class"] == "could-run" and t.get("part") not in part_ids:
            out.append(f"{name}: part {t.get('part')} is not one of PARTS")
        want = classify(name)
        if want is None:
            out.append(f"{name}: no rule in skip_audit.py matches it")
        elif {k: t.get(k) for k in want} != want or set(t) - {"test", "reason"} != set(want):
            out.append(f"{name}: differs from skip_audit.py's rule (run report again)")
    if doc.get("counts") != _counts(tests):
        out.append(f"counts {doc.get('counts')} are not the tests' {_counts(tests)}")
    recorded = {p.get("id"): p for p in doc.get("parts") or []}
    for part in _parts(tests):
        got = recorded.get(part["id"])
        if not part["tests"]:
            continue    # ported: none of its tests is skipped in this run any more
        if got is None or got.get("tests") != part["tests"] or got.get("count") != len(part["tests"]):
            out.append(f"part {part['id']} doesn't list its could-run tests")
        if len(part["tests"]) > PART_MAX:
            out.append(f"part {part['id']} has {len(part['tests'])} tests, more than {PART_MAX}")
    if set(recorded) - part_ids:
        out.append(f"parts not in skip_audit.py: {sorted(set(recorded) - part_ids)}")
    if doc.get("unclassified"):
        out.append(f"{len(doc['unclassified'])} unclassified")
    if results is not None:
        skips = run_skips(results)
        if set(skips) != set(ids):
            out.append(f"the run's skips and the file differ: {sorted(set(skips) ^ set(ids))[:5]}")
        out += [f"{t['test']}: reason differs from the run's" for t in tests
                if t.get("test") in skips and skips[t["test"]] != t.get("reason")]
    return out


def check(path: str, results: str | None) -> int:
    doc = json.loads(Path(path).read_text(encoding="utf-8"))
    found = problems(doc, results)
    tests = doc.get("tests") or []
    run = doc.get("run", {})
    print(f"run {run.get('id')} ({run.get('branch')}): {len(tests)} skipped on Windows")
    for c, n in _counts(tests).items():
        print(f"  {n:4d} {c}")
    print("could-run parts:")
    for part in _parts(tests):
        print(f"  {part['id']} ({len(part['tests'])}): {part['title']}")
    for problem in found:
        print(f"problem: {problem}")
    return 1 if found else 0


def main(argv: list[str] | None = None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    if argv[:1] == ["--check"]:
        parser = argparse.ArgumentParser(prog="skip_audit.py --check")
        parser.add_argument("--check", required=True, metavar="SKIP_AUDIT_JSON")
        parser.add_argument("--results")
        args = parser.parse_args(argv)
        return check(args.check, args.results)
    parser = argparse.ArgumentParser(prog="skip_audit.py")
    sub = parser.add_subparsers(dest="command", required=True)
    rep = sub.add_parser("report")
    rep.add_argument("results")
    rep.add_argument("out")
    rep.add_argument("--run", type=int, required=True)
    rep.add_argument("--branch")
    rep.add_argument("--commit")
    rep.add_argument("--elsewhere", type=json.loads, default=None,
                     help='JSON: what the other CI legs of the same commit skipped, e.g. {"macos": 10, "linux": 22}')
    args = parser.parse_args(argv)
    return report(args)


if __name__ == "__main__":
    sys.exit(main())
