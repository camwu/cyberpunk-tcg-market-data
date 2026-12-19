"""
Automated unit tests for collection CSV schema and data integrity validation.
"""

import io
import os
import tempfile
import unittest
from contextlib import redirect_stderr
from pathlib import Path

from tracker.validation import (
    parse_multi_lot_notes,
    parse_multi_lot_notes_with_variants,
    resolve_lots_with_tags_and_notes,
    validate_collection_file,
    validate_sealed_file,
    format_validation_report,
    _parse_and_validate_row,
    _resolve_row_lots,
    DuplicateTracker,
    LotResolutionResult,
)


class TestCollectionValidation(unittest.TestCase):

    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.test_dir = Path(self.temp_dir.name)

    def tearDown(self):
        self.temp_dir.cleanup()

    def _create_csv(self, filename: str, content: str) -> str:
        file_path = self.test_dir / filename
        file_path.write_text(content.strip(), encoding="utf-8")
        return str(file_path)

    def test_valid_collection_csv(self):
        csv_content = """name,expansion,printNumber,finish,totalQtyOwned,price
V - Corporate Exile,Box Toppers,006,Standard,2,45.00
Jackie Welles,Promos,005,Foil,1,120.50
"""
        path = self._create_csv("valid.csv", csv_content)
        is_valid, errors, rows = validate_collection_file(path)

        self.assertTrue(is_valid)
        self.assertEqual(len(errors), 0)
        self.assertEqual(len(rows), 2)
        self.assertEqual(rows[0]["name"], "V - Corporate Exile")
        self.assertEqual(rows[0]["expansion"], "Box Toppers")
        self.assertEqual(rows[0]["printNumber"], "006")
        self.assertEqual(rows[0]["finish"], "Standard")
        self.assertEqual(rows[0]["totalQtyOwned"], 2)
        self.assertEqual(rows[0]["price"], 45.0)

        self.assertEqual(rows[1]["name"], "Jackie Welles")
        self.assertEqual(rows[1]["expansion"], "Promos")
        self.assertEqual(rows[1]["printNumber"], "005")
        self.assertEqual(rows[1]["finish"], "Foil")
        self.assertEqual(rows[1]["totalQtyOwned"], 1)
        self.assertEqual(rows[1]["price"], 120.5)

    def test_whitespace_in_headers(self):
        csv_content = """  name  , expansion , printNumber ,  finish  , totalQtyOwned , price 
V - Corporate Exile,Box Toppers,006,Standard,2,45.00
"""
        path = self._create_csv("whitespace_headers.csv", csv_content)
        is_valid, errors, rows = validate_collection_file(path)

        self.assertTrue(is_valid)
        self.assertEqual(len(errors), 0)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["name"], "V - Corporate Exile")
        self.assertEqual(rows[0]["expansion"], "Box Toppers")
        self.assertEqual(rows[0]["printNumber"], "006")
        self.assertEqual(rows[0]["finish"], "Standard")
        self.assertEqual(rows[0]["totalQtyOwned"], 2)
        self.assertEqual(rows[0]["price"], 45.0)

    def test_finish_normalization(self):
        csv_content = """name,expansion,printNumber,finish,totalQtyOwned
V,Promo,001,Normal,1
Jackie,Promo,002,foil,1
Viktor,Promo,003,standard,1
"""
        path = self._create_csv("normalize.csv", csv_content)
        is_valid, errors, rows = validate_collection_file(path)

        self.assertTrue(is_valid)
        self.assertEqual(len(errors), 0)
        self.assertEqual(rows[0]["finish"], "Standard")
        self.assertEqual(rows[1]["finish"], "Foil")
        self.assertEqual(rows[2]["finish"], "Standard")

    def test_invalid_finish(self):
        csv_content = """name,expansion,printNumber,finish,totalQtyOwned
V,Promo,001,Matte,1
Jackie,Promo,002,,1
"""
        path = self._create_csv("invalid_finish.csv", csv_content)
        is_valid, errors, rows = validate_collection_file(path)

        self.assertFalse(is_valid)
        self.assertEqual(len(rows), 0)
        self.assertTrue(any("must be 'Standard' or 'Foil'" in err and "'V' (001)" in err for err in errors))
        self.assertTrue(any("'finish' is empty for 'Jackie' (002)" in err for err in errors))

    def test_missing_required_columns(self):
        csv_content = """name,printNumber,finish,totalQtyOwned
V,001,Standard,1
"""
        path = self._create_csv("missing_cols.csv", csv_content)
        is_valid, errors, rows = validate_collection_file(path)

        self.assertFalse(is_valid)
        self.assertEqual(len(rows), 0)
        self.assertTrue(any("Missing required columns" in err and "expansion" in err for err in errors))

    def test_invalid_quantity(self):
        csv_content = """name,expansion,printNumber,finish,totalQtyOwned
V,Promo,001,Standard,0
Jackie,Promo,002,Standard,-3
Viktor,Promo,003,Standard,many
"""
        path = self._create_csv("invalid_qty.csv", csv_content)
        is_valid, errors, rows = validate_collection_file(path)

        self.assertFalse(is_valid)
        self.assertEqual(len(rows), 0)
        self.assertTrue(any("must be at least 1" in err and "'V' (001)" in err for err in errors))
        self.assertTrue(any("must be at least 1" in err and "'Jackie' (002)" in err for err in errors))
        self.assertTrue(any("must be an integer" in err and "'Viktor' (003)" in err for err in errors))

    def test_invalid_price(self):
        csv_content = """name,expansion,printNumber,finish,totalQtyOwned,price
V,Promo,001,Standard,1,-10.0
Jackie,Promo,002,Standard,1,expensive
"""
        path = self._create_csv("invalid_price.csv", csv_content)
        is_valid, errors, rows = validate_collection_file(path)

        self.assertFalse(is_valid)
        self.assertEqual(len(rows), 0)
        self.assertTrue(any("must be non-negative" in err and "'V' (001)" in err for err in errors))
        self.assertTrue(any("must be a valid number" in err and "'Jackie' (002)" in err for err in errors))

    def test_empty_and_nonexistent_file(self):
        empty_path = self._create_csv("empty.csv", "")
        is_valid_empty, errors_empty, rows_empty = validate_collection_file(empty_path)
        self.assertFalse(is_valid_empty)
        self.assertTrue(any("empty or missing header" in err for err in errors_empty))

        is_valid_missing, errors_missing, rows_missing = validate_collection_file("nonexistent.csv")
        self.assertFalse(is_valid_missing)
        self.assertTrue(any("not found" in err for err in errors_missing))

        is_valid_dir, errors_dir, rows_dir = validate_collection_file(str(self.test_dir))
        self.assertFalse(is_valid_dir)
        self.assertTrue(any("found a directory" in err for err in errors_dir))

    def test_valid_sealed_csv(self):
        csv_content = """productId,name,expansion,totalQtyOwned,price,acquisitionDate
714346,Welcome to Night City - Beta Booster Box,Welcome to Night City - Beta,1,216.08,2026-09-11
"""
        path = self._create_csv("valid_sealed.csv", csv_content)
        is_valid, errors, rows = validate_sealed_file(path)

        self.assertTrue(is_valid)
        self.assertEqual(len(errors), 0)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["productId"], 714346)
        self.assertEqual(rows[0]["name"], "Welcome to Night City - Beta Booster Box")
        self.assertEqual(rows[0]["expansion"], "Welcome to Night City - Beta")
        self.assertEqual(rows[0]["totalQtyOwned"], 1)
        self.assertEqual(rows[0]["price"], 216.08)
        self.assertEqual(rows[0]["acquisitionDate"], "2026-09-11")
        self.assertEqual(rows[0]["item_type"], "Sealed")

    def test_missing_sealed_columns(self):
        csv_content = """productId,name,expansion,totalQtyOwned,price
714346,Welcome to Night City - Beta Booster Box,Welcome to Night City - Beta,1,216.08
"""
        path = self._create_csv("missing_cols_sealed.csv", csv_content)
        is_valid, errors, rows = validate_sealed_file(path)

        self.assertFalse(is_valid)
        self.assertEqual(len(rows), 0)
        self.assertTrue(any("acquisitionDate" in err for err in errors))

    def test_invalid_sealed_fields(self):
        csv_content = """productId,name,expansion,totalQtyOwned,price,acquisitionDate
invalid_id,,Welcome to Night City,0,-5.00,not-a-date
"""
        path = self._create_csv("invalid_sealed.csv", csv_content)
        is_valid, errors, rows = validate_sealed_file(path)

        self.assertFalse(is_valid)
        self.assertTrue(any("must be an integer" in err for err in errors))
        self.assertTrue(any("'name' is empty" in err for err in errors))
        self.assertTrue(any("must be at least 1" in err for err in errors))
        self.assertTrue(any("must be non-negative" in err for err in errors))
        self.assertTrue(any("YYYY-MM-DD" in err for err in errors))

    def test_duplicate_sealed_lot_rejected(self):
        csv_content = """productId,name,expansion,totalQtyOwned,price,acquisitionDate
714346,Welcome to Night City - Beta Booster Box,Welcome to Night City - Beta,1,216.08,2026-09-11
714346,Welcome to Night City - Beta Booster Box,Welcome to Night City - Beta,1,220.00,2026-09-11
"""
        path = self._create_csv("duplicate_lot_sealed.csv", csv_content)
        is_valid, errors, rows = validate_sealed_file(path)

        self.assertFalse(is_valid)
        self.assertTrue(any("Duplicate sealed lot" in err for err in errors))

    def test_empty_sealed_csv_with_headers_is_valid(self):
        csv_content = """productId,name,expansion,totalQtyOwned,price,acquisitionDate\n"""
        path = self._create_csv("empty_sealed_headers.csv", csv_content)
        is_valid, errors, rows = validate_sealed_file(path)

        self.assertTrue(is_valid)
        self.assertEqual(len(errors), 0)
        self.assertEqual(len(rows), 0)

    def test_unified_collection_with_sealed_product(self):
        csv_content = """name,expansion,printNumber,finish,totalQtyOwned,price,notes
MaxTac Suppression Team,Welcome to Night City - Beta,B050,Standard,1,0.20,2026-09-02
Welcome to Night City - Beta Booster Box,Welcome to Night City - Beta,,Standard,1,243.16,2026-09-02
"""
        path = self._create_csv("unified.csv", csv_content)
        is_valid, errors, rows = validate_collection_file(path)

        self.assertTrue(is_valid)
        self.assertEqual(len(errors), 0)
        self.assertEqual(len(rows), 2)

        # Card row
        self.assertEqual(rows[0]["name"], "MaxTac Suppression Team")
        self.assertEqual(rows[0]["item_type"], "Card")
        self.assertEqual(rows[0]["printNumber"], "B050")
        self.assertEqual(rows[0]["acquisitionDate"], "2026-09-02")

        # Sealed row with empty printNumber
        self.assertEqual(rows[1]["name"], "Welcome to Night City - Beta Booster Box")
        self.assertEqual(rows[1]["item_type"], "Sealed")
        self.assertIsNone(rows[1]["printNumber"])
        self.assertEqual(rows[1]["finish"], "Standard")
        self.assertEqual(rows[1]["rarity"], "Sealed")
        self.assertEqual(rows[1]["acquisitionDate"], "2026-09-02")

    def test_card_with_empty_print_number_rejected_in_unified(self):
        csv_content = """name,expansion,printNumber,finish,totalQtyOwned,price
Johnny Silverhand,Welcome to Night City - Beta,,Standard,1,10.00
"""
        path = self._create_csv("bad_card.csv", csv_content)
        is_valid, errors, rows = validate_collection_file(path)

        self.assertFalse(is_valid)
        self.assertEqual(len(rows), 0)
        self.assertTrue(any("Row 2: 'printNumber' is empty for 'Johnny Silverhand'" in err for err in errors))

    def test_duplicate_sealed_lot_in_unified_rejected(self):
        csv_content = """name,expansion,printNumber,finish,totalQtyOwned,price,notes
Welcome to Night City - Beta Booster Box,Welcome to Night City - Beta,,Standard,1,243.16,2026-09-02
Welcome to Night City - Beta Booster Box,Welcome to Night City - Beta,,Standard,1,250.00,2026-09-02
"""
        path = self._create_csv("dupe_sealed_unified.csv", csv_content)
        is_valid, errors, rows = validate_collection_file(path)

        self.assertFalse(is_valid)
        self.assertTrue(any("Duplicate sealed lot" in err for err in errors))

    def test_parse_multi_lot_notes_standalone_date(self):
        lots, err = parse_multi_lot_notes("2026-09-02", 3)
        self.assertIsNone(err)
        self.assertEqual(lots, [("2026-09-02", 3)])

    def test_parse_multi_lot_notes_semicolon_and_comma(self):
        lots_semi, err_semi = parse_multi_lot_notes("2026-09-02: 1; 2026-09-18: 2", 3)
        self.assertIsNone(err_semi)
        self.assertEqual(lots_semi, [("2026-09-02", 1), ("2026-09-18", 2)])

        lots_comma, err_comma = parse_multi_lot_notes("2026-09-02: 1, 2026-09-18: 2", 3)
        self.assertIsNone(err_comma)
        self.assertEqual(lots_comma, [("2026-09-02", 1), ("2026-09-18", 2)])

    def test_parse_multi_lot_notes_implicit_single_quantity(self):
        # 1 copy on 2026-09-02 (implicit), 2 copies on 2026-09-18 (explicit)
        lots, err = parse_multi_lot_notes("2026-09-02; 2026-09-18: 2", 3)
        self.assertIsNone(err)
        self.assertEqual(lots, [("2026-09-02", 1), ("2026-09-18", 2)])

        # 1 copy on each date (both implicit)
        lots_both, err_both = parse_multi_lot_notes("2026-09-02; 2026-09-18", 2)
        self.assertIsNone(err_both)
        self.assertEqual(lots_both, [("2026-09-02", 1), ("2026-09-18", 1)])

    def test_parse_multi_lot_notes_empty_or_no_dates(self):
        lots_empty, err = parse_multi_lot_notes("", 2)
        self.assertIsNone(err)
        self.assertEqual(lots_empty, [(None, 2)])

        lots_none, err = parse_multi_lot_notes(None, 4)
        self.assertIsNone(err)
        self.assertEqual(lots_none, [(None, 4)])

        lots_text, err = parse_multi_lot_notes("No dates here, just personal note", 1)
        self.assertIsNone(err)
        self.assertEqual(lots_text, [(None, 1)])

    def test_parse_multi_lot_notes_sum_mismatch_error(self):
        lots, err = parse_multi_lot_notes("2026-09-02: 1; 2026-09-18: 2", 5)
        self.assertIsNotNone(err)
        self.assertEqual(lots, [("2026-09-02", 1), ("2026-09-18", 2)])
        self.assertEqual(sum(q for _, q in lots), 3)
        self.assertIn("Sum of parsed lots (3) does not equal totalQtyOwned (5)", err)

        lots_implicit, err_implicit = parse_multi_lot_notes("2026-09-02; 2026-09-18", 3)
        self.assertIsNotNone(err_implicit)
        self.assertEqual(lots_implicit, [("2026-09-02", 1), ("2026-09-18", 1)])
        self.assertEqual(sum(q for _, q in lots_implicit), 2)
        self.assertIn("Sum of parsed lots (2) does not equal totalQtyOwned (3)", err_implicit)

        lots_single, err_single = parse_multi_lot_notes("2026-09-02: 2", 5)
        self.assertIsNotNone(err_single)
        self.assertEqual(lots_single, [("2026-09-02", 2)])
        self.assertEqual(sum(q for _, q in lots_single), 2)
        self.assertIn("Sum of parsed lots (2) does not equal totalQtyOwned (5)", err_single)

    def test_parse_multi_lot_notes_non_positive_quantity_rejected(self):
        # Explicit zero quantity in multi-lot list
        lots_zero, err_zero = parse_multi_lot_notes("2026-09-02: 0; 2026-09-18: 2", 2)
        self.assertIsNotNone(err_zero)
        self.assertEqual(lots_zero, [])
        self.assertIn("Parsed lot quantity for '2026-09-02' must be at least 1 (got 0)", err_zero)

        # Explicit negative quantity in multi-lot list
        lots_neg, err_neg = parse_multi_lot_notes("2026-09-02: -1; 2026-09-18: 2", 1)
        self.assertIsNotNone(err_neg)
        self.assertEqual(lots_neg, [])
        self.assertIn("Parsed lot quantity for '2026-09-02' must be at least 1 (got -1)", err_neg)

        # Explicit zero quantity in standalone single date
        lots_single_zero, err_single_zero = parse_multi_lot_notes("2026-09-02: 0", 0)
        self.assertIsNotNone(err_single_zero)
        self.assertEqual(lots_single_zero, [])
        self.assertIn("Parsed lot quantity for '2026-09-02' must be at least 1 (got 0)", err_single_zero)

    def test_validate_collection_file_multi_lot_card_expansion(self):
        csv_content = """name,expansion,printNumber,finish,totalQtyOwned,price,notes
Towerfall,Welcome to Night City - Beta,B034,Standard,3,1.50,"2026-09-02: 1; 2026-09-18: 2"
"""
        path = self._create_csv("multi_lot_expansion.csv", csv_content)
        is_valid, errors, rows = validate_collection_file(path)

        self.assertTrue(is_valid)
        self.assertEqual(len(errors), 0)
        self.assertEqual(len(rows), 2)

        self.assertEqual(rows[0]["name"], "Towerfall")
        self.assertEqual(rows[0]["printNumber"], "B034")
        self.assertEqual(rows[0]["totalQtyOwned"], 1)
        self.assertEqual(rows[0]["acquisitionDate"], "2026-09-02")

        self.assertEqual(rows[1]["name"], "Towerfall")
        self.assertEqual(rows[1]["printNumber"], "B034")
        self.assertEqual(rows[1]["totalQtyOwned"], 2)
        self.assertEqual(rows[1]["acquisitionDate"], "2026-09-18")

    def test_validate_collection_file_multi_lot_mismatch_fails_validation(self):
        csv_content = """name,expansion,printNumber,finish,totalQtyOwned,price,notes
Towerfall,Welcome to Night City - Beta,B034,Standard,5,1.50,"2026-09-02: 1; 2026-09-18: 2"
"""
        path = self._create_csv("multi_lot_mismatch.csv", csv_content)
        error_csv = str(self.test_dir / "mismatch_errors.csv")
        is_valid, errors, rows = validate_collection_file(path, error_export_path=error_csv)

        self.assertFalse(is_valid)
        self.assertEqual(len(rows), 0)
        self.assertTrue(any("Quantity mismatch for 'Towerfall'" in err for err in errors))
        self.assertTrue(any("Sum of parsed lots (3) does not equal totalQtyOwned (5)" in err for err in errors))

    def test_duplicate_card_lot_in_unified_rejected(self):
        csv_content = """name,expansion,printNumber,finish,totalQtyOwned,price,notes
Towerfall,Welcome to Night City - Beta,B034,Standard,1,1.50,2026-09-02
Towerfall,Welcome to Night City - Beta,B034,Standard,2,1.50,2026-09-02
"""
        path = self._create_csv("dupe_card_lot.csv", csv_content)
        is_valid, errors, rows = validate_collection_file(path)

        self.assertFalse(is_valid)
        self.assertTrue(any("Duplicate card lot" in err for err in errors))
    def test_validate_collection_file_non_date_notes_falls_back_to_acquisition_date_col(self):
        csv_content = """name,expansion,printNumber,finish,totalQtyOwned,price,notes,acquisitionDate
Towerfall,Welcome to Night City - Beta,B034,Standard,1,1.50,"Personal collection from local store",2026-09-05
"""
        path = self._create_csv("notes_fallback_acq_col.csv", csv_content)
        is_valid, errors, rows = validate_collection_file(path)

        self.assertTrue(is_valid)
        self.assertEqual(len(errors), 0)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["acquisitionDate"], "2026-09-05")

    def test_validate_collection_file_diagnostics_include_print_number_and_notes(self):
        csv_content = """name,expansion,printNumber,finish,totalQtyOwned,price,notes
Towerfall,Welcome to Night City - Beta,B034,Standard,5,1.50,"2026-09-02: 1; 2026-09-18: 2"
"""
        path = self._create_csv("diagnostics_test.csv", csv_content)
        is_valid, errors, rows = validate_collection_file(path, error_export_path=None)

        self.assertFalse(is_valid)
        self.assertTrue(any("(B034)" in err for err in errors))
        self.assertTrue(any("(notes: '2026-09-02: 1; 2026-09-18: 2')" in err for err in errors))

    def test_validate_collection_file_exports_errors_to_csv_and_cleans_up_on_pass(self):
        csv_fail = """name,expansion,printNumber,finish,totalQtyOwned,price,notes
Towerfall,Welcome to Night City - Beta,B034,Standard,5,1.50,"2026-09-02: 1; 2026-09-18: 2"
"""
        fail_path = self._create_csv("export_fail.csv", csv_fail)
        error_csv = str(self.test_dir / "test_errors.csv")

        is_valid, errors, rows = validate_collection_file(fail_path, error_export_path=error_csv)
        self.assertFalse(is_valid)
        self.assertTrue(Path(error_csv).exists())

        error_content = Path(error_csv).read_text(encoding="utf-8")
        self.assertIn("row,print_number,name,parsed,qty,notes", error_content)
        self.assertIn("2,B034,Towerfall,3,5", error_content)

        csv_pass = """name,expansion,printNumber,finish,totalQtyOwned,price,notes
Towerfall,Welcome to Night City - Beta,B034,Standard,3,1.50,"2026-09-02: 1; 2026-09-18: 2"
"""
        pass_path = self._create_csv("export_pass.csv", csv_pass)
        is_valid_pass, errors_pass, rows_pass = validate_collection_file(pass_path, error_export_path=error_csv)
        self.assertTrue(is_valid_pass)
        self.assertFalse(Path(error_csv).exists())

    def test_validate_collection_file_default_error_export_scopes_to_collection_dir(self):
        nested_dir = self.test_dir / "nested_collection"
        nested_dir.mkdir()
        csv_fail = """name,expansion,printNumber,finish,totalQtyOwned,price,notes
Towerfall,Welcome to Night City - Beta,B034,Standard,5,1.50,"2026-09-02: 1; 2026-09-18: 2"
"""
        csv_path = str(nested_dir / "test_collection.csv")
        Path(csv_path).write_text(csv_fail, encoding="utf-8")

        expected_error_csv = nested_dir / "validation_errors.csv"
        self.assertFalse(expected_error_csv.exists())

        is_valid, errors, rows = validate_collection_file(csv_path)
        self.assertFalse(is_valid)
        self.assertTrue(expected_error_csv.exists())
        self.assertTrue(any(f"Full error report written to: {expected_error_csv}" in err for err in errors))
        self.assertFalse(os.path.exists("data/validation_errors.csv"))

        # Test cleanup on subsequent valid run
        csv_pass = """name,expansion,printNumber,finish,totalQtyOwned,price,notes
Towerfall,Welcome to Night City - Beta,B034,Standard,3,1.50,"2026-09-02: 1; 2026-09-18: 2"
"""
        Path(csv_path).write_text(csv_pass, encoding="utf-8")
        is_valid_pass, errors_pass, rows_pass = validate_collection_file(csv_path)
        self.assertTrue(is_valid_pass)
        self.assertFalse(expected_error_csv.exists())

    def test_validate_collection_file_truncation_notice_with_total_count(self):
        lines = ["name,expansion,printNumber,finish,totalQtyOwned,price,notes"]
        for i in range(1, 31):
            lines.append(f"Card {i},Welcome to Night City - Beta,B{i:03d},Standard,5,1.00,\"2026-09-02: 1; 2026-09-18: 2\"")
        path = self._create_csv("overflow_test.csv", "\n".join(lines))
        error_csv = str(self.test_dir / "overflow_errors.csv")

        is_valid, errors, rows = validate_collection_file(path, max_row_errors=10, error_export_path=error_csv)
        self.assertFalse(is_valid)
        self.assertTrue(any("truncated 20 additional row errors; 30 total errors encountered across CSV" in err for err in errors))
        self.assertTrue(any(f"Full error report written to: {error_csv}" in err for err in errors))
        self.assertEqual(len([e for e in errors if e.startswith("Row ")]), 10)

    def test_format_validation_report_renders_table_and_summary(self):
        errors = [
            "Row 12: Quantity mismatch for 'Peace Offering' (B101). Sum of parsed lots (2) does not equal totalQtyOwned (5) (notes: '2026-09-19: 2').",
            "Row 13: Quantity mismatch for 'Delamain - Rideshare AI' (B111). Sum of parsed lots (2) does not equal totalQtyOwned (5) (notes: '2026-09-19: 2').",
        ]
        report = format_validation_report(errors, error_csv_path="data/validation_errors.csv")
        self.assertIn("| Row | Print Num | Name", report)
        self.assertIn("| 12  | B101      | Peace Offering", report)
        self.assertIn("| 13  | B111      | Delamain - Rideshare AI", report)
        self.assertIn("Validation found 2 total lot mismatches across the CSV.", report)
        self.assertIn("Full error report written to: data/validation_errors.csv", report)

    def test_format_validation_report_mixed_errors(self):
        errors = [
            "Row 2: 'printNumber' is empty.",
            "Row 12: Quantity mismatch for 'Peace Offering' (B101). Sum of parsed lots (2) does not equal totalQtyOwned (5) (notes: '2026-09-19: 2').",
        ]
        report = format_validation_report(errors, error_csv_path=None)
        self.assertIn("  - Row 2: 'printNumber' is empty.", report)
        self.assertIn("| Row | Print Num | Name", report)
        self.assertIn("| 12  | B101      | Peace Offering", report)
        self.assertIn("Validation found 1 total lot mismatch across the CSV.", report)
        self.assertNotIn("Full error report written to:", report)

    def test_format_validation_report_preserves_truncation_notice(self):
        errors = [
            "Row 12: Quantity mismatch for 'Peace Offering' (B101). Sum of parsed lots (2) does not equal totalQtyOwned (5) (notes: '2026-09-19: 2').",
            "... (truncated 15 additional row errors; 16 total errors encountered across CSV)",
            "Full error report written to: data/validation_errors.csv",
        ]
        report = format_validation_report(errors)
        self.assertIn("| Row | Print Num | Name", report)
        self.assertIn("... (truncated 15 additional row errors; 16 total errors encountered across CSV)", report)
        self.assertIn("Full error report written to: data/validation_errors.csv", report)

    def test_future_acquisition_date_in_column_rejected(self):
        csv_content = """name,expansion,printNumber,finish,totalQtyOwned,price,acquisitionDate
Towerfall,Welcome to Night City - Beta,B034,Standard,1,1.50,2099-01-01
"""
        path = self._create_csv("future_date_col.csv", csv_content)
        is_valid, errors, rows = validate_collection_file(path)

        self.assertFalse(is_valid)
        self.assertEqual(len(rows), 0)
        self.assertEqual(len(errors), 1)
        self.assertTrue(any("is in the future" in err for err in errors))
        self.assertTrue(any("2099-01-01" in err for err in errors))
        self.assertTrue(any("Towerfall" in err and "B034" in err for err in errors))

    def test_future_acquisition_date_in_notes_rejected(self):
        csv_content = """name,expansion,printNumber,finish,totalQtyOwned,price,notes
Towerfall,Welcome to Night City - Beta,B034,Standard,1,1.50,2099-01-01
"""
        path = self._create_csv("future_date_notes.csv", csv_content)
        is_valid, errors, rows = validate_collection_file(path)

        self.assertFalse(is_valid)
        self.assertEqual(len(rows), 0)
        self.assertEqual(len(errors), 1)
        self.assertTrue(any("is in the future" in err for err in errors))
        self.assertTrue(any("2099-01-01" in err for err in errors))
        self.assertTrue(any("Towerfall" in err and "B034" in err and "(notes: '2099-01-01')" in err for err in errors))

    def test_future_acquisition_date_sealed_rejected(self):
        csv_content = """name,expansion,printNumber,finish,totalQtyOwned,price,notes
Night City Booster Box,Welcome to Night City - Beta,,Standard,1,100.00,2099-01-01
"""
        path = self._create_csv("future_date_sealed.csv", csv_content)
        is_valid, errors, rows = validate_collection_file(path)

        self.assertFalse(is_valid)
        self.assertEqual(len(rows), 0)
        self.assertEqual(len(errors), 1)
        self.assertTrue(any("is in the future" in err for err in errors))
        self.assertTrue(any("Night City Booster Box" in err and "SEALED" in err and "(notes: '2099-01-01')" in err for err in errors))

    def test_duplicate_dateless_card_rows_rejected(self):
        csv_content = """name,expansion,printNumber,finish,totalQtyOwned,price
Towerfall,Welcome to Night City - Beta,B034,Standard,1,1.50
Towerfall,Welcome to Night City - Beta,B034,Standard,2,1.50
"""
        path = self._create_csv("dupe_dateless.csv", csv_content)
        is_valid, errors, rows = validate_collection_file(path)

        self.assertFalse(is_valid)
        self.assertTrue(any("Duplicate card" in err and "no acquisition date" in err for err in errors))

    def test_duplicate_dateless_sealed_rows_rejected(self):
        csv_content = """name,expansion,printNumber,finish,totalQtyOwned,price
Night City Booster Box,Welcome to Night City - Beta,,Standard,1,100.00
Night City Booster Box,Welcome to Night City - Beta,,Standard,2,100.00
"""
        path = self._create_csv("dupe_dateless_sealed.csv", csv_content)
        is_valid, errors, rows = validate_collection_file(path)

        self.assertFalse(is_valid)
        self.assertTrue(any("Duplicate sealed item" in err and "no acquisition date" in err for err in errors))

    def test_different_finishes_dateless_not_flagged_as_duplicate(self):
        csv_content = """name,expansion,printNumber,finish,totalQtyOwned,price
Towerfall,Welcome to Night City - Beta,B034,Standard,1,1.50
Towerfall,Welcome to Night City - Beta,B034,Foil,1,5.00
"""
        path = self._create_csv("different_finish_dateless.csv", csv_content)
        is_valid, errors, rows = validate_collection_file(path)

        self.assertTrue(is_valid)
        self.assertEqual(len(rows), 2)

    def test_empty_expansion_rejected(self):
        csv_content = """name,expansion,printNumber,finish,totalQtyOwned,price
Towerfall,,B034,Standard,1,1.50
"""
        path = self._create_csv("empty_expansion.csv", csv_content)
        is_valid, errors, rows = validate_collection_file(path)

        self.assertFalse(is_valid)
        self.assertEqual(len(rows), 0)
        self.assertTrue(any("'expansion' is empty for 'Towerfall' (B034)" in err for err in errors))

    def test_malformed_acquisition_date_in_column_rejected(self):
        csv_content = """name,expansion,printNumber,finish,totalQtyOwned,price,acquisitionDate
Towerfall,Welcome to Night City - Beta,B034,Standard,1,1.50,not-a-date
"""
        path = self._create_csv("bad_acq_date_col.csv", csv_content)
        is_valid, errors, rows = validate_collection_file(path)

        self.assertFalse(is_valid)
        self.assertEqual(len(rows), 0)
        self.assertTrue(any("must be in YYYY-MM-DD format for 'Towerfall' (B034)" in err for err in errors))

    def test_parse_and_validate_row_invalid_finish(self):
        row = {"name": "Towerfall", "expansion": "Beta", "printNumber": "B034", "finish": "Matte", "totalQtyOwned": "1"}
        parsed, errors = _parse_and_validate_row(row, row_idx=5, is_sealed=False)
        self.assertIsNone(parsed)
        self.assertTrue(any("must be 'Standard' or 'Foil'" in err for err in errors))

    def test_parse_and_validate_row_invalid_quantity(self):
        row_zero = {"name": "Towerfall", "expansion": "Beta", "printNumber": "B034", "finish": "Standard", "totalQtyOwned": "0"}
        parsed_zero, errors_zero = _parse_and_validate_row(row_zero, row_idx=2)
        self.assertIsNone(parsed_zero)
        self.assertTrue(any("must be at least 1" in err for err in errors_zero))

        row_str = {"name": "Towerfall", "expansion": "Beta", "printNumber": "B034", "finish": "Standard", "totalQtyOwned": "five"}
        parsed_str, errors_str = _parse_and_validate_row(row_str, row_idx=3)
        self.assertIsNone(parsed_str)
        self.assertTrue(any("must be an integer" in err for err in errors_str))

    def test_parse_and_validate_row_missing_required_fields(self):
        row_no_name = {"name": "", "expansion": "Beta", "printNumber": "B034", "finish": "Standard", "totalQtyOwned": "1"}
        parsed, errors = _parse_and_validate_row(row_no_name, row_idx=4)
        self.assertIsNone(parsed)
        self.assertTrue(any("'name' is empty" in err for err in errors))

        row_no_exp = {"name": "Towerfall", "expansion": "", "printNumber": "B034", "finish": "Standard", "totalQtyOwned": "1"}
        parsed_exp, errors_exp = _parse_and_validate_row(row_no_exp, row_idx=5)
        self.assertIsNone(parsed_exp)
        self.assertTrue(any("'expansion' is empty" in err for err in errors_exp))

    def test_resolve_row_lots_single_lot_date(self):
        item_info = {"name": "Towerfall", "print_num_val": "B034", "row_idx": 2, "item_desc": " for 'Towerfall' (B034)"}
        res = _resolve_row_lots("2026-09-01", None, 3, "2026-10-01", item_info)
        self.assertIsInstance(res, LotResolutionResult)
        self.assertEqual(res.lots, [("2026-09-01", 3)])
        self.assertEqual(len(res.errors), 0)
        self.assertEqual(len(res.mismatches), 0)

    def test_resolve_row_lots_future_date_rejected(self):
        item_info = {"name": "Towerfall", "print_num_val": "B034", "row_idx": 3, "item_desc": " for 'Towerfall' (B034)"}
        res = _resolve_row_lots("2099-01-01", None, 1, "2026-10-01", item_info)
        self.assertIsInstance(res, LotResolutionResult)
        self.assertEqual(len(res.lots), 0)
        self.assertTrue(any("is in the future" in err for err in res.errors))

    def test_resolve_row_lots_quantity_mismatch_returns_result(self):
        item_info = {"name": "Towerfall", "print_num_val": "B034", "row_idx": 4, "item_desc": " for 'Towerfall' (B034)"}
        res = _resolve_row_lots("2026-09-01: 1; 2026-09-02: 1", None, 5, "2026-10-01", item_info)
        self.assertIsInstance(res, LotResolutionResult)
        self.assertEqual(len(res.lots), 0)
        self.assertTrue(any("Quantity mismatch for 'Towerfall'" in err for err in res.errors))
        self.assertEqual(len(res.mismatches), 1)
        self.assertEqual(res.mismatches[0]["parsed"], "2")
        self.assertEqual(res.mismatches[0]["qty"], "5")

    def test_duplicate_tracker_card_lot_collision(self):
        tracker = DuplicateTracker()
        row_data = {"name": "Towerfall", "expansion": "Beta", "printNumber": "B034", "finish": "Standard", "is_sealed": False}
        lots = [("2026-09-01", 1)]
        errors: list = []

        ok1 = tracker.check_and_record(row_data, lots, row_idx=2, errors=errors)
        self.assertTrue(ok1)
        self.assertEqual(len(errors), 0)

        ok2 = tracker.check_and_record(row_data, lots, row_idx=3, errors=errors)
        self.assertFalse(ok2)
        self.assertTrue(any("Duplicate card lot" in err for err in errors))

    def test_duplicate_tracker_dateless_prevention(self):
        tracker = DuplicateTracker()
        row_data = {"name": "Towerfall", "expansion": "Beta", "printNumber": "B034", "finish": "Standard", "is_sealed": False}
        dateless_lots = [(None, 1)]
        errors: list = []

        ok1 = tracker.check_and_record(row_data, dateless_lots, row_idx=2, errors=errors)
        self.assertTrue(ok1)
        self.assertEqual(len(errors), 0)

        ok2 = tracker.check_and_record(row_data, dateless_lots, row_idx=3, errors=errors)
        self.assertFalse(ok2)
        self.assertTrue(any("Duplicate card" in err and "no acquisition date" in err for err in errors))

    def test_parse_multi_lot_notes_with_variants_and_unrecognized_tags(self):
        # Mixed regular + stamped lot on different dates
        lots, err, unknown = parse_multi_lot_notes_with_variants("2026-11-07: 1 (Brawl Champ); 2026-11-12: 1", 2)
        self.assertIsNone(err)
        self.assertEqual(unknown, [])
        self.assertEqual(lots, [("2026-11-07", 1, "Brawl Champ"), ("2026-11-12", 1, None)])

        # Single implicit quantity with stamp
        lots_single, err_single, unknown_single = parse_multi_lot_notes_with_variants("2026-11-21 (brawl champ)", 1)
        self.assertIsNone(err_single)
        self.assertEqual(unknown_single, [])
        self.assertEqual(lots_single, [("2026-11-21", 1, "Brawl Champ")])

        # Dateless stamp
        lots_dateless, err_dateless, unknown_dateless = parse_multi_lot_notes_with_variants("(Showdown Champ)", 1)
        self.assertIsNone(err_dateless)
        self.assertEqual(unknown_dateless, [])
        self.assertEqual(lots_dateless, [(None, 1, "Showdown Champ")])

        # Casual finish comment resolves variant=None and reports unrecognized tag
        lots_comment, err_comment, unknown_comment = parse_multi_lot_notes_with_variants("2026-11-14: 2 (one non-foil)", 2)
        self.assertIsNone(err_comment)
        self.assertEqual(lots_comment, [("2026-11-14", 2, None)])
        self.assertEqual(unknown_comment, ["one non-foil"])

    def test_same_date_regular_and_champ_pass_duplicate_tracker_while_same_variant_fails(self):
        csv_path = self.test_dir / "variants.csv"
        csv_path.write_text(
            "name,expansion,printNumber,finish,totalQtyOwned,notes\n"
            'Maman Brigitte - Spirit of Death,Night City Brawl Season 1,015,Foil,2,"2026-11-12: 1 (Brawl Champ); 2026-11-12: 1"\n'
            'Sandevistan,Night City Showdown S1,001,Foil,2,"2026-11-14: 2 (one non-foil)"\n',
            encoding="utf-8",
        )
        stderr_buf = io.StringIO()
        with redirect_stderr(stderr_buf):
            ok, errs, rows = validate_collection_file(str(csv_path), error_export_path=None)

        self.assertTrue(ok, f"Expected validation to succeed, got errors: {errs}")
        self.assertEqual(len(rows), 3)
        self.assertEqual(rows[0]["variant"], "Brawl Champ")
        self.assertIsNone(rows[1]["variant"])
        self.assertIsNone(rows[2]["variant"])
        # Warning printed once for the unrecognized parenthesized tag
        self.assertEqual(stderr_buf.getvalue().count("one non-foil"), 1)

        # True duplicate of the same variant on the same date must fail
        tracker = DuplicateTracker()
        row_data = {
            "name": "Maman Brigitte - Spirit of Death",
            "expansion": "Night City Brawl Season 1",
            "printNumber": "015",
            "finish": "Foil",
            "is_sealed": False,
        }
        dup_errors: list = []
        self.assertTrue(tracker.check_and_record(row_data, [("2026-11-28", 1, "Brawl Champ")], 2, dup_errors))
        self.assertFalse(tracker.check_and_record(row_data, [("2026-11-28", 1, "Brawl Champ")], 3, dup_errors))
        self.assertTrue(any("Brawl Champ" in e for e in dup_errors))

    def test_resolve_lots_with_tags_and_notes_precedence_and_conflicts(self):
        # Empty / dateless notes on a tagged line yields a single dateless stamped lot
        res_dateless = resolve_lots_with_tags_and_notes("Brawl Champ", "", 2)
        self.assertIsNone(res_dateless.error)
        self.assertEqual(res_dateless.lots, [(None, 2, "Brawl Champ")])

        # Date-only notes inherit tag_variant across all lots
        res_dated = resolve_lots_with_tags_and_notes("Brawl Champ", "2026-11-07: 1; 2026-11-21: 1", 2)
        self.assertIsNone(res_dated.error)
        self.assertEqual(res_dated.lots, [("2026-11-07", 1, "Brawl Champ"), ("2026-11-21", 1, "Brawl Champ")])

        # Uniform transitional notes matching tag_variant resolve cleanly
        res_uniform = resolve_lots_with_tags_and_notes("Top 4", "2026-11-14: 1 (Top 4)", 1)
        self.assertIsNone(res_uniform.error)
        self.assertEqual(res_uniform.lots, [("2026-11-14", 1, "Top 4")])

        # Judge tag and matching parenthesized note emit zero unknown-tag warnings
        res_judge = resolve_lots_with_tags_and_notes("Judge", "2026-12-19: 1 (Judge)", 1)
        self.assertIsNone(res_judge.error)
        self.assertEqual(res_judge.lots, [("2026-12-19", 1, "Judge")])
        self.assertEqual(res_judge.unknown_col_tags, [])
        self.assertEqual(res_judge.unknown_note_tags, [])

        # acquisitionDate column path honors tag_variant and rejects conflicting notes tag
        res_acq = resolve_lots_with_tags_and_notes("Brawl Champ", "", 1, acq_date_col="2026-11-07")
        self.assertIsNone(res_acq.error)
        self.assertEqual(res_acq.lots, [("2026-11-07", 1, "Brawl Champ")])

        res_acq_conflict = resolve_lots_with_tags_and_notes("Brawl Champ", "(Top 4)", 1, acq_date_col="2026-11-07")
        self.assertIsNotNone(res_acq_conflict.error)
        self.assertFalse(res_acq_conflict.is_qty_mismatch)
        self.assertIn("Conflicting stamp variant", res_acq_conflict.error)

        # Multi-stamp tag on one line fails closed
        res_multi_tag = resolve_lots_with_tags_and_notes("Brawl Champ, Top 4", "2026-11-07: 1", 1)
        self.assertIsNotNone(res_multi_tag.error)
        self.assertIn("Conflicting stamp tags", res_multi_tag.error)

        # Tags vs notes variant conflict fails closed
        res_notes_conflict = resolve_lots_with_tags_and_notes("Brawl Champ", "2026-11-07: 1 (Top 4)", 1)
        self.assertIsNotNone(res_notes_conflict.error)
        self.assertIn("Conflicting stamp variant", res_notes_conflict.error)

        # Mixed stamped + unstamped lots on a tagged line fails closed
        res_mixed = resolve_lots_with_tags_and_notes(
            "Brawl Champ",
            "2026-11-07: 1 (Brawl Champ); 2026-11-12: 1",
            2,
        )
        self.assertIsNotNone(res_mixed.error)
        self.assertIn("Mixed stamped and unstamped lots", res_mixed.error)

        # Non-stamp organizational tag passes through and falls back to notes variant
        res_org = resolve_lots_with_tags_and_notes("Trade Binder", "2026-11-07: 1 (Brawl Champ)", 1)
        self.assertIsNone(res_org.error)
        self.assertEqual(res_org.lots, [("2026-11-07", 1, "Brawl Champ")])
        self.assertEqual(res_org.unknown_col_tags, ["Trade Binder"])

        # Dateless prose chunk with stamp alongside single dated lot preserves stamp and detects tag conflict
        res_comma_legacy = resolve_lots_with_tags_and_notes("", "2026-11-07: 1, won at LGS (Brawl Champ)", 1)
        self.assertIsNone(res_comma_legacy.error)
        self.assertEqual(res_comma_legacy.lots, [("2026-11-07", 1, "Brawl Champ")])

        res_comma_conflict = resolve_lots_with_tags_and_notes("Brawl Champ", "2026-11-07: 1, finals (Top 4)", 1)
        self.assertIsNotNone(res_comma_conflict.error)
        self.assertFalse(res_comma_conflict.is_qty_mismatch)
        self.assertIn("Conflicting stamp variant", res_comma_conflict.error)

        # Dateless stamp alongside multiple dated lots is ambiguous and fails closed
        res_ambig = resolve_lots_with_tags_and_notes("", "2026-11-07: 1; 2026-11-12: 1, finals (Top 4)", 2)
        self.assertIsNotNone(res_ambig.error)
        self.assertFalse(res_ambig.is_qty_mismatch)
        self.assertIn("Ambiguous dateless stamp variant", res_ambig.error)

        # Multiple distinct recognized stamps in one chunk or acq_date fallback fail closed
        res_dual_note = resolve_lots_with_tags_and_notes("", "2026-11-07: 1 (Brawl Champ) (Top 4)", 1)
        self.assertIsNotNone(res_dual_note.error)
        self.assertFalse(res_dual_note.is_qty_mismatch)
        self.assertIn("Conflicting stamp variants in notes", res_dual_note.error)

        res_dual_acq = resolve_lots_with_tags_and_notes("Brawl Champ", "(Brawl Champ) (Top 4)", 1, acq_date_col="2026-11-07")
        self.assertIsNotNone(res_dual_acq.error)
        self.assertFalse(res_dual_acq.is_qty_mismatch)
        self.assertIn("Conflicting stamp variants in notes", res_dual_acq.error)

        res_dual_dateless = resolve_lots_with_tags_and_notes("", "(Brawl Champ); (Top 4)", 1)
        self.assertIsNotNone(res_dual_dateless.error)
        self.assertFalse(res_dual_dateless.is_qty_mismatch)
        self.assertIn("Conflicting stamp variants in notes", res_dual_dateless.error)

    def test_validate_collection_file_tags_round_trip_parity_and_dedup_warning(self):
        from tracker.iconics_common import load_validated_collection_rows

        csv_path = self.test_dir / "tagged_collection.csv"
        csv_path.write_text(
            "name,expansion,printNumber,finish,totalQtyOwned,notes,tags\n"
            'Maman Brigitte - Spirit of Death,Night City Brawl Season 1,015,Foil,2,"2026-11-12: 1; 2026-11-22: 1","Trade Binder"\n'
            'Maman Brigitte - Spirit of Death,Night City Brawl Season 1,015,Foil,1,"2026-11-07: 1","Trade Binder, Brawl Champ"\n'
            'Sandevistan,Night City Showdown S1,001,Foil,1,"2026-11-14: 1 (non-foil participation card)",\n'
            'Sandevistan,Night City Showdown S1,001,Foil,1,"2026-11-14: 1","Top 4"\n'
            'Wraith Marauders,Night City Brawl Season 1,011,Foil,1,"",\n'
            'Wraith Marauders,Night City Brawl Season 1,011,Foil,1,"","Brawl Champ"\n',
            encoding="utf-8",
        )
        stderr_buf = io.StringIO()
        with redirect_stderr(stderr_buf):
            ok, errs, rows = validate_collection_file(str(csv_path), error_export_path=None)

        self.assertTrue(ok, f"Expected tagged CSV validation to pass, got: {errs}")
        self.assertEqual(len(rows), 7)
        # Deduped unrecognized column tag warning emitted once even across multiple rows
        self.assertEqual(stderr_buf.getvalue().count("Trade Binder"), 1)

        # Full round-trip parity with iconics_common.load_validated_collection_rows
        vrows = load_validated_collection_rows(str(csv_path))
        self.assertEqual(len(vrows), 6)
        validated_variants = [r["variant"] for r in rows]
        iconics_variants = [v for vr in vrows for _, _, v in (vr.lot_variants or [])]
        self.assertEqual(validated_variants, iconics_variants)
        self.assertEqual(
            validated_variants,
            [None, None, "Brawl Champ", None, "Top 4", None, "Brawl Champ"],
        )


if __name__ == "__main__":
    unittest.main()
