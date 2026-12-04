#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""CEO Daily P&L package v4.7.9 — Shopee gift classification / revenue bridge hotfix.

Layered on v4.7.8 (Top20 inventory parity, unchanged) -> v4.7.7 -> ... -> v4.5.
Net Sales, total COGS, GM1, CM1, CM2, Profit, orders and cancellations are NOT
changed by the Shopee fix. No DB write.

Also (TikTok, see ``tiktok_cogs_resolution_v4_7_9``): item rows stored with
unit_cogs=0 whose base product has a deterministic authoritative cost
("ST01172 x 2", approved alias "1172") are re-costed; TikTok COGS-derived metrics
move by exactly that audit delta, Net Sales and other channels do not.

Root cause fixed by v4.7.9 (raw audit 10-11/10/2026)
-----------------------------------------------------
The Shopee ETL flagged ``shopee.order_items.is_gift`` when "Giá gốc" <= 0 OR the
product name contained a keyword (quà tặng/gift/bông tắm/túi/...). Paid gift
sets ("BOX QUÀ TẶNG ...", "Hộp đựng quà tặng ...", effective price 25k-1,039k)
were therefore booked as gifts:

- their COGS landed in gift_cogs (10/10: 10,612,075.83; 11/10: 6,255,986.51);
- their list value was excluded from Gross Sales while seller_revenue (Net)
  still contained it, and their seller subsidy stayed in seller_discount, so the
  bridge residual other_sales_adjustment went to -71,055,000 / -38,683,000.

v4.7.9 re-classifies every Shopee item from its stored raw Excel row
(``shopee.order_items.raw_payload``) with ``shopee_gift_classifier_v4_7_9``:
FREE_GIFT <=> "Giá ưu đãi" (effective selling price) <= 0. The stored ``is_gift``
flag is used only for audit/reconciliation, so the package is correct both
before and after the Shopee ETL (v4.51) re-loads the rolling window.

Revenue bridge, row-level and consistent:

    Gross Sales      = Σ "Giá gốc" × qty of SOLD rows, every status
    cancelled gross  = same, exact "Đã hủy" orders
    seller_discount  = Σ "Người bán trợ giá" of SOLD rows, non-cancelled orders
    seller_voucher   = unchanged order-level "Mã giảm giá của Shop"
    Net Sales        = unchanged shopee.orders.seller_revenue
    other_sales_adjustment = Gross - Net - cancel - discount - voucher (derived,
                       never forced); with free gifts 100% seller-subsidised it is
                       Σ free-gift ("Giá gốc" × qty - "Người bán trợ giá") = 0.

Implementation: a build-scoped hook on ``SourceFileLoader.exec_module`` patches
every freshly loaded ``build_ceo_daily_pnl_package_v4_5.py`` (Shopee daily
detail) and ``build_ceo_daily_pnl_package_v4_7.py`` (Shopee SKU daily fact), so
the current period, the previous same-period MTD rebuild and the growth
harmonization all use one classification. No legacy file is edited.
"""
from __future__ import annotations

import argparse
import collections
import contextlib
import copy
import csv
import importlib.machinery
import importlib.util
import json
import os
import re
import sys
import unicodedata
from pathlib import Path
from typing import Any, Dict, Iterator, List, Mapping, MutableMapping, Optional, Sequence, Tuple

PACKAGE_VERSION = "v4.7.9"
PACKAGE_VERSION_INT = 479
BASE_FILENAME = "build_ceo_daily_pnl_package_v4_7_8.py"
CLASSIFIER_FILENAME = "shopee_gift_classifier_v4_7_9.py"
PICARE_FILENAME = "gt_picare_split_v4_7_9.py"
V45_FILENAME = "build_ceo_daily_pnl_package_v4_5.py"
V47_FILENAME = "build_ceo_daily_pnl_package_v4_7.py"
DEFAULT_CONFLICTS_FILE = "config/ceo_pnl_open_conflicts_v4_7_9.csv"
CHANNELS: Tuple[str, ...] = ("GT", "MT", "NHANH", "SHOPEE", "TIKTOK")
MONEY_TOL = 1.0
AUDIT_KEY = "shopee_gift_classification_audit_v4_7_9"
RESIDUAL_KEY = "revenue_bridge_residual_v4_7_9"
CONFLICTS_KEY = "open_conflicts_v4_7_9"
SHOPEE_SKU_SQL_MARKERS = ("'SHOPEE'::text AS channel", "FROM shopee.orders o")
# Review flag only (never used to classify): the listing name says "not for sale"
# but the buyer was charged a positive effective price.
REVIEW_NAME_MARKER = "không bán"
NAME_CONFLICT_WARNING = "PRODUCT_NAME_CONFLICT_WITH_TRANSACTION_ECONOMICS"
SHOPEE_GIFT_RULE_TEXT = "shopee.order_items.raw_payload 'Giá ưu đãi' <= 0 => gift (shopee_gift_classifier_v4_7_9); no name keywords"
DAILY_ROW_BLOCKS: Tuple[str, ...] = (
    "mtd_daily_detail_by_channel",
    "previous_mtd_daily_detail_by_channel",
    "reporting_mtd_daily_detail_by_channel_v4_7_5",
    "reporting_previous_mtd_daily_detail_by_channel_v4_7_5",
)

# Build-scoped state (reset by build_package).
_STATE: Dict[str, Any] = {}


def _reset_state() -> None:
    _STATE.clear()
    _STATE.update({"items_cache": {}, "day_audit": {}, "patched": collections.Counter()})


def _load_sibling(filename: str, module_name: str):
    path = Path(__file__).resolve().with_name(filename)
    if not path.exists():
        raise FileNotFoundError(f"Missing {path}; v4.7.9 must be installed next to it")
    spec = importlib.util.spec_from_file_location(module_name, path)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"Cannot import {path}")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _load_v478():
    return _load_sibling(BASE_FILENAME, "hh_ceo_daily_pnl_v478_base")


def _classifier():
    if "classifier" not in _STATE:
        _STATE["classifier"] = _load_sibling(CLASSIFIER_FILENAME, "hh_shopee_gift_classifier_v479")
    return _STATE["classifier"]


def _f(value: Any) -> float:
    try:
        return float(value or 0.0)
    except Exception:
        return 0.0


# ---------------------------------------------------------------------------
# Shopee item source (read-only) + classification.
# ---------------------------------------------------------------------------
def fetch_shopee_items_v479(base, fetch_all, cur, start, end, cancel_sql: str) -> List[Dict[str, Any]]:
    """Every Shopee item in [start, end] with its order status and the v4.7.9
    classification of its raw Excel row. Cached per build and predicate."""
    key = (str(start), str(end), cancel_sql)
    cache = _STATE.setdefault("items_cache", {})
    if key in cache:
        return cache[key]
    icols = base.relation_columns(cur, "shopee", "order_items")
    missing = {"order_id", "quantity", "price", "unit_cogs", "raw_payload"} - icols
    if missing:
        raise RuntimeError(f"v4.7.9 needs shopee.order_items columns {sorted(missing)} for raw gift evidence")
    gift = "COALESCE(i.is_gift,false)" if "is_gift" in icols else "false"
    sku = "i.seller_sku" if "seller_sku" in icols else "NULL::text"
    ean = "i.barcode" if "barcode" in icols else "NULL::text"
    pname = "i.product_name" if "product_name" in icols else "NULL::text"
    shop = "COALESCE(NULLIF(btrim(o.shop_label),''),'DEFAULT')"
    # Window max/rank use the DB collation, exactly like the v4.7 GROUP BY/ORDER BY.
    sql = f"""
        SELECT
            o.id AS order_id,
            o.order_date::date AS report_date,
            {shop}::text AS shop_label,
            ({cancel_sql}) AS is_cancelled,
            {sku}::text AS seller_sku,
            {ean}::text AS ean,
            max({pname}) OVER (PARTITION BY o.order_date::date, {shop}, {sku}, {ean})::text AS group_product_name,
            dense_rank() OVER (ORDER BY o.order_date::date, {shop}, {sku}, {ean}) AS group_order,
            {pname}::text AS product_name,
            COALESCE(i.quantity,0)::numeric AS quantity,
            COALESCE(i.price,0)::numeric AS price,
            COALESCE(i.unit_cogs,0)::numeric AS unit_cogs,
            {gift} AS stored_is_gift,
            i.raw_payload AS raw_payload
        FROM shopee.orders o
        JOIN shopee.order_items i ON i.order_id=o.id
        WHERE o.order_date BETWEEN %s AND %s
    """
    clf = _classifier()
    rows = fetch_all(cur, sql, (start, end))
    for r in rows:
        decision = clf.classify_raw_payload(r.pop("raw_payload", None))
        r["is_gift_v479"] = bool(decision["is_gift"])
        r["gift_rule_v479"] = decision["rule"]
        r["evidence_complete_v479"] = bool(decision["evidence_complete"])
        r["effective_price"] = decision["effective_price"]
        r["seller_subsidy"] = decision["seller_subsidy"] or 0.0
        r["platform_subsidy"] = decision["platform_subsidy"] or 0.0
        r["is_cancelled"] = bool(r.get("is_cancelled"))
        r["stored_is_gift"] = bool(r.get("stored_is_gift"))
    cache[key] = rows
    return rows


def aggregate_shopee_items_by_day(items: Sequence[Mapping[str, Any]]) -> Dict[str, Dict[str, Any]]:
    """Order-level then day-level aggregation of the v4.7.9 bridge and audit."""
    orders: Dict[Any, Dict[str, Any]] = {}
    for it in items:
        o = orders.setdefault(it["order_id"], {"day": str(it["report_date"]), "cancelled": bool(it["is_cancelled"]), "items": []})
        o["items"].append(it)
    days: Dict[str, Dict[str, Any]] = {}
    for o in orders.values():
        d = days.setdefault(o["day"], collections.defaultdict(float))
        d.setdefault("rules", collections.defaultdict(lambda: {"rows": 0, "qty": 0.0, "cogs": 0.0}))
        d.setdefault("changed", {})
        d.setdefault("name_conflicts", [])
        cancelled = o["cancelled"]
        gross_new = gross_stored = 0.0
        for it in o["items"]:
            qty, price = _f(it["quantity"]), _f(it["price"])
            list_value = price * qty
            cogs = qty * _f(it["unit_cogs"])
            subsidy = _f(it["seller_subsidy"])
            gift = bool(it["is_gift_v479"])
            if not gift:
                gross_new += list_value
            if not it["stored_is_gift"]:
                gross_stored += list_value
            # Same scope as the v4.5 Shopee item CTE: every item, cancelled items carry unit_cogs=0 from the ETL.
            d["gift_cogs" if gift else "sold_cogs"] += cogs
            d["stored_gift_cogs" if it["stored_is_gift"] else "stored_sold_cogs"] += cogs
            d["item_rows"] += 1
            rule = d["rules"][it["gift_rule_v479"]]
            rule["rows"] += 1
            rule["qty"] += qty
            rule["cogs"] += cogs
            if not it["evidence_complete_v479"]:
                d["evidence_incomplete_rows"] += 1
            if gift and _f(it["effective_price"]) > 0:
                d["gift_rows_with_positive_effective_price"] += 1
            if not gift and REVIEW_NAME_MARKER in str(it.get("product_name") or "").casefold():
                d["review_named_not_for_sale_but_paid_rows"] += 1
                d["review_named_not_for_sale_but_paid_cogs"] += cogs
                d["name_conflicts"].append({
                    "warning": NAME_CONFLICT_WARNING, "order_id": it["order_id"], "seller_sku": it.get("seller_sku"),
                    "product_name": it.get("product_name"), "quantity": qty, "gia_goc": price,
                    "gia_uu_dai": it.get("effective_price"), "seller_subsidy": subsidy, "shopee_subsidy": _f(it.get("platform_subsidy")),
                    "is_cancelled": cancelled, "in_net_sales": not cancelled,
                    "net_contribution": 0.0 if cancelled else list_value - subsidy, "cogs": cogs,
                })
            if not cancelled:
                d["seller_subsidy_all_rows_active"] += subsidy
                if gift:
                    d["free_gift_list_value_active"] += list_value
                    d["free_gift_seller_subsidy_active"] += subsidy
                    d["free_gift_platform_subsidy_active"] += _f(it["platform_subsidy"])
                else:
                    d["seller_discount_sold_rows"] += subsidy
            if gift != it["stored_is_gift"]:
                direction = "TRUE_TO_FALSE" if it["stored_is_gift"] else "FALSE_TO_TRUE"
                k = (direction, it.get("seller_sku"), it.get("product_name"))
                c = d["changed"].setdefault(k, {"direction": direction, "seller_sku": it.get("seller_sku"), "product_name": it.get("product_name"),
                                                 "rows": 0, "qty": 0.0, "list_value": 0.0, "cogs": 0.0, "cancelled_rows": 0})
                c["rows"] += 1
                c["qty"] += qty
                c["list_value"] += list_value
                c["cogs"] += cogs
                c["cancelled_rows"] += 1 if cancelled else 0
                d[f"rows_{direction.lower()}"] += 1
                d[f"cogs_{direction.lower()}"] += cogs
        d["gross_all_orders"] += gross_new
        d["gross_cancelled_orders" if cancelled else "gross_non_cancelled_orders"] += gross_new
        d["cancelled_orders_with_gross"] += 1 if (cancelled and abs(gross_new) > 0) else 0
        d["gross_all_orders_stored_flag"] += gross_stored
    return days


def _shopee_detail_v479(base, original, cur, start, end) -> List[Dict[str, Any]]:
    rows = original(cur, start, end)
    items = fetch_shopee_items_v479(base, base.fetch_all, cur, start, end, base.sql_exact_cancelled("o.status"))
    per_day = aggregate_shopee_items_by_day(items)
    for r in rows:
        day = str(r.get("report_date"))
        a = per_day.get(day) or collections.defaultdict(float)
        audit = {
            "report_date": day,
            "item_rows": int(_f(a.get("item_rows"))),
            "gross_sales_v4_7_8": _f(r.get("gross_all_orders")),
            "gross_sales_v4_7_9": _f(a.get("gross_all_orders")),
            "gross_cancelled_v4_7_8": _f(r.get("gross_cancelled_orders")),
            "gross_cancelled_v4_7_9": _f(a.get("gross_cancelled_orders")),
            "seller_discount_v4_7_8": _f(r.get("seller_discount")),
            "seller_discount_v4_7_9": _f(a.get("seller_discount_sold_rows")),
            "sold_cogs_v4_7_8": _f(r.get("sold_cogs")),
            "gift_cogs_v4_7_8": _f(r.get("gift_cogs")),
            "sold_cogs_v4_7_9": _f(a.get("sold_cogs")),
            "gift_cogs_v4_7_9": _f(a.get("gift_cogs")),
            # Reconciliation of the raw re-derivation against the stored ETL fields.
            "stored_flag_gross_replay_gap": _f(a.get("gross_all_orders_stored_flag")) - _f(r.get("gross_all_orders")),
            "stored_flag_cogs_split_gap": abs(_f(a.get("stored_sold_cogs")) - _f(r.get("sold_cogs"))) + abs(_f(a.get("stored_gift_cogs")) - _f(r.get("gift_cogs"))),
            "seller_subsidy_rowsum_gap": _f(a.get("seller_subsidy_all_rows_active")) - _f(r.get("seller_discount")),
            "total_cogs_gap": (_f(a.get("sold_cogs")) + _f(a.get("gift_cogs"))) - (_f(r.get("sold_cogs")) + _f(r.get("gift_cogs"))),
            "free_gift_list_value_active": _f(a.get("free_gift_list_value_active")),
            "free_gift_seller_subsidy_active": _f(a.get("free_gift_seller_subsidy_active")),
            "free_gift_platform_subsidy_active": _f(a.get("free_gift_platform_subsidy_active")),
            "evidence_incomplete_rows": int(_f(a.get("evidence_incomplete_rows"))),
            "gift_rows_with_positive_effective_price": int(_f(a.get("gift_rows_with_positive_effective_price"))),
            "review_named_not_for_sale_but_paid_rows": int(_f(a.get("review_named_not_for_sale_but_paid_rows"))),
            "review_named_not_for_sale_but_paid_cogs": _f(a.get("review_named_not_for_sale_but_paid_cogs")),
            "product_name_conflicts": list(a.get("name_conflicts") or []),
            "rows_true_to_false": int(_f(a.get("rows_true_to_false"))),
            "rows_false_to_true": int(_f(a.get("rows_false_to_true"))),
            "cogs_true_to_false": _f(a.get("cogs_true_to_false")),
            "cogs_false_to_true": _f(a.get("cogs_false_to_true")),
            "rules": {k: dict(v) for k, v in (a.get("rules") or {}).items()},
            "changed_skus": sorted((a.get("changed") or {}).values(), key=lambda c: (-c["cogs"], -c["list_value"], str(c["seller_sku"]))),
        }
        r.update({
            "gross_all_orders": _f(a.get("gross_all_orders")),
            "gross_non_cancelled_orders": _f(a.get("gross_non_cancelled_orders")),
            "gross_cancelled_orders": _f(a.get("gross_cancelled_orders")),
            "cancelled_orders_with_gross": int(_f(a.get("cancelled_orders_with_gross"))),
            "sold_cogs": _f(a.get("sold_cogs")),
            "gift_cogs": _f(a.get("gift_cogs")),
            "seller_discount": _f(a.get("seller_discount_sold_rows")),
        })
        _STATE.setdefault("day_audit", {})[day] = audit
    return rows


def _shopee_sku_rows_v479(base, fetch_all, cur, start, end, cancel_sql: str) -> List[Dict[str, Any]]:
    """Same row shape/grouping/order as the v4.7 Shopee SKU fact SQL, with the
    v4.7.9 sold/gift split."""
    items = fetch_shopee_items_v479(base, fetch_all, cur, start, end, cancel_sql)
    groups: Dict[Tuple[Any, ...], Dict[str, Any]] = {}
    for it in items:
        k = (str(it["report_date"]), it["shop_label"], it.get("seller_sku"), it.get("ean"))
        g = groups.get(k)
        if g is None:
            g = groups[k] = {
                "__order": int(_f(it.get("group_order"))),
                "report_date": str(it["report_date"]), "channel": "SHOPEE", "subchannel": it["shop_label"],
                "source_sku": it.get("seller_sku"), "ean": it.get("ean"), "product_name": it.get("group_product_name"),
                "sold_qty": 0.0, "gift_qty": 0.0, "return_qty": None, "cancelled_qty": 0.0,
                "sold_cogs": 0.0, "gift_cogs": 0.0, "source_net_sales": None, "__orders": set(),
            }
        qty = _f(it["quantity"])
        if it["is_cancelled"]:
            g["cancelled_qty"] += qty
            continue
        g["__orders"].add(it["order_id"])
        cogs = qty * _f(it["unit_cogs"])
        if it["is_gift_v479"]:
            g["gift_qty"] += qty
            g["gift_cogs"] += cogs
        else:
            g["sold_qty"] += qty
            g["sold_cogs"] += cogs
    out = []
    for g in sorted(groups.values(), key=lambda x: x["__order"]):
        g["source_order_count"] = float(len(g.pop("__orders")))
        g.pop("__order")
        out.append(g)
    return out


# ---------------------------------------------------------------------------
# TikTok zero-COGS resolver (read-only).
#
# The TikTok ETL stores unit_cogs from dim.product_costs, but only splits combos
# on "+": "ST01172 x 2" and approved short aliases such as "1172" are stored with
# unit_cogs=0 although the base product has an authoritative cost. For item rows
# stored with unit_cogs=0 only, this resolver re-derives the unit COGS with the
# SAME identity and composite rules the inventory/Top20 layer already uses:
#   composite -> v4.7.4 parse_composite_sku (approved bundle map, "A+B", "A x N")
#   identity  -> exact dim.product_costs code, or approved v4.7.6 short SKU -> EAN
#   cost      -> dim.product_costs; every identity of one product must agree
# A row resolves only when every component resolves; nothing is approximated.
# ---------------------------------------------------------------------------
TIKTOK_COGS_KEY = "tiktok_cogs_resolution_v4_7_9"
TIKTOK_SKU_SQL_MARKERS = ("'TIKTOK'::text AS channel", "FROM tiktok.orders_pnl o")
COST_TOL = 0.005


def _cost_key(value: Any) -> str:
    """Exact code, boundary noise only (same intent as etl_common.clean_code)."""
    if value is None:
        return ""
    text = unicodedata.normalize("NFC", str(value)).replace("﻿", "").replace("​", "").replace("\xa0", " ").strip()
    return "" if text.upper() in {"", "NAN", "NONE", "NULL", "NAT"} else text


class TikTokCostResolver:
    def __init__(self, costs: Mapping[str, float], alias_master: Mapping[str, Any], bundle_map: Mapping[str, Any], parse_composite, norm):
        self.costs = costs
        self.short_to_ean = alias_master.get("short_to_ean") or {}
        self.ean_to_shorts: Dict[str, List[str]] = collections.defaultdict(list)
        for row in alias_master.get("approved_rows") or []:
            self.ean_to_shorts[str(row["canonical_ean"])].append(str(row["short_sku"]))
        self.bundle_map = bundle_map
        self.parse_composite = parse_composite
        self.norm = norm
        self._cache: Dict[str, Dict[str, Any]] = {}

    def component(self, token: str) -> Dict[str, Any]:
        key = _cost_key(token)
        ean = key if re.fullmatch(r"\d{8,14}", key) else self.short_to_ean.get(self.norm(key))
        identities = [key] + ([ean] + self.ean_to_shorts.get(ean, []) if ean else [])
        found = {k: float(self.costs[k]) for k in dict.fromkeys(identities) if k in self.costs}
        positive = {k: v for k, v in found.items() if v > 0}
        out = {"component_sku": token, "ean": ean, "cost_identities": found}
        if not positive:
            return dict(out, status="MISSING_AUTHORITATIVE_COST", unit_cogs=None, method=None)
        if max(positive.values()) - min(positive.values()) > COST_TOL:
            return dict(out, status="COST_CONFLICT", unit_cogs=None, method=None)
        method = "EXACT_COST_CODE" if key in positive else ("APPROVED_SHORT_SKU_TO_EAN" if key != ean else "EXACT_EAN")
        return dict(out, status="RESOLVED", unit_cogs=next(iter(positive.values())), method=method)

    def resolve(self, raw_sku: Any) -> Dict[str, Any]:
        sku = str(raw_sku or "")
        if sku in self._cache:
            return self._cache[sku]
        parts = self.parse_composite(sku, self.bundle_map)
        composite = bool(parts)
        if not parts:
            parts = [{"component_sku": sku.strip(), "qty_per_bundle": 1.0, "source": "SINGLE_SKU"}]
        comps = []
        for p in parts:
            c = self.component(p["component_sku"])
            c.update(qty_per_bundle=float(p["qty_per_bundle"]), composite_source=p.get("source"))
            comps.append(c)
        bad = [c for c in comps if c["status"] != "RESOLVED"]
        res = {
            "source_sku": sku,
            "is_composite": composite,
            "components": comps,
            "status": (bad[0]["status"] if bad else "RESOLVED"),
            "unit_cogs": None if bad else round(sum(c["qty_per_bundle"] * c["unit_cogs"] for c in comps), 6),
        }
        self._cache[sku] = res
        return res


def _tiktok_resolver(base, cur) -> TikTokCostResolver:
    if "tiktok_resolver" not in _STATE:
        cfg = _STATE["tiktok_resolver_cfg"]
        rows = base.fetch_all(cur, "SELECT ma, gia_von FROM dim.product_costs", ())
        costs: Dict[str, float] = {}
        dupes: List[str] = []
        for r in rows:
            k = _cost_key(r.get("ma"))
            if not k:
                continue
            v = _f(r.get("gia_von"))
            if k in costs and abs(costs[k] - v) > COST_TOL:
                dupes.append(k)
            costs[k] = v
        for k in dupes:
            costs.pop(k, None)
        _STATE["tiktok_cost_master_conflicts"] = sorted(set(dupes))
        v476, v474 = cfg["v476"], cfg["v474"]
        _STATE["tiktok_resolver"] = TikTokCostResolver(
            costs, v476.load_alias_master_v476(cfg["alias_file"]), v476.load_bundle_map_v476(cfg["bundle_file"]),
            v474.parse_composite_sku, v476._norm)
    return _STATE["tiktok_resolver"]


def fetch_tiktok_zero_cost_items(base, cur, start, end, cancel_sql: str, record_audit: bool) -> List[Dict[str, Any]]:
    """TikTok item rows stored with unit_cogs=0, with the resolver decision. Cached per build and predicate."""
    key = (str(start), str(end), cancel_sql)
    cache = _STATE.setdefault("tiktok_items_cache", {})
    if key in cache:
        return cache[key]
    icols = base.relation_columns(cur, "tiktok", "order_items")
    if not {"id", "seller_sku", "quantity", "price", "unit_cogs"}.issubset(icols):
        cache[key] = []
        return []
    ean = "i.barcode" if "barcode" in icols else "NULL::text"
    sql = f"""
        SELECT
            i.id AS item_id,
            o.order_date::date AS report_date,
            COALESCE(NULLIF(btrim(o.shop_label),''),'DEFAULT')::text AS subchannel,
            i.seller_sku::text AS source_sku,
            {ean}::text AS ean,
            COALESCE(i.quantity,0)::numeric AS quantity,
            COALESCE(i.price,0)::numeric AS price,
            ({cancel_sql}) AS cancelled
        FROM tiktok.order_items i
        JOIN tiktok.orders_pnl o
          ON o.external_order_id=i.external_order_id AND o.shop_label=i.shop_label
        WHERE o.order_date BETWEEN %s AND %s
          AND COALESCE(i.unit_cogs,0)=0
          AND COALESCE(i.quantity,0)<>0
    """
    resolver = _tiktok_resolver(base, cur)
    rows = base.fetch_all(cur, sql, (start, end))
    audit = _STATE.setdefault("tiktok_item_audit", {})
    for r in rows:
        res = resolver.resolve(r.get("source_sku"))
        qty = _f(r.get("quantity"))
        r["report_date"] = str(r["report_date"])
        r["is_gift"] = abs(_f(r.get("price"))) < 1e-12
        r["status"] = res["status"]
        r["unit_cogs_resolved"] = res["unit_cogs"] or 0.0
        r["line_cogs_resolved"] = qty * r["unit_cogs_resolved"]
        r["cancelled"] = bool(r.get("cancelled"))
        if record_audit:
            audit[r["item_id"]] = r
    cache[key] = rows
    return rows


def _tiktok_day_delta(base, cur, start, end) -> Dict[str, List[float]]:
    """Resolved [sold, gift] COGS delta per day, under the v4.5 detail cancel predicate."""
    items = fetch_tiktok_zero_cost_items(base, cur, start, end, base.sql_exact_cancelled("o.order_status"), True)
    delta: Dict[str, List[float]] = collections.defaultdict(lambda: [0.0, 0.0])
    for it in items:
        if it["cancelled"] or it["status"] != "RESOLVED":
            continue
        delta[it["report_date"]][1 if it["is_gift"] else 0] += it["line_cogs_resolved"]
    return delta


def _tiktok_scorecard_v479(base, original, cur, start, end) -> List[Dict[str, Any]]:
    """Total COGS (and the DB legacy profit built on it) for TikTok scorecard rows."""
    rows = original(cur, start, end)
    delta = _tiktok_day_delta(base, cur, start, end)
    for r in rows:
        if base.normalize_channel(r.get("channel")) != "TIKTOK":
            continue
        s, g = delta.pop(str(r.get("report_date")), [0.0, 0.0])
        r["cogs"] = _f(r.get("cogs")) + s + g
        r["legacy_profit"] = _f(r.get("legacy_profit")) - s - g
    if any(abs(s) + abs(g) > 0 for s, g in delta.values()):
        raise RuntimeError(f"v4.7.9 TikTok COGS resolver: resolved items on days without a TikTok scorecard row: {sorted(delta)}")
    return rows


def _tiktok_detail_v479(base, original, cur, start, end) -> List[Dict[str, Any]]:
    rows = original(cur, start, end)
    delta = _tiktok_day_delta(base, cur, start, end)
    for r in rows:
        s, g = delta.pop(str(r.get("report_date")), [0.0, 0.0])
        r["sold_cogs"] = _f(r.get("sold_cogs")) + s
        r["gift_cogs"] = _f(r.get("gift_cogs")) + g
    if any(abs(s) + abs(g) > 0 for s, g in delta.values()):
        raise RuntimeError(f"v4.7.9 TikTok COGS resolver: resolved items on days without a TikTok detail row: {sorted(delta)}")
    return rows


def _tiktok_sku_rows_v479(base, rows: List[Dict[str, Any]], cur, start, end, cancel_sql: str) -> List[Dict[str, Any]]:
    items = fetch_tiktok_zero_cost_items(base, cur, start, end, cancel_sql, False)
    delta: Dict[Tuple[Any, ...], List[float]] = collections.defaultdict(lambda: [0.0, 0.0])
    for it in items:
        if it["cancelled"] or it["status"] != "RESOLVED":
            continue
        k = (it["report_date"], it["subchannel"], it.get("source_sku"), it.get("ean"))
        delta[k][1 if it["is_gift"] else 0] += it["line_cogs_resolved"]
    for r in rows:
        k = (str(r.get("report_date")), r.get("subchannel"), r.get("source_sku"), r.get("ean"))
        s, g = delta.pop(k, [0.0, 0.0])
        r["sold_cogs"] = _f(r.get("sold_cogs")) + s
        r["gift_cogs"] = _f(r.get("gift_cogs")) + g
    if delta:
        raise RuntimeError(f"v4.7.9 TikTok COGS resolver: {len(delta)} resolved SKU groups missing from the v4.7 SKU fact: {sorted(delta)[:5]}")
    return rows


def build_tiktok_cogs_audit(report_dates: Sequence[str], prev_dates: Sequence[str]) -> Dict[str, Any]:
    items = list((_STATE.get("tiktok_item_audit") or {}).values())
    resolver: Optional[TikTokCostResolver] = _STATE.get("tiktok_resolver")

    def summarise(dates: Sequence[str]) -> Dict[str, Any]:
        wanted = set(dates)
        by_sku: Dict[str, Dict[str, Any]] = {}
        for it in items:
            if it["report_date"] not in wanted or it["cancelled"]:
                continue
            s = by_sku.setdefault(it["source_sku"], {"source_sku": it["source_sku"], "status": it["status"], "qty": 0.0,
                                                     "sold_qty": 0.0, "gift_qty": 0.0, "cogs_before": 0.0, "cogs_after": 0.0,
                                                     "unit_cogs_resolved": it["unit_cogs_resolved"] if it["status"] == "RESOLVED" else None,
                                                     "dates": set()})
            q = _f(it["quantity"])
            s["qty"] += q
            s["gift_qty" if it["is_gift"] else "sold_qty"] += q
            s["cogs_after"] += it["line_cogs_resolved"] if it["status"] == "RESOLVED" else 0.0
            s["dates"].add(it["report_date"])
        out = []
        for s in sorted(by_sku.values(), key=lambda x: x["source_sku"]):
            res = resolver.resolve(s["source_sku"]) if resolver else {}
            out.append(dict(s, dates=sorted(s["dates"]), is_composite=res.get("is_composite"), components=res.get("components")))
        return {
            "skus": out,
            "resolved_cogs_delta": sum(s["cogs_after"] for s in out),
            "resolved_skus": sum(1 for s in out if s["status"] == "RESOLVED"),
            "unresolved_skus": sum(1 for s in out if s["status"] != "RESOLVED"),
        }

    cur, prev = summarise(report_dates), summarise(prev_dates)
    by_day: Dict[str, List[float]] = collections.defaultdict(lambda: [0.0, 0.0])
    for it in items:
        if not it["cancelled"] and it["status"] == "RESOLVED":
            by_day[it["report_date"]][1 if it["is_gift"] else 0] += it["line_cogs_resolved"]
    return {
        "rule": ("Only TikTok item rows stored with unit_cogs=0 are re-derived. Composite: v4.7.4 parse_composite_sku "
                 "(approved bundle map, explicit 'A+B' / 'A x N'). Identity: exact dim.product_costs code or approved "
                 "v4.7.6 short SKU -> EAN; all costed identities of one product must agree. Partial composites are not costed."),
        "formula": "combo_unit_cogs = Σ component_unit_cogs × qty_per_bundle; line_cogs = quantity × combo_unit_cogs",
        "cost_master_conflicting_codes": _STATE.get("tiktok_cost_master_conflicts") or [],
        "current_mtd": cur,
        "previous_mtd": prev,
        "delta_by_day": {d: {"sold_cogs": v[0], "gift_cogs": v[1]} for d, v in sorted(by_day.items())},
    }


# ---------------------------------------------------------------------------
# Build-scoped source hooks.
# ---------------------------------------------------------------------------
def _patch_v45(module) -> None:
    original = module.fetch_shopee_detail
    if getattr(original, "__v479__", False):
        return

    def fetch_shopee_detail(cur, start, end):
        return _shopee_detail_v479(module, original, cur, start, end)

    fetch_shopee_detail.__v479__ = True
    module.fetch_shopee_detail = fetch_shopee_detail
    _STATE["patched"]["v4_5.fetch_shopee_detail"] += 1

    original_tiktok = module.fetch_tiktok_detail

    def fetch_tiktok_detail(cur, start, end):
        return _tiktok_detail_v479(module, original_tiktok, cur, start, end)

    fetch_tiktok_detail.__v479__ = True
    module.fetch_tiktok_detail = fetch_tiktok_detail
    _STATE["patched"]["v4_5.fetch_tiktok_detail"] += 1

    original_scorecard = module.fetch_scorecard_range

    def fetch_scorecard_range(cur, start, end):
        return _tiktok_scorecard_v479(module, original_scorecard, cur, start, end)

    fetch_scorecard_range.__v479__ = True
    module.fetch_scorecard_range = fetch_scorecard_range
    _STATE["patched"]["v4_5.fetch_scorecard_range"] += 1


def _patch_v47(module) -> None:
    original = module._fetch_sku_daily_fact
    if getattr(original, "__v479__", False):
        return

    def _fetch_sku_daily_fact(v461, base, cur, start, end):
        source_fetch_all = base.fetch_all
        cancel_sql = module._sql_marketplace_cancelled("SHOPEE", "o.status")

        tiktok_cancel_sql = module._sql_marketplace_cancelled("TIKTOK", "o.order_status")

        def fetch_all(cur_, sql, params=()):
            if all(m in sql for m in SHOPEE_SKU_SQL_MARKERS):
                _STATE["patched"]["v4_7.shopee_sku_fact_query"] += 1
                return _shopee_sku_rows_v479(base, source_fetch_all, cur_, params[0], params[1], cancel_sql)
            if all(m in sql for m in TIKTOK_SKU_SQL_MARKERS):
                _STATE["patched"]["v4_7.tiktok_sku_fact_query"] += 1
                rows = source_fetch_all(cur_, sql, params)
                return _tiktok_sku_rows_v479(base, rows, cur_, params[0], params[1], tiktok_cancel_sql)
            return source_fetch_all(cur_, sql, params)

        base.fetch_all = fetch_all
        try:
            return original(v461, base, cur, start, end)
        finally:
            base.fetch_all = source_fetch_all

    _fetch_sku_daily_fact.__v479__ = True
    module._fetch_sku_daily_fact = _fetch_sku_daily_fact
    _STATE["patched"]["v4_7._fetch_sku_daily_fact"] += 1


@contextlib.contextmanager
def shopee_source_hooks() -> Iterator[None]:
    loader_cls = importlib.machinery.SourceFileLoader
    original_exec = loader_cls.exec_module

    def exec_module(self, module):
        original_exec(self, module)
        name = Path(getattr(module, "__file__", "") or "").name
        if name == V45_FILENAME:
            _patch_v45(module)
        elif name == V47_FILENAME:
            _patch_v47(module)

    loader_cls.exec_module = exec_module
    try:
        yield
    finally:
        loader_cls.exec_module = original_exec


# ---------------------------------------------------------------------------
# Post-processing: audit, gates, conflicts.
# ---------------------------------------------------------------------------
def _dates_between(start: str, end: str) -> List[str]:
    import datetime as dt
    a, b = dt.date.fromisoformat(start[:10]), dt.date.fromisoformat(end[:10])
    out = []
    while a <= b:
        out.append(a.isoformat())
        a += dt.timedelta(days=1)
    return out


def _sum_audits(audits: Sequence[Mapping[str, Any]]) -> Dict[str, float]:
    keys = ("gross_sales_v4_7_8", "gross_sales_v4_7_9", "seller_discount_v4_7_8", "seller_discount_v4_7_9",
            "sold_cogs_v4_7_8", "gift_cogs_v4_7_8", "sold_cogs_v4_7_9", "gift_cogs_v4_7_9",
            "rows_true_to_false", "rows_false_to_true", "cogs_true_to_false", "cogs_false_to_true",
            "evidence_incomplete_rows", "gift_rows_with_positive_effective_price",
            "review_named_not_for_sale_but_paid_rows", "review_named_not_for_sale_but_paid_cogs")
    return {k: sum(_f(a.get(k)) for a in audits) for k in keys}


def build_residual_metrics(package: Mapping[str, Any], warn_ratio: Optional[float]) -> Dict[str, Any]:
    """|other_sales_adjustment| / Net Sales per channel/day. Exposed always; a
    WARNING is raised only when an approved threshold is configured."""
    rows_out = []
    for ch in CHANNELS:
        for r in (package.get("mtd_daily_detail_by_channel") or {}).get(ch) or []:
            net, adj = _f(r.get("net_sales")), _f(r.get("other_sales_adjustment"))
            ratio = (abs(adj) / abs(net)) if abs(net) > MONEY_TOL else None
            rows_out.append({"report_date": r.get("report_date"), "channel": ch, "other_sales_adjustment": adj, "net_sales": net,
                             "abs_adjustment_to_net_ratio": ratio,
                             "exceeds_threshold": (ratio is not None and warn_ratio is not None and ratio > warn_ratio)})
    return {"threshold": warn_ratio, "threshold_status": "CONFIGURED" if warn_ratio is not None else "NOT_APPROVED_EXPOSE_ONLY", "rows": rows_out}


def load_open_conflicts(path: Optional[Path]) -> List[Dict[str, Any]]:
    if not path or not path.exists():
        return []
    with path.open("r", encoding="utf-8-sig", newline="") as fh:
        return [{k: (v or "").strip() for k, v in row.items()} for row in csv.DictReader(fh) if (row.get("conflict_id") or "").strip()]


def detect_missing_tiktok_cost(package: Mapping[str, Any], gift_master: Mapping[str, Any], norm=lambda s: str(s or "").strip().casefold()) -> List[Dict[str, Any]]:
    """TikTok SKUs pushed (sold/gift qty > 0) with zero unit COGS and no approved
    non-revenue gift identity. Reported only; no cost is invented."""
    acc: Dict[str, Dict[str, Any]] = {}
    for r in package.get("sku_daily_fact") or []:
        if r.get("channel") != "TIKTOK":
            continue
        sku = str(r.get("source_sku") or "")
        qty = _f(r.get("sold_qty")) + _f(r.get("gift_qty"))
        if qty > 0 and abs(_f(r.get("sold_cogs")) + _f(r.get("gift_cogs"))) < 1e-9 and norm(sku) not in gift_master:
            a = acc.setdefault(sku, {"channel": "TIKTOK", "source_sku": sku, "qty_mtd": 0.0, "dates": set(), "status": "MISSING_AUTHORITATIVE_COST"})
            a["qty_mtd"] += qty
            a["dates"].add(str(r.get("report_date")))
    return [dict(v, dates=sorted(v["dates"])) for v in sorted(acc.values(), key=lambda x: x["source_sku"])]


def _validate_shopee_gates(package: Mapping[str, Any], audits: Mapping[str, Mapping[str, Any]], vat_rate_shopee: float) -> Tuple[List[str], List[str]]:
    errors: List[str] = []
    warnings: List[str] = []
    for day, a in sorted(audits.items()):
        if a["gift_rows_with_positive_effective_price"]:
            errors.append(f"v4.7.9 Gate 1 {day}: {a['gift_rows_with_positive_effective_price']} Shopee gift rows have a positive effective price")
        for rule in a["rules"]:
            if rule.startswith("FREE_GIFT") and rule not in _classifier().GIFT_RULES:
                errors.append(f"v4.7.9 Gate 2 {day}: gift rule {rule} is not approved")
        if a["evidence_incomplete_rows"]:
            errors.append(f"v4.7.9 Gate 2 {day}: {a['evidence_incomplete_rows']} Shopee item rows lack 'Giá ưu đãi' raw evidence")
        for key in ("stored_flag_gross_replay_gap", "stored_flag_cogs_split_gap", "seller_subsidy_rowsum_gap", "total_cogs_gap"):
            if abs(_f(a.get(key))) > MONEY_TOL:
                errors.append(f"v4.7.9 raw reconciliation {day}: {key}={_f(a.get(key)):,.2f}")
    for block in DAILY_ROW_BLOCKS:
        rows = (package.get(block) or {}).get("SHOPEE") or []
        for r in rows:
            gap = _f(r.get("cogs_total")) - _f(r.get("sold_cogs")) - _f(r.get("gift_cogs"))
            if abs(gap) > MONEY_TOL:
                errors.append(f"v4.7.9 Gate 3 {block}.SHOPEE {r.get('report_date')}: sold+gift-cogs_total gap {gap:,.2f}")
    for block in DAILY_ROW_BLOCKS:
        for ch, rows in (package.get(block) or {}).items():
            for r in rows or []:
                gap = (_f(r.get("gross_sales")) - _f(r.get("gross_cancelled_sales")) - _f(r.get("seller_discount"))
                       - _f(r.get("seller_voucher")) - _f(r.get("other_sales_adjustment")) - _f(r.get("net_sales")))
                if abs(gap) > MONEY_TOL:
                    errors.append(f"v4.7.9 Gate 4 {block}.{ch} {r.get('report_date')}: revenue bridge gap {gap:,.2f}")
    if abs(vat_rate_shopee) < 1e-12:
        fact: Dict[str, List[float]] = collections.defaultdict(lambda: [0.0, 0.0])
        for r in package.get("sku_daily_fact") or []:
            if r.get("channel") == "SHOPEE":
                fact[str(r.get("report_date"))][0] += _f(r.get("sold_cogs"))
                fact[str(r.get("report_date"))][1] += _f(r.get("gift_cogs"))
        for r in (package.get("mtd_daily_detail_by_channel") or {}).get("SHOPEE") or []:
            s, g = fact.get(str(r.get("report_date")), [0.0, 0.0])
            if abs(s - _f(r.get("sold_cogs"))) > MONEY_TOL or abs(g - _f(r.get("gift_cogs"))) > MONEY_TOL:
                errors.append(f"v4.7.9 SKU fact parity SHOPEE {r.get('report_date')}: fact sold/gift {s:,.2f}/{g:,.2f} != daily {_f(r.get('sold_cogs')):,.2f}/{_f(r.get('gift_cogs')):,.2f}")
    else:
        warnings.append("v4.7.9 SKU fact parity skipped: SHOPEE VAT rate configured (daily rows are VAT-adjusted, SKU facts are not)")
    return errors, warnings


def postprocess_v479(
    package: MutableMapping[str, Any],
    v474,
    gift_master: Mapping[str, Any],
    conflicts_file: Optional[Path],
    residual_warn_ratio: Optional[float],
    norm=lambda s: str(s or "").strip().casefold(),
) -> None:
    patched = dict(_STATE.get("patched") or {})
    meta = package.setdefault("metadata", {})
    periods = meta.get("mtd_comparison_periods") or {}
    report_date = str(meta.get("report_date"))
    month_start = report_date[:8] + "01"
    current_dates = _dates_between(month_start, report_date)
    prev_dates = _dates_between(periods["previous_start"], periods["previous_end"]) if periods.get("previous_start") else []
    day_audit = _STATE.get("day_audit") or {}
    audits = {d: day_audit[d] for d in current_dates + prev_dates if d in day_audit}

    if patched.get("v4_5.fetch_shopee_detail", 0) < 1 or patched.get("v4_7.shopee_sku_fact_query", 0) < 1:
        v474._append_error(package, f"v4.7.9 Shopee source hooks did not run: {patched}")
    if min(patched.get(k, 0) for k in ("v4_5.fetch_tiktok_detail", "v4_5.fetch_scorecard_range", "v4_7.tiktok_sku_fact_query")) < 1:
        v474._append_error(package, f"v4.7.9 TikTok COGS resolver hooks did not run: {patched}")
    tiktok_cogs = build_tiktok_cogs_audit(current_dates, prev_dates)
    package[TIKTOK_COGS_KEY] = tiktok_cogs
    for code in tiktok_cogs["cost_master_conflicting_codes"]:
        v474._append_warning(package, f"v4.7.9 dim.product_costs has conflicting duplicate cost rows for {code}; code not used by the TikTok COGS resolver")

    vat = _f(((package.get("data_quality") or {}).get("vat_rates") or {}).get("SHOPEE"))
    errors, warnings = _validate_shopee_gates(package, audits, vat)
    for e in errors:
        v474._append_error(package, e)
    for w in warnings:
        v474._append_warning(package, w)

    residual = build_residual_metrics(package, residual_warn_ratio)
    package[RESIDUAL_KEY] = residual
    for r in residual["rows"]:
        if r["exceeds_threshold"]:
            v474._append_warning(package, f"v4.7.9 Gate 5 {r['channel']} {r['report_date']}: |other_sales_adjustment|/Net = {r['abs_adjustment_to_net_ratio']:.2%} exceeds {residual_warn_ratio:.2%}")

    clf = _classifier()
    package[AUDIT_KEY] = {
        "classifier_version": clf.CLASSIFIER_VERSION,
        "rule": "FREE_GIFT <=> raw 'Giá ưu đãi' <= 0 (fallback 'Giá gốc' <= 0 only when 'Giá ưu đãi' is blank). Product-name keywords are not used.",
        "source": "shopee.order_items.raw_payload (full Excel row stored by shopee_etl.py); stored is_gift is audit-only",
        "revenue_bridge": "Gross = Σ Giá gốc×qty of SOLD rows (all statuses); seller_discount = Σ Người bán trợ giá of SOLD rows (non-cancelled); voucher/Net unchanged; other_sales_adjustment derived",
        "hooks": patched,
        "current_mtd": _sum_audits([audits[d] for d in current_dates if d in audits]),
        "previous_mtd": _sum_audits([audits[d] for d in prev_dates if d in audits]),
        "days": {d: audits[d] for d in sorted(audits)},
    }

    cur_review = package[AUDIT_KEY]["current_mtd"]
    if cur_review["review_named_not_for_sale_but_paid_rows"]:
        v474._append_warning(package, (
            f"v4.7.9 {NAME_CONFLICT_WARNING} Shopee: {cur_review['review_named_not_for_sale_but_paid_rows']:,.0f} MTD rows named "
            f"'{REVIEW_NAME_MARKER}' were charged a positive effective price and stay SOLD "
            f"(COGS {cur_review['review_named_not_for_sale_but_paid_cogs']:,.2f}); see {AUDIT_KEY}.days.*.product_name_conflicts"))

    conflicts = [c for c in load_open_conflicts(conflicts_file)
                 if not c.get("report_date") or c["report_date"] in current_dates or c["report_date"] in prev_dates]
    missing_cost = detect_missing_tiktok_cost(package, gift_master, norm)
    package[CONFLICTS_KEY] = {"source_file": str(conflicts_file) if conflicts_file else None, "conflicts": conflicts, "missing_authoritative_cost": missing_cost}
    for c in conflicts:
        v474._append_warning(package, f"v4.7.9 {c.get('status')} {c.get('conflict_id')} ({c.get('channel')} {c.get('report_date') or 'all dates'}): {c.get('subject')} — decision owner: {c.get('decision_owner')}")
    for m in missing_cost:
        v474._append_warning(package, f"v4.7.9 MISSING_AUTHORITATIVE_COST TIKTOK {m['source_sku']}: qty {m['qty_mtd']:,.0f} MTD with 0 COGS on {', '.join(m['dates'])}; no cost invented")

    # Rule descriptions that changed with the classifier.
    for key in ("sku_daily_fact", "reporting_sku_daily_fact_v4_7_5"):
        for r in package.get(key) or []:
            if r.get("channel") == "SHOPEE":
                r["gift_classification_rule"] = SHOPEE_GIFT_RULE_TEXT
                r["sold_classification_rule"] = "non-cancelled item and not v4.7.9 free gift"
    policy = package.get("report_rendering_policy") or {}
    if isinstance(policy.get("cogs_split_sources"), MutableMapping):
        policy["cogs_split_sources"]["SHOPEE"] = SHOPEE_GIFT_RULE_TEXT
        policy["cogs_split_sources"]["TIKTOK"] = str(policy["cogs_split_sources"].get("TIKTOK") or "") + "; v4.7.9 re-costs stored unit_cogs=0 rows via " + TIKTOK_COGS_KEY
    rules = package.get("pnl_rules")
    if isinstance(rules, MutableMapping):
        rules["gross_sales"] = "Gross Sales includes all order statuses; Shopee free gifts (raw 'Giá ưu đãi' <= 0) are excluded, paid gift sets are sold merchandise (v4.7.9)."
        rules["cogs_split"] = str(rules.get("cogs_split") or "").replace("SHOPEE uses shopee.order_items.is_gift", "SHOPEE uses the v4.7.9 raw 'Giá ưu đãi' <= 0 classifier")
        rules["v4_7_9_scope"] = ("Shopee: gift classification + row-level revenue bridge (Net Sales, total COGS, GM1, CM1, CM2, Profit, orders and cancellations unchanged). "
                                 "TikTok: zero-COGS rows re-derived from authoritative base cost (composite 'A x N' / approved short-SKU alias); "
                                 "TikTok COGS-derived metrics change by exactly " + TIKTOK_COGS_KEY + ".delta_by_day; Net Sales unchanged.")
    audit474 = package.get("shopee_gift_classification_audit_v4_7_4")
    if isinstance(audit474, MutableMapping):
        audit474["classification_source"] = SHOPEE_GIFT_RULE_TEXT

    meta["package_version"] = PACKAGE_VERSION
    meta["package_version_int"] = PACKAGE_VERSION_INT
    meta["upgrade_scope_v4_7_9"] = (
        "Shopee gift classification from raw effective price (no name keywords) and row-level Shopee revenue bridge. "
        "Gross Sales / seller discount / other adjustment and the sold-vs-gift COGS split may change; protected financial metrics unchanged. "
        "TikTok zero-COGS item rows with a deterministic authoritative cost are re-costed (see " + TIKTOK_COGS_KEY + "); Net Sales unchanged."
    )
    cur = package[AUDIT_KEY]["current_mtd"]
    dq = package.setdefault("data_quality", {})
    dq["v4_7_9_scope"] = {
        "hooks": patched,
        "audited_days": len(audits),
        "current_mtd_rows_true_to_false": cur["rows_true_to_false"],
        "current_mtd_rows_false_to_true": cur["rows_false_to_true"],
        "open_conflicts": len(conflicts),
        "missing_authoritative_cost_skus": len(missing_cost),
        "tiktok_cogs_resolved_skus_current_mtd": tiktok_cogs["current_mtd"]["resolved_skus"],
        "tiktok_cogs_resolved_delta_current_mtd": tiktok_cogs["current_mtd"]["resolved_cogs_delta"],
        "tiktok_cogs_resolved_delta_previous_mtd": tiktok_cogs["previous_mtd"]["resolved_cogs_delta"],
        "residual_threshold_status": residual["threshold_status"],
    }
    v474._refresh_dq(package)


def build_package(
    report_date_str: str,
    compare_mode: str,
    explicit_compare_date: Optional[str],
    vat_rates: Mapping[str, float],
    alias_file: Path,
    bundle_file: Path,
    gift_master_file: Path,
    conflicts_file: Optional[Path] = None,
    residual_warn_ratio: Optional[float] = None,
    include_growth_context: bool = True,
    require_targets: bool = True,
    require_inventory: bool = True,
    require_top20_mapping: bool = True,
    picare_scope_file: Optional[Path] = None,
):
    _reset_state()
    v478 = _load_v478()
    _cfg_v477, cfg_v476, _cfg_v475, cfg_v474, _cfg_v47 = v478._load_chain()
    _STATE["tiktok_resolver_cfg"] = {"v476": cfg_v476, "v474": cfg_v474, "alias_file": alias_file, "bundle_file": bundle_file}
    with shopee_source_hooks():
        base45, package = v478.build_package(
            report_date_str, compare_mode, explicit_compare_date, vat_rates,
            alias_file, bundle_file, gift_master_file,
            include_growth_context=include_growth_context,
            require_targets=require_targets,
            require_inventory=require_inventory,
            require_top20_mapping=require_top20_mapping,
        )
        _v477, v476, _v475, v474, _v47 = v478._load_chain()
    gift_master = v476.load_non_revenue_gift_master(gift_master_file)
    postprocess_v479(package, v474, gift_master, conflicts_file, residual_warn_ratio, norm=v476._norm)
    # Owner decision 2026-12-04: Picare group reported as GT_PICARE (out of displayed GT / GT_NV001).
    picare = _load_sibling(PICARE_FILENAME, "hh_gt_picare_split_v479")
    picare.apply(package, base45, _v475, v474, _v47, v476, v478, alias_file, bundle_file, gift_master_file,
                 picare_scope_file or (Path(__file__).resolve().parents[1] / picare.DEFAULT_SCOPE_FILE),
                 require_top20_mapping=require_top20_mapping)
    base45.PACKAGE_VERSION = PACKAGE_VERSION
    base45.PACKAGE_VERSION_INT = PACKAGE_VERSION_INT
    return base45, base45.clean(package)


def markdown_shopee_gift(package: Mapping[str, Any]) -> str:
    audit = package.get(AUDIT_KEY) or {}
    cur = audit.get("current_mtd") or {}
    lines = ["", "## Shopee gift classification v4.7.9", "",
             f"- Rule: {audit.get('rule')}",
             f"- MTD Gross Sales: {cur.get('gross_sales_v4_7_8', 0):,.0f} (v4.7.8) -> {cur.get('gross_sales_v4_7_9', 0):,.0f}",
             f"- MTD sold/gift COGS: {cur.get('sold_cogs_v4_7_8', 0):,.2f}/{cur.get('gift_cogs_v4_7_8', 0):,.2f} -> {cur.get('sold_cogs_v4_7_9', 0):,.2f}/{cur.get('gift_cogs_v4_7_9', 0):,.2f}",
             f"- Rows gift->sold: {cur.get('rows_true_to_false', 0):,.0f}; sold->gift: {cur.get('rows_false_to_true', 0):,.0f}"]
    for c in (package.get(CONFLICTS_KEY) or {}).get("conflicts") or []:
        lines.append(f"- {c.get('status')} {c.get('conflict_id')}: {c.get('subject')}")
    for m in (package.get(CONFLICTS_KEY) or {}).get("missing_authoritative_cost") or []:
        lines.append(f"- MISSING_AUTHORITATIVE_COST TIKTOK {m['source_sku']} qty {m['qty_mtd']:,.0f}")
    return "\n".join(lines) + "\n"


# ---------------------------------------------------------------------------
# Self-test (no DB).
# ---------------------------------------------------------------------------
class _FakeBase:
    def __init__(self, rows):
        self._rows = rows

    def relation_columns(self, cur, schema, name):
        return {"order_id", "quantity", "price", "unit_cogs", "raw_payload", "is_gift", "seller_sku", "barcode", "product_name"}

    def fetch_all(self, cur, sql, params=()):
        return [dict(r) for r in self._rows]

    def sql_exact_cancelled(self, expr):
        return "false"


def self_test() -> int:
    failures: List[str] = []
    _reset_state()

    def item(order_id, day, sku, name, price, eff, sub, qty, unit, stored_gift, cancelled=False, order=1):
        raw = {"Tên sản phẩm": name, "Giá gốc": f"{price:.2f}", "Giá ưu đãi": f"{eff:.2f}", "Người bán trợ giá": f"{sub:.2f}",
               "Được Shopee trợ giá": "0.00", "Số lượng": str(qty)}
        return {"order_id": order_id, "report_date": day, "shop_label": "SHOPMALL", "is_cancelled": cancelled, "seller_sku": sku, "ean": None,
                "group_product_name": name, "group_order": order, "product_name": name, "quantity": qty, "price": price,
                "unit_cogs": 0.0 if cancelled else unit, "stored_is_gift": stored_gift, "raw_payload": raw}

    day = "2026-10-10"
    rows = [
        # paid gift-set: legacy keyword gift -> v4.7.9 SOLD
        item(1, day, "SET", 'BOX QUÀ TẶNG "NÀNG THANH LỊCH"', 605000, 385000, 660000, 3, 113580.59, True, order=1),
        # true free gift, 100% seller subsidy
        item(1, day, "BONG TAM HQ", "[QUÀ TẶNG KHÔNG BÁN] Bông", 49000, 0, 49000, 1, 7000, True, order=2),
        item(2, day, "ST01431", "Sữa tắm", 200000, 179000, 21000, 1, 40134.75, False, order=3),
        # cancelled paid set: stays in cancelled gross, COGS 0
        item(3, day, "SET", 'BOX QUÀ TẶNG "NÀNG THANH LỊCH"', 605000, 385000, 220000, 1, 113580.59, True, cancelled=True, order=1),
    ]
    fake = _FakeBase(rows)
    detail_v478 = [{"report_date": day, "gross_all_orders": 200000.0, "gross_cancelled_orders": 0.0, "gross_non_cancelled_orders": 200000.0,
                    "seller_discount": 660000 + 49000 + 21000.0, "sold_cogs": 40134.75, "gift_cogs": 3 * 113580.59 + 7000, "cancelled_orders_with_gross": 0}]
    out = _shopee_detail_v479(fake, lambda c, s, e: copy.deepcopy(detail_v478), None, day, day)[0]
    a = _STATE["day_audit"][day]
    if abs(out["gross_all_orders"] - (3 * 605000 + 200000 + 605000)) > 1e-6 or abs(out["gross_cancelled_orders"] - 605000) > 1e-6:
        failures.append(f"paid set must enter Gross (incl. cancelled): {out['gross_all_orders']} / {out['gross_cancelled_orders']}")
    if abs(out["seller_discount"] - (660000 + 21000)) > 1e-6:
        failures.append(f"free-gift subsidy must not stay in seller_discount: {out['seller_discount']}")
    if abs(out["gift_cogs"] - 7000) > 1e-6 or abs(out["sold_cogs"] - (3 * 113580.59 + 40134.75)) > 1e-6:
        failures.append(f"COGS split wrong: {out['sold_cogs']} / {out['gift_cogs']}")
    if abs(a["total_cogs_gap"]) > 1e-6 or abs(a["seller_subsidy_rowsum_gap"]) > 1e-6 or abs(a["stored_flag_gross_replay_gap"]) > 1e-6:
        failures.append(f"raw reconciliation gaps must be 0: {a}")
    if a["rows_true_to_false"] != 2 or a["rows_false_to_true"] != 0 or out["cancelled_orders_with_gross"] != 1:
        failures.append(f"confusion counts wrong: {a['rows_true_to_false']} {a['rows_false_to_true']} {out['cancelled_orders_with_gross']}")
    # Bridge residual: net = Σ all-row list − all-row subsidy − voucher (active orders).
    net = (3 * 605000 + 49000 + 200000) - (660000 + 49000 + 21000)
    resid = out["gross_all_orders"] - net - out["gross_cancelled_orders"] - out["seller_discount"]
    if abs(resid) > 1e-6:
        failures.append(f"bridge residual must be derived 0 for 100%-subsidised free gifts: {resid}")
    sku = _shopee_sku_rows_v479(fake, fake.fetch_all, None, day, day, "false")
    by = {r["source_sku"]: r for r in sku}
    if by["SET"]["sold_qty"] != 3 or by["SET"]["gift_qty"] != 0 or by["SET"]["cancelled_qty"] != 1 or by["BONG TAM HQ"]["gift_qty"] != 1:
        failures.append(f"SKU fact split wrong: {by}")
    if [r["source_sku"] for r in sku] != ["SET", "BONG TAM HQ", "ST01431"]:
        failures.append(f"SKU fact order must follow the DB group order: {[r['source_sku'] for r in sku]}")
    pkg = {"mtd_daily_detail_by_channel": {"SHOPEE": [{"report_date": day, "gross_sales": 100.0, "gross_cancelled_sales": 0.0, "seller_discount": 0.0,
                                                       "seller_voucher": 0.0, "other_sales_adjustment": -50.0, "net_sales": 100.0,
                                                       "sold_cogs": 10.0, "gift_cogs": 5.0, "cogs_total": 20.0}]}}
    errs, _w = _validate_shopee_gates(pkg, {}, 0.0)
    if not any("Gate 3" in e for e in errs) or not any("Gate 4" in e for e in errs):
        failures.append(f"Gate 3/4 must fire on broken fixture: {errs}")
    res = build_residual_metrics(pkg, None)
    if res["rows"][0]["abs_adjustment_to_net_ratio"] != 0.5 or res["rows"][0]["exceeds_threshold"]:
        failures.append("residual ratio must be exposed without a threshold")
    if not build_residual_metrics(pkg, 0.1)["rows"][0]["exceeds_threshold"]:
        failures.append("configured threshold must flag")

    v474 = _load_sibling("build_ceo_daily_pnl_package_v4_7_4.py", "hh_ceo_daily_pnl_v474_selftest")
    alias = {"short_to_ean": {"1172": "3574661701172", "st01172": "3574661701172", "1356x": "3574661709999"},
             "approved_rows": [{"canonical_ean": "3574661701172", "short_sku": "ST01172"}, {"canonical_ean": "3574661701172", "short_sku": "1172"},
                               {"canonical_ean": "3574661709999", "short_sku": "1356x"}]}
    costs = {"ST01172": 40134.75, "3574661701172": 40134.75, "ST01318": 40134.75, "3574661709999": 10.0, "ST09999": 0.0}
    rv = TikTokCostResolver(costs, alias, {}, v474.parse_composite_sku, lambda x: str(x or "").strip().casefold())
    checks = {
        "ST01172 x 2": ("RESOLVED", 80269.5), "1172": ("RESOLVED", 40134.75), "ST01318 + ST01172": ("RESOLVED", 80269.5),
        "1356": ("MISSING_AUTHORITATIVE_COST", None), "TUIQUALPT": ("MISSING_AUTHORITATIVE_COST", None),
        "ST01172 x 2+TUIQUALPT": ("MISSING_AUTHORITATIVE_COST", None), "ST09999": ("MISSING_AUTHORITATIVE_COST", None),
    }
    for sku, (status, unit) in checks.items():
        got = rv.resolve(sku)
        if got["status"] != status or (unit is not None and abs(got["unit_cogs"] - unit) > 1e-6):
            failures.append(f"TikTok resolver {sku!r}: {got['status']} {got['unit_cogs']} != {status} {unit}")
    if rv.resolve("1172")["components"][0]["method"] != "APPROVED_SHORT_SKU_TO_EAN":
        failures.append("1172 must resolve through the approved alias, not by string similarity")
    rv2 = TikTokCostResolver(dict(costs, ST01172=41000.0), alias, {}, v474.parse_composite_sku, lambda x: str(x or "").strip().casefold())
    if rv2.resolve("1172")["status"] != "COST_CONFLICT":
        failures.append("identities of one EAN with different costs must be COST_CONFLICT")
    _reset_state()
    if failures:
        print("SELF-TEST FAILED", file=sys.stderr)
        for f in failures:
            print("-", f, file=sys.stderr)
        return 1
    print("SELF-TEST PASSED")
    print("Paid gift-set -> SOLD, free gift -> GIFT, subsidy row-level bridge: PASS")
    print("Raw reconciliation + SKU fact shape/order: PASS")
    print("Gates 3/4/5: PASS")
    print("TikTok COGS resolver (composite x N, approved alias, missing, conflict): PASS")
    return 0


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--date", help="Report date YYYY-MM-DD")
    ap.add_argument("--compare-mode", choices=("previous_day", "previous_week_same_day", "previous_month_same_day"), default="previous_day")
    ap.add_argument("--compare-date", default=None)
    ap.add_argument("--vat-rates", default=os.getenv("DAILY_PNL_VAT_RATES", ""))
    ap.add_argument("--require-vat-rates", action="store_true")
    ap.add_argument("--without-growth-context", action="store_true")
    ap.add_argument("--allow-missing-targets", action="store_true")
    ap.add_argument("--allow-missing-inventory", action="store_true")
    ap.add_argument("--allow-unmapped-top20", action="store_true", help="Development only; do not use for production sends")
    ap.add_argument("--sku-map", default="config/product_sku_alias_master_v4_7_6.csv")
    ap.add_argument("--bundle-map", default="config/bundle_component_map_v4_7_6.csv")
    ap.add_argument("--gift-master", default="config/non_revenue_gift_skus.csv")
    ap.add_argument("--conflicts-file", default=DEFAULT_CONFLICTS_FILE)
    ap.add_argument("--residual-warn-ratio", type=float, default=None,
                    help="Approved |other_sales_adjustment|/Net threshold; omitted = expose metric only")
    ap.add_argument("--picare-scope", default="config/gt_picare_scope.csv",
                    help="GT_PICARE scope (owner decision 2026-12-04)")
    ap.add_argument("--out-dir", default="outbox/packages")
    ap.add_argument("--store-db", action="store_true")
    ap.add_argument("--self-test", action="store_true")
    args = ap.parse_args()
    if args.self_test:
        return self_test()
    if not args.date:
        ap.error("--date is required unless --self-test is used")

    v478 = _load_v478()
    v477, v476, _v475, v474, _v47 = v478._load_chain()
    base45 = v474._load_v473()._load_v472()._load_v471()._load_v47()._load_v461()._load_v46()._load_base()
    try:
        report_date = base45.parse_date(args.date).isoformat()
        vat_rates = base45.parse_vat_rates(args.vat_rates)
        if args.compare_date:
            base45.parse_date(args.compare_date)
    except Exception as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 2
    if args.require_vat_rates:
        missing = [ch for ch in base45.DAILY_PNL_SHEETS if ch not in vat_rates]
        if missing:
            print("ERROR: missing VAT rates for " + ", ".join(missing), file=sys.stderr)
            return 2

    alias_file = v476._resolve_config_path(args.sku_map, v476.DEFAULT_ALIAS_FILE)
    bundle_file = v476._resolve_config_path(args.bundle_map, v476.DEFAULT_BUNDLE_FILE)
    gift_master_file = v476._resolve_config_path(args.gift_master, v476.DEFAULT_GIFT_MASTER_FILE)
    conflicts_file = v476._resolve_config_path(args.conflicts_file, DEFAULT_CONFLICTS_FILE)
    base, package = build_package(
        report_date, args.compare_mode, args.compare_date, vat_rates, alias_file, bundle_file, gift_master_file,
        conflicts_file=conflicts_file,
        residual_warn_ratio=args.residual_warn_ratio,
        include_growth_context=not args.without_growth_context,
        require_targets=not args.allow_missing_targets,
        require_inventory=not args.allow_missing_inventory,
        require_top20_mapping=not args.allow_unmapped_top20,
        picare_scope_file=v476._resolve_config_path(args.picare_scope, "config/gt_picare_scope.csv"),
    )
    out_dir = Path(args.out_dir); out_dir.mkdir(parents=True, exist_ok=True)
    json_path = out_dir / f"ceo_daily_pnl_package_v4_7_9_{report_date}.json"
    md_path = out_dir / f"ceo_daily_pnl_package_v4_7_9_{report_date}.md"
    json_path.write_text(json.dumps(package, ensure_ascii=False, indent=2, default=base.json_default), encoding="utf-8")
    md = base.markdown_summary(package) + v477.markdown_reconciliation(package) + v478.markdown_top20(package) + markdown_shopee_gift(package)
    md_path.write_text(md, encoding="utf-8")
    if args.store_db:
        base.PACKAGE_VERSION = PACKAGE_VERSION
        base.PACKAGE_VERSION_INT = PACKAGE_VERSION_INT
        base.store_best_effort(report_date, package, md, str(json_path), str(md_path))
    dq = package.get("data_quality") or {}
    print(f"JSON package: {json_path}")
    print(f"Markdown summary: {md_path}")
    print(f"Data quality: {dq.get('status')}")
    for w in dq.get("warnings") or []:
        print("WARNING:", w)
    for e in dq.get("errors") or []:
        print("ERROR:", e)
    return 0 if dq.get("can_send") else 1


if __name__ == "__main__":
    raise SystemExit(main())
