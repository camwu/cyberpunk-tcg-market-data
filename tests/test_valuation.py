"""
Automated unit tests for portfolio valuation and catalog matching.
"""

import json
import os
import sqlite3
import tempfile
import unittest
from pathlib import Path

from tracker.valuation import (
    calculate_portfolio_valuation,
    init_database,
    get_historical_market_price,
    load_price_catalog,
    match_collection_item,
    resolve_and_persist_baseline,
    migrate_card_metadata_rarities,
    ItemValuationContext,
)
from tracker.validation import CollectionValidationError
from tracker.report import format_rarity, RARITY_ICONS


class TestPortfolioValuation(unittest.TestCase):

    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.test_dir = Path(self.temp_dir.name)
        self.db_path = str(self.test_dir / "test_price_history.db")
        self.cache_dir = str(self.test_dir / "prices")
        os.makedirs(self.cache_dir, exist_ok=True)

    def tearDown(self):
        self.temp_dir.cleanup()

    def test_catalog_matching_with_root_print_number(self):
        # Create slim daily price cache
        daily_prices = {
            "date": "2026-09-13",
            "prices": {
                "101": {
                    "Normal": {"marketPrice": 2.50},
                    "Foil": {"marketPrice": 12.00},
                }
            }
        }
        with open(os.path.join(self.cache_dir, "2026-09-13.json"), "w", encoding="utf-8") as f:
            json.dump(daily_prices, f)

        # Create cards.json catalog with root-level printNumber (as produced by sync/scrape)
        cards_catalog = {
            "101": {
                "productId": 101,
                "name": "V - Corporate Exile",
                "cleanName": "V Corporate Exile",
                "groupId": 1000,
                "groupName": "Welcome to Night City - Beta",
                "printNumber": "006",
                "rarity": "Nova",
            }
        }
        with open(os.path.join(self.cache_dir, "cards.json"), "w", encoding="utf-8") as f:
            json.dump(cards_catalog, f)

        collection_rows = [
            {
                "name": "V - Corporate Exile",
                "expansion": "Welcome to Night City - Beta",
                "printNumber": "006",
                "finish": "Foil",
                "totalQtyOwned": 2,
                "price": 5.00,  # fallback acquisition price
            }
        ]

        # Valuation should match productId 101 Foil ($12.00) rather than falling back to $5.00
        res = calculate_portfolio_valuation(
            date_str="2026-09-13",
            collection_path="",
            cache_dir=self.cache_dir,
            db_path=self.db_path,
            force=True,
            collection_rows=collection_rows,
        )

        self.assertEqual(res["total_cards"], 2)
        self.assertEqual(res["unique_items"], 1)
        self.assertEqual(res["total_value"], 24.00)  # 2 * 12.00
        self.assertEqual(res["lifetime_dollar_gain"], 0.0)

    def test_establish_baseline_on_first_nonzero_price(self):
        # Day 1: Card has no market prices and fallback acquisition price is 0.00
        daily_prices_d1 = {
            "date": "2026-09-11",
            "prices": {
                "202": {}
            }
        }
        with open(os.path.join(self.cache_dir, "2026-09-11.json"), "w", encoding="utf-8") as f:
            json.dump(daily_prices_d1, f)

        cards_catalog = {
            "202": {
                "productId": 202,
                "name": "MT0D12 Flathead",
                "cleanName": "MT0D12 Flathead",
                "groupId": 2000,
                "groupName": "The Heist - Beta Starter Deck",
                "printNumber": "B015",
                "rarity": "Uncommon",
            }
        }
        with open(os.path.join(self.cache_dir, "cards.json"), "w", encoding="utf-8") as f:
            json.dump(cards_catalog, f)

        collection_rows = [
            {
                "name": "MT0D12 Flathead",
                "expansion": "The Heist - Beta Starter Deck",
                "printNumber": "B015",
                "finish": "Standard",
                "totalQtyOwned": 2,
                "price": 0.00,
            }
        ]

        # Run day 1 valuation
        res_d1 = calculate_portfolio_valuation(
            date_str="2026-09-11",
            collection_path="",
            cache_dir=self.cache_dir,
            db_path=self.db_path,
            force=True,
            collection_rows=collection_rows,
        )
        self.assertEqual(res_d1["total_value"], 0.0)
        self.assertEqual(res_d1["lifetime_dollar_gain"], 0.0)

        # Day 2: First real market price arrives ($4.34)
        daily_prices_d2 = {
            "date": "2026-09-13",
            "prices": {
                "202": {
                    "Normal": {"marketPrice": 4.34}
                }
            }
        }
        with open(os.path.join(self.cache_dir, "2026-09-13.json"), "w", encoding="utf-8") as f:
            json.dump(daily_prices_d2, f)

        res_d2 = calculate_portfolio_valuation(
            date_str="2026-09-13",
            collection_path="",
            cache_dir=self.cache_dir,
            db_path=self.db_path,
            force=True,
            collection_rows=collection_rows,
        )
        # Total value is 2 * 4.34 = 8.68
        self.assertEqual(res_d2["total_value"], 8.68)
        # Lifetime gain should establish baseline at 4.34 and remain 0.00, NOT +8.68 pure profit
        self.assertEqual(res_d2["lifetime_dollar_gain"], 0.0)

    def test_sealed_product_valuation(self):
        # Daily price cache with both card and booster box
        daily_prices = {
            "date": "2026-09-11",
            "prices": {
                "101": {"Normal": {"marketPrice": 2.50}},
                "714346": {"Normal": {"marketPrice": 216.08}},
            }
        }
        with open(os.path.join(self.cache_dir, "2026-09-11.json"), "w", encoding="utf-8") as f:
            json.dump(daily_prices, f)

        cards_catalog = {
            "101": {
                "productId": 101,
                "name": "V - Corporate Exile",
                "groupName": "Welcome to Night City - Beta",
                "printNumber": "006",
                "rarity": "Nova",
            },
            "714346": {
                "productId": 714346,
                "name": "Welcome to Night City - Beta Booster Box",
                "groupName": "Welcome to Night City - Beta",
                "printNumber": None,
                "rarity": None,
            }
        }
        with open(os.path.join(self.cache_dir, "cards.json"), "w", encoding="utf-8") as f:
            json.dump(cards_catalog, f)

        collection_rows = [
            {
                "name": "V - Corporate Exile",
                "expansion": "Welcome to Night City - Beta",
                "printNumber": "006",
                "finish": "Standard",
                "totalQtyOwned": 2,
                "price": 0.0,
                "item_type": "Card",
            }
        ]

        sealed_rows = [
            {
                "productId": 714346,
                "name": "Welcome to Night City - Beta Booster Box",
                "expansion": "Welcome to Night City - Beta",
                "finish": "Standard",
                "totalQtyOwned": 1,
                "price": 0.0,
                "item_type": "Sealed",
            }
        ]

        res = calculate_portfolio_valuation(
            date_str="2026-09-11",
            collection_path="",
            cache_dir=self.cache_dir,
            db_path=self.db_path,
            force=True,
            collection_rows=collection_rows,
            sealed_rows=sealed_rows,
        )

        self.assertEqual(res["total_cards"], 2)
        self.assertEqual(res["total_sealed"], 1)
        self.assertEqual(res["unique_items"], 2)
        # 2 * 2.50 + 1 * 216.08 = 221.08
        self.assertEqual(res["total_value"], 221.08)

        # Verify database records
        import sqlite3
        conn = sqlite3.connect(self.db_path)
        cur = conn.cursor()
        cur.execute("SELECT item_type FROM card_metadata WHERE product_id = 714346")
        self.assertEqual(cur.fetchone()[0], "Sealed")

        cur.execute("SELECT item_type FROM card_metadata WHERE product_id = 101")
        self.assertEqual(cur.fetchone()[0], "Card")

        cur.execute("SELECT total_sealed, total_cards FROM portfolio_daily_summary WHERE date = '2026-09-11'")
        summary_row = cur.fetchone()
        self.assertEqual(summary_row[0], 1)
        self.assertEqual(summary_row[1], 2)
        conn.close()

    def test_calculate_portfolio_valuation_records_collection_updated_at(self):
        dummy_csv = str(self.test_dir / "test_collection_mtime.csv")
        with open(dummy_csv, "w", encoding="utf-8") as f:
            f.write("name,expansion,printNumber,finish,totalQtyOwned,notes\nJohnny Silverhand,Welcome to Night City - Beta,001,Standard,1,\n")

        daily_prices = {
            "date": "2026-09-15",
            "prices": {
                "101": {"Normal": {"marketPrice": 2.50}},
            }
        }
        with open(os.path.join(self.cache_dir, "2026-09-15.json"), "w", encoding="utf-8") as f:
            json.dump(daily_prices, f)

        calculate_portfolio_valuation(
            date_str="2026-09-15",
            collection_path=dummy_csv,
            cache_dir=self.cache_dir,
            db_path=self.db_path,
            force=True,
        )

        import sqlite3
        conn = sqlite3.connect(self.db_path)
        cur = conn.cursor()
        cur.execute("SELECT collection_updated_at FROM portfolio_daily_summary WHERE date = '2026-09-15'")
        row = cur.fetchone()
        conn.close()

        self.assertIsNotNone(row)
        self.assertIsNotNone(row[0])
        self.assertRegex(row[0], r"^\d{4}-\d{2}-\d{2} \d{2}:\d{2} (?:AM|PM)$")

    def test_calculate_portfolio_valuation_records_collection_source_default(self):
        dummy_csv = str(self.test_dir / "my_cards.csv")
        with open(dummy_csv, "w", encoding="utf-8") as f:
            f.write("name,expansion,printNumber,finish,totalQtyOwned,notes\nJohnny Silverhand,Welcome to Night City - Beta,001,Standard,1,\n")

        daily_prices = {
            "date": "2026-09-15",
            "prices": {
                "101": {"Normal": {"marketPrice": 2.50}},
            }
        }
        with open(os.path.join(self.cache_dir, "2026-09-15.json"), "w", encoding="utf-8") as f:
            json.dump(daily_prices, f)

        calculate_portfolio_valuation(
            date_str="2026-09-15",
            collection_path=dummy_csv,
            cache_dir=self.cache_dir,
            db_path=self.db_path,
            force=True,
        )

        import sqlite3
        conn = sqlite3.connect(self.db_path)
        cur = conn.cursor()
        cur.execute("SELECT collection_source FROM portfolio_daily_summary WHERE date = '2026-09-15'")
        row = cur.fetchone()
        conn.close()

        self.assertIsNotNone(row)
        self.assertEqual(row[0], "CSV (my_cards.csv)")

    def test_calculate_portfolio_valuation_records_explicit_collection_source(self):
        dummy_csv = str(self.test_dir / "my_cards.csv")
        with open(dummy_csv, "w", encoding="utf-8") as f:
            f.write("name,expansion,printNumber,finish,totalQtyOwned,notes\nJohnny Silverhand,Welcome to Night City - Beta,001,Standard,1,\n")

        daily_prices = {
            "date": "2026-09-15",
            "prices": {
                "101": {"Normal": {"marketPrice": 2.50}},
            }
        }
        with open(os.path.join(self.cache_dir, "2026-09-15.json"), "w", encoding="utf-8") as f:
            json.dump(daily_prices, f)

        calculate_portfolio_valuation(
            date_str="2026-09-15",
            collection_path=dummy_csv,
            cache_dir=self.cache_dir,
            db_path=self.db_path,
            force=True,
            collection_source="CardNexus API",
        )

        import sqlite3
        conn = sqlite3.connect(self.db_path)
        cur = conn.cursor()
        cur.execute("SELECT collection_source FROM portfolio_daily_summary WHERE date = '2026-09-15'")
        row = cur.fetchone()
        conn.close()

        self.assertIsNotNone(row)
        self.assertEqual(row[0], "CardNexus API")

    def test_sealed_product_honors_explicit_purchase_price(self):
        daily_prices = {
            "date": "2026-09-11",
            "prices": {
                "714346": {"Normal": {"marketPrice": 216.08}},
            }
        }
        with open(os.path.join(self.cache_dir, "2026-09-11.json"), "w", encoding="utf-8") as f:
            json.dump(daily_prices, f)

        cards_catalog = {
            "714346": {
                "productId": 714346,
                "name": "Welcome to Night City - Beta Booster Box",
                "groupName": "Welcome to Night City - Beta",
            }
        }
        with open(os.path.join(self.cache_dir, "cards.json"), "w", encoding="utf-8") as f:
            json.dump(cards_catalog, f)

        # User bought for $180.00 (below market price of 216.08)
        sealed_rows = [
            {
                "productId": 714346,
                "name": "Welcome to Night City - Beta Booster Box",
                "expansion": "Welcome to Night City - Beta",
                "finish": "Standard",
                "totalQtyOwned": 1,
                "price": 180.00,
                "acquisitionDate": "2026-09-11",
                "item_type": "Sealed",
            }
        ]

        res = calculate_portfolio_valuation(
            date_str="2026-09-11",
            collection_path="",
            cache_dir=self.cache_dir,
            db_path=self.db_path,
            force=True,
            collection_rows=[],
            sealed_rows=sealed_rows,
        )

        self.assertEqual(res["total_value"], 216.08)
        # Gain should be 216.08 - 180.00 = +36.08
        self.assertEqual(res["lifetime_dollar_gain"], 36.08)

    def test_sealed_product_subtype_iteration_fallback(self):
        # Product listed under non-standard subtype "Unopened"
        daily_prices = {
            "date": "2026-09-11",
            "prices": {
                "714346": {"Unopened": {"marketPrice": 220.00}},
            }
        }
        with open(os.path.join(self.cache_dir, "2026-09-11.json"), "w", encoding="utf-8") as f:
            json.dump(daily_prices, f)

        cards_catalog = {
            "714346": {
                "productId": 714346,
                "name": "Welcome to Night City - Beta Booster Box",
                "groupName": "Welcome to Night City - Beta",
            }
        }
        with open(os.path.join(self.cache_dir, "cards.json"), "w", encoding="utf-8") as f:
            json.dump(cards_catalog, f)

        sealed_rows = [
            {
                "productId": 714346,
                "name": "Welcome to Night City - Beta Booster Box",
                "expansion": "Welcome to Night City - Beta",
                "finish": "Standard",
                "totalQtyOwned": 1,
                "price": 0.0,
                "acquisitionDate": "2026-09-11",
                "item_type": "Sealed",
            }
        ]

        res = calculate_portfolio_valuation(
            date_str="2026-09-11",
            collection_path="",
            cache_dir=self.cache_dir,
            db_path=self.db_path,
            force=True,
            collection_rows=[],
            sealed_rows=sealed_rows,
        )

        # Discovered 220.00 from "Unopened" key
        self.assertEqual(res["total_value"], 220.00)

    def test_multiple_sealed_lots_isolated_baselines(self):
        daily_prices = {
            "date": "2026-10-01",
            "prices": {
                "714346": {"Normal": {"marketPrice": 235.17}},
            }
        }
        with open(os.path.join(self.cache_dir, "2026-10-01.json"), "w", encoding="utf-8") as f:
            json.dump(daily_prices, f)

        cards_catalog = {
            "714346": {
                "productId": 714346,
                "name": "Welcome to Night City - Beta Booster Box",
                "groupName": "Welcome to Night City - Beta",
            }
        }
        with open(os.path.join(self.cache_dir, "cards.json"), "w", encoding="utf-8") as f:
            json.dump(cards_catalog, f)

        sealed_rows = [
            {
                "productId": 714346,
                "name": "Welcome to Night City - Beta Booster Box",
                "expansion": "Welcome to Night City - Beta",
                "finish": "Standard",
                "totalQtyOwned": 1,
                "price": 180.00,
                "acquisitionDate": "2026-09-11",
                "item_type": "Sealed",
            },
            {
                "productId": 714346,
                "name": "Welcome to Night City - Beta Booster Box",
                "expansion": "Welcome to Night City - Beta",
                "finish": "Standard",
                "totalQtyOwned": 1,
                "price": 240.00,
                "acquisitionDate": "2026-10-01",
                "item_type": "Sealed",
            },
        ]

        res = calculate_portfolio_valuation(
            date_str="2026-10-01",
            collection_path="",
            cache_dir=self.cache_dir,
            db_path=self.db_path,
            force=True,
            collection_rows=[],
            sealed_rows=sealed_rows,
        )

        self.assertEqual(res["total_sealed"], 2)
        self.assertEqual(res["total_value"], round(2 * 235.17, 2))
        # Lot 1 gain: 235.17 - 180 = +55.17
        # Lot 2 gain: 235.17 - 240 = -4.83
        # Total gain = 55.17 - 4.83 = +50.34
        self.assertEqual(res["lifetime_dollar_gain"], 50.34)

        conn = sqlite3.connect(self.db_path)
        try:
            cur = conn.cursor()
            cur.execute("SELECT card_key, baseline_price, line_total FROM daily_snapshots WHERE date = '2026-10-01' ORDER BY card_key")
            snapshots = cur.fetchall()
            self.assertEqual(len(snapshots), 2)
            self.assertEqual(snapshots[0][0], "SEALED::Welcome to Night City - Beta::714346::2026-09-11")
            self.assertEqual(snapshots[0][1], 180.00)
            self.assertEqual(snapshots[1][0], "SEALED::Welcome to Night City - Beta::714346::2026-10-01")
            self.assertEqual(snapshots[1][1], 240.00)
        finally:
            conn.close()

    def test_valuation_with_explicit_price_file(self):
        # Create a fallback latest.json that differs from target date filename
        fallback_file = os.path.join(self.cache_dir, "custom_fallback.json")
        with open(fallback_file, "w", encoding="utf-8") as f:
            json.dump({
                "date": "2026-09-14",
                "prices": {
                    "101": {
                        "Normal": {"marketPrice": 15.00},
                    }
                }
            }, f)

        # Catalog
        cards_catalog = {
            "101": {
                "productId": 101,
                "name": "V - Corporate Exile",
                "cleanName": "V Corporate Exile",
                "groupId": 1000,
                "groupName": "Welcome to Night City - Beta",
                "printNumber": "006",
                "rarity": "Nova",
            }
        }
        with open(os.path.join(self.cache_dir, "cards.json"), "w", encoding="utf-8") as f:
            json.dump(cards_catalog, f)

        collection_rows = [
            {
                "name": "V - Corporate Exile",
                "expansion": "Welcome to Night City - Beta",
                "printNumber": "006",
                "finish": "Standard",
                "totalQtyOwned": 2,
            }
        ]

        res = calculate_portfolio_valuation(
            date_str="2026-09-14",
            collection_path=str(self.test_dir / "collection.csv"),
            cache_dir=self.cache_dir,
            db_path=self.db_path,
            force=True,
            collection_rows=collection_rows,
            price_file=fallback_file,
        )
        self.assertEqual(res["total_value"], 30.00)
        self.assertEqual(res["total_cards"], 2)

    def test_carry_forward_unlisted_market_price(self):
        # Day 1: Card is priced at $10.00
        daily_prices_d1 = {
            "date": "2026-09-13",
            "prices": {
                "303": {"Normal": {"marketPrice": 10.00}}
            }
        }
        with open(os.path.join(self.cache_dir, "2026-09-13.json"), "w", encoding="utf-8") as f:
            json.dump(daily_prices_d1, f)

        cards_catalog = {
            "303": {
                "productId": 303,
                "name": "Dexter DeShawn - One Last Chance",
                "cleanName": "Dexter DeShawn One Last Chance",
                "groupId": 2000,
                "groupName": "The Heist - Beta Starter Deck",
                "printNumber": "B016",
                "rarity": "Uncommon",
            }
        }
        with open(os.path.join(self.cache_dir, "cards.json"), "w", encoding="utf-8") as f:
            json.dump(cards_catalog, f)

        collection_rows = [
            {
                "name": "Dexter DeShawn - One Last Chance",
                "expansion": "The Heist - Beta Starter Deck",
                "printNumber": "B016",
                "finish": "Standard",
                "totalQtyOwned": 2,
                "price": 0.00,
            }
        ]

        res_d1 = calculate_portfolio_valuation(
            date_str="2026-09-13",
            collection_path="",
            cache_dir=self.cache_dir,
            db_path=self.db_path,
            force=True,
            collection_rows=collection_rows,
        )
        self.assertEqual(res_d1["total_value"], 20.00)
        self.assertEqual(res_d1["lifetime_dollar_gain"], 0.0)

        # Day 2: Market scrape lacks pricing data for product 303 (unlisted / None)
        daily_prices_d2 = {
            "date": "2026-09-14",
            "prices": {
                "303": {"Normal": {"marketPrice": None}}
            }
        }
        with open(os.path.join(self.cache_dir, "2026-09-14.json"), "w", encoding="utf-8") as f:
            json.dump(daily_prices_d2, f)

        res_d2 = calculate_portfolio_valuation(
            date_str="2026-09-14",
            collection_path="",
            cache_dir=self.cache_dir,
            db_path=self.db_path,
            force=True,
            collection_rows=collection_rows,
        )
        # Should carry forward previous market price ($10.00) instead of dropping to $0.00
        self.assertEqual(res_d2["total_value"], 20.00)
        self.assertEqual(res_d2["lifetime_dollar_gain"], 0.0)

    def test_unified_valuation_with_sealed_and_clamped_date(self):
        # Earliest price history available is 2026-09-11
        daily_prices = {
            "date": "2026-09-11",
            "prices": {
                "101": {"Normal": {"marketPrice": 2.50}},
                "714346": {"Normal": {"marketPrice": 216.08}},
            }
        }
        with open(os.path.join(self.cache_dir, "2026-09-11.json"), "w", encoding="utf-8") as f:
            json.dump(daily_prices, f)

        cards_catalog = {
            "101": {
                "productId": 101,
                "name": "V - Corporate Exile",
                "groupName": "Welcome to Night City - Beta",
                "printNumber": "006",
                "rarity": "Nova",
            },
            "714346": {
                "productId": 714346,
                "name": "Welcome to Night City - Beta Booster Box",
                "cleanName": "Welcome to Night City Beta Booster Box",
                "groupName": "Welcome to Night City - Beta",
                "printNumber": None,
                "rarity": None,
            }
        }
        with open(os.path.join(self.cache_dir, "cards.json"), "w", encoding="utf-8") as f:
            json.dump(cards_catalog, f)

        # Single-file collection rows containing both card and sealed item (with CardNexus ID 251426)
        collection_rows = [
            {
                "name": "V - Corporate Exile",
                "expansion": "Welcome to Night City - Beta",
                "printNumber": "006",
                "finish": "Standard",
                "totalQtyOwned": 1,
                "price": 2.50,
                "item_type": "Card",
                "acquisitionDate": "2026-09-02",  # Predates 2026-09-11
            },
            {
                "name": "Welcome to Night City - Beta Booster Box",
                "expansion": "Welcome to Night City - Beta",
                "productId": 251426,  # CardNexus ID
                "printNumber": None,
                "finish": "Standard",
                "totalQtyOwned": 1,
                "price": 216.08,
                "item_type": "Sealed",
                "acquisitionDate": "2026-09-02",  # Predates 2026-09-11
            },
        ]

        res = calculate_portfolio_valuation(
            date_str="2026-09-11",
            collection_path="",
            cache_dir=self.cache_dir,
            db_path=self.db_path,
            force=True,
            collection_rows=collection_rows,
        )

        self.assertEqual(res["total_cards"], 1)
        self.assertEqual(res["total_sealed"], 1)
        self.assertEqual(res["unique_items"], 2)
        self.assertEqual(res["total_value"], 218.58)

        conn = sqlite3.connect(self.db_path)
        cur = conn.cursor()
        # Verify sealed item matched TCGplayer ID 714346 and clamped date to 2026-09-11
        cur.execute("SELECT card_key, product_id, first_seen_date, item_type FROM card_metadata WHERE item_type = 'Sealed'")
        sealed_meta = cur.fetchone()
        self.assertEqual(sealed_meta[0], "SEALED::Welcome to Night City - Beta::714346::2026-09-11")
        self.assertEqual(sealed_meta[1], 714346)
        self.assertEqual(sealed_meta[2], "2026-09-11")
        self.assertEqual(sealed_meta[3], "Sealed")

        # Verify card clamped first_seen_date to 2026-09-11
        cur.execute("SELECT first_seen_date FROM card_metadata WHERE product_id = 101")
        self.assertEqual(cur.fetchone()[0], "2026-09-11")

        conn.close()

    def test_unified_valuation_missing_date_defaults_to_snapshot_date(self):
        daily_prices = {
            "date": "2026-09-15",
            "prices": {
                "714346": {"Normal": {"marketPrice": 240.00}},
            }
        }
        with open(os.path.join(self.cache_dir, "2026-09-15.json"), "w", encoding="utf-8") as f:
            json.dump(daily_prices, f)

        cards_catalog = {
            "714346": {
                "productId": 714346,
                "name": "Welcome to Night City - Beta Booster Box",
                "groupName": "Welcome to Night City - Beta",
            }
        }
        with open(os.path.join(self.cache_dir, "cards.json"), "w", encoding="utf-8") as f:
            json.dump(cards_catalog, f)

        # Sealed row without notes or acquisitionDate
        collection_rows = [
            {
                "name": "Welcome to Night City - Beta Booster Box",
                "expansion": "Welcome to Night City - Beta",
                "productId": 251426,
                "printNumber": None,
                "finish": "Standard",
                "totalQtyOwned": 1,
                "price": 240.00,
                "item_type": "Sealed",
            }
        ]

        res = calculate_portfolio_valuation(
            date_str="2026-09-15",
            collection_path="",
            cache_dir=self.cache_dir,
            db_path=self.db_path,
            force=True,
            collection_rows=collection_rows,
        )

        self.assertEqual(res["total_sealed"], 1)
        conn = sqlite3.connect(self.db_path)
        cur = conn.cursor()
        cur.execute("SELECT card_key, first_seen_date FROM card_metadata WHERE item_type = 'Sealed'")
        meta = cur.fetchone()
        self.assertEqual(meta[0], "SEALED::Welcome to Night City - Beta::714346::2026-09-15")
        self.assertEqual(meta[1], "2026-09-15")
        conn.close()

    def test_unpriced_card_stores_null_and_maintains_l7d_parity(self):
        # Catalog with 1 priced card (101) and 1 unpriced card (202)
        cards_catalog = {
            "101": {
                "productId": 101,
                "name": "Johnny Silverhand",
                "cleanName": "Johnny Silverhand",
                "groupName": "Welcome to Night City - Beta",
                "printNumber": "001",
                "rarity": "Iconic",
            },
            "202": {
                "productId": 202,
                "name": "MT0D12 Flathead",
                "cleanName": "MT0D12 Flathead",
                "groupName": "The Heist - Beta Starter Deck",
                "printNumber": "B015",
                "rarity": "Uncommon",
            },
        }
        with open(os.path.join(self.cache_dir, "cards.json"), "w", encoding="utf-8") as f:
            json.dump(cards_catalog, f)

        collection_rows = [
            {
                "name": "Johnny Silverhand",
                "expansion": "Welcome to Night City - Beta",
                "printNumber": "001",
                "finish": "Foil",
                "totalQtyOwned": 1,
                "price": 0.0,
            },
            {
                "name": "MT0D12 Flathead",
                "expansion": "The Heist - Beta Starter Deck",
                "printNumber": "B015",
                "finish": "Standard",
                "totalQtyOwned": 2,
                "price": 0.0,
            },
        ]

        # Day 1: 101 is $10.00, 202 has no market price (empty prices dict)
        with open(os.path.join(self.cache_dir, "2026-09-11.json"), "w", encoding="utf-8") as f:
            json.dump({
                "date": "2026-09-11",
                "prices": {
                    "101": {"Foil": {"marketPrice": 10.00}},
                    "202": {},
                },
            }, f)

        res_d1 = calculate_portfolio_valuation(
            date_str="2026-09-11",
            collection_path="",
            cache_dir=self.cache_dir,
            db_path=self.db_path,
            force=True,
            collection_rows=collection_rows,
        )
        self.assertEqual(res_d1["total_value"], 10.00)
        self.assertEqual(res_d1["total_cards"], 3)
        self.assertEqual(res_d1["lifetime_dollar_gain"], 0.0)

        conn = sqlite3.connect(self.db_path)
        cur = conn.cursor()
        cur.execute("""
        SELECT unit_market_price, line_total, baseline_price, lifetime_gain_dollar, lifetime_gain_pct
        FROM daily_snapshots
        WHERE date = '2026-09-11' AND card_key = 'The Heist - Beta Starter Deck::B015::Standard::2026-09-11'
        """)
        unpriced_snapshot = cur.fetchone()
        self.assertIsNone(unpriced_snapshot[0])
        self.assertIsNone(unpriced_snapshot[1])
        self.assertIsNone(unpriced_snapshot[2])
        self.assertIsNone(unpriced_snapshot[3])
        self.assertIsNone(unpriced_snapshot[4])

        # Day 3: 101 rises to $15.00 (+5.00). 202 discovers first price at $4.00 (baseline $4.00, gain 0.0)
        with open(os.path.join(self.cache_dir, "2026-09-13.json"), "w", encoding="utf-8") as f:
            json.dump({
                "date": "2026-09-13",
                "prices": {
                    "101": {"Foil": {"marketPrice": 15.00}},
                    "202": {"Normal": {"marketPrice": 4.00}},
                },
            }, f)

        res_d2 = calculate_portfolio_valuation(
            date_str="2026-09-13",
            collection_path="",
            cache_dir=self.cache_dir,
            db_path=self.db_path,
            force=True,
            collection_rows=collection_rows,
        )
        # Total value: 15.00 + (2 * 4.00) = 23.00
        self.assertEqual(res_d2["total_value"], 23.00)
        self.assertEqual(res_d2["lifetime_dollar_gain"], 5.00)

        # Day 5: 101 is $12.00 (+2.00). 202 rises to $6.00 (+4.00 total gain: (6.00 - 4.00) * 2)
        with open(os.path.join(self.cache_dir, "2026-09-15.json"), "w", encoding="utf-8") as f:
            json.dump({
                "date": "2026-09-15",
                "prices": {
                    "101": {"Foil": {"marketPrice": 12.00}},
                    "202": {"Normal": {"marketPrice": 6.00}},
                },
            }, f)

        res_d3 = calculate_portfolio_valuation(
            date_str="2026-09-15",
            collection_path="",
            cache_dir=self.cache_dir,
            db_path=self.db_path,
            force=True,
            collection_rows=collection_rows,
        )
        # Total value: 12.00 + (2 * 6.00) = 24.00
        self.assertEqual(res_d3["total_value"], 24.00)
        # Lifetime gain: +2.00 (from 101) + +4.00 (from 202) = +6.00
        self.assertEqual(res_d3["lifetime_dollar_gain"], 6.00)

        # In summary table, L7D delta must match Lifetime delta within initial 7-day window
        cur.execute("""
        SELECT l7d_dollar_delta, l7d_pct_delta, lifetime_dollar_gain, lifetime_pct_gain
        FROM portfolio_daily_summary
        WHERE date = '2026-09-15'
        """)
        sum_row = cur.fetchone()
        self.assertEqual(sum_row[0], 6.00)
        self.assertEqual(sum_row[2], 6.00)
        self.assertEqual(sum_row[0], sum_row[2])
        self.assertEqual(sum_row[1], sum_row[3])

        # Force re-running Day 1 must NOT leak the Day 3 established baseline (4.00) backward into Day 1
        res_d1_rerun = calculate_portfolio_valuation(
            date_str="2026-09-11",
            collection_path="",
            cache_dir=self.cache_dir,
            db_path=self.db_path,
            force=True,
            collection_rows=collection_rows,
        )
        self.assertEqual(res_d1_rerun["total_value"], 10.00)
        cur.execute("""
        SELECT unit_market_price, baseline_price, lifetime_gain_dollar
        FROM daily_snapshots
        WHERE date = '2026-09-11' AND card_key = 'The Heist - Beta Starter Deck::B015::Standard::2026-09-11'
        """)
        rerun_snapshot = cur.fetchone()
        self.assertIsNone(rerun_snapshot[0])
        self.assertIsNone(rerun_snapshot[2])
        conn.close()

    def test_canonical_catalog_sourcing_and_suffix_sanitization(self):
        daily_prices = {
            "date": "2026-09-17",
            "prices": {
                "301": {"Foil": {"marketPrice": 2.50}},
                "302": {"Standard": {"marketPrice": 5.00}},
            }
        }
        with open(os.path.join(self.cache_dir, "2026-09-17.json"), "w", encoding="utf-8") as f:
            json.dump(daily_prices, f)

        cards_catalog = {
            "301": {
                "productId": 301,
                "name": "Johnny Silverhand - Never Stop Fighting (Epic)",
                "cleanName": "Johnny Silverhand Never Stop Fighting Epic",
                "groupId": 1000,
                "groupName": "Welcome to Night City - Beta",
                "printNumber": "B011",
                "rarity": "Epic",
                "color": "Red",
            },
            "302": {
                "productId": 302,
                "name": "Viktor Vektor - Drop Your Illusions",
                "cleanName": "Viktor Vektor Drop Your Illusions",
                "groupId": 1000,
                "groupName": "Welcome to Night City - Beta",
                "printNumber": "B057",
                "rarity": "Epic",
                "color": "Yellow",
            },
        }
        with open(os.path.join(self.cache_dir, "cards.json"), "w", encoding="utf-8") as f:
            json.dump(cards_catalog, f)

        collection_rows = [
            {
                "name": "Raw Johnny Name From CSV",
                "expansion": "Welcome to Night City - Beta",
                "printNumber": "B011",
                "finish": "Foil",
                "totalQtyOwned": 1,
                "price": 2.00,
                "color": "",
            },
            {
                "name": "Viktor Vektor - Drop Your Illusions",
                "expansion": "Welcome to Night City - Beta",
                "printNumber": "B057",
                "finish": "Standard",
                "totalQtyOwned": 2,
                "price": 4.50,
                "color": "",
            },
        ]

        res = calculate_portfolio_valuation(
            date_str="2026-09-17",
            collection_path="",
            cache_dir=self.cache_dir,
            db_path=self.db_path,
            force=True,
            collection_rows=collection_rows,
        )

        conn = sqlite3.connect(self.db_path)
        cur = conn.cursor()
        cur.execute("SELECT card_key, name, rarity, color FROM card_metadata ORDER BY print_number")
        rows = cur.fetchall()
        conn.close()

        self.assertEqual(rows[0][0], "Welcome to Night City - Beta::B011::Foil::2026-09-17")
        self.assertEqual(rows[0][1], "Johnny Silverhand - Never Stop Fighting")
        self.assertEqual(rows[0][2], "Epic")
        self.assertEqual(rows[0][3], "Red")

        self.assertEqual(rows[1][0], "Welcome to Night City - Beta::B057::Standard::2026-09-17")
        self.assertEqual(rows[1][1], "Viktor Vektor - Drop Your Illusions")
        self.assertEqual(rows[1][2], "Epic")
        self.assertEqual(rows[1][3], "Yellow")

    def test_disjoint_namespace_print_number_precedence_over_product_id(self):
        # Setup catalog with an unrelated card whose productId happens to match CardNexus CSV's internal ID (999)
        cards_catalog = {
            "999": {
                "productId": 999,
                "name": "Wrong Unrelated Card",
                "cleanName": "Wrong Unrelated Card",
                "groupId": 9999,
                "groupName": "Unrelated Expansion",
                "printNumber": "999",
                "rarity": "Common",
                "color": "Green",
            },
            "714219": {
                "productId": 714219,
                "name": "Viktor Vektor - Drop Your Illusions",
                "cleanName": "Viktor Vektor Drop Your Illusions",
                "groupId": 1000,
                "groupName": "Welcome to Night City - Beta",
                "printNumber": "B057",
                "rarity": "Epic",
                "color": "Yellow",
            },
        }
        with open(os.path.join(self.cache_dir, "cards.json"), "w", encoding="utf-8") as f:
            json.dump(cards_catalog, f)

        daily_prices = {
            "date": "2026-09-17",
            "prices": {
                "714219": {"Standard": {"marketPrice": 2.50}},
                "999": {"Standard": {"marketPrice": 100.00}},
            },
        }
        with open(os.path.join(self.cache_dir, "2026-09-17.json"), "w", encoding="utf-8") as f:
            json.dump(daily_prices, f)

        collection_rows = [
            {
                "productId": "999",  # CardNexus internal ID sequence
                "name": "Viktor Vektor - Drop Your Illusions",
                "expansion": "Welcome to Night City - Beta",
                "printNumber": "B057",
                "finish": "Standard",
                "totalQtyOwned": 1,
                "price": 2.50,
            }
        ]

        calculate_portfolio_valuation(
            date_str="2026-09-17",
            collection_path="",
            cache_dir=self.cache_dir,
            db_path=self.db_path,
            force=True,
            collection_rows=collection_rows,
        )

        conn = sqlite3.connect(self.db_path)
        cur = conn.cursor()
        cur.execute("SELECT card_key, product_id, name, color FROM card_metadata WHERE card_key = 'Welcome to Night City - Beta::B057::Standard::2026-09-17'")
        row = cur.fetchone()
        conn.close()

        self.assertIsNotNone(row)
        self.assertEqual(row[1], 714219)  # Must resolve to TCGplayer 714219, NOT CardNexus 999
        self.assertEqual(row[2], "Viktor Vektor - Drop Your Illusions")
        self.assertEqual(row[3], "Yellow")

    def test_multi_lot_separate_baselines_and_keys(self):
        cards_catalog = {
            "500": {
                "productId": 500,
                "name": "Towerfall",
                "cleanName": "Towerfall",
                "groupId": 1000,
                "groupName": "Welcome to Night City - Beta",
                "printNumber": "B034",
                "rarity": "Rare",
                "color": "Blue",
            }
        }
        with open(os.path.join(self.cache_dir, "cards.json"), "w", encoding="utf-8") as f:
            json.dump(cards_catalog, f)

        # Historical price on 2026-09-02: $10.00
        hist_prices = {
            "date": "2026-09-02",
            "prices": {
                "500": {"Standard": {"marketPrice": 10.00}}
            }
        }
        with open(os.path.join(self.cache_dir, "2026-09-02.json"), "w", encoding="utf-8") as f:
            json.dump(hist_prices, f)

        # Current price on 2026-09-18: $15.00
        cur_prices = {
            "date": "2026-09-18",
            "prices": {
                "500": {"Standard": {"marketPrice": 15.00}}
            }
        }
        with open(os.path.join(self.cache_dir, "2026-09-18.json"), "w", encoding="utf-8") as f:
            json.dump(cur_prices, f)

        # 2 lots for B034: 1 acquired on 2026-09-02, 2 acquired on 2026-09-18
        collection_rows = [
            {
                "name": "Towerfall",
                "expansion": "Welcome to Night City - Beta",
                "printNumber": "B034",
                "finish": "Standard",
                "totalQtyOwned": 1,
                "price": 0.0,
                "acquisitionDate": "2026-09-02",
                "item_type": "Card",
            },
            {
                "name": "Towerfall",
                "expansion": "Welcome to Night City - Beta",
                "printNumber": "B034",
                "finish": "Standard",
                "totalQtyOwned": 2,
                "price": 0.0,
                "acquisitionDate": "2026-09-18",
                "item_type": "Card",
            },
        ]

        calculate_portfolio_valuation(
            date_str="2026-09-18",
            collection_path="",
            cache_dir=self.cache_dir,
            db_path=self.db_path,
            force=True,
            collection_rows=collection_rows,
        )

        conn = sqlite3.connect(self.db_path)
        cur = conn.cursor()
        cur.execute("SELECT card_key, quantity, unit_market_price, baseline_price, line_total, lifetime_gain_dollar FROM daily_snapshots ORDER BY card_key")
        snapshots = cur.fetchall()
        cur.execute("SELECT lifetime_dollar_gain, total_value FROM portfolio_daily_summary WHERE date = '2026-09-18'")
        summary = cur.fetchone()
        conn.close()

        self.assertEqual(len(snapshots), 2)
        # Lot 1 (2026-09-02): baseline $10.00, current $15.00, line_total $15.00, gain +$5.00
        self.assertEqual(snapshots[0][0], "Welcome to Night City - Beta::B034::Standard::2026-09-02")
        self.assertEqual(snapshots[0][1], 1)
        self.assertEqual(snapshots[0][2], 15.00)
        self.assertEqual(snapshots[0][3], 10.00)
        self.assertEqual(snapshots[0][4], 15.00)
        self.assertEqual(snapshots[0][5], 5.00)

        # Lot 2 (2026-09-18): baseline $15.00, current $15.00, line_total $30.00, gain $0.00
        self.assertEqual(snapshots[1][0], "Welcome to Night City - Beta::B034::Standard::2026-09-18")
        self.assertEqual(snapshots[1][1], 2)
        self.assertEqual(snapshots[1][2], 15.00)
        self.assertEqual(snapshots[1][3], 15.00)
        self.assertEqual(snapshots[1][4], 30.00)
        self.assertEqual(snapshots[1][5], 0.00)

        # Portfolio totals: total value = $45.00, baseline cost = $40.00, gain = +$5.00
        self.assertEqual(summary[0], 5.00)
        self.assertEqual(summary[1], 45.00)

    def test_sqlite_migration_3part_to_4part_card_keys(self):
        migration_db = os.path.join(self.temp_dir.name, "migration_test.db")
        conn = sqlite3.connect(migration_db)
        cur = conn.cursor()
        cur.execute("""
        CREATE TABLE card_metadata (
            card_key TEXT PRIMARY KEY,
            product_id INTEGER,
            name TEXT,
            print_number TEXT,
            rarity TEXT,
            expansion TEXT,
            finish TEXT,
            first_seen_date TEXT,
            baseline_market_price REAL,
            color TEXT,
            item_type TEXT DEFAULT 'Card'
        )
        """)
        cur.execute("""
        CREATE TABLE daily_snapshots (
            date TEXT,
            card_key TEXT,
            quantity INTEGER,
            unit_market_price REAL,
            unit_low_price REAL,
            unit_mid_price REAL,
            unit_high_price REAL,
            line_total REAL,
            baseline_price REAL,
            lifetime_gain_dollar REAL,
            lifetime_gain_pct REAL,
            PRIMARY KEY (date, card_key)
        )
        """)
        # Insert 3-part card key
        cur.execute("""
        INSERT INTO card_metadata (card_key, product_id, name, print_number, rarity, expansion, finish, first_seen_date, baseline_market_price, item_type)
        VALUES ('Welcome to Night City - Beta::B011::Foil', 101, 'Johnny Silverhand', 'B011', 'Epic', 'Welcome to Night City - Beta', 'Foil', '2026-09-12', 20.00, 'Card')
        """)
        cur.execute("""
        INSERT INTO daily_snapshots (date, card_key, quantity, unit_market_price, line_total, baseline_price, lifetime_gain_dollar, lifetime_gain_pct)
        VALUES ('2026-09-12', 'Welcome to Night City - Beta::B011::Foil', 1, 20.00, 20.00, 20.00, 0.0, 0.0)
        """)
        conn.commit()
        conn.close()

        # Run init_database which triggers migration
        migrated_conn = init_database(migration_db)
        m_cur = migrated_conn.cursor()
        m_cur.execute("SELECT card_key FROM card_metadata")
        meta_keys = [r[0] for r in m_cur.fetchall()]
        m_cur.execute("SELECT card_key FROM daily_snapshots")
        snap_keys = [r[0] for r in m_cur.fetchall()]
        migrated_conn.close()

        self.assertEqual(meta_keys, ["Welcome to Night City - Beta::B011::Foil::2026-09-12"])
        self.assertEqual(snap_keys, ["Welcome to Night City - Beta::B011::Foil::2026-09-12"])

    def test_migration_derives_date_from_min_snapshots_when_first_seen_is_null(self):
        migration_db = str(self.test_dir / "migration_min_test.db")
        conn = sqlite3.connect(migration_db)
        cur = conn.cursor()
        cur.execute("""
        CREATE TABLE card_metadata (
            card_key TEXT PRIMARY KEY,
            product_id INTEGER,
            name TEXT,
            print_number TEXT,
            expansion TEXT,
            finish TEXT,
            rarity TEXT,
            color TEXT,
            first_seen_date TEXT,
            baseline_market_price REAL,
            item_type TEXT
        )
        """)
        cur.execute("""
        CREATE TABLE daily_snapshots (
            date TEXT,
            card_key TEXT,
            quantity INTEGER,
            unit_market_price REAL,
            unit_low_price REAL,
            unit_mid_price REAL,
            unit_high_price REAL,
            line_total REAL,
            baseline_price REAL,
            lifetime_gain_dollar REAL,
            lifetime_gain_pct REAL,
            PRIMARY KEY (date, card_key)
        )
        """)
        # Insert 3-part card key with first_seen_date = NULL
        cur.execute("""
        INSERT INTO card_metadata (card_key, product_id, name, print_number, rarity, expansion, finish, first_seen_date, baseline_market_price, item_type)
        VALUES ('Welcome to Night City - Beta::B011::Foil', 101, 'Johnny Silverhand', 'B011', 'Epic', 'Welcome to Night City - Beta', 'Foil', NULL, 20.00, 'Card')
        """)
        # Multiple snapshots: oldest is 2026-09-05
        cur.execute("""
        INSERT INTO daily_snapshots (date, card_key, quantity, unit_market_price, line_total, baseline_price, lifetime_gain_dollar, lifetime_gain_pct)
        VALUES
        ('2026-09-05', 'Welcome to Night City - Beta::B011::Foil', 1, 18.00, 18.00, 18.00, 0.0, 0.0),
        ('2026-09-12', 'Welcome to Night City - Beta::B011::Foil', 1, 20.00, 20.00, 18.00, 2.0, 11.1)
        """)
        conn.commit()
        conn.close()

        # Run init_database which triggers migration
        migrated_conn = init_database(migration_db)
        m_cur = migrated_conn.cursor()
        m_cur.execute("SELECT card_key, first_seen_date FROM card_metadata")
        meta_rows = m_cur.fetchall()
        m_cur.execute("SELECT DISTINCT card_key FROM daily_snapshots")
        snap_keys = [r[0] for r in m_cur.fetchall()]
        migrated_conn.close()

        # Both keys should be migrated using MIN(date) = 2026-09-05, not hard-coded 2026-09-11
        expected_key = "Welcome to Night City - Beta::B011::Foil::2026-09-05"
        self.assertEqual(meta_rows, [(expected_key, "2026-09-05")])
        self.assertEqual(snap_keys, [expected_key])

    def test_get_historical_market_price_print_number_exclusivity(self):
        # Cache with multiple variants of the same card name but different print numbers
        cache_data = {
            "date": "2026-09-02",
            "products": {
                "101": {
                    "productId": 101,
                    "name": "Johnny Silverhand",
                    "groupName": "Welcome to Night City - Beta",
                    "printNumber": "B011",
                    "prices": {"Normal": {"marketPrice": 15.00}},
                },
                "102": {
                    "productId": 102,
                    "name": "Johnny Silverhand",
                    "groupName": "Welcome to Night City - Beta",
                    "printNumber": "P001",
                    "prices": {"Normal": {"marketPrice": 60.00}},
                },
                "201": {
                    "productId": 201,
                    "name": "Beta Booster Box",
                    "groupName": "Welcome to Night City - Beta",
                    "printNumber": None,
                    "prices": {"Normal": {"marketPrice": 220.00}},
                },
            },
        }
        with open(os.path.join(self.cache_dir, "2026-09-02.json"), "w", encoding="utf-8") as f:
            json.dump(cache_data, f)

        # Looking for printNumber B011 should match product 101
        p_b011 = get_historical_market_price(
            cache_dir=self.cache_dir,
            target_date="2026-09-02",
            prod_id=None,
            expansion="Welcome to Night City - Beta",
            print_number="B011",
            name="Johnny Silverhand",
            finish="Standard",
        )
        self.assertEqual(p_b011, 15.00)

        # Looking for an unmatched printNumber P999 should return None, NOT fall back to matching on name alone
        p_unmatched = get_historical_market_price(
            cache_dir=self.cache_dir,
            target_date="2026-09-02",
            prod_id=None,
            expansion="Welcome to Night City - Beta",
            print_number="P999",
            name="Johnny Silverhand",
            finish="Standard",
        )
        self.assertIsNone(p_unmatched)

        # Looking for sealed product with print_number=None matches on name
        p_sealed = get_historical_market_price(
            cache_dir=self.cache_dir,
            target_date="2026-09-02",
            prod_id=None,
            expansion="Welcome to Night City - Beta",
            print_number=None,
            name="Beta Booster Box",
            finish="Standard",
        )
        self.assertEqual(p_sealed, 220.00)

    def test_card_type_column_migration_and_population(self):
        # Create a database with legacy card_metadata missing card_type
        legacy_db = os.path.join(self.test_dir, "legacy_card_type.db")
        conn = sqlite3.connect(legacy_db)
        cur = conn.cursor()
        cur.execute("""
        CREATE TABLE card_metadata (
            card_key TEXT PRIMARY KEY,
            product_id INTEGER,
            name TEXT,
            print_number TEXT,
            expansion TEXT,
            finish TEXT,
            rarity TEXT,
            color TEXT,
            first_seen_date TEXT,
            baseline_market_price REAL,
            item_type TEXT DEFAULT 'Card'
        )
        """)
        conn.commit()
        conn.close()

        # init_database should add card_type column via ALTER TABLE
        conn2 = init_database(legacy_db)
        cur2 = conn2.cursor()
        cur2.execute("PRAGMA table_info(card_metadata)")
        cols = [c[1] for c in cur2.fetchall()]
        self.assertIn("card_type", cols)
        conn2.close()

    def test_valuation_clears_orphan_snapshots_on_rerun(self):
        """Verifies that calculate_portfolio_valuation clears old snapshot rows for the target date before inserting."""
        cards_catalog = {
            "500": {
                "productId": 500,
                "name": "Towerfall",
                "cleanName": "Towerfall",
                "groupId": 1000,
                "groupName": "Welcome to Night City - Beta",
                "printNumber": "B034",
                "rarity": "Rare",
                "color": "Blue",
            }
        }
        with open(os.path.join(self.cache_dir, "cards.json"), "w", encoding="utf-8") as f:
            json.dump(cards_catalog, f)

        prices = {
            "date": "2026-09-18",
            "prices": {
                "500": {"Standard": {"marketPrice": 15.00}}
            }
        }
        with open(os.path.join(self.cache_dir, "2026-09-18.json"), "w", encoding="utf-8") as f:
            json.dump(prices, f)

        rows_1 = [
            {
                "name": "Towerfall",
                "expansion": "Welcome to Night City - Beta",
                "printNumber": "B034",
                "finish": "Standard",
                "totalQtyOwned": 1,
                "price": 10.00,
                "acquisitionDate": "2026-09-12",
            }
        ]
        calculate_portfolio_valuation(
            date_str="2026-09-18",
            collection_path="",
            cache_dir=self.cache_dir,
            db_path=self.db_path,
            force=True,
            collection_rows=rows_1,
        )

        conn = sqlite3.connect(self.db_path)
        cur = conn.cursor()
        cur.execute("SELECT card_key FROM daily_snapshots WHERE date = '2026-09-18'")
        snap_keys_1 = [r[0] for r in cur.fetchall()]
        conn.close()
        self.assertEqual(len(snap_keys_1), 1)
        self.assertIn("Welcome to Night City - Beta::B034::Standard::2026-09-12", snap_keys_1)

        rows_2 = [
            {
                "name": "Towerfall",
                "expansion": "Welcome to Night City - Beta",
                "printNumber": "B034",
                "finish": "Standard",
                "totalQtyOwned": 1,
                "price": 10.00,
                "acquisitionDate": "2026-09-18",
            }
        ]
        calculate_portfolio_valuation(
            date_str="2026-09-18",
            collection_path="",
            cache_dir=self.cache_dir,
            db_path=self.db_path,
            force=True,
            collection_rows=rows_2,
        )

        conn = sqlite3.connect(self.db_path)
        cur = conn.cursor()
        cur.execute("SELECT card_key FROM daily_snapshots WHERE date = '2026-09-18'")
        snap_keys_2 = [r[0] for r in cur.fetchall()]
        conn.close()

        self.assertEqual(len(snap_keys_2), 1)
        self.assertEqual(snap_keys_2[0], "Welcome to Night City - Beta::B034::Standard::2026-09-18")

    def test_match_collection_item_canonical_rarity_normalization(self):
        indexes = {
            "by_group_pnum": {
                ("nc", "b007"): {"productId": 101, "name": "Royce", "groupName": "nc", "rarity": "IL", "color": "Red", "cardType": "Legend"},
                ("nc", "b003"): {"productId": 102, "name": "Jackie", "groupName": "nc", "rarity": "NR", "color": "Blue", "cardType": "Legend"},
                ("nc", "b015"): {"productId": 103, "name": "Flathead", "groupName": "nc", "rarity": "UC", "color": "Blue", "cardType": "Unit"},
            },
            "by_group_name": {},
            "by_group_clean_name": {},
            "by_name": {},
        }
        _, ctx_il, _, _, _ = match_collection_item({"name": "Royce", "expansion": "nc", "printNumber": "B007", "totalQtyOwned": "1"}, indexes, "2026-09-01")
        self.assertEqual(ctx_il.rarity, "Iconic")

        _, ctx_nr, _, _, _ = match_collection_item({"name": "Jackie", "expansion": "nc", "printNumber": "B003", "totalQtyOwned": "1"}, indexes, "2026-09-01")
        self.assertEqual(ctx_nr.rarity, "Nova")

        _, ctx_uc, _, _, _ = match_collection_item({"name": "Flathead", "expansion": "nc", "printNumber": "B015", "totalQtyOwned": "1"}, indexes, "2026-09-01")
        self.assertEqual(ctx_uc.rarity, "Uncommon")

        _, ctx_sealed, _, _, _ = match_collection_item({"name": "Booster Box", "expansion": "nc", "item_type": "Sealed", "totalQtyOwned": "1"}, indexes, "2026-09-01")
        self.assertEqual(ctx_sealed.rarity, "Sealed")

    def test_resolve_and_persist_baseline_updates_stale_metadata_rarity(self):
        conn = init_database(self.db_path)
        cur = conn.cursor()
        cur.execute("""
        INSERT INTO card_metadata (card_key, product_id, name, print_number, expansion, finish, rarity, color, first_seen_date, baseline_market_price, item_type)
        VALUES ('nc::b007::Foil::2026-09-01', 101, 'Royce', 'B007', 'nc', 'Foil', 'IL', 'Red', '2026-09-01', 50.0, 'Card')
        """)
        conn.commit()

        ctx = ItemValuationContext(
            card_key="nc::b007::Foil::2026-09-01",
            item_type="Card",
            prod_id=101,
            name="Royce",
            print_number="B007",
            expansion="nc",
            finish="Foil",
            rarity="Iconic",
            color="Red",
            card_type="Legend",
            effective_acq_date="2026-09-01",
            fallback_price=50.0,
            qty=1,
        )
        resolve_and_persist_baseline(cur, ctx, "2026-09-01", market_price=60.0, cache_dir=self.cache_dir, price_cache={})
        conn.commit()

        cur.execute("SELECT rarity FROM card_metadata WHERE card_key = ?", (ctx.card_key,))
        row = cur.fetchone()
        conn.close()
        self.assertEqual(row[0], "Iconic")

    def test_migrate_card_metadata_rarities_in_valuation(self):
        conn = init_database(self.db_path)
        cur = conn.cursor()
        test_cards = [
            ("c1", 1, "Royce", "nc", "Foil", "IL", "Card"),
            ("c2", 2, "Jackie", "bt", "Foil", "NR", "Card"),
            ("c3", 3, "Flathead", "th", "Standard", "UC", "Card"),
            ("c4", 4, "Kerry", "nc", "Foil", "iconic", "Card"),
            ("c5", 5, "Johnny", "nc", "Foil", "Rare", "Card"),
            ("s1", 6, "Booster Box", "nc", "Standard", "Sealed", "Sealed"),
        ]
        for ckey, pid, name, exp, finish, rarity, itype in test_cards:
            cur.execute("""
            INSERT INTO card_metadata (card_key, product_id, name, expansion, finish, rarity, item_type)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            """, (ckey, pid, name, exp, finish, rarity, itype))
        conn.commit()

        cur.execute("SELECT COUNT(*) FROM card_metadata WHERE COALESCE(item_type, 'Card') = 'Card' AND rarity NOT IN ('Common', 'Uncommon', 'Rare', 'Epic', 'Secret', 'Iconic', 'Nova', 'Sealed', 'Unknown')")
        expected_to_update = cur.fetchone()[0]
        self.assertEqual(expected_to_update, 4)

        # Initial migration normalizes legacy shorthand and mis-cased strings
        updated = migrate_card_metadata_rarities(cur, conn)
        self.assertEqual(updated, expected_to_update)

        cur.execute("SELECT card_key, rarity FROM card_metadata ORDER BY card_key")
        migrated = dict(cur.fetchall())
        self.assertEqual(migrated["c1"], "Iconic")
        self.assertEqual(migrated["c2"], "Nova")
        self.assertEqual(migrated["c3"], "Uncommon")
        self.assertEqual(migrated["c4"], "Iconic")
        self.assertEqual(migrated["c5"], "Rare")
        self.assertEqual(migrated["s1"], "Sealed")

        # Second run on clean database is a strict 0-row no-op
        noop = migrate_card_metadata_rarities(cur, conn)
        conn.close()
        self.assertEqual(noop, 0)

    def test_tournament_stamp_variants_metadata_inheritance_and_isolation(self):
        cards_catalog = {
            "719698": {
                "productId": 719698,
                "name": "Maman Brigitte - Spirit of Death",
                "cleanName": "Maman Brigitte Spirit of Death",
                "groupId": 24884,
                "groupName": "Night City Brawl Season 1",
                "printNumber": "015",
                "rarity": "NR",
                "color": "Blue",
                "cardType": "Unit",
            },
            "733506": {
                "productId": 733506,
                "name": "Maman Brigitte - Spirit of Death (Brawl Champ)",
                "cleanName": "Maman Brigitte Spirit of Death Brawl Champ",
                "groupId": 24884,
                "groupName": "Night City Brawl Season 1",
                "printNumber": None,
                "rarity": None,
                "color": None,
                "cardType": None,
            },
            "733735": {
                "productId": 733735,
                "name": "Sandevistan",
                "cleanName": "Sandevistan",
                "groupId": 24860,
                "groupName": "Set 1 Promos",
                "printNumber": "001",
                "rarity": "NR",
                "color": "Green",
                "cardType": "Gear",
            },
            "733736": {
                "productId": 733736,
                "name": "Sandevistan (Top 4)",
                "cleanName": "Sandevistan Top 4",
                "groupId": 24860,
                "groupName": "Set 1 Promos",
                "printNumber": "003",
                "rarity": "NR",
                "color": "Green",
                "cardType": "Gear",
            },
            "733739": {
                "productId": 733739,
                "name": "Adam Smasher - Metal Over Meat",
                "cleanName": "Adam Smasher Metal Over Meat",
                "groupId": 24860,
                "groupName": "Set 1 Promos",
                "printNumber": "002",
                "rarity": "NR",
                "color": "Yellow",
                "cardType": "Unit",
            },
            "733740": {
                "productId": 733740,
                "name": "Adam Smasher - Metal Over Meat (Showdown Champ)",
                "cleanName": "Adam Smasher Metal Over Meat Showdown Champ",
                "groupId": 24860,
                "groupName": "Set 1 Promos",
                "printNumber": "004",
                "rarity": "NR",
                "color": "Yellow",
                "cardType": "Unit",
            },
        }
        os.makedirs(self.cache_dir, exist_ok=True)
        with open(os.path.join(self.cache_dir, "cards.json"), "w", encoding="utf-8") as f:
            json.dump(cards_catalog, f)

        with open(os.path.join(self.cache_dir, "2026-11-20.json"), "w", encoding="utf-8") as f:
            json.dump({
                "date": "2026-11-20",
                "prices": {
                    "719698": {"Foil": {"marketPrice": 6.63}},
                    "733506": {"Foil": {"marketPrice": None, "midPrice": 89.99}},
                    "733735": {"Foil": {"marketPrice": 21.75}},
                    "733736": {"Foil": {"marketPrice": None, "midPrice": 189.99}},
                    "733739": {"Foil": {"marketPrice": 53.04}},
                    "733740": {"Foil": {"marketPrice": None, "midPrice": 637.50}},
                },
            }, f)

        # Day 2 drops prices for both regular 015 and Brawl Champ 015 to verify bidirectional carry-forward isolation
        day2_price_file = os.path.join(self.cache_dir, "2026-11-21.json")
        with open(day2_price_file, "w", encoding="utf-8") as f:
            json.dump({
                "date": "2026-11-21",
                "prices": {
                    "719698": {},
                    "733506": {},
                },
            }, f)

        rows = [
            {
                "name": "Maman Brigitte - Spirit of Death",
                "expansion": "Night City Brawl Season 1",
                "printNumber": "015",
                "finish": "Foil",
                "totalQtyOwned": 1,
                "acquisitionDate": "2026-11-20",
                "variant": "Brawl Champ",
            },
            {
                "name": "Maman Brigitte - Spirit of Death",
                "expansion": "Night City Brawl Season 1",
                "printNumber": "015",
                "finish": "Foil",
                "totalQtyOwned": 1,
                "acquisitionDate": "2026-11-20",
                "variant": None,
            },
            {
                "name": "Sandevistan",
                "expansion": "Night City Showdown S1",
                "printNumber": "001",
                "finish": "Foil",
                "totalQtyOwned": 1,
                "acquisitionDate": "2026-11-20",
                "variant": "Top 4",
            },
            {
                "name": "Adam Smasher - Metal Over Meat",
                "expansion": "Night City Showdown S1",
                "printNumber": "002",
                "finish": "Foil",
                "totalQtyOwned": 1,
                "acquisitionDate": "2026-11-20",
                "variant": "Showdown Champ",
            },
        ]

        res1 = calculate_portfolio_valuation(
            date_str="2026-11-20",
            collection_path=None,
            cache_dir=self.cache_dir,
            db_path=self.db_path,
            force=True,
            collection_rows=rows,
        )
        self.assertAlmostEqual(res1["total_value"], round(89.99 + 6.63 + 189.99 + 637.50, 2), places=2)

        conn = sqlite3.connect(self.db_path)
        cur = conn.cursor()
        cur.execute("SELECT card_key, name, print_number, expansion, rarity, color, card_type, variant FROM card_metadata ORDER BY card_key")
        meta = {r[0]: r[1:] for r in cur.fetchall()}
        self.assertIn("Night City Brawl Season 1::015::Brawl Champ::Foil::2026-11-20", meta)
        self.assertEqual(
            meta["Night City Brawl Season 1::015::Brawl Champ::Foil::2026-11-20"],
            ("Maman Brigitte - Spirit of Death (Brawl Champ)", "015", "Night City Brawl Season 1", "Nova", "Blue", "Unit", "Brawl Champ"),
        )
        self.assertIn("Night City Brawl Season 1::015::Foil::2026-11-20", meta)
        self.assertEqual(
            meta["Night City Brawl Season 1::015::Foil::2026-11-20"],
            ("Maman Brigitte - Spirit of Death", "015", "Night City Brawl Season 1", "Nova", "Blue", "Unit", None),
        )
        # Distinct printNumber Showdown variants adopt 003 / 004 and clear card_metadata.variant to None
        self.assertEqual(
            meta["Set 1 Promos::003::Foil::2026-11-20"],
            ("Sandevistan (Top 4)", "003", "Set 1 Promos", "Nova", "Green", "Gear", None),
        )
        self.assertEqual(
            meta["Set 1 Promos::004::Foil::2026-11-20"],
            ("Adam Smasher - Metal Over Meat (Showdown Champ)", "004", "Set 1 Promos", "Nova", "Yellow", "Unit", None),
        )

        # Verify lookup_first_seen_date isolates variant vs base rows
        from tracker.valuation import lookup_first_seen_date
        cur.execute("UPDATE card_metadata SET first_seen_date = '2026-11-07' WHERE card_key = 'Night City Brawl Season 1::015::Brawl Champ::Foil::2026-11-20'")
        cur.execute("UPDATE card_metadata SET first_seen_date = '2026-11-12' WHERE card_key = 'Night City Brawl Season 1::015::Foil::2026-11-20'")
        conn.commit()
        self.assertEqual(
            lookup_first_seen_date(cur, "Card", 733506, "Maman Brigitte - Spirit of Death (Brawl Champ)", "Night City Brawl Season 1", "015", "Foil", variant="Brawl Champ"),
            "2026-11-07",
        )
        self.assertEqual(
            lookup_first_seen_date(cur, "Card", 719698, "Maman Brigitte - Spirit of Death", "Night City Brawl Season 1", "015", "Foil", variant=None),
            "2026-11-12",
        )
        conn.close()

        # Run Day 2 with both 719698 and 733506 unpriced: each must carry forward only its own price
        res2 = calculate_portfolio_valuation(
            date_str="2026-11-21",
            collection_path=None,
            cache_dir=self.cache_dir,
            db_path=self.db_path,
            force=True,
            collection_rows=rows[:2],
        )
        self.assertAlmostEqual(res2["total_value"], round(89.99 + 6.63, 2), places=2)

    def test_get_historical_market_price_variant_skips_print_number_order_dependence(self):
        os.makedirs(self.cache_dir, exist_ok=True)
        # Base card precedes variant card in dict iteration order
        cache_data = {
            "date": "2026-11-18",
            "products": {
                "719698": {
                    "productId": 719698,
                    "name": "Maman Brigitte - Spirit of Death",
                    "groupName": "Night City Brawl Season 1",
                    "printNumber": "015",
                    "prices": {"Foil": {"marketPrice": 6.50}},
                },
                "733506": {
                    "productId": 733506,
                    "name": "Maman Brigitte - Spirit of Death (Brawl Champ)",
                    "groupName": "Night City Brawl Season 1",
                    "printNumber": None,
                    "prices": {"Foil": {"midPrice": 99.99}},
                },
            },
        }
        with open(os.path.join(self.cache_dir, "2026-11-18.json"), "w", encoding="utf-8") as f:
            json.dump(cache_data, f)

        price_var_no_pid = get_historical_market_price(
            cache_dir=self.cache_dir,
            target_date="2026-11-18",
            prod_id=None,
            expansion="Night City Brawl Season 1",
            print_number="015",
            name="Maman Brigitte - Spirit of Death (Brawl Champ)",
            finish="Foil",
            variant="Brawl Champ",
        )
        self.assertEqual(price_var_no_pid, 99.99)

        price_var_with_pid = get_historical_market_price(
            cache_dir=self.cache_dir,
            target_date="2026-11-18",
            prod_id=733506,
            expansion="Night City Brawl Season 1",
            print_number="015",
            name="Maman Brigitte - Spirit of Death (Brawl Champ)",
            finish="Foil",
            variant="Brawl Champ",
        )
        self.assertEqual(price_var_with_pid, 99.99)

    def test_duplicate_converged_card_key_raises_validation_error(self):
        cards_catalog = {
            "733736": {
                "productId": 733736,
                "name": "Sandevistan (Top 4)",
                "cleanName": "Sandevistan Top 4",
                "groupId": 24860,
                "groupName": "Set 1 Promos",
                "printNumber": "003",
                "rarity": "NR",
                "color": "Green",
                "cardType": "Gear",
            },
        }
        os.makedirs(self.cache_dir, exist_ok=True)
        with open(os.path.join(self.cache_dir, "cards.json"), "w", encoding="utf-8") as f:
            json.dump(cards_catalog, f)
        with open(os.path.join(self.cache_dir, "2026-11-20.json"), "w", encoding="utf-8") as f:
            json.dump({"date": "2026-11-20", "prices": {"733736": {"Foil": {"midPrice": 189.99}}}}, f)

        colliding_rows = [
            {"name": "Sandevistan", "expansion": "Night City Showdown S1", "printNumber": "001", "finish": "Foil", "totalQtyOwned": 1, "acquisitionDate": "2026-11-20", "variant": "Top 4"},
            {"name": "Sandevistan (Top 4)", "expansion": "Set 1 Promos", "printNumber": "003", "finish": "Foil", "totalQtyOwned": 1, "acquisitionDate": "2026-11-20", "variant": None},
        ]
        with self.assertRaises(CollectionValidationError):
            calculate_portfolio_valuation(
                date_str="2026-11-20",
                collection_path=None,
                cache_dir=self.cache_dir,
                db_path=self.db_path,
                force=True,
                collection_rows=colliding_rows,
            )

    def test_unmatched_variant_does_not_fallback_to_base_prod_or_carry_forward_by_pid(self):
        from tracker.valuation import resolve_item_market_price

        base_prod = {
            "productId": 719698,
            "name": "Maman Brigitte - Spirit of Death",
            "cleanName": "Maman Brigitte Spirit of Death",
            "groupName": "Night City Brawl Season 1",
            "printNumber": "015",
            "rarity": "NR",
            "color": "Blue",
            "cardType": "Unit",
            "prices": {"Foil": {"marketPrice": 6.63}},
        }
        indexes = {
            "by_group_pnum": {("night city brawl season 1", "015"): base_prod},
            "by_group_name": {("night city brawl season 1", "maman brigitte - spirit of death"): base_prod},
            "by_group_clean_name": {},
            "by_name": {},
        }
        row = {
            "name": "Maman Brigitte - Spirit of Death",
            "expansion": "Night City Brawl Season 1",
            "printNumber": "015",
            "finish": "Foil",
            "totalQtyOwned": 1,
            "variant": "Brawl Champ",
        }
        prod, ctx, _, is_matched, _ = match_collection_item(row, indexes, "2026-11-07")
        self.assertIsNone(prod)
        self.assertFalse(is_matched)
        self.assertIsNone(ctx.prod_id)
        self.assertEqual(ctx.variant, "Brawl Champ")
        self.assertEqual(ctx.name, "Maman Brigitte - Spirit of Death (Brawl Champ)")
        self.assertEqual(ctx.rarity, "Nova")
        self.assertEqual(ctx.color, "Blue")
        self.assertEqual(ctx.card_type, "Unit")

        # Carry-forward must stay isolated by COALESCE(m.variant, '') even when product_id matches across rows
        conn = init_database(self.db_path)
        cur = conn.cursor()
        cur.execute("""
            INSERT INTO card_metadata (card_key, product_id, name, print_number, expansion, finish, rarity, color, first_seen_date, baseline_market_price, item_type, variant)
            VALUES ('Night City Brawl Season 1::015::Foil::2026-11-07', 719698, 'Maman Brigitte - Spirit of Death', '015', 'Night City Brawl Season 1', 'Foil', 'Nova', 'Blue', '2026-11-07', 6.63, 'Card', NULL)
        """)
        cur.execute("""
            INSERT INTO daily_snapshots (date, card_key, quantity, unit_market_price, line_total, baseline_price)
            VALUES ('2026-11-07', 'Night City Brawl Season 1::015::Foil::2026-11-07', 1, 6.63, 6.63, 6.63)
        """)
        conn.commit()

        # Simulate a stale ctx carrying prod_id=719698 with variant='Brawl Champ': must not resolve base snapshot
        ctx.prod_id = 719698
        market_price, _, _, _, _ = resolve_item_market_price(None, ctx, "2026-11-08", cur)
        conn.close()
        self.assertIsNone(market_price)

    def test_match_collection_item_handles_already_tagged_variant_name(self):
        top4_prod = {
            "productId": 733736,
            "name": "Sandevistan (Top 4)",
            "cleanName": "Sandevistan Top 4",
            "groupId": 24860,
            "groupName": "Set 1 Promos",
            "printNumber": "003",
            "rarity": "NR",
            "color": "Green",
            "cardType": "Gear",
        }
        indexes = {
            "by_group_pnum": {},
            "by_group_name": {("set 1 promos", "sandevistan (top 4)"): top4_prod},
            "by_group_clean_name": {("set 1 promos", "sandevistan top 4"): top4_prod},
            "by_name": {},
        }
        # Name already ending with "(Top 4)" plus variant="Top 4" matches without double suffixing
        row_tagged = {
            "name": "Sandevistan (Top 4)",
            "expansion": "Night City Showdown S1",
            "printNumber": "001",
            "finish": "Foil",
            "totalQtyOwned": 1,
            "variant": "Top 4",
        }
        prod, ctx, _, is_matched, _ = match_collection_item(row_tagged, indexes, "2026-11-20")
        self.assertTrue(is_matched)
        self.assertEqual(ctx.prod_id, 733736)
        self.assertEqual(ctx.name, "Sandevistan (Top 4)")
        self.assertEqual(ctx.print_number, "003")
        self.assertIsNone(ctx.variant)

        # Base name + variant="Top 4" continues matching identically
        row_base = dict(row_tagged, name="Sandevistan")
        prod_b, ctx_b, _, is_matched_b, _ = match_collection_item(row_base, indexes, "2026-11-20")
        self.assertTrue(is_matched_b)
        self.assertEqual(ctx_b.prod_id, 733736)
        self.assertEqual(ctx_b.card_key, ctx.card_key)

        # Mismatched trailing tag must not be stripped when variant differs
        row_mismatch = dict(row_tagged, variant="Brawl Champ")
        prod_m, ctx_m, _, is_matched_m, _ = match_collection_item(row_mismatch, indexes, "2026-11-20")
        self.assertFalse(is_matched_m)
        self.assertIsNone(prod_m)
        self.assertEqual(ctx_m.variant, "Brawl Champ")

    def test_distinct_pre_clamp_lots_merge_while_identical_raw_dates_fail(self):
        cards_catalog = {
            "101": {
                "productId": 101,
                "name": "V - Corporate Exile",
                "groupName": "Welcome to Night City - Beta",
                "printNumber": "006",
                "rarity": "Nova",
                "color": "Yellow",
                "cardType": "Legend",
            },
        }
        os.makedirs(self.cache_dir, exist_ok=True)
        with open(os.path.join(self.cache_dir, "cards.json"), "w", encoding="utf-8") as f:
            json.dump(cards_catalog, f)
        with open(os.path.join(self.cache_dir, "2026-09-11.json"), "w", encoding="utf-8") as f:
            json.dump({"date": "2026-09-11", "prices": {"101": {"Normal": {"marketPrice": 5.00}}}}, f)

        # Two distinct dates predating earliest_price_date (2026-09-11) clamp to 2026-09-11 and merge quantities
        pre_clamp_rows = [
            {"name": "V - Corporate Exile", "expansion": "Welcome to Night City - Beta", "printNumber": "006", "finish": "Standard", "totalQtyOwned": 1, "acquisitionDate": "2026-09-02"},
            {"name": "V - Corporate Exile", "expansion": "Welcome to Night City - Beta", "printNumber": "006", "finish": "Standard", "totalQtyOwned": 2, "acquisitionDate": "2026-09-05"},
        ]
        res = calculate_portfolio_valuation(
            date_str="2026-09-11",
            collection_path=None,
            cache_dir=self.cache_dir,
            db_path=self.db_path,
            force=True,
            collection_rows=pre_clamp_rows,
        )
        self.assertEqual(res["total_cards"], 3)
        self.assertEqual(res["unique_items"], 1)
        self.assertAlmostEqual(res["total_value"], 15.00, places=2)

        conn = sqlite3.connect(self.db_path)
        cur = conn.cursor()
        cur.execute("SELECT card_key, quantity, line_total FROM daily_snapshots WHERE date = '2026-09-11'")
        snap_rows = cur.fetchall()
        conn.close()
        self.assertEqual(snap_rows, [("Welcome to Night City - Beta::006::Standard::2026-09-11", 3, 15.00)])

        # Identical pre-clamp raw acquisitionDate values still collide and fail closed
        dup_pre_clamp_rows = [
            {"name": "V - Corporate Exile", "expansion": "Welcome to Night City - Beta", "printNumber": "006", "finish": "Standard", "totalQtyOwned": 1, "acquisitionDate": "2026-09-02"},
            {"name": "V - Corporate Exile", "expansion": "Welcome to Night City - Beta", "printNumber": "006", "finish": "Standard", "totalQtyOwned": 1, "acquisitionDate": "2026-09-02"},
        ]
        with self.assertRaises(CollectionValidationError):
            calculate_portfolio_valuation(
                date_str="2026-09-11",
                collection_path=None,
                cache_dir=self.cache_dir,
                db_path=self.db_path,
                force=True,
                collection_rows=dup_pre_clamp_rows,
            )

    def test_undated_and_pre_clamp_collision_rejected_regardless_of_order(self):
        cards_catalog = {
            "101": {
                "productId": 101,
                "name": "V - Corporate Exile",
                "groupName": "Welcome to Night City - Beta",
                "printNumber": "006",
                "rarity": "Nova",
                "color": "Yellow",
                "cardType": "Legend",
            },
        }
        os.makedirs(self.cache_dir, exist_ok=True)
        with open(os.path.join(self.cache_dir, "cards.json"), "w", encoding="utf-8") as f:
            json.dump(cards_catalog, f)
        with open(os.path.join(self.cache_dir, "2026-09-11.json"), "w", encoding="utf-8") as f:
            json.dump({"date": "2026-09-11", "prices": {"101": {"Normal": {"marketPrice": 5.00}}}}, f)

        undated = {"name": "V - Corporate Exile", "expansion": "Welcome to Night City - Beta", "printNumber": "006", "finish": "Standard", "totalQtyOwned": 1}
        pre_clamp = {"name": "V - Corporate Exile", "expansion": "Welcome to Night City - Beta", "printNumber": "006", "finish": "Standard", "totalQtyOwned": 1, "acquisitionDate": "2026-09-02"}

        for ordered_rows in ([undated, pre_clamp], [pre_clamp, undated]):
            with self.subTest(order=[r.get("acquisitionDate") for r in ordered_rows]):
                with self.assertRaises(CollectionValidationError):
                    calculate_portfolio_valuation(
                        date_str="2026-09-11",
                        collection_path=None,
                        cache_dir=self.cache_dir,
                        db_path=self.db_path,
                        force=True,
                        collection_rows=ordered_rows,
                    )

    def test_tag_first_csv_valuation_maps_stamped_variants_and_keeps_untagged_smasher(self):
        """7-column tagged CSV with date-only notes maps stamped lines to exact TCGplayer catalog products."""
        cards_file = os.path.join(self.cache_dir, "cards.json")
        with open(cards_file, "w", encoding="utf-8") as f:
            json.dump({
                "_groups": {},
                "719698": {
                    "productId": 719698,
                    "name": "Maman Brigitte - Spirit of Death",
                    "cleanName": "Maman Brigitte Spirit of Death",
                    "groupName": "Night City Brawl Season 1",
                    "printNumber": "015",
                    "rarity": "NR",
                    "color": "Blue",
                    "cardType": "Unit",
                },
                "733506": {
                    "productId": 733506,
                    "name": "Maman Brigitte - Spirit of Death (Brawl Champ)",
                    "cleanName": "Maman Brigitte Spirit of Death Brawl Champ",
                    "groupName": "Night City Brawl Season 1",
                    "printNumber": None,
                    "rarity": None,
                    "color": None,
                    "cardType": None,
                },
                "719694": {
                    "productId": 719694,
                    "name": "Wraith Marauders",
                    "cleanName": "Wraith Marauders",
                    "groupName": "Night City Brawl Season 1",
                    "printNumber": "011",
                    "rarity": "NR",
                    "color": "Red",
                    "cardType": "Unit",
                },
                "733502": {
                    "productId": 733502,
                    "name": "Wraith Marauders (Brawl Champ)",
                    "cleanName": "Wraith Marauders Brawl Champ",
                    "groupName": "Night City Brawl Season 1",
                    "printNumber": None,
                    "rarity": None,
                    "color": None,
                    "cardType": None,
                },
                "733735": {
                    "productId": 733735,
                    "name": "Sandevistan",
                    "cleanName": "Sandevistan",
                    "groupName": "Set 1 Promos",
                    "printNumber": "001",
                    "rarity": "NR",
                    "color": "Green",
                    "cardType": "Gear",
                },
                "733736": {
                    "productId": 733736,
                    "name": "Sandevistan (Top 4)",
                    "cleanName": "Sandevistan Top 4",
                    "groupName": "Set 1 Promos",
                    "printNumber": "003",
                    "rarity": "NR",
                    "color": "Green",
                    "cardType": "Gear",
                },
                "733739": {
                    "productId": 733739,
                    "name": "Adam Smasher - Metal Over Meat",
                    "cleanName": "Adam Smasher Metal Over Meat",
                    "groupName": "Set 1 Promos",
                    "printNumber": "002",
                    "rarity": "NR",
                    "color": "Yellow",
                    "cardType": "Unit",
                },
            }, f)

        price_file = os.path.join(self.cache_dir, "2026-11-24.json")
        with open(price_file, "w", encoding="utf-8") as f:
            json.dump({
                "date": "2026-11-24",
                "prices": {
                    "719698": {"Foil": {"marketPrice": 7.00}},
                    "733506": {"Foil": {"marketPrice": None, "midPrice": 79.00}},
                    "733502": {"Foil": {"marketPrice": None, "midPrice": 35.00}},
                    "733735": {"Foil": {"marketPrice": 18.35}},
                    "733736": {"Foil": {"marketPrice": 75.00}},
                    "733739": {"Foil": {"marketPrice": 44.66}},
                },
            }, f)

        csv_path = os.path.join(self.temp_dir.name, "tagged_collection.csv")
        with open(csv_path, "w", encoding="utf-8") as f:
            f.write(
                "name,expansion,printNumber,finish,totalQtyOwned,notes,tags\n"
                'Maman Brigitte - Spirit of Death,Night City Brawl Season 1,015,Foil,2,"2026-11-12: 1; 2026-11-22: 1",\n'
                'Maman Brigitte - Spirit of Death,Night City Brawl Season 1,015,Foil,1,"2026-11-07: 1","Brawl Champ"\n'
                'Wraith Marauders,Night City Brawl Season 1,011,Foil,1,"2026-11-21: 1","Brawl Champ"\n'
                'Sandevistan,Night City Showdown S1,001,Foil,1,"2026-11-14: 1",\n'
                'Sandevistan,Night City Showdown S1,001,Foil,1,"2026-11-14: 1","Top 4"\n'
                'Adam Smasher - Metal Over Meat,Night City Showdown S1,002,Foil,1,"2026-11-14: 1",\n'
            )

        res = calculate_portfolio_valuation(
            date_str="2026-11-24",
            collection_path=csv_path,
            cache_dir=self.cache_dir,
            db_path=self.db_path,
            force=True,
        )
        self.assertEqual(res["total_cards"], 7)
        self.assertAlmostEqual(res["total_value"], round(2 * 7.00 + 79.00 + 35.00 + 18.35 + 75.00 + 44.66, 2), places=2)

        conn = sqlite3.connect(self.db_path)
        cur = conn.cursor()
        cur.execute("SELECT card_key, product_id, variant FROM card_metadata ORDER BY card_key")
        meta = {r[0]: (r[1], r[2]) for r in cur.fetchall()}
        conn.close()

        self.assertEqual(meta["Night City Brawl Season 1::015::Brawl Champ::Foil::2026-11-07"], (733506, "Brawl Champ"))
        self.assertEqual(meta["Night City Brawl Season 1::011::Brawl Champ::Foil::2026-11-21"], (733502, "Brawl Champ"))
        self.assertEqual(meta["Set 1 Promos::001::Foil::2026-11-14"], (733735, None))
        self.assertEqual(meta["Set 1 Promos::003::Foil::2026-11-14"], (733736, None))
        self.assertEqual(meta["Set 1 Promos::002::Foil::2026-11-14"], (733739, None))

    def _build_judge_fixture(self):
        base_ncb = {
            "productId": 719698,
            "name": "Maman Brigitte - Spirit of Death",
            "cleanName": "Maman Brigitte Spirit of Death",
            "groupId": 24884,
            "groupName": "Night City Brawl Season 1",
            "printNumber": "015",
            "rarity": "NR",
            "color": "Blue",
            "cardType": "Unit",
        }
        champ_ncb = {
            "productId": 733506,
            "name": "Maman Brigitte - Spirit of Death (Brawl Champ)",
            "cleanName": "Maman Brigitte Spirit of Death Brawl Champ",
            "groupId": 24884,
            "groupName": "Night City Brawl Season 1",
            "printNumber": None,
            "rarity": None,
            "color": None,
            "cardType": None,
        }
        judge_prod = {
            "productId": 735296,
            "name": "Maman Brigitte - Spirit of Death",
            "cleanName": "Maman Brigitte Spirit of Death",
            "groupId": 24927,
            "groupName": "Judge Promos",
            "printNumber": "037",
            "rarity": "NR",
            "color": "Blue",
            "cardType": "Unit",
        }
        unmatched_ncb = {
            "productId": 719694,
            "name": "Wraith Marauders",
            "cleanName": "Wraith Marauders",
            "groupId": 24884,
            "groupName": "Night City Brawl Season 1",
            "printNumber": "011",
            "rarity": "NR",
            "color": "Red",
            "cardType": "Unit",
        }
        indexes = {
            "by_group_pnum": {
                ("night city brawl season 1", "015"): base_ncb,
                ("night city brawl season 1", "011"): unmatched_ncb,
                ("judge promos", "037"): judge_prod,
            },
            "by_group_name": {
                ("night city brawl season 1", "maman brigitte - spirit of death"): base_ncb,
                ("night city brawl season 1", "maman brigitte - spirit of death (brawl champ)"): champ_ncb,
                ("judge promos", "maman brigitte - spirit of death"): judge_prod,
            },
            "by_group_clean_name": {
                ("night city brawl season 1", "maman brigitte spirit of death"): base_ncb,
                ("night city brawl season 1", "maman brigitte spirit of death brawl champ"): champ_ncb,
                ("judge promos", "maman brigitte spirit of death"): judge_prod,
            },
            "by_name": {},
        }
        catalog = {
            "_groups": {
                "24884": {"name": "Night City Brawl Season 1"},
                "24927": {"name": "Judge Promos"},
            },
            "719698": base_ncb,
            "733506": champ_ncb,
            "735296": judge_prod,
            "719694": unmatched_ncb,
        }
        return indexes, catalog

    def _write_judge_price_caches(self):
        with open(os.path.join(self.cache_dir, "2026-12-18.json"), "w", encoding="utf-8") as f:
            json.dump({
                "date": "2026-12-18",
                "prices": {
                    "719698": {"Foil": {"marketPrice": 6.50}},
                    "733506": {"Foil": {"marketPrice": 79.00}},
                    "735296": {"Foil": {"marketPrice": 3.75}},
                    "719694": {"Foil": {"marketPrice": 12.00}},
                },
            }, f)
        with open(os.path.join(self.cache_dir, "2026-12-19.json"), "w", encoding="utf-8") as f:
            json.dump({
                "date": "2026-12-19",
                "prices": {
                    "719698": {"Foil": {"marketPrice": 7.00}},
                    "733506": {"Foil": {"marketPrice": 80.00}},
                    "735296": {"Foil": {"marketPrice": 4.25}},
                    "719694": {"Foil": {"marketPrice": 12.50}},
                },
            }, f)

    def test_match_collection_item_judge_routing(self):
        indexes, _ = self._build_judge_fixture()

        # NCB #015 tagged Judge resolves via base_prod's TCGplayer spelling and clears base-card fallback_price
        row_diff_name = {
            "name": "Maman Brigitte: Spirit of Death",
            "expansion": "Night City Brawl Season 1",
            "printNumber": "015",
            "finish": "Foil",
            "totalQtyOwned": 1,
            "price": 6.50,
            "variant": "Judge",
        }
        prod_j, ctx_j, _, is_matched_j, _ = match_collection_item(row_diff_name, indexes, "2026-12-19")
        self.assertTrue(is_matched_j)
        self.assertEqual(prod_j["productId"], 735296)
        self.assertEqual(ctx_j.expansion, "Judge Promos")
        self.assertEqual(ctx_j.print_number, "037")
        self.assertIsNone(ctx_j.variant)
        self.assertEqual(ctx_j.card_key, "Judge Promos::037::Foil::2026-12-19")
        self.assertEqual(ctx_j.fallback_price, 0.0)

        # Matched Brawl Champ line on a base printing also clears base-card fallback_price
        row_brawl = {
            "name": "Maman Brigitte - Spirit of Death",
            "expansion": "Night City Brawl Season 1",
            "printNumber": "015",
            "finish": "Foil",
            "totalQtyOwned": 1,
            "price": 6.50,
            "variant": "Brawl Champ",
        }
        prod_b, ctx_b, _, is_matched_b, _ = match_collection_item(row_brawl, indexes, "2026-12-19")
        self.assertTrue(is_matched_b)
        self.assertEqual(prod_b["productId"], 733506)
        self.assertEqual(ctx_b.fallback_price, 0.0)

        # Native Judge Promos row carrying a Judge tag resolves identically and preserves its own fallback_price
        row_native = {
            "name": "Maman Brigitte - Spirit of Death",
            "expansion": "Judge Promos",
            "printNumber": "037",
            "finish": "Foil",
            "totalQtyOwned": 1,
            "price": 3.75,
            "variant": "Judge",
        }
        _, ctx_n, _, is_matched_n, _ = match_collection_item(row_native, indexes, "2026-12-19")
        self.assertTrue(is_matched_n)
        self.assertEqual(ctx_n.card_key, ctx_j.card_key)
        self.assertEqual(ctx_n.fallback_price, 3.75)

        # Unmatched native Judge Promos row carrying a Judge tag also preserves its own fallback_price
        row_native_unmatched = {
            "name": "Unlisted Promo",
            "expansion": "Judge Promos",
            "printNumber": "099",
            "finish": "Foil",
            "totalQtyOwned": 1,
            "price": 15.00,
            "variant": "Judge",
        }
        prod_nu, ctx_nu, _, is_matched_nu, _ = match_collection_item(row_native_unmatched, indexes, "2026-12-19")
        self.assertFalse(is_matched_nu)
        self.assertIsNone(prod_nu)
        self.assertEqual(ctx_nu.fallback_price, 15.00)

        # Unmatched Judge and Brawl Champ rows stay unmatched and clear base-card CSV fallback_price
        for variant in ("Judge", "Brawl Champ"):
            row_missing = {
                "name": "Wraith Marauders",
                "expansion": "Night City Brawl Season 1",
                "printNumber": "011",
                "finish": "Foil",
                "totalQtyOwned": 1,
                "price": 12.50,
                "variant": variant,
            }
            prod_m, ctx_m, _, is_matched_m, _ = match_collection_item(row_missing, indexes, "2026-12-19")
            self.assertFalse(is_matched_m)
            self.assertIsNone(prod_m)
            self.assertEqual(ctx_m.variant, variant)
            self.assertEqual(ctx_m.expansion, "Night City Brawl Season 1")
            self.assertEqual(ctx_m.fallback_price, 0.0)

    def test_judge_rekey_coexistence_and_unmatched_price_isolation(self):
        _, catalog = self._build_judge_fixture()
        with open(os.path.join(self.temp_dir.name, "cards.json"), "w", encoding="utf-8") as f:
            json.dump(catalog, f)
        self._write_judge_price_caches()

        # First day: copy entered untagged as NCB #015 establishes a 6.50 baseline
        untagged_csv = os.path.join(self.temp_dir.name, "judge_untagged.csv")
        with open(untagged_csv, "w", encoding="utf-8") as f:
            f.write(
                "name,expansion,printNumber,finish,totalQtyOwned,notes,tags\n"
                'Maman Brigitte - Spirit of Death,Night City Brawl Season 1,015,Foil,2,"2026-12-18: 2",\n'
            )
        calculate_portfolio_valuation(
            date_str="2026-12-18",
            collection_path=untagged_csv,
            cache_dir=self.cache_dir,
            db_path=self.db_path,
            force=True,
        )

        # Second day: Judge copy re-keys to 735296's baseline; unmatched Judge CSV row ignores base price
        tagged_csv = os.path.join(self.temp_dir.name, "judge_tagged.csv")
        with open(tagged_csv, "w", encoding="utf-8") as f:
            f.write(
                "name,expansion,printNumber,finish,totalQtyOwned,price,notes,tags\n"
                'Maman Brigitte - Spirit of Death,Night City Brawl Season 1,015,Foil,1,,"2026-12-18: 1",\n'
                'Maman Brigitte - Spirit of Death,Night City Brawl Season 1,015,Foil,1,,"2026-12-19: 1","Brawl Champ"\n'
                'Maman Brigitte - Spirit of Death,Night City Brawl Season 1,015,Foil,1,,"2026-12-18: 1 (Judge)","Judge"\n'
                'Wraith Marauders,Night City Brawl Season 1,011,Foil,1,12.50,"2026-12-19: 1","Judge"\n'
            )
        res = calculate_portfolio_valuation(
            date_str="2026-12-19",
            collection_path=tagged_csv,
            cache_dir=self.cache_dir,
            db_path=self.db_path,
            force=True,
        )
        self.assertEqual(res["total_cards"], 4)
        self.assertAlmostEqual(res["total_value"], round(7.00 + 80.00 + 4.25, 2), places=2)

        conn = sqlite3.connect(self.db_path)
        cur = conn.cursor()
        cur.execute("SELECT card_key, product_id, variant, baseline_market_price FROM card_metadata")
        meta = {r[0]: (r[1], r[2], r[3]) for r in cur.fetchall()}
        cur.execute("SELECT card_key, unit_market_price FROM daily_snapshots WHERE date = '2026-12-19'")
        snaps = dict(cur.fetchall())
        conn.close()

        self.assertEqual(meta["Night City Brawl Season 1::015::Foil::2026-12-18"], (719698, None, 6.50))
        self.assertEqual(meta["Night City Brawl Season 1::015::Brawl Champ::Foil::2026-12-19"], (733506, "Brawl Champ", 80.00))
        self.assertEqual(meta["Judge Promos::037::Foil::2026-12-18"], (735296, None, 3.75))
        unmatched_key = "Night City Brawl Season 1::011::Judge::Foil::2026-12-19"
        self.assertEqual(meta[unmatched_key], (None, "Judge", None))
        self.assertIsNone(snaps[unmatched_key])

    def test_judge_duplicate_key_collision_fails_closed(self):
        _, catalog = self._build_judge_fixture()
        with open(os.path.join(self.temp_dir.name, "cards.json"), "w", encoding="utf-8") as f:
            json.dump(catalog, f)
        self._write_judge_price_caches()

        collision_csv = os.path.join(self.temp_dir.name, "judge_collision.csv")
        with open(collision_csv, "w", encoding="utf-8") as f:
            f.write(
                "name,expansion,printNumber,finish,totalQtyOwned,notes,tags\n"
                'Maman Brigitte - Spirit of Death,Night City Brawl Season 1,015,Foil,1,"2026-12-18: 1","Judge"\n'
                'Maman Brigitte - Spirit of Death,Judge Promos,037,Foil,1,"2026-12-18: 1",\n'
            )
        fresh_db_path = os.path.join(self.temp_dir.name, "judge_collision.db")
        with self.assertRaises(CollectionValidationError) as err_ctx:
            calculate_portfolio_valuation(
                date_str="2026-12-19",
                collection_path=collision_csv,
                cache_dir=self.cache_dir,
                db_path=fresh_db_path,
                force=True,
            )
        self.assertIn("Duplicate valuation key collision", str(err_ctx.exception))

    def test_matched_routed_judge_without_catalog_price_ignores_base_csv_price(self):
        _, catalog = self._build_judge_fixture()
        with open(os.path.join(self.temp_dir.name, "cards.json"), "w", encoding="utf-8") as f:
            json.dump(catalog, f)
        with open(os.path.join(self.cache_dir, "2026-12-19.json"), "w", encoding="utf-8") as f:
            json.dump({
                "date": "2026-12-19",
                "prices": {
                    "719698": {"Foil": {"marketPrice": 6.50}},
                },
            }, f)

        csv_path = os.path.join(self.temp_dir.name, "judge_no_price.csv")
        with open(csv_path, "w", encoding="utf-8") as f:
            f.write(
                "name,expansion,printNumber,finish,totalQtyOwned,price,notes,tags\n"
                'Maman Brigitte - Spirit of Death,Night City Brawl Season 1,015,Foil,1,6.50,"2026-12-19: 1","Judge"\n'
            )
        fresh_db_path = os.path.join(self.temp_dir.name, "judge_no_price.db")
        res = calculate_portfolio_valuation(
            date_str="2026-12-19",
            collection_path=csv_path,
            cache_dir=self.cache_dir,
            db_path=fresh_db_path,
            force=True,
        )
        self.assertEqual(res["total_cards"], 1)
        self.assertEqual(res["total_value"], 0.0)

        conn = sqlite3.connect(fresh_db_path)
        cur = conn.cursor()
        cur.execute("SELECT card_key, product_id, baseline_market_price FROM card_metadata")
        meta = {r[0]: (r[1], r[2]) for r in cur.fetchall()}
        cur.execute("SELECT card_key, unit_market_price FROM daily_snapshots WHERE date = '2026-12-19'")
        snaps = dict(cur.fetchall())
        conn.close()

        key = "Judge Promos::037::Foil::2026-12-19"
        self.assertEqual(meta[key], (735296, None))
        self.assertIsNone(snaps[key])

    def test_eor_stamped_tags_resolve_to_catalog_entry_and_non_eor_champion_clears_fallback(self):
        catalog = {
            "_groups": {
                "24883": {"name": "Edgerunner Open Season 1"},
                "24884": {"name": "Night City Brawl Season 1"},
            },
            "718541": {
                "productId": 718541,
                "name": "Industrial Assembly",
                "groupName": "Edgerunner Open Season 1",
                "printNumber": "004",
                "rarity": "NR",
                "color": "Red",
                "cardType": "Program",
            },
            "739591": {
                "productId": 739591,
                "name": "Industrial Assembly (Open Regional)",
                "groupName": "Edgerunner Open Season 1",
                "printNumber": "008",
                "rarity": "NR",
                "color": "Red",
                "cardType": "Program",
            },
            "718545": {
                "productId": 718545,
                "name": "Dexter DeShawn - Off the Grid",
                "groupName": "Edgerunner Open Season 1",
                "printNumber": "012",
                "rarity": "NR",
                "color": "Red",
                "cardType": "Legend",
            },
            "739605": {
                "productId": 739605,
                "name": "Dexter DeShawn - Off the Grid (Finalist)",
                "groupName": "Edgerunner Open Season 1",
                "printNumber": "020",
                "rarity": "NR",
                "color": None,
                "cardType": None,
            },
            "739607": {
                "productId": 739607,
                "name": "Dexter DeShawn - Off the Grid (Champion)",
                "groupName": "Edgerunner Open Season 1",
                "printNumber": "024",
                "rarity": "NR",
                "color": None,
                "cardType": None,
            },
            "739585": {
                "productId": 739585,
                "name": "Guts - Rebecca's Carnage",
                "groupName": "Edgerunner Open Season 1",
                "printNumber": "055",
                "rarity": "NR",
                "color": "Red",
                "cardType": "Gear",
            },
            "719698": {
                "productId": 719698,
                "name": "Maman Brigitte - Spirit of Death",
                "groupName": "Night City Brawl Season 1",
                "printNumber": "015",
                "rarity": "NR",
                "color": "Blue",
                "cardType": "Unit",
            },
        }
        cards_file = os.path.join(self.temp_dir.name, "cards.json")
        with open(cards_file, "w", encoding="utf-8") as f:
            json.dump(catalog, f)
        with open(os.path.join(self.cache_dir, "2026-12-27.json"), "w", encoding="utf-8") as f:
            json.dump({"date": "2026-12-27", "prices": {}}, f)

        _, indexes = load_price_catalog(self.cache_dir, "2026-12-27")
        cases = [
            ("Industrial Assembly", "Edgerunner Open Season 1", "004", "Open Regional", 739591, "008", "Red", "Program"),
            ("Dexter DeShawn - Off the Grid", "Edgerunner Open Season 1", "012", "Finalist", 739605, "020", "Red", "Legend"),
            ("Dexter DeShawn - Off the Grid", "Edgerunner Open Season 1", "012", "Champion", 739607, "024", "Red", "Legend"),
            ("Guts - Rebecca's Carnage", "Edgerunner Open Season 1", "055", "Champion", 739585, "055", "Red", "Gear"),
        ]
        for name, exp, base_pnum, tag, exp_pid, exp_pnum, exp_color, exp_type in cases:
            prod, ctx, _dkey, matched, _label = match_collection_item(
                {
                    "name": name,
                    "expansion": exp,
                    "printNumber": base_pnum,
                    "finish": "Foil",
                    "totalQtyOwned": 1,
                    "price": 50.0,
                    "variant": tag,
                },
                indexes,
                "2026-12-27",
            )
            self.assertTrue(matched)
            self.assertEqual(prod["productId"], exp_pid)
            self.assertEqual(ctx.print_number, exp_pnum)
            self.assertIsNone(ctx.variant)
            self.assertEqual(ctx.fallback_price, 0.0)
            self.assertEqual(ctx.color, exp_color)
            self.assertEqual(ctx.card_type, exp_type)
            self.assertEqual(ctx.card_key, f"{exp}::{exp_pnum}::Foil::2026-12-27")

        # Mismatched stamp tag on EOR #055 stays unmatched and clears fallback_price
        _prod, ctx_mismatch, _dkey, matched_mismatch, _label = match_collection_item(
            {
                "name": "Guts - Rebecca's Carnage",
                "expansion": "Edgerunner Open Season 1",
                "printNumber": "055",
                "finish": "Foil",
                "totalQtyOwned": 1,
                "price": 50.0,
                "variant": "Finalist",
            },
            indexes,
            "2026-12-27",
        )
        self.assertFalse(matched_mismatch)
        self.assertEqual(ctx_mismatch.fallback_price, 0.0)
        self.assertEqual(ctx_mismatch.variant, "Finalist")

        # Non-EOR Champion tag does not match EOR products and safely clears fallback_price
        _prod, ctx_other, _dkey, matched_other, _label = match_collection_item(
            {
                "name": "Maman Brigitte - Spirit of Death",
                "expansion": "Night City Brawl Season 1",
                "printNumber": "015",
                "finish": "Foil",
                "totalQtyOwned": 1,
                "price": 12.0,
                "variant": "Champion",
            },
            indexes,
            "2026-12-27",
        )
        self.assertFalse(matched_other)
        self.assertEqual(ctx_other.fallback_price, 0.0)
        self.assertEqual(ctx_other.variant, "Champion")

    def test_eor_055_champion_tagged_valuation_uses_catalog_market_price(self):
        cards_file = os.path.join(self.temp_dir.name, "cards.json")
        with open(cards_file, "w", encoding="utf-8") as f:
            json.dump({
                "_groups": {
                    "24883": {"name": "Edgerunner Open Season 1"},
                },
                "739585": {
                    "productId": 739585,
                    "name": "Guts - Rebecca's Carnage",
                    "cleanName": "Guts Rebeccas Carnage",
                    "groupName": "Edgerunner Open Season 1",
                    "printNumber": "055",
                    "rarity": "NR",
                    "color": "Red",
                    "cardType": "Gear",
                },
            }, f)

        price_file = os.path.join(self.cache_dir, "2026-12-27.json")
        with open(price_file, "w", encoding="utf-8") as f:
            json.dump({
                "date": "2026-12-27",
                "prices": {
                    "739585": {"Foil": {"marketPrice": 123.45}},
                },
            }, f)

        csv_path = os.path.join(self.temp_dir.name, "eor_055_champion.csv")
        with open(csv_path, "w", encoding="utf-8") as f:
            f.write(
                "name,expansion,printNumber,finish,totalQtyOwned,notes,tags\n"
                'Guts - Rebecca\'s Carnage,Edgerunner Open Season 1,055,Foil,1,"2026-12-27: 1","Champion"\n'
            )

        res = calculate_portfolio_valuation(
            date_str="2026-12-27",
            collection_path=csv_path,
            cache_dir=self.cache_dir,
            db_path=self.db_path,
            force=True,
        )
        self.assertEqual(res["total_cards"], 1)
        self.assertAlmostEqual(res["total_value"], 123.45, places=2)

        conn = sqlite3.connect(self.db_path)
        cur = conn.cursor()
        cur.execute("SELECT card_key, product_id, variant FROM card_metadata")
        meta = {r[0]: (r[1], r[2]) for r in cur.fetchall()}
        cur.execute("SELECT card_key, unit_market_price FROM daily_snapshots WHERE date = '2026-12-27'")
        snaps = dict(cur.fetchall())
        conn.close()

        key = "Edgerunner Open Season 1::055::Foil::2026-12-27"
        self.assertEqual(meta, {key: (739585, None)})
        self.assertAlmostEqual(snaps[key], 123.45, places=2)


class TestReportFormatting(unittest.TestCase):

    def test_rarity_icons_canon(self):
        self.assertEqual(RARITY_ICONS["Common"], "▽")
        self.assertEqual(RARITY_ICONS["Uncommon"], "△")
        self.assertEqual(RARITY_ICONS["Rare"], "◇")
        self.assertEqual(RARITY_ICONS["Epic"], "◈")
        self.assertEqual(RARITY_ICONS["Secret"], "◆")
        self.assertEqual(RARITY_ICONS["Iconic"], "★")
        self.assertEqual(RARITY_ICONS["Nova"], "▣")

    def test_format_rarity(self):
        self.assertEqual(format_rarity("Common"), "▽ Common")
        self.assertEqual(format_rarity("Uncommon"), "△ Uncommon")
        self.assertEqual(format_rarity("Epic"), "◈ Epic")
        self.assertEqual(format_rarity("Secret"), "◆ Secret")
        self.assertEqual(format_rarity("Common", bold=True), "**▽ Common**")
        self.assertEqual(format_rarity("Uncommon", bold=True), "**△ Uncommon**")
        self.assertEqual(format_rarity("Epic", bold=True), "**◈ Epic**")
        self.assertEqual(format_rarity("Secret", bold=True), "**◆ Secret**")


if __name__ == "__main__":
    unittest.main()
