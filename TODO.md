# FRoMaJ — TODO

Items are grouped by priority. Within each group, order reflects logical build sequence.

---

## P2 — UX and extensibility

### 4. `frmj note --edit` — amend an existing note

Currently `frmj note` only appends. For cases where a note has a typo or needs updating, add an `--edit` flag that opens the most recent note on the given transaction in `$EDITOR` (or prompts inline if the env var is unset).

### 11. CSV-imported closing fills have no open-time link

Unlike the REST API's ORDER_FILL transactions, the Oanda Hub CSV export never states which trade a closing fill closed (no `tradesClosed`/`tradeReduced` equivalent — see `execution/csv_import.py`'s module docstring). `frmj stats`'s open-time lookup already degrades gracefully to a NULL open_time for these rows rather than crashing, but any CSV-imported closed trade will always show a blank open time and can't be bucketed by holding duration. No known fix without a second data source (e.g. cross-referencing the CSV's own MARKET_ORDER open rows by instrument/time proximity), so this is tracked rather than blocking.

### 12. `frmj orders cancel` — cancel a pending entry order

`frmj positions` lists pending entry orders, but cancelling one still means going to Oanda's UI. Add `frmj orders cancel ORDER_ID` (PUT `/accounts/{id}/orders/{orderID}/cancel`, confirm first, then sync). Notes/tags/trade plan on a cancelled order's LIMIT_ORDER transaction stay where they are; decide whether `journal` should show them or flag them as never filled.

### 13. `trade --limit` follow-ups: GTD expiry and `--multi`

`trade --limit` v1 is GTC-only and single-account. Two extensions were deferred: an `--expires` option for GTD orders (Oanda's `timeInForce: GTD` + `gtdTime`), and `--limit` with `--multi`, which needs the limit price chosen once and mirrored for `--opposite` accounts (a long's "15 pips below ask" becomes a short's "15 pips above bid").

### 15. ATR-multiple take-profit (`3x` at the TP prompt)

`trade` accepts `2x` / `2atr` only at the stop-loss prompt (see the ATR stop-loss in `docs/commands.md`). Allowing it at the take-profit prompt too would let a plan be set up fully in ATR terms (e.g. 1.5× ATR stop, 3× ATR target). This needs `_prompt_tpsl` to take the ATR, and a `tp_atr_multiple` in `trade_plans` and the draft, next to `sl_atr_multiple`. There should be no default: Enter still skips the TP.

### 16. Saved trade drafts collide between concurrent shells

`trade` saves a failed order's plan to a single `saved_plan.json` in the default data directory, and `trade --resume` reads it back. With several `frmj shell` instances trading different accounts, a second failure overwrites the first shell's draft. `--resume` would then resume the other account's plan: it places the order on the account recorded in the draft, not on the shell's account. Key drafts by account (e.g. `saved_plan-<oanda_id>.json`) and have `--resume` pick the active account's draft, or list the drafts when it's ambiguous.

### 17. `frmj book --from/--to` — export a range of snapshots for charting

`frmj book orders|positions` writes one snapshot at a time (latest or `--at`). Charting the books over time in the analytics stack needs a range: one request per 20-minute snapshot between `--from` and `--to`, appended to a single CSV (it already carries `time` on every row). Oanda always sends the whole book, about 520 KB for an order book and 46 KB for a position book, and takes ~100 ms per request, so a week of EUR_USD order books is ~500 requests (~50 s); a year is ~26,000. Decide whether to throttle, how to report a missing snapshot mid-range (Oanda 404s it; skip and warn, or stop), and whether to resume an interrupted export. The analytics stack stores the result, not frmj.

### 18. `journal --instrument` misses exit orders and cancels

`frmj journal` now shows the instrument on TP/SL/trailing-stop orders and `ORDER_CANCEL` rows by looking up the trade's opening fill (or the cancelled order), but the `--instrument` filter (`queries._transaction_filter_sql`) still matches only `json_extract(raw_json, '$.instrument')`, which those rows lack. So `journal -i EUR_USD` drops a trade's exit orders and cancels. Extend the filter to follow `tradeID` → opening fill and `orderID` → order (or store a resolved instrument column at sync time); `export --instrument` shares the same filter.

### 19. `trade --multi` with the no-dialog options

`frmj trade` can be entered without prompts (`--tp`, `--sl`, `--entry`, `--tstop`, `--note`, `--tag`, `--yes`), but only for a single account: `--multi` refuses them. The group flow has its own prompts (shared TP/SL and trailing stop, correlation acknowledgement, one confirmation, per-account `[R]etry / [S]kip`, note and tags) in `_trade_multi.py`. Wiring the options in means deciding what `--yes` does when one account's order fails (skip it and exit 1 at the end?), and refusing `@price` with `--opposite` accounts as the prompt does. `--entry` also depends on `--limit` with `--multi` (#13).
