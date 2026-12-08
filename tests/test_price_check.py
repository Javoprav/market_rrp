from contextlib import closing, redirect_stderr, redirect_stdout
from io import StringIO
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import Mock, call, patch

import main
from market_api import MarketError
from price_status import check_price


SKU = "FL70ES_x2_CN7022"
BUSINESS = 729212


class PriceCheckTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.directory = Path(directory.name)
        self.journal = self.directory / "state #729212.sqlite3"

    def api(self, price=293):
        client = Mock()
        client.prices.return_value = {SKU: {"value": price, "currencyId": "RUR"}}
        return client

    def create_journal(self, *, feedback=False):
        with closing(sqlite3.connect(self.journal)) as db, db:
            db.executescript("""
                CREATE TABLE writes (
                    id INTEGER PRIMARY KEY, sku TEXT NOT NULL, old_price TEXT NOT NULL,
                    new_price INTEGER NOT NULL, display TEXT NOT NULL, sent REAL NOT NULL,
                    status TEXT NOT NULL, message TEXT NOT NULL DEFAULT ''
                );
            """)
            db.executemany("""
                INSERT INTO writes (sku, old_price, new_price, display, sent, status)
                VALUES (?, ?, ?, ?, ?, 'accepted')
            """, [(SKU, "235", 261, "221", 1740000000), (SKU, "261", 293, "253", 1740000600)])
            if feedback:
                db.executescript("""
                    CREATE TABLE price_feedback (
                        write_id INTEGER PRIMARY KEY, observed_at REAL NOT NULL,
                        display_after TEXT NOT NULL
                    );
                    INSERT INTO price_feedback VALUES (1, 1740000300, '229'), (2, 1740000700, '271');
                """)

    def capture(self, api):
        output = StringIO()
        with redirect_stdout(output):
            check_price(api, BUSINESS, self.journal, SKU)
        return output.getvalue()

    def test_check_uses_only_base_price_and_shows_observation_for_latest_write(self):
        self.create_journal(feedback=True)
        before = self.journal.read_bytes()
        api = self.api()

        result = self.capture(api)

        self.assertIn(SKU, result)
        self.assertIn("293", result)
        self.assertIn("271", result)
        self.assertNotIn("229", result)
        self.assertEqual(api.mock_calls, [call.prices([SKU])])
        self.assertEqual(self.journal.read_bytes(), before)

    def test_check_reads_legacy_journal_and_tolerates_absent_journal(self):
        api = self.api(305)
        self.assertIn("305", self.capture(api))
        self.assertFalse(self.journal.exists())
        self.create_journal()
        before = self.journal.read_bytes()

        result = self.capture(api)

        self.assertIn("305", result)
        self.assertIn("293", result)
        self.assertEqual(self.journal.read_bytes(), before)

    def test_check_fails_for_unavailable_or_incompatible_live_value(self):
        for prices in ({}, {SKU: {"value": 0, "currencyId": "RUR"}},
                       {SKU: {"value": 293, "currencyId": "USD"}}):
            with self.subTest(prices=prices):
                api = Mock()
                api.prices.return_value = prices
                with self.assertRaises(MarketError), redirect_stdout(StringIO()):
                    check_price(api, BUSINESS, self.journal, SKU)
                self.assertEqual(api.mock_calls, [call.prices([SKU])])

    def test_cli_bypasses_output_setup_and_publisher_lock(self):
        out = self.directory / "not-created"
        config = Mock(business=BUSINESS, out=out, publish=True)
        api = self.api()
        with patch("sys.argv", ["main.py", "--check-price", SKU]), \
             patch.object(main.Settings, "read", return_value=config), \
             patch.object(main, "Market", return_value=api), \
             patch.object(main, "single_instance") as lock, \
             patch.object(main, "State") as state, redirect_stdout(StringIO()):
            self.assertEqual(main.main(), 0)
        self.assertEqual(api.mock_calls, [call.prices([SKU])])
        lock.assert_not_called()
        state.assert_not_called()
        self.assertFalse(out.exists())

    def test_cli_rejects_price_check_with_other_modes(self):
        for mode in ("--apply", "--preview", "--offline"):
            with self.subTest(mode=mode), patch("sys.argv", ["main.py", "--check-price", SKU, mode]), \
                 self.assertRaises(SystemExit) as error, redirect_stderr(StringIO()):
                main.options()
            self.assertEqual(error.exception.code, 2)
