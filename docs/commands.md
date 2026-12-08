# Command reference

[← Back to README](../README.md)

`frmj close`, `journal`, `positions`, `stats`, `sync`, `trade`, and `tstop` act on the active account by default. Pass `--account NAME` (`-a NAME`) to target another configured account for that one command without switching the active account. `close`, `positions`, `sync`, and `tstop` always begin their output by naming the account they act on — `Account: NAME  [practice|live, OANDA_ID]` — whether it's the active one or chosen with `--account`. `journal` and `stats` also accept `--all-accounts` (`-A`) to cover every account at once.

## `frmj account`

Manage named Oanda account profiles.

```sh
frmj account add NAME              # add a new account profile (prompts for Oanda ID and type)
frmj account list                  # list all configured accounts
frmj account use NAME              # set NAME as the active account (inside frmj shell: for that shell only)
frmj account current               # show the currently active account
frmj account rename OLD NEW        # rename a profile (keeps its Oanda ID, config, groups, and active status)
frmj account remove NAME           # remove a profile, its config, and its group memberships (not the active one; its token is kept)
frmj account set-token practice    # store or update the practice API token
frmj account set-token live        # store or update the live API token
```

The first account added becomes the active account automatically; later ones need `frmj account use NAME`. Inside [`frmj shell`](#frmj-shell), `account use` switches only that shell. Outside a shell, it sets the default account that plain `frmj` commands and newly opened shells use. `account remove` refuses both the shell's own account and the default. API tokens belong to an environment (practice or live), not to one account — see [API tokens](configuration.md#api-tokens).

### `frmj account group`

Named, reusable sets of accounts, used by `frmj trade --multi GROUP` to place the same trade on several accounts at once. A group may freely mix practice and live accounts.

```sh
frmj account group add my-props alpha    # add 'alpha' to group 'my-props' (creates the group if new)
frmj account group add my-props beta
frmj account group remove my-props beta  # remove one member
frmj account group list                  # list all groups and their members
frmj account group show my-props         # show one group's members
frmj account group delete my-props       # delete the group entirely
```

## `frmj book`

Oanda's order book and position book for an instrument, as CSV or JSON for external analysis.

```sh
frmj book orders EUR_USD                           # latest order book, CSV to stdout
frmj book positions EUR_USD --format json          # latest position book as JSON
frmj book orders EUR_USD --at "2026-11-06 14:07"   # a past snapshot (local time)
frmj book orders USD_JPY --pips 50 --output book.csv
```

Every 20 minutes (:00, :20 and :40 UTC, weekends included) Oanda publishes two snapshots per instrument. Each is a list of price buckets giving the percentage of all longs and all shorts that sit in each one:

- **`book orders`** shows where Oanda's clients have orders waiting: entry orders, take-profits and stop-losses. Sells clustered just below the price usually mark longs' stops.
- **`book positions`** shows the prices at which their open positions were entered.

The data covers only Oanda's own clients, and it counts orders and positions, not units. Oanda publishes books for 14 FX pairs (AUD_JPY, AUD_USD, EUR_AUD, EUR_CHF, EUR_GBP, EUR_JPY, EUR_USD, GBP_CHF, GBP_JPY, GBP_USD, NZD_USD, USD_CAD, USD_CHF, USD_JPY) and for gold and silver (XAU_USD, XAG_USD). TAB completes only these, and any other instrument is an error. The books are the same for every account; the active account only supplies the API token.

`--at TIME` fetches a past snapshot instead of the latest. It takes a date or date-time: `2026-11-06`, `2026-11-06 14:07` (local time), `2026-11-06T14:07Z` (UTC), or one with an offset such as `+10:00`. The time is rounded down to the last snapshot at or before it, so the book at a trade's fill time is never one taken after the fill. Oanda keeps the history back to at least late 2017, so frmj stores nothing locally.

`--pips N` (default 200) keeps only the buckets within N pips of the snapshot price. The full order book runs to thousands of buckets, out to stray orders at absurd prices. The pips are Oanda's, which for the metals are tiny next to the price: one pip of XAU_USD is $0.01 and one of XAG_USD is $0.0001, so ±200 pips comes back nearly empty. Use something like `--pips 5000` for them (±$50 of gold, ±$0.50 of silver).

`--format csv` (the default) writes one row per bucket, with the columns `instrument, time, price, bucket_width, bucket_price, long_pct, short_pct`. `time` and `price` are the snapshot's: its UTC time and the market price then. `bucket_price` is the bucket's lower edge, and the percentages are of the whole book (`1.2104` means 1.21%). `--format json` writes one object with the same field names, with the buckets in a `buckets` array. Numbers are written exactly as Oanda sends them; JSON keeps them as strings. `--output PATH` (`-o`) writes to a file instead of stdout.

## `frmj close`

Close all open tickets for an instrument.

```sh
frmj close EUR_USD
```

Shows each ticket's current P/L, prompts for confirmation, then runs an incremental sync after closing.

## `frmj config`

```sh
frmj config set max_open_trades 6  # set a config key
frmj config get max_open_trades    # read one key
frmj config get                    # show every key set on the account + token status
frmj config unset risk_strategy    # remove a key (resets to default)
frmj config check                  # validate all config, report issues
frmj config check --connectivity   # also verify credentials against the API
frmj config set max_open_trades 3 --account funded   # another account's config (-a)
frmj config set-token              # store the API token for the active account's environment
frmj config unset-token            # remove the API token for the active account's environment
```

Every account has its own configuration: `set`, `get`, `unset`, and `check` act on the active account, or on another with `--account NAME` (`-a NAME`). Accounts never share values — a key an account hasn't set uses its default, and a newly added account starts with none set. `frmj config get` begins with `Account: NAME  [practice|live, OANDA_ID]` and lists only the keys set on that account. `config set` checks the key name but not the value; `config check` reports values that aren't valid.

The keys and their meanings are listed under [Config table keys](configuration.md#config-table-keys-set-with-frmj-config-set).

## `frmj export`

Export transactions to CSV or JSON for external analysis.

```sh
frmj export                                  # CSV to stdout
frmj export --format json                    # JSON to stdout
frmj export --output trades.csv              # write to file
frmj export --instrument EUR_USD --since 2026-01-01 --include-notes
```

Supports the same `--instrument`, `--type`, and `--since` filters as `journal`. Unlike `journal`, export always includes every account in the local database (the `account_id` column tells them apart) and does not sync first — run `frmj sync` beforehand for up-to-date data.

In CSV output, a text cell that a spreadsheet would run as a formula (one starting with `=`, `+`, `-` or `@`, such as a note reading `=HYPERLINK(...)`) gets a leading `'` so it opens as plain text. Signed numbers like `-12.34` are left as they are. JSON output is never altered.

## `frmj financing`

Show current long/short financing rates for every tradable FX pair (Oanda's own "daily financing rates" — annualized percentages, republished daily). Pairs are grouped Majors / Minors / Exotics, alphabetical within each group, with Majors and Minors in the first column and Exotics in the second; metals (XAU, XAG, ...) are excluded since the major/minor/exotic taxonomy doesn't apply to them.

```sh
frmj financing
```

A negative rate means you pay to hold that side overnight; a positive rate means you're paid.

Each live fetch also records that day's rates locally, since Oanda's API only exposes the current rate (no historical endpoint). Use `--date` to look up a previously recorded snapshot instead of fetching live:

```sh
frmj financing --date 2026-04-01
```

Snapshots are recorded and looked up per account, using the active account. Only dates `frmj financing` was actually run on have data — there's no way to backfill earlier dates. Use `--quiet` to fetch and record silently (no output on success; errors still print and exit 1) for an unattended daily cron job (it cannot be combined with `--date`). Since a missed day can't be backfilled, `--quiet` also retries network errors, 5xx, 429, and 401 responses (Oanda occasionally rejects a valid token once) up to three times — after 1, 5, and 15 minutes — before giving up:

```sh
frmj financing --quiet
```

```cron
0 0 * * * /path/to/frmj financing --quiet
```

## `frmj journal`

Display recent transactions with any attached notes and tags. Auto-syncs before displaying: the account given with `--account`, otherwise the active account; with `--all-accounts` (or no active account), every configured account is synced, each line naming its account. If an account's sync fails, a warning is printed and its local data is shown anyway. Only the active account's transactions are shown unless `--account NAME` or `--all-accounts` is given (not both); with no active account configured, every account is shown.

Each transaction starts with a header line — `#ID  TIME  TYPE` (plus the account name with `--all-accounts`). Every transaction tied to an instrument adds an indented line that starts with the instrument, followed by its price level:

- **Fills** (`ORDER_FILL`): direction, units, fill price, and any P/L.
- **Market and entry orders** (`MARKET_ORDER`, `LIMIT_ORDER`, …): side, units, and price. A market order has no price of its own, so the price it filled at is shown. Any TP/SL sent with the order follows, and a closing order names the trade it closed (`close #119`).
- **TP/SL/trailing-stop orders**: the price (or trailing distance) and the trade it guards, e.g. `EUR_USD TP @ 1.07900  trade #11`. Oanda records only the trade here, so the instrument comes from that trade's opening fill.
- **Order cancels** (`ORDER_CANCEL`): the cancelled order, described the same way, e.g. `EUR_USD TP @ 1.08000  order #12`.
- **Daily financing**: the financed instruments (the first three, then `+N`) and the amount.

The instrument is left out when the related transaction isn't in the local database. Account-level transactions, such as funding and margin calls, are a single line. A fill's trade plan, notes, and tags follow on their own indented lines, wrapped to the terminal width. Transactions within two seconds of each other in the same account (a trade's market order, fill, and TP/SL orders) are grouped together, with a blank line between groups.

```sh
frmj journal                          # last 20 transactions
frmj journal --number 50              # last 50 transactions
frmj journal --instrument EUR_USD     # filter by instrument
frmj journal --type ORDER_FILL        # filter by transaction type
frmj journal --since 2026-04-01       # on or after a date
frmj journal --with-notes             # only transactions with notes
frmj journal --tag breakout           # only transactions tagged 'breakout'
frmj journal --account prop-1         # another account's transactions, without switching
frmj journal --all-accounts           # include every account (-A), not just the active one
```

## `frmj mode`

Control whether live order placement is enabled. This is independent of account selection and acts as an additional confirmation gate.

```sh
frmj mode practice    # disable live order placement (safe default)
frmj mode live        # enable live order placement (requires typing "ENABLE LIVE")
```

## `frmj note`

Attach a free-text note to any transaction by its Oanda transaction ID.

```sh
frmj note 12345 "Entered on 4H breakout, tight spread"
```

Run `frmj sync` first if the transaction is not yet in the local database. Oanda transaction IDs are only unique within one account, so `note` and `tag` look the ID up in the active account; to annotate another account's transaction, switch to it first with `frmj account use NAME`.

## `frmj positions`

Show all open trades with live P/L, margin, TP/SL levels, any trailing stop, and an estimated daily financing charge (in home currency, colored green/red — not the raw annualized rate), plus an account summary footer. Each trade is laid out to fit an 80-column terminal: the trade itself (ID, instrument, direction, units, entry price), then P/L and margin, then financing and open time, then each of its TP, SL, and trailing stop on its own line. Pending orders follow the same pattern, with the current market price, time in force, and placement time on the second line. The footer includes Oanda's margin closeout percent; at 100% Oanda begins closing positions. Trades and pending orders that have notes in the local journal are flagged `[note]`.

Each trade's P/L is followed by its profit in pips and percent, matching Oanda's web portal Trades list: `P/L: -$1,785.79 (-45.4 pips, -0.32%)`. Both measure the price move from entry to the price the trade would close at now (bid for a long, ask for a short); the percent is that move relative to the entry price, so it doesn't depend on position size.

A trailing stop shows its current trigger price, the P/L if it triggers there, and the distance it trails by in price units: `Trail: 1.10150 (+$10.00) [0.00200 behind]`. The trigger moves as the trade goes your way, so a positive figure means the stop has locked in profit.

Pending entry orders (limit, stop, and market-if-touched — e.g. from `frmj trade --limit`) are listed in their own section below the open trades, with their price, units, time in force, TP/SL and any trailing stop, and the current market price on the side they would fill against (ask for a long, bid for a short). Cancelling a pending order is done in Oanda's own interface for now.

```sh
frmj positions
```

## `frmj shell`

Run frmj commands interactively, without typing `frmj` each time.

```
$ frmj shell                 # or: frmj shell --account funded
frmj shell — type a command without 'frmj'; 'help', or 'exit'.
frmj [practice PRACTICE]> positions
...
frmj [practice PRACTICE]> tstop 6368 15
...
frmj [practice PRACTICE]> exit
```

Each line runs exactly as it would after `frmj`, with the same options, prompts, and output. A leading `frmj` is accepted too, so `frmj positions` also works. The prompt shows the shell's active account and the execution mode (`LIVE` in bold red), and it updates as soon as `account use` or `mode` changes either one.

**Each shell has its own active account**, so several terminals can each trade a different account at once. A shell starts on the default account, or on `--account NAME` (`-a NAME`). `account use NAME` inside it switches only that shell. Other open shells keep their accounts, and the default stays the same for plain `frmj` commands and new shells. Running `frmj account use` outside a shell changes the default without moving any shell that's already open. Within a shell, `--account` on a single command still overrides the shell's account for that command. Live/practice mode (`frmj mode`) is shared by all shells and terminals.

- `help` (or `?`) lists the commands; `help COMMAND` shows that command's `--help`.
- `exit`, `quit`, or Ctrl+D leaves the shell.
- Ctrl+C at the prompt discards the line. Ctrl+C during a command (including at one of its prompts) cancels that command and returns to the shell prompt.
- An error never ends the session. That includes a usage error, a command failing, or an unexpected crash, which prints its traceback.

**Live transactions.** While at least one shell is open in a terminal, a background process follows Oanda's transaction stream for every configured account. It syncs each new transaction (a fill, a TP/SL/trailing-stop hit, financing) into the journal as soon as Oanda records it. Each shell prints the new transactions for its own account in the journal format, for example:

```
#6402  2026-10-30 15:30:00  ORDER_FILL
    EUR_USD SL SELL 10,000 units @ 1.09900  P/L -$45.20
frmj [practice PRACTICE]> posi
```

At an idle prompt they appear straight away, above the prompt, and anything you'd half-typed is redrawn. While a command is running, they wait for the next prompt. Transactions a command syncs itself, such as the fill from your own `trade`, aren't announced again. The background process starts with the first shell and stops a couple of seconds after the last one closes, including one that crashed. If the stream drops, it reconnects and syncs every 15 seconds until the stream is back. Errors, such as a missing API token for an account's environment, are logged to `stream/streamer.log` next to the database. Streaming isn't available on Windows, and a shell with piped input doesn't start it.

Tab completion works the same as `frmj <TAB>` in bash after `frmj --install-completion`. It offers the same candidates (instruments, open trade IDs, accounts, groups, tags, config keys and values) and falls back to filenames where bash does (`sync --csv`, `export --output`). Unlike bash, it doesn't need `--install-completion` first.

Up/down arrows recall earlier commands, including those from previous sessions. The history is kept in `frmj_history` next to the database, capped at 1,000 lines. Only the lines typed at the shell prompt are recorded. Answers to a command's own prompts, such as confirmations, notes, and API tokens, are never recorded.

Line editing, history, and completion use Python's `readline` module. Python builds that link libedit instead of GNU readline (including uv-managed ones) ring the terminal bell on every TAB. The project's venv uses the system Python to avoid this.

## `frmj stats`

Show trade performance statistics from the local journal. Auto-syncs before displaying, the same way as [`journal`](#frmj-journal). Only the active account's trades are counted unless `--account NAME` or `--all-accounts` is given (not both); with no active account configured, every account is combined. The report begins with `Account: NAME` or `Accounts: all` so combined figures can't be mistaken for one account's.

```sh
frmj stats                    # active account
frmj stats --account prop-1   # another account (-a), without switching
frmj stats --all-accounts     # every account combined (-A)
```

Output includes: win rate, average P/L, total P/L, total financing, and best/worst trade; breakdowns by direction (long/short), instrument, instrument & direction (omitted when every pair was only traded one way), weekday (fixed UTC+10 AEST, no DST), hour (local timezone), and tag; and financing paid/earned by instrument. The weekday and hour tables show each bucket twice: by close time and by open time.

![Example frmj stats output](frmj_stats.png)

## `frmj sync`

Pull transactions from Oanda into the local database.

```sh
frmj sync               # incremental (only new transactions since last sync)
frmj sync --cold        # full history re-fetch (safe to re-run; duplicates are skipped)
frmj sync --watch       # follow new transactions live (Ctrl+C to stop; not with --cold)
frmj sync --watch --interval 30   # poll every 30 seconds while the stream is down (default: 60)
frmj sync --csv history.csv       # import an Oanda Hub CSV export instead of hitting the API
frmj sync --account funded        # sync a non-active account
```

`--watch` follows Oanda's transaction stream, so a new transaction (a fill, a TP/SL hit, financing) is synced and printed as soon as Oanda records it. If the stream drops, the error is printed. Every `--interval` seconds after that, `--watch` syncs (so nothing is missed) and tries to reconnect, until the stream is back.

`--csv` imports a transaction-history export from the Oanda account hub (Reports → Transaction History → Export to csv). Set the export dialog's Timezone to UTC before downloading — any other timezone is rejected. Useful for backfilling history the REST API can no longer return (old accounts truncate `/transactions`) and for cross-checking an API sync against the account's own records; duplicate rows are skipped the same way `--cold` re-runs are. Cannot be combined with `--cold` or `--watch`. The CSV itself carries no account ID, so rows are filed under the active account, or under `--account NAME` when given.

## `frmj tag`

Attach one or more short labels to a transaction.

```sh
frmj tag 12345 breakout london-open
```

Tags are normalised to lowercase. Only letters, digits, hyphens, and underscores are allowed. Like `note`, `tag` works on the active account's transactions.

## `frmj trade`

Trade planning and execution, either as a dialog or entirely from options (see [No-dialog trades](#no-dialog-trades)).

```sh
frmj trade EUR_USD long
frmj trade USD_JPY short
frmj trade AUD_USD long --dry-run    # show plan only; no order placed
frmj trade --resume                  # execute a previously saved draft plan
frmj trade EUR_USD long --multi my-props   # fan the same trade out to a saved account group
frmj trade EUR_USD long --account funded   # trade a non-active account
frmj trade EUR_USD long --limit      # place a GTC limit entry order instead of a market order
frmj trade EUR_USD long --trail      # also set a trailing stop-loss
frmj trade EUR_USD long --tp 50 --sl 2x -y            # the whole trade, no prompts
frmj trade EUR_USD short --entry @1.1050 --sl @1.1100 --tag fade -y
```

The flow:

1. Fetches live account state (NAV, available margin, open trade count) and live price.
2. Runs the risk model to determine capital to deploy and enforce [trade limits](configuration.md#trade-limits-and-correlation): the open-trade cap, scale-in policy, and correlated-position check.
3. Computes position size (units, margin required, pip value).
4. Displays the trade plan: NAV, open trades, capital at risk, units, margin, pip value, entry price, and the instrument's daily ATR.
5. Prompts for take-profit and stop-loss (pips, `%` return-on-margin, or an exact `@price`; the stop-loss defaults to a multiple of daily ATR), and a trailing stop with `--trail`.
6. Displays exit prices, projected P/L, and R:R ratio.
7. Confirms before placing the order (`y` / `n` / `e` to re-enter TP/SL and any trailing stop).
8. Places a market order (or a limit order with `--limit`, see below); on failure, prompts to retry, save the draft, or abort.
9. Attaches TP/SL and any trailing stop to the open trade on Oanda (a limit order carries them instead).
10. Syncs the fill into the local journal and saves the trade plan on it. If that sync fails, the order still stands: the plan is kept and attached by the next `frmj sync` (or any command that syncs), and you're told so.
11. Prompts for an optional note and tags.

**TP/SL input formats:**

| Input | Meaning |
|---|---|
| `50` or `50p` | 50 pips |
| `5%` | 5% return on margin used |
| `@1.0950` | that exact price |
| `2x` or `2atr` | 2 × daily ATR (stop-loss only) |
| Enter | Take-profit: none. Stop-loss: the ATR default (see below) |
| `-` or `none` | No stop-loss |

An exact price is rounded to the instrument's precision, like a `--limit` price, and must sit on the right side of entry: above it for a long's take-profit or a short's stop-loss, below it for the other two. A price at or on the wrong side of entry is rejected and re-prompted. Entry here is the ask for a long or the bid for a short, or the limit price with `--limit`.

**ATR stop-loss.** The plan shows the instrument's daily ATR: Wilder's ATR over completed daily mid-price candles, with days closing at 17:00 New York, as on most charting platforms. The period comes from `atr_period` (default 14). At the stop-loss prompt, Enter sets the stop `sl_atr_multiple` × ATR from entry (default 1.5), `2x` sets it at 2 × ATR, and `-` leaves the trade without a stop. The SL row is tagged with the multiple used:

```
  Daily ATR(14): 50.0p
  ...
Stop-loss   (pips, @price, 10%, or 2x ATR; Enter = 1.5x ATR = 75.0p, '-' to skip):
Exit levels:
  SL: 1.09260  →  -$681.82  (-34.1% RoM)  [1.5× ATR]
```

If the candles can't be fetched, the plan shows `Daily ATR(14): unavailable (no default stop-loss)` and Enter skips the stop-loss as it does for take-profit. The trade plan records the ATR and the multiple, if the stop was ATR-based (`frmj journal` shows `SL 1.09260 (1.5× ATR)`). A saved draft records them too. The default applies with either `--limit` or `--multi` (one ATR for the whole group, mirrored for `--opposite` accounts).

If the account being traded (the active account, or `--account NAME`) is a live account and live mode is not enabled, the `trade` command exits with a clear error before placing any order.

If the order placement request times out or fails, the plan can be saved (`s`; with `--yes` it is saved without asking) and resumed later with `frmj trade --resume`. The draft is written to `saved_plan.json` in the default data directory (the folder holding the default database, see [`FRMJ_DB_PATH`](configuration.md#environment-variables); setting `FRMJ_DB_PATH` does not move it) and overwrites any earlier draft. The saved plan records the account it was planned for, and `--resume` places the order on that account even if the active account has since changed. It follows the account through `frmj account rename`, and refuses to place the order if that Oanda account is no longer configured, even if another account now has its old name. `--account` cannot be combined with `--resume` or `--multi`.

**`--limit`** (`-l`) places a GTC limit entry order instead of a market order. After the risk check, the current bid/ask is shown and you're prompted for the entry:

| Input | Meaning |
|---|---|
| `15` or `15p` | 15 pips better than the market — below the ask for a long, above the bid for a short |
| `@1.0950` | the limit price itself |
| `0.5%` | 0.5% of the current price (a percent of *price*, not of margin as for TP/SL) |

A price that would fill immediately (at or above the ask for a long, at or below the bid for a short) is rejected and re-prompted. TP/SL, R:R, and financing in the plan are computed at the limit price; the unit count is sized at current conversion rates. TP/SL are sent with the order and Oanda applies them when it fills, so there is no separate attach step. The entry's note, tags, and TP/SL plan are stored against the pending order and move to its fill on the next `frmj sync` after it fills. If Oanda fills the order the moment it arrives (the market crossed the price first), it is reported as filled and journaled on the fill directly. A saved draft remembers the limit price, so `--resume` places it as a limit order again. `--limit` cannot be combined with `--resume` or `--multi`.

**`--trail`** (`-t`) adds a trailing stop-loss prompt after the stop-loss one, in pips (`20` or `20p`; Enter skips). Oanda keeps the stop that far behind the price and moves it only in the trade's favour. It trails the side of the book the trade would close at (the bid for a long, the ask for a short), so it starts one spread further from entry than a fixed stop-loss of the same pips. The plan's Trail row shows where it starts and the loss there, spread included:

```
  SL: 1.09010  →  -$909.09  (-45.5% RoM)
  Trail: 20.0p  →  starts at 1.09790  →  -$200.00  (-10.0% RoM, incl. spread)
  R:R  2.27
```

A fixed stop-loss and a trailing stop can be set together; Oanda closes the trade on whichever triggers first, and R:R is measured against the tighter of the two. A distance outside the instrument's allowed trailing-stop range is rejected and re-prompted. On a market order the trailing stop is attached after the fill, like TP/SL; a limit order carries it and Oanda sets it when the order fills. The distance is saved in the trade plan (shown by `frmj journal`) and in a saved draft. To add, change, or remove a trailing stop after the trade is open, use [`frmj tstop`](#frmj-tstop). It works with either `--limit` or `--multi` (the same distance on every account, `--opposite` ones included) but cannot be combined with `--resume`, which uses the saved draft's trailing stop.

**`--multi GROUP`** places the same trade on every account in a saved group (see [`frmj account group`](#frmj-account-group) above) instead of just the active account. Risk, sizing, and correlation are evaluated independently per account (each has its own config, NAV, and open positions); the instrument and TP/SL choice are shared, and a single confirmation covers the whole group. Because the group shares one daily ATR and one default stop-loss, every account in it must have the same `atr_period` and `sl_atr_multiple`; if they differ the trade is refused, listing each account's values. Not supported together with `--resume`.

**`--opposite ACCOUNT`** (repeatable), only with `--multi`, names accounts within the group that take the *other* side of the trade — short when the dialog's direction is long, long when short. TP/SL are mirrored automatically (the same pips/%RoM target applied to the opposite direction naturally lands on the mirrored price). An exact `@price` can't be mirrored, since a long's take-profit level would be a short's stop-loss, so it is refused when the group has `--opposite` accounts. Every named account must already be a member of the group.

### No-dialog trades

Each prompt of the dialog has an option that answers it in advance. The value is checked by the same rules as at the prompt, but a bad value can't be re-asked, so the command stops with exit status 1 before any order is placed.

| Option | Answers | Values |
|---|---|---|
| `--tp VALUE` | Take-profit | `50`, `5%`, `@1.0950`, or `none` / `-` |
| `--sl VALUE` | Stop-loss | the same, or `2x` (daily ATR multiple; refused if the ATR can't be fetched) |
| `--entry VALUE` (`-e`) | Limit entry; implies `--limit` | `15`, `@1.0950`, `0.5%` (see `--limit` above) |
| `--tstop PIPS` | Trailing stop; implies `--trail` | `20` or `20p` |
| `--note TEXT` (`-n`) | Entry note | any text |
| `--tag TAG` | Entry tags | repeat for more tags; one value may hold several, space-separated |

Without `--yes`, whatever isn't given as an option is still prompted for, and the order is still confirmed. `--yes` (`-y`) asks nothing at all:

- A take-profit, stop-loss, trailing stop, note, or tags not given as an option is none. There is no ATR default: without `--sl`, the trade has no stop-loss.
- The order is placed without the `Confirm order?` step (or `--resume`'s `Place order?`).
- Correlation warnings are printed but don't stop the order; a correlation hard block still does.
- If placing the order fails, it is not retried, since a timed-out order may have filled. The plan is saved for `--resume`, and the command exits 1.
- `--limit` needs `--entry`, and `--trail` needs `--tstop`: the command refuses rather than drop the entry or trailing stop you asked for.

`--tp`, `--sl`, `--entry`, and `--tstop` can't be combined with `--resume`, whose draft already records them (`--yes`, `--note`, and `--tag` can). None of these options work with `--multi` yet.

## `frmj tstop`

Add, change, or remove the trailing stop on an open trade.

```sh
frmj tstop 6368 15          # trail trade #6368 by 15 pips (15p also works)
frmj tstop 6368 off         # remove its trailing stop
frmj tstop 6368 15 --account funded
```

`TRADE_ID` is the ID shown by `frmj positions` (tab-completes from the account's open trades). The command shows the trade's current TP, SL, and trail, then the new trail's distance, where it would trigger right now (the pips behind the bid for a long, above the ask for a short), and the P/L from entry at that price. On a trade already in profit that P/L can be positive: the trail locks it in. A distance outside the instrument's allowed range is rejected before any prompt.

After confirmation (default No) Oanda replaces any existing trail; TP and a fixed SL are left untouched. `off` removes the trail, with a warning if the trade has no fixed stop-loss. An incremental sync runs afterwards. The trade plan saved at entry (shown by `frmj journal`) keeps its original trailing stop; the change appears in the journal as Oanda's own order transactions.
