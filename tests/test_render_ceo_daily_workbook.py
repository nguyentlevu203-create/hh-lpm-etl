# -*- coding: utf-8 -*-
"""CEO Daily workbook renderer (scripts/render_ceo_daily_workbook_v4_7_9.py). No DB, no SMTP.

Campaign allocation tests always run. The render tests use the real 2026-11-25 package when it
exists locally (outbox/ is gitignored) and compare against figures from the owner's sample workbook
data/input/Báo cáo ngày 25-11-2026.xlsx; they are skipped on a clean clone.

Run:  .venv\\Scripts\\python -m unittest tests.test_render_ceo_daily_workbook -v
"""
import datetime as dt
import sys
import tempfile
import unittest
from pathlib import Path

import openpyxl

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

import render_ceo_daily_workbook_v4_7_9 as r  # noqa: E402
import send_ceo_daily_excel_individual as sender  # noqa: E402

PACKAGE_1125 = ROOT / "outbox" / "packages" / "ceo_daily_pnl_package_v4_7_9_2026-11-25.json"
CAMPAIGN = ROOT / "config" / "shopee_campaign_allocation.csv"


def write(path: Path, text: str) -> Path:
    path.write_text(text, encoding="utf-8")
    return path


class CampaignAllocationTests(unittest.TestCase):
    def setUp(self):
        self.c = r.Campaign([("2026-11", 58287600.0)], "test")

    def test_per_day_is_monthly_over_days_in_month(self):
        self.assertAlmostEqual(self.c.per_day(dt.date(2026, 11, 25)), 1942920.0)
        self.assertAlmostEqual(self.c.per_day(dt.date(2026, 12, 1)), 58287600.0 / 31)

    def test_months_before_effective_month_carry_nothing(self):
        self.assertEqual(self.c.per_day(dt.date(2026, 10, 25)), 0.0)
        self.assertEqual(self.c.period(dt.date(2026, 10, 1), dt.date(2026, 10, 25)), 0.0)

    def test_mtd_period_matches_owner_sample(self):
        self.assertAlmostEqual(self.c.period(dt.date(2026, 11, 1), dt.date(2026, 11, 25)), 48573000.0, places=4)

    def test_latest_effective_row_wins(self):
        c = r.Campaign([("2026-11", 58287600.0), ("2027-01", 31000000.0)], "test")
        self.assertAlmostEqual(c.per_day(dt.date(2026, 12, 15)), 58287600.0 / 31)
        self.assertAlmostEqual(c.per_day(dt.date(2027, 1, 15)), 1000000.0)

    def test_config_file_is_loaded_and_validated(self):
        self.assertAlmostEqual(r.Campaign.load(CAMPAIGN).monthly(dt.date(2026, 11, 1)), 58287600.0)
        with tempfile.TemporaryDirectory() as d:
            dup = write(Path(d) / "dup.csv", "effective_from_month,monthly_amount_vnd\n2026-11,1\n2026-11,2\n")
            neg = write(Path(d) / "neg.csv", "effective_from_month,monthly_amount_vnd\n2026-11,-5\n")
            bad = write(Path(d) / "bad.csv", "effective_from_month,monthly_amount_vnd\n11/2026,5\n")
            for p in (dup, neg, bad, Path(d) / "missing.csv"):
                with self.assertRaises(r.RenderError, msg=p.name):
                    r.Campaign.load(p)


@unittest.skipUnless(PACKAGE_1125.exists(), "local 2026-11-25 v4.7.9 package not present")
class RenderAgainstOwnerSampleTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        cls.out = Path(cls.tmp.name) / "Báo cáo ngày 25-11-2026.xlsx"
        cls.info = r.render(PACKAGE_1125, cls.out, CAMPAIGN, "2026-11-25")
        cls.wb = openpyxl.load_workbook(cls.out, data_only=True)

    @classmethod
    def tearDownClass(cls):
        cls.wb.close()
        cls.tmp.cleanup()

    def test_sheet_contract_and_sender_gate(self):
        self.assertEqual(self.wb.sheetnames, r.SHEET_ORDER)
        self.assertEqual(sender.validate_xlsx(self.out)["sheet_names"], r.SHEET_ORDER)

    def test_overview_kpis_match_sample(self):
        ws = self.wb["00_Tong_quan"]
        for cell, expected in {"A8": 74308961, "E8": 27987183.6, "A12": 3442358984, "E12": 3980000000,
                               "A16": 4130830780.8, "I16": 1210418760.04, "M12": 537641016}.items():
            self.assertAlmostEqual(ws[cell].value, expected, delta=0.5, msg=cell)

    def test_shopee_cm2_is_after_campaign_only_for_campaign_months(self):
        ws = self.wb["04_Shopee"]
        rows = {ws.cell(i, 1).value: i for i in range(50, 80) if ws.cell(i, 1).value}
        cm2 = rows["CM2 (sau Campaign)"]
        self.assertAlmostEqual(ws.cell(cm2, 2).value, 6052820.51, delta=0.5)   # 25/11: −1,942,920
        self.assertAlmostEqual(ws.cell(cm2, 3).value, 1247748.19, delta=0.5)   # 24/11: −1,942,920
        self.assertAlmostEqual(ws.cell(cm2, 4).value, 13038666.15, delta=0.5)  # 25/10: no campaign month
        self.assertAlmostEqual(ws["E8"].value, 6052820.51, delta=0.5)
        self.assertAlmostEqual(ws["M12"].value, 248718979.6, delta=0.5)

    def test_company_top20_uses_channel_tie_break(self):
        ws = self.wb["00_Tong_quan"]
        head = next(i for i in range(60, 120) if ws.cell(i, 1).value == "Hạng")
        self.assertEqual([ws.cell(head + k, 2).value for k in (1, 2, 3)], ["3574661701172", "3574661701240", "3574661699493"])
        self.assertEqual(ws.cell(head + 20, 2).value, "2000000000015")  # tie at 110 sold → lower code first

    def test_existing_output_is_not_overwritten_without_flag(self):
        with self.assertRaises(r.RenderError):
            r.render(PACKAGE_1125, self.out, CAMPAIGN, "2026-11-25")

    def test_overwrite_moves_previous_file_aside(self):
        with tempfile.TemporaryDirectory() as d:
            out = Path(d) / "x.xlsx"
            out.write_bytes(b"old")
            info = r.render(PACKAGE_1125, out, CAMPAIGN, "2026-11-25", overwrite=True)
            self.assertTrue(Path(info["superseded"]).exists())
            self.assertEqual(Path(info["superseded"]).read_bytes(), b"old")

    def test_wrong_date_is_refused(self):
        with tempfile.TemporaryDirectory() as d:
            with self.assertRaises(r.RenderError):
                r.render(PACKAGE_1125, Path(d) / "y.xlsx", CAMPAIGN, "2026-11-24")


if __name__ == "__main__":
    unittest.main()
