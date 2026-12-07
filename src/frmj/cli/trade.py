"""``frmj trade`` — plan and (optionally) execute a trade, single or multi-account."""

from __future__ import annotations

import sqlite3
from decimal import Decimal
from typing import NoReturn

import typer

from frmj import queries, services
from frmj.accounts import (
    is_live_mode,
    list_accounts,
    list_group_members,
    resolve_account,
)
from frmj.app import (
    clear_draft_plan,
    get_atr_config,
    get_client,
    get_db,
    get_risk_config,
    load_draft_plan,
    save_draft_plan,
)
from frmj.cli import app
from frmj.cli._completion import (
    _complete_account_group,
    _complete_account_name,
    _complete_direction,
    _complete_instrument,
)
from frmj.cli._display import _color_financing_pct, _daily_financing_home, _pl_str
from frmj.cli._trade_helpers import (
    _DECLINE_WORDS,
    ExactPriceCheck,
    _display_daily_atr,
    _display_exits,
    _display_risk_reward,
    _display_trail,
    _fmt_multiple,
    _parse_exit,
    _parse_limit_price,
    _parse_stop_loss,
    _parse_trailing_stop,
    _prompt_limit_price,
    _prompt_retry_save_abort,
    _prompt_stop_loss,
    _prompt_tpsl,
    _prompt_trailing_stop,
)
from frmj.cli._trade_multi import _trade_multi_account
from frmj.cli.journal import _attach_tags, _complete_tag
from frmj.domain.pricing import (
    TrailingStopLevels,
    atr_pips,
    compute_exit_levels,
    pip_size,
    pip_value_home,
)
from frmj.domain.risk import (
    CorrelatedPositionForbidden,
    MaxTradesExceeded,
    ScaleInForbidden,
)
from frmj.domain.sizing import Direction
from frmj.execution.oanda import LimitOrderResult, OandaClient, OrderFill

# ---------------------------------------------------------------------------
# trade command
# ---------------------------------------------------------------------------


def _complete_multi_opposite(ctx: typer.Context, incomplete: str) -> list[str]:
    """Return accounts in the group named by ``--multi``, for ``--opposite``.

    Single-use completer (only ``trade`` has an ``--opposite`` option), so it
    lives here rather than in ``_completion.py``. Falls back to an empty list
    when ``--multi`` hasn't resolved to a group yet, mirroring
    ``_complete_group_member``.
    """
    conn = get_db()
    try:
        members = list_group_members(conn, ctx.params.get("multi", ""))
    finally:
        conn.close()
    return [m.name for m in members if m.name.startswith(incomplete)]


def _resolve_draft_account(conn: sqlite3.Connection, plan: dict) -> str | None:
    """Return the profile name a resumed draft should be placed on.

    Drafts record both the profile name and its Oanda account ID.  The ID is
    what identifies the account: a profile can be renamed after the draft is
    saved, and a removed profile's name can be reused for a *different* Oanda
    account, which must never receive this order.  So the draft is matched by
    ID, preferring the saved name when it still belongs to that ID.

    Drafts saved before the ID was recorded fall back to the saved name, or
    to the active account (``None``) when they predate recording an account
    at all.

    Raises ``ValueError`` with a user-facing message when no profile, or
    more than one, has the saved ID.
    """
    saved_name: str | None = plan.get("account")
    oanda_id: str | None = plan.get("account_oanda_id")
    if oanda_id is None:
        return saved_name

    # Step 1: every profile pointing at the saved Oanda account.
    matches = [a for a in list_accounts(conn) if a.oanda_id == oanda_id]

    # Step 2: the saved name still refers to the same account — the usual case.
    if any(a.name == saved_name for a in matches):
        return saved_name

    # Step 3: renamed since the draft was saved — follow the ID.
    if len(matches) == 1:
        typer.echo(
            f"Note: the plan was saved for account '{saved_name}', "
            f"now named '{matches[0].name}'."
        )
        return matches[0].name

    # Step 4: removed, or ambiguous — refuse rather than guess.
    if not matches:
        raise ValueError(
            f"The saved plan is for account '{saved_name}' (Oanda ID {oanda_id}), "
            "which is no longer configured. Add it back with "
            "'frmj account add NAME', or plan a new trade."
        )
    names = ", ".join(sorted(a.name for a in matches))
    raise ValueError(
        f"The saved plan is for Oanda account {oanda_id}, which several profiles "
        f"share ({names}). Remove the duplicates or plan a new trade."
    )


def _option_error(conn: sqlite3.Connection, option: str, exc: ValueError) -> NoReturn:
    """Report an unusable *option* value and exit 1 before any order is placed.

    The prompts re-ask on bad input; an option can't, so the whole command
    stops instead.
    """
    typer.echo(f"Error: {option}: {exc}.", err=True)
    conn.close()
    raise typer.Exit(1)


@app.command()
def trade(
    instrument: str | None = typer.Argument(
        None,
        help="Oanda instrument, e.g. EUR_USD (omit with --resume)",
        autocompletion=_complete_instrument,
    ),
    direction_str: str | None = typer.Argument(
        None,
        metavar="DIRECTION",
        help="long or short (omit with --resume)",
        autocompletion=_complete_direction,
    ),
    dry_run: bool = typer.Option(
        False,
        "--dry-run",
        "-d",
        help="Show the full trade plan without placing an order.",
    ),
    resume: bool = typer.Option(
        False,
        "--resume",
        "-r",
        help="Execute the previously saved draft plan (after a failed order attempt).",
    ),
    multi: str | None = typer.Option(
        None,
        "--multi",
        "-m",
        help="Fan this trade out to every account in the named group "
        "(see 'frmj account group').",
        autocompletion=_complete_account_group,
    ),
    opposite: list[str] | None = typer.Option(
        None,
        "--opposite",
        "-o",
        help="Accounts in the --multi group that take the opposite side of this "
        "trade (short if the dialog's direction is long, long if short). "
        "Take-profit/stop-loss are mirrored automatically. Repeat for multiple "
        "accounts.",
        autocompletion=_complete_multi_opposite,
    ),
    account: str | None = typer.Option(
        None,
        "--account",
        "-a",
        help="Use this account instead of the active one (see 'frmj account list').",
        autocompletion=_complete_account_name,
    ),
    limit: bool = typer.Option(
        False,
        "--limit",
        "-l",
        help="Place a GTC limit (pending) entry order instead of a market order. "
        "Prompts for the entry as pips better than the market, @price, or a "
        "percent of the current price.",
    ),
    trail: bool = typer.Option(
        False,
        "--trail",
        "-t",
        help="Also prompt for a trailing stop-loss (in pips), which Oanda "
        "moves behind the price as the trade goes your way. Can be combined "
        "with a fixed stop-loss; whichever triggers first closes the trade.",
    ),
    tp: str | None = typer.Option(
        None,
        "--tp",
        metavar="VALUE",
        help="Take-profit, instead of prompting: pips (50), return on margin "
        "(10%), an exact price (@1.0950), or none.",
    ),
    sl: str | None = typer.Option(
        None,
        "--sl",
        metavar="VALUE",
        help="Stop-loss, instead of prompting: pips (30), return on margin "
        "(5%), an exact price (@1.0850), a daily-ATR multiple (2x), or none.",
    ),
    entry: str | None = typer.Option(
        None,
        "--entry",
        "-e",
        metavar="VALUE",
        help="Limit entry, instead of prompting; implies --limit. Pips better "
        "than the market (15), an exact price (@1.0950), or a percent of the "
        "current price (0.5%).",
    ),
    tstop: str | None = typer.Option(
        None,
        "--tstop",
        metavar="PIPS",
        help="Trailing stop in pips, instead of prompting; implies --trail.",
    ),
    yes: bool = typer.Option(
        False,
        "--yes",
        "-y",
        help="Ask nothing: place the order without confirming, and take any "
        "take-profit, stop-loss, trailing stop, note, or tags not given as an "
        "option as none (no ATR default stop). Correlation warnings are shown "
        "but don't stop the order. If placing it fails, the plan is saved for "
        "--resume and the command exits 1.",
    ),
    note: str | None = typer.Option(
        None,
        "--note",
        "-n",
        help="Entry note, instead of prompting for one after the order.",
    ),
    tags: list[str] | None = typer.Option(
        None,
        "--tag",
        help="Tag for the entry, instead of prompting. Repeat for more tags.",
        autocompletion=_complete_tag,
    ),
) -> None:
    """Plan and (optionally) execute a trade."""
    # --- Validate argument combinations --------------------------------------
    # The options that answer a planning prompt in advance, by name, for the
    # combinations that can't use them.
    given_answers = [
        name
        for name, value in (
            ("--tp", tp),
            ("--sl", sl),
            ("--entry", entry),
            ("--tstop", tstop),
        )
        if value is not None
    ]
    if resume and given_answers:
        typer.echo(
            f"Error: {', '.join(given_answers)} not used with --resume "
            "(the saved plan records its exits and entry).",
            err=True,
        )
        raise typer.Exit(1)
    # Every option that skips a prompt; none is wired into --multi yet.
    prompt_skippers = given_answers + [
        name
        for name, given in (
            ("--yes", yes),
            ("--note", note is not None),
            ("--tag", bool(tags)),
        )
        if given
    ]
    if multi is not None and prompt_skippers:
        typer.echo(
            f"Error: {', '.join(prompt_skippers)} not supported with --multi.",
            err=True,
        )
        raise typer.Exit(1)
    # --yes has no prompt to fall back on, and "none" isn't an answer for a
    # limit entry or a trailing stop that was asked for, so they must be given.
    if yes and limit and entry is None:
        typer.echo(
            "Error: --limit with --yes needs the entry: --entry VALUE.", err=True
        )
        raise typer.Exit(1)
    if yes and trail and tstop is None:
        typer.echo(
            "Error: --trail with --yes needs the distance: --tstop PIPS.", err=True
        )
        raise typer.Exit(1)
    # An entry price only makes sense for a limit order, and a trailing-stop
    # distance only with a trailing stop, so each turns its flag on.
    limit = limit or entry is not None
    trail = trail or tstop is not None

    if resume:
        if instrument is not None or direction_str is not None:
            typer.echo(
                "Error: instrument and direction are not used with --resume.", err=True
            )
            raise typer.Exit(1)
        if multi is not None:
            typer.echo("Error: --multi is not supported with --resume.", err=True)
            raise typer.Exit(1)
        if account is not None:
            typer.echo(
                "Error: --account is not used with --resume "
                "(the saved plan records its account).",
                err=True,
            )
            raise typer.Exit(1)
        if limit:
            typer.echo(
                "Error: --limit is not used with --resume "
                "(the saved plan records its order type).",
                err=True,
            )
            raise typer.Exit(1)
        if trail:
            typer.echo(
                "Error: --trail is not used with --resume "
                "(the saved plan records its trailing stop).",
                err=True,
            )
            raise typer.Exit(1)
    else:
        if instrument is None or direction_str is None:
            typer.echo("Error: instrument and direction are required.", err=True)
            raise typer.Exit(1)
        instrument = instrument.upper()
        direction_str = direction_str.lower()
        if direction_str not in ("long", "short"):
            typer.echo("DIRECTION must be 'long' or 'short'.", err=True)
            raise typer.Exit(1)
        direction = Direction.LONG if direction_str == "long" else Direction.SHORT

    # --- Multi-account dispatch: resolve the group and hand off entirely -----
    # Kept as a separate flow rather than unifying with the single-account path
    # below: risk/sizing/correlation must run independently per account (each
    # has its own NAV and open positions), which changes enough of the
    # planning logic that sharing it here would risk the single-account path's
    # behavior for a feature most trades never touch.
    if multi is not None and account is not None:
        typer.echo("Error: --account cannot be combined with --multi.", err=True)
        raise typer.Exit(1)
    if multi is not None and limit:
        typer.echo("Error: --limit is not supported with --multi.", err=True)
        raise typer.Exit(1)
    if multi is not None:
        conn = get_db()
        accounts = list_group_members(conn, multi)
        if not accounts:
            typer.echo(
                f"Error: group '{multi}' not found or has no members. "
                f"Add one with: frmj account group add {multi} ACCOUNT",
                err=True,
            )
            conn.close()
            raise typer.Exit(1)
        opposite_names = frozenset(opposite) if opposite else frozenset()
        unknown = opposite_names - {acct.name for acct in accounts}
        if unknown:
            typer.echo(
                "Error: --opposite account(s) not in group "
                f"'{multi}': {', '.join(sorted(unknown))}",
                err=True,
            )
            conn.close()
            raise typer.Exit(1)
        assert instrument is not None and direction_str is not None
        _trade_multi_account(
            conn,
            accounts,
            instrument,
            direction,
            direction_str,
            dry_run,
            opposite_names,
            trail,
        )
        return
    elif opposite:
        typer.echo("Error: --opposite requires --multi.", err=True)
        raise typer.Exit(1)

    # A resumed plan is placed on the account it was planned for, which may
    # not be the active account any more (or ever, with --account), and may
    # have been renamed since — _resolve_draft_account finds it by Oanda ID.
    plan: dict | None = None
    if resume:
        plan = load_draft_plan()
        if plan is None:
            typer.echo(
                "No saved plan found. "
                "Run 'frmj trade <INSTRUMENT> <DIRECTION>' to create one.",
                err=True,
            )
            raise typer.Exit(1)

    conn = get_db()
    if plan is not None:
        try:
            account = _resolve_draft_account(conn, plan)
        except ValueError as exc:
            typer.echo(f"Error: {exc}", err=True)
            conn.close()
            raise typer.Exit(1)
    try:
        client = get_client(conn, account)
    except RuntimeError as exc:
        typer.echo(f"Error: {exc}", err=True)
        conn.close()
        raise typer.Exit(1)
    # The profile the order goes to — drives the live-mode gate and is recorded
    # in a saved draft. None only when get_client is stubbed in tests.
    target_account = resolve_account(conn, account)

    # These are set by either the normal or resume path before the shared section.
    units_signed: int
    tp_price: Decimal | None
    sl_price: Decimal | None
    # Set only for a limit order; None means a market order.
    limit_price: Decimal | None = None
    # Set only with a trailing stop: the order distance (price units) and
    # the same distance in pips, for display and the trade plan.
    trail_distance: Decimal | None = None
    trail_pips: Decimal | None = None
    # The instrument's daily ATR in pips when it could be fetched, and the
    # ATR multiple the stop-loss was set from (None for a manual stop).
    daily_atr_pips: Decimal | None = None
    sl_atr_multiple: Decimal | None = None

    if resume:
        # --- Resume path: skip planning; confirm the draft loaded above ------
        assert plan is not None

        instrument = plan["instrument"]
        direction_str = plan["direction"]
        units_signed = plan["units_signed"]
        tp_price = Decimal(plan["tp_price"]) if plan.get("tp_price") else None
        sl_price = Decimal(plan["sl_price"]) if plan.get("sl_price") else None
        # Plans saved before --limit existed have no "limit_price": market.
        limit_price = Decimal(plan["limit_price"]) if plan.get("limit_price") else None
        # Likewise plans saved before --trail existed have no trailing stop.
        if plan.get("trail_distance"):
            trail_distance = Decimal(plan["trail_distance"])
            trail_pips = Decimal(plan["trail_pips"])
        # ...and plans saved before the ATR stop-loss have no ATR fields.
        if plan.get("atr_pips"):
            daily_atr_pips = Decimal(plan["atr_pips"])
        if plan.get("sl_atr_multiple"):
            sl_atr_multiple = Decimal(plan["sl_atr_multiple"])

        typer.echo(f"Resuming saved plan: {instrument} {direction_str.upper()}")
        typer.echo("─" * 40)
        if account is not None:
            typer.echo(f"  Account:   {account}")
        direction_label = "LONG" if units_signed > 0 else "SHORT"
        typer.echo(f"  Units:     {abs(units_signed):,} ({direction_label})")
        if limit_price is not None:
            typer.echo(f"  Limit price: {limit_price} (GTC)")
        if tp_price is not None:
            typer.echo(f"  Take-profit: {tp_price}")
        if sl_price is not None:
            atr_tag = (
                f"  [{_fmt_multiple(sl_atr_multiple)}× ATR]"
                if sl_atr_multiple is not None
                else ""
            )
            typer.echo(f"  Stop-loss:   {sl_price}{atr_tag}")
        if trail_pips is not None:
            typer.echo(f"  Trailing stop: {trail_pips:.1f} pips")
        typer.echo("")

        if not yes and not typer.confirm("Place order?", default=False):
            typer.echo("Cancelled.")
            conn.close()
            return

    else:
        # instrument/direction_str were already validated non-None above.
        assert instrument is not None and direction_str is not None
        # --- Normal path: risk + sizing + TP/SL prompts + confirmation -------
        # get_client succeeded, so the account exists and resolves; its own
        # config drives risk, sizing, and the ATR stop-loss.
        assert target_account is not None
        try:
            risk_config = get_risk_config(conn, target_account.name)
            atr_config = get_atr_config(conn, target_account.name)
        except RuntimeError as exc:
            typer.echo(f"Error: {exc}", err=True)
            conn.close()
            raise typer.Exit(1)

        # Fetch instrument spec/quote/financing rate/daily ATR and live
        # account state.
        try:
            instrument_ctx = services.fetch_instrument_context(
                client, instrument, atr_period=atr_config.period
            )
            account_ctx = services.fetch_account_context(client, instrument)
        except Exception as exc:
            typer.echo(f"Error fetching market data: {exc}", err=True)
            conn.close()
            raise typer.Exit(1)
        summary = account_ctx.summary
        spec = instrument_ctx.spec
        quote = instrument_ctx.quote
        financing_rate = instrument_ctx.financing_rate
        if instrument_ctx.daily_atr is not None:
            daily_atr_pips = atr_pips(instrument_ctx.daily_atr, spec)

        # Risk model, correlated-position check, and unit sizing.
        try:
            account_sizing = services.plan_account_sizing(
                risk_config, account_ctx, instrument_ctx, instrument, direction
            )
        except MaxTradesExceeded as exc:
            typer.echo(f"Cannot trade: {exc}", err=True)
            conn.close()
            raise typer.Exit(1)
        except ScaleInForbidden as exc:
            typer.echo(f"Cannot trade: {exc}", err=True)
            conn.close()
            raise typer.Exit(1)
        except CorrelatedPositionForbidden as exc:
            typer.echo(f"Cannot trade: {exc}", err=True)
            conn.close()
            raise typer.Exit(1)
        except Exception as exc:
            typer.echo(f"Error computing units: {exc}", err=True)
            conn.close()
            raise typer.Exit(1)
        sizing_decision = account_sizing.sizing_decision
        correlation_warnings = account_sizing.correlation_warnings
        units_calc = account_sizing.units_calc

        for warn in sizing_decision.warnings:
            typer.echo(f"Warning: {warn}", err=True)
        for warn in correlation_warnings:
            typer.echo(f"Warning: {warn}", err=True)

        # Correlated-exposure warnings must be explicitly acknowledged rather
        # than scrolling past unread — HARD_BLOCK already aborted above via
        # CorrelatedPositionForbidden, so reaching here means warning_only.
        # --yes is that acknowledgement, given in advance.
        if (
            correlation_warnings
            and not yes
            and not typer.confirm("Proceed anyway?", default=False)
        ):
            typer.echo("Order cancelled.")
            conn.close()
            raise typer.Exit(0)

        # A limit order enters at the price the user picks; TP/SL, R:R, and
        # financing below are all computed from it. Unit sizing above still
        # used today's conversion rates, which is what the order is sized at.
        if entry is not None:
            try:
                limit_price = _parse_limit_price(entry, direction, spec, quote)
            except ValueError as exc:
                _option_error(conn, "--entry", exc)
            entry_price = limit_price
        elif limit:
            typer.echo(f"Market: bid {quote.bid} / ask {quote.ask}")
            limit_price = _prompt_limit_price(direction, spec, quote)
            entry_price = limit_price
        else:
            entry_price = quote.entry_price(direction)

        # Trade plan header
        typer.echo("")
        typer.echo(f"Trade plan: {instrument} {direction_str.upper()}")
        typer.echo("─" * 40)
        if account is not None:
            typer.echo(f"  Account:         {account}")
        typer.echo(f"  Account NAV:     ${summary.nav:,.2f}")
        # Pending entry orders count toward the cap, so show them alongside.
        pending_count = len(account_ctx.pending_orders)
        pending_note = f" (+{pending_count} pending)" if pending_count else ""
        typer.echo(
            f"  Open trades:     {summary.open_trade_count} / "
            f"{risk_config.max_open_trades}{pending_note}"
        )
        if sizing_decision.size_fraction is not None:
            frac = sizing_decision.size_fraction
            typer.echo(f"  Size fraction:   {frac.numerator}/{frac.denominator}")
        typer.echo(f"  Capital at risk: ${sizing_decision.capital_to_deploy:,.2f}")
        typer.echo("")
        pv = pip_value_home(units_calc.units, spec, quote)
        pip_pct = pv / units_calc.margin_used * Decimal("100")
        typer.echo(f"  Units:   {units_calc.units:,}")
        typer.echo(f"  Margin:  ${units_calc.margin_used:,.2f}")
        typer.echo(f"  Pip:     ${pv:.2f}  ({pip_pct:.2f}% of margin)")
        if limit_price is not None:
            # Show how far the limit sits from the side it would fill against.
            reference_label = "ask" if direction is Direction.LONG else "bid"
            distance_pips = abs(quote.entry_price(direction) - limit_price) / pip_size(
                spec
            )
            typer.echo(
                f"  Entry:   {entry_price} ({direction_str} limit, GTC — "
                f"{distance_pips:.1f} pips from {reference_label})"
            )
        else:
            typer.echo(f"  Entry:   {entry_price} ({direction_str})")
        _display_daily_atr(atr_config.period, daily_atr_pips)
        typer.echo(f"  Unused:  ${units_calc.capital_unused:,.2f}")
        if financing_rate is not None:
            rate = (
                financing_rate.long_rate
                if direction is Direction.LONG
                else financing_rate.short_rate
            )
            daily_financing = _daily_financing_home(
                units=units_calc.units,
                entry_price=entry_price,
                quote_to_home=quote.quote_to_home,
                rate=rate,
            )
            typer.echo(
                f"  Financing: {_pl_str(daily_financing)}/day"
                f"  ({_color_financing_pct(rate)} ann.)"
            )
        typer.echo("")

        # TP/SL prompts (the SL defaults to the ATR multiple when the ATR is
        # known), then the trailing stop when --trail was given. An @price
        # exit is checked against this entry (the limit price with --limit).
        # Each given as an option is used as is, with no prompt; a bad
        # option value stops the command.
        price_check = ExactPriceCheck(
            entry_price=entry_price, direction=direction, spec=spec
        )
        if tp is not None:
            try:
                tp_spec = (
                    None
                    if tp.strip().lower() in _DECLINE_WORDS
                    else _parse_exit(tp, take_profit=True, price_check=price_check)
                )
            except ValueError as exc:
                _option_error(conn, "--tp", exc)
        elif yes:
            tp_spec = None
        else:
            tp_spec = _prompt_tpsl(
                "Take-profit", take_profit=True, price_check=price_check
            )
        if sl is not None:
            try:
                sl_spec, sl_atr_multiple = _parse_stop_loss(
                    sl, daily_atr_pips, price_check=price_check
                )
            except ValueError as exc:
                _option_error(conn, "--sl", exc)
        elif yes:
            # Not given means no stop: --yes never applies the ATR default.
            sl_spec, sl_atr_multiple = None, None
        else:
            sl_spec, sl_atr_multiple = _prompt_stop_loss(
                "Stop-loss  ",
                daily_atr_pips,
                atr_config.sl_multiple,
                price_check=price_check,
            )
        trail_levels: TrailingStopLevels | None = None
        if tstop is not None:
            try:
                trail_levels = _parse_trailing_stop(
                    tstop,
                    entry_price=entry_price,
                    units=units_calc.units,
                    direction=direction,
                    spec=spec,
                    quote=quote,
                    margin_used=units_calc.margin_used,
                )
            except ValueError as exc:
                _option_error(conn, "--tstop", exc)
        elif trail:
            trail_levels = _prompt_trailing_stop(
                entry_price=entry_price,
                units=units_calc.units,
                direction=direction,
                spec=spec,
                quote=quote,
                margin_used=units_calc.margin_used,
            )

        # Exit levels
        exits = compute_exit_levels(
            entry_price=entry_price,
            units=units_calc.units,
            direction=direction,
            spec=spec,
            quote=quote,
            margin_used=units_calc.margin_used,
            take_profit=tp_spec,
            stop_loss=sl_spec,
        )

        _display_exits(exits, units_calc.margin_used, sl_atr_multiple)
        if trail_levels is not None:
            _display_trail(trail_levels)
        _display_risk_reward(exits, trail_levels)
        typer.echo("")

        # Dry-run exit
        if dry_run:
            typer.echo("[DRY RUN] Plan complete. No order placed.")
            conn.close()
            return

        # Confirm, unless --yes already did.
        while not yes:
            answer = typer.prompt("Confirm order? [y/N/e=edit]").strip().lower()
            if answer in ("n", ""):
                typer.echo("Order cancelled.")
                conn.close()
                return
            if answer == "y":
                break
            if answer == "e":
                tp_spec = _prompt_tpsl(
                    "Take-profit (new)", take_profit=True, price_check=price_check
                )
                sl_spec, sl_atr_multiple = _prompt_stop_loss(
                    "Stop-loss   (new)",
                    daily_atr_pips,
                    atr_config.sl_multiple,
                    price_check=price_check,
                )
                if trail:
                    trail_levels = _prompt_trailing_stop(
                        entry_price=entry_price,
                        units=units_calc.units,
                        direction=direction,
                        spec=spec,
                        quote=quote,
                        margin_used=units_calc.margin_used,
                        label="Trailing stop (new)",
                    )
                exits = compute_exit_levels(
                    entry_price=entry_price,
                    units=units_calc.units,
                    direction=direction,
                    spec=spec,
                    quote=quote,
                    margin_used=units_calc.margin_used,
                    take_profit=tp_spec,
                    stop_loss=sl_spec,
                )
                _display_exits(exits, units_calc.margin_used, sl_atr_multiple)
                if trail_levels is not None:
                    _display_trail(trail_levels)
                _display_risk_reward(exits, trail_levels)

        units_signed = (
            units_calc.units if direction is Direction.LONG else -units_calc.units
        )
        tp_price = exits.take_profit_price
        sl_price = exits.stop_loss_price
        if trail_levels is not None:
            trail_distance = trail_levels.distance
            trail_pips = trail_levels.distance_pips

    # =========================================================================
    # Shared post-planning section: place order, attach TP/SL, sync, note
    # =========================================================================
    # Both branches above set instrument to a concrete value before reaching here.
    assert instrument is not None

    # --- Live mode gate: block live orders when mode is practice -------------
    # Checks the account the order actually goes to, so --account can't be
    # used to slip a live order past practice mode.
    if target_account is not None and not target_account.is_practice:
        if not is_live_mode(conn):
            typer.echo(
                f"Error: Account '{target_account.name}' is a live account, "
                "but live trading mode is not enabled.\n"
                "Run: frmj mode live",
                err=True,
            )
            conn.close()
            raise typer.Exit(1)

    # httpx is imported lazily to keep CLI startup fast; it's only needed here
    # to tell a timeout (order may have filled) apart from other errors.
    import httpx

    # --- Place order with retry loop -----------------------------------------
    # Exactly one of these is set once the loop exits: a market order yields
    # a fill, a limit order a LimitOrderResult (which may itself hold a fill).
    fill: OrderFill | None = None
    limit_result: LimitOrderResult | None = None
    while True:
        try:
            if limit_price is not None:
                limit_result = client.place_limit_order(
                    instrument,
                    units_signed,
                    limit_price,
                    tp_price,
                    sl_price,
                    trailing_stop_distance=trail_distance,
                )
            else:
                fill = client.place_market_order(instrument, units_signed)
            clear_draft_plan()
            break
        except httpx.TimeoutException as exc:
            typer.echo(
                f"Warning: request timed out ({exc}). "
                "The order may have been placed — check Oanda before retrying "
                "to avoid a double fill.",
                err=True,
            )
        except Exception as exc:
            typer.echo(f"Error placing order: {exc}", err=True)

        # With --yes nobody is there to choose, and retrying blindly risks a
        # double fill after a timeout, so the plan is saved instead.
        action = "s" if yes else _prompt_retry_save_abort()
        if action == "r":
            continue
        elif action == "s":
            plan_path = save_draft_plan(
                {
                    "instrument": instrument,
                    "direction": direction_str,
                    "units_signed": units_signed,
                    "tp_price": str(tp_price) if tp_price is not None else None,
                    "sl_price": str(sl_price) if sl_price is not None else None,
                    "limit_price": (
                        str(limit_price) if limit_price is not None else None
                    ),
                    # Both forms: the distance is sent, the pips are shown.
                    "trail_distance": (
                        str(trail_distance) if trail_distance is not None else None
                    ),
                    "trail_pips": str(trail_pips) if trail_pips is not None else None,
                    "atr_pips": (
                        str(daily_atr_pips) if daily_atr_pips is not None else None
                    ),
                    "sl_atr_multiple": (
                        str(sl_atr_multiple) if sl_atr_multiple is not None else None
                    ),
                    "account": (
                        target_account.name if target_account is not None else None
                    ),
                    # The ID survives a rename; see _resolve_draft_account.
                    "account_oanda_id": (
                        target_account.oanda_id if target_account is not None else None
                    ),
                }
            )
            typer.echo(f"Plan saved to {plan_path}.")
            typer.echo("Resume later with:  frmj trade --resume")
            conn.close()
            # No order was placed (as far as we know), which a script needs
            # to be able to tell from success.
            if yes:
                raise typer.Exit(1)
            return
        else:  # "a"
            typer.echo("Order aborted.")
            conn.close()
            return

    if limit_result is not None:
        journal_oanda_id = _report_limit_order(
            conn,
            client,
            limit_result,
            limit_price,
            tp_price,
            sl_price,
            trail_pips,
            atr_pips=daily_atr_pips,
            sl_atr_multiple=sl_atr_multiple,
        )
    else:
        assert fill is not None
        _report_market_fill(
            conn,
            client,
            fill,
            tp_price,
            sl_price,
            trail_distance,
            trail_pips,
            atr_pips=daily_atr_pips,
            sl_atr_multiple=sl_atr_multiple,
        )
        journal_oanda_id = fill.transaction_id

    _record_note_and_tags(
        conn, client.account_id, journal_oanda_id, note=note, tags=tags, ask=not yes
    )
    conn.close()


def _report_limit_order(
    conn: sqlite3.Connection,
    client: OandaClient,
    result: LimitOrderResult,
    limit_price: Decimal | None,
    tp_price: Decimal | None,
    sl_price: Decimal | None,
    trail_pips: Decimal | None,
    *,
    atr_pips: Decimal | None = None,
    sl_atr_multiple: Decimal | None = None,
) -> str:
    """Report a placed limit order, sync it, and save its trade plan.

    TP/SL and any trailing stop went in the order body, so there is nothing
    to attach — Oanda
    sets them when the order fills. Returns the Oanda transaction ID the
    entry's note and tags should attach to (see ``execute_post_limit``).
    """
    if result.fill is not None:
        # The market crossed the limit before the order arrived.
        typer.echo(
            f"Limit order filled immediately at {result.fill.fill_price} — "
            f"transaction #{result.fill.transaction_id}"
        )
        when = "set"
    else:
        typer.echo(f"Limit order #{result.order_id} placed at {limit_price} (GTC)")
        when = "will be set when it fills"
    if tp_price is not None:
        typer.echo(f"Take-profit {tp_price} {when}")
    if sl_price is not None:
        typer.echo(f"Stop-loss {sl_price} {when}")
    if trail_pips is not None:
        typer.echo(f"Trailing stop {trail_pips:.1f} pips {when}")

    post = services.execute_post_limit(
        conn,
        client,
        result,
        tp_price,
        sl_price,
        trail_pips,
        atr_pips=atr_pips,
        sl_atr_multiple=sl_atr_multiple,
    )
    if post.sync_error is not None:
        typer.echo(
            f"[sync] Warning: post-order sync failed — {post.sync_error}", err=True
        )
    if post.plan_deferred:
        typer.echo(
            "Trade plan kept: it will be attached when the next sync brings in the transaction.",
            err=True,
        )
    return post.journal_oanda_id


def _report_market_fill(
    conn: sqlite3.Connection,
    client: OandaClient,
    fill: OrderFill,
    tp_price: Decimal | None,
    sl_price: Decimal | None,
    trail_distance: Decimal | None,
    trail_pips: Decimal | None,
    *,
    atr_pips: Decimal | None = None,
    sl_atr_multiple: Decimal | None = None,
) -> None:
    """Report a market fill, attach TP/SL and any trailing stop, sync, and
    save the trade plan.

    *trail_distance* (price units) is what is sent to Oanda; *trail_pips* is
    the same distance for messages. *atr_pips* / *sl_atr_multiple* are only
    recorded in the trade plan.
    """
    typer.echo(
        f"Order filled at {fill.fill_price} — transaction #{fill.transaction_id}"
    )

    # --- Attach TP/SL, post-fill sync, and save the trade plan ---------------
    post_fill = services.execute_post_fill(
        conn,
        client,
        fill,
        tp_price,
        sl_price,
        trail_distance,
        trail_pips,
        atr_pips=atr_pips,
        sl_atr_multiple=sl_atr_multiple,
    )

    if post_fill.missing_trade_id:
        typer.echo(
            "Warning: Oanda did not return a trade ID — cannot attach exit "
            "orders. Set them manually in the Oanda interface.",
            err=True,
        )
    if tp_price is not None and not post_fill.missing_trade_id:
        if post_fill.tp_error is not None:
            typer.echo(
                f"Warning: failed to attach take-profit — {post_fill.tp_error}",
                err=True,
            )
        else:
            typer.echo(
                f"Take-profit set at {tp_price} — order #{post_fill.tp_transaction_id}"
            )
    if sl_price is not None and not post_fill.missing_trade_id:
        if post_fill.sl_error is not None:
            typer.echo(
                f"Warning: failed to attach stop-loss — {post_fill.sl_error}", err=True
            )
            typer.echo(
                "  Position is unprotected — set SL in Oanda immediately.",
                err=True,
            )
        else:
            typer.echo(
                f"Stop-loss set at {sl_price} — order #{post_fill.sl_transaction_id}"
            )
    if trail_pips is not None and not post_fill.missing_trade_id:
        if post_fill.trail_error is not None:
            typer.echo(
                f"Warning: failed to attach trailing stop — {post_fill.trail_error}",
                err=True,
            )
            # Only unprotected when the fixed SL didn't go on either.
            if sl_price is None or post_fill.sl_error is not None:
                typer.echo(
                    "  Position is unprotected — set a stop in Oanda immediately.",
                    err=True,
                )
        else:
            typer.echo(
                f"Trailing stop set at {trail_pips:.1f} pips — "
                f"order #{post_fill.trail_transaction_id}"
            )

    if post_fill.sync_error is not None:
        typer.echo(
            f"[sync] Warning: post-fill sync failed — {post_fill.sync_error}", err=True
        )
    if post_fill.plan_deferred:
        typer.echo(
            "Trade plan kept: it will be attached when the next sync brings in the transaction.",
            err=True,
        )


def _record_note_and_tags(
    conn: sqlite3.Connection,
    account_id: str,
    journal_oanda_id: str,
    *,
    note: str | None,
    tags: list[str] | None,
    ask: bool,
) -> None:
    """Attach an optional entry note and tags to the transaction
    *journal_oanda_id* (a fill, or a pending limit order's LIMIT_ORDER
    transaction).

    *note* / *tags* come from ``--note`` / ``--tag``; each one not given is
    prompted for when *ask* is true, and is none otherwise (``--yes``). A
    ``--tag`` value may hold several space-separated tags, as the prompt
    does.

    If that transaction isn't in the local DB yet (post-order sync failed),
    nothing is saved and the user is told how to add them later.
    """
    # Resolve the transaction's synthetic DB id once; used for note and tags.
    txn_id = queries.get_transaction_id(conn, journal_oanda_id, account_id)

    # Option first, then the prompt, then nothing.
    if note is not None:
        note_text = note.strip()
    elif ask:
        note_text = typer.prompt("Add a note (Enter to skip)", default="").strip()
    else:
        note_text = ""
    if note_text:
        if txn_id is not None:
            queries.add_note(conn, txn_id, note_text)
            typer.echo("Note saved.")
        else:
            typer.echo(
                "Note not saved: transaction not yet in local DB. "
                "Run 'frmj sync' then add the note manually.",
                err=True,
            )

    # Joined so that '--tag "a b"' splits the same way the prompt's input does.
    if tags:
        tags_raw = " ".join(tags).strip()
    elif ask:
        tags_raw = typer.prompt(
            "Tags (space-separated, Enter to skip)", default=""
        ).strip()
    else:
        tags_raw = ""
    if tags_raw and txn_id is not None:
        attached = _attach_tags(conn, txn_id, tags_raw.split())
        label = "tag" if attached == 1 else "tags"
        if attached:
            typer.echo(f"{attached} {label} saved.")
    elif tags_raw and txn_id is None:
        typer.echo(
            "Tags not saved: transaction not yet in local DB. "
            "Run 'frmj sync' then add tags with 'frmj tag'.",
            err=True,
        )
