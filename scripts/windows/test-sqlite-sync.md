# SQLite: `synchronous=NORMAL` with WAL

brindle's database runs in WAL mode. Until this change it kept SQLite's default `synchronous=FULL`, so
every commit flushed the write-ahead log to disk. Tests commit about 114,000 times in a full run, and so
does a long-running daemon over its life, one status change at a time.

## Measured

Single-row commits, each in its own transaction, through brindle's own `DB` open path:

| Machine | `FULL` | `NORMAL` | Ratio |
|---|---|---|---|
| Windows 11 VM (ARM64), from `suite-time-profile.md` | 2.16 ms | 0.03 ms | 72x |
| macOS (Apple silicon), `sqlite_sync_bench`-style run, 400 commits, median | 0.043 ms | 0.007 ms | 6x |

On the Windows VM sample, SQLite's commit flushes were 8% of the gap between Windows and macOS test time
(+63 s of 818 s); see "SQLite commits flush to disk" in `suite-time-profile.md`.

## What changed

`DB.__init__` sets `PRAGMA synchronous=NORMAL` on every connection (it is a per-connection setting), on
both the first-open path and the fast path for a database whose schema is already current.

## Why it is safe

With WAL, `NORMAL` syncs the log at checkpoints rather than at every commit. That is SQLite's recommended
pairing for WAL. It cannot corrupt the database. What it gives up: on a power cut or OS crash (not an app
crash), the last commits since the previous checkpoint can be lost. brindle already rebuilds its live
state from tmux on recovery (`lifecycle.resume_after_start`, recovery reconciliation), so the window that
could be lost is the same one a crash just before those commits would leave.
