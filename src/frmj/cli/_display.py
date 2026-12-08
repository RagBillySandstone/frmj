"""Display/formatting helpers shared by two or more CLI commands.

Helpers used by only a single command live next to that command instead
(e.g. ``_display_stats`` in ``stats.py``, ``_display_financing_rates`` in
``financing.py``, ``_display_exits`` in ``_trade_helpers.py``).
"""

from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timezone
from decimal import Decimal

import typer

from frmj import queries
from frmj.accounts import resolve_account
from frmj.domain.pricing import pip_size
from frmj.domain.sizing import InstrumentSpec, PriceQuote
from frmj.execution.oanda import (
    AccountSummary,
    FinancingRate,
    OpenTrade,
    PendingOrder,
)

# ---------------------------------------------------------------------------
# Financing-rate formatting (shared by financing.py and trade.py)
# ---------------------------------------------------------------------------


def _fmt_financing_pct(rate: Decimal) -> str:
    """Format an annualized financing-rate fraction as a signed percentage.

    E.g. ``Decimal("-0.0141")`` -> ``"-1.4100%"``. Four decimal places
    (rather than the app-wide 1dp convention used for trade-level
    percentages like win rate) because financing-rate differences that
    matter to a carry trader are often well under 1%.
    """
    return f"{rate * 100:+.4f}%"


def _color_financing_pct(rate: Decimal) -> str:
    """Color a formatted financing-rate percentage green (positive) or red (negative)."""
    text = _fmt_financing_pct(rate)
    if rate > 0:
        return typer.style(text, fg=typer.colors.GREEN)
    if rate < 0:
        return typer.style(text, fg=typer.colors.RED)
    return text


#: Divisor Oanda uses to turn its annualized financing rate into a daily
#: figure. We don't attempt to model the Wednesday triple-charge (weekend
#: rollover) — this is a plain daily estimate, not what Oanda will actually
#: post on any given day.
_FINANCING_DAYS_PER_YEAR = Decimal("365")


def _daily_financing_home(
    *, units: int, entry_price: Decimal, quote_to_home: Decimal, rate: Decimal
) -> Decimal:
    """Estimate one day's financing accrual for a position, in home currency.

    ``rate`` is Oanda's annualized financing fraction for the position's
    direction (``FinancingRate.long_rate`` or ``.short_rate``); it already
    carries the sign (positive = position earns financing, negative =
    position pays it). The notional position value is ``units * entry_price``
    in quote currency, converted to home currency via ``quote_to_home``.
    """
    notional_home = Decimal(units) * entry_price * quote_to_home
    return notional_home * rate / _FINANCING_DAYS_PER_YEAR


# ---------------------------------------------------------------------------
# P/L formatting (shared by close.py, trade.py, positions.py, stats.py,
# journal.py)
# ---------------------------------------------------------------------------


def _pl_str(amount: Decimal) -> str:
    """Return a sign-prefixed, coloured P/L string: green ≥0, red <0.

    The sign goes before the dollar sign (``+$12.00``, ``-$3.50``), matching
    ``_color_pl`` so every command writes amounts the same way.
    """
    sign = "+" if amount >= 0 else "-"
    color = typer.colors.GREEN if amount >= 0 else typer.colors.RED
    # abs() also drops a negative zero's sign, which Decimal would otherwise
    # keep in formatting (e.g. "-0.00") and double up with the "+" prefix.
    return typer.style(f"{sign}${abs(amount):,.2f}", fg=color)


def _color_pl(pl: Decimal) -> str:
    """Return a colored P/L string like '+$45.23' or '-$3.50' (no leading spaces)."""
    sign = "+" if pl > 0 else "-" if pl < 0 else ""
    text = f"{sign}${abs(pl):,.2f}"
    if pl > 0:
        return typer.style(text, fg=typer.colors.GREEN)
    if pl < 0:
        return typer.style(text, fg=typer.colors.RED)
    return text


def _pl_visible_width(pl: Decimal) -> int:
    """Return the visible (non-ANSI) character width of the string _color_pl produces."""
    sign = "+" if pl > 0 else "-" if pl < 0 else ""
    return len(f"{sign}${abs(pl):,.2f}")


def _color_pl_padded(pl: Decimal, width: int) -> str:
    """Return _color_pl(pl) right-justified to *width* visible chars.

    Leading spaces are prepended so the dollar sign and digits are flush-right
    within the column, regardless of the numeric magnitude of *pl*.
    """
    return " " * max(0, width - _pl_visible_width(pl)) + _color_pl(pl)


# ---------------------------------------------------------------------------
# Timestamp formatting (shared by journal.py and positions.py)
# ---------------------------------------------------------------------------


def _to_local_str(ts: str) -> str:
    """Convert an Oanda UTC timestamp to local wall-clock time (YYYY-MM-DD HH:MM:SS)."""
    dt = datetime.fromisoformat(ts[:19]).replace(tzinfo=timezone.utc).astimezone()
    return dt.strftime("%Y-%m-%d %H:%M:%S")


# ---------------------------------------------------------------------------
# Transaction row display (shared by journal.py and sync.py's _watch_loop)
# ---------------------------------------------------------------------------

# Indent for the detail lines under a transaction's header line, shared with
# the Plan/Note/Tags lines journal.py prints beneath it.
_JOURNAL_INDENT = "    "

# Oanda fill reasons for a market order that closed a trade or a whole
# position by hand (e.g. ``frmj close`` or the Oanda web portal).
_MANUAL_CLOSE_REASONS = frozenset(
    {"MARKET_ORDER_TRADE_CLOSE", "MARKET_ORDER_POSITION_CLOSEOUT"}
)


#: Short labels for the exit orders Oanda attaches to a trade, matching the
#: labels a closing ORDER_FILL gets from the exit that closed it.
_EXIT_ORDER_LABELS: dict[str, str] = {
    "TAKE_PROFIT_ORDER": "TP",
    "STOP_LOSS_ORDER": "SL",
    "GUARANTEED_STOP_LOSS_ORDER": "GSL",
    "TRAILING_STOP_LOSS_ORDER": "TS",
}

#: The ``...OnFill`` exits an entry order may carry, with their labels.
_ON_FILL_EXITS: tuple[tuple[str, str], ...] = (
    ("takeProfitOnFill", "TP"),
    ("stopLossOnFill", "SL"),
    ("guaranteedStopLossOnFill", "GSL"),
    ("trailingStopLossOnFill", "TS"),
)


def _display_transaction(
    txn: sqlite3.Row,
    account_label: str | None = None,
    id_width: int = 0,
    conn: sqlite3.Connection | None = None,
) -> None:
    """Print one transaction for the journal; see ``_format_transaction``."""
    for line in _format_transaction(txn, account_label, id_width, conn):
        typer.echo(line)


def _related_json(
    conn: sqlite3.Connection | None, account_id: str | None, oanda_id: object
) -> dict | None:
    """Return the parsed JSON of transaction *oanda_id* in *account_id*.

    ``None`` when there's no connection or account to look in, no ID, or
    the transaction isn't in the local ledger. The row's ``type`` column
    fills in ``"type"`` should the JSON lack it.
    """
    if conn is None or account_id is None or not oanda_id:
        return None
    row = queries.get_transaction(conn, str(oanda_id), account_id)
    if row is None:
        return None
    data = json.loads(row["raw_json"])
    data.setdefault("type", row["type"])
    return data


def _instrument_of(
    data: dict, conn: sqlite3.Connection | None, account_id: str | None
) -> str:
    """Return the instrument transaction *data* concerns, or ``""``.

    Most order and fill transactions name it directly. A trade's exit
    orders (TP/SL/trailing stop) name only the trade, so it's taken from
    the fill that opened that trade; an ``ORDER_CANCEL`` names only the
    order, so it's taken from that order (or, for an exit order, its
    trade). Lookups need *conn*; without it only direct names are found.
    """
    if data.get("instrument"):
        return str(data["instrument"])
    # Exit orders (and other trade-level events) carry the trade's ID, which
    # is also the ID of the fill that opened it.
    trade_fill = _related_json(conn, account_id, data.get("tradeID"))
    if trade_fill is not None and trade_fill.get("instrument"):
        return str(trade_fill["instrument"])
    # A cancel names its order; that order names the instrument or a trade.
    # Only one hop: the cancelled order is never itself a cancel.
    if data.get("type") == "ORDER_CANCEL":
        order = _related_json(conn, account_id, data.get("orderID"))
        if order is not None:
            return _instrument_of(order, conn, account_id)
    return ""


#: Most instruments a daily-financing line names before summarising the
#: rest as "+N", so a many-position account's line still fits 80 columns.
_MAX_FINANCED_SHOWN = 3


def _financed_instruments(data: dict) -> str:
    """Return the instruments a ``DAILY_FINANCING`` parent covers, or ``""``.

    Oanda lists each financed instrument under ``positionFinancings``.
    E.g. ``"AUD_USD, NZD_CAD"`` or ``"AUD_USD, EUR_USD, GBP_USD +2"``.
    """
    names = [
        str(pf["instrument"])
        for pf in data.get("positionFinancings") or []
        if isinstance(pf, dict) and pf.get("instrument")
    ]
    shown = ", ".join(names[:_MAX_FINANCED_SHOWN])
    hidden = len(names) - _MAX_FINANCED_SHOWN
    return f"{shown} +{hidden}" if hidden > 0 else shown


def _describe_exit_order(order_type: str, data: dict) -> str:
    """Return a trade exit order as ``TP @ PRICE`` or ``TS DISTANCE behind``.

    A trailing stop has no fixed price, only the distance it trails by
    (in price units, as Oanda reports it).
    """
    label = _EXIT_ORDER_LABELS[order_type]
    if data.get("price"):
        return f"{label} @ {data['price']}"
    if data.get("distance"):
        return f"{label} {data['distance']} behind"
    return label


def _describe_order(
    data: dict, conn: sqlite3.Connection | None, account_id: str | None
) -> str:
    """Return an entry or close order's side, size, and price level.

    E.g. ``BUY 1,000 units @ 1.08542  TP 1.09000  close #119``. A market
    order has no price of its own, so the price shown is the one it filled
    at (when its fill has been synced). Pending entry orders (limit, stop,
    market-if-touched) show their order price. Any exits to attach on fill
    follow, then what a closing order closes.
    """
    # "parts" read as one phrase (side, size, price); "extras" follow it,
    # each set off by two spaces like the P/L on a fill line.
    parts: list[str] = []
    extras: list[str] = []

    # Side and size. A rejected closeout may have no numeric units.
    try:
        units = int(Decimal(str(data["units"])))
        side = "BUY" if units >= 0 else "SELL"
        parts.append(f"{side} {abs(units):,} units")
    except (KeyError, ArithmeticError, ValueError):
        pass

    # Price level: the order's own price, else (market orders) the fill's.
    price = data.get("price")
    if not price and data.get("type") == "MARKET_ORDER":
        fill_raw = (
            queries.get_order_fill_json(conn, str(data["id"]), account_id)
            if conn is not None and account_id is not None and data.get("id")
            else None
        )
        if fill_raw:
            price = json.loads(fill_raw).get("price")
    if price:
        parts.append(f"@ {price}")

    # Exits requested with the order, applied when it fills.
    for key, label in _ON_FILL_EXITS:
        exit_spec = data.get(key)
        if isinstance(exit_spec, dict):
            if exit_spec.get("price"):
                extras.append(f"{label} {exit_spec['price']}")
            elif exit_spec.get("distance"):
                extras.append(f"{label} {exit_spec['distance']} behind")

    # What a closing order closes: one trade, or a whole position.
    trade_close = data.get("tradeClose")
    if isinstance(trade_close, dict) and trade_close.get("tradeID"):
        extras.append(f"close #{trade_close['tradeID']}")
    elif data.get("longPositionCloseout") or data.get("shortPositionCloseout"):
        extras.append("close position")

    return "  ".join([" ".join(parts), *extras]).strip()


def _format_transaction(
    txn: sqlite3.Row,
    account_label: str | None = None,
    id_width: int = 0,
    conn: sqlite3.Connection | None = None,
) -> list[str]:
    """Return one transaction's journal lines: a header plus any details.

    The header is ``#ID  TIME  [ACCOUNT  ]TYPE`` — short enough to fit an
    80-column terminal.  Every transaction tied to an instrument adds one
    indented detail line beneath it, starting with the instrument:

    * fills: direction, units, fill price, and any P/L;
    * market and pending entry orders: side, units, and price level (a
      market order's fill price), plus any TP/SL to attach on fill;
    * TP/SL/trailing-stop orders: the price (or trailing distance) and the
      trade they guard;
    * order cancels: the cancelled order, described the same way;
    * daily financing: the instrument(s) and the amount.

    Account-level transactions (funding, margin calls, account creation)
    have no instrument and stay header-only.

    *conn*, when given, is used to look up related transactions in the
    local ledger: the instrument of an exit order's trade or a cancelled
    order, and a market order's fill price. Without it only what the
    transaction's own JSON holds is shown.

    *account_label*, when given, is printed after the time so rows from
    different accounts can be told apart (used by ``frmj journal
    --all-accounts``).  Callers pass it pre-padded to a common width so the
    type column stays aligned.  *id_width* pads the ID the same way, so the
    time column lines up when IDs in one listing differ in length.
    """
    time_short = _to_local_str(txn["time"])
    txn_type = txn["type"]
    # Rows from every caller carry account_id; guard for older row shapes.
    account_id = txn["account_id"] if "account_id" in txn.keys() else None

    detail = ""
    if txn_type == "ORDER_FILL":
        try:
            data = json.loads(txn["raw_json"])
            instrument = data.get("instrument", "")
            units = int(Decimal(data.get("units", "0")))
            reason = data.get("reason", "")
            side = "BUY" if units >= 0 else "SELL"
            # A closing fill is labelled by what closed it, not by its own
            # units' sign — closing a short is a BUY but not a LONG.
            if reason == "TAKE_PROFIT_ORDER":
                direction = "TP"
            elif reason == "STOP_LOSS_ORDER":
                direction = "SL"
            elif reason == "TRAILING_STOP_LOSS_ORDER":
                direction = "TS"
            elif reason in _MANUAL_CLOSE_REASONS:
                direction = "CLOSE"
            else:
                direction = "LONG" if units >= 0 else "SHORT"
            detail = f"{instrument} {direction} {side} {abs(units):,} units"
            price = data.get("price")
            if price:
                detail += f" @ {price}"
            # pl is non-zero only on closing fills; opening fills carry "0".
            pl_val = Decimal(data.get("pl", "0") or "0")
            if pl_val != 0:
                detail += f"  P/L {_color_pl(pl_val)}"
        except Exception:
            pass

    elif txn_type == "DAILY_FINANCING":
        try:
            data = json.loads(txn["raw_json"])
            # Parent has "financing"; per-instrument children have "amount".
            raw_amount = data.get("amount") or data.get("financing") or "0"
            amount_val = Decimal(raw_amount)
            instrument = data.get("instrument", "") or _financed_instruments(data)
            prefix = f"{instrument}  " if instrument else ""
            if amount_val != 0:
                detail = f"{prefix}Financing {_color_pl(amount_val)}"
            else:
                detail = instrument
        except Exception:
            pass

    else:
        # Orders, exit orders, cancels, rejects, and trade-level events:
        # instrument first, then the price level where the type has one.
        try:
            data = json.loads(txn["raw_json"])
            # The row's columns are authoritative for its own ID and type.
            data.setdefault("id", txn["oanda_id"])
            data.setdefault("type", txn_type)
            instrument = _instrument_of(data, conn, account_id)
            if txn_type in _EXIT_ORDER_LABELS:
                what = _describe_exit_order(txn_type, data)
                if data.get("tradeID"):
                    what += f"  trade #{data['tradeID']}"
            elif txn_type == "ORDER_CANCEL":
                # Describe the order that was cancelled, if it's synced.
                order = _related_json(conn, account_id, data.get("orderID"))
                order_type = order.get("type", "") if order else ""
                if order_type in _EXIT_ORDER_LABELS:
                    what = _describe_exit_order(order_type, order or {})
                elif order is not None:
                    what = _describe_order(order, conn, account_id)
                else:
                    what = ""
                if data.get("orderID"):
                    what = f"{what}  order #{data['orderID']}".strip()
            else:
                what = _describe_order(data, conn, account_id)
            # Account-level events have neither; they stay header-only.
            if instrument or what:
                detail = f"{instrument} {what}".strip()
        except Exception:
            pass

    oanda_id = f"#{txn['oanda_id']}".ljust(id_width + 1)
    account_col = f"{account_label}  " if account_label is not None else ""
    lines = [f"{oanda_id}  {time_short}  {account_col}{txn['type']}"]
    if detail:
        lines.append(f"{_JOURNAL_INDENT}{detail}")
    return lines


# ---------------------------------------------------------------------------
# Open-position display (positions.py)
# ---------------------------------------------------------------------------


def _projected_pl_at_price(
    trade: OpenTrade, exit_price: Decimal, quote_to_home: Decimal
) -> Decimal:
    """Home-currency P/L if *trade* were closed at *exit_price* right now.

    Positive when *exit_price* is favorable for the trade's direction
    (up for LONG, down for SHORT), matching the sign convention used by
    ``compute_exit_levels``'s ``projected_profit_home``/``projected_loss_home``.
    """
    favor_sign = Decimal(1) if trade.direction == "LONG" else Decimal(-1)
    return favor_sign * (exit_price - trade.open_price) * trade.units * quote_to_home


def _profit_pips_and_pct(
    trade: OpenTrade, quote: PriceQuote, spec: InstrumentSpec | None
) -> tuple[Decimal | None, Decimal]:
    """Return the trade's open profit as ``(pips, percent)``, as Oanda's web
    portal shows them in its Trades list.

    Both measure the price move from entry to the price the trade would
    close at now — the bid for a LONG, the ask for a SHORT — signed so a
    favorable move is positive. Percent is that move relative to the entry
    price (e.g. ``Decimal("-0.32")`` for -0.32%), independent of position
    size. Pips is ``None`` when *spec* (needed for pip size) is unavailable.
    """
    # Close side of the book, and the move signed in the trade's favor.
    close_price = quote.bid if trade.direction == "LONG" else quote.ask
    favor_sign = Decimal(1) if trade.direction == "LONG" else Decimal(-1)
    move = favor_sign * (close_price - trade.open_price)

    pips = move / pip_size(spec) if spec is not None else None
    pct = move / trade.open_price * 100
    return pips, pct


def _signed_colored(text: str, value: Decimal) -> str:
    """Color *text* green when *value* ≥ 0, red otherwise (as ``_pl_str``)."""
    color = typer.colors.GREEN if value >= 0 else typer.colors.RED
    return typer.style(text, fg=color)


def _display_open_trade(
    trade: OpenTrade,
    quote: PriceQuote | None,
    spec: InstrumentSpec | None,
    financing_rate: FinancingRate | None,
    has_note: bool,
) -> None:
    """Print one open trade in the positions view, sized to fit an 80-column
    terminal: the trade header (ID, instrument, direction, size, entry),
    then P/L (with pips and percent) and margin, then daily financing and
    open time, then each exit level (TP, SL, trailing stop) on its own line.

    ``quote`` is the live quote for the trade's instrument. Its close-side
    price gives the trade's profit in pips and percent, and its
    ``quote_to_home`` rate is used to show the dollar P/L expected if the
    trade hits TP or SL, and to convert the estimated daily financing charge
    into home currency. ``None`` when the live quote couldn't be fetched, in
    which case only the dollar P/L and raw TP/SL prices are shown.

    ``spec`` is the instrument's spec, needed for pip size. ``None`` when it
    couldn't be fetched, in which case the pip figure is omitted.

    ``financing_rate`` is the instrument's current long/short annualized
    financing rate. ``None`` when it couldn't be fetched, in which case no
    financing figure is shown.

    ``has_note`` adds a ``[note]`` flag: the trade's opening fill has notes
    in the local journal.
    """
    note_flag = "  [note]" if has_note else ""

    time_short = _to_local_str(trade.open_time)
    quote_to_home = quote.quote_to_home if quote is not None else None

    typer.echo(
        f"  #{trade.trade_id}  {trade.instrument}  {trade.direction}"
        f"  {trade.units:,} units  @ {trade.open_price}{note_flag}"
    )

    exits_parts: list[str] = []
    if trade.take_profit_price is not None:
        tp_str = f"TP: {trade.take_profit_price}"
        if quote_to_home is not None:
            tp_pl = _projected_pl_at_price(
                trade, trade.take_profit_price, quote_to_home
            )
            tp_str += f" ({_pl_str(tp_pl)})"
        exits_parts.append(tp_str)
    if trade.stop_loss_price is not None:
        sl_str = f"SL: {trade.stop_loss_price}"
        if quote_to_home is not None:
            sl_pl = _projected_pl_at_price(trade, trade.stop_loss_price, quote_to_home)
            sl_str += f" ({_pl_str(sl_pl)})"
        exits_parts.append(sl_str)
    if trade.trailing_stop_distance is not None:
        # The trigger price moves, so show where it is now and the P/L
        # there, plus the fixed distance it trails by (in price units).
        trail_str = "Trail:"
        if trade.trailing_stop_price is not None:
            trail_str += f" {trade.trailing_stop_price}"
            if quote_to_home is not None:
                trail_pl = _projected_pl_at_price(
                    trade, trade.trailing_stop_price, quote_to_home
                )
                trail_str += f" ({_pl_str(trail_pl)})"
        trail_str += f" [{trade.trailing_stop_distance} behind]"
        exits_parts.append(trail_str)
    if not exits_parts:
        exits_parts.append("no TP/SL set")

    financing_str = ""
    if financing_rate is not None and quote_to_home is not None:
        rate = (
            financing_rate.long_rate
            if trade.direction == "LONG"
            else financing_rate.short_rate
        )
        daily_financing = _daily_financing_home(
            units=trade.units,
            entry_price=trade.open_price,
            quote_to_home=quote_to_home,
            rate=rate,
        )
        financing_str = f"financing: {_pl_str(daily_financing)}/day  "

    # Profit in pips and percent, alongside the dollar P/L. Decimal keeps a
    # negative zero's sign ("-0.0"), so normalize zero before formatting.
    profit_str = ""
    if quote is not None:
        pips, pct = _profit_pips_and_pct(trade, quote, spec)
        profit_parts: list[str] = []
        if pips is not None:
            pips = abs(pips) if pips == 0 else pips
            profit_parts.append(_signed_colored(f"{pips:+,.1f} pips", pips))
        pct = abs(pct) if pct == 0 else pct
        profit_parts.append(_signed_colored(f"{pct:+.2f}%", pct))
        profit_str = f" ({', '.join(profit_parts)})"

    # Short lines under the header so the trade fits an 80-column terminal:
    # P/L and margin, then financing and open time, then one exit per line.
    typer.echo(
        f"         P/L: {_pl_str(trade.unrealised_pl)}{profit_str}"
        f"  margin: ${trade.margin_used:,.2f}"
    )
    typer.echo(f"         {financing_str}opened {time_short}")
    for exit_str in exits_parts:
        typer.echo(f"         {exit_str}")
    typer.echo("")


def _display_pending_order(
    order: PendingOrder, quote: PriceQuote | None, has_note: bool
) -> None:
    """Print one pending entry order in the positions view, sized to fit an
    80-column terminal: the order header (ID, instrument, direction, type,
    size, price), then the market price, time in force, and placement time,
    then each exit level (TP, SL, trailing stop) on its own line.

    ``quote`` is the instrument's live quote, used to show the current price
    on the side the order would fill against (ask for a long, bid for a
    short) next to the order's price. ``None`` when the quote couldn't be
    fetched, in which case that figure is omitted.

    ``has_note`` adds a ``[note]`` flag: the order's own transaction (the
    order ID) has notes, which is where ``frmj trade --limit`` puts them
    until the order fills.
    """
    note_flag = "  [note]" if has_note else ""

    # "MARKET_IF_TOUCHED" reads better as "MARKET IF TOUCHED".
    order_type = order.order_type.replace("_", " ")
    typer.echo(
        f"  #{order.order_id}  {order.instrument}  {order.direction} {order_type}"
        f"  {order.units:,} units  @ {order.price}{note_flag}"
    )

    # Show the side of the book the order fills against.
    market_str = ""
    if quote is not None:
        if order.direction == "LONG":
            market_str = f"market: ask {quote.ask}  "
        else:
            market_str = f"market: bid {quote.bid}  "
    typer.echo(
        f"         {market_str}{order.time_in_force}"
        f"  placed {_to_local_str(order.create_time)}"
    )

    parts: list[str] = []
    if order.take_profit_price is not None:
        parts.append(f"TP: {order.take_profit_price}")
    if order.stop_loss_price is not None:
        parts.append(f"SL: {order.stop_loss_price}")
    if order.trailing_stop_distance is not None:
        parts.append(f"Trail: {order.trailing_stop_distance} behind")
    if (
        order.take_profit_price is None
        and order.stop_loss_price is None
        and order.trailing_stop_distance is None
    ):
        parts.append("no TP/SL set")
    for part in parts:
        typer.echo(f"         {part}")
    typer.echo("")


def _display_account_summary(summary: AccountSummary) -> None:
    """Print account-level summary rows beneath the positions table."""
    rows: list[tuple[str, str]] = [
        ("NAV", f"${summary.nav:,.2f}"),
        ("Unrealized P/L", _pl_str(summary.unrealized_pl)),
        ("Balance", f"${summary.balance:,.2f}"),
        ("Realized P/L", _pl_str(summary.realized_pl)),
        ("Position Value", f"${summary.position_value:,.2f}"),
        ("Margin Used", f"${summary.margin_used:,.2f}"),
        ("Margin Available", f"${summary.margin_available:,.2f}"),
        # Oanda reports a fraction; 100% means margin closeout begins.
        ("Margin Closeout", f"{summary.margin_closeout_percent * 100:.2f}%"),
    ]
    label_width = max(len(label) for label, _ in rows)
    for label, value in rows:
        typer.echo(f"  {label:<{label_width}}  {value}")
    typer.echo("")


# ---------------------------------------------------------------------------
# Account header (shared by close, positions, sync, and tstop)
# ---------------------------------------------------------------------------


def _display_account_header(conn: sqlite3.Connection, account_name: str | None) -> None:
    """
    Print ``Account: NAME  [practice|live, OANDA_ID]`` for the target account.

    *account_name* is the command's ``--account`` override, or ``None`` for the
    active account. Commands print this before any results or confirmation
    prompt so their output can't be mistaken for another account's.

    Prints nothing when the account can't be resolved: callers have either
    already failed on that (``get_client``) or will report it themselves.
    """
    record = resolve_account(conn, account_name)
    if record is None:
        return
    acct_type = "practice" if record.is_practice else "live"
    typer.echo(f"Account: {record.name}  [{acct_type}, {record.oanda_id}]")
