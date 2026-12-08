"""
Exit-price pricing: convert a take-profit / stop-loss specification (in pips,
percent-return-on-margin, *or* an exact price) into concrete exit prices,
projected P/L in home currency, and return-on-margin figures at each exit.

This is the third pure-domain module. The pipeline is now:

    risk.evaluate_trade        -> capital_to_deploy   (home ccy)
    sizing.compute_units       -> units, margin_used  (units, home ccy)
    pricing.compute_exit_levels-> tp/sl prices, projected P/L, RoM warnings

Stephen specified that we should *warn* on unrealistic TP/SL rather than
reject them. Two thresholds (both tunable in one place):

    UNREALISTIC_PIP_THRESHOLD     -- 500 pips on either side
    UNREALISTIC_RETURN_THRESHOLD  -- 100% return on margin

Crossing either threshold attaches a warning to ``ExitLevels.warnings``;
the CLI surfaces them but the user is free to proceed.

Convention for TP/SL magnitudes: the user supplies *positive* values for
both TP and SL. The function knows TP is favorable and SL is adverse for
the given direction; signs in the output (P/L, return) are derived.

    take_profit = TPSLSpec(PIPS, 50)              -> 50 pips in our favor
    stop_loss   = TPSLSpec(PERCENT_RETURN, 0.05)  -> 5% loss of margin

This keeps the user-facing surface symmetric and avoids the "did I have to
negate the SL?" foot-gun.

An exact price (``TPSLSpec(PRICE, 1.0950)``) is the one form that carries
its own side, so it is checked rather than signed: ``exact_exit_offset``
rejects a TP or SL on the wrong side of entry.

The same "positive magnitude, direction supplies the sign" convention applies
to limit-order entries (``LimitEntrySpec`` / ``compute_limit_price``): a pip
or percent offset always means "this much better than the current price" —
below the ask for a long, above the bid for a short.

Trailing stops (``compute_trailing_stop``) take a positive pip distance too.
Unlike a fixed SL they trail the closing side of the book, so their
projected loss includes the spread. ``trailing_stop_distance`` and
``trailing_trigger_now`` serve ``frmj tstop``, which sets one on a trade
that is already open.

``wilder_atr`` measures daily volatility from completed candles; the trade
flow turns a multiple of it into its default stop-loss distance in pips
(``atr_pips``).
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from decimal import ROUND_HALF_UP, Decimal
from enum import Enum

from frmj.domain.sizing import Direction, InstrumentSpec, PriceQuote


# ---------------------------------------------------------------------------
# Tunable thresholds for the "unrealistic" warning
# ---------------------------------------------------------------------------

# Pip distance on either TP or SL beyond which we warn the user. 500 pips is
# huge for intraday FX (a typical day's range on EUR_USD is ~50-80 pips);
# Stephen's strategies rarely exceed 200, so 500 is a generous tripwire that
# mostly catches typos like "5000 pips" instead of "500".
UNREALISTIC_PIP_THRESHOLD: Decimal = Decimal("500")

# Return-on-margin magnitude beyond which we warn. 100% means the trade
# either doubles the margin used (TP) or loses all of it (SL). For a 50:1
# leveraged FX position this is a ~2% price move, which is plausible but
# usually indicates either an unintentionally large risk or a misconfigured
# percent input.
UNREALISTIC_RETURN_THRESHOLD: Decimal = Decimal("1.0")


# ---------------------------------------------------------------------------
# Inputs: TP/SL specification
# ---------------------------------------------------------------------------


class TPSLKind(Enum):
    """How the user expressed their target — distance in pips, fraction of
    margin returned, or the exit price itself. All are first-class; we
    convert to a price offset internally."""

    PIPS = "pips"
    PERCENT_RETURN = "percent_return"
    # The exit price itself (e.g. a chart level). Unlike the other two it is
    # not a distance, so it must already sit on the correct side of entry —
    # see exact_exit_offset.
    PRICE = "price"


@dataclass(frozen=True, slots=True)
class TPSLSpec:
    """A take-profit *or* stop-loss target.

    ``value`` is always positive. For ``PIPS`` / ``PERCENT_RETURN`` it is a
    magnitude and the function infers sign from whether it is the TP or SL
    slot and from ``Direction``; for ``PRICE`` it is the exit price. We
    validate at construction so a typo (negative pips, zero percent)
    fails immediately rather than silently picking the wrong side of
    entry.
    """

    kind: TPSLKind
    value: Decimal

    def __post_init__(self) -> None:
        if self.value <= 0:
            raise ValueError(
                f"TPSLSpec.value must be positive (a magnitude); got {self.value!r}"
            )


# ---------------------------------------------------------------------------
# Output type
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class ExitLevels:
    """
    Concrete exit prices and projected outcomes.

    Any of the price / P/L / return fields can be ``None`` if the user
    omitted that side (e.g. SL only, no TP). ``warnings`` is a tuple
    accumulating sanity-check messages — same convention as the risk
    module so the CLI handles both uniformly.
    """

    take_profit_price: Decimal | None
    stop_loss_price: Decimal | None
    projected_profit_home: Decimal | None  # at TP, positive
    projected_loss_home: Decimal | None  # at SL, negative
    return_on_margin_at_tp: Decimal | None  # fraction, e.g. Decimal("0.10")
    return_on_margin_at_sl: Decimal | None  # fraction, e.g. Decimal("-0.05")
    warnings: tuple[str, ...]


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def pip_size(spec: InstrumentSpec) -> Decimal:
    """One pip in *price* units (quote currency).

    Computed as ``10 ** pip_location``. Decimal exponentiation with a
    negative integer exponent is exact, so ``pip_size`` for
    ``pip_location=-4`` is exactly ``Decimal("0.0001")`` and for
    ``pip_location=-2`` exactly ``Decimal("0.01")``.
    """
    return Decimal(10) ** spec.pip_location


def pip_value_home(units: int, spec: InstrumentSpec, quote: PriceQuote) -> Decimal:
    """Home-currency P&L of a one-pip move on a position of *units*.

    Equivalent to the dollar gain/loss per pip tick:

        pip_value = units × pip_size × quote_to_home

    Always positive — direction (gain vs loss) depends on whether price moved
    with or against the trade, which the caller handles separately.
    """
    return Decimal(units) * pip_size(spec) * quote.quote_to_home


def _favorable_offset_in_quote(
    *,
    target: TPSLSpec,
    units: int,
    spec: InstrumentSpec,
    quote: PriceQuote,
    margin_used: Decimal,
) -> Decimal:
    """
    The magnitude of price movement (in quote currency) that achieves the
    target. Always positive. Caller flips the sign for SL or for SHORT
    direction.

    For ``PIPS`` targets this is simply ``value * pip_size``.
    For ``PERCENT_RETURN`` targets we invert the home-ccy P/L formula:

        profit_home = price_offset_quote * units * quote_to_home
        =>  price_offset_quote = profit_home / (units * quote_to_home)
                              = (margin_used * value) / (units * quote_to_home)

    ``units > 0`` is guaranteed by sizing (we'd have raised
    BelowMinimumUnits otherwise) and ``quote_to_home > 0`` by PriceQuote
    validation, so the division is always safe here.
    """
    # An exact price is not a distance; compute_exit_levels routes it to
    # exact_exit_offset instead, which needs entry and direction.
    assert target.kind is not TPSLKind.PRICE
    if target.kind is TPSLKind.PIPS:
        return target.value * pip_size(spec)
    # PERCENT_RETURN branch: solve for the price move that moves margin by
    # the requested fraction. We deliberately do this in quote-ccy first
    # (rather than home-ccy) because the entry/exit prices we ultimately
    # display are quote-ccy values.
    profit_home = margin_used * target.value
    return profit_home / (Decimal(units) * quote.quote_to_home)


def _quantize_price(price: Decimal, spec: InstrumentSpec) -> Decimal:
    """Round a price to the instrument's broker-accepted decimal precision.

    Oanda rejects TP/SL orders with a 400 if the price carries more decimal
    places than ``displayPrecision`` allows — and the raw PERCENT_RETURN
    division in ``_favorable_offset_in_quote`` routinely produces far more
    (Decimal division doesn't terminate cleanly for arbitrary margin/unit
    combinations). We quantize here, at the one place both TP and SL prices
    are finalized, so every caller (CLI display, draft-plan persistence,
    order submission) sees the same broker-legal value.
    """
    quantum = Decimal(1).scaleb(-spec.display_precision)
    return price.quantize(quantum, rounding=ROUND_HALF_UP)


def exact_exit_offset(
    *,
    price: Decimal,
    entry_price: Decimal,
    direction: Direction,
    spec: InstrumentSpec,
    take_profit: bool,
) -> Decimal:
    """The favorable-offset magnitude (quote ccy) from entry to an exact exit.

    *price* is first rounded to the instrument's display precision — the
    value Oanda will actually receive — and the offset is measured to that
    rounded price, so the projected P/L matches the order. This mirrors
    ``compute_limit_price``, which also rounds before validating.

    A take-profit must sit on the favorable side of entry (above for a long,
    below for a short) and a stop-loss on the adverse side. The return value
    is always positive, in the same convention as
    ``_favorable_offset_in_quote``, so the caller can treat all three
    ``TPSLKind`` values alike from here on.

    Raises:
        ValueError: if the rounded price is at entry or on the wrong side.
    """
    rounded = _quantize_price(price, spec)

    # +1 for LONG (favorable = up), -1 for SHORT, as in compute_exit_levels.
    favor_sign = Decimal(1) if direction is Direction.LONG else Decimal(-1)

    # How far the price lies in the trade's favor; negative when adverse.
    # A TP wants this positive, an SL wants it negative, so the SL's offset
    # is its negation.
    favorable_move = favor_sign * (rounded - entry_price)
    offset = favorable_move if take_profit else -favorable_move

    # Zero (exactly at entry) is as unusable as the wrong side: a stop at
    # entry closes the trade immediately, a target at entry is no target.
    if offset <= 0:
        label = "take-profit" if take_profit else "stop-loss"
        # A long's TP and a short's SL go above entry; the other two below.
        wants_above = take_profit == (direction is Direction.LONG)
        side = "above" if wants_above else "below"
        raise ValueError(
            f"a {direction.value} {label} must be {side} entry {entry_price}; "
            f"got {rounded}"
        )
    return offset


def _profit_home_for_offset(
    *,
    favorable_offset_quote: Decimal,
    units: int,
    quote: PriceQuote,
) -> Decimal:
    """Convert a favorable price offset (quote ccy) into home-ccy P/L.

    Always positive — the caller negates for the loss side.
    """
    return favorable_offset_quote * Decimal(units) * quote.quote_to_home


# ---------------------------------------------------------------------------
# Main entry point
# ---------------------------------------------------------------------------


def compute_exit_levels(
    *,
    entry_price: Decimal,
    units: int,
    direction: Direction,
    spec: InstrumentSpec,
    quote: PriceQuote,
    margin_used: Decimal,
    take_profit: TPSLSpec | None,
    stop_loss: TPSLSpec | None,
) -> ExitLevels:
    """
    Compute exit prices and projected P/L for the supplied TP/SL.

    Either ``take_profit`` or ``stop_loss`` can be ``None``; the
    corresponding output fields are then ``None``. A ``PRICE`` target is
    checked with ``exact_exit_offset``, so a TP/SL on the wrong side of
    entry raises ``ValueError``. If both are ``None``
    we still return a valid ExitLevels (no prices, empty warnings) — the
    CLI may want to display the trade plan before the user has chosen
    levels.

    Sign handling:

    * For LONG, favorable means UP, adverse means DOWN.
    * For SHORT, favorable means DOWN, adverse means UP.
    * TP is favorable, SL is adverse.

    All arithmetic stays in Decimal to avoid float drift. ``profit_home``
    and ``return_on_margin_*`` are computed from the exact, unrounded price
    offset; ``take_profit_price`` / ``stop_loss_price`` are quantized to
    ``spec.display_precision`` (see ``_quantize_price``) since those values
    are submitted to Oanda directly and the broker rejects prices with
    excess decimal places.
    """
    # --- input validation -------------------------------------------------
    # We trust callers from within the domain layer but still guard the
    # public boundary because pricing decisions feed directly into orders.
    if entry_price <= 0:
        raise ValueError(f"entry_price must be positive; got {entry_price!r}")
    if units <= 0:
        raise ValueError(f"units must be positive; got {units!r}")
    if margin_used <= 0:
        raise ValueError(f"margin_used must be positive; got {margin_used!r}")

    warnings: list[str] = []

    # The price-direction multiplier: +1 for LONG (favorable = up),
    # -1 for SHORT (favorable = down). Pulling this out keeps the four
    # branches below readable and avoids repeated direction checks.
    favor_sign: Decimal = Decimal(1) if direction is Direction.LONG else Decimal(-1)

    # ------------------------------------------------------------------
    # Take-profit branch
    # ------------------------------------------------------------------
    tp_price: Decimal | None = None
    profit_home: Decimal | None = None
    rom_tp: Decimal | None = None
    if take_profit is not None:
        # An exact price becomes an offset from entry here, so everything
        # below (price, P/L, warnings) treats all kinds the same way.
        if take_profit.kind is TPSLKind.PRICE:
            tp_offset_quote = exact_exit_offset(
                price=take_profit.value,
                entry_price=entry_price,
                direction=direction,
                spec=spec,
                take_profit=True,
            )
        else:
            tp_offset_quote = _favorable_offset_in_quote(
                target=take_profit,
                units=units,
                spec=spec,
                quote=quote,
                margin_used=margin_used,
            )
        tp_price = _quantize_price(entry_price + favor_sign * tp_offset_quote, spec)
        profit_home = _profit_home_for_offset(
            favorable_offset_quote=tp_offset_quote,
            units=units,
            quote=quote,
        )
        rom_tp = profit_home / margin_used

        # --- TP sanity warnings --------------------------------------
        # Pip-equivalent of the TP, regardless of how it was specified.
        tp_pips_equiv = tp_offset_quote / pip_size(spec)
        if tp_pips_equiv > UNREALISTIC_PIP_THRESHOLD:
            warnings.append(
                f"take-profit is {tp_pips_equiv:.0f} pips away "
                f"(threshold {UNREALISTIC_PIP_THRESHOLD}); "
                f"check the value"
            )
        if rom_tp > UNREALISTIC_RETURN_THRESHOLD:
            warnings.append(
                f"take-profit return on margin is "
                f"{rom_tp * 100:.1f}% (threshold "
                f"{UNREALISTIC_RETURN_THRESHOLD * 100:.0f}%); "
                f"check the value"
            )

    # ------------------------------------------------------------------
    # Stop-loss branch (mirror of TP, with sign flips)
    # ------------------------------------------------------------------
    sl_price: Decimal | None = None
    loss_home: Decimal | None = None
    rom_sl: Decimal | None = None
    if stop_loss is not None:
        # Same routing as the TP: an exact price is checked and turned into
        # a (positive) adverse offset from entry.
        if stop_loss.kind is TPSLKind.PRICE:
            sl_offset_quote = exact_exit_offset(
                price=stop_loss.value,
                entry_price=entry_price,
                direction=direction,
                spec=spec,
                take_profit=False,
            )
        else:
            sl_offset_quote = _favorable_offset_in_quote(
                target=stop_loss,
                units=units,
                spec=spec,
                quote=quote,
                margin_used=margin_used,
            )
        # SL sits on the *adverse* side of entry, so we subtract a
        # favorable offset.
        sl_price = _quantize_price(entry_price - favor_sign * sl_offset_quote, spec)
        # Loss is negative by convention so the CLI doesn't have to
        # remember to flip the sign.
        loss_home = -_profit_home_for_offset(
            favorable_offset_quote=sl_offset_quote,
            units=units,
            quote=quote,
        )
        rom_sl = loss_home / margin_used

        # --- SL sanity warnings --------------------------------------
        sl_pips_equiv = sl_offset_quote / pip_size(spec)
        if sl_pips_equiv > UNREALISTIC_PIP_THRESHOLD:
            warnings.append(
                f"stop-loss is {sl_pips_equiv:.0f} pips away "
                f"(threshold {UNREALISTIC_PIP_THRESHOLD}); "
                f"check the value"
            )
        # rom_sl is negative; compare its magnitude.
        if -rom_sl > UNREALISTIC_RETURN_THRESHOLD:
            warnings.append(
                f"stop-loss return on margin is "
                f"{rom_sl * 100:.1f}% (threshold "
                f"-{UNREALISTIC_RETURN_THRESHOLD * 100:.0f}%); "
                f"check the value"
            )

    return ExitLevels(
        take_profit_price=tp_price,
        stop_loss_price=sl_price,
        projected_profit_home=profit_home,
        projected_loss_home=loss_home,
        return_on_margin_at_tp=rom_tp,
        return_on_margin_at_sl=rom_sl,
        warnings=tuple(warnings),
    )


# ---------------------------------------------------------------------------
# Limit-order entry price
# ---------------------------------------------------------------------------


class LimitEntryKind(Enum):
    """How the user expressed a limit order's entry price."""

    # Distance in pips from the current ask (long) or bid (short).
    PIPS = "pips"
    # Fraction of the current ask (long) or bid (short), e.g. 0.005 = 0.5%.
    # Deliberately a percent of *price*, not of margin as for TP/SL.
    PERCENT_OF_PRICE = "percent_of_price"
    # The limit price itself.
    PRICE = "price"


@dataclass(frozen=True, slots=True)
class LimitEntrySpec:
    """A limit order's entry, as an offset from the market or an absolute price.

    ``value`` is always positive. For ``PIPS`` and ``PERCENT_OF_PRICE`` it is
    a magnitude and ``compute_limit_price`` supplies the sign from the
    trade's direction; for ``PRICE`` it is the price itself.
    """

    kind: LimitEntryKind
    value: Decimal

    def __post_init__(self) -> None:
        if self.value <= 0:
            raise ValueError(
                f"LimitEntrySpec.value must be positive; got {self.value!r}"
            )


def compute_limit_price(
    *,
    entry: LimitEntrySpec,
    direction: Direction,
    spec: InstrumentSpec,
    quote: PriceQuote,
) -> Decimal:
    """Turn a ``LimitEntrySpec`` into a broker-legal limit price.

    Offsets are measured from the side of the book the order would fill
    against — the ask for a long, the bid for a short (``quote.entry_price``)
    — and always move the price in the trader's favour: below the ask for a
    long, above the bid for a short. The result is rounded to
    ``spec.display_precision``, as Oanda requires.

    Raises:
        ValueError: if the (rounded) price would fill immediately — at or
            above the ask for a long, at or below the bid for a short — or is
            not positive. A limit that fills at once is really a market
            order, and the user should place it as one deliberately.
    """
    reference = quote.entry_price(direction)
    # -1 moves a long's limit below the ask; +1 moves a short's above the bid.
    better_sign = Decimal(-1) if direction is Direction.LONG else Decimal(1)

    # Convert the user's input into a raw (unrounded) price.
    if entry.kind is LimitEntryKind.PIPS:
        raw = reference + better_sign * entry.value * pip_size(spec)
    elif entry.kind is LimitEntryKind.PERCENT_OF_PRICE:
        raw = reference * (Decimal(1) + better_sign * entry.value)
    elif entry.kind is LimitEntryKind.PRICE:
        raw = entry.value
    else:  # pragma: no cover - defensive against future enum additions
        raise AssertionError(f"unknown limit entry kind: {entry.kind!r}")

    # Round first, then validate: rounding a tiny offset can land the price
    # back on the ask/bid, and the order must be judged on what is sent.
    price = _quantize_price(raw, spec)
    if price <= 0:
        raise ValueError(f"limit price must be positive; got {price}")

    # Reject a limit on the wrong side of the book: it would fill at once.
    if direction is Direction.LONG and price >= quote.ask:
        raise ValueError(
            f"long limit {price} is at or above the ask {quote.ask} and would "
            "fill immediately; place a market order instead"
        )
    if direction is Direction.SHORT and price <= quote.bid:
        raise ValueError(
            f"short limit {price} is at or below the bid {quote.bid} and would "
            "fill immediately; place a market order instead"
        )
    return price


# ---------------------------------------------------------------------------
# Trailing stop-loss
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class TrailingStopLevels:
    """A trailing stop's order distance and its projected outcome at fill.

    ``distance`` is what Oanda's ``TRAILING_STOP_LOSS`` order takes: a price
    distance (quote currency), rounded to the instrument's precision.
    ``initial_trigger_price`` is where Oanda first places the stop, and
    ``projected_loss_home`` / ``return_on_margin`` are the outcome if it
    triggers there. Both loss fields are negative, like
    ``ExitLevels.projected_loss_home``.
    """

    distance: Decimal
    distance_pips: Decimal
    initial_trigger_price: Decimal
    projected_loss_home: Decimal
    return_on_margin: Decimal
    warnings: tuple[str, ...]


def trailing_stop_distance(pips: Decimal, spec: InstrumentSpec) -> Decimal:
    """Convert a trailing stop's pips to Oanda's order distance, validated.

    The distance is in price units (quote currency), rounded to the
    instrument's display precision — the form ``TRAILING_STOP_LOSS`` orders
    take.

    Raises:
        ValueError: if *pips* is not positive, rounds to zero, or the rounded
            distance is outside the instrument's trailing-stop bounds (when
            known). Messages give pips because that is what the user typed.
    """
    # Reject non-positive input before converting it.
    if pips <= 0:
        raise ValueError(f"trailing stop must be a positive pip distance; got {pips}")
    distance = _quantize_price(pips * pip_size(spec), spec)
    if distance <= 0:
        raise ValueError(f"{pips} pips rounds to a zero distance on {spec.name}")

    # Oanda rejects distances outside these bounds; catch it before sending.
    min_d = spec.min_trailing_stop_distance
    max_d = spec.max_trailing_stop_distance
    if min_d is not None and distance < min_d:
        raise ValueError(
            f"trailing stop must be at least {min_d / pip_size(spec):.1f} pips "
            f"on {spec.name}"
        )
    if max_d is not None and distance > max_d:
        raise ValueError(
            f"trailing stop must be at most {max_d / pip_size(spec):.1f} pips "
            f"on {spec.name}"
        )
    return distance


def trailing_trigger_now(
    distance: Decimal, direction: Direction, quote: PriceQuote, spec: InstrumentSpec
) -> Decimal:
    """Where a trailing stop set right now would first trigger.

    Oanda places the stop *distance* behind the closing side of the book —
    below the bid for a long, above the ask for a short — whatever the
    trade's entry price. Used for a trail added to an already-open trade,
    where (unlike ``compute_trailing_stop``) the entry is in the past.
    """
    if direction is Direction.LONG:
        return _quantize_price(quote.bid - distance, spec)
    return _quantize_price(quote.ask + distance, spec)


def compute_trailing_stop(
    *,
    pips: Decimal,
    entry_price: Decimal,
    units: int,
    direction: Direction,
    spec: InstrumentSpec,
    quote: PriceQuote,
    margin_used: Decimal,
) -> TrailingStopLevels:
    """Compute a trailing stop's distance and its initial trigger and loss.

    Oanda trails the stop behind the price a position would *close* at — the
    bid for a long, the ask for a short — not behind the entry price. So at
    fill the stop starts ``distance`` away from the closing side, which is
    one spread further from entry than a fixed stop-loss of the same pips::

        long:   trigger = entry - (spread + distance)
        short:  trigger = entry + (spread + distance)

    The spread is today's (``quote.ask - quote.bid``); for a limit order it
    is assumed unchanged when the order fills. The projected loss therefore
    includes the spread — it is the real loss if the stop triggers at once.

    Raises:
        ValueError: if *pips* is not positive, or the rounded distance is
            outside the instrument's trailing-stop bounds (when known).
    """
    # --- validate and convert the user's pips to an order distance --------
    distance = trailing_stop_distance(pips, spec)

    # --- initial trigger: distance behind the closing side of the book -----
    # favor_sign is +1 for a long (stop below), -1 for a short (stop above).
    favor_sign = Decimal(1) if direction is Direction.LONG else Decimal(-1)
    adverse_offset = (quote.ask - quote.bid) + distance
    trigger = _quantize_price(entry_price - favor_sign * adverse_offset, spec)

    # --- projected loss at the initial trigger ----------------------------
    loss_home = -_profit_home_for_offset(
        favorable_offset_quote=adverse_offset, units=units, quote=quote
    )
    rom = loss_home / margin_used

    # --- sanity warnings, same thresholds as a fixed stop-loss ------------
    warnings: list[str] = []
    distance_pips = distance / pip_size(spec)
    if distance_pips > UNREALISTIC_PIP_THRESHOLD:
        warnings.append(
            f"trailing stop is {distance_pips:.0f} pips "
            f"(threshold {UNREALISTIC_PIP_THRESHOLD}); check the value"
        )
    if -rom > UNREALISTIC_RETURN_THRESHOLD:
        warnings.append(
            f"trailing stop return on margin is {rom * 100:.1f}% (threshold "
            f"-{UNREALISTIC_RETURN_THRESHOLD * 100:.0f}%); check the value"
        )

    return TrailingStopLevels(
        distance=distance,
        distance_pips=distance_pips,
        initial_trigger_price=trigger,
        projected_loss_home=loss_home,
        return_on_margin=rom,
        warnings=tuple(warnings),
    )


def planned_loss_home(
    exits: ExitLevels, trail: TrailingStopLevels | None
) -> Decimal | None:
    """The loss the trade plan risks: from the tighter of SL and trail.

    Oanda closes the trade on whichever stop triggers first, so the planned
    risk is the smaller loss (the one nearer zero, since losses are
    negative). ``None`` when the plan has no stop of either kind.
    """
    losses = [
        loss
        for loss in (
            exits.projected_loss_home,
            trail.projected_loss_home if trail is not None else None,
        )
        if loss is not None
    ]
    return max(losses) if losses else None


# ---------------------------------------------------------------------------
# Daily ATR (volatility-based stop distance)
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class Candle:
    """One completed OHLC bar's range and close, in price units.

    Only what true range needs: the open plays no part in it.
    """

    high: Decimal
    low: Decimal
    close: Decimal


def wilder_atr(candles: Sequence[Candle], period: int) -> Decimal:
    """Wilder's Average True Range over *candles*, oldest first.

    True range is ``max(H-L, |H-prevC|, |L-prevC|)``, so the first candle
    only supplies a previous close. The ATR is seeded with the plain mean
    of the first *period* TRs, then smoothed bar by bar as
    ``atr = (atr * (period-1) + tr) / period`` — the same recursion
    TradingView and MT4 use, so the result agrees with charts once enough
    history has been fed in for the seed's influence to decay.

    Raises:
        ValueError: if *period* is below 1 or there are fewer than
            ``period + 1`` candles (the seed needs *period* TRs that each
            have a previous close).
    """
    if period < 1:
        raise ValueError(f"ATR period must be at least 1; got {period}")
    if len(candles) < period + 1:
        raise ValueError(
            f"ATR({period}) needs at least {period + 1} candles; got {len(candles)}"
        )

    # True range of every bar after the first, each against its prior close.
    true_ranges = [
        max(
            cur.high - cur.low,
            abs(cur.high - prev.close),
            abs(cur.low - prev.close),
        )
        for prev, cur in zip(candles, candles[1:])
    ]

    # Seed with the simple mean of the first `period` TRs, then smooth.
    atr = sum(true_ranges[:period], Decimal(0)) / period
    for tr in true_ranges[period:]:
        atr = (atr * (period - 1) + tr) / period
    return atr


def atr_pips(atr: Decimal, spec: InstrumentSpec) -> Decimal:
    """Express an ATR (price units) in pips for *spec*, to 0.1 pip.

    Rounding here keeps the ATR the plan shows, the one the default stop
    is derived from, and the one recorded in ``trade_plans`` identical.
    """
    return (atr / pip_size(spec)).quantize(Decimal("0.1"), rounding=ROUND_HALF_UP)
