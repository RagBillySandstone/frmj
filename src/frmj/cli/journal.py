"""``frmj note``, ``frmj tag``, and ``frmj journal`` — annotate and browse the local ledger."""

from __future__ import annotations

import shutil
import sqlite3
import textwrap
from datetime import datetime, timedelta

import typer

from frmj.accounts import get_active_account, list_accounts, resolve_account
from frmj import queries
from frmj.app import get_client, get_db
from frmj.cli import app
from frmj.cli._completion import (
    _complete_account_name,
    _complete_instrument,
    _complete_txn_type,
)
from frmj.cli._display import _JOURNAL_INDENT, _display_transaction
from frmj.cli.sync import _auto_sync, _report_sync_targets

# ---------------------------------------------------------------------------
# Tag helpers (shared by the tag command and trade's post-fill tag prompt)
# ---------------------------------------------------------------------------


def _validate_tag(raw: str) -> str | None:
    """Normalise *raw* to a lowercase tag string, or return None if invalid.

    Valid tags are non-empty and contain only ASCII letters, digits, hyphens,
    and underscores.  Spaces are NOT allowed (they act as delimiters in the
    CLI prompts).
    """
    t = raw.strip().lower()
    if not t:
        return None
    import re

    if not re.fullmatch(r"[a-z0-9_-]+", t):
        return None
    return t


def _attach_tags(
    conn: sqlite3.Connection,
    transaction_id: int,
    raw_tags: list[str],
) -> int:
    """Insert *raw_tags* for *transaction_id*, skipping duplicates and invalids.

    Returns the count of tags actually inserted (duplicates and invalids not
    counted).  Uses INSERT OR IGNORE so idempotent re-tagging is harmless.
    """
    # Validate and normalise first, reporting each rejected tag.
    valid: list[str] = []
    for raw in raw_tags:
        t = _validate_tag(raw)
        if t is None:
            typer.echo(
                f"  Skipped invalid tag {raw!r} "
                "(only letters, digits, hyphens, underscores allowed).",
                err=True,
            )
            continue
        valid.append(t)
    return queries.add_tags(conn, transaction_id, valid)


def _complete_oanda_id(incomplete: str) -> list[str]:
    """Return locally-synced Oanda transaction IDs starting with *incomplete*.

    Filtered in SQL (rather than fetched in full like the other DB-backed
    completers) since the transactions table can grow much larger than the
    account/tag/group tables the other completers draw from.
    """
    conn = get_db()
    try:
        # Match _resolve_transaction: only suggest the active account's IDs.
        account = get_active_account(conn)
        return queries.list_oanda_ids_with_prefix(
            conn, incomplete, account.oanda_id if account is not None else None
        )
    finally:
        conn.close()


def _complete_tag(incomplete: str) -> list[str]:
    """Return distinct tags already attached to some transaction in the local DB."""
    conn = get_db()
    try:
        tags = queries.list_tags(conn)
    finally:
        conn.close()
    return [t for t in tags if t.startswith(incomplete.lower())]


def _resolve_transaction(conn: sqlite3.Connection, oanda_id: str) -> int:
    """Return the local ``transactions.id`` for *oanda_id*, or exit 1.

    Oanda transaction IDs are only unique within one account, so the lookup
    is scoped to the active account.  With no active account there is
    nothing to scope to: a unique match is accepted, but an ID present in
    several accounts is rejected as ambiguous rather than guessed at.
    """
    account = get_active_account(conn)

    # Step 1: find candidate rows, scoped to the active account if any.
    ids = queries.find_transaction_ids(
        conn, oanda_id, account.oanda_id if account is not None else None
    )
    where = f" for account {account.name!r}" if account is not None else ""

    # Step 2: exactly one match is the only acceptable outcome.
    if not ids:
        typer.echo(
            f"Transaction {oanda_id!r} not found in local database{where}. "
            f"Run 'frmj sync' first.",
            err=True,
        )
        raise typer.Exit(1)
    if len(ids) > 1:
        typer.echo(
            f"Transaction {oanda_id!r} exists in {len(ids)} accounts. "
            "Select one first with 'frmj account use NAME'.",
            err=True,
        )
        raise typer.Exit(1)
    return ids[0]


#: Transactions this close together (in one account) are shown as one group:
#: a trade's market order, fill, and the TP/SL orders frmj attaches just
#: after the fill land within a second or so of each other.
_GROUP_GAP = timedelta(seconds=2)


def _same_group(a: sqlite3.Row, b: sqlite3.Row) -> bool:
    """Return True if transactions *a* and *b* belong in one journal group.

    Oanda's batch IDs can't be used for this: frmj attaches TP/SL in a
    separate request after a market fill, so they get a batch of their own.
    Closeness in time is the reliable signal instead.
    """
    if a["account_id"] != b["account_id"]:
        return False
    # Seconds precision is enough; Oanda's fractional digits vary in length.
    ta = datetime.fromisoformat(a["time"][:19])
    tb = datetime.fromisoformat(b["time"][:19])
    return abs(ta - tb) <= _GROUP_GAP


def _echo_wrapped(label: str, text: str, width: int) -> None:
    """Print ``label: text`` as an indented journal detail, wrapped to *width*.

    Continuation lines hang under the start of *text*, so a long note reads
    as one block instead of running back to the left margin.  Words longer
    than a line (e.g. a URL) are left whole rather than split mid-word.
    """
    first = f"{_JOURNAL_INDENT}{label}: "
    typer.echo(
        textwrap.fill(
            text,
            width=width,
            initial_indent=first,
            subsequent_indent=" " * len(first),
            break_long_words=False,
            break_on_hyphens=False,
        )
    )


# ---------------------------------------------------------------------------
# note command
# ---------------------------------------------------------------------------


@app.command()
def note(
    oanda_id: str = typer.Argument(
        ...,
        help="Oanda transaction ID to annotate",
        autocompletion=_complete_oanda_id,
    ),
    text: str = typer.Argument(..., help="Note text"),
) -> None:
    """Attach a note to a locally-synced transaction."""
    conn = get_db()
    try:
        txn_id = _resolve_transaction(conn, oanda_id)
        queries.add_note(conn, txn_id, text)
    finally:
        conn.close()
    typer.echo(f"Note added to transaction {oanda_id}.")


# ---------------------------------------------------------------------------
# tag command
# ---------------------------------------------------------------------------


@app.command()
def tag(
    oanda_id: str = typer.Argument(
        ..., help="Oanda transaction ID to tag", autocompletion=_complete_oanda_id
    ),
    tags: list[str] = typer.Argument(
        ..., help="One or more tags to attach", autocompletion=_complete_tag
    ),
) -> None:
    """Attach one or more labels to a locally-synced transaction."""
    conn = get_db()
    try:
        txn_id = _resolve_transaction(conn, oanda_id)
        attached = _attach_tags(conn, txn_id, tags)
    finally:
        conn.close()
    label = "tag" if attached == 1 else "tags"
    typer.echo(f"{attached} {label} added to transaction {oanda_id}.")


# ---------------------------------------------------------------------------
# journal command
# ---------------------------------------------------------------------------


@app.command()
def journal(
    n: int = typer.Option(
        20, "--number", "-n", help="Number of recent transactions to show."
    ),
    instrument: str | None = typer.Option(
        None,
        "--instrument",
        "-i",
        help="Filter to one instrument, e.g. EUR_USD.",
        autocompletion=_complete_instrument,
        show_default=False,
    ),
    txn_type: str | None = typer.Option(
        None,
        "--type",
        "-t",
        help="Filter by transaction type, e.g. ORDER_FILL.",
        autocompletion=_complete_txn_type,
        show_default=False,
    ),
    since: str | None = typer.Option(
        None,
        "--since",
        "-s",
        help="Show transactions on or after this date, e.g. 2026-04-01.",
        show_default=False,
    ),
    with_notes: bool = typer.Option(
        False,
        "--with-notes",
        "-w",
        help="Only show transactions that have at least one note.",
    ),
    filter_tag: str | None = typer.Option(
        None,
        "--tag",
        "-T",
        help="Filter to transactions tagged with this label.",
        autocompletion=_complete_tag,
        show_default=False,
    ),
    all_accounts: bool = typer.Option(
        False,
        "--all-accounts",
        "-A",
        help="Show transactions from every account, not just the active one.",
    ),
    account_name: str | None = typer.Option(
        None,
        "--account",
        "-a",
        help="Use this account instead of the active one (see 'frmj account list').",
        autocompletion=_complete_account_name,
        show_default=False,
    ),
) -> None:
    """Show recent transactions with their notes and tags.

    By default only the active account's transactions are shown; pass
    ``--account NAME`` to show another account's instead, or
    ``--all-accounts`` to include every account in the local database.  When
    no active account is configured there is nothing to scope to, so all
    accounts are shown.
    """
    # The two scoping options contradict each other; refuse rather than
    # silently letting one win.
    if account_name is not None and all_accounts:
        typer.echo(
            "Error: --account and --all-accounts cannot be used together.", err=True
        )
        raise typer.Exit(1)

    conn = get_db()

    # Resolve the scope locally (no token needed) so the listing works even
    # when the auto-sync below fails.  A typo in --account must fail here
    # rather than fall through to showing every account.
    account = None if all_accounts else resolve_account(conn, account_name)
    if account is None and account_name is not None:
        typer.echo(
            f"Error: No account named '{account_name}'. List accounts with:\n"
            "  frmj account list",
            err=True,
        )
        conn.close()
        raise typer.Exit(1)

    # Auto-sync: best-effort; journal display proceeds even if sync fails.
    # A view of every account syncs every account, so none is shown stale.
    _auto_sync(
        conn, _report_sync_targets(conn, account_name, account is None), get_client
    )

    try:
        # Scope to the resolved account unless the user asked for everything.
        txns = queries.list_recent_transactions(
            conn,
            n,
            account_id=account.oanda_id if account is not None else None,
            txn_type=txn_type,
            since=since,
            instrument=instrument,
            with_notes=with_notes,
            tag=filter_tag,
        )

        # When several accounts are shown, label each row with its profile
        # name.  IDs with no profile (e.g. a removed account) fall back to
        # the raw Oanda ID.  If two profiles share an Oanda ID, the first
        # alphabetically wins — list_accounts is ordered by name.
        labels: dict[str, str] = {}
        label_w = 0
        if account is None:
            for rec in list_accounts(conn):
                labels.setdefault(rec.oanda_id, rec.name)
            label_w = max(
                (len(labels.get(t["account_id"], t["account_id"])) for t in txns),
                default=0,
            )

        active_filters = [
            f
            for f in [
                f"account={account.name}" if account else "",
                f"instrument={instrument}" if instrument else "",
                f"type={txn_type}" if txn_type else "",
                f"since={since}" if since else "",
                "with-notes" if with_notes else "",
                f"tag={filter_tag}" if filter_tag else "",
            ]
            if f
        ]
        if active_filters:
            typer.echo(f"Filter: {', '.join(active_filters)}")

        if not txns:
            typer.echo("No transactions in local database.")
            return

        # Pad IDs to a common width so the time column lines up, and wrap
        # notes and tags to the terminal so long ones stay readable.
        id_w = max(len(t["oanda_id"]) for t in txns)
        wrap_w = shutil.get_terminal_size().columns

        prev: sqlite3.Row | None = None
        for txn in txns:
            # A blank line starts each group of related transactions, so a
            # trade's order, fill, and TP/SL orders read as one block.
            if prev is not None and not _same_group(prev, txn):
                typer.echo("")
            prev = txn

            label = (
                None
                if account is not None
                else labels.get(txn["account_id"], txn["account_id"]).ljust(label_w)
            )
            _display_transaction(txn, label, id_w, conn)
            if txn["type"] == "ORDER_FILL":
                plan = queries.get_trade_plan(conn, txn["id"])
                if plan:
                    parts: list[str] = []
                    if plan["tp_price"]:
                        parts.append(f"TP {plan['tp_price']}")
                    if plan["sl_price"]:
                        # Note an ATR-based stop's multiple, e.g. "(1.5× ATR)".
                        atr_note = (
                            f" ({plan['sl_atr_multiple']}× ATR)"
                            if plan["sl_atr_multiple"]
                            else ""
                        )
                        parts.append(f"SL {plan['sl_price']}{atr_note}")
                    if plan["trail_pips"]:
                        parts.append(f"Trail {plan['trail_pips']}p")
                    if parts:
                        _echo_wrapped("Plan", "  ".join(parts), wrap_w)
            for body in queries.list_notes(conn, txn["id"]):
                _echo_wrapped("Note", body, wrap_w)
            txn_tags = queries.list_transaction_tags(conn, txn["id"])
            if txn_tags:
                _echo_wrapped("Tags", "  ".join(txn_tags), wrap_w)
    finally:
        conn.close()
