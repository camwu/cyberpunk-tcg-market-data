"""
Unit and integration tests for WNC Iconic cards comparison engine and CLI subcommand.
"""

import csv
import io
import json
import os
from pathlib import Path
import shutil
import sqlite3
import subprocess
import tempfile
import unittest
from unittest.mock import patch, MagicMock

import run_tracker
from tracker.config import TrackerConfig
from tracker.iconics import (
    _load_catalog_and_price_context,
    compute_quantiles,
    extract_finish_price,
    format_currency_diff,
    format_console_summary,
    load_iconic_pairs,
    load_ncb_cards,
    load_ncb_champ_cards,
    build_tier_summary,
    resolve_card_price_unbounded,
    resolve_product_finish,
    run_iconics_comparison,
    IconicCardPair,
    PromoSetCard,
    TierSummary,
    TIER_MAP,
)
from tracker.iconics_common import load_validated_collection_rows
from tracker.iconics_html import (
    _SET_STATE_JS,
    _build_card_trajectory,
    _render_card_tile,
    build_edition_trajectories,
    build_ncb_trajectories,
    generate_html_dashboard,
    generate_svg_chart,
    load_collection_acquisitions,
    serialize_json_for_script,
)
from tracker.validation import CollectionValidationError


class TestIconicsEngine(unittest.TestCase):

    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.test_dir = Path(self.temp_dir.name)

        # Mock catalog with 3 pairs: 1 Legend (141), 1 Other (159), 1 Secret (168)
        self.mock_catalog = {
            "_groups": {
                "1": {"name": "Welcome to Night City - Beta"},
                "2": {"name": "Welcome to Night City - Retail"},
            },
            "101": {
                "productId": 101,
                "name": "Adam Smasher - Ender of Legends",
                "groupName": "Welcome to Night City - Beta",
                "printNumber": "B141",
                "rarity": "IL",
                "color": "Red",
                "cardType": "Legend",
            },
            "102": {
                "productId": 102,
                "name": "Adam Smasher - Ender of Legends",
                "groupName": "Welcome to Night City - Retail",
                "printNumber": "141",
                "rarity": "IL",
                "color": "Red",
                "cardType": "Legend",
            },
            "201": {
                "productId": 201,
                "name": "Johnny Silverhand - Never Stop Fighting",
                "groupName": "Welcome to Night City - Beta",
                "printNumber": "B159",
                "rarity": "IO",
                "color": "Yellow",
                "cardType": "Unit",
            },
            "202": {
                "productId": 202,
                "name": "Johnny Silverhand - Never Stop Fighting",
                "groupName": "Welcome to Night City - Retail",
                "printNumber": "159",
                "rarity": "IO",
                "color": "Yellow",
                "cardType": "Unit",
            },
            "301": {
                "productId": 301,
                "name": "Judy Alvarez - Nothing to Doubt",
                "groupName": "Welcome to Night City - Beta",
                "printNumber": "B168",
                "rarity": "IS",
                "color": "Blue",
                "cardType": "Unit",
            },
            "302": {
                "productId": 302,
                "name": "Judy Alvarez - Nothing to Doubt",
                "groupName": "Welcome to Night City - Retail",
                "printNumber": "168",
                "rarity": "IS",
                "color": "Blue",
                "cardType": "Unit",
            },
        }

        self.cards_file = self.test_dir / "cards.json"
        self.cards_file.write_text(json.dumps(self.mock_catalog), encoding="utf-8")

        self.prices_dir = self.test_dir / "prices"
        self.prices_dir.mkdir(parents=True, exist_ok=True)

        self.latest_prices = {
            "date": "2026-11-09",
            "prices": {
                "101": {"Foil": {"marketPrice": 100.0}},
                "102": {"Foil": {"marketPrice": 80.0}},
                "201": {"Foil": {"marketPrice": 30.0}},
                "202": {"Foil": {"marketPrice": 40.0}},
                "301": {"Foil": {"marketPrice": 500.0}},
                "302": {"Foil": {"marketPrice": 400.0}},
            },
        }
        (self.prices_dir / "latest.json").write_text(json.dumps(self.latest_prices), encoding="utf-8")

        # Mock collection CSV
        self.collection_csv = self.test_dir / "active_collection.csv"
        csv_rows = [
            "name,expansion,printNumber,finish,totalQtyOwned",
            "Adam Smasher,Welcome to Night City - Beta,B141,Foil,1",
            "Johnny Silverhand,Welcome to Night City - Beta,B159,Foil,2",
            "Adam Smasher,Welcome to Night City - Retail,141,Foil,1",
        ]
        self.collection_csv.write_text("\n".join(csv_rows) + "\n", encoding="utf-8")

    def tearDown(self):
        self.temp_dir.cleanup()

    def test_compute_quantiles_empty_returns_all_none(self):
        self.assertEqual(compute_quantiles([]), (None, None, None, None, None))

    def test_compute_quantiles_under_four_items_returns_none_for_quartiles(self):
        # 1 item
        q_min, q25, med, q75, q_max = compute_quantiles([25.0])
        self.assertEqual((q_min, q25, med, q75, q_max), (25.0, None, 25.0, None, 25.0))

        # 2 items
        q_min, q25, med, q75, q_max = compute_quantiles([10.0, 30.0])
        self.assertEqual((q_min, q25, med, q75, q_max), (10.0, None, 20.0, None, 30.0))

        # 3 items
        q_min, q25, med, q75, q_max = compute_quantiles([10.0, 20.0, 30.0])
        self.assertEqual((q_min, q25, med, q75, q_max), (10.0, None, 20.0, None, 30.0))

    def test_compute_quantiles_four_or_more_items(self):
        vals = [10.0, 20.0, 30.0, 40.0, 50.0]
        q_min, q25, med, q75, q_max = compute_quantiles(vals)
        self.assertEqual(q_min, 10.0)
        self.assertEqual(med, 30.0)
        self.assertEqual(q_max, 50.0)
        self.assertIsNotNone(q25)
        self.assertIsNotNone(q75)
        self.assertTrue(q25 < med < q75)

    def test_extract_finish_price_strictly_checks_preferred_finish(self):
        # Card has only Normal finish, asking for Foil must return None (no silent fallback)
        p_data = {"Normal": {"marketPrice": 15.0}}
        self.assertIsNone(extract_finish_price(p_data, "Foil"))

        # Asking for Standard matches Normal alias
        self.assertEqual(extract_finish_price(p_data, "Standard"), 15.0)

        # Asking for Foil matches Foil
        foil_data = {"Foil": {"marketPrice": 25.0}}
        self.assertEqual(extract_finish_price(foil_data, "Foil"), 25.0)
        self.assertIsNone(extract_finish_price(foil_data, "Standard"))

    def test_resolve_product_finish_recognizes_zero_dollar_key(self):
        latest = {"999": {"Foil": {"marketPrice": 0.0}}}
        finish = resolve_product_finish(999, "Card 999", latest, [], {})
        self.assertEqual(finish, "Foil")

    def test_resolve_product_finish_multiple_finishes_raises(self):
        latest = {"999": {"Foil": {"marketPrice": 10.0}, "Normal": {"marketPrice": 5.0}}}
        with self.assertRaises(ValueError) as ctx:
            resolve_product_finish(999, "Card 999", latest, [], {})
        self.assertIn("Ambiguous multiple finishes for Card 999", str(ctx.exception))
        self.assertIn("productId=999", str(ctx.exception))

    def test_resolve_product_finish_missing_product_raises_fail_closed(self):
        with self.assertRaises(ValueError) as ctx:
            resolve_product_finish(999, "Unpriced Card", {}, [], {})
        self.assertIn("No price records or finish keys found across catalog history for Unpriced Card", str(ctx.exception))
        self.assertIn("productId=999", str(ctx.exception))

    def test_non_foil_derived_finish_accepted_and_mismatch_warned(self):
        # Set card 101 and 102 to have Normal finish in prices
        prices_normal = {
            "date": "2026-11-09",
            "prices": {
                "101": {"Normal": {"marketPrice": 50.0}},
                "102": {"Normal": {"marketPrice": 40.0}},
                "201": {"Foil": {"marketPrice": 30.0}},
                "202": {"Foil": {"marketPrice": 40.0}},
                "301": {"Foil": {"marketPrice": 500.0}},
                "302": {"Foil": {"marketPrice": 400.0}},
            },
        }
        (self.prices_dir / "latest.json").write_text(json.dumps(prices_normal), encoding="utf-8")

        # Collection with card 141 having 1 Standard (should be accepted) and 1 Foil (should be warned/skipped)
        col_file = self.test_dir / "standard_finish_test.csv"
        rows = [
            "name,expansion,printNumber,finish,totalQtyOwned",
            "Adam Smasher,Welcome to Night City - Beta,B141,Standard,2",  # Matching derived finish
            "Adam Smasher,Welcome to Night City - Beta,B141,Foil,1",      # Mismatch (derived is Standard)
        ]
        col_file.write_text("\n".join(rows) + "\n", encoding="utf-8")

        stderr_buf = io.StringIO()
        with patch("sys.stderr", stderr_buf):
            pairs, _, _ = load_iconic_pairs(
                cards_path=self.cards_file,
                prices_dir=self.prices_dir,
                collection_path=str(col_file),
            )

        p141 = next(p for p in pairs if p.print_number == "141")
        self.assertEqual(p141.valid_finish, "Standard")
        self.assertEqual(p141.beta_owned, 2)
        self.assertIn("Warning: Collection row for Welcome to Night City - Beta #B141 has finish 'Foil' but card is Standard-only. Excluding.", stderr_buf.getvalue())

    def test_rarity_mismatch_between_beta_and_retail_raises(self):
        bad_catalog = dict(self.mock_catalog)
        bad_catalog["101"] = dict(bad_catalog["101"], rarity="IL")
        bad_catalog["102"] = dict(bad_catalog["102"], rarity="IS")  # Mismatched rarity
        bad_file = self.test_dir / "mismatched_rarity.json"
        bad_file.write_text(json.dumps(bad_catalog), encoding="utf-8")

        with self.assertRaises(ValueError) as ctx:
            load_iconic_pairs(cards_path=bad_file, prices_dir=self.prices_dir)
        self.assertIn("Rarity mismatch between Beta (IL) and Retail (IS)", str(ctx.exception))

    def test_finish_mismatch_between_beta_and_retail_raises(self):
        # Beta is Foil, Retail is Normal
        prices_conflict = {
            "date": "2026-11-09",
            "prices": {
                "101": {"Foil": {"marketPrice": 100.0}},
                "102": {"Normal": {"marketPrice": 80.0}},  # Conflict
                "201": {"Foil": {"marketPrice": 30.0}},
                "202": {"Foil": {"marketPrice": 40.0}},
                "301": {"Foil": {"marketPrice": 500.0}},
                "302": {"Foil": {"marketPrice": 400.0}},
            },
        }
        (self.prices_dir / "latest.json").write_text(json.dumps(prices_conflict), encoding="utf-8")

        with self.assertRaises(ValueError) as ctx:
            load_iconic_pairs(cards_path=self.cards_file, prices_dir=self.prices_dir)
        self.assertIn("Finish mismatch between Beta (Foil) and Retail (Standard)", str(ctx.exception))

    def test_load_iconic_pairs_success(self):
        pairs, col_name, col_mtime = load_iconic_pairs(
            cards_path=self.cards_file,
            prices_dir=self.prices_dir,
            collection_path=str(self.collection_csv),
        )
        self.assertEqual(len(pairs), 3)
        self.assertEqual(col_name, "active_collection.csv")
        self.assertIsNotNone(col_mtime)

        # Check pair 141 (Legends)
        p141 = next(p for p in pairs if p.print_number == "141")
        self.assertEqual(p141.tier, "Legends")
        self.assertEqual(p141.valid_finish, "Foil")
        self.assertEqual(p141.beta_price, 100.0)
        self.assertEqual(p141.retail_price, 80.0)
        self.assertEqual(p141.spread, 20.0)
        self.assertAlmostEqual(p141.beta_premium_pct, 25.0)
        self.assertEqual(p141.color, "Red")
        self.assertEqual(p141.card_type, "Legend")
        self.assertEqual(p141.beta_owned, 1)
        self.assertEqual(p141.retail_owned, 1)
        self.assertTrue(p141.pair_complete)

    def test_dynamic_orphan_validation_raises(self):
        bad_catalog = dict(self.mock_catalog)
        del bad_catalog["102"]
        bad_file = self.test_dir / "bad_cards.json"
        bad_file.write_text(json.dumps(bad_catalog), encoding="utf-8")

        with self.assertRaises(ValueError) as ctx:
            load_iconic_pairs(cards_path=bad_file, prices_dir=self.prices_dir)
        self.assertIn("Orphaned Beta print numbers without Retail pair: 141", str(ctx.exception))

    def test_unbounded_price_carry_forward_and_caching(self):
        latest = {"date": "2026-11-09", "prices": {"101": {"Foil": {"marketPrice": 0.0}}}}
        (self.prices_dir / "latest.json").write_text(json.dumps(latest), encoding="utf-8")

        old_snapshot = {"date": "2026-09-25", "prices": {"101": {"Foil": {"marketPrice": 95.50}}}}
        (self.prices_dir / "2026-09-25.json").write_text(json.dumps(old_snapshot), encoding="utf-8")

        hist_files = [self.prices_dir / "2026-09-25.json"]
        cache = {}
        price = resolve_card_price_unbounded(101, "Foil", latest["prices"], hist_files, cache)
        self.assertEqual(price, 95.50)
        self.assertIn(hist_files[0], cache)

    def test_duplicate_collection_rows_sum_quantities(self):
        col_file = self.test_dir / "multi_lot.csv"
        rows = [
            "name,expansion,printNumber,finish,totalQtyOwned",
            "Adam Smasher,Welcome to Night City - Beta,B141,Foil,2",
            "Adam Smasher,Welcome to Night City - Beta,B141,Foil,3",
            "Adam Smasher,Welcome to Night City - Retail,141,Foil,1",
        ]
        col_file.write_text("\n".join(rows) + "\n", encoding="utf-8")

        pairs, _, _ = load_iconic_pairs(
            cards_path=self.cards_file,
            prices_dir=self.prices_dir,
            collection_path=str(col_file),
        )
        p141 = next(p for p in pairs if p.print_number == "141")
        self.assertEqual(p141.beta_owned, 5)

    def test_console_summary_width_and_staleness(self):
        pairs, col_name, col_mtime = load_iconic_pairs(
            cards_path=self.cards_file,
            prices_dir=self.prices_dir,
            collection_path=str(self.collection_csv),
        )
        legends_sum = build_tier_summary("Legends", [p for p in pairs if p.tier == "Legends"])
        others_sum = build_tier_summary("Others", [p for p in pairs if p.tier == "Others"])
        secrets_sum = build_tier_summary("Secrets", [p for p in pairs if p.tier == "Secrets"])

        summary = format_console_summary(
            tier_summaries=[legends_sum, others_sum, secrets_sum],
            pairs=pairs,
            output_path="test_report.md",
            collection_name=col_name,
            collection_mtime_date=col_mtime,
        )

        lines = summary.split("\n")
        for idx, line in enumerate(lines):
            self.assertLessEqual(
                len(line),
                76,
                f"Line {idx} exceeds 76 columns ({len(line)} chars): '{line}'",
            )
        self.assertIn("=============== Welcome to Night City: Iconics & Box Toppers ===============", summary)
        self.assertIn("Collection: active_collection.csv", summary)

    def test_run_iconics_comparison_writes_latest_pointer(self):
        out_html = self.test_dir / "set_price_trajectories.html"
        with patch("tracker.iconics.REPO_ROOT", self.test_dir):
            rc, _ = run_iconics_comparison(
                output_path=str(out_html),
                collection_path=str(self.collection_csv),
                cards_path=self.cards_file,
                prices_dir=self.prices_dir,
            )
        self.assertEqual(rc, 0)
        self.assertTrue(out_html.is_file())
        pointer_file = self.test_dir / ".latest_sets_report"
        self.assertTrue(pointer_file.is_file())
        self.assertEqual(pointer_file.read_text(encoding="utf-8"), str(out_html.resolve()))

    def test_html_dashboard_all_unpriced_renders_na_and_self_contained(self):
        p1 = IconicCardPair("141", "Card 1", "Legends", "Foil", 101, 102, None, None, None, None, 1, 1, color="Red", card_type="Legend")
        out_html = self.test_dir / "unpriced_output.html"
        empty_prices = self.test_dir / "empty_prices"
        empty_prices.mkdir(parents=True, exist_ok=True)
        (empty_prices / "2026-11-09.json").write_text(json.dumps({"date": "2026-11-09", "prices": {}}), encoding="utf-8")

        generate_html_dashboard(
            pairs=[p1],
            prices_dir=empty_prices,
            collection_path=None,
            output_path=str(out_html),
            database_path=None,
            earliest_beta_date=None,
            earliest_retail_date=None,
        )

        content = out_html.read_text(encoding="utf-8")
        self.assertIn("Welcome to Night City &ndash; Iconic &amp; Promo Price Trajectories", content)
        self.assertIn("WNC Set Value (0/1 pairs)", content)
        self.assertIn("Total (0/1 pairs)", content)
        self.assertIn('<span id="dist-b-med" class="comp-distro-med-val">N/A</span>', content)
        self.assertIn("Card 1", content)
        self.assertIn('id="chart-legend"', content)
        self.assertIn(">Up</span>", content)
        self.assertIn(">Down</span>", content)
        self.assertIn(">Flat (0%)</span>", content)
        self.assertIn("Acquisition date", content)
        self.assertIn("Current TCG Low (excl. shipping)", content)
        # Strictly self-contained assets: no external scripts or stylesheets
        self.assertNotIn("<script src=", content)
        self.assertNotIn('<link rel="stylesheet"', content)

    def test_html_dashboard_paired_subset_labels_and_totals(self):
        # Pair 1: priced on both sides; Pair 2: Retail unpriced
        p1 = IconicCardPair("141", "Card 1", "Legends", "Foil", 101, 102, 100.0, 80.0, 20.0, 25.0, 1, 0, color="Red", card_type="Legend")
        p2 = IconicCardPair("143", "Card 2", "Legends", "Foil", 103, 104, 58.41, None, None, None, 0, 0, color="Red", card_type="Legend")

        p_dir = self.test_dir / "paired_prices"
        p_dir.mkdir(parents=True, exist_ok=True)
        (p_dir / "2026-11-08.json").write_text(json.dumps({
            "date": "2026-11-08",
            "prices": {
                "101": {"Foil": {"marketPrice": 90.0}},
                "102": {"Foil": {"marketPrice": 75.0}},
                "103": {"Foil": {"marketPrice": 58.41}},
            },
        }), encoding="utf-8")
        (p_dir / "2026-11-09.json").write_text(json.dumps({
            "date": "2026-11-09",
            "prices": {
                "101": {"Foil": {"marketPrice": 100.0}},
                "102": {"Foil": {"marketPrice": 80.0}},
                "103": {"Foil": {"marketPrice": 58.41}},
            },
        }), encoding="utf-8")

        out_incomplete = self.test_dir / "incomplete_set.html"
        generate_html_dashboard(
            pairs=[p1, p2],
            prices_dir=p_dir,
            collection_path=None,
            output_path=str(out_incomplete),
            database_path=None,
            earliest_beta_date=None,
            earliest_retail_date=None,
        )
        content = out_incomplete.read_text(encoding="utf-8")
        # Paired subset sums strictly over p1 ($100.00 / $80.00), excluding unpaired $58.41
        self.assertIn("WNC Set Value (1/2 pairs)", content)
        self.assertIn('<span style="color:#58a6ff;" id="set-val-beta">$100.00</span>', content)
        self.assertIn('<span style="color:#8b949e;" id="set-val-retail">$80.00</span>', content)
        self.assertIn('id="total-label-IL">Total (1/2 pairs)</td>', content)
        self.assertIn('id="total-b-price-IL">$100.00</td>', content)
        self.assertIn('id="dist-b-med" class="comp-distro-med-val">$100.00</span>', content)
        self.assertIn('id="dist-r-med" class="comp-distro-med-val">$80.00</span>', content)

        # Complete paired set omits '(N/M pairs)' suffix
        out_complete = self.test_dir / "complete_set.html"
        generate_html_dashboard(
            pairs=[p1],
            prices_dir=p_dir,
            collection_path=None,
            output_path=str(out_complete),
            database_path=None,
            earliest_beta_date=None,
            earliest_retail_date=None,
        )
        complete_content = out_complete.read_text(encoding="utf-8")
        self.assertIn('<div class="comp-card-title" id="set-val-title">WNC Set Value</div>', complete_content)
        self.assertIn('<div class="comp-card-title">Owned WNC Value</div>', complete_content)
        self.assertIn('id="total-label-IL">Total</td>', complete_content)
        complete_html_body = complete_content.split("<script>")[0]
        self.assertNotIn("pairs)", complete_html_body)

    def test_trajectory_zero_price_carry_forward_and_delayed_baseline(self):
        p1 = IconicCardPair("141", "Card 1", "Legends", "Foil", 101, 102, 50.0, 40.0, 10.0, 25.0, 0, 0)
        price_by_date = {
            "2026-09-13": {"101": {"Foil": {"marketPrice": 0.0}}},
            "2026-09-14": {"101": {"Foil": {"marketPrice": 40.0}}},
            "2026-09-15": {"101": {"Foil": {"marketPrice": 0.0}}},
            "2026-09-16": {},
            "2026-09-17": {"101": {"Foil": {"marketPrice": 50.0}}},
        }
        trajs = build_edition_trajectories(
            pairs=[p1],
            edition="beta",
            dates=["2026-09-13", "2026-09-14", "2026-09-15", "2026-09-16", "2026-09-17"],
            price_by_date=price_by_date,
            acquisitions={},
        )
        self.assertEqual(len(trajs), 1)
        t = trajs[0]
        # Baseline starts on first non-zero date (2026-09-14) at $40.00, skipping $0.00 on 09-13
        self.assertEqual(t["baselineDate"], "2026-09-14")
        self.assertEqual(t["baselinePrice"], 40.0)
        # Missing/$0.00 scrapes on 09-15 and 09-16 carry forward $40.00
        self.assertEqual(
            t["points"],
            [
                ("2026-09-14", 40.0),
                ("2026-09-15", 40.0),
                ("2026-09-16", 40.0),
                ("2026-09-17", 50.0),
            ],
        )
        self.assertAlmostEqual(t["changeAll"], 10.0)
        self.assertAlmostEqual(t["changeAllPct"], 25.0)

    def test_prehistory_acquisition_clamped_and_svg_rendered(self):
        p1 = IconicCardPair("141", "Card 1", "Legends", "Foil", 101, 102, 60.0, 45.0, 15.0, 33.3, 1, 0, color="Red", card_type="Legend")
        p_dir = self.test_dir / "clamp_prices"
        p_dir.mkdir(parents=True, exist_ok=True)
        (p_dir / "2026-09-13.json").write_text(json.dumps({
            "date": "2026-09-13",
            "prices": {"101": {"Foil": {"marketPrice": 40.0}}, "102": {"Foil": {"marketPrice": 35.0}}},
        }), encoding="utf-8")
        (p_dir / "2026-09-14.json").write_text(json.dumps({
            "date": "2026-09-14",
            "prices": {"101": {"Foil": {"marketPrice": 60.0}}, "102": {"Foil": {"marketPrice": 45.0}}},
        }), encoding="utf-8")

        col_csv = self.test_dir / "early_acq.csv"
        col_csv.write_text(
            "name,expansion,printNumber,finish,totalQtyOwned,notes\n"
            "Card 1,Welcome to Night City - Beta,B141,Foil,1,2026-09-02\n",
            encoding="utf-8",
        )
        out_html = self.test_dir / "clamped.html"
        generate_html_dashboard(
            pairs=[p1],
            prices_dir=p_dir,
            collection_path=str(col_csv),
            output_path=str(out_html),
            database_path=None,
            earliest_beta_date="2026-09-13",
            earliest_retail_date=None,
        )
        content = out_html.read_text(encoding="utf-8")
        self.assertIn("<svg viewBox=", content)
        self.assertIn("<polyline class=\"chart-line\"", content)
        # Pre-history 2026-09-02 clamped to 2026-09-13 with baseline $40.00
        self.assertIn("09/13/26", content)
        self.assertIn('data-acq="true" data-acq-cost="$40.00"', content)
        self.assertIn('<span class="price-sub-val">$40.00</span>', content)

    def test_lot_sum_mismatch_raises_collection_validation_error(self):
        bad_csv = self.test_dir / "bad_lots.csv"
        bad_csv.write_text(
            "name,expansion,printNumber,finish,totalQtyOwned,notes\n"
            "Adam Smasher,Welcome to Night City - Beta,B141,Foil,2,2026-09-15: 5\n",
            encoding="utf-8",
        )
        with self.assertRaises(CollectionValidationError):
            load_iconic_pairs(
                cards_path=self.cards_file,
                prices_dir=self.prices_dir,
                collection_path=str(bad_csv),
            )
        with self.assertRaises(CollectionValidationError):
            load_collection_acquisitions(
                collection_path=str(bad_csv),
                database_path=None,
                earliest_beta_date=None,
                earliest_retail_date=None,
            )

    def test_acquisitions_keyed_by_finish_separates_standard_and_foil(self):
        p1 = IconicCardPair("141", "Card 1", "Legends", "Foil", 101, 102, 80.0, 60.0, 20.0, 33.3, 1, 0)
        csv_path = self.test_dir / "mixed_finishes.csv"
        csv_path.write_text(
            "name,expansion,printNumber,finish,totalQtyOwned,notes\n"
            "Card 1,Welcome to Night City - Beta,B141,Standard,3,2026-09-13\n"
            "Card 1,Welcome to Night City - Beta,B141,Foil,1,2026-09-14\n",
            encoding="utf-8",
        )
        acqs = load_collection_acquisitions(
            collection_path=str(csv_path),
            database_path=None,
            earliest_beta_date="2026-09-13",
            earliest_retail_date=None,
        )
        self.assertEqual(acqs[("Welcome to Night City - Beta", "B141", "Standard")]["date"], "2026-09-13")
        self.assertEqual(acqs[("Welcome to Night City - Beta", "B141", "Foil")]["date"], "2026-09-14")

        price_by_date = {
            "2026-09-13": {"101": {"Foil": {"marketPrice": 40.0}}},
            "2026-09-14": {"101": {"Foil": {"marketPrice": 55.0}}},
            "2026-09-15": {"101": {"Foil": {"marketPrice": 80.0}}},
        }
        trajs = build_edition_trajectories(
            pairs=[p1],
            edition="beta",
            dates=["2026-09-13", "2026-09-14", "2026-09-15"],
            price_by_date=price_by_date,
            acquisitions=acqs,
        )
        # Must select Foil acquisition (2026-09-14 -> $55.00), not merged Standard lot (2026-09-13)
        self.assertEqual(trajs[0]["acqDate"], "2026-09-14")
        self.assertAlmostEqual(trajs[0]["acqCost"], 55.0)

    def test_7d_change_uses_calendar_days_and_undated_owned_has_qty_attr(self):
        p1 = IconicCardPair("141", "Card 1", "Legends", "Foil", 101, 102, 75.0, 60.0, 15.0, 25.0, 2, 0, color="Red", card_type="Legend")
        p_dir = self.test_dir / "gap_prices"
        p_dir.mkdir(parents=True, exist_ok=True)
        for d, val in [("2026-11-01", 50.0), ("2026-11-06", 60.0), ("2026-11-11", 75.0)]:
            (p_dir / f"{d}.json").write_text(json.dumps({
                "date": d,
                "prices": {"101": {"Foil": {"marketPrice": val}}, "102": {"Foil": {"marketPrice": val - 10}}},
            }), encoding="utf-8")

        # Owned quantity=2 with blank notes -> no acquisition date, but still owned!
        undated_csv = self.test_dir / "undated_owned.csv"
        undated_csv.write_text(
            "name,expansion,printNumber,finish,totalQtyOwned,notes\n"
            "Card 1,Welcome to Night City - Beta,B141,Foil,2,\n",
            encoding="utf-8",
        )
        out_html = self.test_dir / "gap_owned.html"
        generate_html_dashboard(
            pairs=[p1],
            prices_dir=p_dir,
            collection_path=str(undated_csv),
            output_path=str(out_html),
            database_path=None,
            earliest_beta_date=None,
            earliest_retail_date=None,
        )
        content = out_html.read_text(encoding="utf-8")
        # 7 calendar days before 2026-11-11 is 2026-11-04 -> carried-forward $50.00 (delta +$25.00 / +50.0%)
        self.assertIn("+$25.00 (+50.0%)", content)
        self.assertIn('data-has-acq="0" data-cacq="" data-owned-qty="2"', content)
        self.assertIn("tile.dataset.ownedQty", content)
        self.assertIn("compareNullableNums", content)

    def test_sqlite_baseline_override_and_error_warning(self):
        p1 = IconicCardPair("141", "Card 1", "Legends", "Foil", 101, 102, 80.0, 60.0, 20.0, 33.3, 1, 0, color="Red", card_type="Legend")
        p_dir = self.test_dir / "db_prices"
        p_dir.mkdir(parents=True, exist_ok=True)
        (p_dir / "2026-11-09.json").write_text(json.dumps({
            "date": "2026-11-09",
            "prices": {"101": {"Foil": {"marketPrice": 80.0}}, "102": {"Foil": {"marketPrice": 60.0}}},
        }), encoding="utf-8")

        col_csv = self.test_dir / "db_col.csv"
        col_csv.write_text(
            "name,expansion,printNumber,finish,totalQtyOwned,notes\n"
            "Card 1,Welcome to Night City - Beta,B141,Foil,1,2026-11-09\n",
            encoding="utf-8",
        )
        db_path = self.test_dir / "test_meta.db"
        conn = sqlite3.connect(db_path)
        conn.execute(
            "CREATE TABLE card_metadata (expansion TEXT, print_number TEXT, finish TEXT, first_seen_date TEXT, baseline_market_price REAL)"
        )
        conn.execute(
            "INSERT INTO card_metadata VALUES (?, ?, ?, ?, ?)",
            ("Welcome to Night City - Beta", "B141", "Foil", "2026-11-09", 45.25),
        )
        conn.commit()
        conn.close()

        out_html = self.test_dir / "db_out.html"
        generate_html_dashboard(
            pairs=[p1],
            prices_dir=p_dir,
            collection_path=str(col_csv),
            output_path=str(out_html),
            database_path=str(db_path),
            earliest_beta_date=None,
            earliest_retail_date=None,
        )
        content = out_html.read_text(encoding="utf-8")
        self.assertIn("$45.25", content)

        # Unreadable/corrupt SQLite DB logs warning to stderr instead of failing silently
        bad_db = self.test_dir / "corrupt.db"
        bad_db.write_text("not a sqlite database", encoding="utf-8")
        stderr_buf = io.StringIO()
        with patch("sys.stderr", stderr_buf):
            load_collection_acquisitions(
                collection_path=str(col_csv),
                database_path=str(bad_db),
                earliest_beta_date=None,
                earliest_retail_date=None,
            )
        self.assertIn("Warning: Could not read card_metadata", stderr_buf.getvalue())

    def test_inline_script_json_and_html_escaping(self):
        malicious = '</script><img src=x onerror=alert(1)>'
        escaped_json = serialize_json_for_script({"name": malicious})
        self.assertNotIn("</script>", escaped_json)
        self.assertIn("\\u003c/script\\u003e", escaped_json)

        p1 = IconicCardPair("141", malicious, "Legends", "Foil", 101, 102, 10.0, 8.0, 2.0, 25.0, 0, 0, color="Red", card_type="Legend")
        out_html = self.test_dir / "escaped.html"
        generate_html_dashboard(
            pairs=[p1],
            prices_dir=self.prices_dir,
            collection_path=None,
            output_path=str(out_html),
            database_path=None,
            earliest_beta_date=None,
            earliest_retail_date=None,
        )
        content = out_html.read_text(encoding="utf-8")
        self.assertNotIn("<img src=x onerror=alert(1)>", content)
        self.assertIn("&lt;/script&gt;&lt;img src=x onerror=alert(1)&gt;", content)

    def test_console_summary_owned_value_alignment_and_na_width(self):
        # Mixed 1-digit and 2-digit counts (27 Beta cards, 0 Retail cards)
        p1 = IconicCardPair("141", "Card 1", "Legends", "Foil", 101, 102, 10.0, 8.0, 2.0, 25.0, 27, 0)
        # Tier with no prices (N/A medians)
        p_unpriced = IconicCardPair("142", "Card 2", "Others", "Foil", 201, 202, None, None, None, None, 0, 0)

        legends_sum = build_tier_summary("Legends", [p1])
        others_sum = build_tier_summary("Others", [p_unpriced])

        summary = format_console_summary(
            tier_summaries=[legends_sum, others_sum],
            pairs=[p1, p_unpriced],
            output_path="set_price_trajectories.html",
        )

        lines = summary.split("\n")
        # Check median column alignment: line for Legends (priced) and Others (N/A) must align
        legends_line = next(l for l in lines if l.startswith("Legends (1)"))
        others_line = next(l for l in lines if l.startswith("Others (1)"))
        # Medians start at column 42, retail medians at 54, spread at 66
        self.assertIn("    N/A", others_line)
        self.assertEqual(len(legends_line), len(others_line))

        # Check Owned WNC Value block
        self.assertIn("Owned WNC Value:", summary)
        beta_line = next(l for l in lines if l.startswith("  Beta (27 cards):"))
        retail_line = next(l for l in lines if l.startswith("  Retail (0 cards):"))
        total_line = next(l for l in lines if l.startswith("  Total:"))

        # Assert no spaces between $ and digits
        self.assertIn("$270.00", beta_line)
        self.assertNotIn("$ ", beta_line)
        self.assertIn("$0.00", retail_line)
        self.assertNotIn("$ ", retail_line)
        self.assertIn("$270.00", total_line)
        self.assertNotIn("$ ", total_line)

        # Assert all 3 lines terminate at column 33
        self.assertEqual(len(beta_line), 33)
        self.assertEqual(len(retail_line), 33)
        self.assertEqual(len(total_line), 33)

    def test_sqlite_multilot_weighted_cost_and_updated_csv_date_not_clobbered(self):
        p1 = IconicCardPair("141", "Card 1", "Legends", "Foil", 101, 102, 100.0, 80.0, 20.0, 25.0, 3, 0, color="Red", card_type="Legend")
        p2 = IconicCardPair("142", "Card 2", "Legends", "Foil", 103, 104, 120.0, 90.0, 30.0, 33.3, 1, 0, color="Blue", card_type="Legend")
        p_dir = self.test_dir / "multilot_prices"
        p_dir.mkdir(parents=True, exist_ok=True)
        for d, v1, v2 in [("2026-09-14", 40.0, 60.0), ("2026-09-20", 70.0, 90.0), ("2026-10-01", 85.0, 95.0), ("2026-11-09", 100.0, 120.0)]:
            (p_dir / f"{d}.json").write_text(json.dumps({
                "date": d,
                "prices": {
                    "101": {"Foil": {"marketPrice": v1}},
                    "102": {"Foil": {"marketPrice": v1 - 5}},
                    "103": {"Foil": {"marketPrice": v2}},
                    "104": {"Foil": {"marketPrice": v2 - 5}},
                },
            }), encoding="utf-8")

        col_csv = self.test_dir / "multilot.csv"
        col_csv.write_text(
            "name,expansion,printNumber,finish,totalQtyOwned,notes\n"
            "Card 1,Welcome to Night City - Beta,B141,Foil,3,2026-09-14: 2; 2026-09-20: 1\n"
            "Card 2,Welcome to Night City - Beta,B142,Foil,1,2026-10-01\n",
            encoding="utf-8",
        )
        db_path = self.test_dir / "multilot_meta.db"
        conn = sqlite3.connect(db_path)
        conn.execute(
            "CREATE TABLE card_metadata (expansion TEXT, print_number TEXT, finish TEXT, first_seen_date TEXT, baseline_market_price REAL)"
        )
        # B141 has per-lot DB baselines ($40 qty 2, $70 qty 1 -> weighted $50.00)
        conn.execute(
            "INSERT INTO card_metadata VALUES (?, ?, ?, ?, ?)",
            ("Welcome to Night City - Beta", "B141", "Foil", "2026-09-14", 40.0),
        )
        conn.execute(
            "INSERT INTO card_metadata VALUES (?, ?, ?, ?, ?)",
            ("Welcome to Night City - Beta", "B141", "Foil", "2026-09-20", 70.0),
        )
        # B142 has a stale SQLite baseline on 2026-09-14 ($55.00), while CSV moved to 2026-10-01 ($95.00)
        conn.execute(
            "INSERT INTO card_metadata VALUES (?, ?, ?, ?, ?)",
            ("Welcome to Night City - Beta", "B142", "Foil", "2026-09-14", 55.0),
        )
        conn.commit()
        conn.close()

        acqs = load_collection_acquisitions(
            collection_path=str(col_csv),
            database_path=str(db_path),
            earliest_beta_date="2026-09-13",
            earliest_retail_date=None,
        )
        all_dates = ["2026-09-14", "2026-09-20", "2026-10-01", "2026-11-09"]
        price_by_date = {
            d: json.loads((p_dir / f"{d}.json").read_text(encoding="utf-8"))["prices"]
            for d in all_dates
        }
        trajs = build_edition_trajectories(
            pairs=[p1, p2],
            edition="beta",
            dates=all_dates,
            price_by_date=price_by_date,
            acquisitions=acqs,
        )
        self.assertAlmostEqual(trajs[0]["acqCost"], 50.0)
        self.assertEqual(trajs[1]["acqDate"], "2026-10-01")
        self.assertAlmostEqual(trajs[1]["acqCost"], 95.0)

    def test_comparison_view_matches_pair_prices_outside_trajectory_window_and_na_sort_attrs(self):
        # Retail #141 only has a pre-cutoff price ($60 on 2026-10-15); #142 is unpriced.
        p1 = IconicCardPair("141", "Priced Card", "Legends", "Foil", 101, 102, 100.0, 60.0, 40.0, 66.7, 0, 0, color="Red", card_type="Legend")
        p2 = IconicCardPair("142", "Unpriced Card", "Legends", "Foil", 103, 104, None, None, None, None, 0, 0, color="Blue", card_type="Legend")

        p_dir = self.test_dir / "cutoff_prices"
        p_dir.mkdir(parents=True, exist_ok=True)
        (p_dir / "2026-10-15.json").write_text(json.dumps({
            "date": "2026-10-15",
            "prices": {"101": {"Foil": {"marketPrice": 100.0}}, "102": {"Foil": {"marketPrice": 60.0}}},
        }), encoding="utf-8")
        (p_dir / "2026-11-09.json").write_text(json.dumps({
            "date": "2026-11-09",
            "prices": {"101": {"Foil": {"marketPrice": 100.0}}},
        }), encoding="utf-8")

        out_html = self.test_dir / "cutoff_comp.html"
        generate_html_dashboard(
            pairs=[p1, p2],
            prices_dir=p_dir,
            collection_path=None,
            output_path=str(out_html),
            database_path=None,
            earliest_beta_date="2026-09-13",
            earliest_retail_date="2026-10-30",
        )
        content = out_html.read_text(encoding="utf-8")
        # Comparison view still reflects paired console summary totals ($100.00 / $60.00)
        self.assertIn("WNC Set Value (1/2 pairs)", content)
        self.assertIn('id="set-val-beta">$100.00</span>', content)
        self.assertIn('id="set-val-retail">$60.00</span>', content)
        # Unpriced trajectory tile uses empty nullable numeric data attributes for bottom sorting
        self.assertIn('data-price="" data-c7d="" data-call="" data-has-acq="0" data-cacq=""', content)
        self.assertIn("compareNullableNums(a.dataset.price, b.dataset.price, -1)", content)
        self.assertIn("compareNullableNums(a.dataset.c7d, b.dataset.c7d, -1)", content)

    def test_run_iconics_comparison_reads_collection_csv_once(self):
        out_html = self.test_dir / "single_read.html"
        read_counter = {"count": 0}
        real_loader = load_validated_collection_rows

        def counting_loader(path):
            read_counter["count"] += 1
            return real_loader(path)

        with patch("tracker.iconics.REPO_ROOT", self.test_dir), \
             patch("tracker.iconics.load_validated_collection_rows", side_effect=counting_loader), \
             patch("tracker.iconics_html.load_validated_collection_rows", side_effect=counting_loader):
            rc, summary = run_iconics_comparison(
                output_path=str(out_html),
                collection_path=str(self.collection_csv),
                cards_path=self.cards_file,
                prices_dir=self.prices_dir,
                database_path=None,
            )

        self.assertEqual(rc, 0)
        self.assertEqual(read_counter["count"], 1)
        self.assertTrue(out_html.is_file())
        self.assertIn("Welcome to Night City", summary)


class TestIconicsCLI(unittest.TestCase):

    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.test_dir = Path(self.temp_dir.name)
        self.collection_file = self.test_dir / "active_collection.csv"
        self.collection_file.write_text("name,expansion,printNumber,finish,totalQtyOwned\n", encoding="utf-8")

        self.fake_cfg = TrackerConfig(
            collection_csv=str(self.collection_file),
            database_path=str(self.test_dir / "test.db"),
            price_cache_dir=str(self.test_dir / "prices"),
            output_report=str(self.test_dir / "portfolio_summary.md"),
            cardnexus_api_key="test_api_key",
        )

    def tearDown(self):
        self.temp_dir.cleanup()

    @patch("run_tracker.load_config")
    @patch("run_tracker.run_iconics_comparison")
    def test_cli_subcommand_dispatch_success(self, mock_run, mock_cfg):
        mock_cfg.return_value = self.fake_cfg
        mock_run.return_value = (0, "MOCK_CONSOLE_SUMMARY")

        stdout_buf = io.StringIO()
        with patch("sys.stdout", stdout_buf):
            with self.assertRaises(SystemExit) as ctx:
                run_tracker.main(["track-sets"])

        self.assertEqual(ctx.exception.code, 0)
        mock_run.assert_called_once_with(
            output_path=str(self.test_dir / "set_price_trajectories.html"),
            collection_path=str(self.collection_file),
            database_path=str(self.test_dir / "test.db"),
        )
        self.assertIn("MOCK_CONSOLE_SUMMARY", stdout_buf.getvalue())

    @patch("run_tracker.load_config")
    @patch("run_tracker.resolve_and_sync_collection")
    @patch("run_tracker.run_iconics_comparison")
    def test_cli_default_adapter_passes_none_for_cache_reuse(self, mock_run, mock_resolve, mock_cfg):
        mock_cfg.return_value = self.fake_cfg
        mock_resolve.return_value = run_tracker.CollectionSyncResult(
            collection_path=str(self.collection_file),
            collection_source="CardNexus API (cached)",
            collection_updated=False,
        )
        mock_run.return_value = (0, "OK")

        with patch("sys.stdout", io.StringIO()):
            with self.assertRaises(SystemExit) as ctx:
                run_tracker.main(["track-sets"])

        self.assertEqual(ctx.exception.code, 0)
        mock_resolve.assert_called_once()
        sync_args, resolved_cfg = mock_resolve.call_args[0]
        self.assertIsNone(sync_args.sync_collection)
        self.assertIsNone(sync_args.import_path)
        self.assertEqual(resolved_cfg, self.fake_cfg)

    @patch("run_tracker.load_config")
    @patch("run_tracker.resolve_and_sync_collection")
    @patch("run_tracker.run_iconics_comparison")
    def test_cli_sync_flag_adapter_passes_true_to_force_sync(self, mock_run, mock_resolve, mock_cfg):
        mock_cfg.return_value = self.fake_cfg
        mock_resolve.return_value = run_tracker.CollectionSyncResult(
            collection_path=str(self.collection_file),
            collection_source="CardNexus API",
            collection_updated=True,
        )
        mock_run.return_value = (0, "OK")

        with patch("sys.stdout", io.StringIO()):
            with self.assertRaises(SystemExit) as ctx:
                run_tracker.main(["track-sets", "--sync-collection"])

        self.assertEqual(ctx.exception.code, 0)
        mock_resolve.assert_called_once()
        sync_args, resolved_cfg = mock_resolve.call_args[0]
        self.assertIs(sync_args.sync_collection, True)
        self.assertEqual(resolved_cfg, self.fake_cfg)

    @patch("run_tracker.load_config")
    def test_cli_rejects_sync_and_collection_together(self, mock_cfg):
        mock_cfg.return_value = self.fake_cfg
        stderr_buf = io.StringIO()
        with patch("sys.stderr", stderr_buf):
            with self.assertRaises(SystemExit) as ctx:
                run_tracker.main(["track-sets", "--sync-collection", "--collection", "custom.csv"])
        self.assertEqual(ctx.exception.code, 1)
        self.assertIn("Cannot specify --sync-collection together with an explicit --collection path", stderr_buf.getvalue())

    @patch("run_tracker.load_config")
    def test_cli_missing_collection_file_exits_1(self, mock_cfg):
        empty_dir = self.test_dir / "empty_dir"
        empty_dir.mkdir(parents=True, exist_ok=True)
        self.fake_cfg.collection_csv = str(empty_dir / "missing.csv")
        self.fake_cfg.cardnexus_api_key = None
        mock_cfg.return_value = self.fake_cfg

        stderr_buf = io.StringIO()
        with patch("sys.stderr", stderr_buf):
            with self.assertRaises(SystemExit) as ctx:
                run_tracker.main(["track-sets"])
        self.assertEqual(ctx.exception.code, 1)
        self.assertIn("Run with --sync-collection to download active collection", stderr_buf.getvalue())

    @patch("run_tracker.load_config")
    @patch("run_tracker.run_iconics_comparison")
    def test_cli_catches_value_error_and_exits_1(self, mock_run, mock_cfg):
        mock_cfg.return_value = self.fake_cfg
        mock_run.side_effect = ValueError("Catalog pairing mismatch")

        stderr_buf = io.StringIO()
        with patch("sys.stderr", stderr_buf):
            with self.assertRaises(SystemExit) as ctx:
                run_tracker.main(["track-sets"])
        self.assertEqual(ctx.exception.code, 1)
        self.assertIn("Error: Catalog pairing mismatch", stderr_buf.getvalue())

    @patch("run_tracker.load_config")
    @patch("run_tracker.run_iconics_comparison")
    def test_cli_catches_file_not_found_error_and_exits_1(self, mock_run, mock_cfg):
        mock_cfg.return_value = self.fake_cfg
        mock_run.side_effect = FileNotFoundError("Missing collection file")

        stderr_buf = io.StringIO()
        with patch("sys.stderr", stderr_buf):
            with self.assertRaises(SystemExit) as ctx:
                run_tracker.main(["track-sets"])
        self.assertEqual(ctx.exception.code, 1)
        self.assertIn("Error: Missing collection file", stderr_buf.getvalue())

    @patch("run_tracker.load_config")
    @patch("run_tracker.run_iconics_comparison")
    def test_cli_catches_collection_validation_error_and_exits_1(self, mock_run, mock_cfg):
        mock_cfg.return_value = self.fake_cfg
        mock_run.side_effect = CollectionValidationError("Lot mismatch")

        stderr_buf = io.StringIO()
        with patch("sys.stderr", stderr_buf):
            with self.assertRaises(SystemExit) as ctx:
                run_tracker.main(["track-sets"])
        self.assertEqual(ctx.exception.code, 1)
        self.assertIn("Error: Lot mismatch", stderr_buf.getvalue())

    @patch("run_tracker.load_config")
    @patch("run_tracker.sync_cardnexus_collection")
    @patch("run_tracker.run_iconics_comparison")
    def test_cli_sync_collection_success(self, mock_run, mock_sync, mock_cfg):
        mock_cfg.return_value = self.fake_cfg
        mock_sync.return_value = (True, str(self.collection_file), 10)
        mock_run.return_value = (0, "SUMMARY")

        with patch("sys.stdout", io.StringIO()):
            with self.assertRaises(SystemExit) as ctx:
                run_tracker.main(["track-sets", "--sync-collection"])
        self.assertEqual(ctx.exception.code, 0)
        mock_sync.assert_called_once()
        mock_run.assert_called_once_with(
            output_path=str(self.test_dir / "set_price_trajectories.html"),
            collection_path=str(self.collection_file),
            database_path=str(self.test_dir / "test.db"),
        )

    @patch("run_tracker.load_config")
    @patch("run_tracker.sync_cardnexus_collection")
    def test_cli_sync_collection_failure_without_cache_exits_1(self, mock_sync, mock_cfg):
        self.collection_file.unlink()
        mock_cfg.return_value = self.fake_cfg
        mock_sync.return_value = (False, "", 0)

        stderr_buf = io.StringIO()
        with patch("sys.stderr", stderr_buf):
            with self.assertRaises(SystemExit) as ctx:
                run_tracker.main(["track-sets", "--sync-collection"])
        self.assertEqual(ctx.exception.code, 1)
        self.assertIn("CardNexus API sync failed", stderr_buf.getvalue())

    @patch("run_tracker.load_config")
    @patch("run_tracker.sync_cardnexus_collection")
    def test_cli_sync_collection_validation_error_exits_1(self, mock_sync, mock_cfg):
        mock_cfg.return_value = self.fake_cfg
        mock_sync.side_effect = CollectionValidationError("Schema corrupt")

        stderr_buf = io.StringIO()
        with patch("sys.stderr", stderr_buf):
            with self.assertRaises(SystemExit) as ctx:
                run_tracker.main(["track-sets", "--sync-collection"])
        self.assertEqual(ctx.exception.code, 1)
        self.assertIn("CardNexus collection validation failed", stderr_buf.getvalue())

    def test_load_validated_collection_rows_validates_columns_and_quantities(self):
        missing_col_csv = self.test_dir / "missing_col.csv"
        missing_col_csv.write_text(
            "name,expansion,printNumber,finish\n"
            "Card 1,Welcome to Night City - Beta,B141,Foil\n",
            encoding="utf-8",
        )
        with self.assertRaises(CollectionValidationError):
            load_validated_collection_rows(str(missing_col_csv))

        empty_csv = self.test_dir / "empty_headerless.csv"
        empty_csv.write_text("", encoding="utf-8")
        with self.assertRaises(CollectionValidationError):
            load_validated_collection_rows(str(empty_csv))

        non_int_csv = self.test_dir / "non_int_qty.csv"
        non_int_csv.write_text(
            "name,expansion,printNumber,finish,totalQtyOwned\n"
            "Card 1,Welcome to Night City - Beta,B141,Foil,oops\n",
            encoding="utf-8",
        )
        with self.assertRaises(CollectionValidationError):
            load_validated_collection_rows(str(non_int_csv))

        neg_csv = self.test_dir / "negative_qty.csv"
        neg_csv.write_text(
            "name,expansion,printNumber,finish,totalQtyOwned\n"
            "Card 1,Welcome to Night City - Beta,B141,Foil,-2\n",
            encoding="utf-8",
        )
        with self.assertRaises(CollectionValidationError):
            load_validated_collection_rows(str(neg_csv))

        zero_csv = self.test_dir / "zero_qty.csv"
        zero_csv.write_text(
            "name,expansion,printNumber,finish,totalQtyOwned\n"
            "Card 1,Welcome to Night City - Beta,B141,Foil,0\n",
            encoding="utf-8",
        )
        rows = load_validated_collection_rows(str(zero_csv))
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0].qty, 0)

    @patch("run_tracker.load_config")
    @patch("run_tracker.resolve_and_sync_collection")
    @patch("run_tracker.run_iconics_comparison")
    def test_cli_forced_sync_fallback_exits_1_while_default_fallback_succeeds(self, mock_run, mock_resolve, mock_cfg):
        mock_cfg.return_value = self.fake_cfg
        mock_resolve.return_value = run_tracker.CollectionSyncResult(
            collection_path=str(self.collection_file),
            collection_source="CardNexus API (fallback)",
            collection_updated=False,
        )
        mock_run.return_value = (0, "OK")

        stderr_buf = io.StringIO()
        with patch("sys.stderr", stderr_buf):
            with self.assertRaises(SystemExit) as ctx:
                run_tracker.main(["track-sets", "--sync-collection"])
        self.assertEqual(ctx.exception.code, 1)
        self.assertIn("CardNexus collection synchronization failed", stderr_buf.getvalue())
        mock_run.assert_not_called()

        with patch("sys.stdout", io.StringIO()):
            with self.assertRaises(SystemExit) as ctx_default:
                run_tracker.main(["track-sets"])
        self.assertEqual(ctx_default.exception.code, 0)
        mock_run.assert_called_once()


class TestSetTrackerExpansionAndState(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.test_dir = Path(self.temp_dir.name)
        self.prices_dir = self.test_dir / "prices"
        self.prices_dir.mkdir(parents=True, exist_ok=True)
        self.cards_file = self.test_dir / "cards.json"
        self.collection_csv = self.test_dir / "collection.csv"

    def tearDown(self):
        self.temp_dir.cleanup()

    def _base_wnc_iconic_catalog_entries(self):
        return {
            "1": {"name": "Welcome to Night City - Beta"},
            "2": {"name": "Welcome to Night City - Retail"},
            "3": {"name": "Box Toppers - Beta"},
            "4": {"name": "Box Toppers - Retail"},
            "5": {"name": "Night City Brawl Season 1"},
        }

    def test_box_topper_pairing_normalization_and_expansion_metadata(self):
        catalog = {
            "_groups": self._base_wnc_iconic_catalog_entries(),
            "101": {
                "productId": 101,
                "name": "Adam Smasher",
                "groupName": "Welcome to Night City - Beta",
                "printNumber": "B141",
                "rarity": "IL",
                "color": "Red",
                "cardType": "Legend",
            },
            "102": {
                "productId": 102,
                "name": "Adam Smasher",
                "groupName": "Welcome to Night City - Retail",
                "printNumber": "141",
                "rarity": "IL",
                "color": "Red",
                "cardType": "Legend",
            },
            "201": {
                "productId": 201,
                "name": "David Martinez (Topper)",
                "groupName": "Box Toppers - Beta",
                "printNumber": "B001",
                "rarity": "NR",
                "color": "Yellow",
                "cardType": "Legend",
            },
            "202": {
                "productId": 202,
                "name": "David Martinez (Topper)",
                "groupName": "Box Toppers - Retail",
                "printNumber": "001",
                "rarity": "Nova Rare",
                "color": "Yellow",
                "cardType": "Legend",
            },
            "203": {
                "productId": 203,
                "name": "Lucy Kushinada (Topper)",
                "groupName": "Box Toppers - Beta",
                "printNumber": "B002",
                "rarity": "NR",
                "color": "Blue",
                "cardType": "Unit",
            },
            "204": {
                "productId": 204,
                "name": "Lucy Kushinada (Topper)",
                "groupName": "Box Toppers - Retail",
                "printNumber": "002",
                "rarity": "Nova Rare",
                "color": "Blue",
                "cardType": "Unit",
            },
            "205": {
                "productId": 205,
                "name": "Rebecca (Topper)",
                "groupName": "Box Toppers - Beta",
                "printNumber": "B003",
                "rarity": "Nova Rare",
                "color": "Red",
                "cardType": "Unit",
            },
            "206": {
                "productId": 206,
                "name": "Rebecca (Topper)",
                "groupName": "Box Toppers - Retail",
                "printNumber": "003",
                "rarity": "Nova Rare",
                "color": "Red",
                "cardType": "Unit",
            },
        }
        self.cards_file.write_text(json.dumps(catalog), encoding="utf-8")

        prices = {
            "101": {"Foil": {"marketPrice": 50.0}},
            "102": {"Foil": {"marketPrice": 25.0}},
            "201": {"Foil": {"marketPrice": 80.0}},
            "202": {"Foil": {"marketPrice": 35.0}},
            "203": {"Foil": {"marketPrice": 60.0}},
            "204": {"Foil": {"marketPrice": 22.0}},
            "205": {"Foil": {"marketPrice": 45.0}},
            "206": {"Foil": {"marketPrice": 18.0}},
        }
        (self.prices_dir / "2026-11-09.json").write_text(
            json.dumps({"date": "2026-11-09", "prices": prices}), encoding="utf-8"
        )
        self.collection_csv.write_text(
            "name,expansion,printNumber,finish,totalQtyOwned\n"
            "David Martinez (Topper),Box Toppers - Beta,B001,Foil,2\n"
            "Lucy Kushinada (Topper),Box Toppers - Retail,002,Foil,1\n",
            encoding="utf-8",
        )

        pairs, _, _ = load_iconic_pairs(
            cards_path=self.cards_file,
            prices_dir=self.prices_dir,
            collection_path=str(self.collection_csv),
        )

        bt_pairs = [p for p in pairs if p.tier == TIER_MAP["BT"]]
        self.assertEqual(len(bt_pairs), 3)
        self.assertEqual([p.print_number for p in bt_pairs], ["001", "002", "003"])
        for p in bt_pairs:
            self.assertEqual(p.beta_expansion, "Box Toppers - Beta")
            self.assertEqual(p.retail_expansion, "Box Toppers - Retail")
            self.assertEqual(p.valid_finish, "Foil")

        self.assertEqual(bt_pairs[0].beta_owned, 2)
        self.assertEqual(bt_pairs[0].retail_owned, 0)
        self.assertEqual(bt_pairs[1].beta_owned, 0)
        self.assertEqual(bt_pairs[1].retail_owned, 1)

    def test_unpaired_box_topper_price_excluded_from_comparative_totals(self):
        p_paired = IconicCardPair(
            "001", "Topper One", "Box Toppers", "Foil",
            201, 202, 40.0, 15.0, 25.0, 166.7, 1, 0,
            color="Yellow", card_type="Legend",
            beta_expansion="Box Toppers - Beta",
            retail_expansion="Box Toppers - Retail",
        )
        p_unpaired = IconicCardPair(
            "002", "Topper Unpaired", "Box Toppers", "Foil",
            203, 204, 100.0, None, None, None, 0, 0,
            color="Blue", card_type="Unit",
            beta_expansion="Box Toppers - Beta",
            retail_expansion="Box Toppers - Retail",
        )
        summary = build_tier_summary("Box Toppers", [p_paired, p_unpaired])
        self.assertEqual(summary.total_cards, 2)
        self.assertEqual(summary.priced_pairs_count, 1)
        self.assertEqual(summary.beta_set_total, 40.0)
        self.assertEqual(summary.retail_set_total, 15.0)
        self.assertEqual(summary.beta_median, 40.0)
        self.assertEqual(summary.spread, 25.0)

        (self.prices_dir / "2026-11-09.json").write_text(
            json.dumps({
                "date": "2026-11-09",
                "prices": {
                    "201": {"Foil": {"marketPrice": 40.0}},
                    "202": {"Foil": {"marketPrice": 15.0}},
                    "203": {"Foil": {"marketPrice": 100.0}},
                    "204": {},
                },
            }),
            encoding="utf-8",
        )
        out_html = self.test_dir / "bt_unpaired.html"
        generate_html_dashboard(
            pairs=[p_paired, p_unpaired],
            prices_dir=self.prices_dir,
            collection_path=None,
            output_path=str(out_html),
            earliest_beta_date=None,
            earliest_retail_date=None,
        )
        html_text = out_html.read_text(encoding="utf-8")
        self.assertIn("WNC Set Value (1/2 pairs)", html_text)
        self.assertIn('id="pill-tier-BT"', html_text)
        self.assertIn('id="section-BT"', html_text)
        self.assertIn("Total (1/2 pairs)", html_text)

    def test_unrecognized_box_topper_rarity_raises_value_error(self):
        catalog = {
            "_groups": self._base_wnc_iconic_catalog_entries(),
            "101": {
                "productId": 101,
                "name": "Adam Smasher",
                "groupName": "Welcome to Night City - Beta",
                "printNumber": "B141",
                "rarity": "IL",
            },
            "102": {
                "productId": 102,
                "name": "Adam Smasher",
                "groupName": "Welcome to Night City - Retail",
                "printNumber": "141",
                "rarity": "IL",
            },
            "201": {
                "productId": 201,
                "name": "Maine Topper",
                "groupName": "Box Toppers - Beta",
                "printNumber": "B001",
                "rarity": "NR",
            },
            "202": {
                "productId": 202,
                "name": "Maine Topper",
                "groupName": "Box Toppers - Retail",
                "printNumber": "001",
                "rarity": "R",
            },
        }
        self.cards_file.write_text(json.dumps(catalog), encoding="utf-8")
        (self.prices_dir / "2026-11-09.json").write_text(
            json.dumps({
                "date": "2026-11-09",
                "prices": {
                    "101": {"Foil": {"marketPrice": 10.0}},
                    "102": {"Foil": {"marketPrice": 5.0}},
                    "201": {"Foil": {"marketPrice": 20.0}},
                    "202": {"Foil": {"marketPrice": 10.0}},
                },
            }),
            encoding="utf-8",
        )

        with self.assertRaises(ValueError) as ctx:
            load_iconic_pairs(cards_path=self.cards_file, prices_dir=self.prices_dir)

        msg = str(ctx.exception)
        self.assertIn("Box Toppers - Retail", msg)
        self.assertIn("Maine Topper", msg)
        self.assertIn("001", msg)
        self.assertIn("R", msg)

        ncb_bad_catalog = {
            "_groups": self._base_wnc_iconic_catalog_entries(),
            "301": {
                "productId": 301,
                "name": "Bad Promo",
                "groupName": "Night City Brawl Season 1",
                "printNumber": "001",
                "rarity": "SR",
            },
        }
        bad_cards = self.test_dir / "bad_ncb_cards.json"
        bad_cards.write_text(json.dumps(ncb_bad_catalog), encoding="utf-8")
        with self.assertRaises(ValueError) as ncb_ctx:
            load_ncb_cards(cards_path=bad_cards, prices_dir=self.prices_dir)
        self.assertIn("Night City Brawl Season 1", str(ncb_ctx.exception))
        self.assertIn("SR", str(ncb_ctx.exception))

    def test_minimal_catalog_without_ncb_or_bt_and_late_earliest_ncb_date(self):
        catalog = {
            "_groups": {"1": {"name": "Welcome to Night City - Beta"}, "2": {"name": "Welcome to Night City - Retail"}},
            "101": {
                "productId": 101,
                "name": "Adam Smasher",
                "groupName": "Welcome to Night City - Beta",
                "printNumber": "B141",
                "rarity": "IL",
                "color": "Red",
                "cardType": "Legend",
            },
            "102": {
                "productId": 102,
                "name": "Adam Smasher",
                "groupName": "Welcome to Night City - Retail",
                "printNumber": "141",
                "rarity": "IL",
                "color": "Red",
                "cardType": "Legend",
            },
        }
        self.cards_file.write_text(json.dumps(catalog), encoding="utf-8")
        (self.prices_dir / "2026-11-09.json").write_text(
            json.dumps({
                "date": "2026-11-09",
                "prices": {"101": {"Foil": {"marketPrice": 25.0}}, "102": {"Foil": {"marketPrice": 10.0}}},
            }),
            encoding="utf-8",
        )
        self.assertEqual(load_ncb_cards(cards_path=self.cards_file, prices_dir=self.prices_dir), [])
        self.assertEqual(load_ncb_champ_cards(cards_path=self.cards_file, prices_dir=self.prices_dir), [])

        self.collection_csv.write_text(
            "name,expansion,printNumber,finish,totalQtyOwned\n"
            "Adam Smasher,Welcome to Night City - Beta,B141,Foil,1\n",
            encoding="utf-8",
        )
        out_html = self.test_dir / "minimal_wnc.html"
        with patch("tracker.iconics.REPO_ROOT", self.test_dir), \
             patch("tracker.iconics.load_config", side_effect=AssertionError("unexpected load_config")):
            rc, summary = run_iconics_comparison(
                output_path=str(out_html),
                collection_path=str(self.collection_csv),
                cards_path=self.cards_file,
                prices_dir=self.prices_dir,
                database_path=None,
            )
        self.assertEqual(rc, 0)
        self.assertNotIn("Night City Brawl S1", summary)
        html_text = out_html.read_text(encoding="utf-8")
        self.assertNotIn('id="section-BT"', html_text)
        self.assertNotIn('id="pill-tier-BT"', html_text)
        self.assertNotIn('id="set-toggle"', html_text)
        self.assertNotIn('id="section-NR"', html_text)
        self.assertNotIn('id="section-NRC"', html_text)
        self.assertNotIn('id="ncb-view-toggle"', html_text)
        self.assertNotIn('id="view-ncb-table"', html_text)
        self.assertNotIn('id="ms-variant"', html_text)
        self.assertIn("var hasNcb = false;", html_text)
        self.assertIn("const hasNcbChamp = false;", html_text)

        late_html = self.test_dir / "late_ncb.html"
        promo = PromoSetCard("001", "Late Promo", "Nova Rare", "Foil", 901, 50.0, 1, color="Red", card_type="Unit")
        generate_html_dashboard(
            pairs=[IconicCardPair("141", "Adam Smasher", "Legends", "Foil", 101, 102, 25.0, 10.0, 15.0, 150.0, 0, 0)],
            prices_dir=self.prices_dir,
            collection_path=None,
            output_path=str(late_html),
            earliest_beta_date=None,
            earliest_retail_date=None,
            earliest_ncb_date="2099-01-01",
            ncb_cards=[promo],
        )
        late_text = late_html.read_text(encoding="utf-8")
        self.assertIn('id="set-toggle"', late_text)
        self.assertIn('id="section-NR"', late_text)
        self.assertIn("var hasNcb = true;", late_text)
        self.assertIn("activeSetState = applySetTierStatsToggle(", late_text)
        nr_section = late_text.split('id="section-NR"', 1)[1].split('id="view-comparison"', 1)[0]
        self.assertIn("Nova Rares (1)", nr_section)
        self.assertIn('<span class="price-main">N/A</span>', nr_section)
        self.assertIn('data-price=""', nr_section)

    def test_load_ncb_cards_and_trajectories_baseline_carry_forward_and_clamping(self):
        catalog = {
            "_groups": self._base_wnc_iconic_catalog_entries(),
            "301": {
                "productId": 301,
                "name": "Chrome Anticipation",
                "groupName": "Night City Brawl Season 1",
                "printNumber": "001",
                "rarity": "NR",
                "color": "Red",
                "cardType": "Program",
            },
            "302": {
                "productId": 302,
                "name": "Kiroshi Optics",
                "groupName": "Night City Brawl Season 1",
                "printNumber": "002",
                "rarity": "NR",
                "color": "Blue",
                "cardType": "Gear",
            },
            "310": {
                "productId": 310,
                "name": "Cyberware Calibration",
                "groupName": "Night City Brawl Season 1",
                "printNumber": "010",
                "rarity": "Nova Rare",
                "color": "Green",
                "cardType": "Program",
            },
        }
        self.cards_file.write_text(json.dumps(catalog), encoding="utf-8")

        snapshots = {
            "2026-11-05": {"301": {"Foil": {"marketPrice": 99.0}}, "302": {}, "310": {"Foil": {"marketPrice": 5.0}}},
            "2026-11-06": {"301": {"Foil": {"marketPrice": 10.0}}, "302": {"Foil": {"marketPrice": 0.0}}, "310": {"Foil": {"marketPrice": 8.0}}},
            "2026-11-07": {"301": {}, "302": {"Foil": {"marketPrice": 0.0}}, "310": {"Foil": {"marketPrice": 9.0}}},
            "2026-11-08": {"301": {"Foil": {"marketPrice": 14.0}}, "302": {"Foil": {"marketPrice": 30.0}}, "310": {"Foil": {"marketPrice": 10.0}}},
            "2026-11-09": {"302": {"Foil": {"marketPrice": 36.0}}, "310": {"Foil": {"marketPrice": 12.0}}},
        }
        for d, p in snapshots.items():
            (self.prices_dir / f"{d}.json").write_text(json.dumps({"date": d, "prices": p}), encoding="utf-8")

        self.collection_csv.write_text(
            "name,expansion,printNumber,finish,totalQtyOwned,notes\n"
            "Chrome Anticipation,Night City Brawl Season 1,001,Foil,2,2026-10-01\n",
            encoding="utf-8",
        )

        ncb_cards = load_ncb_cards(
            cards_path=self.cards_file,
            prices_dir=self.prices_dir,
            collection_path=str(self.collection_csv),
        )
        self.assertEqual([c.print_number for c in ncb_cards], ["001", "002", "010"])
        self.assertEqual([c.rarity for c in ncb_cards], ["Nova Rare", "Nova Rare", "Nova Rare"])
        self.assertEqual(ncb_cards[0].price, 14.0)
        self.assertEqual(ncb_cards[0].owned, 2)
        self.assertEqual(ncb_cards[1].price, 36.0)

        ncb_dates = ["2026-11-06", "2026-11-07", "2026-11-08", "2026-11-09"]
        price_by_date = {d: snapshots[d] for d in ncb_dates}
        acqs = load_collection_acquisitions(
            collection_path=str(self.collection_csv),
            database_path=None,
            earliest_beta_date="2026-09-13",
            earliest_retail_date="2026-10-30",
            earliest_ncb_date="2026-11-06",
        )
        self.assertEqual(acqs[("Night City Brawl Season 1", "001", "Foil")]["date"], "2026-11-06")

        trajs = build_ncb_trajectories(
            ncb_cards=ncb_cards,
            dates=ncb_dates,
            price_by_date=price_by_date,
            acquisitions=acqs,
        )
        t001, t002 = trajs[0], trajs[1]
        self.assertEqual(t001["points"], [("2026-11-06", 10.0), ("2026-11-07", 10.0), ("2026-11-08", 14.0), ("2026-11-09", 14.0)])
        self.assertEqual(t001["acqDate"], "2026-11-06")
        self.assertEqual(t001["acqCost"], 10.0)
        self.assertEqual(t001["acqDeltaDollar"], 4.0)

        self.assertEqual(t002["baselineDate"], "2026-11-08")
        self.assertEqual(t002["baselinePrice"], 30.0)
        self.assertEqual(t002["changeAll"], 6.0)
        self.assertAlmostEqual(t002["changeAllPct"], 20.0)

    def _require_node(self) -> str:
        return _require_node(self)

    def test_pure_js_set_state_migration_isolation_and_full_descriptor(self):
        node_bin = self._require_node()
        driver = f"""
const vm = require('vm');
const context = {{}};
vm.createContext(context);
vm.runInContext({json.dumps(_SET_STATE_JS)}, context);

const meta = {{
  totalCardCount: 37,
  ncbCardCount: 18,
  ncbChampCardCount: 0,
  hasNcbChamp: false,
  wncBetaRangeLabel: 'B001 \\u2192 B171',
  wncRetailRangeLabel: '001 \\u2192 171',
  ncbRangeLabel: '001 \\u2192 018'
}};
const metaWithChamp = Object.assign({{}}, meta, {{ ncbChampCardCount: 18, hasNcbChamp: true }});

const defFilters = context.defaultSetFilters();
const fresh = context.normalizeSavedFilterState(null);
const legacyFlat = context.normalizeSavedFilterState({{
  edition: 'comparison',
  anchor: 'l7d',
  lowMode: 'all',
  q: 'Panam',
  o: ['owned'],
  r: ['IL'],
  c: ['Red'],
  t: ['Legend'],
  s: 'price-desc',
  b: 'IL',
  statsOpen: true
}});
const legacyLong = context.normalizeSavedFilterState({{
  edition: 'retail',
  lowMode: 'invalid-mode',
  search: 'Judy',
  ownership: ['unowned'],
  rarity: ['IS'],
  sort: 'price-asc'
}});
const afterToNcb = context.switchSetFilterState(
  {{ set: 'wnc', edition: 'retail', anchor: 'acq', lowMode: 'hide', filtersBySet: {{ wnc: context.defaultSetFilters(), ncb: context.defaultSetFilters() }} }},
  'ncb',
  {{ q: 'Smasher', o: ['owned'], r: ['IL'], c: ['Red'], t: ['Legend'], s: 'price-desc', b: 'IL', statsOpen: {{ IL: true, BT: false }} }}
);
const backToWnc = context.switchSetFilterState(
  afterToNcb,
  'wnc',
  {{ q: 'Chrome', o: [], r: [], c: ['Blue'], t: ['Program'], s: 'gain-desc', b: 'all', statsOpen: {{ NR: false }} }}
);
const clampedSavedNcb = context.normalizeSavedFilterState(
  {{ set: 'ncb', edition: 'retail', anchor: 'acq', filtersBySet: {{ wnc: context.defaultSetFilters(), ncb: context.defaultSetFilters() }} }},
  false
);
const clampedSwitchNcb = context.switchSetFilterState(
  {{ set: 'wnc', edition: 'beta', anchor: 'acq', filtersBySet: {{ wnc: context.defaultSetFilters(), ncb: context.defaultSetFilters() }} }},
  'ncb',
  {{ q: 'Smasher', o: [], r: [], c: [], t: [], s: 'num', b: 'all', statsOpen: {{ IL: false }} }},
  false
);
const emptyRangeWnc = context.computeSetViewState('wnc', 'beta', {{
  totalCardCount: 0,
  ncbCardCount: 0,
  wncBetaRangeLabel: '',
  wncRetailRangeLabel: '',
  ncbRangeLabel: ''
}});
const resolvedStats = {{
  ilExplicitFalseOnWide: context.resolveTierStatsOpen({{ IL: false, BT: true }}, 'IL', true),
  btExplicitTrueOnNarrow: context.resolveTierStatsOpen({{ IL: false, BT: true }}, 'BT', false),
  ioUnsetOnWide: context.resolveTierStatsOpen({{ IL: false, BT: true }}, 'IO', true),
  isUnsetOnNarrow: context.resolveTierStatsOpen({{ IL: false, BT: true }}, 'IS', false),
  nrUnsetOnWide: context.resolveTierStatsOpen({{}}, 'NR', true),
  nrExplicitFalseOnWide: context.resolveTierStatsOpen({{ NR: false }}, 'NR', true),
}};
const toggledWncStep1 = context.applySetTierStatsToggle(
  {{ set: 'wnc', edition: 'beta', ncbView: 'table', anchor: 'acq', lowMode: 'all', filtersBySet: {{ wnc: context.defaultSetFilters(), ncb: context.defaultSetFilters() }} }},
  'wnc',
  'IL',
  false,
  true
);
const toggledWncStep2 = context.applySetTierStatsToggle(toggledWncStep1, 'wnc', 'BT', true, true);
const afterFilterSave = context.switchSetFilterState(
  toggledWncStep2,
  'ncb',
  Object.assign({{}}, toggledWncStep2.filtersBySet.wnc, {{ q: 'Smasher' }}),
  true
);
const toggledNcb = context.applySetTierStatsToggle(afterFilterSave, 'ncb', 'NR', false, true);
const toggledNcbChamp = context.applySetTierStatsToggle(toggledNcb, 'ncb', 'NRC', true, true);
const roundTripped = context.normalizeSavedFilterState(JSON.parse(JSON.stringify(toggledNcbChamp)), true);
const out = {{
  defFilters,
  fresh,
  legacyFlat,
  legacyLong,
  afterToNcb,
  backToWnc,
  clampedSavedNcb,
  clampedSwitchNcb,
  emptyRangeWnc,
  resolvedStats,
  roundTripped,
  descriptors: {{
    wncBeta: context.computeSetViewState('wnc', 'beta', meta),
    wncRetail: context.computeSetViewState('wnc', 'retail', meta),
    wncComparison: context.computeSetViewState('wnc', 'comparison', meta),
    ncbBeta: context.computeSetViewState('ncb', 'beta', meta),
    ncbRetail: context.computeSetViewState('ncb', 'retail', meta),
    ncbComparison: context.computeSetViewState('ncb', 'comparison', meta),
    ncbTable: context.computeSetViewState('ncb', 'beta', meta, 'table'),
    ncbWithChamp: context.computeSetViewState('ncb', 'beta', metaWithChamp),
    ncbWithChampTable: context.computeSetViewState('ncb', 'beta', metaWithChamp, 'table'),
  }}
}};
process.stdout.write(JSON.stringify(out));
"""
        proc = subprocess.run(
            [node_bin, "-e", driver],
            capture_output=True,
            text=True,
            encoding="utf-8",
        )
        self.assertEqual(proc.returncode, 0, msg=proc.stderr)
        res = json.loads(proc.stdout)

        clean_default = {"q": "", "o": [], "r": [], "c": [], "t": [], "ser": [], "s": "num", "b": "all", "statsOpen": {}}
        self.assertEqual(res["defFilters"], clean_default)
        self.assertEqual(res["fresh"]["set"], "wnc")
        self.assertEqual(res["fresh"]["edition"], "beta")
        self.assertEqual(res["fresh"]["ncbView"], "charts")
        self.assertEqual(res["fresh"]["eorView"], "charts")
        self.assertEqual(res["fresh"]["lowMode"], "current")
        self.assertEqual(res["fresh"]["filtersBySet"]["ncb"], clean_default)
        self.assertEqual(res["fresh"]["filtersBySet"]["eor"], clean_default)

        self.assertEqual(res["legacyFlat"]["set"], "wnc")
        self.assertEqual(res["legacyFlat"]["edition"], "comparison")
        self.assertEqual(res["legacyFlat"]["ncbView"], "charts")
        self.assertEqual(res["legacyFlat"]["anchor"], "l7d")
        self.assertEqual(res["legacyFlat"]["lowMode"], "all")
        self.assertEqual(res["legacyFlat"]["filtersBySet"]["wnc"], {
            "q": "Panam", "o": ["owned"], "r": ["IL"], "c": ["Red"], "t": ["Legend"], "ser": [], "s": "price-desc", "b": "IL", "statsOpen": {},
        })
        self.assertEqual(res["legacyFlat"]["filtersBySet"]["ncb"], clean_default)

        self.assertEqual(res["legacyLong"]["set"], "wnc")
        self.assertEqual(res["legacyLong"]["edition"], "retail")
        self.assertEqual(res["legacyLong"]["ncbView"], "charts")
        self.assertEqual(res["legacyLong"]["lowMode"], "current")
        self.assertEqual(res["legacyLong"]["filtersBySet"]["wnc"]["q"], "Judy")
        self.assertEqual(res["legacyLong"]["filtersBySet"]["wnc"]["o"], ["unowned"])
        self.assertEqual(res["legacyLong"]["filtersBySet"]["wnc"]["r"], ["IS"])
        self.assertEqual(res["legacyLong"]["filtersBySet"]["wnc"]["s"], "price-asc")

        self.assertEqual(res["afterToNcb"]["set"], "ncb")
        self.assertEqual(res["afterToNcb"]["edition"], "retail")
        self.assertEqual(res["afterToNcb"]["ncbView"], "charts")
        self.assertEqual(res["afterToNcb"]["lowMode"], "hide")
        self.assertEqual(res["afterToNcb"]["filtersBySet"]["wnc"]["q"], "Smasher")
        self.assertEqual(res["afterToNcb"]["filtersBySet"]["wnc"]["statsOpen"], {"IL": True, "BT": False})
        self.assertEqual(res["afterToNcb"]["filtersBySet"]["ncb"], clean_default)

        self.assertEqual(res["backToWnc"]["set"], "wnc")
        self.assertEqual(res["backToWnc"]["edition"], "retail")
        self.assertEqual(res["backToWnc"]["ncbView"], "charts")
        self.assertEqual(res["backToWnc"]["lowMode"], "hide")
        self.assertEqual(res["backToWnc"]["filtersBySet"]["wnc"]["q"], "Smasher")
        self.assertEqual(res["backToWnc"]["filtersBySet"]["wnc"]["statsOpen"], {"IL": True, "BT": False})
        self.assertEqual(res["backToWnc"]["filtersBySet"]["ncb"]["q"], "Chrome")
        self.assertEqual(res["backToWnc"]["filtersBySet"]["ncb"]["c"], ["Blue"])
        self.assertEqual(res["backToWnc"]["filtersBySet"]["ncb"]["statsOpen"], {"NR": False})

        self.assertEqual(res["clampedSavedNcb"]["set"], "wnc")
        self.assertEqual(res["clampedSwitchNcb"]["set"], "wnc")
        self.assertEqual(res["clampedSwitchNcb"]["filtersBySet"]["wnc"]["statsOpen"], {"IL": False})
        self.assertEqual(res["emptyRangeWnc"]["sortNumLabel"], "Print #")
        self.assertEqual(res["resolvedStats"], {
            "ilExplicitFalseOnWide": False,
            "btExplicitTrueOnNarrow": True,
            "ioUnsetOnWide": True,
            "isUnsetOnNarrow": False,
            "nrUnsetOnWide": True,
            "nrExplicitFalseOnWide": False,
        })
        self.assertEqual(res["roundTripped"]["ncbView"], "table")
        self.assertEqual(res["roundTripped"]["lowMode"], "all")
        self.assertEqual(res["roundTripped"]["filtersBySet"]["wnc"]["q"], "Smasher")
        self.assertEqual(res["roundTripped"]["filtersBySet"]["wnc"]["statsOpen"], {"IL": False, "BT": True})
        self.assertNotIn("IO", res["roundTripped"]["filtersBySet"]["wnc"]["statsOpen"])
        self.assertNotIn("IS", res["roundTripped"]["filtersBySet"]["wnc"]["statsOpen"])
        self.assertEqual(res["roundTripped"]["filtersBySet"]["ncb"]["statsOpen"], {"NR": False, "NRC": True})

        descriptors = res["descriptors"]
        expected_keys = {
            "title",
            "showClusterView",
            "showEditionToggle",
            "showNcbViewToggle",
            "showEorViewToggle",
            "showMsRarity",
            "showMsVariant",
            "showMsEorVariant",
            "showMsEorSerialized",
            "showLegendTypeItem",
            "showSectionNR",
            "showSectionNRC",
            "showSectionEOR",
            "showSectionEORStamped",
            "showSectionEORSerialized",
            "showWncTiers",
            "showComparisonView",
            "showNcbTableView",
            "showEorTableView",
            "showBasisCluster",
            "sortNumLabel",
            "countDenominator",
        }
        for k, desc in descriptors.items():
            self.assertEqual(set(desc.keys()), expected_keys, msg=f"Key mismatch for {k}")

        eor_defaults = {
            "showEorViewToggle": False,
            "showMsEorVariant": False,
            "showMsEorSerialized": False,
            "showSectionEOR": False,
            "showSectionEORStamped": False,
            "showSectionEORSerialized": False,
            "showEorTableView": False,
        }
        self.assertEqual(descriptors["wncBeta"], {
            "title": "Welcome to Night City \u2013 Iconic & Promo Price Trajectories",
            "showClusterView": True,
            "showEditionToggle": True,
            "showNcbViewToggle": False,
            "showMsRarity": True,
            "showMsVariant": False,
            "showLegendTypeItem": True,
            "showSectionNR": False,
            "showSectionNRC": False,
            "showWncTiers": True,
            "showComparisonView": False,
            "showNcbTableView": False,
            "showBasisCluster": True,
            "sortNumLabel": "Print # (B001 \u2192 B171)",
            "countDenominator": 37,
            **eor_defaults,
        })
        self.assertEqual(descriptors["wncRetail"], {
            "title": "Welcome to Night City \u2013 Iconic & Promo Price Trajectories",
            "showClusterView": True,
            "showEditionToggle": True,
            "showNcbViewToggle": False,
            "showMsRarity": True,
            "showMsVariant": False,
            "showLegendTypeItem": True,
            "showSectionNR": False,
            "showSectionNRC": False,
            "showWncTiers": True,
            "showComparisonView": False,
            "showNcbTableView": False,
            "showBasisCluster": True,
            "sortNumLabel": "Print # (001 \u2192 171)",
            "countDenominator": 37,
            **eor_defaults,
        })
        self.assertEqual(descriptors["wncComparison"], {
            "title": "Welcome to Night City \u2013 Iconic & Promo Price Trajectories",
            "showClusterView": True,
            "showEditionToggle": True,
            "showNcbViewToggle": False,
            "showMsRarity": True,
            "showMsVariant": False,
            "showLegendTypeItem": True,
            "showSectionNR": False,
            "showSectionNRC": False,
            "showWncTiers": False,
            "showComparisonView": True,
            "showNcbTableView": False,
            "showBasisCluster": False,
            "sortNumLabel": "Print # (001 \u2192 171)",
            "countDenominator": 37,
            **eor_defaults,
        })
        expected_ncb = {
            "title": "Night City Brawl Season 1 \u2013 Nova Rare Price Trajectories",
            "showClusterView": True,
            "showEditionToggle": False,
            "showNcbViewToggle": True,
            "showMsRarity": False,
            "showMsVariant": False,
            "showLegendTypeItem": False,
            "showSectionNR": True,
            "showSectionNRC": False,
            "showWncTiers": False,
            "showComparisonView": False,
            "showNcbTableView": False,
            "showBasisCluster": True,
            "sortNumLabel": "Print # (001 \u2192 018)",
            "countDenominator": 18,
            **eor_defaults,
        }
        self.assertEqual(descriptors["ncbBeta"], expected_ncb)
        self.assertEqual(descriptors["ncbRetail"], expected_ncb)
        self.assertEqual(descriptors["ncbComparison"], expected_ncb)
        self.assertEqual(descriptors["ncbTable"], {
            "title": "Night City Brawl Season 1 \u2013 Nova Rare Price Trajectories",
            "showClusterView": True,
            "showEditionToggle": False,
            "showNcbViewToggle": True,
            "showMsRarity": False,
            "showMsVariant": False,
            "showLegendTypeItem": False,
            "showSectionNR": False,
            "showSectionNRC": False,
            "showWncTiers": False,
            "showComparisonView": False,
            "showNcbTableView": True,
            "showBasisCluster": False,
            "sortNumLabel": "Print # (001 \u2192 018)",
            "countDenominator": 18,
            **eor_defaults,
        })
        self.assertEqual(descriptors["ncbWithChamp"], {
            "title": "Night City Brawl Season 1 \u2013 Nova Rare Price Trajectories",
            "showClusterView": True,
            "showEditionToggle": False,
            "showNcbViewToggle": True,
            "showMsRarity": False,
            "showMsVariant": True,
            "showLegendTypeItem": False,
            "showSectionNR": True,
            "showSectionNRC": True,
            "showWncTiers": False,
            "showComparisonView": False,
            "showNcbTableView": False,
            "showBasisCluster": True,
            "sortNumLabel": "Print # (001 \u2192 018)",
            "countDenominator": 36,
            **eor_defaults,
        })
        self.assertEqual(descriptors["ncbWithChampTable"], {
            "title": "Night City Brawl Season 1 \u2013 Nova Rare Price Trajectories",
            "showClusterView": True,
            "showEditionToggle": False,
            "showNcbViewToggle": True,
            "showMsRarity": False,
            "showMsVariant": True,
            "showLegendTypeItem": False,
            "showSectionNR": False,
            "showSectionNRC": False,
            "showWncTiers": False,
            "showComparisonView": False,
            "showNcbTableView": True,
            "showBasisCluster": False,
            "sortNumLabel": "Print # (001 \u2192 018)",
            "countDenominator": 36,
            **eor_defaults,
        })

    def test_console_summary_76_col_width_with_box_toppers_and_ncb(self):
        summaries = [
            TierSummary("Legends", 10, 10, 4, 8, 125.00, 45.00, 80.00),
            TierSummary("Others", 14, 14, 2, 10, 75.50, 22.00, 53.50),
            TierSummary("Secrets", 7, 7, 1, 5, 199.99, 65.00, 134.99),
            TierSummary("Box Toppers", 6, 6, 6, 0, 140.00, 40.00, 100.00),
        ]
        pairs = [
            IconicCardPair(f"{i:03d}", f"Card {i}", "Legends", "Foil", i, i + 100, 50.0, 20.0, 30.0, 150.0, 1, 1)
            for i in range(1, 38)
        ]
        ncb_cards = [
            PromoSetCard(f"{i:03d}", f"NCB {i}", "Nova Rare", "Foil", 500 + i, 25.0 if i <= 16 else None, 1 if i <= 8 else 0)
            for i in range(1, 19)
        ]
        ncb_champ_cards = [
            PromoSetCard(
                f"{i:03d}",
                f"NCB {i} (Brawl Champ)",
                "Nova Rare",
                "Foil",
                600 + i,
                80.0 if i <= 7 else None,
                1 if i in (11, 15) else 0,
                variant="Brawl Champ",
            )
            for i in range(1, 19)
        ]
        summary = format_console_summary(
            tier_summaries=summaries,
            pairs=pairs,
            output_path="set_price_trajectories.html",
            collection_name="active_collection.csv",
            collection_mtime_date="2026-11-14",
            ncb_cards=ncb_cards,
            ncb_champ_cards=ncb_champ_cards,
        )
        lines = summary.splitlines()
        self.assertLessEqual(max(len(line) for line in lines), 76)
        self.assertIn("=============== Welcome to Night City: Iconics & Box Toppers ===============", summary)
        self.assertIn("Owned WNC Value:", summary)
        self.assertIn("Box Toppers (6)     6/6          0/6", summary)
        self.assertIn("Night City Brawl S1: Nova Rares", summary)
        self.assertIn("8/18 (8 cards)", summary)
        self.assertIn("Set (16/18 priced):", summary)
        self.assertIn("Night City Brawl S1: Brawl Champ", summary)
        self.assertIn("2/18 (2 cards)", summary)
        self.assertIn("Set (7/18 priced):", summary)
        self.assertIn("Note: Owned value excludes 2 unpriced card(s)", summary)

    def test_overlapping_print_numbers_across_rarities_do_not_collide_in_comparison(self):
        il_pair = IconicCardPair(
            "001", "Iconic Overlap", "Legends", "Foil",
            101, 102, 120.0, 55.0, 65.0, 118.2, 3, 2,
            color="Red", card_type="Legend",
            beta_expansion="Welcome to Night City - Beta",
            retail_expansion="Welcome to Night City - Retail",
        )
        bt_pair = IconicCardPair(
            "001", "Box Topper Overlap", "Box Toppers", "Foil",
            201, 202, 85.0, 30.0, 55.0, 183.3, 1, 4,
            color="Blue", card_type="Unit",
            beta_expansion="Box Toppers - Beta",
            retail_expansion="Box Toppers - Retail",
        )
        (self.prices_dir / "2026-11-09.json").write_text(
            json.dumps({
                "date": "2026-11-09",
                "prices": {
                    "101": {"Foil": {"marketPrice": 120.0}},
                    "102": {"Foil": {"marketPrice": 55.0}},
                    "201": {"Foil": {"marketPrice": 85.0}},
                    "202": {"Foil": {"marketPrice": 30.0}},
                },
            }),
            encoding="utf-8",
        )
        out_html = self.test_dir / "overlap_comp.html"
        generate_html_dashboard(
            pairs=[il_pair, bt_pair],
            prices_dir=self.prices_dir,
            collection_path=None,
            output_path=str(out_html),
            earliest_beta_date=None,
            earliest_retail_date=None,
        )
        html_text = out_html.read_text(encoding="utf-8")
        table_il = html_text.split('id="table-IL"', 1)[1].split("</table>", 1)[0]
        table_bt = html_text.split('id="table-BT"', 1)[1].split("</table>", 1)[0]
        self.assertIn("Iconic Overlap", table_il)
        self.assertIn("$120.00", table_il)
        self.assertIn("$55.00", table_il)
        self.assertIn('id="total-b-owned-IL">3</td>', table_il)
        self.assertIn('id="total-r-owned-IL">2</td>', table_il)
        self.assertNotIn("Box Topper Overlap", table_il)

        self.assertIn("Box Topper Overlap", table_bt)
        self.assertIn("$85.00", table_bt)
        self.assertIn("$30.00", table_bt)
        self.assertIn('id="total-b-owned-BT">1</td>', table_bt)
        self.assertIn('id="total-r-owned-BT">4</td>', table_bt)
        self.assertNotIn("Iconic Overlap", table_bt)

    def test_run_iconics_comparison_loads_catalog_context_once(self):
        catalog = {
            "_groups": self._base_wnc_iconic_catalog_entries(),
            "101": {
                "productId": 101,
                "name": "Adam Smasher",
                "groupName": "Welcome to Night City - Beta",
                "printNumber": "B141",
                "rarity": "IL",
                "color": "Red",
                "cardType": "Legend",
            },
            "102": {
                "productId": 102,
                "name": "Adam Smasher",
                "groupName": "Welcome to Night City - Retail",
                "printNumber": "141",
                "rarity": "IL",
                "color": "Red",
                "cardType": "Legend",
            },
            "301": {
                "productId": 301,
                "name": "Chrome Anticipation",
                "groupName": "Night City Brawl Season 1",
                "printNumber": "001",
                "rarity": "Nova Rare",
                "color": "Red",
                "cardType": "Program",
            },
        }
        self.cards_file.write_text(json.dumps(catalog), encoding="utf-8")
        (self.prices_dir / "2026-11-09.json").write_text(
            json.dumps({
                "date": "2026-11-09",
                "prices": {
                    "101": {"Foil": {"marketPrice": 25.0}},
                    "102": {"Foil": {"marketPrice": 10.0}},
                    "301": {"Foil": {"marketPrice": 15.0}},
                },
            }),
            encoding="utf-8",
        )
        self.collection_csv.write_text(
            "name,expansion,printNumber,finish,totalQtyOwned\n"
            "Adam Smasher,Welcome to Night City - Beta,B141,Foil,1\n",
            encoding="utf-8",
        )
        out_html = self.test_dir / "single_catalog_ctx.html"
        with patch("tracker.iconics.REPO_ROOT", self.test_dir), \
             patch("tracker.iconics.load_config", side_effect=AssertionError("unexpected load_config")), \
             patch("tracker.iconics._load_catalog_and_price_context", wraps=_load_catalog_and_price_context) as mock_ctx:
            rc, _ = run_iconics_comparison(
                output_path=str(out_html),
                collection_path=str(self.collection_csv),
                cards_path=self.cards_file,
                prices_dir=self.prices_dir,
                database_path=None,
            )
        self.assertEqual(rc, 0)
        self.assertEqual(mock_ctx.call_count, 1)

    def test_catalog_context_validates_bound_paths(self):
        catalog = {
            "_groups": self._base_wnc_iconic_catalog_entries(),
            "101": {
                "productId": 101,
                "name": "Adam Smasher",
                "groupName": "Welcome to Night City - Beta",
                "printNumber": "B141",
                "rarity": "IL",
            },
            "102": {
                "productId": 102,
                "name": "Adam Smasher",
                "groupName": "Welcome to Night City - Retail",
                "printNumber": "141",
                "rarity": "IL",
            },
            "301": {
                "productId": 301,
                "name": "Chrome Anticipation",
                "groupName": "Night City Brawl Season 1",
                "printNumber": "001",
                "rarity": "Nova Rare",
            },
        }
        self.cards_file.write_text(json.dumps(catalog), encoding="utf-8")
        (self.prices_dir / "2026-11-09.json").write_text(
            json.dumps({
                "date": "2026-11-09",
                "prices": {
                    "101": {"Foil": {"marketPrice": 25.0}},
                    "102": {"Foil": {"marketPrice": 10.0}},
                    "301": {"Foil": {"marketPrice": 15.0}},
                },
            }),
            encoding="utf-8",
        )
        ctx = _load_catalog_and_price_context(self.cards_file, self.prices_dir)
        pairs, _, _ = load_iconic_pairs(cards_path=self.cards_file, prices_dir=self.prices_dir, catalog_context=ctx)
        ncb_cards = load_ncb_cards(cards_path=self.cards_file, prices_dir=self.prices_dir, catalog_context=ctx)
        self.assertEqual(len(pairs), 1)
        self.assertEqual(len(ncb_cards), 1)

        other_cards = self.test_dir / "other_cards.json"
        other_prices = self.test_dir / "other_prices"
        with self.assertRaises(ValueError):
            load_iconic_pairs(cards_path=other_cards, prices_dir=self.prices_dir, catalog_context=ctx)
        with self.assertRaises(ValueError):
            load_ncb_cards(cards_path=self.cards_file, prices_dir=other_prices, catalog_context=ctx)

    def test_empty_wnc_collection_match_emits_four_group_warning(self):
        catalog = {
            "_groups": self._base_wnc_iconic_catalog_entries(),
            "101": {
                "productId": 101,
                "name": "Adam Smasher",
                "groupName": "Welcome to Night City - Beta",
                "printNumber": "B141",
                "rarity": "IL",
            },
            "102": {
                "productId": 102,
                "name": "Adam Smasher",
                "groupName": "Welcome to Night City - Retail",
                "printNumber": "141",
                "rarity": "IL",
            },
        }
        self.cards_file.write_text(json.dumps(catalog), encoding="utf-8")
        (self.prices_dir / "2026-11-09.json").write_text(
            json.dumps({"date": "2026-11-09", "prices": {"101": {"Foil": {"marketPrice": 25.0}}, "102": {"Foil": {"marketPrice": 10.0}}}}),
            encoding="utf-8",
        )
        self.collection_csv.write_text(
            "name,expansion,printNumber,finish,totalQtyOwned\n"
            "Chrome Anticipation,Night City Brawl Season 1,001,Foil,1\n",
            encoding="utf-8",
        )
        stderr_buf = io.StringIO()
        with patch("sys.stderr", stderr_buf):
            load_iconic_pairs(
                cards_path=self.cards_file,
                prices_dir=self.prices_dir,
                collection_path=str(self.collection_csv),
            )
        self.assertIn(
            "Warning: Collection contains records but zero rows matched "
            "'Welcome to Night City - Beta', 'Welcome to Night City - Retail', "
            "'Box Toppers - Beta', or 'Box Toppers - Retail'.",
            stderr_buf.getvalue(),
        )

    def test_extract_finish_price_low_price_field(self):
        p_data = {
            "Normal": {"marketPrice": 12.0, "lowPrice": 9.5},
            "Foil": {"marketPrice": 34.0, "lowPrice": 15.13},
        }
        self.assertEqual(extract_finish_price(p_data, "Standard", field="lowPrice"), 9.5)
        self.assertEqual(extract_finish_price(p_data, "Normal", field="lowPrice"), 9.5)
        self.assertEqual(extract_finish_price(p_data, "Foil", field="lowPrice"), 15.13)
        self.assertIsNone(extract_finish_price({"Foil": {"marketPrice": 10.0, "lowPrice": 0.0}}, "Foil", field="lowPrice"))

    def test_build_card_trajectory_populates_latest_day_low_price_only(self):
        dates = ["2026-11-13", "2026-11-14", "2026-11-15"]
        price_by_date = {
            "2026-11-13": {"714306": {"Foil": {"marketPrice": 107.55, "lowPrice": 99.00}}},
            "2026-11-14": {"714306": {"Foil": {"marketPrice": 107.03, "lowPrice": 99.50}}},
            "2026-11-15": {"714306": {"Foil": {"marketPrice": 107.03, "lowPrice": 98.80}}},
        }
        traj = _build_card_trajectory(
            pid=714306,
            name="V - Streetkid (ILegend)",
            display_pnum="B144",
            clean_pnum="144",
            rarity_code="IL",
            color="Red",
            card_type="Legend",
            valid_finish="Foil",
            owned_qty=1,
            expansion_name="Welcome to Night City - Beta",
            dates=dates,
            price_by_date=price_by_date,
            acquisitions={},
        )
        self.assertEqual(traj["currentPrice"], 107.03)
        self.assertEqual(traj["currentLowPrice"], 98.80)
        self.assertEqual(traj["lowPoints"], [99.00, 99.50, 98.80])
        self.assertEqual(traj["lowPoints"][-1], traj["currentLowPrice"])
        self.assertEqual(traj["minPrice"], 107.03)
        self.assertEqual(traj["maxPrice"], 107.55)

        # Missing or $0.00 intermediate lowPrice remains None without carrying forward
        price_by_date["2026-11-14"]["714306"]["Foil"] = {"marketPrice": 107.03, "lowPrice": 0.0}
        traj_mid_gap = _build_card_trajectory(
            pid=714306,
            name="V - Streetkid (ILegend)",
            display_pnum="B144",
            clean_pnum="144",
            rarity_code="IL",
            color="Red",
            card_type="Legend",
            valid_finish="Foil",
            owned_qty=1,
            expansion_name="Welcome to Night City - Beta",
            dates=dates,
            price_by_date=price_by_date,
            acquisitions={},
        )
        self.assertEqual(traj_mid_gap["lowPoints"], [99.00, None, 98.80])
        self.assertEqual(traj_mid_gap["lowPoints"][-1], traj_mid_gap["currentLowPrice"])

        # Missing lowPrice on the latest day must remain None without carrying forward prior days
        price_by_date["2026-11-15"]["714306"]["Foil"] = {"marketPrice": 107.03}
        traj_no_latest_low = _build_card_trajectory(
            pid=714306,
            name="V - Streetkid (ILegend)",
            display_pnum="B144",
            clean_pnum="144",
            rarity_code="IL",
            color="Red",
            card_type="Legend",
            valid_finish="Foil",
            owned_qty=1,
            expansion_name="Welcome to Night City - Beta",
            dates=dates,
            price_by_date=price_by_date,
            acquisitions={},
        )
        self.assertIsNone(traj_no_latest_low["currentLowPrice"])
        self.assertEqual(traj_no_latest_low["lowPoints"], [99.00, None, None])

        # Unpriced cards (hasPrice == False) must not expose an orphan lowPrice
        unpriced_by_date = {
            "2026-11-13": {},
            "2026-11-14": {},
            "2026-11-15": {"729825": {"Foil": {"marketPrice": None, "lowPrice": 199.99}}},
        }
        traj_unpriced = _build_card_trajectory(
            pid=729825,
            name="V - Streetkid (ILegend)",
            display_pnum="144",
            clean_pnum="144",
            rarity_code="IL",
            color="Red",
            card_type="Legend",
            valid_finish="Foil",
            owned_qty=0,
            expansion_name="Welcome to Night City - Retail",
            dates=dates,
            price_by_date=unpriced_by_date,
            acquisitions={},
        )
        self.assertFalse(traj_unpriced["hasPrice"])
        self.assertEqual(traj_unpriced["currentLowPrice"], 199.99)
        self.assertEqual(traj_unpriced["lowPoints"], [])

    def test_generate_svg_chart_renders_low_price_endpoint_and_expands_y_axis(self):
        points = [("2026-11-06", 20.0), ("2026-11-09", 34.0), ("2026-11-15", 34.0)]
        svg = generate_svg_chart(points, card_id="n_719700", low_price=15.13)
        self.assertIn('data-card-id="n_719700"', svg)
        self.assertIn('class="chart-y-max"', svg)
        self.assertIn('<g class="low-price-line-layer">', svg)
        self.assertIn('<g class="low-price-dot-layer">', svg)
        self.assertIn(">$34</text>", svg)
        self.assertIn(">$0</text>", svg)
        self.assertIn('class="low-price-connector"', svg)
        self.assertIn('class="low-price-dot"', svg)
        self.assertIn('data-low="true"', svg)
        self.assertIn('data-price="$15.13"', svg)
        self.assertIn('data-low-price="$15.13"', svg)
        self.assertLess(svg.index('class="low-price-dot"'), svg.index('low-hit-point'))

        # Overlapping lowPrice == marketPrice on latest-day acquisition omits .low-price-dot so gold acq core stays unoccluded
        svg_overlap = generate_svg_chart(
            points,
            card_id="n_719700",
            acq_info={"date": "2026-11-15", "cost": 34.0},
            low_price=34.0,
        )
        self.assertNotIn("low-price-connector", svg_overlap)
        self.assertNotIn('data-low="true"', svg_overlap)
        self.assertNotIn('class="low-price-dot"', svg_overlap)
        self.assertIn('data-acq="true" data-acq-cost="$34.00" data-low-price="$34.00"', svg_overlap)

        # Small non-zero gap (0 < gap < 5.0) on non-acquisition day uses standard r=3.0 violet dot (not r=6.5)
        svg_tiny_gap = generate_svg_chart(points, card_id="n_719700", low_price=33.50)
        self.assertNotIn("low-price-connector", svg_tiny_gap)
        self.assertNotIn('r="6.5"', svg_tiny_gap)
        self.assertIn('r="3.0" class="low-price-dot"', svg_tiny_gap)

        # Close-but-separate gap (5.0 <= gap < 8.0) renders dot and connector without overlapping hit target
        # For 0..34, y_range = 34.0 and plot_h = 82 => 3.0 price diff is ~7.2px
        svg_mid_gap = generate_svg_chart(points, card_id="n_719700", low_price=31.00)
        self.assertIn('class="low-price-connector"', svg_mid_gap)
        self.assertIn('class="low-price-dot" fill="#0d1117" stroke="#bc8cff" stroke-width="1.5" style="pointer-events: none;"', svg_mid_gap)
        self.assertNotIn('data-low="true"', svg_mid_gap)
        self.assertIn('data-low-price="$31.00"', svg_mid_gap)

        svg_no_low = generate_svg_chart(points, card_id="n_719700")
        self.assertIn(">$34</text>", svg_no_low)
        self.assertIn(">$0</text>", svg_no_low)
        self.assertNotIn("low-price-connector", svg_no_low)

        svg_high_low = generate_svg_chart(points, card_id="n_719700", low_price=45.0)
        self.assertIn(">$45</text>", svg_high_low)
        self.assertIn(">$0</text>", svg_high_low)

        # Initial SVG line color matches setAnchor() strict sign thresholds (>0, <0, ==0)
        self.assertIn('stroke="#3fb950"', generate_svg_chart([("2026-11-14", 100.0), ("2026-11-15", 100.5)], card_id="up"))
        self.assertIn('stroke="#f85149"', generate_svg_chart([("2026-11-14", 100.0), ("2026-11-15", 99.5)], card_id="dn"))
        self.assertIn('stroke="#58a6ff"', generate_svg_chart([("2026-11-14", 100.0), ("2026-11-15", 100.0)], card_id="fl"))

    def test_generate_svg_chart_anchors_y_axis_to_zero_and_scales_proportionally(self):
        """Verify y-axis anchors to $0 so narrow percentage swings stay flatter than wide swings."""
        svg_tight = generate_svg_chart([("2026-11-14", 95.0), ("2026-11-15", 100.0)], card_id="tight")
        self.assertIn(">$100</text>", svg_tight)
        self.assertIn(">$0</text>", svg_tight)
        self.assertIn('points="42.0,20.1 324.0,16.0"', svg_tight)

        svg_wide = generate_svg_chart([("2026-11-14", 50.0), ("2026-11-15", 100.0)], card_id="wide")
        self.assertIn('points="42.0,57.0 324.0,16.0"', svg_wide)

        svg_frac = generate_svg_chart([("2026-11-14", 20.0), ("2026-11-15", 34.50)], card_id="frac")
        self.assertIn(">$35</text>", svg_frac)
        self.assertIn(">$0</text>", svg_frac)
        self.assertIn('points="42.0,51.1 324.0,17.2"', svg_frac)

    def test_generate_svg_chart_flat_subdollar_and_zero_series(self):
        """Verify flat, sub-dollar, and zero-priced series render valid $0-anchored bounds."""
        svg_flat = generate_svg_chart([("2026-11-14", 100.0), ("2026-11-15", 100.0)], card_id="flat")
        self.assertIn(">$100</text>", svg_flat)
        self.assertIn(">$0</text>", svg_flat)
        self.assertIn('points="42.0,16.0 324.0,16.0"', svg_flat)

        svg_sub = generate_svg_chart([("2026-11-14", 0.25), ("2026-11-15", 0.50)], card_id="sub")
        self.assertIn(">$1</text>", svg_sub)
        self.assertIn(">$0</text>", svg_sub)
        self.assertIn('points="42.0,77.5 324.0,57.0"', svg_sub)

        svg_zero = generate_svg_chart([("2026-11-14", 0.0), ("2026-11-15", 0.0)], card_id="zero")
        self.assertIn(">$1</text>", svg_zero)
        self.assertIn(">$0</text>", svg_zero)
        self.assertIn('points="42.0,98.0 324.0,98.0"', svg_zero)

    def test_render_card_tile_shows_low_tooltip_and_preserves_acq_row(self):
        tile_html = _render_card_tile(
            {
                "productId": "714306",
                "name": "V - Streetkid (ILegend)",
                "printNumber": "B144",
                "rarity": "IL",
                "color": "Red",
                "cardType": "Legend",
                "currentPrice": 107.03,
                "currentLowPrice": 98.80,
                "hasPrice": True,
                "ownedQty": 1,
                "change7d": -5.40,
                "change7dPct": -4.8,
                "changeAll": 27.54,
                "changeAllPct": 34.6,
                "hasAcquisition": True,
                "acqDate": "2026-10-13",
                "acqCost": 125.56,
                "acqDeltaDollar": -18.53,
                "acqDeltaPct": -14.8,
                "svgChart": "<svg></svg>",
            },
            edition_name="beta",
            initial_display="flex",
        )
        self.assertIn('class="price-main price-low-tooltip"', tile_html)
        self.assertIn('data-tooltip="Current TCG Low (excl. shipping): $98.80"', tile_html)
        self.assertNotIn("price-low-badge", tile_html)
        self.assertIn("Acq base:", tile_html)
        self.assertIn("$125.56", tile_html)
        self.assertIn("-$18.53 (-14.8%)", tile_html)

        # Unpriced or missing-low tile keeps plain .price-main without tooltip
        unpriced_tile = _render_card_tile(
            {
                "productId": "714306",
                "name": "V - Streetkid (ILegend)",
                "printNumber": "B144",
                "rarity": "IL",
                "color": "Red",
                "cardType": "Legend",
                "currentPrice": 0.0,
                "currentLowPrice": None,
                "hasPrice": False,
                "ownedQty": 0,
                "change7d": 0.0,
                "change7dPct": 0.0,
                "changeAll": 0.0,
                "changeAllPct": 0.0,
                "hasAcquisition": False,
                "svgChart": "<svg></svg>",
            },
            edition_name="beta",
            initial_display="flex",
        )
        self.assertIn('<span class="price-main">N/A</span>', unpriced_tile)
        self.assertNotIn("price-low-tooltip", unpriced_tile)

    def test_stamped_variants_excluded_from_regular_ncb_owned_counts_and_acquisitions(self):
        from tracker.iconics import _collect_owned_counts
        from tracker.iconics_common import load_validated_collection_rows
        from tracker.iconics_html import load_collection_acquisitions
        from tracker.valuation import init_database

        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            csv_path = tmp_path / "collection.csv"
            csv_path.write_text(
                "name,expansion,printNumber,finish,totalQtyOwned,notes,tags\n"
                'Maman Brigitte - Spirit of Death,Night City Brawl Season 1,015,Foil,2,"2026-11-07: 1 (Brawl Champ); 2026-11-12: 1",\n'
                'Maman Brigitte - Spirit of Death,Night City Brawl Season 1,015,Foil,1,"2026-12-19: 1 (Judge)","Judge"\n'
                'Wraith Marauders,Night City Brawl Season 1,011,Foil,1,"2026-11-21: 1 (Brawl Champ)",\n',
                encoding="utf-8",
            )
            db_path = tmp_path / "history.db"
            conn = init_database(str(db_path))
            cur = conn.cursor()
            cur.execute("""
                INSERT INTO card_metadata (card_key, product_id, name, print_number, expansion, finish, rarity, color, first_seen_date, baseline_market_price, item_type, variant)
                VALUES
                ('Night City Brawl Season 1::015::Brawl Champ::Foil::2026-11-07', 733506, 'Maman Brigitte - Spirit of Death (Brawl Champ)', '015', 'Night City Brawl Season 1', 'Foil', 'Nova', 'Blue', '2026-11-07', 89.99, 'Card', 'Brawl Champ'),
                ('Night City Brawl Season 1::015::Foil::2026-11-12', 719698, 'Maman Brigitte - Spirit of Death', '015', 'Night City Brawl Season 1', 'Foil', 'Nova', 'Blue', '2026-11-12', 6.63, 'Card', NULL)
            """)
            conn.commit()
            conn.close()

            vrows = load_validated_collection_rows(str(csv_path))
            counts, _, _ = _collect_owned_counts(
                str(csv_path),
                vrows,
                {
                    ("Night City Brawl Season 1", "015"): "Foil",
                    ("Night City Brawl Season 1", "011"): "Foil",
                },
                {"Night City Brawl Season 1"},
            )
            self.assertEqual(counts.get(("Night City Brawl Season 1", "015", "Foil")), 1)
            self.assertNotIn(("Night City Brawl Season 1", "011", "Foil"), counts)

            from tracker.iconics import _collect_variant_owned_counts
            champ_counts, _, _ = _collect_variant_owned_counts(
                str(csv_path),
                vrows,
                {
                    ("Night City Brawl Season 1", "015"): "Foil",
                    ("Night City Brawl Season 1", "011"): "Foil",
                },
                {"Night City Brawl Season 1"},
                target_variant="Brawl Champ",
            )
            self.assertEqual(champ_counts.get(("Night City Brawl Season 1", "015", "Foil", "Brawl Champ")), 1)
            self.assertNotIn(("Night City Brawl Season 1", "015", "Foil", "Judge"), champ_counts)

            acqs = load_collection_acquisitions(
                str(csv_path),
                str(db_path),
                earliest_beta_date="2026-09-11",
                earliest_retail_date="2026-10-30",
                validated_rows=vrows,
                earliest_ncb_date="2026-11-05",
            )
            self.assertIn(("Night City Brawl Season 1", "015", "Foil"), acqs)
            self.assertEqual(acqs[("Night City Brawl Season 1", "015", "Foil")]["qty"], 1)
            self.assertEqual(acqs[("Night City Brawl Season 1", "015", "Foil")]["date"], "2026-11-12")
            self.assertAlmostEqual(acqs[("Night City Brawl Season 1", "015", "Foil")]["cost"], 6.63)
            self.assertIn(("Night City Brawl Season 1", "015", "Foil", "Judge"), acqs)
            self.assertEqual(acqs[("Night City Brawl Season 1", "015", "Foil", "Judge")]["qty"], 1)
            self.assertNotIn(("Night City Brawl Season 1", "011", "Foil"), acqs)

    def test_load_ncb_champ_cards_pairing_fail_closed_and_variant_counts(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            cards_file = tmp_path / "cards.json"
            prices_dir = tmp_path / "prices"
            prices_dir.mkdir(parents=True, exist_ok=True)
            csv_path = tmp_path / "collection.csv"
            csv_path.write_text(
                "name,expansion,printNumber,finish,totalQtyOwned,notes\n"
                'Maman Brigitte - Spirit of Death,Night City Brawl Season 1,015,Foil,2,"2026-11-07: 1 (Brawl Champ); 2026-11-12: 1"\n'
                'Wraith Marauders,Night City Brawl Season 1,011,Foil,1,"2026-11-21: 1 (Brawl Champ)"\n',
                encoding="utf-8",
            )
            catalog = {
                "_groups": {},
                "719694": {
                    "productId": 719694,
                    "name": "Wraith Marauders",
                    "groupName": "Night City Brawl Season 1",
                    "printNumber": "011",
                    "rarity": "NR",
                    "color": "Red",
                    "cardType": "Unit",
                },
                "719698": {
                    "productId": 719698,
                    "name": "Maman Brigitte - Spirit of Death",
                    "groupName": "Night City Brawl Season 1",
                    "printNumber": "015",
                    "rarity": "Nova Rare",
                    "color": "Blue",
                    "cardType": "Program",
                },
                "733502": {
                    "productId": 733502,
                    "name": "Wraith Marauders (Brawl Champ)",
                    "groupName": "Night City Brawl Season 1",
                    "printNumber": None,
                    "rarity": None,
                    "color": None,
                    "cardType": None,
                },
                "733506": {
                    "productId": 733506,
                    "name": "Maman Brigitte - Spirit of Death (Brawl Champ)",
                    "groupName": "Night City Brawl Season 1",
                    "printNumber": None,
                    "rarity": None,
                    "color": None,
                    "cardType": None,
                },
            }
            cards_file.write_text(json.dumps(catalog), encoding="utf-8")
            (prices_dir / "2026-11-21.json").write_text(
                json.dumps({
                    "date": "2026-11-21",
                    "prices": {
                        "719694": {"Foil": {"marketPrice": 12.0}},
                        "719698": {"Foil": {"marketPrice": 6.63}},
                        "733502": {"Foil": {"marketPrice": 80.0, "midPrice": 85.0}},
                        "733506": {"Foil": {"marketPrice": None, "midPrice": 89.99, "lowPrice": 89.0}},
                    },
                }),
                encoding="utf-8",
            )

            reg_cards = load_ncb_cards(cards_path=cards_file, prices_dir=prices_dir, collection_path=str(csv_path))
            champ_cards = load_ncb_champ_cards(cards_path=cards_file, prices_dir=prices_dir, collection_path=str(csv_path))

            self.assertEqual([(c.print_number, c.owned, c.price) for c in reg_cards], [("011", 0, 12.0), ("015", 1, 6.63)])
            self.assertEqual(
                [(c.print_number, c.product_id, c.owned, c.price, c.color, c.card_type, c.variant) for c in champ_cards],
                [
                    ("011", 733502, 1, 80.0, "Red", "Unit", "Brawl Champ"),
                    ("015", 733506, 1, None, "Blue", "Program", "Brawl Champ"),
                ],
            )

            # Orphaned Brawl Champ entry without base Nova Rare fails closed.
            catalog["733999"] = {
                "productId": 733999,
                "name": "Unknown Promo (Brawl Champ)",
                "groupName": "Night City Brawl Season 1",
                "printNumber": None,
            }
            cards_file.write_text(json.dumps(catalog), encoding="utf-8")
            with self.assertRaises(ValueError) as ctx:
                load_ncb_champ_cards(cards_path=cards_file, prices_dir=prices_dir)
            self.assertIn("Unmatched Brawl Champ entry", str(ctx.exception))

    def test_brawl_champ_acquisitions_clamping_and_midprice_baseline_gating(self):
        from tracker.valuation import init_database

        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            csv_path = tmp_path / "collection.csv"
            csv_path.write_text(
                "name,expansion,printNumber,finish,totalQtyOwned,notes\n"
                'Maman Brigitte - Spirit of Death,Night City Brawl Season 1,015,Foil,2,"2026-11-07: 1 (Brawl Champ); 2026-11-12: 1"\n'
                'Wraith Marauders,Night City Brawl Season 1,011,Foil,1,"2026-11-17: 1 (Brawl Champ)"\n',
                encoding="utf-8",
            )
            db_path = tmp_path / "history.db"
            conn = init_database(str(db_path))
            conn.executemany(
                "INSERT INTO card_metadata (card_key, product_id, name, print_number, expansion, finish, rarity, color, first_seen_date, baseline_market_price, item_type, variant) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                [
                    ("Night City Brawl Season 1::015::Brawl Champ::Foil::2026-11-07", 733506, "Maman Brigitte - Spirit of Death (Brawl Champ)", "015", "Night City Brawl Season 1", "Foil", "Nova", "Blue", "2026-11-07", 89.99, "Card", "Brawl Champ"),
                    ("Night City Brawl Season 1::011::Brawl Champ::Foil::2026-11-17", 733502, "Wraith Marauders (Brawl Champ)", "011", "Night City Brawl Season 1", "Foil", "Nova", "Red", "2026-11-17", 45.75, "Card", "Brawl Champ"),
                    ("Night City Brawl Season 1::015::Foil::2026-11-12", 719698, "Maman Brigitte - Spirit of Death", "015", "Night City Brawl Season 1", "Foil", "Nova", "Blue", "2026-11-12", 23.24, "Card", None),
                ],
            )
            conn.commit()
            conn.close()

            acqs = load_collection_acquisitions(
                str(csv_path),
                str(db_path),
                earliest_beta_date="2026-09-13",
                earliest_retail_date="2026-10-30",
                earliest_ncb_date="2026-11-06",
            )
            champ_015 = acqs[("Night City Brawl Season 1", "015", "Foil", "Brawl Champ")]
            self.assertEqual(champ_015["date"], "2026-11-17")
            self.assertEqual(champ_015["rawDate"], "2026-11-07")
            champ_011 = acqs[("Night City Brawl Season 1", "011", "Foil", "Brawl Champ")]
            self.assertEqual(champ_011["date"], "2026-11-17")

            # Unpriced #015 champ must ignore SQLite midPrice baseline ($89.99) -> acqCost 0.0 (renders N/A).
            # Delayed first sale on #011 champ (2026-11-19 $75.00 after 2026-11-17 midPrice-only DB row $45.75) uses $75.00.
            champ_cards = [
                PromoSetCard("011", "Wraith Marauders (Brawl Champ)", "Nova Rare", "Foil", 733502, 75.0, 1, color="Red", card_type="Unit", variant="Brawl Champ"),
                PromoSetCard("015", "Maman Brigitte - Spirit of Death (Brawl Champ)", "Nova Rare", "Foil", 733506, None, 1, color="Blue", card_type="Program", variant="Brawl Champ"),
            ]
            price_by_date = {
                "2026-11-17": {
                    "733502": {"Foil": {"marketPrice": None, "midPrice": 45.75}},
                    "733506": {"Foil": {"marketPrice": None, "midPrice": 89.99}},
                },
                "2026-11-19": {
                    "733502": {"Foil": {"marketPrice": 75.0, "midPrice": 75.0}},
                    "733506": {"Foil": {"marketPrice": None, "midPrice": 89.99}},
                },
            }
            trajs = build_ncb_trajectories(champ_cards, ["2026-11-17", "2026-11-19"], price_by_date, acqs)
            self.assertEqual(trajs[0]["rarity"], "NRC")
            self.assertEqual(trajs[0]["acqCost"], 75.0)
            self.assertEqual(trajs[0]["acqDate"], "2026-11-19")
            self.assertFalse(trajs[1]["hasPrice"])
            self.assertEqual(trajs[1]["acqCost"], 0.0)

            # Same-date or post-first-sale SQLite override remains honored when marketPrice exists by lot date.
            t_override = _build_card_trajectory(
                pid=733502,
                name="Wraith Marauders (Brawl Champ)",
                display_pnum="011",
                clean_pnum="011",
                rarity_code="NRC",
                color="Red",
                card_type="Unit",
                valid_finish="Foil",
                owned_qty=1,
                expansion_name="Night City Brawl Season 1",
                dates=["2026-11-17", "2026-11-19"],
                price_by_date={
                    "2026-11-17": {"733502": {"Foil": {"marketPrice": 60.0}}},
                    "2026-11-19": {"733502": {"Foil": {"marketPrice": 75.0}}},
                },
                acquisitions=acqs,
                variant="Brawl Champ",
            )
            self.assertAlmostEqual(t_override["acqCost"], 45.75)

    def test_html_dashboard_renders_brawl_champ_section_variant_filter_and_isolated_ownership(self):
        from tracker.valuation import init_database

        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            p_dir = tmp_path / "prices"
            p_dir.mkdir(parents=True, exist_ok=True)
            (p_dir / "2026-11-12.json").write_text(
                json.dumps({
                    "date": "2026-11-12",
                    "prices": {
                        "101": {"Foil": {"marketPrice": 50.0}},
                        "102": {"Foil": {"marketPrice": 30.0}},
                        "719694": {"Foil": {"marketPrice": 12.0}},
                        "719698": {"Foil": {"marketPrice": 23.24}},
                    },
                }),
                encoding="utf-8",
            )
            (p_dir / "2026-11-17.json").write_text(
                json.dumps({
                    "date": "2026-11-17",
                    "prices": {
                        "101": {"Foil": {"marketPrice": 50.0}},
                        "102": {"Foil": {"marketPrice": 30.0}},
                        "719694": {"Foil": {"marketPrice": 10.0}},
                        "719698": {"Foil": {"marketPrice": 6.63}},
                        "733502": {"Foil": {"marketPrice": 80.0}},
                        "733506": {"Foil": {"marketPrice": None, "midPrice": 89.99}},
                    },
                }),
                encoding="utf-8",
            )
            (p_dir / "2026-11-18.json").write_text(
                json.dumps({
                    "date": "2026-11-18",
                    "prices": {
                        "101": {"Foil": {"marketPrice": 50.0}},
                        "102": {"Foil": {"marketPrice": 30.0}},
                        "719694": {"Foil": {"marketPrice": 10.0}},
                        "719698": {"Foil": {"marketPrice": 6.63}},
                        "733502": {"Foil": {"marketPrice": 82.0}},
                        "733506": {"Foil": {"marketPrice": None, "midPrice": 89.99}},
                    },
                }),
                encoding="utf-8",
            )
            csv_path = tmp_path / "collection.csv"
            csv_path.write_text(
                "name,expansion,printNumber,finish,totalQtyOwned,notes\n"
                'Maman Brigitte - Spirit of Death,Night City Brawl Season 1,015,Foil,2,"2026-11-07: 1 (Brawl Champ); 2026-11-12: 1"\n'
                'Wraith Marauders,Night City Brawl Season 1,011,Foil,1,"2026-11-17: 1 (Brawl Champ)"\n',
                encoding="utf-8",
            )
            db_path = tmp_path / "history.db"
            conn = init_database(str(db_path))
            conn.execute(
                "INSERT INTO card_metadata (card_key, product_id, name, print_number, expansion, finish, rarity, color, first_seen_date, baseline_market_price, item_type, variant) "
                "VALUES ('Night City Brawl Season 1::015::Brawl Champ::Foil::2026-11-07', 733506, 'Maman Brigitte - Spirit of Death (Brawl Champ)', '015', 'Night City Brawl Season 1', 'Foil', 'Nova', 'Blue', '2026-11-07', 89.99, 'Card', 'Brawl Champ')"
            )
            conn.commit()
            conn.close()

            pairs = [IconicCardPair("141", "Card 1", "Legends", "Foil", 101, 102, 50.0, 30.0, 20.0, 66.7, 0, 0, color="Red", card_type="Legend")]
            reg_cards = [
                PromoSetCard("011", "Wraith Marauders", "Nova Rare", "Foil", 719694, 10.0, 0, color="Red", card_type="Unit"),
                PromoSetCard("015", "Maman Brigitte - Spirit of Death", "Nova Rare", "Foil", 719698, 6.63, 1, color="Blue", card_type="Program"),
            ]
            champ_cards = [
                PromoSetCard("011", "Wraith Marauders (Brawl Champ)", "Nova Rare", "Foil", 733502, 82.0, 1, color="Red", card_type="Unit", variant="Brawl Champ"),
                PromoSetCard("015", "Maman Brigitte - Spirit of Death (Brawl Champ)", "Nova Rare", "Foil", 733506, None, 1, color="Blue", card_type="Program", variant="Brawl Champ"),
            ]
            out_html = tmp_path / "dashboard.html"
            generate_html_dashboard(
                pairs=pairs,
                prices_dir=p_dir,
                collection_path=str(csv_path),
                output_path=str(out_html),
                database_path=str(db_path),
                earliest_beta_date=None,
                earliest_retail_date=None,
                earliest_ncb_date="2026-11-12",
                earliest_ncb_champ_date="2026-11-17",
                ncb_cards=reg_cards,
                ncb_champ_cards=champ_cards,
            )

            html_text = out_html.read_text(encoding="utf-8")
            self.assertIn('id="ms-variant"', html_text)
            self.assertIn('id="section-NR"', html_text)
            self.assertIn('id="section-NRC"', html_text)
            self.assertIn("Nova Rares \u2013 Brawl Champ (2)", html_text)
            self.assertIn("Set Total (1/2)", html_text)
            self.assertIn("const hasNcbChamp = true;", html_text)
            self.assertIn('const renderedNcbCodes = ["NR", "NRC"];', html_text)

            nr_block = html_text.split('id="section-NR"', 1)[1].split('id="section-NRC"', 1)[0]
            nrc_block = html_text.split('id="section-NRC"', 1)[1].split('id="view-comparison"', 1)[0]
            tile_nr_011 = nr_block.split('data-pid="719694"', 1)[1].split('class="card-tile"', 1)[0]
            tile_nr_015 = nr_block.split('data-pid="719698"', 1)[1].split('class="card-tile"', 1)[0]
            tile_nrc_011 = nrc_block.split('data-pid="733502"', 1)[1].split('class="card-tile"', 1)[0]
            tile_nrc_015 = nrc_block.split('data-pid="733506"', 1)[1].split('class="card-tile"', 1)[0]

            self.assertIn('data-rarity="NR"', tile_nr_011)
            self.assertIn('data-owned-qty="0"', tile_nr_011)
            self.assertIn('data-rarity="NR"', tile_nr_015)
            self.assertIn('data-owned-qty="1"', tile_nr_015)

            self.assertIn('data-rarity="NRC"', tile_nrc_011)
            self.assertIn('data-owned-qty="1"', tile_nrc_011)
            self.assertIn("$82.00", tile_nrc_011)
            self.assertIn("<polyline", tile_nrc_011)
            self.assertNotIn("Insufficient historical data", tile_nrc_011)

            self.assertIn('data-rarity="NRC"', tile_nrc_015)
            self.assertIn('data-owned-qty="1"', tile_nrc_015)
            self.assertIn("N/A", tile_nrc_015)
            self.assertNotIn("$89.99", tile_nrc_015)
            self.assertIn("Insufficient historical data", tile_nrc_015)

            # Verify NCB S1 tabular view subtab and isolated table rows/totals
            self.assertIn('id="ncb-view-toggle"', html_text)
            self.assertIn('id="btn-ncb-charts"', html_text)
            self.assertIn('id="btn-ncb-table"', html_text)
            self.assertIn('id="view-ncb-table"', html_text)
            ncb_table_block = html_text.split('id="view-ncb-table"', 1)[1].split('id="chart-tooltip"', 1)[0]
            self.assertNotIn('class="comp-row"', ncb_table_block)
            self.assertIn('class="ncb-comp-row"', ncb_table_block)
            self.assertIn('data-col="mkt_price">Market Price</th>', ncb_table_block)
            self.assertIn('data-col="low_price">Low Price</th>', ncb_table_block)
            self.assertIn('data-col="c7d_dlr">L7D Change ($)</th>', ncb_table_block)
            self.assertIn('data-col="c7d_pct">L7D Change (%)</th>', ncb_table_block)
            self.assertIn('data-col="owned">Owned</th>', ncb_table_block)

            table_nr = ncb_table_block.split('id="table-NR"', 1)[1].split("</table>", 1)[0]
            table_nrc = ncb_table_block.split('id="table-NRC"', 1)[1].split("</table>", 1)[0]

            # NR: #011 ($12.00 -> $10.00 = -$2.00 / -16.7%, owned 0) + #015 ($23.24 -> $6.63 = -$16.61 / -71.5%, owned 1)
            # Total market: $16.63, 7d ago: $35.24, L7D change: -$18.61 (-52.8%), owned: 1
            self.assertIn('href="https://www.tcgplayer.com/product/719694"', table_nr)
            self.assertIn('-$2.00', table_nr)
            self.assertIn('-16.7%', table_nr)
            self.assertIn('id="total-label-NR">Total</td>', table_nr)
            self.assertIn('id="total-mkt-price-NR">$16.63</td>', table_nr)
            self.assertIn('id="total-low-price-NR">N/A</td>', table_nr)
            self.assertIn('id="total-c7d-dlr-NR">-$18.61</td>', table_nr)
            self.assertIn('id="total-c7d-pct-NR">-52.8%</td>', table_nr)
            self.assertIn('id="total-owned-NR">1</td>', table_nr)

            # NRC: #011 ($80.00 -> $82.00 = +$2.00 / +2.5%, owned 1) + #015 (unpriced N/A, owned 1)
            # Total (1/2 priced): market $82.00, 7d ago $80.00, L7D change +$2.00 (+2.5%), owned 2
            self.assertIn('href="https://www.tcgplayer.com/product/733502"', table_nrc)
            self.assertNotIn('href="https://www.tcgplayer.com/product/733506"', table_nrc)
            self.assertIn('id="total-label-NRC">Total (1/2 priced)</td>', table_nrc)
            self.assertIn('id="total-mkt-price-NRC">$82.00</td>', table_nrc)
            self.assertIn('id="total-c7d-dlr-NRC">+$2.00</td>', table_nrc)
            self.assertIn('id="total-c7d-pct-NRC">+2.5%</td>', table_nrc)
            self.assertIn('id="total-owned-NRC">2</td>', table_nrc)

    def test_original_lot_date_gates_sqlite_baseline_and_champ_only_snapshot_header(self):
        from tracker.valuation import init_database

        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            p_dir = tmp_path / "prices"
            p_dir.mkdir(parents=True, exist_ok=True)
            (p_dir / "2026-11-12.json").write_text(
                json.dumps({"date": "2026-11-12", "prices": {"101": {"Foil": {"marketPrice": 50.0}}, "102": {"Foil": {"marketPrice": 30.0}}}}),
                encoding="utf-8",
            )
            (p_dir / "2026-11-19.json").write_text(
                json.dumps({
                    "date": "2026-11-19",
                    "prices": {
                        "101": {"Foil": {"marketPrice": 50.0}},
                        "102": {"Foil": {"marketPrice": 30.0}},
                        "733502": {"Foil": {"marketPrice": 75.0}},
                        "733503": {"Foil": {"marketPrice": 90.0}},
                    },
                }),
                encoding="utf-8",
            )
            csv_path = tmp_path / "collection.csv"
            csv_path.write_text(
                "name,expansion,printNumber,finish,totalQtyOwned,notes\n"
                'Wraith Marauders,Night City Brawl Season 1,011,Foil,1,"2026-11-18: 1 (Brawl Champ)"\n'
                'Same Day Champ,Night City Brawl Season 1,012,Foil,1,"2026-11-19: 1 (Brawl Champ)"\n',
                encoding="utf-8",
            )
            db_path = tmp_path / "history.db"
            conn = init_database(str(db_path))
            conn.executemany(
                "INSERT INTO card_metadata (card_key, product_id, name, print_number, expansion, finish, rarity, color, first_seen_date, baseline_market_price, item_type, variant) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                [
                    ("Night City Brawl Season 1::011::Brawl Champ::Foil::2026-11-18", 733502, "Wraith Marauders (Brawl Champ)", "011", "Night City Brawl Season 1", "Foil", "Nova", "Red", "2026-11-18", 45.75, "Card", "Brawl Champ"),
                    ("Night City Brawl Season 1::012::Brawl Champ::Foil::2026-11-19", 733503, "Same Day Champ (Brawl Champ)", "012", "Night City Brawl Season 1", "Foil", "Nova", "Blue", "2026-11-19", 72.50, "Card", "Brawl Champ"),
                ],
            )
            conn.commit()
            conn.close()

            acqs = load_collection_acquisitions(
                str(csv_path),
                str(db_path),
                earliest_beta_date="2026-09-13",
                earliest_retail_date="2026-10-30",
                earliest_ncb_date="2026-11-06",
                earliest_ncb_champ_date="2026-11-19",
            )
            champ_cards = [
                PromoSetCard("011", "Wraith Marauders (Brawl Champ)", "Nova Rare", "Foil", 733502, 75.0, 1, color="Red", card_type="Unit", variant="Brawl Champ"),
                PromoSetCard("012", "Same Day Champ (Brawl Champ)", "Nova Rare", "Foil", 733503, 90.0, 1, color="Blue", card_type="Unit", variant="Brawl Champ"),
            ]
            price_by_date = {"2026-11-19": {"733502": {"Foil": {"marketPrice": 75.0}}, "733503": {"Foil": {"marketPrice": 90.0}}}}
            trajs = build_ncb_trajectories(champ_cards, ["2026-11-19"], price_by_date, acqs)
            # Pre-cutoff 2026-11-18 lot clamped to 2026-11-19 must NOT inherit 2026-11-18 SQLite ask ($45.75).
            self.assertAlmostEqual(trajs[0]["acqCost"], 75.0)
            # Genuine 2026-11-19 lot still uses eligible same-day SQLite baseline ($72.50).
            self.assertAlmostEqual(trajs[1]["acqCost"], 72.5)

            out_html = tmp_path / "champ_only.html"
            generate_html_dashboard(
                pairs=[IconicCardPair("141", "Card 1", "Legends", "Foil", 101, 102, 50.0, 30.0, 20.0, 66.7, 0, 0, color="Red", card_type="Legend")],
                prices_dir=p_dir,
                collection_path=str(csv_path),
                output_path=str(out_html),
                database_path=str(db_path),
                earliest_beta_date=None,
                earliest_retail_date=None,
                earliest_ncb_date="2026-11-12",
                earliest_ncb_champ_date="2026-11-17",
                ncb_cards=[],
                ncb_champ_cards=champ_cards,
            )
            html_text = out_html.read_text(encoding="utf-8")
            self.assertIn('"ncb": "1 market snapshots (2026-11-19 to 2026-11-19)"', html_text)

    def test_variant_first_finish_validation_avoids_cross_variant_and_duplicate_warnings(self):
        from tracker.iconics import _collect_owned_counts, _collect_variant_owned_counts

        with tempfile.TemporaryDirectory() as tmp:
            csv_path = Path(tmp) / "collection.csv"
            csv_path.write_text(
                "name,expansion,printNumber,finish,totalQtyOwned,notes\n"
                'Stamp Only Card,Night City Brawl Season 1,011,Standard,1,"2026-11-17: 1 (Brawl Champ)"\n'
                'Regular Only Card,Night City Brawl Season 1,015,Foil,1,"2026-11-12: 1"\n'
                'Mismatched Regular,Night City Brawl Season 1,016,Standard,1,"2026-11-12: 1"\n',
                encoding="utf-8",
            )
            vrows = load_validated_collection_rows(str(csv_path))
            stderr_buf = io.StringIO()
            with patch("sys.stderr", stderr_buf):
                reg_counts, _, _ = _collect_owned_counts(
                    str(csv_path),
                    vrows,
                    {("Night City Brawl Season 1", "011"): "Foil", ("Night City Brawl Season 1", "015"): "Foil", ("Night City Brawl Season 1", "016"): "Foil"},
                    {"Night City Brawl Season 1"},
                )
                champ_counts, _, _ = _collect_variant_owned_counts(
                    str(csv_path),
                    vrows,
                    {("Night City Brawl Season 1", "011"): "Standard", ("Night City Brawl Season 1", "015"): "Standard", ("Night City Brawl Season 1", "016"): "Foil"},
                    {"Night City Brawl Season 1"},
                    target_variant="Brawl Champ",
                )
            warn_text = stderr_buf.getvalue()
            self.assertNotIn("#011", warn_text)
            self.assertNotIn("#015", warn_text)
            self.assertEqual(warn_text.count("#016"), 1)
            self.assertEqual(reg_counts.get(("Night City Brawl Season 1", "015", "Foil")), 1)
            self.assertEqual(champ_counts.get(("Night City Brawl Season 1", "011", "Standard", "Brawl Champ")), 1)

    def test_load_ncb_champ_cards_ambiguous_base_and_missing_vs_conflicting_finish(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            cards_file = tmp_path / "cards.json"
            prices_dir = tmp_path / "prices"
            prices_dir.mkdir(parents=True, exist_ok=True)
            csv_path = tmp_path / "collection.csv"
            csv_path.write_text(
                "name,expansion,printNumber,finish,totalQtyOwned,notes\n"
                'Example (a),Night City Brawl Season 1,001,Foil,1,"2026-11-17: 1 (Brawl Champ)"\n',
                encoding="utf-8",
            )
            base_catalog = {
                "_groups": {},
                "101": {"productId": 101, "name": "Example (a)", "groupName": "Night City Brawl Season 1", "printNumber": "001", "rarity": "NR", "color": "Red", "cardType": "Unit"},
                "102": {"productId": 102, "name": "Example (b)", "groupName": "Night City Brawl Season 1", "printNumber": "002", "rarity": "NR", "color": "Blue", "cardType": "Program"},
                "201": {"productId": 201, "name": "Example (a) (Brawl Champ)", "groupName": "Night City Brawl Season 1", "printNumber": None},
            }
            cards_file.write_text(json.dumps(base_catalog), encoding="utf-8")
            # 201 has zero price history -> must inherit Foil from 101 and preserve owned=1, price=None.
            (prices_dir / "2026-11-21.json").write_text(
                json.dumps({"date": "2026-11-21", "prices": {"101": {"Foil": {"marketPrice": 12.0}}, "102": {"Foil": {"marketPrice": 15.0}}}}),
                encoding="utf-8",
            )
            champ_cards = load_ncb_champ_cards(cards_path=cards_file, prices_dir=prices_dir, collection_path=str(csv_path))
            self.assertEqual(len(champ_cards), 1)
            self.assertEqual((champ_cards[0].print_number, champ_cards[0].color, champ_cards[0].valid_finish, champ_cards[0].owned, champ_cards[0].price), ("001", "Red", "Foil", 1, None))

            # Conflicting finishes on the stamped product still raise ValueError.
            (prices_dir / "2026-11-21.json").write_text(
                json.dumps({"date": "2026-11-21", "prices": {"101": {"Foil": {"marketPrice": 12.0}}, "201": {"Foil": {"marketPrice": 50.0}, "Normal": {"marketPrice": 30.0}}}}),
                encoding="utf-8",
            )
            with self.assertRaises(ValueError) as conflict_ctx:
                load_ncb_champ_cards(cards_path=cards_file, prices_dir=prices_dir, collection_path=str(csv_path))
            self.assertIn("Ambiguous multiple finishes", str(conflict_ctx.exception))

            # Ambiguous sanitized base match without exact raw match raises ValueError.
            ambiguous_catalog = dict(base_catalog)
            ambiguous_catalog["201"] = {"productId": 201, "name": "Example (Brawl Champ)", "groupName": "Night City Brawl Season 1", "printNumber": None}
            cards_file.write_text(json.dumps(ambiguous_catalog), encoding="utf-8")
            (prices_dir / "2026-11-21.json").write_text(
                json.dumps({"date": "2026-11-21", "prices": {"101": {"Foil": {"marketPrice": 12.0}}}}),
                encoding="utf-8",
            )
            with self.assertRaises(ValueError) as ambig_ctx:
                load_ncb_champ_cards(cards_path=cards_file, prices_dir=prices_dir)
            self.assertIn("Ambiguous Brawl Champ base match", str(ambig_ctx.exception))

    def test_ncb_table_view_partial_and_full_low_price_totals(self):
        from tracker.iconics_html import _render_ncb_table_view

        trajs_partial_low = [
            {
                "productId": "719694",
                "name": "Wraith Marauders",
                "printNumber": "011",
                "rarity": "NR",
                "color": "Red",
                "cardType": "Unit",
                "currentPrice": 10.0,
                "currentLowPrice": 8.5,
                "hasPrice": True,
                "ownedQty": 2,
                "change7d": 2.0,
                "change7dPct": 25.0,
            },
            {
                "productId": "719698",
                "name": "Maman Brigitte",
                "printNumber": "015",
                "rarity": "NR",
                "color": "Blue",
                "cardType": "Program",
                "currentPrice": 20.0,
                "currentLowPrice": None,
                "hasPrice": True,
                "ownedQty": 1,
                "change7d": -2.0,
                "change7dPct": -9.1,
            },
            {
                "productId": "719699",
                "name": "Unpriced Card",
                "printNumber": "016",
                "rarity": "NR",
                "color": "Green",
                "cardType": "Gear",
                "currentPrice": 0.0,
                "currentLowPrice": None,
                "hasPrice": False,
                "ownedQty": 0,
                "change7d": 0.0,
                "change7dPct": 0.0,
            },
        ]
        html_partial = _render_ncb_table_view(trajs_partial_low)
        self.assertIn('id="total-label-NR">Total (2/3 priced)</td>', html_partial)
        self.assertIn('id="total-mkt-price-NR">$30.00</td>', html_partial)
        self.assertIn('id="total-low-price-NR">$8.50 (1/3)</td>', html_partial)
        self.assertIn('id="total-c7d-dlr-NR">$0.00</td>', html_partial)
        self.assertIn('id="total-c7d-pct-NR">0.0%</td>', html_partial)
        self.assertIn('id="total-owned-NR">3</td>', html_partial)

        trajs_full_low = [dict(trajs_partial_low[0]), dict(trajs_partial_low[1], currentLowPrice=15.0)]
        html_full = _render_ncb_table_view(trajs_full_low)
        self.assertIn('id="total-label-NR">Total</td>', html_full)
        self.assertIn('id="total-low-price-NR">$23.50</td>', html_full)

    def test_table_header_sort_preserved_on_filter_and_cleared_on_sort_select(self):
        from tracker.iconics_html import _DASHBOARD_JS_BODY

        self.assertIn("const activeTh = table.querySelector('th.sortable.sort-asc, th.sortable.sort-desc');", _DASHBOARD_JS_BODY)
        self.assertIn("if (activeCol) {", _DASHBOARD_JS_BODY)
        self.assertIn("return compareTableRowsByCol(a, b, activeCol, activeDir);", _DASHBOARD_JS_BODY)
        self.assertIn("clearTableHeaderSorts(sortClearCodes);", _DASHBOARD_JS_BODY)

        node_bin = self._require_node()
        parse_num_js = "    function parseNum(" + _DASHBOARD_JS_BODY.split("    function parseNum(", 1)[1].split("    function fmtCurrency(", 1)[0]
        compare_col_js = "    function compareTableRowsByCol(" + _DASHBOARD_JS_BODY.split("    function compareTableRowsByCol(", 1)[1].split("    function initFilters(", 1)[0]
        helper_js = json.dumps(parse_num_js + "\n" + compare_col_js)
        driver = f"""
const vm = require('vm');
const context = {{}};
vm.createContext(context);
vm.runInContext({helper_js}, context);
const rows = [
  {{ dataset: {{ num: '015', name: 'maman', type: 'Program', mktPrice: '20.0', lowPrice: '', c7dDlr: '-2.0', c7dPct: '-9.1', owned: '1' }} }},
  {{ dataset: {{ num: '002', name: 'kiroshi', type: 'Gear', mktPrice: '15.0', lowPrice: '12.0', c7dDlr: '3.0', c7dPct: '25.0', owned: '0' }} }},
  {{ dataset: {{ num: '011', name: 'wraith', type: 'Unit', mktPrice: '10.0', lowPrice: '8.5', c7dDlr: '2.0', c7dPct: '25.0', owned: '1' }} }},
];
const byLowAsc = [...rows].sort((a, b) => context.compareTableRowsByCol(a, b, 'low_price', 1)).map(r => r.dataset.num);
const byPctDescTieNum = [...rows].sort((a, b) => context.compareTableRowsByCol(a, b, 'c7d_pct', -1)).map(r => r.dataset.num);
process.stdout.write(JSON.stringify({{ byLowAsc, byPctDescTieNum }}));
"""
        proc = subprocess.run([node_bin], input=driver, capture_output=True, text=True, encoding="utf-8")
        self.assertEqual(proc.returncode, 0, msg=proc.stderr)
        res = json.loads(proc.stdout)
        self.assertEqual(res["byLowAsc"], ["011", "002", "015"])
        self.assertEqual(res["byPctDescTieNum"], ["002", "011", "015"])

    def test_header_hydration_precedes_card_sections_and_guards_preload_transitions(self):
        catalog = {
            "_groups": self._base_wnc_iconic_catalog_entries(),
            "101": {
                "productId": 101,
                "name": "Adam Smasher",
                "groupName": "Welcome to Night City - Beta",
                "printNumber": "B141",
                "rarity": "IL",
                "color": "Red",
                "cardType": "Legend",
            },
            "102": {
                "productId": 102,
                "name": "Adam Smasher",
                "groupName": "Welcome to Night City - Retail",
                "printNumber": "141",
                "rarity": "IL",
                "color": "Red",
                "cardType": "Legend",
            },
            "301": {
                "productId": 301,
                "name": "Chrome",
                "groupName": "Night City Brawl Season 1",
                "printNumber": "001",
                "rarity": "NR",
                "color": "Blue",
                "cardType": "Program",
            },
        }
        self.cards_file.write_text(json.dumps(catalog), encoding="utf-8")
        (self.prices_dir / "2026-11-10.json").write_text(
            json.dumps({
                "date": "2026-11-10",
                "prices": {
                    "101": {"Foil": {"marketPrice": 120.0}},
                    "102": {"Foil": {"marketPrice": 80.0}},
                    "301": {"Foil": {"marketPrice": 25.0}},
                },
            }),
            encoding="utf-8",
        )
        self.collection_csv.write_text(
            "productId,name,expansion,printNumber,finish,totalQtyOwned,notes\n"
            "101,Adam Smasher,Welcome to Night City - Beta,B141,Foil,1,2026-11-10: 1\n",
            encoding="utf-8",
        )
        out_html = self.test_dir / "preload_order_check.html"
        with patch("tracker.iconics.REPO_ROOT", self.test_dir):
            rc, _ = run_iconics_comparison(
                output_path=str(out_html),
                collection_path=str(self.collection_csv),
                cards_path=self.cards_file,
                prices_dir=self.prices_dir,
            )
        self.assertEqual(rc, 0)
        rendered = out_html.read_text(encoding="utf-8")

        head_end = rendered.index("</head>")
        header_end = rendered.index("</header>")
        first_section = rendered.index('id="section-IL"')
        hydrate_call = rendered.index("hydrateHeaderControls();")
        init_call = rendered.index("initFilters();")

        self.assertLess(rendered.index("const setViewMeta ="), head_end)
        self.assertLess(rendered.index("const snapshotTemplates ="), head_end)
        self.assertIn("html.preload-hydrating *", rendered[:head_end])
        self.assertIn("html.preload-header-pending .sticky-nav", rendered[:head_end])
        self.assertIn("html.preload-count-pending #count-display", rendered[:head_end])
        self.assertIn("html.preload-anchor-lifetime #btn-anchor-lifetime", rendered[:head_end])
        self.assertGreater(hydrate_call, header_end)
        self.assertLess(hydrate_call, first_section)
        self.assertGreater(init_call, first_section)

    def test_header_hydration_js_hydrates_title_basis_and_filters_under_node(self):
        from tracker.iconics_html import _HEADER_HYDRATION_JS, _SET_STATE_JS

        node_bin = self._require_node()
        state_js = json.dumps(_SET_STATE_JS)
        header_js = json.dumps(_HEADER_HYDRATION_JS)
        driver = f"""
const vm = require('vm');

function makeClassList(initial) {{
  const set = new Set(initial || []);
  return {{
    add: (...cls) => cls.forEach(c => set.add(c)),
    remove: (...cls) => cls.forEach(c => set.delete(c)),
    toggle: (c, force) => {{
      const next = force === undefined ? !set.has(c) : Boolean(force);
      if (next) set.add(c); else set.delete(c);
      return next;
    }},
    contains: (c) => set.has(c),
    toArray: () => Array.from(set).sort()
  }};
}}

function makeEl(id, extra) {{
  return Object.assign({{
    id,
    textContent: '',
    value: '',
    placeholder: '',
    style: {{}},
    classList: makeClassList([]),
    previousElementSibling: null,
    nextElementSibling: null,
    offsetHeight: 120,
    getBoundingClientRect: () => ({{ top: 10 }}),
    querySelector: () => null,
    querySelectorAll: () => []
  }}, extra || {{}});
}}

function runScenario(savedState) {{
  const rootClasses = makeClassList(['preload-hydrating', 'preload-header-pending', 'preload-count-pending']);
  const cssVars = {{}};
  const sortNumOpt = makeEl('opt-num-asc');
  const checkboxes = {{
    color: [{{ value: 'Red', checked: false }}, {{ value: 'Blue', checked: false }}],
    type: [{{ value: 'Unit', checked: false }}],
    rarity: [{{ value: 'IL', checked: false }}],
    variant: [{{ value: 'NR', checked: false }}, {{ value: 'NRC', checked: false }}],
    ownership: [{{ value: 'owned', checked: false }}],
  }};
  const elements = {{
    'dashboard-title': makeEl('dashboard-title'),
    'btn-set-wnc': makeEl('btn-set-wnc', {{ classList: makeClassList(['toggle-btn', 'active']) }}),
    'btn-set-ncb': makeEl('btn-set-ncb', {{ classList: makeClassList(['toggle-btn']) }}),
    'btn-beta': makeEl('btn-beta', {{ classList: makeClassList(['toggle-btn', 'active']) }}),
    'btn-retail': makeEl('btn-retail', {{ classList: makeClassList(['toggle-btn']) }}),
    'btn-comparison': makeEl('btn-comparison', {{ classList: makeClassList(['toggle-btn']) }}),
    'btn-ncb-charts': makeEl('btn-ncb-charts', {{ classList: makeClassList(['toggle-btn', 'active']) }}),
    'btn-ncb-table': makeEl('btn-ncb-table', {{ classList: makeClassList(['toggle-btn']) }}),
    'btn-anchor-lifetime': makeEl('btn-anchor-lifetime', {{ classList: makeClassList(['toggle-btn']) }}),
    'btn-anchor-acq': makeEl('btn-anchor-acq', {{ classList: makeClassList(['toggle-btn', 'active']) }}),
    'btn-anchor-l7d': makeEl('btn-anchor-l7d', {{ classList: makeClassList(['toggle-btn']) }}),
    'cluster-view': makeEl('cluster-view'),
    'divider-view': makeEl('divider-view'),
    'edition-toggle': makeEl('edition-toggle'),
    'ncb-view-toggle': makeEl('ncb-view-toggle'),
    'ms-rarity': makeEl('ms-rarity'),
    'ms-variant': makeEl('ms-variant'),
    'type-item-legend': makeEl('type-item-legend'),
    'cluster-basis': makeEl('cluster-basis'),
    'cluster-low': makeEl('cluster-low'),
    'divider-low': makeEl('divider-low'),
    'low-price-select': makeEl('low-price-select'),
    'sort-select': makeEl('sort-select', {{ querySelector: (sel) => sel === 'option[value="num-asc"]' ? sortNumOpt : null }}),
    'search-input': makeEl('search-input'),
    'meta-snapshots': makeEl('meta-snapshots'),
    'chart-legend': makeEl('chart-legend'),
    'legend-low-price': (() => {{
      const swatch = makeEl('swatch');
      swatch.className = 'legend-dot legend-low-swatch';
      swatch.setAttribute = () => {{}};
      swatch.removeAttribute = () => {{}};
      const label = makeEl('label');
      label.textContent = 'Current TCG Low (excl. shipping)';
      return makeEl('legend-low-price', {{
        querySelector: (sel) => sel === '.legend-low-swatch' ? swatch : (sel === '.legend-low-label' ? label : null)
      }});
    }})(),
    'btn-reset-filters': makeEl('btn-reset-filters'),
    'count-display': makeEl('count-display'),
    'badge-color': makeEl('badge-color'),
    'badge-type': makeEl('badge-type'),
    'badge-rarity': makeEl('badge-rarity'),
    'badge-variant': makeEl('badge-variant'),
    'badge-ownership': makeEl('badge-ownership'),
  }};
  Object.keys(checkboxes).forEach(cat => {{
    elements[`menu-${{cat}}`] = makeEl(`menu-${{cat}}`, {{
      querySelectorAll: (sel) => {{
        if (sel === 'input[type="checkbox"]:checked') return checkboxes[cat].filter(b => b.checked);
        if (sel === 'input[type="checkbox"]') return checkboxes[cat];
        return [];
      }}
    }});
  }});
  const navEl = makeEl('sticky-nav', {{ offsetHeight: 142 }});
  const context = {{
    hasNcb: true,
    setViewMeta: {{
      totalCardCount: 37,
      wncRetailCardCount: 37,
      ncbCardCount: 18,
      ncbChampCardCount: 2,
      hasNcbChamp: true,
      wncBetaRangeLabel: 'B001 \u2192 B171',
      wncRetailRangeLabel: '001 \u2192 171',
      ncbRangeLabel: '001 \u2192 020'
    }},
    snapshotTemplates: {{
      beta: '71 market snapshots (beta)',
      retail: '24 market snapshots (retail)',
      ncb: '17 market snapshots (ncb)'
    }},
    document: {{
      title: 'Welcome to Night City',
      documentElement: {{
        classList: rootClasses,
        style: {{ setProperty: (k, v) => {{ cssVars[k] = v; }} }}
      }},
      getElementById: (id) => elements[id] || null,
      querySelector: (sel) => sel === '.sticky-nav' ? navEl : null,
      querySelectorAll: () => []
    }}
  }};
  vm.createContext(context);
  vm.runInContext({state_js}, context);
  context.initialFilterState = context.normalizeSavedFilterState(savedState, true);
  vm.runInContext({header_js} + "\\nhydrateHeaderControls();", context);
  return {{
    docTitle: context.document.title,
    h1: elements['dashboard-title'].textContent,
    metaText: elements['meta-snapshots'].textContent,
    metaDisplay: elements['meta-snapshots'].style.display,
    searchVal: elements['search-input'].value,
    searchPlaceholder: elements['search-input'].placeholder,
    sortVal: elements['sort-select'].value,
    sortNumLabel: sortNumOpt.textContent,
    countText: elements['count-display'].textContent,
    colorBadge: elements['badge-color'].textContent,
    colorBadgeDisplay: elements['badge-color'].style.display,
    variantBadge: elements['badge-variant'].textContent,
    resetActive: elements['btn-reset-filters'].classList.contains('is-active'),
    ncbActive: elements['btn-set-ncb'].classList.contains('active'),
    wncActive: elements['btn-set-wnc'].classList.contains('active'),
    ncbTableActive: elements['btn-ncb-table'].classList.contains('active'),
    retailActive: elements['btn-retail'].classList.contains('active'),
    anchorL7dActive: elements['btn-anchor-l7d'].classList.contains('active'),
    anchorLifetimeActive: elements['btn-anchor-lifetime'].classList.contains('active'),
    anchorAcqActive: elements['btn-anchor-acq'].classList.contains('active'),
    lowSelectVal: elements['low-price-select'].value,
    clusterLowDisplay: elements['cluster-low'].style.display,
    dividerLowDisplay: elements['divider-low'].style.display,
    legendLowDisplay: elements['legend-low-price'].style.display,
    legendLowLabel: elements['legend-low-price'].querySelector('.legend-low-label').textContent,
    legendLowSwatchClass: elements['legend-low-price'].querySelector('.legend-low-swatch').className,
    rootClasses: rootClasses.toArray(),
    stickyNavVar: cssVars['--sticky-nav-height']
  }};
}}

const ncbFiltered = runScenario({{
  set: 'ncb',
  edition: 'beta',
  ncbView: 'table',
  anchor: 'l7d',
  lowMode: 'hide',
  filtersBySet: {{
    wnc: {{ q: '', o: [], r: [], c: [], t: [], s: 'num', b: 'all', statsOpen: {{}} }},
    ncb: {{ q: 'Chrome', o: [], r: ['NRC'], c: ['Blue'], t: [], s: 'price-desc', b: 'all', statsOpen: {{}} }}
  }}
}});

const wncRetailUnfiltered = runScenario({{
  set: 'wnc',
  edition: 'retail',
  ncbView: 'charts',
  anchor: 'lifetime',
  lowMode: 'all',
  filtersBySet: {{
    wnc: {{ q: '', o: [], r: [], c: [], t: [], s: 'num', b: 'all', statsOpen: {{}} }},
    ncb: {{ q: '', o: [], r: [], c: [], t: [], s: 'num', b: 'all', statsOpen: {{}} }}
  }}
}});

const wncComparison = runScenario({{
  set: 'wnc',
  edition: 'comparison',
  ncbView: 'charts',
  anchor: 'acq',
  lowMode: 'current',
  filtersBySet: {{
    wnc: {{ q: '', o: [], r: [], c: [], t: [], s: 'num', b: 'all', statsOpen: {{}} }},
    ncb: {{ q: '', o: [], r: [], c: [], t: [], s: 'num', b: 'all', statsOpen: {{}} }}
  }}
}});

process.stdout.write(JSON.stringify({{ ncbFiltered, wncRetailUnfiltered, wncComparison }}));
"""
        proc = subprocess.run([node_bin], input=driver, capture_output=True, text=True, encoding="utf-8")
        self.assertEqual(proc.returncode, 0, msg=proc.stderr)
        res = json.loads(proc.stdout)

        ncb = res["ncbFiltered"]
        self.assertEqual(ncb["h1"], "Night City Brawl Season 1 \u2013 Nova Rare Price Trajectories")
        self.assertEqual(ncb["docTitle"], ncb["h1"])
        self.assertEqual(ncb["metaDisplay"], "none")
        self.assertEqual(ncb["searchVal"], "Chrome")
        self.assertIn("001, Chrome", ncb["searchPlaceholder"])
        self.assertEqual(ncb["sortVal"], "price-desc")
        self.assertEqual(ncb["sortNumLabel"], "Print # (001 \u2192 020)")
        self.assertEqual(str(ncb["colorBadge"]), "1")
        self.assertEqual(ncb["colorBadgeDisplay"], "inline-flex")
        self.assertEqual(str(ncb["variantBadge"]), "1")
        self.assertTrue(ncb["resetActive"])
        self.assertTrue(ncb["ncbActive"])
        self.assertFalse(ncb["wncActive"])
        self.assertTrue(ncb["ncbTableActive"])
        self.assertTrue(ncb["anchorL7dActive"])
        self.assertFalse(ncb["anchorAcqActive"])
        self.assertNotIn("preload-header-pending", ncb["rootClasses"])
        self.assertIn("preload-count-pending", ncb["rootClasses"])
        self.assertEqual(ncb["stickyNavVar"], "142px")

        retail = res["wncRetailUnfiltered"]
        self.assertEqual(retail["h1"], "Welcome to Night City \u2013 Iconic & Promo Price Trajectories")
        self.assertEqual(retail["metaText"], "24 market snapshots (retail)")
        self.assertEqual(retail["metaDisplay"], "block")
        self.assertEqual(retail["sortNumLabel"], "Print # (001 \u2192 171)")
        self.assertEqual(retail["countText"], "Showing 37 of 37 cards")
        self.assertTrue(retail["retailActive"])
        self.assertTrue(retail["anchorLifetimeActive"])
        self.assertFalse(retail["anchorAcqActive"])
        self.assertFalse(retail["resetActive"])
        self.assertNotIn("preload-header-pending", retail["rootClasses"])
        self.assertNotIn("preload-count-pending", retail["rootClasses"])
        self.assertEqual(ncb["lowSelectVal"], "hide")
        self.assertEqual(ncb["clusterLowDisplay"], "none")
        self.assertEqual(ncb["dividerLowDisplay"], "none")
        self.assertEqual(ncb["legendLowDisplay"], "none")

        self.assertEqual(retail["lowSelectVal"], "all")
        self.assertEqual(retail["clusterLowDisplay"], "inline-flex")
        self.assertEqual(retail["dividerLowDisplay"], "block")
        self.assertEqual(retail["legendLowDisplay"], "")
        self.assertEqual(retail["legendLowLabel"], "Historical TCG Low (excl. shipping)")
        self.assertIn("legend-dashed-line", retail["legendLowSwatchClass"])

        comp = res["wncComparison"]
        self.assertEqual(comp["lowSelectVal"], "current")
        self.assertEqual(comp["clusterLowDisplay"], "none")
        self.assertEqual(comp["dividerLowDisplay"], "none")
        self.assertEqual(comp["legendLowLabel"], "Current TCG Low (excl. shipping)")

    def test_generate_html_dashboard_emits_low_mode_controls_and_series_payload(self):
        p_dir = self.test_dir / "low_mode_prices"
        p_dir.mkdir(parents=True, exist_ok=True)
        for day, b_mkt, b_low, r_mkt, r_low, n_mkt, n_low, nc_mkt, nc_low in [
            ("2026-11-25", 100.0, 95.0, 50.0, 40.0, 20.0, 18.0, 80.0, 75.0),
            ("2026-11-26", 105.0, 150.0, 48.0, 35.0, 22.0, None, 85.0, 82.0),
            ("2026-11-27", 110.0, 115.0, 45.0, 30.0, 25.0, 21.0, 90.0, 88.0),
        ]:
            (p_dir / f"{day}.json").write_text(
                json.dumps({
                    "date": day,
                    "prices": {
                        "101": {"Foil": {"marketPrice": b_mkt, "lowPrice": b_low}},
                        "102": {"Foil": {"marketPrice": r_mkt, "lowPrice": r_low}},
                        "201": {"Foil": {"marketPrice": n_mkt, "lowPrice": n_low}},
                        "202": {"Foil": {"marketPrice": nc_mkt, "lowPrice": nc_low}},
                    },
                }),
                encoding="utf-8",
            )
        p1 = IconicCardPair("141", "Smasher", "Legends", "Foil", 101, 102, 110.0, 45.0, 65.0, 144.4, 0, 0, color="Red", card_type="Legend")
        ncb_cards = [PromoSetCard("001", "Chrome", "Nova Rare", "Foil", 201, 25.0, 0, color="Blue", card_type="Program")]
        ncb_champ = [PromoSetCard("001", "Champ", "Nova Rare", "Foil", 202, 90.0, 0, color="Blue", card_type="Program", variant="Brawl Champ")]

        out_html = self.test_dir / "low_mode_dash.html"
        generate_html_dashboard(
            pairs=[p1],
            prices_dir=p_dir,
            collection_path=None,
            output_path=str(out_html),
            database_path=None,
            earliest_beta_date="2026-11-25",
            earliest_retail_date="2026-11-25",
            ncb_cards=ncb_cards,
            ncb_champ_cards=ncb_champ,
            earliest_ncb_date="2026-11-25",
        )
        content = out_html.read_text(encoding="utf-8")
        self.assertIn('id="low-price-select"', content)
        self.assertIn('id="cluster-low"', content)
        self.assertIn('id="divider-low"', content)
        self.assertIn('id="legend-low-price"', content)
        self.assertLess(content.index("html.preload-ncb #cluster-low"), content.index("html.preload-ncb-table #section-NR"))

        import re
        m = re.search(r"const chartLowSeriesById = (\{.*?\});", content)
        self.assertIsNotNone(m)
        payload = json.loads(m.group(1))
        self.assertEqual(payload["b_101"], [95.0, 150.0, 115.0])
        self.assertEqual(payload["r_102"], [40.0, 35.0, 30.0])
        self.assertEqual(payload["n_201"], [18.0, None, 21.0])
        self.assertEqual(payload["nc_202"], [75.0, 82.0, 88.0])

    def test_js_compute_low_mode_chart_geometry_parity_and_modes(self):
        import re as _re
        from tracker.iconics_html import _CHART_GEOMETRY_JS

        node_bin = self._require_node()
        points = [("2026-11-06", 20.0), ("2026-11-09", 34.0), ("2026-11-15", 34.0)]
        py_svg = generate_svg_chart(points, card_id="n_719700", low_price=15.13)
        py_coords_match = _re.search(r'class="chart-line" points="([^"]+)"', py_svg)
        self.assertIsNotNone(py_coords_match)
        py_coords = [
            tuple(float(v) for v in pt.split(","))
            for pt in py_coords_match.group(1).split(" ")
        ]
        py_low_y = float(_re.search(r'cy="([^"]+)"[^>]*class="low-price-dot"', py_svg).group(1))
        py_last_hit_r = float(_re.findall(r'r="([^"]+)" class="chart-hit-point"', py_svg)[-1])
        py_low_hit_r = float(_re.search(r'r="([^"]+)" class="chart-hit-point low-hit-point"', py_svg).group(1))

        driver = f"""
const vm = require('vm');
const context = {{}};
vm.createContext(context);
vm.runInContext({json.dumps(_CHART_GEOMETRY_JS)}, context);

const currentGeom = context.computeLowModeChartGeometry([20.0, 34.0, 34.0], [18.0, 50.0, 15.13], -1, 'current');
const allGeom = context.computeLowModeChartGeometry([20.0, 34.0, 34.0], [18.0, null, 50.0], -1, 'all');
const allContiguous = context.computeLowModeChartGeometry([20.0, 34.0, 34.0, 36.0], [18.0, 22.0, null, 50.0], -1, 'all');
const hideGeom = context.computeLowModeChartGeometry([20.0, 34.0, 34.0], [18.0, 50.0, 15.13], -1, 'hide');
const overlapCurrent = context.computeLowModeChartGeometry([20.0, 34.0, 34.0], [18.0, 50.0, 34.0], 2, 'current');

process.stdout.write(JSON.stringify({{ currentGeom, allGeom, allContiguous, hideGeom, overlapCurrent }}));
"""
        proc = subprocess.run([node_bin], input=driver, capture_output=True, text=True, encoding="utf-8")
        self.assertEqual(proc.returncode, 0, msg=proc.stderr)
        res = json.loads(proc.stdout)

        curr = res["currentGeom"]
        self.assertEqual(curr["yMax"], 34)
        for (px, py), js_pt in zip(py_coords, curr["marketCoords"]):
            self.assertAlmostEqual(js_pt["x"], px, delta=0.1)
            self.assertAlmostEqual(js_pt["y"], py, delta=0.1)
        self.assertAlmostEqual(curr["lowY"], py_low_y, delta=0.1)
        self.assertAlmostEqual(curr["lastHitR"], py_last_hit_r, delta=0.1)
        self.assertAlmostEqual(curr["lowHitR"], py_low_hit_r, delta=0.1)
        self.assertTrue(curr["showLowDot"])
        self.assertTrue(curr["showConnector"])

        all_g = res["allContiguous"]
        self.assertEqual(all_g["yMax"], 50)
        self.assertEqual([len(seg) for seg in all_g["lowSegments"]], [2, 1])
        self.assertFalse(all_g["showConnector"])

        hide_g = res["hideGeom"]
        self.assertEqual(hide_g["yMax"], 34)
        self.assertEqual(hide_g["lastHitR"], 9)
        self.assertFalse(hide_g["showLowDot"])
        self.assertFalse(hide_g["showConnector"])
        self.assertIsNone(hide_g["validLastLow"])

        overlap_g = res["overlapCurrent"]
        self.assertFalse(overlap_g["showLowDot"])
        self.assertIsNone(overlap_g["lowHitR"])

    def test_load_ncb_champ_cards_via_tags_column_and_conflict_rejection(self):
        from tracker.iconics import load_ncb_cards, load_ncb_champ_cards
        from tracker.validation import CollectionValidationError

        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            cards_file = tmp_path / "cards.json"
            prices_dir = tmp_path / "prices"
            prices_dir.mkdir(parents=True, exist_ok=True)
            csv_path = tmp_path / "collection.csv"
            csv_path.write_text(
                "name,expansion,printNumber,finish,totalQtyOwned,notes,tags\n"
                'Maman Brigitte - Spirit of Death,Night City Brawl Season 1,015,Foil,2,"2026-11-12: 1; 2026-11-22: 1",\n'
                'Maman Brigitte - Spirit of Death,Night City Brawl Season 1,015,Foil,1,"2026-11-07: 1","Brawl Champ"\n'
                'Wraith Marauders,Night City Brawl Season 1,011,Foil,1,"2026-11-21: 1","Brawl Champ"\n',
                encoding="utf-8",
            )
            catalog = {
                "_groups": {},
                "719694": {
                    "productId": 719694,
                    "name": "Wraith Marauders",
                    "groupName": "Night City Brawl Season 1",
                    "printNumber": "011",
                    "rarity": "NR",
                    "color": "Red",
                    "cardType": "Unit",
                },
                "733502": {
                    "productId": 733502,
                    "name": "Wraith Marauders (Brawl Champ)",
                    "groupName": "Night City Brawl Season 1",
                    "printNumber": None,
                    "rarity": None,
                },
                "719698": {
                    "productId": 719698,
                    "name": "Maman Brigitte - Spirit of Death",
                    "groupName": "Night City Brawl Season 1",
                    "printNumber": "015",
                    "rarity": "NR",
                    "color": "Blue",
                    "cardType": "Program",
                },
                "733506": {
                    "productId": 733506,
                    "name": "Maman Brigitte - Spirit of Death (Brawl Champ)",
                    "groupName": "Night City Brawl Season 1",
                    "printNumber": None,
                    "rarity": None,
                },
            }
            cards_file.write_text(json.dumps(catalog), encoding="utf-8")
            (prices_dir / "latest.json").write_text(
                json.dumps({
                    "date": "2026-11-24",
                    "prices": {
                        "719694": {"Foil": {"marketPrice": 5.0}},
                        "733502": {"Foil": {"marketPrice": 35.0}},
                        "719698": {"Foil": {"marketPrice": 7.0}},
                        "733506": {"Foil": {"marketPrice": 79.0}},
                    },
                }),
                encoding="utf-8",
            )

            vrows = load_validated_collection_rows(str(csv_path))
            reg_cards = load_ncb_cards(
                cards_path=cards_file,
                prices_dir=prices_dir,
                collection_path=str(csv_path),
                validated_rows=vrows,
            )
            champ_cards = load_ncb_champ_cards(
                cards_path=cards_file,
                prices_dir=prices_dir,
                collection_path=str(csv_path),
                validated_rows=vrows,
            )
            reg_by_pnum = {c.print_number: c.owned for c in reg_cards}
            champ_by_pnum = {c.print_number: c.owned for c in champ_cards}
            self.assertEqual(reg_by_pnum, {"011": 0, "015": 2})
            self.assertEqual(champ_by_pnum, {"011": 1, "015": 1})

            bad_csv = tmp_path / "conflict.csv"
            bad_csv.write_text(
                "name,expansion,printNumber,finish,totalQtyOwned,notes,tags\n"
                'Maman Brigitte - Spirit of Death,Night City Brawl Season 1,015,Foil,2,"2026-11-07: 1 (Brawl Champ); 2026-11-12: 1","Brawl Champ"\n',
                encoding="utf-8",
            )
            with self.assertRaises(CollectionValidationError):
                load_validated_collection_rows(str(bad_csv))

            typo_csv = tmp_path / "typo_tags.csv"
            typo_csv.write_text(
                "name,expansion,printNumber,finish,totalQtyOwned,notes,tags\n"
                'Maman Brigitte - Spirit of Death,Night City Brawl Season 1,015,Foil,1,"2026-11-07: 1","Brawl Champion"\n'
                'Wraith Marauders,Night City Brawl Season 1,011,Foil,1,"2026-11-21: 1","Brawl Champion"\n',
                encoding="utf-8",
            )
            stderr_buf = io.StringIO()
            with patch("sys.stderr", stderr_buf):
                load_validated_collection_rows(str(typo_csv))
            self.assertEqual(stderr_buf.getvalue().count("Brawl Champion"), 1)
            self.assertIn("Unrecognized CardNexus tags", stderr_buf.getvalue())


def _require_node(test_case: unittest.TestCase) -> str:
    node_bin = shutil.which("node")
    if not node_bin:
        if os.environ.get("REQUIRE_NODE"):
            test_case.fail("node is required when REQUIRE_NODE is set")
        test_case.skipTest("node not installed")
    return node_bin


class TestEdgerunnerOpenSeason1(unittest.TestCase):
    def _build_eor_fixture(self, tmp_path: Path):
        catalog = {
            "_groups": {
                "24845": {"name": "Welcome to Night City - Beta"},
                "24855": {"name": "Welcome to Night City - Retail"},
                "24883": {"name": "Edgerunner Open Season 1"},
            },
            "101": {
                "productId": 101,
                "name": "Adam Smasher",
                "groupName": "Welcome to Night City - Beta",
                "printNumber": "B141",
                "rarity": "IL",
                "color": "Red",
                "cardType": "Legend",
            },
            "102": {
                "productId": 102,
                "name": "Adam Smasher",
                "groupName": "Welcome to Night City - Retail",
                "printNumber": "141",
                "rarity": "IL",
                "color": "Red",
                "cardType": "Legend",
            },
            "718538": {
                "productId": 718538,
                "name": "Royce - Don't Call Me Simon",
                "groupName": "Edgerunner Open Season 1",
                "printNumber": "001",
                "rarity": "NR",
                "color": "Red",
                "cardType": "Unit",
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
            "739095": {
                "productId": 739095,
                "name": "Lucyna Kushinada - Fresh Beginnings (Serialized)",
                "groupName": "Edgerunner Open Season 1",
                "printNumber": "028",
                "rarity": "NR",
                "color": "Blue",
                "cardType": "Legend",
            },
            "718556": {
                "productId": 718556,
                "name": "Evelyn Parker - Beautiful Enigma",
                "groupName": "Edgerunner Open Season 1",
                "printNumber": "049",
                "rarity": "NR",
                "color": "Blue",
                "cardType": "Legend",
            },
            "739585": {
                "productId": 739585,
                "name": "Guts - Rebecca's Carnage",
                "groupName": "Edgerunner Open Season 1",
                "printNumber": "055",
                "rarity": "NR",
                "color": None,
                "cardType": None,
            },
        }
        cards_file = tmp_path / "cards.json"
        cards_file.write_text(json.dumps(catalog), encoding="utf-8")
        prices_dir = tmp_path / "prices"
        prices_dir.mkdir(exist_ok=True)
        (prices_dir / "2026-12-10.json").write_text(
            json.dumps({
                "date": "2026-12-10",
                "prices": {
                    "101": {"Foil": {"marketPrice": 120.0}},
                    "102": {"Foil": {"marketPrice": 80.0}},
                    "718541": {"Foil": {"marketPrice": 28.0, "lowPrice": 25.0}},
                },
            }),
            encoding="utf-8",
        )
        (prices_dir / "2026-12-27.json").write_text(
            json.dumps({
                "date": "2026-12-27",
                "prices": {
                    "101": {"Foil": {"marketPrice": 125.0}},
                    "102": {"Foil": {"marketPrice": 82.0}},
                    "718538": {"Foil": {"marketPrice": 40.49, "lowPrice": 45.60}},
                    "718541": {"Foil": {"marketPrice": 31.06, "lowPrice": 27.98}},
                    "739591": {"Foil": {"marketPrice": None, "lowPrice": 849.99}},
                    "718545": {"Foil": {"marketPrice": 157.00, "lowPrice": 79.99}},
                    "739095": {"Foil": {"marketPrice": None, "lowPrice": 29999.99}},
                },
            }),
            encoding="utf-8",
        )
        return cards_file, prices_dir

    def test_load_eor_cards_classification_and_metadata_inheritance(self):
        from tracker.iconics import load_eor_cards

        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            cards_file, prices_dir = self._build_eor_fixture(tmp_path)
            eor_cards = load_eor_cards(cards_path=cards_file, prices_dir=prices_dir, collection_path=None)
            by_num = {c.print_number: c for c in eor_cards}

            self.assertEqual(by_num["004"].category, "EOR")
            self.assertFalse(by_num["004"].is_serialized)
            self.assertEqual(by_num["004"].eor_variant, "unstamped")

            self.assertEqual(by_num["008"].category, "EOR-STAMPED")
            self.assertEqual(by_num["008"].variant, "Open Regional")
            self.assertEqual(by_num["008"].eor_variant, "open_regional")
            self.assertEqual(by_num["008"].base_print_number, "004")

            self.assertEqual(by_num["020"].color, "Red")
            self.assertEqual(by_num["020"].card_type, "Legend")
            self.assertEqual(by_num["020"].valid_finish, "Foil")
            self.assertEqual(by_num["024"].color, "Red")
            self.assertEqual(by_num["024"].card_type, "Legend")
            self.assertEqual(by_num["024"].valid_finish, "Foil")

            self.assertEqual(by_num["028"].category, "EOR-SERIALIZED")
            self.assertTrue(by_num["028"].is_serialized)
            self.assertEqual(by_num["028"].eor_variant, "unstamped")
            self.assertEqual(by_num["049"].category, "EOR-SERIALIZED")
            self.assertTrue(by_num["049"].is_serialized)
            self.assertEqual(by_num["049"].eor_variant, "reprint")
            self.assertEqual(by_num["049"].valid_finish, "Foil")

            self.assertEqual(by_num["055"].category, "EOR-STAMPED")
            self.assertEqual(by_num["055"].variant, "Champion")
            self.assertEqual(by_num["055"].eor_variant, "champion")
            self.assertFalse(by_num["055"].is_serialized)
            self.assertEqual(by_num["055"].card_type, "Gear")
            self.assertIsNone(by_num["055"].color)

    def test_load_eor_cards_ownership_paths_and_warnings(self):
        from tracker.iconics import load_eor_cards

        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            cards_file, prices_dir = self._build_eor_fixture(tmp_path)
            col_csv = tmp_path / "col.csv"
            col_csv.write_text(
                "name,expansion,printNumber,finish,totalQtyOwned,notes,tags\n"
                'Industrial Assembly,Edgerunner Open Season 1,004,Foil,1,"2026-12-20: 1",""\n'
                'Industrial Assembly,Edgerunner Open Season 1,004,Foil,1,"2026-12-21: 1","Open Regional"\n'
                'Industrial Assembly (Open Regional),Edgerunner Open Season 1,008,Foil,1,"2026-12-22: 1",""\n'
                'Industrial Assembly (Open Regional),Edgerunner Open Season 1,008,Foil,1,"2026-12-23: 1","Open Regional"\n'
                'Royce - Don\'t Call Me Simon,Edgerunner Open Season 1,001,Foil,1,"2026-12-20: 1","Open Regional"\n'
                'Evelyn Parker - Beautiful Enigma,Edgerunner Open Season 1,049,Standard,1,"2026-12-20: 1",""\n',
                encoding="utf-8",
            )
            stderr_buf = io.StringIO()
            with patch("sys.stderr", stderr_buf):
                eor_cards = load_eor_cards(
                    cards_path=cards_file,
                    prices_dir=prices_dir,
                    collection_path=str(col_csv),
                )
            stderr_txt = stderr_buf.getvalue()
            by_num = {c.print_number: c for c in eor_cards}
            self.assertEqual(by_num["004"].owned, 1)
            self.assertEqual(by_num["008"].owned, 3)
            self.assertEqual(by_num["049"].owned, 0)
            self.assertIn("#001 has stamp tag 'Open Regional'", stderr_txt)
            self.assertIn("#049 has finish 'Standard' but card is Foil-only", stderr_txt)

    def test_load_eor_cards_unknown_print_number_raises(self):
        from tracker.iconics import load_eor_cards

        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            cards_file, prices_dir = self._build_eor_fixture(tmp_path)
            catalog = json.loads(cards_file.read_text(encoding="utf-8"))
            catalog["999999"] = {
                "productId": 999999,
                "name": "Future Mystery Card",
                "groupName": "Edgerunner Open Season 1",
                "printNumber": "099",
                "rarity": "NR",
                "color": "Red",
                "cardType": "Unit",
            }
            cards_file.write_text(json.dumps(catalog), encoding="utf-8")
            with self.assertRaises(ValueError) as ctx:
                load_eor_cards(cards_path=cards_file, prices_dir=prices_dir, collection_path=None)
            self.assertIn("Unrecognized print number '099'", str(ctx.exception))

    def test_load_eor_cards_ambiguous_base_match_raises(self):
        from tracker.iconics import load_eor_cards

        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            cards_file, prices_dir = self._build_eor_fixture(tmp_path)
            catalog = json.loads(cards_file.read_text(encoding="utf-8"))
            catalog["718541_dup"] = {
                "productId": 918541,
                "name": "Industrial Assembly",
                "groupName": "Edgerunner Open Season 1",
                "printNumber": "005",
                "rarity": "NR",
                "color": "Red",
                "cardType": "Program",
            }
            cards_file.write_text(json.dumps(catalog), encoding="utf-8")
            with self.assertRaises(ValueError) as ctx:
                load_eor_cards(cards_path=cards_file, prices_dir=prices_dir, collection_path=None)
            self.assertIn("Ambiguous base match", str(ctx.exception))

    def test_build_eor_trajectories_merges_acquisitions_and_resolves_sqlite_baselines(self):
        import sqlite3
        from tracker.iconics import load_eor_cards
        from tracker.iconics_html import (
            EARLIEST_EOR_DATE,
            _merge_acquisition_candidates,
            build_eor_trajectories,
            load_collection_acquisitions,
        )

        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            cards_file, prices_dir = self._build_eor_fixture(tmp_path)
            db_path = tmp_path / "test_eor.db"
            conn = sqlite3.connect(str(db_path))
            conn.execute(
                "CREATE TABLE card_metadata ("
                "card_key TEXT PRIMARY KEY, expansion TEXT, print_number TEXT, "
                "finish TEXT, variant TEXT, first_seen_date TEXT, baseline_market_price REAL)"
            )
            # Store unstamped #004 with a distinct baseline ($31.00) and stamped #008 with $850.00 (pre-cutoff date 2026-12-08 clamps to 2026-12-13)
            conn.execute(
                "INSERT INTO card_metadata VALUES (?, ?, ?, ?, ?, ?, ?)",
                ("Edgerunner Open Season 1::004::Foil::2026-12-10", "Edgerunner Open Season 1", "004", "Foil", "", "2026-12-10", 31.0),
            )
            conn.execute(
                "INSERT INTO card_metadata VALUES (?, ?, ?, ?, ?, ?, ?)",
                ("Edgerunner Open Season 1::008::Foil::2026-12-08", "Edgerunner Open Season 1", "008", "Foil", "", "2026-12-08", 850.0),
            )
            conn.commit()
            conn.close()

            eor_stamped_pnum_map = {
                ("004", "Open Regional"): "008",
                ("008", "Open Regional"): "008",
                ("055", "Champion"): "055",
            }
            col_csv = tmp_path / "eor_acq.csv"
            col_csv.write_text(
                "name,expansion,printNumber,finish,totalQtyOwned,notes,tags\n"
                'Industrial Assembly,Edgerunner Open Season 1,004,Foil,1,"2026-12-10: 1","Open Regional"\n'
                'Industrial Assembly (Open Regional),Edgerunner Open Season 1,008,Foil,1,"2026-12-10: 1","Open Regional"\n'
                'Industrial Assembly (Open Regional),Edgerunner Open Season 1,008,Foil,1,"2026-12-10: 1",""\n'
                'Industrial Assembly,Edgerunner Open Season 1,004,Foil,1,"2026-12-10: 1","Champion"\n',
                encoding="utf-8",
            )
            acq_with_map = load_collection_acquisitions(
                collection_path=str(col_csv),
                database_path=str(db_path),
                earliest_beta_date="2026-09-13",
                earliest_retail_date="2026-10-30",
                earliest_eor_date=EARLIEST_EOR_DATE,
                eor_stamped_pnum_map=eor_stamped_pnum_map,
            )
            # All 3 #008 paths resolve to #008's clamped SQLite baseline ($850.00), never #004's ($31.00)
            self.assertEqual(acq_with_map[("Edgerunner Open Season 1", "004", "Foil", "Open Regional")]["cost"], 850.0)
            self.assertEqual(acq_with_map[("Edgerunner Open Season 1", "008", "Foil", "Open Regional")]["cost"], 850.0)
            self.assertEqual(acq_with_map[("Edgerunner Open Season 1", "008", "Foil")]["cost"], 850.0)
            # Unmatched stamp tag (#004 + Champion) never inherits unstamped #004's baseline
            self.assertEqual(acq_with_map[("Edgerunner Open Season 1", "004", "Foil", "Champion")]["cost"], 0.0)

            # Without eor_stamped_pnum_map, tagged #004 + Open Regional must NOT inherit #004's unstamped baseline
            acq_no_map = load_collection_acquisitions(
                collection_path=str(col_csv),
                database_path=str(db_path),
                earliest_beta_date="2026-09-13",
                earliest_retail_date="2026-10-30",
                earliest_eor_date=EARLIEST_EOR_DATE,
                eor_stamped_pnum_map=None,
            )
            self.assertEqual(acq_no_map[("Edgerunner Open Season 1", "004", "Foil", "Open Regional")]["cost"], 0.0)

            # Merge helper combines qty, earliest date, weighted-average cost, and mixed zero-cost fallback
            merged_weighted = _merge_acquisition_candidates([
                {
                    "date": "2026-12-20",
                    "rawDate": "2026-12-20",
                    "cost": 800.0,
                    "qty": 1,
                    "finish": "Foil",
                    "lots": [("2026-12-20", 1)],
                    "lot_entries": [("2026-12-20", 1, 800.0, "2026-12-20")],
                },
                {
                    "date": "2026-12-15",
                    "rawDate": "2026-12-14",
                    "cost": 950.0,
                    "qty": 2,
                    "finish": "Foil",
                    "lots": [("2026-12-15", 2)],
                    "lot_entries": [("2026-12-15", 2, 950.0, "2026-12-14")],
                },
            ])
            self.assertEqual(merged_weighted["qty"], 3)
            self.assertEqual(merged_weighted["date"], "2026-12-15")
            self.assertEqual(merged_weighted["rawDate"], "2026-12-14")
            self.assertAlmostEqual(merged_weighted["cost"], 900.0)

            merged_mixed_zero = _merge_acquisition_candidates([
                acq_with_map[("Edgerunner Open Season 1", "004", "Foil", "Open Regional")],
                acq_no_map[("Edgerunner Open Season 1", "004", "Foil", "Open Regional")],
            ])
            self.assertEqual(merged_mixed_zero["qty"], 2)
            self.assertEqual(merged_mixed_zero["cost"], 0.0)

            eor_cards = load_eor_cards(cards_path=cards_file, prices_dir=prices_dir, collection_path=str(col_csv))
            # Verify trajectory builder uses the stored SQLite baseline ($850.00) when lot date >= first_priced_date
            price_by_date = {
                "2026-12-13": {"739591": {"Foil": {"marketPrice": 800.0}}},
                "2026-12-27": {"739591": {"Foil": {"marketPrice": 900.0, "lowPrice": 849.99}}},
            }
            conn = sqlite3.connect(str(db_path))
            conn.execute(
                "INSERT INTO card_metadata VALUES (?, ?, ?, ?, ?, ?, ?)",
                ("Edgerunner Open Season 1::008::Foil::2026-12-15", "Edgerunner Open Season 1", "008", "Foil", "", "2026-12-15", 850.0),
            )
            conn.commit()
            conn.close()
            post_csv = tmp_path / "eor_acq_post.csv"
            post_csv.write_text(
                "name,expansion,printNumber,finish,totalQtyOwned,notes,tags\n"
                'Industrial Assembly,Edgerunner Open Season 1,004,Foil,1,"2026-12-15: 1","Open Regional"\n',
                encoding="utf-8",
            )
            acq_post = load_collection_acquisitions(
                collection_path=str(post_csv),
                database_path=str(db_path),
                earliest_beta_date="2026-09-13",
                earliest_retail_date="2026-10-30",
                earliest_eor_date=EARLIEST_EOR_DATE,
                eor_stamped_pnum_map=eor_stamped_pnum_map,
            )
            trajs = build_eor_trajectories(eor_cards, ["2026-12-13", "2026-12-27"], price_by_date, acq_post)
            t008 = next(t for t in trajs if t["printNumber"] == "008")
            self.assertTrue(t008["hasAcquisition"])
            self.assertEqual(t008["acqCost"], 850.0)
            self.assertEqual(t008["acqDate"], "2026-12-15")

    def test_generate_html_dashboard_eor_earliest_date_cutoff_and_no_eor_catalog(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            cards_file, prices_dir = self._build_eor_fixture(tmp_path)
            col_csv = tmp_path / "col.csv"
            col_csv.write_text(
                "name,expansion,printNumber,finish,totalQtyOwned,notes,tags\n"
                'Industrial Assembly,Edgerunner Open Season 1,004,Foil,1,"2026-12-10: 1",""\n',
                encoding="utf-8",
            )
            out_with_eor = tmp_path / "with_eor.html"
            with patch("tracker.iconics.REPO_ROOT", tmp_path):
                rc, _ = run_iconics_comparison(
                    output_path=str(out_with_eor),
                    collection_path=str(col_csv),
                    cards_path=cards_file,
                    prices_dir=prices_dir,
                    database_path="",
                )
            self.assertEqual(rc, 0)
            html_eor = out_with_eor.read_text(encoding="utf-8")
            # Pre-cutoff 2026-12-10 snapshot is excluded from EOR by EARLIEST_EOR_DATE (2026-12-13),
            # while WNC beta/retail snapshots still include 2026-12-10.
            self.assertIn('"eor": "1 market snapshots (2026-12-27 to 2026-12-27)"', html_eor)
            self.assertIn('"beta": "2 market snapshots (2026-12-10 to 2026-12-27)"', html_eor)
            # Pre-cutoff 2026-12-10 acquisition on #004 clamps to 2026-12-27 ($31.06), not 2026-12-10 ($28.00)
            tile_004_start = html_eor.index('data-pid="718541"')
            tile_004_end = html_eor.index('</div>\n      </div>\n', tile_004_start)
            tile_004_html = html_eor[tile_004_start:tile_004_end]
            self.assertIn('data-has-acq="1"', tile_004_html)
            self.assertIn('data-cacq="0.00"', tile_004_html)
            self.assertIn("Acq base:</span> <span class=\"price-sub-val\">$31.06</span>", tile_004_html)
            self.assertNotIn("$28.00", tile_004_html)

            # Minimal catalog without EOR cards omits EOR tab/sections and sets hasEor = false
            catalog = json.loads(cards_file.read_text(encoding="utf-8"))
            no_eor_catalog = {
                k: v for k, v in catalog.items()
                if k == "_groups" or v.get("groupName") != "Edgerunner Open Season 1"
            }
            no_eor_catalog["_groups"] = {
                k: v for k, v in no_eor_catalog["_groups"].items() if k != "24883"
            }
            no_eor_cards_file = tmp_path / "cards_no_eor.json"
            no_eor_cards_file.write_text(json.dumps(no_eor_catalog), encoding="utf-8")
            no_eor_col_csv = tmp_path / "col_no_eor.csv"
            no_eor_col_csv.write_text(
                "name,expansion,printNumber,finish,totalQtyOwned,notes,tags\n"
                'Adam Smasher,Welcome to Night City - Beta,B141,Foil,1,"2026-12-10: 1",""\n',
                encoding="utf-8",
            )
            out_no_eor = tmp_path / "no_eor.html"
            with patch("tracker.iconics.REPO_ROOT", tmp_path):
                rc2, _ = run_iconics_comparison(
                    output_path=str(out_no_eor),
                    collection_path=str(no_eor_col_csv),
                    cards_path=no_eor_cards_file,
                    prices_dir=prices_dir,
                    database_path="",
                )
            self.assertEqual(rc2, 0)
            html_no_eor = out_no_eor.read_text(encoding="utf-8")
            self.assertIn("var hasEor = false;", html_no_eor)
            self.assertNotIn('id="btn-set-eor"', html_no_eor)
            self.assertNotIn('id="section-EOR"', html_no_eor)
            self.assertNotIn('id="view-eor-table"', html_no_eor)

    def test_eor_console_summary_and_html_low_price_display(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            cards_file, prices_dir = self._build_eor_fixture(tmp_path)
            col_csv = tmp_path / "col.csv"
            col_csv.write_text(
                "name,expansion,printNumber,finish,totalQtyOwned,notes,tags\n"
                'Industrial Assembly,Edgerunner Open Season 1,004,Foil,1,"2026-12-20: 1",""\n'
                'Industrial Assembly,Edgerunner Open Season 1,004,Foil,1,"2026-12-21: 1","Open Regional"\n',
                encoding="utf-8",
            )
            out_html = tmp_path / "sets.html"
            with patch("tracker.iconics.REPO_ROOT", tmp_path):
                rc, summary = run_iconics_comparison(
                    output_path=str(out_html),
                    collection_path=str(col_csv),
                    cards_path=cards_file,
                    prices_dir=prices_dir,
                    database_path="",
                )
            self.assertEqual(rc, 0)
            self.assertLessEqual(max(len(line) for line in summary.splitlines()), 76)
            self.assertIn("Edgerunner Open S1: Nova Rares", summary)
            self.assertIn("Edgerunner Open S1: Stamped", summary)
            self.assertIn("Edgerunner Open S1: Serialized", summary)
            self.assertIn("Set (0/4 priced):   N/A", summary)

            html_text = out_html.read_text(encoding="utf-8")
            self.assertIn('id="btn-set-eor"', html_text)
            self.assertIn('id="section-EOR"', html_text)
            self.assertIn('id="section-EOR-STAMPED"', html_text)
            self.assertIn('id="section-EOR-SERIALIZED"', html_text)
            self.assertIn('id="view-eor-table"', html_text)
            self.assertIn('id="ms-eor-variant"', html_text)
            self.assertIn('id="ms-eor-serialized"', html_text)
            self.assertIn("Current TCG Low (excl. shipping): $849.99", html_text)
            self.assertIn('id="total-low-price-EOR-STAMPED">$849.99 (1/4)</td>', html_text)
            self.assertIn('id="total-low-price-EOR-SERIALIZED">$29999.99 (1/2)</td>', html_text)

    def test_eor_js_state_and_filter_matching_under_node(self):
        from tracker.iconics_html import _DASHBOARD_JS_BODY, _HEADER_HYDRATION_JS, _SET_STATE_JS

        node_bin = _require_node(self)
        tile_match_js = "    function tileMatchesFilters(" + _DASHBOARD_JS_BODY.split("    function tileMatchesFilters(", 1)[1].split("    function sortCardTiles(", 1)[0]
        promo_tbl_js = "    function _applyPromoTableFilters(" + _DASHBOARD_JS_BODY.split("    function _applyPromoTableFilters(", 1)[1].split("    function applyFilters(", 1)[0]
        compare_col_js = "    function parseNum(" + _DASHBOARD_JS_BODY.split("    function parseNum(", 1)[1].split("    function fmtCurrency(", 1)[0]
        compare_col_js += "\n    function compareTableRowsByCol(" + _DASHBOARD_JS_BODY.split("    function compareTableRowsByCol(", 1)[1].split("    function initFilters(", 1)[0]

        state_js = json.dumps(_SET_STATE_JS)
        header_js = json.dumps(_HEADER_HYDRATION_JS)
        filter_js = json.dumps(tile_match_js + "\n" + promo_tbl_js + "\n" + compare_col_js)
        driver = f"""
const vm = require('vm');

function makeClassList(initial) {{
  const set = new Set(initial || []);
  return {{
    add: (...cls) => cls.forEach(c => set.add(c)),
    remove: (...cls) => cls.forEach(c => set.delete(c)),
    toggle: (c, force) => {{
      const next = force === undefined ? !set.has(c) : Boolean(force);
      if (next) set.add(c); else set.delete(c);
      return next;
    }},
    contains: (c) => set.has(c)
  }};
}}
function makeEl(id, extra) {{
  return Object.assign({{
    id, textContent: '', value: '', placeholder: '', style: {{}},
    classList: makeClassList([]), previousElementSibling: null, nextElementSibling: null,
    offsetHeight: 120, getBoundingClientRect: () => ({{ top: 10 }}),
    querySelector: () => null, querySelectorAll: () => []
  }}, extra || {{}});
}}

// 1. State transitions and view descriptors
const stateCtx = {{}};
vm.createContext(stateCtx);
vm.runInContext({state_js}, stateCtx);
const meta = {{
  totalCardCount: 1, wncRetailCardCount: 1, ncbCardCount: 0, ncbChampCardCount: 0,
  eorBaseCardCount: 11, eorStampedCardCount: 17, eorSerializedCardCount: 11, eorRangeLabel: '001 \\u2192 055'
}};
const s0 = stateCtx.normalizeSavedFilterState({{
  set: 'eor', edition: 'beta', ncbView: 'charts', eorView: 'table', anchor: 'acq', lowMode: 'current',
  filtersBySet: {{
    wnc: stateCtx.defaultSetFilters(),
    ncb: stateCtx.defaultSetFilters(),
    eor: {{ q: 'Muamar', o: [], r: ['open_regional'], c: [], t: [], ser: ['0'], s: 'num', b: 'all', statsOpen: {{ 'EOR-STAMPED': false }} }}
  }}
}}, true, true);
const clampedNoEor = stateCtx.normalizeSavedFilterState(s0, true, false);
const backToWnc = stateCtx.switchSetFilterState(s0, 'wnc', s0.filtersBySet.eor, true, true);
const toggled = stateCtx.applySetTierStatsToggle(s0, 'eor', 'EOR', false, true, true);
const descCharts = stateCtx.computeSetViewState('eor', 'beta', meta, 'charts', 'charts');
const descTable = stateCtx.computeSetViewState('eor', 'beta', meta, 'charts', 'table');

// 2. _HEADER_HYDRATION_JS EOR hydration
const checkboxes = {{
  color: [], type: [], rarity: [], variant: [], ownership: [],
  'eor-variant': [{{ value: 'open_regional', checked: false }}, {{ value: 'champion', checked: false }}],
  'eor-serialized': [{{ value: '0', checked: false }}, {{ value: '1', checked: false }}],
}};
const els = {{
  'dashboard-title': makeEl('dashboard-title'),
  'btn-set-wnc': makeEl('btn-set-wnc'), 'btn-set-ncb': makeEl('btn-set-ncb'), 'btn-set-eor': makeEl('btn-set-eor'),
  'btn-eor-charts': makeEl('btn-eor-charts'), 'btn-eor-table': makeEl('btn-eor-table'),
  'eor-view-toggle': makeEl('eor-view-toggle'), 'ms-eor-variant': makeEl('ms-eor-variant'), 'ms-eor-serialized': makeEl('ms-eor-serialized'),
  'badge-eor-variant': makeEl('badge-eor-variant'), 'badge-eor-serialized': makeEl('badge-eor-serialized'),
  'search-input': makeEl('search-input'), 'sort-select': makeEl('sort-select'), 'meta-snapshots': makeEl('meta-snapshots'),
  'chart-legend': makeEl('chart-legend'), 'btn-reset-filters': makeEl('btn-reset-filters'), 'count-display': makeEl('count-display'),
  'low-price-select': makeEl('low-price-select'),
}};
Object.keys(checkboxes).forEach(cat => {{
  els[`menu-${{cat}}`] = makeEl(`menu-${{cat}}`, {{
    querySelectorAll: (sel) => sel.includes(':checked') ? checkboxes[cat].filter(b => b.checked) : checkboxes[cat]
  }});
}});
const hydCtx = {{
  hasNcb: true, hasEor: true, setViewMeta: meta,
  snapshotTemplates: {{ beta: 'b', retail: 'r', ncb: 'n', eor: 'e' }},
  document: {{
    title: '',
    documentElement: {{ classList: makeClassList(['preload-hydrating', 'preload-header-pending', 'preload-count-pending']), style: {{ setProperty: () => {{}} }} }},
    getElementById: (id) => els[id] || null,
    querySelector: () => makeEl('sticky-nav'),
    querySelectorAll: () => []
  }}
}};
vm.createContext(hydCtx);
vm.runInContext({state_js}, hydCtx);
hydCtx.initialFilterState = s0;
vm.runInContext({header_js} + "\\nhydrateHeaderControls();", hydCtx);
const hydrationOut = {{
  eorActive: els['btn-set-eor'].classList.contains('active'),
  eorTableActive: els['btn-eor-table'].classList.contains('active'),
  eorViewToggleDisplay: els['eor-view-toggle'].style.display,
  eorVarChecked: checkboxes['eor-variant'].filter(b => b.checked).map(b => b.value),
  eorSerChecked: checkboxes['eor-serialized'].filter(b => b.checked).map(b => b.value),
  eorVarBadge: els['badge-eor-variant'].textContent,
  eorSerBadge: els['badge-eor-serialized'].textContent,
}};

// 3. tileMatchesFilters() and _applyPromoTableFilters() matching dataset.eorVariant + dataset.serialized
const tiles = [
  {{ id: '004', dataset: {{ name: 'industrial', num: '004', rarity: 'EOR', eorVariant: 'unstamped', serialized: '0', color: 'Red', type: 'Program', ownedQty: '1' }} }},
  {{ id: '008', dataset: {{ name: 'industrial (open regional)', num: '008', rarity: 'EOR-STAMPED', eorVariant: 'open_regional', serialized: '0', color: 'Red', type: 'Program', ownedQty: '1' }} }},
  {{ id: '028', dataset: {{ name: 'lucyna', num: '028', rarity: 'EOR-SERIALIZED', eorVariant: 'unstamped', serialized: '1', color: 'Blue', type: 'Legend', ownedQty: '0' }} }},
  {{ id: '049', dataset: {{ name: 'evelyn', num: '049', rarity: 'EOR-SERIALIZED', eorVariant: 'reprint', serialized: '1', color: 'Blue', type: 'Legend', ownedQty: '0' }} }},
];
const tblEls = {{
  'eor-sub-EOR': makeEl('eor-sub-EOR'), 'eor-sub-EOR-STAMPED': makeEl('eor-sub-EOR-STAMPED'), 'eor-sub-EOR-SERIALIZED': makeEl('eor-sub-EOR-SERIALIZED'),
  'total-label-EOR-STAMPED': makeEl('total-label-EOR-STAMPED'), 'total-mkt-price-EOR-STAMPED': makeEl('total-mkt-price-EOR-STAMPED'),
  'total-low-price-EOR-STAMPED': makeEl('total-low-price-EOR-STAMPED'), 'total-c7d-dlr-EOR-STAMPED': makeEl('total-c7d-dlr-EOR-STAMPED'),
  'total-c7d-pct-EOR-STAMPED': makeEl('total-c7d-pct-EOR-STAMPED'), 'total-owned-EOR-STAMPED': makeEl('total-owned-EOR-STAMPED'),
  'total-label-EOR-SERIALIZED': makeEl('total-label-EOR-SERIALIZED'), 'total-mkt-price-EOR-SERIALIZED': makeEl('total-mkt-price-EOR-SERIALIZED'),
  'total-low-price-EOR-SERIALIZED': makeEl('total-low-price-EOR-SERIALIZED'), 'total-c7d-dlr-EOR-SERIALIZED': makeEl('total-c7d-dlr-EOR-SERIALIZED'),
  'total-c7d-pct-EOR-SERIALIZED': makeEl('total-c7d-pct-EOR-SERIALIZED'), 'total-owned-EOR-SERIALIZED': makeEl('total-owned-EOR-SERIALIZED'),
}};
const rows = tiles.map(t => ({{
  style: {{}},
  dataset: {{
    name: t.dataset.name, num: t.dataset.num, rarity: t.dataset.rarity,
    eorVariant: t.dataset.eorVariant, serialized: t.dataset.serialized,
    color: t.dataset.color, type: t.dataset.type,
    priced: t.id === '004' ? '1' : '0', hasLow: (t.id === '008' || t.id === '028') ? '1' : '0',
    mktPrice: t.id === '004' ? '31.06' : '', lowPrice: t.id === '008' ? '849.99' : (t.id === '028' ? '29999.99' : ''),
    c7dDlr: '0', c7dPct: '0', owned: t.dataset.ownedQty
  }}
}}));
const filtCtx = {{
  currentSet: 'eor',
  document: {{
    getElementById: (id) => tblEls[id] || null,
    querySelectorAll: (sel) => sel === 'tr.eor-comp-row' ? rows : []
  }}
}};
vm.createContext(filtCtx);
vm.runInContext({filter_js}, filtCtx);
const tileOpenReg = tiles.filter(t => filtCtx.tileMatchesFilters(t, '', ['open_regional'], [], [], [], [])).map(t => t.id);
const tileSer1 = tiles.filter(t => filtCtx.tileMatchesFilters(t, '', [], [], [], [], ['1'])).map(t => t.id);
const tileSer0Unstamped = tiles.filter(t => filtCtx.tileMatchesFilters(t, '', ['unstamped'], [], [], [], ['0'])).map(t => t.id);
const tileIgnoreRarityCode = tiles.filter(t => filtCtx.tileMatchesFilters(t, '', ['EOR'], [], [], [], [])).map(t => t.id);
const tblSerCount = filtCtx._applyPromoTableFilters(['EOR', 'EOR-STAMPED', 'EOR-SERIALIZED'], 'tr.eor-comp-row', 'eor-sub', '', [], [], [], [], ['1'], 'num-asc', true);
const tblSerVisible = rows.filter(r => r.style.display === '').map(r => r.dataset.num);
const tblSerLowTotal = tblEls['total-low-price-EOR-SERIALIZED'].textContent;
const tblOpenRegCount = filtCtx._applyPromoTableFilters(['EOR', 'EOR-STAMPED', 'EOR-SERIALIZED'], 'tr.eor-comp-row', 'eor-sub', '', ['open_regional'], [], [], [], [], 'num-asc', true);
const tblOpenRegVisible = rows.filter(r => r.style.display === '').map(r => r.dataset.num);
const tblOpenRegLowTotal = tblEls['total-low-price-EOR-STAMPED'].textContent;

process.stdout.write(JSON.stringify({{
  s0, clampedNoEor, backToWnc, toggled, descCharts, descTable, hydrationOut,
  tileOpenReg, tileSer1, tileSer0Unstamped, tileIgnoreRarityCode,
  tblSerCount, tblSerVisible, tblSerLowTotal, tblOpenRegCount, tblOpenRegVisible, tblOpenRegLowTotal
}}));
"""
        proc = subprocess.run([node_bin], input=driver, capture_output=True, text=True, encoding="utf-8")
        self.assertEqual(proc.returncode, 0, msg=proc.stderr)
        js_res = json.loads(proc.stdout)
        self.assertEqual(js_res["s0"]["set"], "eor")
        self.assertEqual(js_res["s0"]["eorView"], "table")
        self.assertEqual(js_res["s0"]["filtersBySet"]["eor"]["r"], ["open_regional"])
        self.assertEqual(js_res["s0"]["filtersBySet"]["eor"]["ser"], ["0"])
        self.assertEqual(js_res["clampedNoEor"]["set"], "wnc")
        self.assertEqual(js_res["backToWnc"]["set"], "wnc")
        self.assertEqual(js_res["backToWnc"]["filtersBySet"]["eor"]["r"], ["open_regional"])
        self.assertEqual(js_res["toggled"]["filtersBySet"]["eor"]["statsOpen"], {"EOR-STAMPED": False, "EOR": False})
        self.assertTrue(js_res["descCharts"]["showSectionEOR"])
        self.assertTrue(js_res["descCharts"]["showSectionEORStamped"])
        self.assertTrue(js_res["descCharts"]["showSectionEORSerialized"])
        self.assertTrue(js_res["descCharts"]["showMsEorVariant"])
        self.assertTrue(js_res["descCharts"]["showMsEorSerialized"])
        self.assertTrue(js_res["descCharts"]["showLegendTypeItem"])
        self.assertEqual(js_res["descCharts"]["countDenominator"], 39)
        self.assertTrue(js_res["descTable"]["showEorTableView"])
        self.assertFalse(js_res["descTable"]["showSectionEOR"])

        # Hydration assertions
        hyd = js_res["hydrationOut"]
        self.assertTrue(hyd["eorActive"])
        self.assertTrue(hyd["eorTableActive"])
        self.assertEqual(hyd["eorViewToggleDisplay"], "inline-flex")
        self.assertEqual(hyd["eorVarChecked"], ["open_regional"])
        self.assertEqual(hyd["eorSerChecked"], ["0"])
        self.assertEqual(str(hyd["eorVarBadge"]), "1")
        self.assertEqual(str(hyd["eorSerBadge"]), "1")

        # Filter matching assertions
        self.assertEqual(js_res["tileOpenReg"], ["008"])
        self.assertEqual(js_res["tileSer1"], ["028", "049"])
        self.assertEqual(js_res["tileSer0Unstamped"], ["004"])
        self.assertEqual(js_res["tileIgnoreRarityCode"], [])
        self.assertEqual(js_res["tblSerCount"], 2)
        self.assertEqual(js_res["tblSerVisible"], ["028", "049"])
        self.assertEqual(js_res["tblSerLowTotal"], "$29999.99 (1/2)")
        self.assertEqual(js_res["tblOpenRegCount"], 1)
        self.assertEqual(js_res["tblOpenRegVisible"], ["008"])
        self.assertEqual(js_res["tblOpenRegLowTotal"], "$849.99")

    def test_empty_filter_state_html_and_node_vm(self):
        from tracker.iconics_html import _DASHBOARD_JS_BODY, _SET_STATE_JS

        # 1. Verify generated HTML markup contains the global empty-state container and styles.
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            cards_file, prices_dir = self._build_eor_fixture(tmp_path)
            col_csv = tmp_path / "col.csv"
            col_csv.write_text(
                "name,expansion,printNumber,finish,totalQtyOwned,notes,tags\n",
                encoding="utf-8",
            )
            out_html = tmp_path / "dashboard.html"
            with patch("tracker.iconics.REPO_ROOT", tmp_path):
                rc, _ = run_iconics_comparison(
                    output_path=str(out_html),
                    collection_path=str(col_csv),
                    cards_path=cards_file,
                    prices_dir=prices_dir,
                    database_path="",
                )
            self.assertEqual(rc, 0)
            html_text = out_html.read_text(encoding="utf-8")
            self.assertIn(
                '<div id="empty-filter-state" class="empty-filter-state" style="display:none;" role="status" aria-live="polite">',
                html_text,
            )
            self.assertIn("No cards match the current filters.", html_text)
            self.assertIn(
                '<button type="button" class="empty-reset-btn" onclick="resetAllFilters()">Reset Filters</button>',
                html_text,
            )
            self.assertIn("function syncEmptyFilterState(totalVisible, hasActiveFilters)", html_text)

        # 2. Execute applyFilters(), resetAllFilters(), and syncEmptyFilterState() directly under Node vm.
        node_bin = _require_node(self)
        tile_match_js = "    function tileMatchesFilters(" + _DASHBOARD_JS_BODY.split("    function tileMatchesFilters(", 1)[1].split("    function sortCardTiles(", 1)[0]
        promo_tbl_js = "    function _applyPromoTableFilters(" + _DASHBOARD_JS_BODY.split("    function _applyPromoTableFilters(", 1)[1].split("    function onFilterChange(", 1)[0]
        parse_num_js = "    function parseNum(" + _DASHBOARD_JS_BODY.split("    function parseNum(", 1)[1].split("    function fmtCurrency(", 1)[0]
        compare_col_js = "    function compareTableRowsByCol(" + _DASHBOARD_JS_BODY.split("    function compareTableRowsByCol(", 1)[1].split("    function initFilters(", 1)[0]

        state_js = json.dumps(_SET_STATE_JS)
        filter_js = json.dumps(parse_num_js + "\n" + compare_col_js + "\n" + tile_match_js + "\n" + promo_tbl_js)
        driver = f"""
const vm = require('vm');

function makeClassList(initial) {{
  const set = new Set(initial || []);
  return {{
    add: (...cls) => cls.forEach(c => set.add(c)),
    remove: (...cls) => cls.forEach(c => set.delete(c)),
    toggle: (c, force) => {{
      const next = force === undefined ? !set.has(c) : Boolean(force);
      if (next) set.add(c); else set.delete(c);
      return next;
    }},
    contains: (c) => set.has(c)
  }};
}}
function makeEl(id, extra) {{
  return Object.assign({{
    id, textContent: '', value: '', style: {{ display: '' }},
    classList: makeClassList([]),
    querySelector: () => null,
    querySelectorAll: () => [],
    getElementsByClassName: () => [],
    appendChild: () => {{}}
  }}, extra || {{}});
}}
function makeTile(edition, name, num, rarity, color, type, ownedQty, eorVariant, serialized) {{
  return {{
    style: {{ display: '' }},
    dataset: {{ edition, name, num, rarity, color, type, ownedQty: String(ownedQty), eorVariant: eorVariant || 'unstamped', serialized: serialized || '0' }}
  }};
}}
function makeRow(cls, dataset) {{
  return {{ style: {{ display: '' }}, dataset: Object.assign({{}}, dataset) }};
}}

const emptyStateEl = makeEl('empty-filter-state', {{ style: {{ display: 'none' }} }});
const resetBtnEl = makeEl('btn-reset-filters');
const countDisplayEl = makeEl('count-display');
const searchInputEl = makeEl('search-input');
const sortSelectEl = makeEl('sort-select', {{ value: 'num-asc' }});

const cats = ['color', 'type', 'rarity', 'variant', 'eor-variant', 'eor-serialized', 'ownership'];
const checkboxes = {{}};
cats.forEach(c => {{ checkboxes[c] = []; }});
checkboxes['ownership'] = [{{ value: 'owned', checked: false }}, {{ value: 'unowned', checked: false }}];
checkboxes['eor-serialized'] = [{{ value: '0', checked: false }}, {{ value: '1', checked: false }}];

let gridTilesByCode = {{}};
let compRows = [];
let ncbRows = [];
let eorRows = [];

const elements = {{
  'empty-filter-state': emptyStateEl,
  'btn-reset-filters': resetBtnEl,
}};
['NR', 'NRC', 'EOR', 'EOR-STAMPED', 'EOR-SERIALIZED', 'IL', 'IO', 'IS'].forEach(code => {{
  elements[`section-${{code}}`] = makeEl(`section-${{code}}`);
  elements[`grid-${{code}}`] = makeEl(`grid-${{code}}`, {{
    getElementsByClassName: (cls) => cls === 'card-tile' ? (gridTilesByCode[code] || []) : []
  }});
  elements[`comp-sub-${{code}}`] = makeEl(`comp-sub-${{code}}`);
  elements[`ncb-sub-${{code}}`] = makeEl(`ncb-sub-${{code}}`);
  elements[`eor-sub-${{code}}`] = makeEl(`eor-sub-${{code}}`);
}});
cats.forEach(cat => {{
  elements[`menu-${{cat}}`] = makeEl(`menu-${{cat}}`, {{
    querySelectorAll: (sel) => sel.includes(':checked') ? checkboxes[cat].filter(b => b.checked) : checkboxes[cat]
  }});
}});

const ctx = {{
  currentSet: 'wnc',
  currentEdition: 'beta',
  currentNcbView: 'charts',
  currentEorView: 'charts',
  setViewMeta: {{
    totalCardCount: 1, wncRetailCardCount: 1,
    ncbCardCount: 1, ncbChampCardCount: 0,
    eorBaseCardCount: 1, eorStampedCardCount: 0, eorSerializedCardCount: 0
  }},
  searchInput: searchInputEl,
  sortSelect: sortSelectEl,
  countDisplay: countDisplayEl,
  multiselectCategories: cats,
  tierCodes: ['IL'],
  ncbSectionCodes: ['NR'],
  eorSectionCodes: ['EOR'],
  sectionNR: elements['section-NR'],
  sectionNRC: elements['section-NRC'],
  ncbTableView: makeEl('view-ncb-table'),
  sectionEOR: elements['section-EOR'],
  sectionEORStamped: elements['section-EOR-STAMPED'],
  sectionEORSerialized: elements['section-EOR-SERIALIZED'],
  eorTableView: makeEl('view-eor-table'),
  getSelected: (cat) => checkboxes[cat].filter(b => b.checked).map(b => b.value),
  updateBadge: () => {{}},
  sortCardTiles: () => {{}},
  syncComparisonOverview: () => {{}},
  syncTierHeaderStickyBounds: () => {{}},
  saveState: () => {{}},
  document: {{
    getElementById: (id) => elements[id] || null,
    querySelectorAll: (sel) => {{
      if (sel === 'tr.comp-row') return compRows;
      if (sel === 'tr.ncb-comp-row') return ncbRows;
      if (sel === 'tr.eor-comp-row') return eorRows;
      return [];
    }}
  }}
}};

vm.createContext(ctx);
vm.runInContext({state_js}, ctx);
vm.runInContext({filter_js}, ctx);

function populateNonEmpty() {{
  gridTilesByCode = {{
    IL: [
      makeTile('beta', 'adam smasher', 'B141', 'IL', 'Red', 'Unit', 1),
      makeTile('retail', 'adam smasher', '141', 'IL', 'Red', 'Unit', 1)
    ],
    NR: [makeTile('ncb', 'chrome', '001', 'NR', 'Yellow', 'Gear', 1)],
    EOR: [makeTile('eor', 'industrial', '004', 'EOR', 'Red', 'Program', 1, 'unstamped', '0')]
  }};
  compRows = [makeRow('comp-row', {{ name: 'adam smasher', num: '141', rarity: 'IL', color: 'Red', type: 'Unit', ownedB: '1', ownedR: '0', paired: '1', bPrice: '10', rPrice: '5', spreadPct: '100' }})];
  ncbRows = [makeRow('ncb-comp-row', {{ name: 'chrome', num: '001', rarity: 'NR', color: 'Yellow', type: 'Gear', priced: '1', hasLow: '0', mktPrice: '5', lowPrice: '', c7dDlr: '0', c7dPct: '0', owned: '1' }})];
  eorRows = [makeRow('eor-comp-row', {{ name: 'industrial', num: '004', rarity: 'EOR', eorVariant: 'unstamped', serialized: '0', color: 'Red', type: 'Program', priced: '1', hasLow: '0', mktPrice: '31.06', lowPrice: '', c7dDlr: '0', c7dPct: '0', owned: '1' }})];
}}

const views = [
  ['wnc-beta', 'wnc', 'beta', 'charts', 'charts'],
  ['wnc-retail', 'wnc', 'retail', 'charts', 'charts'],
  ['wnc-comparison', 'wnc', 'comparison', 'charts', 'charts'],
  ['ncb-charts', 'ncb', 'beta', 'charts', 'charts'],
  ['ncb-table', 'ncb', 'beta', 'table', 'charts'],
  ['eor-charts', 'eor', 'beta', 'charts', 'charts'],
  ['eor-table', 'eor', 'beta', 'charts', 'table'],
];

const results = {{}};
for (const [label, set, edition, ncbView, eorView] of views) {{
  ctx.currentSet = set;
  ctx.currentEdition = edition;
  ctx.currentNcbView = ncbView;
  ctx.currentEorView = eorView;

  // Empty dataset with no active filters keeps empty-filter-state hidden
  gridTilesByCode = {{}};
  compRows = [];
  ncbRows = [];
  eorRows = [];
  searchInputEl.value = '';
  checkboxes['ownership'].forEach(b => {{ b.checked = false; }});
  checkboxes['eor-serialized'].forEach(b => {{ b.checked = false; }});
  ctx.applyFilters();
  const emptyUnfilteredDisplay = emptyStateEl.style.display;
  const emptyUnfilteredResetActive = resetBtnEl.classList.contains('is-active');

  // Populated dataset + zero-match filter shows empty-filter-state
  populateNonEmpty();
  searchInputEl.value = 'zzznomatch';
  ctx.applyFilters();
  const noMatchDisplay = emptyStateEl.style.display;
  const noMatchCount = countDisplayEl.textContent;
  const noMatchResetActive = resetBtnEl.classList.contains('is-active');

  // Reset clears filters, restores cards, and hides empty-filter-state
  ctx.resetAllFilters();
  const afterResetDisplay = emptyStateEl.style.display;
  const afterResetCount = countDisplayEl.textContent;
  const afterResetSearch = searchInputEl.value;
  const afterResetActive = resetBtnEl.classList.contains('is-active');

  results[label] = {{
    emptyUnfilteredDisplay,
    emptyUnfilteredResetActive,
    noMatchDisplay,
    noMatchCount,
    noMatchResetActive,
    afterResetDisplay,
    afterResetCount,
    afterResetSearch,
    afterResetActive
  }};
}}

// EOR-specific serialized checkbox counts as an active filter
ctx.currentSet = 'eor';
ctx.currentEorView = 'charts';
populateNonEmpty();
checkboxes['eor-serialized'][1].checked = true;
ctx.applyFilters();
const eorSerNoMatch = {{
  display: emptyStateEl.style.display,
  resetActive: resetBtnEl.classList.contains('is-active'),
  count: countDisplayEl.textContent
}};

process.stdout.write(JSON.stringify({{ results, eorSerNoMatch }}));
"""
        proc = subprocess.run([node_bin], input=driver, capture_output=True, text=True, encoding="utf-8")
        self.assertEqual(proc.returncode, 0, msg=proc.stderr)
        js_res = json.loads(proc.stdout)
        for label, entry in js_res["results"].items():
            with self.subTest(view=label):
                self.assertEqual(entry["emptyUnfilteredDisplay"], "none")
                self.assertFalse(entry["emptyUnfilteredResetActive"])
                self.assertEqual(entry["noMatchDisplay"], "flex")
                self.assertTrue(entry["noMatchCount"].startswith("Showing 0 of "))
                self.assertTrue(entry["noMatchResetActive"])
                self.assertEqual(entry["afterResetDisplay"], "none")
                self.assertTrue(entry["afterResetCount"].startswith("Showing 1 of "))
                self.assertEqual(entry["afterResetSearch"], "")
                self.assertFalse(entry["afterResetActive"])
        self.assertEqual(js_res["eorSerNoMatch"]["display"], "flex")
        self.assertTrue(js_res["eorSerNoMatch"]["resetActive"])
        self.assertTrue(js_res["eorSerNoMatch"]["count"].startswith("Showing 0 of "))

    def test_summary_mode_html_preload_and_node_vm(self):
        from tracker.iconics_html import _DASHBOARD_JS_BODY, _HEADER_HYDRATION_JS, _SET_STATE_JS

        # 1. Verify rendered HTML markup, typography, and preload CSS ordering.
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            cards_file, prices_dir = self._build_eor_fixture(tmp_path)
            col_csv = tmp_path / "col.csv"
            col_csv.write_text(
                "name,expansion,printNumber,finish,totalQtyOwned,notes,tags\n",
                encoding="utf-8",
            )
            out_html = tmp_path / "summary_dashboard.html"
            with patch("tracker.iconics.REPO_ROOT", tmp_path):
                rc, _ = run_iconics_comparison(
                    output_path=str(out_html),
                    collection_path=str(col_csv),
                    cards_path=cards_file,
                    prices_dir=prices_dir,
                    database_path="",
                )
            self.assertEqual(rc, 0)
            html_text = out_html.read_text(encoding="utf-8")
            self.assertIn(
                '<button type="button" id="btn-toggle-cards" class="cards-toggle-btn" onclick="toggleCardsCollapsed()" aria-pressed="false" title="Show section summary stats without card tiles">Summary</button>',
                html_text,
            )
            self.assertIn("initialFilterState.cardsCollapsed", html_text)
            self.assertIn("preload-cards-collapsed", html_text)
            cards_btn_css = html_text.split(".cards-toggle-btn {", 1)[1].split("}", 1)[0]
            self.assertIn("font-family: inherit;", cards_btn_css)
            self.assertLess(
                html_text.index("html.preload-ncb #btn-toggle-cards"),
                html_text.index("html.preload-ncb-table #btn-toggle-cards"),
            )
            self.assertLess(
                html_text.index("html.preload-eor #btn-toggle-cards"),
                html_text.index("html.preload-eor-table #btn-toggle-cards"),
            )
            self.assertLess(
                html_text.index("html.preload-ncb #chart-legend"),
                html_text.index("html.preload-cards-collapsed #chart-legend"),
            )
            self.assertLess(
                html_text.index("html.preload-eor #chart-legend"),
                html_text.index("html.preload-cards-collapsed #chart-legend"),
            )
            self.assertLess(
                html_text.index("html.preload-cards-collapsed #chart-legend"),
                html_text.index("html.preload-hydrating *"),
            )

        # 2. Execute state, hydration, and runtime summary-mode behavior under Node vm.
        node_bin = _require_node(self)
        stats_and_cards_js = (
            "    function applyTierStatsOpen("
            + _DASHBOARD_JS_BODY.split("    function applyTierStatsOpen(", 1)[1].split("    multiselectCategories.forEach", 1)[0]
        )
        persistence_js = (
            "    function readOutgoingControls("
            + _DASHBOARD_JS_BODY.split("    function readOutgoingControls(", 1)[1].split("    function setAnchor(", 1)[0]
        )
        view_nav_js = (
            "    function applyViewDescriptor("
            + _DASHBOARD_JS_BODY.split("    function applyViewDescriptor(", 1)[1].split("    function positionChartTooltip(", 1)[0]
        )
        tile_match_js = (
            "    function tileMatchesFilters("
            + _DASHBOARD_JS_BODY.split("    function tileMatchesFilters(", 1)[1].split("    function sortCardTiles(", 1)[0]
        )
        promo_tbl_js = (
            "    function _applyPromoTableFilters("
            + _DASHBOARD_JS_BODY.split("    function _applyPromoTableFilters(", 1)[1].split("    function onFilterChange(", 1)[0]
        )
        sticky_js = (
            "    function syncTierHeaderStickyBounds("
            + _DASHBOARD_JS_BODY.split("    function syncTierHeaderStickyBounds(", 1)[1].split("    window.addEventListener(", 1)[0]
        )
        init_filters_js = (
            "    function initFilters("
            + _DASHBOARD_JS_BODY.split("    function initFilters(", 1)[1].split("    document.querySelectorAll('.comp-table th.sortable')", 1)[0]
        )

        state_js = json.dumps(_SET_STATE_JS)
        header_js = json.dumps(_HEADER_HYDRATION_JS)
        runtime_js = json.dumps(
            stats_and_cards_js + "\n" + persistence_js + "\n" + view_nav_js + "\n"
            + tile_match_js + "\n" + promo_tbl_js + "\n" + sticky_js + "\n" + init_filters_js
        )
        driver = f"""
const vm = require('vm');

function makeClassList(initial) {{
  const set = new Set(initial || []);
  return {{
    add: (...cls) => cls.forEach(c => set.add(c)),
    remove: (...cls) => cls.forEach(c => set.delete(c)),
    toggle: (c, force) => {{
      const next = force === undefined ? !set.has(c) : Boolean(force);
      if (next) set.add(c); else set.delete(c);
      return next;
    }},
    contains: (c) => set.has(c),
    toArray: () => Array.from(set)
  }};
}}
function makeEl(id, extra) {{
  const attrs = {{}};
  return Object.assign({{
    id, textContent: '', innerHTML: '', value: '', placeholder: '', disabled: false,
    style: {{ display: '' }},
    classList: makeClassList([]),
    previousElementSibling: null, nextElementSibling: null,
    offsetHeight: 120,
    setAttribute: (k, v) => {{ attrs[k] = String(v); }},
    getAttribute: (k) => (k in attrs ? attrs[k] : null),
    removeAttribute: (k) => {{ delete attrs[k]; }},
    getBoundingClientRect: () => ({{ top: 10 }}),
    querySelector: () => null,
    querySelectorAll: () => [],
    getElementsByClassName: () => [],
    appendChild: () => {{}}
  }}, extra || {{}});
}}

// A. _SET_STATE_JS checks
const stateCtx = {{}};
vm.createContext(stateCtx);
vm.runInContext({state_js}, stateCtx);
const fresh = stateCtx.normalizeSavedFilterState(null, true, true);
const truthyState = stateCtx.normalizeSavedFilterState({{ set: 'wnc', cardsCollapsed: 1, filtersBySet: {{ wnc: stateCtx.defaultSetFilters(), ncb: stateCtx.defaultSetFilters(), eor: stateCtx.defaultSetFilters() }} }}, true, true);
const falsyState = stateCtx.normalizeSavedFilterState({{ set: 'wnc', cardsCollapsed: 0, filtersBySet: {{ wnc: stateCtx.defaultSetFilters(), ncb: stateCtx.defaultSetFilters(), eor: stateCtx.defaultSetFilters() }} }}, true, true);
const switchedState = stateCtx.switchSetFilterState(truthyState, 'ncb', truthyState.filtersBySet.wnc, true, true);
const statsToggledState = stateCtx.applySetTierStatsToggle(truthyState, 'wnc', 'IL', false, true, true);

// B. _HEADER_HYDRATION_JS checks
const meta = {{
  totalCardCount: 2, wncRetailCardCount: 2,
  ncbCardCount: 1, ncbChampCardCount: 1, hasNcbChamp: true,
  eorBaseCardCount: 1, eorStampedCardCount: 1, eorSerializedCardCount: 1,
  wncBetaRangeLabel: 'B001 \\u2192 B141', wncRetailRangeLabel: '001 \\u2192 141',
  ncbRangeLabel: '001 \\u2192 001', eorRangeLabel: '004 \\u2192 028'
}};
function runHydration(saved) {{
  const rootClasses = makeClassList(['preload-hydrating', 'preload-header-pending', 'preload-count-pending']);
  const els = {{
    'dashboard-title': makeEl('dashboard-title'),
    'btn-toggle-cards': makeEl('btn-toggle-cards'),
    'meta-snapshots': makeEl('meta-snapshots'),
    'chart-legend': makeEl('chart-legend'),
    'count-display': makeEl('count-display'),
    'search-input': makeEl('search-input'),
    'sort-select': makeEl('sort-select'),
    'btn-reset-filters': makeEl('btn-reset-filters'),
    'cluster-basis': makeEl('cluster-basis'),
    'cluster-low': makeEl('cluster-low'),
    'divider-low': makeEl('divider-low'),
  }};
  const hCtx = {{
    hasNcb: true, hasEor: true, setViewMeta: meta,
    snapshotTemplates: {{ beta: 'b', retail: 'r', ncb: 'n', eor: 'e' }},
    document: {{
      title: '',
      documentElement: {{ classList: rootClasses, style: {{ setProperty: () => {{}} }} }},
      getElementById: (id) => els[id] || null,
      querySelector: () => makeEl('sticky-nav'),
      querySelectorAll: () => []
    }}
  }};
  vm.createContext(hCtx);
  vm.runInContext({state_js}, hCtx);
  hCtx.initialFilterState = hCtx.normalizeSavedFilterState(Object.assign({{
    filtersBySet: {{ wnc: hCtx.defaultSetFilters(), ncb: hCtx.defaultSetFilters(), eor: hCtx.defaultSetFilters() }}
  }}, saved), true, true);
  vm.runInContext({header_js} + "\\nhydrateHeaderControls();", hCtx);
  return {{
    btnDisplay: els['btn-toggle-cards'].style.display,
    btnActive: els['btn-toggle-cards'].classList.contains('active'),
    btnPressed: els['btn-toggle-cards'].getAttribute('aria-pressed'),
    legendDisplay: els['chart-legend'].style.display,
    metaDisplay: els['meta-snapshots'].style.display,
    countPending: rootClasses.contains('preload-count-pending'),
  }};
}}
const hydChartCollapsed = runHydration({{ set: 'wnc', edition: 'beta', cardsCollapsed: true }});
const hydChartExpanded = runHydration({{ set: 'wnc', edition: 'beta', cardsCollapsed: false }});
const hydComp = runHydration({{ set: 'wnc', edition: 'comparison', cardsCollapsed: true }});
const hydNcbTable = runHydration({{ set: 'ncb', ncbView: 'table', cardsCollapsed: true }});
const hydEorTable = runHydration({{ set: 'eor', eorView: 'table', cardsCollapsed: true }});

// C. Full runtime JS checks
const storage = {{}};
const checkboxes = {{
  color: [], type: [],
  rarity: [{{ value: 'IL', checked: false }}, {{ value: 'IO', checked: false }}, {{ value: 'IS', checked: false }}],
  variant: [{{ value: 'NR', checked: false }}, {{ value: 'NRC', checked: false }}],
  'eor-variant': [{{ value: 'unstamped', checked: false }}, {{ value: 'open_regional', checked: false }}],
  'eor-serialized': [{{ value: '0', checked: false }}, {{ value: '1', checked: false }}],
  ownership: [{{ value: 'owned', checked: false }}, {{ value: 'unowned', checked: false }}],
}};
const allCodes = ['IL', 'IO', 'IS', 'NR', 'NRC', 'EOR', 'EOR-STAMPED', 'EOR-SERIALIZED'];
const sectionEls = {{}};
const headerEls = {{}};
const gridEls = {{}};
const statsGroupEls = {{}};
const statsTabEls = {{}};
const statsBoxEls = {{}};
const makeTile = (edition, name, num, rarity, color, type, ownedQty, eorVariant, serialized) => ({{
  style: {{ display: '' }},
  dataset: {{ edition, name, num, rarity, color, type, ownedQty: String(ownedQty), eorVariant: eorVariant || 'unstamped', serialized: serialized || '0' }}
}});
const tilesByCode = {{
  IL: [makeTile('beta', 'smasher', 'B141', 'IL', 'Red', 'Legend', 1)],
  IO: [makeTile('beta', 'panam', 'B101', 'IO', 'Green', 'Unit', 1)],
  IS: [],
  NR: [makeTile('ncb', 'chrome', '001', 'NR', 'Blue', 'Program', 1)],
  NRC: [makeTile('ncb', 'champ', '001', 'NRC', 'Blue', 'Program', 0)],
  EOR: [makeTile('eor', 'industrial', '004', 'EOR', 'Red', 'Program', 1, 'unstamped', '0')],
  'EOR-STAMPED': [makeTile('eor', 'industrial or', '008', 'EOR-STAMPED', 'Red', 'Program', 0, 'open_regional', '0')],
  'EOR-SERIALIZED': [makeTile('eor', 'lucyna', '028', 'EOR-SERIALIZED', 'Blue', 'Legend', 0, 'unstamped', '1')],
}};
allCodes.forEach(code => {{
  sectionEls[code] = makeEl(`section-${{code}}`);
  headerEls[code] = makeEl(`header-${{code}}`, {{ style: {{ display: '', transform: 'translateY(-40px)' }} }});
  gridEls[code] = makeEl(`grid-${{code}}`, {{
    getElementsByClassName: () => tilesByCode[code] || [],
    querySelectorAll: () => tilesByCode[code] || [],
  }});
  statsGroupEls[code] = makeEl(`stats-group-${{code}}`);
  statsTabEls[code] = makeEl(`btn-stats-${{code}}`);
  if (code === 'NR' || code === 'NRC') {{
    statsBoxEls[`stats-ncb-${{code}}`] = makeEl(`stats-ncb-${{code}}`);
  }} else if (code.startsWith('EOR')) {{
    statsBoxEls[`stats-eor-${{code}}`] = makeEl(`stats-eor-${{code}}`);
  }} else {{
    statsBoxEls[`stats-beta-${{code}}`] = makeEl(`stats-beta-${{code}}`);
    statsBoxEls[`stats-retail-${{code}}`] = makeEl(`stats-retail-${{code}}`, {{ style: {{ display: 'none' }} }});
  }}
}});
const btnToggleCards = makeEl('btn-toggle-cards');
const chartLegendEl = makeEl('chart-legend');
const metaEl = makeEl('meta-snapshots');
const searchEl = makeEl('search-input');
const sortEl = makeEl('sort-select', {{ value: 'num-asc', querySelector: () => makeEl('sort-num-opt') }});
const countEl = makeEl('count-display');
const resetBtn = makeEl('btn-reset-filters');
const emptyEl = makeEl('empty-filter-state');
const allEls = {{
  'btn-toggle-cards': btnToggleCards,
  'chart-legend': chartLegendEl,
  'meta-snapshots': metaEl,
  'search-input': searchEl,
  'sort-select': sortEl,
  'count-display': countEl,
  'btn-reset-filters': resetBtn,
  'empty-filter-state': emptyEl,
  'dashboard-title': makeEl('dashboard-title'),
}};
Object.keys(checkboxes).forEach(cat => {{
  allEls[`menu-${{cat}}`] = makeEl(`menu-${{cat}}`, {{
    querySelectorAll: (sel) => sel.includes(':checked') ? checkboxes[cat].filter(b => b.checked) : checkboxes[cat]
  }});
}});
allCodes.forEach(code => {{
  allEls[`section-${{code}}`] = sectionEls[code];
  allEls[`header-${{code}}`] = headerEls[code];
  allEls[`grid-${{code}}`] = gridEls[code];
  allEls[`stats-group-${{code}}`] = statsGroupEls[code];
  allEls[`btn-stats-${{code}}`] = statsTabEls[code];
}});
Object.keys(statsBoxEls).forEach(k => {{ allEls[k] = statsBoxEls[k]; }});

const rRootClasses = makeClassList([]);
const rCtx = {{
  allowNcb: true, allowEor: true, setViewMeta: meta,
  snapshotTemplates: {{ beta: 'b', retail: 'r', ncb: 'n', eor: 'e' }},
  STORAGE_KEY: 'wnc_iconics_filter_state',
  currentSet: 'wnc', currentEdition: 'beta', currentNcbView: 'charts', currentEorView: 'charts',
  currentAnchor: 'acq', currentLowMode: 'current', currentCardsCollapsed: false,
  activePricedSetTier: 'all',
  tierCodes: ['IL', 'IO', 'IS'], ncbSectionCodes: ['NR', 'NRC'], eorSectionCodes: ['EOR', 'EOR-STAMPED', 'EOR-SERIALIZED'],
  multiselectCategories: Object.keys(checkboxes),
  compView: null, ncbTableView: null, eorTableView: null,
  sectionNR: sectionEls.NR, sectionNRC: sectionEls.NRC,
  sectionEOR: sectionEls.EOR, sectionEORStamped: sectionEls['EOR-STAMPED'], sectionEORSerialized: sectionEls['EOR-SERIALIZED'],
  btnComparison: null, btnRetail: null, btnBeta: null, btnNcbCharts: null, btnNcbTable: null, btnEorCharts: null, btnEorTable: null,
  searchInput: searchEl, sortSelect: sortEl, countDisplay: countEl, tooltip: null,
  updateBadge: () => {{}},
  getSelected: (cat) => checkboxes[cat].filter(b => b.checked).map(b => b.value),
  clearTableHeaderSorts: () => {{}},
  setPricedSetTier: () => {{}},
  sortCardTiles: () => {{}},
  syncComparisonOverview: () => {{}},
  syncStickyNavHeight: () => {{}},
  setAnchor: () => {{}},
  setLowMode: () => {{}},
  localStorage: {{ setItem: (k, v) => {{ storage[k] = v; }}, getItem: (k) => storage[k] || null }},
  window: {{ innerWidth: 1200 }},
  document: {{
    title: '',
    documentElement: {{ classList: rRootClasses, style: {{ setProperty: () => {{}} }} }},
    getElementById: (id) => allEls[id] || null,
    querySelector: () => makeEl('sticky-nav'),
    querySelectorAll: (sel) => {{
      if (sel === '.tier-section') return allCodes.map(c => sectionEls[c]);
      if (sel === '.tier-stats-tab') return allCodes.map(c => statsTabEls[c]);
      return [];
    }}
  }}
}};
vm.createContext(rCtx);
vm.runInContext({state_js}, rCtx);
vm.runInContext({header_js}, rCtx);
rCtx.activeSetState = rCtx.normalizeSavedFilterState({{
  set: 'wnc', edition: 'beta', cardsCollapsed: false,
  filtersBySet: {{
    wnc: {{ q: '', o: [], r: [], c: [], t: [], ser: [], s: 'num', b: 'all', statsOpen: {{ IL: false, IO: true }} }},
    ncb: rCtx.defaultSetFilters(),
    eor: rCtx.defaultSetFilters()
  }}
}}, true, true);
vm.runInContext({runtime_js}, rCtx);

// WNC Beta: Rarity IL + IO and Ownership Unowned (all owned -> 0 cards match)
checkboxes.rarity[0].checked = true; // IL
checkboxes.rarity[1].checked = true; // IO
checkboxes.ownership[1].checked = true; // unowned
rCtx.applyStatsOpenForCurrentSet(rCtx.activeSetState.filtersBySet.wnc.statsOpen);
rCtx.applyFilters();
const wncSummaryOff = {{
  ilDisplay: sectionEls.IL.style.display,
  ioDisplay: sectionEls.IO.style.display,
  isDisplay: sectionEls.IS.style.display,
  count: countEl.textContent,
  emptyDisplay: emptyEl.style.display,
  ilStatsDisplay: statsBoxEls['stats-beta-IL'].style.display,
}};

// Toggle Summary ON
rCtx.toggleCardsCollapsed();
const persistedAfterToggleOn = JSON.parse(storage['wnc_iconics_filter_state']);
// Clicking Stats tab while in Summary mode must be a no-op
rCtx.toggleTierStats('IL');
const wncSummaryOn = {{
  ilDisplay: sectionEls.IL.style.display,
  ioDisplay: sectionEls.IO.style.display,
  isDisplay: sectionEls.IS.style.display,
  ilCollapsedClass: sectionEls.IL.classList.contains('is-cards-collapsed'),
  ilStatsTabDisabled: statsTabEls.IL.disabled,
  ilStatsTabAriaDisabled: statsTabEls.IL.getAttribute('aria-disabled'),
  ilStatsDisplay: statsBoxEls['stats-beta-IL'].style.display,
  ilHeaderTransform: headerEls.IL.style.transform,
  legendDisplay: chartLegendEl.style.display,
  btnActive: btnToggleCards.classList.contains('active'),
  btnPressed: btnToggleCards.getAttribute('aria-pressed'),
  count: countEl.textContent,
  emptyDisplay: emptyEl.style.display,
  resetActive: resetBtn.classList.contains('is-active'),
  savedIlStatsOpen: rCtx.activeSetState.filtersBySet.wnc.statsOpen.IL,
  savedCardsCollapsed: persistedAfterToggleOn.cardsCollapsed,
  unownedStillChecked: checkboxes.ownership[1].checked,
}};

// Switch to NCB S1 while Summary is ON
rCtx.setActiveSet('ncb', true);
checkboxes.variant[0].checked = true; // NR
checkboxes.ownership[1].checked = true; // unowned (0 match in NR)
rCtx.applyFilters();
const ncbSummaryOn = {{
  cardsCollapsedAfterSwitch: rCtx.activeSetState.cardsCollapsed,
  nrDisplay: sectionEls.NR.style.display,
  nrcDisplay: sectionEls.NRC.style.display,
  count: countEl.textContent,
  emptyDisplay: emptyEl.style.display,
}};

// Switch to EOR S1 with incompatible section-level filters (open_regional + serialized=1)
rCtx.setActiveSet('eor', true);
checkboxes['eor-variant'][1].checked = true; // open_regional
checkboxes['eor-serialized'][1].checked = true; // serialized=1
rCtx.applyFilters();
const eorZeroSections = {{
  count: countEl.textContent,
  emptyDisplay: emptyEl.style.display,
  eorDisplay: sectionEls.EOR.style.display,
  stampedDisplay: sectionEls['EOR-STAMPED'].style.display,
  serializedDisplay: sectionEls['EOR-SERIALIZED'].style.display,
}};

// Reset clears filters while preserving Summary mode
rCtx.resetAllFilters();
const afterResetInSummary = {{
  cardsCollapsed: rCtx.currentCardsCollapsed,
  count: countEl.textContent,
  emptyDisplay: emptyEl.style.display,
}};

// Switch back to WNC and exit Summary mode -> restores saved statsOpen (IL: false, IO: true)
rCtx.setActiveSet('wnc', true);
rCtx.toggleCardsCollapsed();
const wncAfterExit = {{
  cardsCollapsed: rCtx.currentCardsCollapsed,
  ilCollapsedClass: sectionEls.IL.classList.contains('is-cards-collapsed'),
  ilStatsTabDisabled: statsTabEls.IL.disabled,
  ilStatsTabAriaDisabled: statsTabEls.IL.getAttribute('aria-disabled'),
  ilStatsDisplay: statsBoxEls['stats-beta-IL'].style.display,
  ioStatsDisplay: statsBoxEls['stats-beta-IO'].style.display,
  legendDisplay: chartLegendEl.style.display,
  count: countEl.textContent,
  emptyDisplay: emptyEl.style.display,
}};

// Reload path: initFilters() restores saved cardsCollapsed: true and clears preload classes
storage['wnc_iconics_filter_state'] = JSON.stringify({{
  set: 'wnc',
  edition: 'beta',
  ncbView: 'charts',
  eorView: 'charts',
  anchor: 'acq',
  lowMode: 'current',
  cardsCollapsed: true,
  filtersBySet: {{
    wnc: {{ q: '', o: ['unowned'], r: ['IL', 'IO'], c: [], t: [], ser: [], s: 'num', b: 'all', statsOpen: {{ IL: false, IO: true }} }},
    ncb: rCtx.defaultSetFilters(),
    eor: rCtx.defaultSetFilters()
  }}
}});
rCtx.currentCardsCollapsed = false;
sectionEls.IL.classList.remove('is-cards-collapsed');
sectionEls.IO.classList.remove('is-cards-collapsed');
btnToggleCards.classList.remove('active');
btnToggleCards.setAttribute('aria-pressed', 'false');
chartLegendEl.style.display = 'flex';
rRootClasses.add('preload-hydrating', 'preload-cards-collapsed', 'preload-header-pending', 'preload-count-pending');
rCtx.initFilters();
const reloadedSummary = {{
  currentCardsCollapsed: rCtx.currentCardsCollapsed,
  btnActive: btnToggleCards.classList.contains('active'),
  btnPressed: btnToggleCards.getAttribute('aria-pressed'),
  legendDisplay: chartLegendEl.style.display,
  ilCollapsedClass: sectionEls.IL.classList.contains('is-cards-collapsed'),
  ioCollapsedClass: sectionEls.IO.classList.contains('is-cards-collapsed'),
  ilDisplay: sectionEls.IL.style.display,
  ioDisplay: sectionEls.IO.style.display,
  isDisplay: sectionEls.IS.style.display,
  ilStatsTabDisabled: statsTabEls.IL.disabled,
  ilStatsDisplay: statsBoxEls['stats-beta-IL'].style.display,
  count: countEl.textContent,
  emptyDisplay: emptyEl.style.display,
  rootClasses: rRootClasses.toArray(),
}};

process.stdout.write(JSON.stringify({{
  freshCc: fresh.cardsCollapsed,
  truthyCc: truthyState.cardsCollapsed,
  falsyCc: falsyState.cardsCollapsed,
  switchedCc: switchedState.cardsCollapsed,
  statsToggledCc: statsToggledState.cardsCollapsed,
  hydChartCollapsed, hydChartExpanded, hydComp, hydNcbTable, hydEorTable,
  wncSummaryOff, wncSummaryOn, ncbSummaryOn, eorZeroSections, afterResetInSummary, wncAfterExit, reloadedSummary
}}));
"""
        proc = subprocess.run([node_bin], input=driver, capture_output=True, text=True, encoding="utf-8")
        self.assertEqual(proc.returncode, 0, msg=proc.stderr)
        res = json.loads(proc.stdout)

        # State assertions
        self.assertFalse(res["freshCc"])
        self.assertTrue(res["truthyCc"])
        self.assertFalse(res["falsyCc"])
        self.assertTrue(res["switchedCc"])
        self.assertTrue(res["statsToggledCc"])

        # Hydration assertions
        self.assertEqual(res["hydChartCollapsed"], {
            "btnDisplay": "inline-flex", "btnActive": True, "btnPressed": "true",
            "legendDisplay": "none", "metaDisplay": "block", "countPending": True,
        })
        self.assertEqual(res["hydChartExpanded"], {
            "btnDisplay": "inline-flex", "btnActive": False, "btnPressed": "false",
            "legendDisplay": "flex", "metaDisplay": "block", "countPending": False,
        })
        self.assertEqual(res["hydComp"]["btnDisplay"], "none")
        self.assertEqual(res["hydNcbTable"]["btnDisplay"], "none")
        self.assertEqual(res["hydEorTable"]["btnDisplay"], "none")

        # Runtime assertions
        self.assertEqual(res["wncSummaryOff"]["ilDisplay"], "none")
        self.assertEqual(res["wncSummaryOff"]["ioDisplay"], "none")
        self.assertEqual(res["wncSummaryOff"]["emptyDisplay"], "flex")
        self.assertEqual(res["wncSummaryOff"]["count"], "Showing 0 of 2 cards")
        self.assertEqual(res["wncSummaryOff"]["ilStatsDisplay"], "none")

        on = res["wncSummaryOn"]
        self.assertEqual(on["ilDisplay"], "block")
        self.assertEqual(on["ioDisplay"], "block")
        self.assertEqual(on["isDisplay"], "none")
        self.assertTrue(on["ilCollapsedClass"])
        self.assertTrue(on["ilStatsTabDisabled"])
        self.assertEqual(on["ilStatsTabAriaDisabled"], "true")
        self.assertEqual(on["ilStatsDisplay"], "flex")
        self.assertEqual(on["ilHeaderTransform"], "")
        self.assertEqual(on["legendDisplay"], "none")
        self.assertTrue(on["btnActive"])
        self.assertEqual(on["btnPressed"], "true")
        self.assertEqual(on["count"], "Showing 2 of 2 sections")
        self.assertEqual(on["emptyDisplay"], "none")
        self.assertTrue(on["resetActive"])
        self.assertFalse(on["savedIlStatsOpen"])
        self.assertTrue(on["savedCardsCollapsed"])
        self.assertTrue(on["unownedStillChecked"])

        self.assertTrue(res["ncbSummaryOn"]["cardsCollapsedAfterSwitch"])
        self.assertEqual(res["ncbSummaryOn"]["nrDisplay"], "block")
        self.assertEqual(res["ncbSummaryOn"]["nrcDisplay"], "none")
        self.assertEqual(res["ncbSummaryOn"]["count"], "Showing 1 of 2 sections")
        self.assertEqual(res["ncbSummaryOn"]["emptyDisplay"], "none")

        self.assertEqual(res["eorZeroSections"]["count"], "Showing 0 of 3 sections")
        self.assertEqual(res["eorZeroSections"]["emptyDisplay"], "flex")
        self.assertEqual(res["eorZeroSections"]["eorDisplay"], "none")
        self.assertEqual(res["eorZeroSections"]["stampedDisplay"], "none")
        self.assertEqual(res["eorZeroSections"]["serializedDisplay"], "none")

        self.assertTrue(res["afterResetInSummary"]["cardsCollapsed"])
        self.assertEqual(res["afterResetInSummary"]["count"], "Showing 3 of 3 sections")
        self.assertEqual(res["afterResetInSummary"]["emptyDisplay"], "none")

        ex = res["wncAfterExit"]
        self.assertFalse(ex["cardsCollapsed"])
        self.assertFalse(ex["ilCollapsedClass"])
        self.assertFalse(ex["ilStatsTabDisabled"])
        self.assertIsNone(ex["ilStatsTabAriaDisabled"])
        self.assertEqual(ex["ilStatsDisplay"], "none")
        self.assertEqual(ex["ioStatsDisplay"], "flex")
        self.assertEqual(ex["legendDisplay"], "flex")
        self.assertEqual(ex["count"], "Showing 0 of 2 cards")
        self.assertEqual(ex["emptyDisplay"], "flex")

        rl = res["reloadedSummary"]
        self.assertTrue(rl["currentCardsCollapsed"])
        self.assertTrue(rl["btnActive"])
        self.assertEqual(rl["btnPressed"], "true")
        self.assertEqual(rl["legendDisplay"], "none")
        self.assertTrue(rl["ilCollapsedClass"])
        self.assertTrue(rl["ioCollapsedClass"])
        self.assertEqual(rl["ilDisplay"], "block")
        self.assertEqual(rl["ioDisplay"], "block")
        self.assertEqual(rl["isDisplay"], "none")
        self.assertTrue(rl["ilStatsTabDisabled"])
        self.assertEqual(rl["ilStatsDisplay"], "flex")
        self.assertEqual(rl["count"], "Showing 2 of 2 sections")
        self.assertEqual(rl["emptyDisplay"], "none")
        self.assertNotIn("preload-cards-collapsed", rl["rootClasses"])
        self.assertNotIn("preload-count-pending", rl["rootClasses"])
        self.assertNotIn("preload-header-pending", rl["rootClasses"])
        self.assertNotIn("preload-hydrating", rl["rootClasses"])

    def test_preload_content_hiding_loading_indicator_and_finally_cleanup(self):
        from tracker.iconics_html import _DASHBOARD_JS_BODY, _SET_STATE_JS

        # 1. Verify rendered HTML structure, CSS delay, reduced-motion guard, and head trigger.
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            cards_file, prices_dir = self._build_eor_fixture(tmp_path)
            col_csv = tmp_path / "col.csv"
            col_csv.write_text(
                "name,expansion,printNumber,finish,totalQtyOwned,notes,tags\n",
                encoding="utf-8",
            )
            out_html = tmp_path / "preload_content_dashboard.html"
            with patch("tracker.iconics.REPO_ROOT", tmp_path):
                rc, _ = run_iconics_comparison(
                    output_path=str(out_html),
                    collection_path=str(col_csv),
                    cards_path=cards_file,
                    prices_dir=prices_dir,
                    database_path="",
                )
            self.assertEqual(rc, 0)
            html_text = out_html.read_text(encoding="utf-8")

            head_end = html_text.index("</head>")
            header_end = html_text.index("</header>")
            loading_idx = html_text.index('id="filter-loading-state"')
            hydrate_idx = html_text.index("hydrateHeaderControls();")
            main_open = html_text.index('<main id="dashboard-content">')
            first_section = html_text.index('id="section-IL"')
            empty_idx = html_text.index('id="empty-filter-state"')
            main_close = html_text.index("</main>")
            tooltip_idx = html_text.index('id="chart-tooltip"')

            self.assertGreater(loading_idx, header_end)
            self.assertLess(loading_idx, hydrate_idx)
            self.assertLess(hydrate_idx, main_open)
            self.assertLess(main_open, first_section)
            self.assertLess(empty_idx, main_close)
            self.assertLess(main_close, tooltip_idx)

            head_html = html_text[:head_end]
            self.assertIn("shouldPreloadHideContent(initialFilterState)", head_html)
            self.assertIn("html.preload-content-pending #dashboard-content", head_html)
            self.assertIn("html.preload-content-pending #filter-loading-state", head_html)
            self.assertIn("animation: filter-loading-reveal 150ms ease 250ms forwards;", head_html)
            self.assertIn("@media (prefers-reduced-motion: reduce)", head_html)
            self.assertIn("html.preload-content-pending .filter-loading-spinner", head_html)

        # 2. Verify shouldPreloadHideContent, syncTierHeaderStickyBounds guard, and initFilters finally under Node vm.
        node_bin = _require_node(self)
        init_filters_js = (
            "    function initFilters("
            + _DASHBOARD_JS_BODY.split("    function initFilters(", 1)[1].split("    document.querySelectorAll('.comp-table th.sortable')", 1)[0]
        )
        sticky_js = (
            "    function syncTierHeaderStickyBounds("
            + _DASHBOARD_JS_BODY.split("    function syncTierHeaderStickyBounds(", 1)[1].split("    window.addEventListener(", 1)[0]
        )
        state_js = json.dumps(_SET_STATE_JS)
        runtime_js = json.dumps(init_filters_js + "\n" + sticky_js)

        driver = f"""
const vm = require('vm');

const stateCtx = {{}};
vm.createContext(stateCtx);
vm.runInContext({state_js}, stateCtx);
const def = () => stateCtx.defaultSetFilters();
const mkState = (overrides, filterOverrides) => {{
  const set = (overrides && overrides.set) || 'wnc';
  const fbs = {{ wnc: def(), ncb: def(), eor: def() }};
  if (filterOverrides) fbs[set] = Object.assign(def(), filterOverrides);
  return Object.assign({{
    set: 'wnc', edition: 'beta', ncbView: 'charts', eorView: 'charts',
    anchor: 'acq', lowMode: 'current', cardsCollapsed: false, filtersBySet: fbs
  }}, overrides || {{}});
}};

const predicate = {{
  nullState: stateCtx.shouldPreloadHideContent(null),
  wncBetaDefault: stateCtx.shouldPreloadHideContent(mkState({{}})),
  wncBetaLifetime: stateCtx.shouldPreloadHideContent(mkState({{ anchor: 'lifetime' }})),
  wncRetailDefault: stateCtx.shouldPreloadHideContent(mkState({{ edition: 'retail' }})),
  wncCompDefault: stateCtx.shouldPreloadHideContent(mkState({{ edition: 'comparison' }})),
  ncbChartsDefault: stateCtx.shouldPreloadHideContent(mkState({{ set: 'ncb', ncbView: 'charts' }})),
  ncbTableDefault: stateCtx.shouldPreloadHideContent(mkState({{ set: 'ncb', ncbView: 'table' }})),
  eorChartsDefault: stateCtx.shouldPreloadHideContent(mkState({{ set: 'eor', eorView: 'charts' }})),
  eorTableDefault: stateCtx.shouldPreloadHideContent(mkState({{ set: 'eor', eorView: 'table' }})),
  whitespaceQ: stateCtx.shouldPreloadHideContent(mkState({{}}, {{ q: '   ' }})),
  numAscSort: stateCtx.shouldPreloadHideContent(mkState({{}}, {{ s: 'num-asc' }})),
  nonCompTierPill: stateCtx.shouldPreloadHideContent(mkState({{ edition: 'beta' }}, {{ b: 'IL' }})),
  activeQ: stateCtx.shouldPreloadHideContent(mkState({{}}, {{ q: 'Panam' }})),
  activeO: stateCtx.shouldPreloadHideContent(mkState({{}}, {{ o: ['owned'] }})),
  activeR: stateCtx.shouldPreloadHideContent(mkState({{}}, {{ r: ['IL'] }})),
  activeC: stateCtx.shouldPreloadHideContent(mkState({{}}, {{ c: ['Red'] }})),
  activeT: stateCtx.shouldPreloadHideContent(mkState({{}}, {{ t: ['Unit'] }})),
  activeEorSer: stateCtx.shouldPreloadHideContent(mkState({{ set: 'eor' }}, {{ ser: ['1'] }})),
  nonDefaultSort: stateCtx.shouldPreloadHideContent(mkState({{}}, {{ s: 'price-desc' }})),
  compTierPill: stateCtx.shouldPreloadHideContent(mkState({{ edition: 'comparison' }}, {{ b: 'IL' }})),
  lowAllNoFilters: stateCtx.shouldPreloadHideContent({{ set: 'wnc', edition: 'beta', anchor: 'acq', lowMode: 'all', cardsCollapsed: false }}),
  lowHideNoFilters: stateCtx.shouldPreloadHideContent({{ set: 'eor', eorView: 'charts', anchor: 'acq', lowMode: 'hide', cardsCollapsed: false }}),
  anchorL7dNoFilters: stateCtx.shouldPreloadHideContent({{ set: 'ncb', ncbView: 'charts', anchor: 'l7d', lowMode: 'current', cardsCollapsed: false }}),
  lowAllOnComp: stateCtx.shouldPreloadHideContent(mkState({{ edition: 'comparison', lowMode: 'all', anchor: 'l7d' }})),
  lowAllOnNcbTable: stateCtx.shouldPreloadHideContent(mkState({{ set: 'ncb', ncbView: 'table', lowMode: 'hide', anchor: 'l7d' }})),
  lowAllOnEorTable: stateCtx.shouldPreloadHideContent(mkState({{ set: 'eor', eorView: 'table', lowMode: 'all', anchor: 'l7d' }})),
  summaryCardOnly: stateCtx.shouldPreloadHideContent(mkState({{ cardsCollapsed: true, lowMode: 'all', anchor: 'l7d' }}, {{ q: 'x', c: ['Red'], t: ['Unit'], o: ['owned'], s: 'price-desc' }})),
  summaryRarityFilter: stateCtx.shouldPreloadHideContent(mkState({{ cardsCollapsed: true }}, {{ r: ['IL'] }})),
  summaryEorSerFilter: stateCtx.shouldPreloadHideContent(mkState({{ set: 'eor', cardsCollapsed: true }}, {{ ser: ['1'] }})),
  summaryMissingFbs: stateCtx.shouldPreloadHideContent({{ set: 'wnc', edition: 'beta', cardsCollapsed: true, lowMode: 'all', anchor: 'l7d' }}),
}};

function makeClassList(initial) {{
  const set = new Set(initial || []);
  return {{
    add: (...cls) => cls.forEach(c => set.add(c)),
    remove: (...cls) => cls.forEach(c => set.delete(c)),
    contains: (c) => set.has(c),
    toArray: () => Array.from(set).sort()
  }};
}}

function runInitScenario(opts) {{
  const rootClasses = makeClassList([
    'preload-comparison', 'preload-retail', 'preload-ncb', 'preload-ncb-table',
    'preload-eor', 'preload-eor-table', 'preload-anchor-lifetime', 'preload-anchor-l7d',
    'preload-cards-collapsed', 'preload-header-pending', 'preload-count-pending',
    'preload-content-pending', 'preload-hydrating'
  ]);
  const headers = {{
    IL: {{ style: {{ transform: 'translateY(-30px)' }}, offsetHeight: 0 }},
    IO: {{ style: {{ transform: '' }}, offsetHeight: 0 }},
  }};
  const cardState = {{ top: 0 }};
  const hiddenCard = {{ style: {{ display: 'flex' }}, getBoundingClientRect: () => ({{ top: cardState.top }}) }};
  const grids = {{
    IL: {{ querySelectorAll: () => [hiddenCard] }},
    IO: {{ querySelectorAll: () => [hiddenCard] }},
  }};
  const nav = {{ offsetHeight: 120 }};
  const syncEvents = [];

  const ctx = {{
    allowNcb: true,
    allowEor: true,
    tierCodes: ['IL', 'IO'],
    ncbSectionCodes: [],
    eorSectionCodes: [],
    activeSetState: null,
    currentSet: 'wnc',
    currentEdition: 'beta',
    currentNcbView: 'charts',
    currentEorView: 'charts',
    currentAnchor: 'acq',
    currentLowMode: 'current',
    currentCardsCollapsed: false,
    document: {{
      documentElement: {{ classList: rootClasses, offsetHeight: 0 }},
      getElementById: (id) => {{
        if (id.startsWith('header-')) return headers[id.slice(7)] || null;
        if (id.startsWith('grid-')) return grids[id.slice(5)] || null;
        return null;
      }},
      querySelector: (sel) => sel === '.sticky-nav' ? nav : null,
    }},
    loadState: opts.loadState,
    applyControlsFromFilterObj: () => {{}},
    applyCardsCollapsedDom: () => {{}},
    setActiveSet: () => {{
      // Mirror startup call while preload-content-pending is still active.
      ctx.syncTierHeaderStickyBounds();
    }},
    setAnchor: () => {{}},
    setLowMode: () => {{}},
    applyLowModeControls: () => {{}},
    syncStickyNavHeight: () => {{
      const contentPending = rootClasses.contains('preload-content-pending');
      syncEvents.push({{
        contentPendingAtSync: contentPending,
        hydratingAtSync: rootClasses.contains('preload-hydrating'),
      }});
      if (!contentPending) {{
        // Simulate revealed layout geometry once #dashboard-content is visible.
        cardState.top = 300;
        headers.IL.offsetHeight = 64;
        headers.IO.offsetHeight = 64;
      }}
      if (opts.throwInSync) throw new Error('sync_boom');
      ctx.syncTierHeaderStickyBounds();
    }},
  }};
  vm.createContext(ctx);
  vm.runInContext({state_js}, ctx);
  vm.runInContext({runtime_js}, ctx);

  // Explicit guard check while preload-content-pending is still set.
  ctx.syncTierHeaderStickyBounds();
  const transformWhilePending = {{ IL: headers.IL.style.transform, IO: headers.IO.style.transform }};

  let caught = null;
  try {{
    ctx.initFilters();
  }} catch (err) {{
    caught = err ? err.message : 'unknown';
  }}
  return {{
    caught,
    transformWhilePending,
    transformAfter: {{ IL: headers.IL.style.transform, IO: headers.IO.style.transform }},
    syncEvents,
    rootClasses: rootClasses.toArray(),
  }};
}}

const normal = runInitScenario({{
  loadState: () => ({{ set: 'wnc', edition: 'beta', anchor: 'l7d', lowMode: 'all' }}),
  throwInSync: false,
}});
const faultLoad = runInitScenario({{
  loadState: () => {{ throw new Error('load_boom'); }},
  throwInSync: false,
}});
const faultBoth = runInitScenario({{
  loadState: () => {{ throw new Error('orig_boom'); }},
  throwInSync: true,
}});

process.stdout.write(JSON.stringify({{ predicate, normal, faultLoad, faultBoth }}));
"""
        proc = subprocess.run(
            [node_bin],
            input=driver,
            capture_output=True,
            text=True,
            check=True,
            timeout=15,
        )
        res = json.loads(proc.stdout)
        p = res["predicate"]
        for key in (
            "nullState",
            "wncBetaDefault",
            "wncBetaLifetime",
            "wncRetailDefault",
            "wncCompDefault",
            "ncbChartsDefault",
            "ncbTableDefault",
            "eorChartsDefault",
            "eorTableDefault",
            "whitespaceQ",
            "numAscSort",
            "nonCompTierPill",
            "lowAllOnComp",
            "lowAllOnNcbTable",
            "lowAllOnEorTable",
            "summaryCardOnly",
            "summaryMissingFbs",
        ):
            self.assertFalse(p[key], f"Expected false for {key}")
        for key in (
            "activeQ",
            "activeO",
            "activeR",
            "activeC",
            "activeT",
            "activeEorSer",
            "nonDefaultSort",
            "compTierPill",
            "lowAllNoFilters",
            "lowHideNoFilters",
            "anchorL7dNoFilters",
            "summaryRarityFilter",
            "summaryEorSerFilter",
        ):
            self.assertTrue(p[key], f"Expected true for {key}")

        normal = res["normal"]
        self.assertIsNone(normal["caught"])
        self.assertEqual(normal["transformWhilePending"], {"IL": "", "IO": ""})
        self.assertEqual(normal["rootClasses"], [])
        self.assertEqual(normal["syncEvents"], [{"contentPendingAtSync": False, "hydratingAtSync": True}])
        self.assertEqual(normal["transformAfter"], {"IL": "", "IO": ""})

        fault_load = res["faultLoad"]
        self.assertEqual(fault_load["caught"], "load_boom")
        self.assertEqual(fault_load["rootClasses"], [])
        self.assertEqual(fault_load["syncEvents"], [{"contentPendingAtSync": False, "hydratingAtSync": True}])

        fault_both = res["faultBoth"]
        self.assertEqual(fault_both["caught"], "orig_boom")
        self.assertEqual(fault_both["rootClasses"], [])
        self.assertEqual(fault_both["syncEvents"], [{"contentPendingAtSync": False, "hydratingAtSync": True}])


if __name__ == "__main__":
    unittest.main()
