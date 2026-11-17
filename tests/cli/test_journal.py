"""Tests for ``frmj note``, ``frmj tag``, and ``frmj journal``."""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path

import pytest
from typer.testing import CliRunner

from frmj.accounts import add_account, get_active_account_name, set_active_account
from frmj.app import get_db, set_config
from frmj.cli import app
from frmj.cli._completion import _complete_txn_type
from frmj.cli.journal import (
    _attach_tags,
    _complete_oanda_id,
    _complete_tag,
    _validate_tag,
)

from .conftest import FakeClient, _row

runner = CliRunner()


def _entry(output: str, oanda_id: str) -> str:
    """Return one journal entry: its ``#ID`` header plus the indented lines under it."""
    lines = output.splitlines()
    start = next(i for i, ln in enumerate(lines) if ln.startswith(f"#{oanda_id} "))
    end = start + 1
    while end < len(lines) and lines[end].startswith(" "):
        end += 1
    return "\n".join(lines[start:end])


def _seed_transaction(
    path: Path,
    oanda_id: str = "12345",
    account_id: str = "acct-1",
) -> None:
    """Insert one transaction row directly into the DB for test setup."""
    conn = sqlite3.connect(str(path))
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute(
        """
        INSERT INTO transactions (oanda_id, account_id, type, time, raw_json)
        VALUES (?, ?, 'ORDER_FILL', '2026-04-25T12:00:00.000000Z', '{}')
        """,
        (oanda_id, account_id),
    )
    conn.commit()
    conn.close()


class TestNoteCommand:
    @pytest.fixture()
    def note_db(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
        path = tmp_path / "note_test.db"
        monkeypatch.setenv("FRMJ_DB_PATH", str(path))
        get_db(path=path).close()  # create and apply schema
        _seed_transaction(path, oanda_id="12345")
        return path

    def test_adds_note_to_transaction(self, note_db: Path) -> None:
        result = runner.invoke(app, ["note", "12345", "Entry at weekly pivot"])
        assert result.exit_code == 0, result.output
        assert "12345" in result.output

    def test_note_persisted_in_db(self, note_db: Path) -> None:
        """The note body must appear in the notes table after the command."""
        runner.invoke(app, ["note", "12345", "My trade rationale"])
        conn = sqlite3.connect(str(note_db))
        row = conn.execute("SELECT body FROM notes LIMIT 1").fetchone()
        conn.close()
        assert row is not None
        assert row[0] == "My trade rationale"

    def test_note_on_missing_transaction_exits_1(self, note_db: Path) -> None:
        """Referencing an Oanda ID not in the local DB must exit 1."""
        result = runner.invoke(app, ["note", "99999", "This should fail"])
        assert result.exit_code == 1

    def test_multiple_notes_on_same_transaction(self, note_db: Path) -> None:
        runner.invoke(app, ["note", "12345", "First note"])
        runner.invoke(app, ["note", "12345", "Second note"])
        conn = sqlite3.connect(str(note_db))
        rows = conn.execute("SELECT body FROM notes ORDER BY id").fetchall()
        conn.close()
        assert len(rows) == 2
        assert rows[0][0] == "First note"
        assert rows[1][0] == "Second note"

    def test_complete_oanda_id_filters_by_prefix(self, note_db: Path) -> None:
        """Opens its own DB connection independently of any CLI invocation."""
        _seed_transaction(note_db, oanda_id="12399")
        assert set(_complete_oanda_id("123")) == {"12345", "12399"}
        assert _complete_oanda_id("1239") == ["12399"]
        assert _complete_oanda_id("999") == []


# ---------------------------------------------------------------------------
# tag command
# ---------------------------------------------------------------------------


class TestTagCommand:
    """Tests for ``frmj tag``."""

    @pytest.fixture()
    def tag_db(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
        path = tmp_path / "tag_test.db"
        monkeypatch.setenv("FRMJ_DB_PATH", str(path))
        get_db(path=path).close()
        _seed_transaction(path, oanda_id="99")
        return path

    def test_tag_added_to_transaction(self, tag_db: Path) -> None:
        """A valid tag is persisted and confirmation is printed."""
        result = runner.invoke(app, ["tag", "99", "breakout"])
        assert result.exit_code == 0, result.output
        assert "99" in result.output

        conn = sqlite3.connect(str(tag_db))
        row = conn.execute("SELECT tag FROM tags LIMIT 1").fetchone()
        conn.close()
        assert row is not None
        assert row[0] == "breakout"

    def test_tag_normalised_to_lowercase(self, tag_db: Path) -> None:
        """Tags are stored in lowercase regardless of input case."""
        runner.invoke(app, ["tag", "99", "Momentum"])
        conn = sqlite3.connect(str(tag_db))
        row = conn.execute("SELECT tag FROM tags LIMIT 1").fetchone()
        conn.close()
        assert row is not None
        assert row[0] == "momentum"

    def test_multiple_tags_in_one_call(self, tag_db: Path) -> None:
        """Multiple space-separated tags can be attached in one command."""
        result = runner.invoke(app, ["tag", "99", "breakout", "momentum"])
        assert result.exit_code == 0, result.output
        conn = sqlite3.connect(str(tag_db))
        rows = conn.execute("SELECT tag FROM tags ORDER BY tag").fetchall()
        conn.close()
        assert {r[0] for r in rows} == {"breakout", "momentum"}

    def test_complete_tag_filters_by_prefix(self, tag_db: Path) -> None:
        """Opens its own DB connection independently of any CLI invocation."""
        runner.invoke(app, ["tag", "99", "breakout", "momentum"])
        assert _complete_tag("bre") == ["breakout"]
        assert set(_complete_tag("")) == {"breakout", "momentum"}

    def test_complete_txn_type_filters_by_prefix(self, tag_db: Path) -> None:
        assert _complete_txn_type("order") == ["ORDER_FILL"]
        assert _complete_txn_type("ORDER") == ["ORDER_FILL"]
        assert _complete_txn_type("zzz") == []

    def test_duplicate_tag_silently_ignored(self, tag_db: Path) -> None:
        """Attaching the same tag twice leaves only one row in the DB."""
        runner.invoke(app, ["tag", "99", "breakout"])
        runner.invoke(app, ["tag", "99", "breakout"])
        conn = sqlite3.connect(str(tag_db))
        count = conn.execute("SELECT COUNT(*) FROM tags").fetchone()[0]
        conn.close()
        assert count == 1

    def test_tag_on_missing_transaction_exits_1(self, tag_db: Path) -> None:
        """Referencing an unknown Oanda ID must exit 1."""
        result = runner.invoke(app, ["tag", "99999", "breakout"])
        assert result.exit_code == 1

    def test_invalid_tag_skipped_with_warning(self, tag_db: Path) -> None:
        """A tag containing invalid characters is skipped with a warning."""
        result = runner.invoke(app, ["tag", "99", "bad tag"])
        # "bad tag" is two args here; let's test a single arg with a space via the CLI
        # Actually CLI splits on whitespace, so "bad tag" would be two args.
        # Test an invalid character in a single token instead.
        result = runner.invoke(app, ["tag", "99", "bad@tag"])
        assert "Skipped" in result.output + result.stderr

    def test_validate_tag_rejects_blank(self) -> None:
        """Whitespace-only input normalises to None (no valid tag)."""
        assert _validate_tag("   ") is None

    def test_attach_tags_swallows_insert_errors(self, tag_db: Path) -> None:
        """A DB error on one tag insert is swallowed and skipped, not raised."""

        class ExplodingConn(sqlite3.Connection):
            """A real connection whose every statement fails."""

            def execute(self, sql: str, parameters: object = (), /) -> sqlite3.Cursor:
                raise sqlite3.OperationalError("boom")

        conn = sqlite3.connect(":memory:", factory=ExplodingConn)
        try:
            attached = _attach_tags(conn, transaction_id=1, raw_tags=["breakout"])
        finally:
            conn.close()
        assert attached == 0

    def test_journal_shows_tags(
        self, tag_db: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Tags appear under the transaction in journal output."""
        runner.invoke(app, ["tag", "99", "breakout"])
        monkeypatch.setattr(
            "frmj.cli.journal.get_client",
            lambda conn, account_name=None: FakeClient(account_id="acct-1"),
        )
        result = runner.invoke(app, ["journal"])
        assert "Tags: breakout" in result.output

    def test_journal_tag_filter(
        self, tag_db: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """--tag filter shows only transactions with that tag."""
        _seed_transaction(tag_db, oanda_id="100")
        runner.invoke(app, ["tag", "99", "breakout"])
        # oanda_id 100 has no tag
        monkeypatch.setattr(
            "frmj.cli.journal.get_client",
            lambda conn, account_name=None: FakeClient(account_id="acct-1"),
        )
        result = runner.invoke(app, ["journal", "--tag", "breakout"])
        assert result.exit_code == 0
        assert "#99" in result.output
        assert "#100" not in result.output

    def test_stats_by_tag_section(
        self, tag_db: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """When closed trades have tags, the stats output includes a 'By tag' section."""
        # Seed a closing ORDER_FILL with P/L.
        conn = get_db(path=tag_db)
        conn.execute(
            "INSERT INTO transactions (oanda_id, account_id, type, time, raw_json) "
            "VALUES ('200', 'acct-1', 'ORDER_FILL', '2026-04-25T10:00:00.000000Z', "
            """'{"instrument":"EUR_USD","units":"-10000","pl":"30.00"}')"""
        )
        conn.commit()
        # Tag the closing fill with "breakout".
        row = conn.execute(
            "SELECT id FROM transactions WHERE oanda_id='200'"
        ).fetchone()
        conn.execute(
            "INSERT INTO tags (transaction_id, tag) VALUES (?, 'breakout')", (row[0],)
        )
        conn.commit()
        conn.close()

        monkeypatch.setattr(
            "frmj.cli.stats.get_client",
            lambda conn, account_name=None: FakeClient(account_id="acct-1"),
        )
        result = runner.invoke(app, ["stats"])
        assert result.exit_code == 0, result.output
        assert "By tag" in result.output
        assert "breakout" in result.output


# ---------------------------------------------------------------------------
# journal command
# ---------------------------------------------------------------------------


class TestJournalCommand:
    @pytest.fixture()
    def journal_db(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
        path = tmp_path / "journal_test.db"
        monkeypatch.setenv("FRMJ_DB_PATH", str(path))
        monkeypatch.setenv("OANDA_API_TOKEN", "test-token-123")
        # Auto-sync is a no-op: returns 0 new rows so existing test output is stable.
        monkeypatch.setattr(
            "frmj.cli.journal.get_client",
            lambda conn, account_name=None: FakeClient(
                account_id="acct-1", responses=[[]]
            ),
        )
        conn = get_db(path=path)
        set_config(conn, "account_id", "acct-1")
        conn.close()
        # Seed 5 transactions with distinct IDs and times.
        conn = sqlite3.connect(str(path))
        conn.execute("PRAGMA foreign_keys = ON")
        for i in range(1, 6):
            conn.execute(
                """
                INSERT INTO transactions (oanda_id, account_id, type, time, raw_json)
                VALUES (?, 'acct-1', 'ORDER_FILL',
                        ?, '{"instrument":"EUR_USD","units":"1000"}')
                """,
                (str(1000 + i), f"2026-04-25T{10 + i:02d}:00:00.000000Z"),
            )
        conn.commit()
        conn.close()
        return path

    def test_shows_transactions(self, journal_db: Path) -> None:
        result = runner.invoke(app, ["journal"])
        assert result.exit_code == 0, result.output
        # All 5 transaction IDs should appear.
        for i in range(1, 6):
            assert str(1000 + i) in result.output

    def test_n_flag_limits_output(self, journal_db: Path) -> None:
        """``--number 2`` should show only the 2 most recent transactions."""
        result = runner.invoke(app, ["journal", "--number", "2"])
        assert result.exit_code == 0
        # The 2 most recent are 1005 and 1004 (ordered DESC by time).
        assert "1005" in result.output
        assert "1004" in result.output
        assert "1001" not in result.output

    def test_empty_db_shows_helpful_message(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        path = tmp_path / "empty.db"
        monkeypatch.setenv("FRMJ_DB_PATH", str(path))
        monkeypatch.setenv("OANDA_API_TOKEN", "test-token-123")
        monkeypatch.setattr(
            "frmj.cli.journal.get_client",
            lambda conn, account_name=None: FakeClient(
                account_id="acct-1", responses=[[]]
            ),
        )
        get_db(path=path).close()
        result = runner.invoke(app, ["journal"])
        assert result.exit_code == 0
        assert "No transactions" in result.output

    def test_notes_appear_under_their_transaction(self, journal_db: Path) -> None:
        """A note seeded for transaction 1001 must appear indented below it."""
        conn = sqlite3.connect(str(journal_db))
        conn.execute("PRAGMA foreign_keys = ON")
        txn_id = conn.execute(
            "SELECT id FROM transactions WHERE oanda_id = '1001'"
        ).fetchone()[0]
        conn.execute(
            "INSERT INTO notes (transaction_id, body) VALUES (?, ?)",
            (txn_id, "Confirmed breakout"),
        )
        conn.commit()
        conn.close()

        result = runner.invoke(app, ["journal"])
        assert "Confirmed breakout" in result.output

    def test_instrument_direction_shown_for_order_fill(self, journal_db: Path) -> None:
        """ORDER_FILL rows must show instrument and direction parsed from JSON."""
        result = runner.invoke(app, ["journal"])
        assert "EUR_USD" in result.output
        assert "LONG" in result.output

    def test_buy_shown_for_long_opening_fill(self, journal_db: Path) -> None:
        """An opening fill with positive units shows 'BUY' alongside LONG."""
        result = runner.invoke(app, ["journal"])
        assert result.exit_code == 0, result.output
        line = _entry(result.output, "1001")
        assert "EUR_USD LONG BUY" in line

    def test_sell_shown_for_short_opening_fill(self, journal_db: Path) -> None:
        """An opening fill with negative units shows 'SELL' alongside SHORT."""
        conn = sqlite3.connect(str(journal_db))
        conn.execute(
            "UPDATE transactions SET raw_json = ? WHERE oanda_id = '1001'",
            ('{"instrument":"EUR_USD","units":"-1000","reason":"MARKET_ORDER"}',),
        )
        conn.commit()
        conn.close()
        result = runner.invoke(app, ["journal"])
        assert result.exit_code == 0, result.output
        line = _entry(result.output, "1001")
        assert "EUR_USD SHORT SELL" in line

    def test_fill_price_shown_for_order_fill(self, journal_db: Path) -> None:
        """An ORDER_FILL with a 'price' field shows it after the units."""
        conn = sqlite3.connect(str(journal_db))
        conn.execute(
            "UPDATE transactions SET raw_json = ? WHERE oanda_id = '1001'",
            (
                '{"instrument":"EUR_USD","units":"1000",'
                '"reason":"MARKET_ORDER","price":"1.08542"}',
            ),
        )
        conn.commit()
        conn.close()
        result = runner.invoke(app, ["journal"])
        assert result.exit_code == 0, result.output
        line = _entry(result.output, "1001")
        assert "EUR_USD LONG BUY 1,000 units @ 1.08542" in line

    def test_no_price_suffix_when_price_missing(self, journal_db: Path) -> None:
        """ORDER_FILL rows without a 'price' field show no ' @ ' suffix."""
        result = runner.invoke(app, ["journal"])
        assert result.exit_code == 0, result.output
        line = _entry(result.output, "1001")
        assert " @ " not in line

    def test_take_profit_fill_shows_tp_label(self, journal_db: Path) -> None:
        """An ORDER_FILL closed by a take-profit order shows 'TP', not LONG/SHORT."""
        conn = sqlite3.connect(str(journal_db))
        conn.execute(
            "UPDATE transactions SET raw_json = ? WHERE oanda_id = '1001'",
            (
                '{"instrument":"EUR_USD","units":"-1000",'
                '"reason":"TAKE_PROFIT_ORDER","pl":"12.00"}',
            ),
        )
        conn.commit()
        conn.close()
        result = runner.invoke(app, ["journal"])
        assert result.exit_code == 0, result.output
        line = _entry(result.output, "1001")
        assert "EUR_USD TP" in line
        assert "LONG" not in line
        assert "SHORT" not in line
        assert "EUR_USD TP SELL" in line

    def test_stop_loss_fill_shows_sl_label(self, journal_db: Path) -> None:
        """An ORDER_FILL closed by a stop-loss order shows 'SL', not LONG/SHORT."""
        conn = sqlite3.connect(str(journal_db))
        conn.execute(
            "UPDATE transactions SET raw_json = ? WHERE oanda_id = '1001'",
            (
                '{"instrument":"EUR_USD","units":"-1000",'
                '"reason":"STOP_LOSS_ORDER","pl":"-8.00"}',
            ),
        )
        conn.commit()
        conn.close()
        result = runner.invoke(app, ["journal"])
        assert result.exit_code == 0, result.output
        line = _entry(result.output, "1001")
        assert "EUR_USD SL" in line
        assert "LONG" not in line
        assert "SHORT" not in line
        assert "EUR_USD SL SELL" in line

    def test_trailing_stop_fill_shows_ts_label(self, journal_db: Path) -> None:
        """An ORDER_FILL closed by a trailing stop shows 'TS', not LONG/SHORT."""
        conn = sqlite3.connect(str(journal_db))
        conn.execute(
            "UPDATE transactions SET raw_json = ? WHERE oanda_id = '1001'",
            (
                '{"instrument":"EUR_USD","units":"-1000",'
                '"reason":"TRAILING_STOP_LOSS_ORDER","pl":"5.00"}',
            ),
        )
        conn.commit()
        conn.close()
        result = runner.invoke(app, ["journal"])
        assert result.exit_code == 0, result.output
        line = _entry(result.output, "1001")
        assert "EUR_USD TS SELL" in line
        assert "SHORT" not in line

    @pytest.mark.parametrize(
        "reason", ["MARKET_ORDER_TRADE_CLOSE", "MARKET_ORDER_POSITION_CLOSEOUT"]
    )
    def test_manual_close_fill_shows_close_label(
        self, journal_db: Path, reason: str
    ) -> None:
        """A manual close of a short is a BUY but must not be labelled LONG."""
        conn = sqlite3.connect(str(journal_db))
        conn.execute(
            "UPDATE transactions SET raw_json = ? WHERE oanda_id = '1001'",
            (
                json.dumps(
                    {
                        "instrument": "USD_JPY",
                        "units": "1000",
                        "reason": reason,
                        "pl": "-3.47",
                    }
                ),
            ),
        )
        conn.commit()
        conn.close()
        result = runner.invoke(app, ["journal"])
        assert result.exit_code == 0, result.output
        line = _entry(result.output, "1001")
        assert "USD_JPY CLOSE BUY" in line
        assert "LONG" not in line

    def test_plan_shown_under_order_fill(self, journal_db: Path) -> None:
        """A trade plan row is shown as '    Plan: TP ...  SL ...' under its fill."""
        conn = sqlite3.connect(str(journal_db))
        conn.execute("PRAGMA foreign_keys = ON")
        txn_id = conn.execute(
            "SELECT id FROM transactions WHERE oanda_id = '1001'"
        ).fetchone()[0]
        conn.execute(
            "INSERT INTO trade_plans (transaction_id, tp_price, sl_price) "
            "VALUES (?, ?, ?)",
            (txn_id, "1.10550", "1.09750"),
        )
        conn.commit()
        conn.close()

        result = runner.invoke(app, ["journal"])
        assert result.exit_code == 0, result.output
        assert "Plan:" in result.output
        assert "TP 1.10550" in result.output
        assert "SL 1.09750" in result.output

    def test_plan_shows_trailing_stop(self, journal_db: Path) -> None:
        conn = sqlite3.connect(str(journal_db))
        txn_id = conn.execute(
            "SELECT id FROM transactions WHERE oanda_id = '1001'"
        ).fetchone()[0]
        conn.execute(
            "INSERT INTO trade_plans (transaction_id, sl_price, trail_pips) "
            "VALUES (?, ?, ?)",
            (txn_id, "1.09750", "20.0"),
        )
        conn.commit()
        conn.close()

        result = runner.invoke(app, ["journal"])
        assert result.exit_code == 0, result.output
        assert "SL 1.09750  Trail 20.0p" in result.output

    def test_plan_marks_atr_stop(self, journal_db: Path) -> None:
        """An ATR-based stop shows its multiple next to the SL price."""
        conn = sqlite3.connect(str(journal_db))
        txn_id = conn.execute(
            "SELECT id FROM transactions WHERE oanda_id = '1001'"
        ).fetchone()[0]
        conn.execute(
            "INSERT INTO trade_plans "
            "(transaction_id, sl_price, atr_pips, sl_atr_multiple) "
            "VALUES (?, ?, ?, ?)",
            (txn_id, "1.09260", "50.0", "1.5"),
        )
        conn.commit()
        conn.close()

        result = runner.invoke(app, ["journal"])
        assert result.exit_code == 0, result.output
        assert "SL 1.09260 (1.5× ATR)" in result.output

    def test_plan_not_shown_when_absent(self, journal_db: Path) -> None:
        """Transactions without a plan must not show a 'Plan:' line."""
        result = runner.invoke(app, ["journal"])
        assert "Plan:" not in result.output

    def test_auto_sync_ingested_count_shown(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """When auto-sync brings in new rows, the count is printed to stdout."""
        path = tmp_path / "auto_sync.db"
        monkeypatch.setenv("FRMJ_DB_PATH", str(path))
        monkeypatch.setenv("OANDA_API_TOKEN", "test-token-123")
        conn = get_db(path=path)
        set_config(conn, "account_id", "acct-1")
        conn.close()
        new_row = _row("9001")
        monkeypatch.setattr(
            "frmj.cli.journal.get_client",
            lambda conn, account_name=None: FakeClient(
                account_id="acct-1", responses=[[new_row]]
            ),
        )
        result = runner.invoke(app, ["journal"])
        assert result.exit_code == 0, result.output
        assert "[sync] +1" in result.output
        assert "9001" in result.output

    def test_auto_sync_failure_still_shows_journal(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Existing journal data is displayed even when auto-sync cannot run."""
        path = tmp_path / "fail_sync.db"
        monkeypatch.setenv("FRMJ_DB_PATH", str(path))
        monkeypatch.delenv("OANDA_API_TOKEN", raising=False)
        conn = get_db(path=path)
        conn.execute(
            "INSERT INTO transactions (oanda_id, account_id, type, time, raw_json) "
            "VALUES ('777', 'acct-1', 'ORDER_FILL', '2026-04-25T12:00:00.000000Z', '{}')"
        )
        conn.commit()
        conn.close()
        result = runner.invoke(app, ["journal"])
        assert result.exit_code == 0, result.output
        assert "777" in result.output

    def test_auto_sync_non_runtime_error_shows_warning(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A non-RuntimeError raised during auto-sync is caught by the
        generic handler and surfaces as a warning, not a crash."""

        class ExplodingClient:
            account_id = "acct-1"

            def get_transactions_since(self, from_id: str | None = None) -> list:
                raise ValueError("unexpected sync failure")

        path = tmp_path / "explode_sync.db"
        monkeypatch.setenv("FRMJ_DB_PATH", str(path))
        monkeypatch.setenv("OANDA_API_TOKEN", "test-token-123")
        conn = get_db(path=path)
        set_config(conn, "account_id", "acct-1")
        conn.close()
        monkeypatch.setattr(
            "frmj.cli.journal.get_client",
            lambda conn, account_name=None: ExplodingClient(),
        )
        result = runner.invoke(app, ["journal"])
        assert result.exit_code == 0, result.output
        assert "[sync] Warning: sync failed" in result.output + result.stderr

    def test_pl_shown_for_closing_order_fill(self, journal_db: Path) -> None:
        """A closing ORDER_FILL (non-zero pl) shows the realised P/L amount."""
        conn = sqlite3.connect(str(journal_db))
        conn.execute(
            "UPDATE transactions SET raw_json = ? WHERE oanda_id = '1001'",
            ('{"instrument":"EUR_USD","units":"1000","pl":"45.23"}',),
        )
        conn.commit()
        conn.close()
        result = runner.invoke(app, ["journal"])
        assert result.exit_code == 0, result.output
        assert "45.23" in result.output

    def test_pl_not_shown_for_opening_order_fill(self, journal_db: Path) -> None:
        """An opening ORDER_FILL (pl == 0) shows no P/L amount."""
        result = runner.invoke(app, ["journal"])
        assert result.exit_code == 0, result.output
        # Seeded transactions have no pl / pl="0"; no dollar amounts in output.
        assert "$" not in result.output

    def test_pl_negative_shown_for_losing_trade(self, journal_db: Path) -> None:
        """A losing closing fill (negative pl) shows the negative P/L amount."""
        conn = sqlite3.connect(str(journal_db))
        conn.execute(
            "UPDATE transactions SET raw_json = ? WHERE oanda_id = '1002'",
            ('{"instrument":"GBP_USD","units":"-2000","pl":"-18.40"}',),
        )
        conn.commit()
        conn.close()
        result = runner.invoke(app, ["journal"])
        assert result.exit_code == 0, result.output
        assert "18.40" in result.output

    def test_every_line_fits_80_columns(self, journal_db: Path) -> None:
        """A wide closing fill with P/L and a plan still fits an 80-column
        terminal: the details go on their own line under the header."""
        conn = sqlite3.connect(str(journal_db))
        conn.execute(
            "UPDATE transactions SET raw_json = ? WHERE oanda_id = '1002'",
            (
                '{"instrument":"GBP_USD","units":"-1250000","price":"1.33765",'
                '"reason":"STOP_LOSS_ORDER","pl":"-12345.67"}',
            ),
        )
        conn.commit()
        conn.close()

        result = runner.invoke(app, ["journal"], env={"COLUMNS": "80"})
        assert result.exit_code == 0, result.output
        entry = _entry(result.output, "1002").splitlines()
        assert entry[0].endswith("ORDER_FILL")
        assert "GBP_USD SL SELL 1,250,000 units @ 1.33765  P/L -$12,345.67" in entry[1]
        assert all(len(line) <= 80 for line in result.output.splitlines())

    def test_blank_line_separates_groups_of_nearby_transactions(
        self, journal_db: Path
    ) -> None:
        """Transactions within a couple of seconds (a trade's order, fill,
        and TP order) form one block; a blank line starts the next block."""
        conn = sqlite3.connect(str(journal_db))
        # 1004 and 1005 land within 2s of each other (and of a 1006 TP order),
        # while the rest stay an hour apart.
        conn.execute(
            "UPDATE transactions SET time = '2026-04-25T15:00:01.900000Z'"
            " WHERE oanda_id = '1005'"
        )
        conn.execute(
            "UPDATE transactions SET time = '2026-04-25T15:00:00.100000Z'"
            " WHERE oanda_id = '1004'"
        )
        conn.execute(
            "INSERT INTO transactions (oanda_id, account_id, type, time, raw_json)"
            " VALUES ('1006', 'acct-1', 'TAKE_PROFIT_ORDER',"
            " '2026-04-25T15:00:02.000000Z', '{}')"
        )
        conn.commit()
        conn.close()

        result = runner.invoke(app, ["journal"])
        assert result.exit_code == 0, result.output
        # Collapse each block to its IDs, splitting on blank lines.
        blocks = [
            [ln.split()[0] for ln in block.splitlines() if ln.startswith("#")]
            for block in result.output.strip().split("\n\n")
        ]
        assert blocks == [
            ["#1006", "#1005", "#1004"],
            ["#1003"],
            ["#1002"],
            ["#1001"],
        ]

    def test_time_column_aligns_across_id_lengths(self, journal_db: Path) -> None:
        """IDs of different lengths are padded so the timestamps line up."""
        conn = sqlite3.connect(str(journal_db))
        conn.execute("UPDATE transactions SET oanda_id = '7' WHERE oanda_id = '1001'")
        conn.commit()
        conn.close()

        result = runner.invoke(app, ["journal"])
        assert result.exit_code == 0, result.output
        headers = [ln for ln in result.output.splitlines() if ln.startswith("#")]
        assert len({ln.index("2026-") for ln in headers}) == 1

    def test_long_note_wraps_with_hanging_indent(self, journal_db: Path) -> None:
        """A note longer than the terminal wraps, continuing under its text."""
        body = " ".join(["word"] * 40)
        runner.invoke(app, ["note", "1001", body])

        result = runner.invoke(app, ["journal"], env={"COLUMNS": "60"})
        assert result.exit_code == 0, result.output
        entry = _entry(result.output, "1001").splitlines()
        note_lines = entry[entry.index(next(ln for ln in entry if "Note:" in ln)) :]
        assert len(note_lines) > 1
        assert all(len(ln) <= 60 for ln in note_lines)
        # Continuation lines start where the note text starts.
        text_col = note_lines[0].index("word")
        assert all(ln.index("word") == text_col for ln in note_lines[1:])
        assert " ".join(ln.strip() for ln in note_lines).endswith(body)

    def test_daily_financing_amount_shown(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """DAILY_FINANCING rows display the financing amount."""
        path = tmp_path / "fin_test.db"
        monkeypatch.setenv("FRMJ_DB_PATH", str(path))
        monkeypatch.setenv("OANDA_API_TOKEN", "test-token-123")
        monkeypatch.setattr(
            "frmj.cli.journal.get_client",
            lambda conn, account_name=None: FakeClient(
                account_id="acct-1", responses=[[]]
            ),
        )
        conn = get_db(path=path)
        set_config(conn, "account_id", "acct-1")
        conn.execute(
            "INSERT INTO transactions (oanda_id, account_id, type, time, raw_json) "
            "VALUES ('5001', 'acct-1', 'DAILY_FINANCING', "
            "'2026-04-25T22:00:00.000000Z', "
            '\'{"financing":"-3.50"}\')'
        )
        conn.commit()
        conn.close()
        result = runner.invoke(app, ["journal"])
        assert result.exit_code == 0, result.output
        assert "3.50" in result.output

    def test_daily_financing_child_shows_instrument(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Per-instrument DAILY_FINANCING children show instrument and amount."""
        path = tmp_path / "fin_child.db"
        monkeypatch.setenv("FRMJ_DB_PATH", str(path))
        monkeypatch.setenv("OANDA_API_TOKEN", "test-token-123")
        monkeypatch.setattr(
            "frmj.cli.journal.get_client",
            lambda conn, account_name=None: FakeClient(
                account_id="acct-1", responses=[[]]
            ),
        )
        conn = get_db(path=path)
        set_config(conn, "account_id", "acct-1")
        conn.execute(
            "INSERT INTO transactions (oanda_id, account_id, type, time, raw_json) "
            "VALUES ('5002', 'acct-1', 'DAILY_FINANCING', "
            "'2026-04-25T22:00:00.000000Z', "
            '\'{"instrument":"EUR_USD","amount":"-1.25"}\')'
        )
        conn.commit()
        conn.close()
        result = runner.invoke(app, ["journal"])
        assert result.exit_code == 0, result.output
        assert "EUR_USD" in result.output
        assert "1.25" in result.output

    def test_daily_financing_invalid_amount_handled_gracefully(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """DAILY_FINANCING rows with a non-numeric amount are displayed without
        a P/L figure — the ``except Exception: pass`` block suppresses the error."""
        path = tmp_path / "fin_bad.db"
        monkeypatch.setenv("FRMJ_DB_PATH", str(path))
        monkeypatch.setenv("OANDA_API_TOKEN", "test-token-123")
        monkeypatch.setattr(
            "frmj.cli.journal.get_client",
            lambda conn, account_name=None: FakeClient(
                account_id="acct-1", responses=[[]]
            ),
        )
        conn = get_db(path=path)
        set_config(conn, "account_id", "acct-1")
        conn.execute(
            "INSERT INTO transactions (oanda_id, account_id, type, time, raw_json) "
            "VALUES ('5099', 'acct-1', 'DAILY_FINANCING', "
            "'2026-04-25T22:00:00.000000Z', "
            '\'{"financing":"not-a-number"}\')'
        )
        conn.commit()
        conn.close()
        result = runner.invoke(app, ["journal"])
        assert result.exit_code == 0, result.output
        # The transaction row must appear; no crash despite the bad amount.
        assert "5099" in result.output

    def test_order_fill_invalid_units_handled_gracefully(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """ORDER_FILL rows with a non-numeric ``units`` field are displayed
        without instrument/direction detail — the ``except Exception: pass``
        block suppresses the error rather than crashing journal."""
        path = tmp_path / "fill_bad.db"
        monkeypatch.setenv("FRMJ_DB_PATH", str(path))
        monkeypatch.setenv("OANDA_API_TOKEN", "test-token-123")
        monkeypatch.setattr(
            "frmj.cli.journal.get_client",
            lambda conn, account_name=None: FakeClient(
                account_id="acct-1", responses=[[]]
            ),
        )
        conn = get_db(path=path)
        set_config(conn, "account_id", "acct-1")
        conn.execute(
            "INSERT INTO transactions (oanda_id, account_id, type, time, raw_json) "
            "VALUES ('5100', 'acct-1', 'ORDER_FILL', "
            "'2026-04-25T22:00:00.000000Z', "
            '\'{"instrument":"EUR_USD","units":"not-a-number"}\')'
        )
        conn.commit()
        conn.close()
        result = runner.invoke(app, ["journal"])
        assert result.exit_code == 0, result.output
        assert "5100" in result.output


# ---------------------------------------------------------------------------
# trade — confirmed execution path with TP/SL attachment
# ---------------------------------------------------------------------------


class TestJournalFiltering:
    """Tests for --instrument, --type, --since, and --with-notes filters."""

    @pytest.fixture()
    def filter_db(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
        path = tmp_path / "filter_test.db"
        monkeypatch.setenv("FRMJ_DB_PATH", str(path))
        monkeypatch.setenv("OANDA_API_TOKEN", "test-token-123")
        monkeypatch.setattr(
            "frmj.cli.journal.get_client",
            lambda conn, account_name=None: FakeClient(
                account_id="acct-1", responses=[[]]
            ),
        )
        conn = get_db(path=path)
        set_config(conn, "account_id", "acct-1")
        # Three fills: EUR_USD on Apr-25, GBP_USD on Apr-26, EUR_USD on Apr-27
        rows = [
            ("101", "2026-04-25T09:00:00Z", "EUR_USD"),
            ("102", "2026-04-26T10:00:00Z", "GBP_USD"),
            ("103", "2026-04-27T11:00:00Z", "EUR_USD"),
        ]
        raw_conn = sqlite3.connect(str(path))
        raw_conn.execute("PRAGMA foreign_keys = ON")
        for oid, ts, instr in rows:
            raw_conn.execute(
                "INSERT INTO transactions (oanda_id, account_id, type, time, raw_json)"
                " VALUES (?, 'acct-1', 'ORDER_FILL', ?, ?)",
                (oid, ts, json.dumps({"instrument": instr, "units": "10000"})),
            )
        # One DAILY_FINANCING row
        raw_conn.execute(
            "INSERT INTO transactions (oanda_id, account_id, type, time, raw_json)"
            " VALUES ('200', 'acct-1', 'DAILY_FINANCING', '2026-04-25T22:00:00Z',"
            ' \'{"financing":"-1.50"}\')'
        )
        raw_conn.commit()
        raw_conn.close()
        return path

    def test_filter_by_instrument_shows_only_matching(self, filter_db: Path) -> None:
        result = runner.invoke(app, ["journal", "--instrument", "EUR_USD"])
        assert result.exit_code == 0, result.output
        assert "101" in result.output
        assert "103" in result.output
        assert "102" not in result.output  # GBP_USD row excluded

    def test_filter_by_instrument_shows_filter_label(self, filter_db: Path) -> None:
        result = runner.invoke(app, ["journal", "--instrument", "EUR_USD"])
        assert "instrument=EUR_USD" in result.output

    def test_filter_by_type_shows_only_matching(self, filter_db: Path) -> None:
        result = runner.invoke(app, ["journal", "--type", "DAILY_FINANCING"])
        assert result.exit_code == 0, result.output
        assert "200" in result.output
        assert "101" not in result.output  # ORDER_FILL excluded

    def test_filter_by_type_shows_filter_label(self, filter_db: Path) -> None:
        result = runner.invoke(app, ["journal", "--type", "ORDER_FILL"])
        assert "type=ORDER_FILL" in result.output

    def test_filter_since_excludes_earlier_rows(self, filter_db: Path) -> None:
        result = runner.invoke(app, ["journal", "--since", "2026-04-26"])
        assert result.exit_code == 0, result.output
        assert "102" in result.output
        assert "103" in result.output
        assert "101" not in result.output  # Apr-25 before cutoff

    def test_filter_since_shows_filter_label(self, filter_db: Path) -> None:
        result = runner.invoke(app, ["journal", "--since", "2026-04-26"])
        assert "since=2026-04-26" in result.output

    def test_filter_with_notes_shows_only_annotated(self, filter_db: Path) -> None:
        # Attach a note to row 102
        conn = sqlite3.connect(str(filter_db))
        txn_id = conn.execute(
            "SELECT id FROM transactions WHERE oanda_id = '102'"
        ).fetchone()[0]
        conn.execute(
            "INSERT INTO notes (transaction_id, body) VALUES (?, 'test note')",
            (txn_id,),
        )
        conn.commit()
        conn.close()

        result = runner.invoke(app, ["journal", "--with-notes"])
        assert result.exit_code == 0, result.output
        assert "102" in result.output
        assert "101" not in result.output
        assert "103" not in result.output

    def test_filter_with_notes_label_shown(self, filter_db: Path) -> None:
        result = runner.invoke(app, ["journal", "--with-notes"])
        assert "with-notes" in result.output

    def test_combined_filters(self, filter_db: Path) -> None:
        """--instrument + --since together narrow results to intersection."""
        result = runner.invoke(
            app,
            ["journal", "--instrument", "EUR_USD", "--since", "2026-04-26"],
        )
        assert result.exit_code == 0, result.output
        assert "103" in result.output  # EUR_USD on Apr-27 ✓
        assert "101" not in result.output  # EUR_USD on Apr-25 before since
        assert "102" not in result.output  # GBP_USD excluded by instrument

    def test_no_matching_rows_shows_no_transactions_message(
        self, filter_db: Path
    ) -> None:
        result = runner.invoke(app, ["journal", "--instrument", "USD_JPY"])
        assert result.exit_code == 0, result.output
        assert "No transactions" in result.output

    def test_n_still_limits_after_filter(self, filter_db: Path) -> None:
        """--number 1 with matching rows returns only the most recent match."""
        result = runner.invoke(
            app, ["journal", "--instrument", "EUR_USD", "--number", "1"]
        )
        assert result.exit_code == 0, result.output
        assert "103" in result.output  # most recent EUR_USD
        assert "101" not in result.output


class TestJournalAccountScope:
    """Journal defaults to the active account; ``--all-accounts`` widens it."""

    @pytest.fixture()
    def scope_db(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
        """Two accounts with one fill each; ``main`` (acct-1) is active."""
        path = tmp_path / "scope_test.db"
        monkeypatch.setenv("FRMJ_DB_PATH", str(path))
        monkeypatch.setenv("OANDA_API_TOKEN", "test-token-123")
        # Auto-sync is a no-op so only the seeded rows are shown.
        monkeypatch.setattr(
            "frmj.cli.journal.get_client",
            lambda conn, account_name=None: FakeClient(
                account_id="acct-1", responses=[[]]
            ),
        )
        conn = get_db(path=path)
        add_account(conn, "main", "acct-1", is_practice=True)
        add_account(conn, "other", "acct-2", is_practice=True)
        set_active_account(conn, "main")
        conn.close()
        _seed_transaction(path, oanda_id="111", account_id="acct-1")
        _seed_transaction(path, oanda_id="222", account_id="acct-2")
        return path

    def test_default_shows_only_active_account(self, scope_db: Path) -> None:
        result = runner.invoke(app, ["journal"])
        assert result.exit_code == 0, result.output
        assert "111" in result.output
        assert "222" not in result.output

    def test_default_shows_account_filter_label(self, scope_db: Path) -> None:
        result = runner.invoke(app, ["journal"])
        assert "account=main" in result.output

    def test_follows_active_account_switch(self, scope_db: Path) -> None:
        conn = get_db(path=scope_db)
        set_active_account(conn, "other")
        conn.close()
        result = runner.invoke(app, ["journal"])
        assert result.exit_code == 0, result.output
        assert "222" in result.output
        assert "111" not in result.output

    @pytest.mark.parametrize("flag", ["--all-accounts", "-A"])
    def test_all_accounts_flag_shows_every_account(
        self, scope_db: Path, flag: str
    ) -> None:
        result = runner.invoke(app, ["journal", flag])
        assert result.exit_code == 0, result.output
        assert "111" in result.output
        assert "222" in result.output
        assert "account=" not in result.output

    def test_no_active_account_shows_everything(self, scope_db: Path) -> None:
        conn = get_db(path=scope_db)
        conn.execute("DELETE FROM config WHERE key = 'active_account'")
        conn.commit()
        conn.close()
        result = runner.invoke(app, ["journal"])
        assert result.exit_code == 0, result.output
        assert "111" in result.output
        assert "222" in result.output

    def test_all_accounts_labels_rows_with_account_name(self, scope_db: Path) -> None:
        result = runner.invoke(app, ["journal", "--all-accounts"])
        assert result.exit_code == 0, result.output
        lines = result.output.splitlines()
        assert any("#111" in ln and "main" in ln for ln in lines)
        assert any("#222" in ln and "other" in ln for ln in lines)

    def test_scoped_view_has_no_account_column(self, scope_db: Path) -> None:
        result = runner.invoke(app, ["journal"])
        row = next(ln for ln in result.output.splitlines() if "#111" in ln)
        assert "main" not in row

    def test_all_accounts_orders_by_time_across_accounts(self, scope_db: Path) -> None:
        """Per-account IDs overlap, so the merged list must sort by time."""
        # #999 has the largest ID but the oldest timestamp, so ID ordering
        # would put it first and time ordering puts it last.
        conn = sqlite3.connect(str(scope_db))
        conn.execute(
            "INSERT INTO transactions (oanda_id, account_id, type, time, raw_json)"
            " VALUES ('999', 'acct-2', 'ORDER_FILL', '2026-01-01T00:00:00Z', '{}')"
        )
        conn.commit()
        conn.close()
        result = runner.invoke(app, ["journal", "--all-accounts"])
        ids = [ln.split()[0] for ln in result.output.splitlines() if ln.startswith("#")]
        assert ids[-1] == "#999"

    @pytest.mark.parametrize("flag", ["--account", "-a"])
    def test_account_option_shows_only_named_account(
        self, scope_db: Path, flag: str
    ) -> None:
        """--account overrides the active account without switching it."""
        result = runner.invoke(app, ["journal", flag, "other"])
        assert result.exit_code == 0, result.output
        assert "222" in result.output
        assert "111" not in result.output
        assert "account=other" in result.output
        # The active account is untouched.
        conn = get_db(path=scope_db)
        assert get_active_account_name(conn) == "main"
        conn.close()

    def test_account_option_syncs_named_account(
        self, scope_db: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The auto-sync targets the --account profile, not the active one."""
        requested: list[str | None] = []

        def _get_client(conn: object, account_name: str | None = None) -> object:
            requested.append(account_name)
            return FakeClient(account_id="acct-2", responses=[[]])

        monkeypatch.setattr("frmj.cli.journal.get_client", _get_client)
        result = runner.invoke(app, ["journal", "--account", "other"])
        assert result.exit_code == 0, result.output
        assert requested == ["other"]

    def test_default_syncs_only_active_account(
        self, scope_db: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Without --all-accounts, only the active account is synced."""
        requested: list[str | None] = []

        def _get_client(conn: object, account_name: str | None = None) -> object:
            requested.append(account_name)
            return FakeClient(account_id="acct-1", responses=[[]])

        monkeypatch.setattr("frmj.cli.journal.get_client", _get_client)
        result = runner.invoke(app, ["journal"])
        assert result.exit_code == 0, result.output
        assert requested == [None]

    def test_all_accounts_syncs_every_account(
        self, scope_db: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """--all-accounts syncs each configured account, not just the active one."""
        requested: list[str | None] = []

        def _get_client(conn: object, account_name: str | None = None) -> object:
            requested.append(account_name)
            account_id = "acct-2" if account_name == "other" else "acct-1"
            return FakeClient(account_id=account_id, responses=[[]])

        monkeypatch.setattr("frmj.cli.journal.get_client", _get_client)
        result = runner.invoke(app, ["journal", "--all-accounts"])
        assert result.exit_code == 0, result.output
        assert requested == ["main", "other"]

    def test_no_active_account_syncs_every_account(
        self, scope_db: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """With no active account the report covers everything, so syncs everything."""
        conn = get_db(path=scope_db)
        conn.execute("DELETE FROM config WHERE key = 'active_account'")
        conn.commit()
        conn.close()
        requested: list[str | None] = []

        def _get_client(conn: object, account_name: str | None = None) -> object:
            requested.append(account_name)
            return FakeClient(account_id="acct-1", responses=[[]])

        monkeypatch.setattr("frmj.cli.journal.get_client", _get_client)
        result = runner.invoke(app, ["journal"])
        assert result.exit_code == 0, result.output
        assert requested == ["main", "other"]

    def test_all_accounts_sync_labels_lines_and_survives_failure(
        self, scope_db: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """One account failing to sync is reported by name; the others still
        sync, and each ingest line names its account."""

        def _get_client(conn: object, account_name: str | None = None) -> object:
            if account_name == "main":
                raise RuntimeError("No API token found for the practice environment.")
            return FakeClient(account_id="acct-2", responses=[[_row("900", "acct-2")]])

        monkeypatch.setattr("frmj.cli.journal.get_client", _get_client)
        result = runner.invoke(app, ["journal", "--all-accounts"])
        assert result.exit_code == 0, result.output
        output = result.output + result.stderr
        assert "[sync] Warning [main]: No API token found" in output
        assert "[sync] other: +1 transactions" in output

    def test_account_option_works_without_active_account(self, scope_db: Path) -> None:
        conn = get_db(path=scope_db)
        conn.execute("DELETE FROM config WHERE key = 'active_account'")
        conn.commit()
        conn.close()
        result = runner.invoke(app, ["journal", "--account", "main"])
        assert result.exit_code == 0, result.output
        assert "111" in result.output
        assert "222" not in result.output

    def test_unknown_account_exits_1(self, scope_db: Path) -> None:
        """A typo in --account fails instead of widening to every account."""
        result = runner.invoke(app, ["journal", "--account", "ghost"])
        assert result.exit_code == 1
        assert "No account named 'ghost'" in result.output + result.stderr
        assert "111" not in result.output

    def test_account_with_all_accounts_exits_1(self, scope_db: Path) -> None:
        result = runner.invoke(app, ["journal", "--account", "other", "--all-accounts"])
        assert result.exit_code == 1
        assert "cannot be used together" in result.output + result.stderr

    def test_all_accounts_unknown_account_falls_back_to_raw_id(
        self, scope_db: Path
    ) -> None:
        _seed_transaction(scope_db, oanda_id="333", account_id="acct-gone")
        result = runner.invoke(app, ["journal", "--all-accounts"])
        row = next(ln for ln in result.output.splitlines() if "#333" in ln)
        assert "acct-gone" in row


class TestNoteTagAccountScope:
    """``note``/``tag`` resolve Oanda IDs within the active account."""

    @pytest.fixture()
    def shared_id_db(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
        """Two accounts that both have a transaction #5; ``main`` is active."""
        path = tmp_path / "shared_id.db"
        monkeypatch.setenv("FRMJ_DB_PATH", str(path))
        conn = get_db(path=path)
        add_account(conn, "main", "acct-1", is_practice=True)
        add_account(conn, "other", "acct-2", is_practice=True)
        set_active_account(conn, "main")
        conn.close()
        _seed_transaction(path, oanda_id="5", account_id="acct-1")
        _seed_transaction(path, oanda_id="5", account_id="acct-2")
        _seed_transaction(path, oanda_id="77", account_id="acct-2")
        return path

    @staticmethod
    def _owner(path: Path, table: str) -> list[str]:
        """Return the account_id of every transaction referenced by *table*."""
        conn = sqlite3.connect(str(path))
        rows = conn.execute(
            f"SELECT t.account_id FROM {table} x "
            "JOIN transactions t ON t.id = x.transaction_id"
        ).fetchall()
        conn.close()
        return [r[0] for r in rows]

    def test_note_attaches_to_active_accounts_transaction(
        self, shared_id_db: Path
    ) -> None:
        result = runner.invoke(app, ["note", "5", "scoped"])
        assert result.exit_code == 0, result.output
        assert self._owner(shared_id_db, "notes") == ["acct-1"]

    def test_tag_attaches_to_active_accounts_transaction(
        self, shared_id_db: Path
    ) -> None:
        result = runner.invoke(app, ["tag", "5", "breakout"])
        assert result.exit_code == 0, result.output
        assert self._owner(shared_id_db, "tags") == ["acct-1"]

    def test_follows_active_account_switch(self, shared_id_db: Path) -> None:
        conn = get_db(path=shared_id_db)
        set_active_account(conn, "other")
        conn.close()
        runner.invoke(app, ["note", "5", "scoped"])
        assert self._owner(shared_id_db, "notes") == ["acct-2"]

    def test_id_only_in_other_account_is_not_found(self, shared_id_db: Path) -> None:
        result = runner.invoke(app, ["note", "77", "wrong account"])
        assert result.exit_code == 1
        assert "account 'main'" in result.output

    def test_ambiguous_id_without_active_account_exits_1(
        self, shared_id_db: Path
    ) -> None:
        conn = get_db(path=shared_id_db)
        conn.execute("DELETE FROM config WHERE key = 'active_account'")
        conn.commit()
        conn.close()
        result = runner.invoke(app, ["tag", "5", "breakout"])
        assert result.exit_code == 1
        assert "2 accounts" in result.output
        assert self._owner(shared_id_db, "tags") == []

    def test_unique_id_without_active_account_succeeds(
        self, shared_id_db: Path
    ) -> None:
        conn = get_db(path=shared_id_db)
        conn.execute("DELETE FROM config WHERE key = 'active_account'")
        conn.commit()
        conn.close()
        result = runner.invoke(app, ["note", "77", "unique"])
        assert result.exit_code == 0, result.output
        assert self._owner(shared_id_db, "notes") == ["acct-2"]

    def test_completion_only_offers_active_accounts_ids(
        self, shared_id_db: Path
    ) -> None:
        assert _complete_oanda_id("") == ["5"]


# ---------------------------------------------------------------------------
# Instrument and price level on order, exit-order, and cancel rows
# ---------------------------------------------------------------------------


class TestJournalOrderDetails:
    """Every instrument-bound row shows its instrument and price level, even
    types whose JSON names only a trade or an order (looked up locally)."""

    #: A trade as Oanda records it: market order 10 fills as 11 (trade 11),
    #: a TP is attached (12), then replaced (cancel 13, new TP 14); a
    #: trailing stop (15) follows, and the trade is closed by hand (16, 17).
    _ROWS: list[tuple[str, str, str]] = [
        (
            "10",
            "MARKET_ORDER",
            '{"instrument":"EUR_USD","units":"-1000",'
            '"takeProfitOnFill":{"price":"1.07000"}}',
        ),
        (
            "11",
            "ORDER_FILL",
            '{"orderID":"10","instrument":"EUR_USD","units":"-1000",'
            '"price":"1.08542","reason":"MARKET_ORDER"}',
        ),
        ("12", "TAKE_PROFIT_ORDER", '{"tradeID":"11","price":"1.08000"}'),
        ("13", "ORDER_CANCEL", '{"orderID":"12","reason":"CLIENT_REQUEST_REPLACED"}'),
        ("14", "TAKE_PROFIT_ORDER", '{"tradeID":"11","price":"1.07900"}'),
        ("15", "TRAILING_STOP_LOSS_ORDER", '{"tradeID":"11","distance":"0.00250"}'),
        (
            "16",
            "MARKET_ORDER",
            '{"instrument":"EUR_USD","units":"1000",'
            '"tradeClose":{"tradeID":"11","units":"ALL"}}',
        ),
        (
            "17",
            "ORDER_FILL",
            '{"orderID":"16","instrument":"EUR_USD","units":"1000",'
            '"price":"1.08100","reason":"MARKET_ORDER_TRADE_CLOSE"}',
        ),
        ("18", "STOP_LOSS_ORDER", '{"tradeID":"999","price":"1.20000"}'),
        ("19", "TRANSFER_FUNDS", '{"amount":"100000"}'),
        (
            "20",
            "DAILY_FINANCING",
            '{"financing":"-4.00","positionFinancings":['
            '{"instrument":"EUR_USD"},{"instrument":"GBP_USD"},'
            '{"instrument":"USD_JPY"},{"instrument":"AUD_USD"},'
            '{"instrument":"NZD_USD"}]}',
        ),
    ]

    @pytest.fixture()
    def orders_db(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
        path = tmp_path / "orders_test.db"
        monkeypatch.setenv("FRMJ_DB_PATH", str(path))
        monkeypatch.setenv("OANDA_API_TOKEN", "test-token-123")
        # Auto-sync is a no-op so only the seeded rows are shown.
        monkeypatch.setattr(
            "frmj.cli.journal.get_client",
            lambda conn, account_name=None: FakeClient(
                account_id="acct-1", responses=[[]]
            ),
        )
        conn = get_db(path=path)
        set_config(conn, "account_id", "acct-1")
        # One row a minute apart, in Oanda ID order.
        for i, (oanda_id, txn_type, raw) in enumerate(self._ROWS):
            conn.execute(
                "INSERT INTO transactions (oanda_id, account_id, type, time, raw_json)"
                " VALUES (?, 'acct-1', ?, ?, ?)",
                (oanda_id, txn_type, f"2026-04-25T12:{i:02d}:00.000000Z", raw),
            )
        conn.commit()
        conn.close()
        return path

    def _output(self) -> str:
        result = runner.invoke(app, ["journal"], env={"COLUMNS": "80"})
        assert result.exit_code == 0, result.output
        return result.output

    def test_market_order_shows_fill_price_and_on_fill_tp(
        self, orders_db: Path
    ) -> None:
        """A market order has no price of its own: its fill's is shown."""
        entry = _entry(self._output(), "10")
        assert "EUR_USD SELL 1,000 units @ 1.08542  TP 1.07000" in entry

    def test_closing_market_order_names_the_trade(self, orders_db: Path) -> None:
        entry = _entry(self._output(), "16")
        assert "EUR_USD BUY 1,000 units @ 1.08100  close #11" in entry

    def test_take_profit_order_shows_trades_instrument_and_price(
        self, orders_db: Path
    ) -> None:
        assert "EUR_USD TP @ 1.07900  trade #11" in _entry(self._output(), "14")

    def test_trailing_stop_order_shows_distance(self, orders_db: Path) -> None:
        entry = _entry(self._output(), "15")
        assert "EUR_USD TS 0.00250 behind  trade #11" in entry

    def test_cancel_describes_the_cancelled_order(self, orders_db: Path) -> None:
        assert "EUR_USD TP @ 1.08000  order #12" in _entry(self._output(), "13")

    def test_exit_order_for_unsynced_trade_still_shows_price(
        self, orders_db: Path
    ) -> None:
        """Without the trade's fill locally, the instrument is unknown but
        the order's own price still shows."""
        assert "    SL @ 1.20000  trade #999" in _entry(self._output(), "18")

    def test_account_level_event_stays_header_only(self, orders_db: Path) -> None:
        entry = _entry(self._output(), "19").splitlines()
        assert len(entry) == 1 and entry[0].endswith("TRANSFER_FUNDS")

    def test_daily_financing_parent_lists_its_instruments(
        self, orders_db: Path
    ) -> None:
        """Past three instruments the rest are counted, to stay narrow."""
        entry = _entry(self._output(), "20")
        assert "EUR_USD, GBP_USD, USD_JPY +2  Financing -$4.00" in entry

    def test_every_line_fits_80_columns(self, orders_db: Path) -> None:
        assert all(len(line) <= 80 for line in self._output().splitlines())
