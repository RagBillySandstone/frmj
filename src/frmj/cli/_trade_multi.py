"""Multi-account trade flow (``frmj trade ... --multi GROUP``).

Split out of ``trade.py`` because it mirrors, but does not share code with,
the single-account flow: risk, sizing, and correlation must run
independently per account (each has its own NAV and open positions), while
the instrument, TP/SL choice, and final confirmation are shared. Direction
is shared too, except for accounts named with ``--opposite``, which take the
other side of the same trade with mirrored TP/SL — see ``_AccountPlan``.
A ``--trail`` trailing stop is shared the same way: one pip distance,
applied to every account (a distance needs no mirroring). So is the
daily-ATR default stop-loss: one ATR, from the shared instrument context.
"""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass
from decimal import Decimal

import typer

from frmj import queries, services
from frmj.accounts import AccountRecord, is_live_mode
from frmj.app import (
    AtrConfig,
    get_atr_config,
    get_client_for_account,
    get_risk_config,
)
from frmj.cli._display import _daily_financing_home, _pl_str
from frmj.cli._trade_helpers import (
    ExactPriceCheck,
    _display_daily_atr,
    _display_exits,
    _display_trail,
    _prompt_stop_loss,
    _prompt_tpsl,
    _prompt_trailing_stop,
)
from frmj.cli.journal import _attach_tags
from frmj.domain.pricing import (
    ExitLevels,
    TrailingStopLevels,
    atr_pips,
    compute_exit_levels,
    compute_trailing_stop,
    pip_value_home,
)
from frmj.domain.risk import (
    CorrelatedPositionForbidden,
    MaxTradesExceeded,
    RiskConfig,
    ScaleInForbidden,
    SizingDecision,
)
from frmj.domain.sizing import Direction, UnitsCalc
from frmj.execution.oanda import OandaClient, OrderFill


def _prompt_retry_or_skip() -> str:
    """Prompt after a failed order attempt on one account in a multi-account trade.

    Returns 'r' (retry this account) or 's' (skip this account and continue
    with the rest of the group). Unlike the single-account
    ``_prompt_retry_save_abort``, there is no "abort" option here — other
    accounts in the group may already have filled, so the only choices are to
    keep trying this one account or move on to the next.
    """
    while True:
        raw = typer.prompt("[R]etry / [S]kip this account").strip().lower()
        if raw in ("r", "s"):
            return raw
        typer.echo("  Enter R or S.")


@dataclass(slots=True)
class _AccountPlan:
    """Per-account risk/sizing result within a multi-account trade.

    ``direction`` is the account's own effective direction — the dialog's
    direction for most accounts, or its opposite for accounts named in
    ``--opposite``. Kept per-plan (rather than reading the shared dialog
    direction) so every downstream step — entry price, sizing, correlation,
    TP/SL, and order placement — naturally does the right thing for a mixed
    long/short group.
    """

    account: AccountRecord
    client: OandaClient
    direction: Direction
    sizing_decision: SizingDecision
    units_calc: UnitsCalc


def _trade_multi_account(
    conn: sqlite3.Connection,
    accounts: list[AccountRecord],
    instrument: str,
    direction: Direction,
    direction_str: str,
    dry_run: bool,
    opposite: frozenset[str] = frozenset(),
    trail: bool = False,
) -> None:
    """Plan and execute the same trade across every account in *accounts*.

    Mirrors the single-account flow in ``trade()`` — risk model, sizing,
    TP/SL prompt, confirm, execute, attach TP/SL, sync, note/tags — but risk,
    sizing, and correlation are evaluated independently per account (each has
    its own config, NAV, margin, and open positions), while the instrument, TP/SL
    choice, and final confirmation are shared, since it's the same intended
    trade replicated across accounts.

    Accounts named in *opposite* (a subset of ``accounts``, validated by the
    caller) take the other side of the trade: short when *direction* is
    long, long when short. Because ``compute_exit_levels`` already derives
    favorable/adverse price movement from direction, applying the same TP/SL
    spec with the flipped direction mirrors the exit prices automatically —
    no separate mirroring math is needed.

    With *trail*, one trailing-stop distance (in pips) is prompted for and
    attached on every account after its fill.
    """
    # --- Each account's own config, up front -----------------------------------
    risk_configs: dict[str, RiskConfig] = {}
    atr_configs: dict[str, AtrConfig] = {}
    for acct in accounts:
        try:
            risk_configs[acct.name] = get_risk_config(conn, acct.name)
            atr_configs[acct.name] = get_atr_config(conn, acct.name)
        except RuntimeError as exc:
            typer.echo(f"Error [{acct.name}]: {exc}", err=True)
            conn.close()
            raise typer.Exit(1)

    # The group shares one daily-ATR fetch and one TP/SL prompt, so every
    # account must agree on the ATR settings; refuse rather than silently
    # applying one account's settings to the others.
    atr_config = atr_configs[accounts[0].name]
    if any(cfg != atr_config for cfg in atr_configs.values()):
        typer.echo(
            "Error: accounts in the group have different ATR settings, but "
            "--multi uses one daily ATR and default stop-loss for all of them:",
            err=True,
        )
        width = max(len(acct.name) for acct in accounts)
        for acct in accounts:
            cfg = atr_configs[acct.name]
            typer.echo(
                f"  {acct.name:<{width}}  atr_period={cfg.period}"
                f"  sl_atr_multiple={cfg.sl_multiple}",
                err=True,
            )
        typer.echo(
            "Align them with: frmj config set KEY VALUE --account NAME", err=True
        )
        conn.close()
        raise typer.Exit(1)

    # --- Build one client per account, up front -------------------------------
    clients: dict[str, OandaClient] = {}
    for acct in accounts:
        try:
            clients[acct.name] = get_client_for_account(acct)
        except RuntimeError as exc:
            typer.echo(f"Error [{acct.name}]: {exc}", err=True)
            conn.close()
            raise typer.Exit(1)

    # --- Shared market snapshot -------------------------------------------------
    # Fetched once, from the first account's client. Used only for the plan
    # display and to translate TP/SL into absolute prices — the actual fill
    # price for each account is whatever Oanda returns when that account's
    # own order is placed.
    primary_client = clients[accounts[0].name]
    try:
        instrument_ctx = services.fetch_instrument_context(
            primary_client, instrument, atr_period=atr_config.period
        )
    except Exception as exc:
        typer.echo(f"Error fetching market data: {exc}", err=True)
        conn.close()
        raise typer.Exit(1)
    spec = instrument_ctx.spec
    quote = instrument_ctx.quote
    financing_rate = instrument_ctx.financing_rate
    entry_price = quote.entry_price(direction)
    # One ATR (in pips) for the whole group: it depends only on the instrument.
    daily_atr_pips = (
        atr_pips(instrument_ctx.daily_atr, spec)
        if instrument_ctx.daily_atr is not None
        else None
    )

    # --- Per-account risk model, sizing, and correlation check ----------------
    plans: list[_AccountPlan] = []
    any_correlation_warnings = False
    for acct in accounts:
        client = clients[acct.name]
        acct_direction = direction.opposite if acct.name in opposite else direction
        try:
            account_ctx = services.fetch_account_context(client, instrument)
        except Exception as exc:
            typer.echo(f"Error fetching account data [{acct.name}]: {exc}", err=True)
            conn.close()
            raise typer.Exit(1)

        try:
            account_sizing = services.plan_account_sizing(
                risk_configs[acct.name],
                account_ctx,
                instrument_ctx,
                instrument,
                acct_direction,
            )
        except (MaxTradesExceeded, ScaleInForbidden) as exc:
            typer.echo(f"Cannot trade on '{acct.name}': {exc}", err=True)
            conn.close()
            raise typer.Exit(1)
        except CorrelatedPositionForbidden as exc:
            typer.echo(f"Cannot trade on '{acct.name}': {exc}", err=True)
            conn.close()
            raise typer.Exit(1)
        except Exception as exc:
            typer.echo(f"Error computing units [{acct.name}]: {exc}", err=True)
            conn.close()
            raise typer.Exit(1)
        sizing_decision = account_sizing.sizing_decision
        correlation_warnings = account_sizing.correlation_warnings

        for warn in sizing_decision.warnings:
            typer.echo(f"Warning [{acct.name}]: {warn}", err=True)
        for warn in correlation_warnings:
            typer.echo(f"Warning [{acct.name}]: {warn}", err=True)
        if correlation_warnings:
            any_correlation_warnings = True

        plans.append(
            _AccountPlan(
                account=acct,
                client=client,
                direction=acct_direction,
                sizing_decision=sizing_decision,
                units_calc=account_sizing.units_calc,
            )
        )

    # Correlated-exposure warnings must be explicitly acknowledged rather than
    # scrolling past unread — one combined prompt covers the whole group,
    # mirroring the single-account behavior for the same underlying check.
    if any_correlation_warnings and not typer.confirm("Proceed anyway?", default=False):
        typer.echo("Order cancelled.")
        conn.close()
        raise typer.Exit(0)

    # --- Trade plan table -------------------------------------------------------
    typer.echo("")
    typer.echo(
        f"Trade plan: {instrument} {direction_str.upper()}  ({len(plans)} accounts)"
    )
    typer.echo("─" * 60)
    typer.echo(f"  Entry:   {entry_price} ({direction_str})")
    _display_daily_atr(atr_config.period, daily_atr_pips)
    if opposite:
        typer.echo(f"  Opposite ({len(opposite)} accounts): {direction.opposite.value}")
    typer.echo("")
    # Each account's own direction picks its own entry price (bid for a
    # short, ask for a long) and financing rate — both flip for the
    # --opposite accounts, not just the display label.
    for plan in plans:
        acct_type = "practice" if plan.account.is_practice else "live"
        plan_entry_price = quote.entry_price(plan.direction)
        pv = pip_value_home(plan.units_calc.units, spec, quote)
        line = (
            f"  {plan.account.name}  [{acct_type}]  {plan.direction.value.upper():<5}  "
            f"Entry {plan_entry_price}  "
            f"Capital at risk ${plan.sizing_decision.capital_to_deploy:,.2f}  "
            f"Units {plan.units_calc.units:,}  "
            f"Margin ${plan.units_calc.margin_used:,.2f}  "
            f"Pip ${pv:.2f}"
        )
        if financing_rate is not None:
            plan_ann_rate = (
                financing_rate.long_rate
                if plan.direction is Direction.LONG
                else financing_rate.short_rate
            )
            daily_financing = _daily_financing_home(
                units=plan.units_calc.units,
                entry_price=plan_entry_price,
                quote_to_home=quote.quote_to_home,
                rate=plan_ann_rate,
            )
            line += f"  Financing {_pl_str(daily_financing)}/day"
        typer.echo(line)
    typer.echo("")

    # --- TP/SL prompt (once) and per-account exit levels -----------------------
    # A %RoM target translates to a different absolute price per account
    # (each has its own margin_used from independent sizing) — that's
    # expected: it holds the risk/reward ratio constant per account rather
    # than the raw price. A pip target is identical across same-direction
    # accounts since entry_price is shared, but for --opposite accounts
    # compute_exit_levels flips favorable/adverse for the flipped direction,
    # so the same tp_spec/sl_spec naturally produces mirrored exit prices.
    # The ATR stop is a pip distance, so it mirrors the same way.
    #
    # An exact @price is not a distance and can't be mirrored: a long's
    # TP price would be a short's SL. So it is only accepted when every
    # account takes the dialog's direction, and is checked against that
    # direction's shared entry.
    price_check: ExactPriceCheck | None = None
    if all(plan.direction is direction for plan in plans):
        price_check = ExactPriceCheck(
            entry_price=entry_price, direction=direction, spec=spec
        )
    tp_spec = _prompt_tpsl("Take-profit", take_profit=True, price_check=price_check)
    sl_spec, sl_atr_multiple = _prompt_stop_loss(
        "Stop-loss  ",
        daily_atr_pips,
        atr_config.sl_multiple,
        price_check=price_check,
    )

    def _prompt_trail_pips(label: str = "Trailing stop") -> Decimal | None:
        """Prompt once for the shared trail; return its pips, or None.

        Validated against the first account's plan. The distance limits
        depend only on the instrument, so a distance valid for one account
        is valid for all; each account's own trigger and loss are computed
        in ``_compute_all_trails``.
        """
        first = plans[0]
        levels = _prompt_trailing_stop(
            entry_price=quote.entry_price(first.direction),
            units=first.units_calc.units,
            direction=first.direction,
            spec=spec,
            quote=quote,
            margin_used=first.units_calc.margin_used,
            label=label,
        )
        return levels.distance_pips if levels is not None else None

    trail_pips = _prompt_trail_pips() if trail else None

    def _compute_all_trails() -> list[TrailingStopLevels | None]:
        if trail_pips is None:
            return [None] * len(plans)
        return [
            compute_trailing_stop(
                pips=trail_pips,
                entry_price=quote.entry_price(plan.direction),
                units=plan.units_calc.units,
                direction=plan.direction,
                spec=spec,
                quote=quote,
                margin_used=plan.units_calc.margin_used,
            )
            for plan in plans
        ]

    def _display_all(
        exits_list: list[ExitLevels], trails: list[TrailingStopLevels | None]
    ) -> None:
        for plan, exits, trail_levels in zip(plans, exits_list, trails):
            typer.echo(f"{plan.account.name}:")
            _display_exits(exits, plan.units_calc.margin_used, sl_atr_multiple)
            if trail_levels is not None:
                _display_trail(trail_levels)
        typer.echo("")

    def _compute_all_exits() -> list[ExitLevels]:
        return [
            compute_exit_levels(
                entry_price=quote.entry_price(plan.direction),
                units=plan.units_calc.units,
                direction=plan.direction,
                spec=spec,
                quote=quote,
                margin_used=plan.units_calc.margin_used,
                take_profit=tp_spec,
                stop_loss=sl_spec,
            )
            for plan in plans
        ]

    exits_list = _compute_all_exits()
    trails = _compute_all_trails()
    _display_all(exits_list, trails)

    if dry_run:
        typer.echo("[DRY RUN] Plan complete. No orders placed.")
        conn.close()
        return

    # --- Confirm ------------------------------------------------------------
    while True:
        answer = (
            typer.prompt(f"Confirm order on {len(plans)} accounts? [y/N/e=edit]")
            .strip()
            .lower()
        )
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
                trail_pips = _prompt_trail_pips("Trailing stop (new)")
            exits_list = _compute_all_exits()
            trails = _compute_all_trails()
            _display_all(exits_list, trails)

    # --- Live mode gate: check every target account before placing anything ---
    blocked = [
        plan.account.name
        for plan in plans
        if not plan.account.is_practice and not is_live_mode(conn)
    ]
    if blocked:
        typer.echo(
            "Error: the following accounts are live accounts, but live trading "
            f"mode is not enabled: {', '.join(blocked)}\n"
            "Run: frmj mode live",
            err=True,
        )
        conn.close()
        raise typer.Exit(1)

    # httpx is imported lazily to keep CLI startup fast; it's only needed here
    # to tell a timeout (order may have filled) apart from other errors.
    import httpx

    # --- Place orders, one account at a time ------------------------------------
    # A failure on one account does not roll back accounts that already
    # filled — nothing to roll back, Oanda is the system of record for each
    # account independently. Each failure is reported and the operator
    # chooses retry-this-account or skip-this-account; the rest of the group
    # proceeds regardless.
    results: list[tuple[_AccountPlan, OrderFill | None]] = []
    for plan, exits, trail_levels in zip(plans, exits_list, trails):
        units_signed = (
            plan.units_calc.units
            if plan.direction is Direction.LONG
            else -plan.units_calc.units
        )
        fill: OrderFill | None = None
        while True:
            try:
                fill = plan.client.place_market_order(instrument, units_signed)
                break
            except httpx.TimeoutException as exc:
                typer.echo(
                    f"Warning [{plan.account.name}]: request timed out ({exc}). "
                    "The order may have been placed — check Oanda before retrying "
                    "to avoid a double fill.",
                    err=True,
                )
            except Exception as exc:
                typer.echo(
                    f"Error placing order [{plan.account.name}]: {exc}", err=True
                )

            if _prompt_retry_or_skip() == "r":
                continue
            typer.echo(f"Skipped '{plan.account.name}'.")
            fill = None
            break

        if fill is None:
            results.append((plan, None))
            continue

        typer.echo(
            f"[{plan.account.name}] Order filled at {fill.fill_price} "
            f"— transaction #{fill.transaction_id}"
        )

        post_fill = services.execute_post_fill(
            conn,
            plan.client,
            fill,
            exits.take_profit_price,
            exits.stop_loss_price,
            trail_levels.distance if trail_levels is not None else None,
            trail_pips,
            atr_pips=daily_atr_pips,
            sl_atr_multiple=sl_atr_multiple,
        )

        if post_fill.missing_trade_id:
            typer.echo(
                f"Warning [{plan.account.name}]: Oanda did not return a trade ID "
                "— cannot attach exit orders. Set them manually in the Oanda "
                "interface.",
                err=True,
            )
        if exits.take_profit_price is not None and not post_fill.missing_trade_id:
            if post_fill.tp_error is not None:
                typer.echo(
                    f"Warning [{plan.account.name}]: failed to attach "
                    f"take-profit — {post_fill.tp_error}",
                    err=True,
                )
            else:
                typer.echo(
                    f"[{plan.account.name}] Take-profit set at "
                    f"{exits.take_profit_price} — order #{post_fill.tp_transaction_id}"
                )
        if exits.stop_loss_price is not None and not post_fill.missing_trade_id:
            if post_fill.sl_error is not None:
                typer.echo(
                    f"Warning [{plan.account.name}]: failed to attach "
                    f"stop-loss — {post_fill.sl_error}",
                    err=True,
                )
                typer.echo(
                    f"  [{plan.account.name}] Position is unprotected "
                    "— set SL in Oanda immediately.",
                    err=True,
                )
            else:
                typer.echo(
                    f"[{plan.account.name}] Stop-loss set at "
                    f"{exits.stop_loss_price} — order #{post_fill.sl_transaction_id}"
                )
        if trail_pips is not None and not post_fill.missing_trade_id:
            if post_fill.trail_error is not None:
                typer.echo(
                    f"Warning [{plan.account.name}]: failed to attach "
                    f"trailing stop — {post_fill.trail_error}",
                    err=True,
                )
                # Only unprotected when the fixed SL didn't go on either.
                if exits.stop_loss_price is None or post_fill.sl_error is not None:
                    typer.echo(
                        f"  [{plan.account.name}] Position is unprotected "
                        "— set a stop in Oanda immediately.",
                        err=True,
                    )
            else:
                typer.echo(
                    f"[{plan.account.name}] Trailing stop set at {trail_pips:.1f} "
                    f"pips — order #{post_fill.trail_transaction_id}"
                )

        if post_fill.sync_error is not None:
            typer.echo(
                f"[sync] Warning [{plan.account.name}]: post-fill sync failed — "
                f"{post_fill.sync_error}",
                err=True,
            )
        if post_fill.plan_deferred:
            typer.echo(
                f"[{plan.account.name}] Trade plan kept: it will be attached when "
                "the next sync brings in the transaction.",
                err=True,
            )
        results.append((plan, fill))

    # --- Summary -----------------------------------------------------------
    filled = [(plan, fill) for plan, fill in results if fill is not None]
    skipped = [plan for plan, fill in results if fill is None]
    typer.echo("")
    typer.echo(f"Order placed on {len(filled)}/{len(plans)} accounts.")
    if skipped:
        typer.echo(f"  Skipped: {', '.join(p.account.name for p in skipped)}", err=True)

    # --- Optional entry note and tags, applied to every filled account --------
    # Asked once rather than per account — it's the same trade rationale.
    note_text = typer.prompt("Add a note (Enter to skip)", default="").strip()
    tags_raw = typer.prompt("Tags (space-separated, Enter to skip)", default="").strip()
    for plan, fill in filled:
        assert fill is not None
        txn_id = queries.get_transaction_id(
            conn, fill.transaction_id, plan.client.account_id
        )
        if txn_id is None:
            if note_text or tags_raw:
                typer.echo(
                    f"[{plan.account.name}] Note/tags not saved: fill transaction "
                    "not yet in local DB. Run 'frmj sync' then add them manually.",
                    err=True,
                )
            continue
        if note_text:
            queries.add_note(conn, txn_id, note_text)
        if tags_raw:
            _attach_tags(conn, txn_id, tags_raw.split())
    if note_text or tags_raw:
        typer.echo("Note/tags saved.")

    conn.close()
