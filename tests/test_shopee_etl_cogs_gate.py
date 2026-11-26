# -*- coding: utf-8 -*-
"""Unit tests for the Shopee ETL fail-closed COGS gate (no DB access).

Run:  .venv\\Scripts\\python -m unittest tests.test_shopee_etl_cogs_gate -v
"""
import os
import sys
import unittest
from pathlib import Path

import pandas as pd

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
sys.path.insert(0, str(ROOT))
# etl_common requires the variable at import time; no connection is ever opened here.
os.environ.setdefault("ETL_DB_PASSWORD", "unit-test-no-db")

import shopee_etl  # noqa: E402

COSTS = {"ST48441": 40949.0, "ST00526": 40949.0, "BONGTAM": 5000.0, "HOPQUALPT NHỎ": 8000.0}


def item(sku, *, gift=False, qty=1, price=200000.0, effective=150000.0, name="Sữa Tắm Thiên Nhiên 250ml", variation="Mâm Xôi&Mẫu Đơn 8441,Không túi"):
    return {"name": name, "sku": sku, "raw_sku": sku, "qty": qty, "price": price, "is_gift": gift,
            "effective_price": effective, "variation_name": variation, "parent_sku": None, "raw": {}}


def order(*items, cancelled=False, ext_id="ORD1"):
    return {"ext_id": ext_id, "shop_label": "SHOPMALL", "is_cancelled": cancelled, "items": list(items), "source_file": "SHOPMALL_test.xlsx"}


class CogsGateTests(unittest.TestCase):
    # 1. paid item + blank SKU -> FAIL
    def test_paid_blank_sku_is_blocked(self):
        blockers = shopee_etl.find_shopee_item_cogs_blockers([order(item(""))], COSTS)
        self.assertEqual(len(blockers), 1)
        b = blockers[0]
        self.assertEqual(b["reason"], shopee_etl.MISSING_SELLER_SKU_FOR_PAID_ITEM)
        for key in ("external_order_id", "product_name", "variation_name", "quantity", "effective_price", "raw_sku", "source_file"):
            self.assertIn(key, b)
        self.assertEqual(b["variation_name"], "Mâm Xôi&Mẫu Đơn 8441,Không túi")
        self.assertEqual(b["effective_price"], 150000.0)

    # 2. cancelled item + blank SKU -> no COGS, not a blocker
    def test_cancelled_blank_sku_has_zero_cogs_and_no_blocker(self):
        o = order(item(""), cancelled=True)
        self.assertEqual(shopee_etl.find_shopee_item_cogs_blockers([o], COSTS), [])
        self.assertEqual(shopee_etl.resolve_shopee_item_unit_cogs(o, o["items"][0], COSTS), 0.0)

    # 3. true gift + blank SKU -> gift contract (stays gift, not blocked, audited)
    def test_true_gift_blank_sku_stays_gift(self):
        self.assertTrue(shopee_etl.is_shopee_gift_row(0, 50000))
        o = order(item("", gift=True, effective=0.0, price=50000.0))
        self.assertEqual(shopee_etl.find_shopee_item_cogs_blockers([o], COSTS), [])
        self.assertEqual(shopee_etl.resolve_shopee_item_unit_cogs(o, o["items"][0], COSTS), 0.0)
        audit = shopee_etl.shopee_gift_blank_sku_items([o])
        self.assertEqual(len(audit), 1)
        self.assertTrue(o["items"][0]["is_gift"])

    # 4. paid item + valid SKU + cost -> PASS
    def test_paid_valid_sku_passes(self):
        o = order(item("ST48441", qty=2))
        self.assertEqual(shopee_etl.find_shopee_item_cogs_blockers([o], COSTS), [])
        self.assertEqual(shopee_etl.resolve_shopee_item_unit_cogs(o, o["items"][0], COSTS), 40949.0)

    # 5. paid combo + valid composite SKU -> PASS (sum of components)
    def test_paid_combo_passes(self):
        sku = "ST48441+ST00526+BONGTAM+HOPQUALPT NHỎ"
        o = order(item(sku))
        self.assertEqual(shopee_etl.find_shopee_item_cogs_blockers([o], COSTS), [])
        self.assertEqual(shopee_etl.resolve_shopee_item_unit_cogs(o, o["items"][0], COSTS), 40949.0 * 2 + 5000.0 + 8000.0)

    def test_sku_without_cost_is_missing_authoritative_cogs(self):
        blockers = shopee_etl.find_shopee_item_cogs_blockers([order(item("ST48441+ST99999"))], COSTS)
        self.assertEqual([b["reason"] for b in blockers], [shopee_etl.MISSING_AUTHORITATIVE_COGS])
        self.assertEqual(blockers[0]["missing_parts"], ["ST99999"])

    # 6. positive-price "quà tặng" item -> SOLD under v4.7.9, so blank SKU blocks
    def test_positive_price_gift_named_item_is_sold(self):
        self.assertFalse(shopee_etl.is_shopee_gift_row(259000, 399000))
        box = item("", gift=shopee_etl.is_shopee_gift_row(259000, 399000), effective=259000.0,
                   name='BOX QUÀ TẶNG " NÀNG THƠM " Gồm Sữa Tắm Kem 250ml', variation="VANI 00526+LỰU 9308")
        blockers = shopee_etl.find_shopee_item_cogs_blockers([order(box)], COSTS)
        self.assertEqual([b["reason"] for b in blockers], [shopee_etl.MISSING_SELLER_SKU_FOR_PAID_ITEM])

    # 7. blank SKU never returns unit_cogs=0 as a valid strict lookup
    def test_strict_lookup_rejects_blank_sku(self):
        for blank in ("", None, "   ", float("nan")):
            with self.assertRaises(ValueError):
                shopee_etl.lookup_shopee_combo_unit_cogs_strict(blank, COSTS)
        o = order(item(""))
        with self.assertRaises(ValueError):
            shopee_etl.resolve_shopee_item_unit_cogs(o, o["items"][0], COSTS)


class _FakeCursor:
    def __init__(self, log):
        self.log = log

    def execute(self, sql, params=None):
        self.log.append((" ".join(str(sql).split()), params))

    def fetchone(self):
        return (999,)

    def close(self):
        pass


class _FakeConn:
    def __init__(self):
        self.sql = []
        self.commits = 0
        self.rollbacks = 0

    def cursor(self):
        return _FakeCursor(self.sql)

    def commit(self):
        self.commits += 1

    def rollback(self):
        self.rollbacks += 1

    def close(self):
        pass


class LoadToDbGateTests(unittest.TestCase):
    """load_to_db must abort before writing any shopee.* row (fake connection)."""

    def setUp(self):
        self._saved = {n: getattr(shopee_etl, n) for n in ("connect", "load_cost_map", "execute_values", "begin_batch")}
        self.conn = _FakeConn()
        self.values_calls = []
        shopee_etl.connect = lambda: self.conn
        shopee_etl.load_cost_map = lambda cur: dict(COSTS)
        shopee_etl.execute_values = lambda cur, sql, rows, **kw: self.values_calls.append((" ".join(sql.split()), rows)) or []
        shopee_etl.begin_batch = lambda cur, *a, **k: 999

    def tearDown(self):
        for n, v in self._saved.items():
            setattr(shopee_etl, n, v)

    def _order_row(self, *items):
        return {"ext_id": "ORD1", "time": None, "date": pd.Timestamp("2026-10-28").date(), "status": "Đã giao",
                "is_cancelled": False, "shop_label": "SHOPMALL", "items": list(items), "source_file": "SHOPMALL_test.xlsx",
                "raw": {}, **{k: 0.0 for k in ("gross_sales", "seller_revenue", "customer_paid", "fixed_fee", "service_fee",
                                               "payment_fee", "affiliate_amount", "return_fee", "est_payout", "payout_actual")},
                "payout_source": "estimated"}

    def test_paid_blank_sku_aborts_without_shopee_writes(self):
        with self.assertRaises(shopee_etl.ShopeeItemCogsBlockedError) as ctx:
            shopee_etl.load_to_db([self._order_row(item(""), item("ST48441"))], [], [])
        self.assertEqual(len(ctx.exception.blockers), 1)
        self.assertEqual(self.values_calls, [], "no execute_values (orders/items) may run")
        shopee_sql = [s for s, _ in self.conn.sql if "shopee." in s.lower()]
        self.assertEqual(shopee_sql, [], "no shopee.* statement may run")
        err_codes = [p[5] for s, p in self.conn.sql if s.startswith("INSERT INTO etl.import_errors")]
        self.assertEqual(err_codes, [shopee_etl.MISSING_SELLER_SKU_FOR_PAID_ITEM])
        self.assertGreaterEqual(self.conn.commits, 1, "audit + failed batch must be committed before raising")

    def test_valid_items_load_with_strict_cogs(self):
        shopee_etl.execute_values = lambda cur, sql, rows, **kw: (
            self.values_calls.append((" ".join(sql.split()), rows)) or ([("ORD1", "SHOPMALL", 1)] if "RETURNING" in sql else []))
        shopee_etl.load_to_db([self._order_row(item("ST48441", qty=2))], [], [])
        items_rows = [rows for sql, rows in self.values_calls if sql.startswith("INSERT INTO shopee.order_items")]
        self.assertEqual(len(items_rows), 1)
        self.assertEqual(items_rows[0][0][8], 40949.0)  # unit_cogs column


if __name__ == "__main__":
    unittest.main()
