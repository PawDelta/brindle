"""Explicit offline compaction of the local SQLite database."""

import sqlite3
from contextlib import closing
from pathlib import Path

import typer

from brindle.config import db_path

app = typer.Typer(no_args_is_help=True, help="Maintain the local database.")
_NO_WAIT = 0.0


class DatabaseBusy(Exception):
    """The database could not be taken offline for compaction."""


def compact(path: Path) -> None:
    """Rebuild the existing database with incremental auto-vacuum enabled."""
    # A raw connection avoids running schema migrations. mode=rw also keeps
    # this command from creating an empty database in a fresh home.
    uri = path.resolve().as_uri() + "?mode=rw"
    try:
        with closing(sqlite3.connect(uri, uri=True, isolation_level=None, timeout=_NO_WAIT)) as conn:
            conn.execute("PRAGMA locking_mode=EXCLUSIVE").fetchone()
            was_wal = conn.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
            if was_wal and conn.execute("PRAGMA journal_mode=DELETE").fetchone()[0] != "delete":
                raise DatabaseBusy
            try:
                # Leaving WAL requires the file lock even against idle WAL
                # connections. In rollback mode this transaction takes the
                # exclusive lock and locking_mode keeps it after COMMIT.
                conn.execute("BEGIN EXCLUSIVE")
                conn.execute("COMMIT")
                conn.execute("PRAGMA auto_vacuum=INCREMENTAL")
                conn.execute("VACUUM")
            finally:
                if was_wal:
                    conn.execute("PRAGMA journal_mode=WAL").fetchone()
    except sqlite3.OperationalError as exc:
        code = exc.sqlite_errorcode & 0xFF
        if code in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED):
            raise DatabaseBusy from exc
        raise


@app.command("compact")
def compact_cmd() -> None:
    """Reclaim free disk space and enable incremental reclamation."""
    from brindle.daemon import lifecycle

    path = db_path()
    try:
        if lifecycle.running():
            raise DatabaseBusy
        compact(path)
    except DatabaseBusy:
        typer.echo("The database is in use. Run `brindle daemon stop` and close other brindle processes "
                   "before compacting it.", err=True)
        raise typer.Exit(1) from None
    except sqlite3.Error as exc:
        typer.echo(f"Could not compact {path}: {exc}", err=True)
        raise typer.Exit(1) from None
    typer.echo(f"Compacted {path}.")
