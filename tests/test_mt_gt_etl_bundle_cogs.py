# -*- coding: utf-8 -*-
"""Unit tests for MT/GT ETL v4.25 bundle-component COGS (no DB access).

Run:  python -m unittest tests.test_mt_gt_etl_bundle_cogs -v
"""
import os
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
sys.path.insert(0, str(ROOT))
# etl_common requires the variable at import time; no connection is ever opened here.
os.environ.setdefault("ETL_DB_PASSWORD", "unit-test-no-db")

import mt_gt_etl  # noqa: E402

COMBO = "001431+74035+hopqua+khanmat+ thiep"
BUNDLE_CSV = (
    "bundle_sku,component_sku,qty_per_bundle,component_role,approved,note\n"
    f"{COMBO},ST01431,1,SOLD,1,x\n"
    f"{COMBO},DG74035,1,SOLD,1,x\n"
    f"{COMBO},hopqua,1,PACKAGING,1,x\n"
    f"{COMBO},khanmat,1,NON_STOCK_GIFT,1,x\n"
    f"{COMBO},thiep,1,NON_STOCK_GIFT,1,x\n"
    "A x 2,A,2,SOLD,1,x\n"
    "UNAPPROVED,A,1,SOLD,0,x\n"
)
ALIAS_CSV = (
    "canonical_ean,short_sku,status,source_row,source_file\n"
    "3574661701431,ST01431,APPROVED,38,MÃ SKU.xlsx\n"
    "3574661574035,DG74035,APPROVED,63,MÃ SKU.xlsx\n"
    "111,DUP,APPROVED,1,x\n"
    "222,DUP,APPROVED,2,x\n"
)


class BundleCogsTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        b = Path(cls.tmp.name) / "bundle.csv"
        a = Path(cls.tmp.name) / "alias.csv"
        b.write_text(BUNDLE_CSV, encoding="utf-8")
        a.write_text(ALIAS_CSV, encoding="utf-8")
        cls.bundle = mt_gt_etl.load_bundle_component_map(b)
        cls.alias = mt_gt_etl.load_alias_short_to_ean(a)

    @classmethod
    def tearDownClass(cls):
        cls.tmp.cleanup()

    def test_loader_skips_unapproved_and_ambiguous_alias(self):
        self.assertNotIn(mt_gt_etl._norm_code("UNAPPROVED"), self.bundle)
        self.assertNotIn("DUP", self.alias)
        self.assertEqual(self.alias["ST01431"], "3574661701431")

    def test_combo_cost_via_alias_ean(self):
        costs = {"3574661701431": 38540.70, "3574661574035": 53657.38}
        self.assertAlmostEqual(mt_gt_etl.bundle_unit_cogs(COMBO, self.bundle, costs, self.alias), 92198.08, places=2)

    def test_exact_short_code_wins_over_alias(self):
        costs = {"ST01431": 1.0, "3574661701431": 999.0, "DG74035": 2.0}
        self.assertEqual(mt_gt_etl.bundle_unit_cogs(COMBO, self.bundle, costs, self.alias), 3.0)

    def test_non_stock_component_cost_used_when_present(self):
        costs = {"ST01431": 1.0, "DG74035": 2.0, "hopqua": 10.0}
        self.assertEqual(mt_gt_etl.bundle_unit_cogs(COMBO, self.bundle, costs, self.alias), 13.0)

    def test_missing_sold_component_aborts(self):
        with self.assertRaises(ValueError):
            mt_gt_etl.bundle_unit_cogs(COMBO, self.bundle, {"ST01431": 1.0}, self.alias)

    def test_whitespace_and_case_normalized_key(self):
        costs = {"ST01431": 1.0, "DG74035": 2.0}
        self.assertEqual(mt_gt_etl.bundle_unit_cogs("001431+74035+HOPQUA+khanmat+  thiep", self.bundle, costs, self.alias), 3.0)

    def test_qty_multiplier(self):
        self.assertEqual(mt_gt_etl.bundle_unit_cogs("A x 2", self.bundle, {"A": 5.0}, self.alias), 10.0)

    def test_unmapped_code_returns_none(self):
        self.assertIsNone(mt_gt_etl.bundle_unit_cogs("3574661701431", self.bundle, {"3574661701431": 1.0}, self.alias))


if __name__ == "__main__":
    unittest.main()
