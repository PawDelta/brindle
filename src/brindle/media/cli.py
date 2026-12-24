"""Commands for the local Media store."""

from contextlib import closing

import typer

from brindle.media import settings
from brindle.media.clock import SystemClock
from brindle.media.queue import DeliveryState
from brindle.media.store import MediaStore
from brindle.media.types import DraftKind
from brindle.service.errors import ServiceError

app = typer.Typer(no_args_is_help=True, help="Manage Media.")


@app.callback()
def media() -> None:
    """Manage Media."""
    try:
        settings.require_staff()
    except ServiceError as exc:
        typer.echo(exc.message, err=True)
        raise typer.Exit(1) from None


@app.command()
def on() -> None:
    """Enable the local Media engine."""
    _set_enabled(True)


@app.command()
def off() -> None:
    """Disable the local Media engine."""
    _set_enabled(False)


def _set_enabled(enabled: bool) -> None:
    try:
        settings.set_enabled(MediaStore(), enabled)
    except ServiceError as exc:
        typer.echo(exc.message, err=True)
        raise typer.Exit(1) from None
    typer.echo("Media: on" if enabled else "Media: off")


@app.command()
def status() -> None:
    """Show Media's switch, accounts and publishing queue."""
    store = MediaStore()
    try:
        _show_status(store)
    finally:
        store.close()


@app.command()
def run() -> None:
    """Run one Media pass now."""
    from brindle.media import entry

    with closing(MediaStore()) as store:
        result = entry.tick(store, SystemClock())
        if result.ran:
            typer.echo(f"Media: {result.new_items} new items, {result.drafts} drafts, {result.sent} sent")
        elif settings.is_enabled(store):
            typer.echo("Media: a pass is already running")
        else:
            typer.echo("Media: off")


@app.command("draft-topic")
def draft_topic(suggestion_id: str) -> None:
    """Prepare an accepted topic suggestion for review."""
    from brindle.media import entry

    with closing(MediaStore()) as store:
        try:
            draft = entry.draft_topic(store, suggestion_id, SystemClock())
        except ServiceError as exc:
            typer.echo(exc.message, err=True)
            raise typer.Exit(1) from None
        typer.echo(draft.id)


def _show_status(store: MediaStore) -> None:
    if not settings.is_enabled(store):
        typer.echo("Media: off")
        return

    typer.echo("Media: on")
    if not store.exists():
        typer.echo("Accounts: none\nQueue size: 0\nNext post: none")
        return

    accounts = store.conn.execute(
        "SELECT platform, handle, dry_run, paused FROM media_accounts ORDER BY platform, handle, id"
    ).fetchall()
    typer.echo("Accounts:" if accounts else "Accounts: none")
    for account in accounts:
        mode = "dry run" if account["dry_run"] else "live"
        if account["paused"]:
            mode += ", paused"
        typer.echo(f"  {account['platform']} {account['handle']} ({mode})")

    waiting = (DeliveryState.SCHEDULED.value, DeliveryState.DEFERRED.value,
               DeliveryState.HOSTED_PENDING.value, DeliveryState.HOSTED.value)
    # Queue size covers all active deliveries. Next post covers posts and threads.
    count = store.conn.execute(
        "SELECT COUNT(*) FROM media_deliveries WHERE state IN (?, ?, ?, ?, ?, ?)",
        (*waiting, DeliveryState.SENDING.value, DeliveryState.PENDING.value),
    ).fetchone()[0]
    next_post = store.conn.execute(
        """SELECT d.due_at, a.platform, a.handle FROM media_deliveries AS d
           JOIN media_accounts AS a ON a.id = d.account_id
           WHERE d.state IN (?, ?, ?, ?) AND d.kind IN (?, ?) AND a.paused = 0
           ORDER BY julianday(d.due_at), d.id LIMIT 1""",
        (*waiting, DraftKind.POST.value, DraftKind.THREAD.value),
    ).fetchone()
    typer.echo(f"Queue size: {count}")
    if next_post is None:
        typer.echo("Next post: none")
    else:
        typer.echo(f"Next post: {next_post['due_at']} ({next_post['platform']} {next_post['handle']})")
