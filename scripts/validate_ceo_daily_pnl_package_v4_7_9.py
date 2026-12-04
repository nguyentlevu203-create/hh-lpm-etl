#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Strict validator for CEO Daily P&L package v4.7.9.

Runs the full inherited v4.7.8 validator via importlib, then checks the v4.7.9
Shopee gift-classification / revenue-bridge contract:

  GATE 1  no Shopee item with a positive effective price ("Giá ưu đãi") is a gift
          (a name keyword alone can never make a gift)
  GATE 2  every Shopee gift row carries an approved price-evidence rule and no
          item row lacks the raw "Giá ưu đãi" evidence
  GATE 3  Shopee sold_cogs + gift_cogs == cogs_total on every daily row
          (current MTD, previous MTD, reporting blocks), tolerance 1 VND
  GATE 4  Gross - cancelled - discount - voucher - other_sales_adjustment == Net
          on every daily row of every channel, tolerance 1 VND
  GATE 5  |other_sales_adjustment| / Net Sales exposed for every channel/day;
          rows above an approved threshold must be WARNINGs
  plus    Shopee SKU fact sold/gift COGS == daily sold/gift COGS; raw
          re-derivation reconciles to the stored ETL fields; source hooks ran;
          open-conflict register present.
  TIKTOK  zero-COGS resolver (tiktok_cogs_resolution_v4_7_9): hooks ran, SKU fact
          sold/gift COGS == daily rows, no RESOLVED SKU is still reported as
          MISSING_AUTHORITATIVE_COST, no partially costed composite.

Optional:
  --regression-against <v4.7.8 package.json>
          same DB snapshot. Protected leaves (Net Sales, total COGS, GM1, CM1,
          CM2, Profit, orders, cancellations, costs) must match within 1 VND
          everywhere in the package; GT/MT/NHANH/TIKTOK daily rows must match
          field-for-field; every Shopee daily row keeps sold+gift == cogs_total.
          Only exception: TikTok COGS-derived leaves (sold/gift/total COGS, GM1,
          CM1, CM2, Profit, legacy profit, margins) may move, and only by exactly
          the resolver audit delta (per day on daily rows; a day / current-MTD /
          previous-MTD total elsewhere), never on a GT/MT/NHANH/SHOPEE path.
  --raw-replay-summary <json from tools/audit_shopee_gift_classifier_v4_7_9.py>
          independent raw-export replay: Shopee daily Gross, cancelled gross,
          seller discount, Net, orders, cancellations and sold/gift COGS must
          equal the package within 1 VND.
"""
from __future__ import annotations

import argparse
import collections
import importlib.util
import json
import math
import re
import sys
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple

PACKAGE_VERSION = "v4.7.9"
PACKAGE_VERSION_INT = 479
INHERITED_VALIDATOR = "validate_ceo_daily_pnl_package_v4_7_8.py"
CHANNELS: Tuple[str, ...] = ("GT", "MT", "NHANH", "SHOPEE", "TIKTOK")
MONEY_TOL = 1.0
AUDIT_KEY = "shopee_gift_classification_audit_v4_7_9"
RESIDUAL_KEY = "revenue_bridge_residual_v4_7_9"
CONFLICTS_KEY = "open_conflicts_v4_7_9"
APPROVED_GIFT_RULES = {"FREE_GIFT_EFFECTIVE_PRICE_ZERO", "FREE_GIFT_ORIGINAL_PRICE_ZERO"}
REQUIRED_CONFLICTS = {"MT_TRADE_SETTLEMENT_861564133": "2026-10-10", "NHANH_FAILED_ORDER_864354981": "2026-10-11", "GTMT_VAT_BASIS": ""}
DAILY_ROW_BLOCKS: Tuple[str, ...] = (
    "mtd_daily_detail_by_channel",
    "previous_mtd_daily_detail_by_channel",
    "reporting_mtd_daily_detail_by_channel_v4_7_5",
    "reporting_previous_mtd_daily_detail_by_channel_v4_7_5",
)
# Leaf names that may never change anywhere in the package (v4.7.8 vs v4.7.9).
PROTECTED_LEAVES = {
    "net_sales", "net_sales_source", "net_sales_mtd", "net_sales_previous_month_same_day",
    "current_net_sales", "previous_net_sales",
    "cogs_total", "cogs", "gm1", "cm1", "cm2", "profit", "legacy_profit",
    "orders", "success_orders", "cancelled_orders", "non_cancelled_orders",
    "cm1_cost_total", "cm2_cost_total", "ads_total", "affiliate_total", "backoffice_cost",
    "packaging_cost", "fixed_fee", "service_fee", "payment_fee", "cancel_related_shipping_fee",
    "payout", "estimated_payout", "seller_voucher",
}
TIKTOK_COGS_KEY = "tiktok_cogs_resolution_v4_7_9"
TIKTOK_HOOKS = ("v4_5.fetch_tiktok_detail", "v4_5.fetch_scorecard_range", "v4_7.tiktok_sku_fact_query")
# Leaves the TikTok resolver may move: +delta for COGS, -delta for the margins built on it.
TIKTOK_COGS_UP = {"sold_cogs", "gift_cogs", "cogs_total", "cogs"}
TIKTOK_COGS_DOWN = {"gm1", "cm1", "cm2", "profit", "legacy_profit"}
TIKTOK_RATIO = {"gm1_margin", "cm1_margin", "cm2_margin", "profit_margin"}
OTHER_CHANNEL_PATH = re.compile(r"(?<![A-Za-z_])(GT|MT|NHANH|SHOPEE)(?![A-Za-z_])")
# Shopee daily-row fields v4.7.9 is allowed to change.
SHOPEE_CHANGEABLE = {
    "gross_sales_source", "gross_sales", "gross_non_cancelled_sales", "gross_cancelled_sales", "cancelled_orders_with_gross",
    "seller_discount_source", "seller_discount", "other_sales_adjustment", "sales_deductions_total",
    "sales_deductions_component_sum", "sold_cogs", "gift_cogs", "gm1_margin", "cm1_margin", "cm2_margin", "profit_margin",
}


def f(value: Any) -> float:
    try:
        out = float(value or 0.0)
    except Exception:
        return 0.0
    return 0.0 if math.isnan(out) or math.isinf(out) else out


def _load_v478_validator():
    path = Path(__file__).resolve().with_name(INHERITED_VALIDATOR)
    spec = importlib.util.spec_from_file_location("hh_ceo_daily_pnl_validator_v478", path)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"Cannot import {path}")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _rows(p: Mapping[str, Any], block: str, ch: str) -> List[Mapping[str, Any]]:
    return list(((p.get(block) or {}).get(ch)) or [])


# ---------------------------------------------------------------------------
# Package gates.
# ---------------------------------------------------------------------------
def validate_shopee_v479(p: Mapping[str, Any], errors: List[str], warnings: List[str]) -> None:
    audit = p.get(AUDIT_KEY) or {}
    if not audit.get("days"):
        errors.append(f"{AUDIT_KEY}.days missing")
    hooks = audit.get("hooks") or {}
    if f(hooks.get("v4_5.fetch_shopee_detail")) < 1 or f(hooks.get("v4_7.shopee_sku_fact_query")) < 1:
        errors.append(f"v4.7.9 Shopee source hooks did not run: {hooks}")
    meta = p.get("metadata") or {}
    report_date = str(meta.get("report_date") or "")
    for row in _rows(p, "mtd_daily_detail_by_channel", "SHOPEE"):
        if str(row.get("report_date")) not in (audit.get("days") or {}):
            errors.append(f"{AUDIT_KEY} has no audit for SHOPEE {row.get('report_date')}")
    for day, a in sorted((audit.get("days") or {}).items()):
        if int(f(a.get("gift_rows_with_positive_effective_price"))):
            errors.append(f"GATE 1 {day}: {a.get('gift_rows_with_positive_effective_price')} gift rows with positive effective price")
        for rule, stat in (a.get("rules") or {}).items():
            if rule.startswith("FREE_GIFT") and rule not in APPROVED_GIFT_RULES:
                errors.append(f"GATE 2 {day}: unapproved gift rule {rule}")
            if not rule.startswith("FREE_GIFT") and not rule.startswith("SOLD_"):
                errors.append(f"GATE 2 {day}: unknown classification rule {rule}")
        if int(f(a.get("evidence_incomplete_rows"))):
            errors.append(f"GATE 2 {day}: {a.get('evidence_incomplete_rows')} item rows without 'Giá ưu đãi' evidence")
        gift_cogs_rules = sum(f(s.get("cogs")) for r, s in (a.get("rules") or {}).items() if r in APPROVED_GIFT_RULES)
        if abs(gift_cogs_rules - f(a.get("gift_cogs_v4_7_9"))) > MONEY_TOL:
            errors.append(f"GATE 2 {day}: gift COGS by approved rules {gift_cogs_rules:,.2f} != gift_cogs {f(a.get('gift_cogs_v4_7_9')):,.2f}")
        for key in ("stored_flag_gross_replay_gap", "stored_flag_cogs_split_gap", "seller_subsidy_rowsum_gap", "total_cogs_gap"):
            if abs(f(a.get(key))) > MONEY_TOL:
                errors.append(f"RAW RECON {day}: {key}={f(a.get(key)):,.2f}")

    for block in DAILY_ROW_BLOCKS:
        for r in _rows(p, block, "SHOPEE"):
            gap = f(r.get("cogs_total")) - f(r.get("sold_cogs")) - f(r.get("gift_cogs"))
            if abs(gap) > MONEY_TOL:
                errors.append(f"GATE 3 {block}.SHOPEE {r.get('report_date')}: sold+gift-cogs_total gap {gap:,.2f}")
        for ch, rows in (p.get(block) or {}).items():
            for r in rows or []:
                gap = (f(r.get("gross_sales")) - f(r.get("gross_cancelled_sales")) - f(r.get("seller_discount"))
                       - f(r.get("seller_voucher")) - f(r.get("other_sales_adjustment")) - f(r.get("net_sales")))
                if abs(gap) > MONEY_TOL:
                    errors.append(f"GATE 4 {block}.{ch} {r.get('report_date')}: bridge gap {gap:,.2f}")

    residual = p.get(RESIDUAL_KEY) or {}
    got = {(str(r.get("channel")), str(r.get("report_date"))) for r in residual.get("rows") or []}
    for ch in CHANNELS:
        for r in _rows(p, "mtd_daily_detail_by_channel", ch):
            if (ch, str(r.get("report_date"))) not in got:
                errors.append(f"GATE 5 residual metric missing for {ch} {r.get('report_date')}")
    threshold = residual.get("threshold")
    dq_warn = " | ".join((p.get("data_quality") or {}).get("warnings") or [])
    for r in residual.get("rows") or []:
        net, adj = f(r.get("net_sales")), f(r.get("other_sales_adjustment"))
        ratio = abs(adj) / abs(net) if abs(net) > MONEY_TOL else None
        if (ratio is None) != (r.get("abs_adjustment_to_net_ratio") is None) or (ratio is not None and abs(ratio - f(r.get("abs_adjustment_to_net_ratio"))) > 1e-9):
            errors.append(f"GATE 5 residual ratio wrong for {r.get('channel')} {r.get('report_date')}")
        if threshold is not None and ratio is not None and ratio > float(threshold) and f"Gate 5 {r.get('channel')} {r.get('report_date')}" not in dq_warn:
            errors.append(f"GATE 5 {r.get('channel')} {r.get('report_date')} exceeds threshold but no WARNING was raised")

    vat = f(((p.get("data_quality") or {}).get("vat_rates") or {}).get("SHOPEE"))
    if abs(vat) < 1e-12:
        fact: Dict[str, List[float]] = collections.defaultdict(lambda: [0.0, 0.0])
        for r in p.get("sku_daily_fact") or []:
            if r.get("channel") == "SHOPEE":
                fact[str(r.get("report_date"))][0] += f(r.get("sold_cogs"))
                fact[str(r.get("report_date"))][1] += f(r.get("gift_cogs"))
        for r in _rows(p, "mtd_daily_detail_by_channel", "SHOPEE"):
            s, g = fact.get(str(r.get("report_date")), [0.0, 0.0])
            if abs(s - f(r.get("sold_cogs"))) > MONEY_TOL or abs(g - f(r.get("gift_cogs"))) > MONEY_TOL:
                errors.append(f"SKU FACT PARITY SHOPEE {r.get('report_date')}: {s:,.2f}/{g:,.2f} != {f(r.get('sold_cogs')):,.2f}/{f(r.get('gift_cogs')):,.2f}")

    validate_tiktok_cogs_v479(p, hooks, errors)

    conflicts = {c.get("conflict_id"): c for c in (p.get(CONFLICTS_KEY) or {}).get("conflicts") or []}
    month = report_date[:7]
    for cid, day in REQUIRED_CONFLICTS.items():
        if (not day or day[:7] == month) and cid not in conflicts:
            errors.append(f"open conflict {cid} missing from {CONFLICTS_KEY}")
    if CONFLICTS_KEY not in p or "missing_authoritative_cost" not in (p.get(CONFLICTS_KEY) or {}):
        errors.append(f"{CONFLICTS_KEY}.missing_authoritative_cost missing")


def validate_tiktok_cogs_v479(p: Mapping[str, Any], hooks: Mapping[str, Any], errors: List[str]) -> None:
    audit = p.get(TIKTOK_COGS_KEY)
    if not isinstance(audit, Mapping):
        errors.append(f"{TIKTOK_COGS_KEY} missing")
        return
    if min(f(hooks.get(k)) for k in TIKTOK_HOOKS) < 1:
        errors.append(f"v4.7.9 TikTok COGS resolver hooks did not run: {hooks}")
    resolved = set()
    for per in ("current_mtd", "previous_mtd"):
        for s in (audit.get(per) or {}).get("skus") or []:
            comps = s.get("components") or []
            ok = bool(comps) and all(c.get("status") == "RESOLVED" and f(c.get("unit_cogs")) > 0 for c in comps)
            if (s.get("status") == "RESOLVED") != ok:
                errors.append(f"TIKTOK COGS {per} {s.get('source_sku')}: status {s.get('status')} inconsistent with components")
            if ok:
                unit = sum(f(c.get("qty_per_bundle")) * f(c.get("unit_cogs")) for c in comps)
                if abs(unit - f(s.get("unit_cogs_resolved"))) > 0.01 or abs(f(s.get("qty")) * unit - f(s.get("cogs_after"))) > MONEY_TOL:
                    errors.append(f"TIKTOK COGS {per} {s.get('source_sku')}: unit/line COGS do not follow sum(component cost x qty)")
                if per == "current_mtd":
                    resolved.add(s.get("source_sku"))
    for m in (p.get(CONFLICTS_KEY) or {}).get("missing_authoritative_cost") or []:
        if m.get("source_sku") in resolved:
            errors.append(f"TIKTOK COGS {m.get('source_sku')} RESOLVED but still reported MISSING_AUTHORITATIVE_COST")
    if abs(f(((p.get("data_quality") or {}).get("vat_rates") or {}).get("TIKTOK"))) < 1e-12:
        fact: Dict[str, List[float]] = collections.defaultdict(lambda: [0.0, 0.0])
        for r in p.get("sku_daily_fact") or []:
            if r.get("channel") == "TIKTOK":
                fact[str(r.get("report_date"))][0] += f(r.get("sold_cogs"))
                fact[str(r.get("report_date"))][1] += f(r.get("gift_cogs"))
        for r in _rows(p, "mtd_daily_detail_by_channel", "TIKTOK"):
            s_, g_ = fact.get(str(r.get("report_date")), [0.0, 0.0])
            if abs(s_ - f(r.get("sold_cogs"))) > MONEY_TOL or abs(g_ - f(r.get("gift_cogs"))) > MONEY_TOL:
                errors.append(f"SKU FACT PARITY TIKTOK {r.get('report_date')}: {s_:,.2f}/{g_:,.2f} != {f(r.get('sold_cogs')):,.2f}/{f(r.get('gift_cogs')):,.2f}")


def validate_gt_picare(p: Mapping[str, Any], errors: List[str]) -> None:
    """Owner decision 2026-12-04: Picare group = GT_PICARE child channel (independent recheck)."""
    block = p.get("gt_picare_v4_7_9")
    if not isinstance(block, Mapping):
        errors.append("gt_picare_v4_7_9 block missing (Picare must be split out of GT)")
        return
    comp = p.get("reporting_mtd_pnl_comparison_by_channel_v4_7_5") or {}
    if "GT_PICARE" not in comp:
        errors.append("reporting MTD comparison must contain GT_PICARE")
        return
    cm = comp["GT_PICARE"].get("current_mtd") or {}
    if abs(f(cm.get("ads_total"))) > MONEY_TOL:
        errors.append("GT_PICARE ads_total must be zero")
    net = f(cm.get("net_sales"))
    for field, rate in (("logistics_order_cost", 0.02), ("backoffice_cost", 0.15)):
        if abs(f(cm.get(field)) - rate * net) > MONEY_TOL:
            errors.append(f"GT_PICARE {field} must be {rate:.0%} of Net Sales")
    total = (p.get("reporting_mtd_pnl_comparison_total_v4_7_5") or {}).get("current_mtd") or {}
    for field in ("net_sales", "cogs_total", "cm2", "profit"):
        s = sum(f((comp.get(ch) or {}).get("current_mtd", {}).get(field)) for ch in ("GT", "GT_NV001", "GT_PICARE", "MT", "NHANH", "SHOPEE", "TIKTOK"))
        if abs(s - f(total.get(field))) > MONEY_TOL:
            errors.append(f"GT_PICARE split: channel sum {field} {s:,.2f} != company total {f(total.get(field)):,.2f}")
    for name, gaps in (block.get("reconciliation") or {}).items():
        for k, v in (gaps or {}).items():
            if abs(f(v)) > MONEY_TOL:
                errors.append(f"GT_PICARE reconciliation {name}.{k} gap={f(v)}")
    days = (p.get("reporting_mtd_daily_detail_by_channel_v4_7_5") or {}).get("GT_PICARE")
    if not isinstance(days, list):
        errors.append("reporting_mtd_daily_detail_by_channel_v4_7_5.GT_PICARE missing")
    elif abs(sum(f(r.get("net_sales")) for r in days) - net) > MONEY_TOL:
        errors.append("GT_PICARE daily detail does not sum to MTD")


def validate_package(p: Mapping[str, Any], alias_file: Path | None = None) -> Tuple[List[str], List[str]]:
    errors: List[str] = []
    warnings: List[str] = []
    meta = p.get("metadata") or {}
    if meta.get("package_version") != PACKAGE_VERSION:
        errors.append(f"package_version={meta.get('package_version')}, expected {PACKAGE_VERSION}")
    if meta.get("package_version_int") != PACKAGE_VERSION_INT:
        errors.append(f"package_version_int={meta.get('package_version_int')}, expected {PACKAGE_VERSION_INT}")
    v478 = _load_v478_validator()
    inherited = dict(p)
    inherited_meta = dict(meta)
    inherited_meta.update({"package_version": v478.PACKAGE_VERSION, "package_version_int": v478.PACKAGE_VERSION_INT})
    inherited["metadata"] = inherited_meta
    inh_errors, inh_warnings = v478.validate_package(inherited, alias_file=alias_file)
    errors.extend(f"[v4.7.8] {e}" for e in inh_errors)
    warnings.extend(inh_warnings)
    validate_shopee_v479(p, errors, warnings)
    validate_gt_picare(p, errors)
    dq = p.get("data_quality") or {}
    own = [e for e in errors if not e.startswith("[v4.7.8]")]
    if own and dq.get("can_send") is True:
        errors.append("builder data_quality.can_send=true although v4.7.9 gates fail")
    return list(dict.fromkeys(errors)), list(dict.fromkeys(warnings))


# ---------------------------------------------------------------------------
# Financial regression vs v4.7.8 (same DB snapshot).
# ---------------------------------------------------------------------------
def _protected_leaf_diffs(a: Any, b: Any, path: str, out: List[str], changed: collections.Counter,
                          tiktok_allowed: Optional[set] = None) -> None:
    if isinstance(a, Mapping) and isinstance(b, Mapping):
        for k in set(a) & set(b):
            sub = f"{path}.{k}"
            if k in PROTECTED_LEAVES and isinstance(a[k], (int, float)) and isinstance(b[k], (int, float)) \
                    and not isinstance(a[k], bool) and not isinstance(b[k], bool):
                d = float(a[k]) - float(b[k])
                if abs(d) > MONEY_TOL and not _tiktok_delta_allowed(sub, k, d, tiktok_allowed):
                    out.append(f"{sub}: v4.7.9 {float(a[k]):,.2f} != v4.7.8 {float(b[k]):,.2f}")
            elif isinstance(a[k], (int, float)) and isinstance(b[k], (int, float)) and not isinstance(a[k], bool) \
                    and abs(float(a[k]) - float(b[k])) > MONEY_TOL:
                changed[path.split(".")[1] + "." + str(k) if path.count(".") else str(k)] += 1
            else:
                _protected_leaf_diffs(a[k], b[k], sub, out, changed, tiktok_allowed)
    elif isinstance(a, list) and isinstance(b, list) and len(a) == len(b):
        for i, (x, y) in enumerate(zip(a, b)):
            tag = f"{i}:{x.get('channel')}" if isinstance(x, Mapping) and x.get("channel") else str(i)
            _protected_leaf_diffs(x, y, f"{path}[{tag}]", out, changed, tiktok_allowed)


def _tiktok_allowed_amounts(p479: Mapping[str, Any]) -> Tuple[Dict[str, float], set]:
    """Resolver COGS delta per day, and every scope total a protected leaf may move by."""
    audit = p479.get(TIKTOK_COGS_KEY) or {}
    by_day = {d: f(v.get("sold_cogs")) + f(v.get("gift_cogs")) for d, v in (audit.get("delta_by_day") or {}).items()}
    amounts = {round(v, 2) for v in by_day.values() if abs(v) > MONEY_TOL}
    for per in ("current_mtd", "previous_mtd"):
        v = f((audit.get(per) or {}).get("resolved_cogs_delta"))
        if abs(v) > MONEY_TOL:
            amounts.add(round(v, 2))
    return by_day, amounts


def _tiktok_delta_allowed(path: str, key: str, delta: float, allowed: Optional[set]) -> bool:
    if not allowed or OTHER_CHANNEL_PATH.search(path):
        return False
    if key in TIKTOK_COGS_UP:
        target = delta
    elif key in TIKTOK_COGS_DOWN:
        target = -delta
    else:
        return False
    return any(abs(target - v) <= MONEY_TOL for v in allowed)


def financial_regression(p479: Mapping[str, Any], p478: Mapping[str, Any]) -> Tuple[List[str], Dict[str, Any]]:
    errors: List[str] = []
    m9, m8 = p479.get("metadata") or {}, p478.get("metadata") or {}
    if m8.get("package_version") != "v4.7.8":
        errors.append(f"regression baseline is {m8.get('package_version')}, expected v4.7.8")
    if m9.get("report_date") != m8.get("report_date"):
        errors.append(f"report_date differs: {m9.get('report_date')} != {m8.get('report_date')}")

    leaf_errors: List[str] = []
    changed: collections.Counter = collections.Counter()
    tiktok_by_day, tiktok_amounts = _tiktok_allowed_amounts(p479)
    _protected_leaf_diffs(p479, p478, "$", leaf_errors, changed, tiktok_amounts)
    errors.extend(f"PROTECTED {e}" for e in leaf_errors[:300])

    deltas: Dict[str, Any] = {"shopee_by_day": {}, "tiktok_by_day": {}}
    for block in DAILY_ROW_BLOCKS:
        for ch in CHANNELS:
            a_rows, b_rows = _rows(p479, block, ch), _rows(p478, block, ch)
            if len(a_rows) != len(b_rows):
                errors.append(f"{block}.{ch}: row count {len(a_rows)} != {len(b_rows)}")
                continue
            for a, b in zip(a_rows, b_rows):
                if a.get("report_date") != b.get("report_date"):
                    errors.append(f"{block}.{ch}: report_date order differs {a.get('report_date')} != {b.get('report_date')}")
                    continue
                if ch == "TIKTOK":
                    expected = tiktok_by_day.get(str(a.get("report_date")), 0.0)
                    for k in (TIKTOK_COGS_UP | TIKTOK_COGS_DOWN) - {"sold_cogs", "gift_cogs"}:
                        if k not in a or k not in b:
                            continue
                        d = f(a.get(k)) - f(b.get(k))
                        want = expected if k in TIKTOK_COGS_UP else -expected
                        if abs(d - want) > MONEY_TOL:
                            errors.append(f"{block}.TIKTOK {a.get('report_date')}.{k}: delta {d:,.2f} != resolver delta {want:,.2f}")
                    split = (f(a.get("sold_cogs")) - f(b.get("sold_cogs"))) + (f(a.get("gift_cogs")) - f(b.get("gift_cogs")))
                    if abs(split - expected) > MONEY_TOL:
                        errors.append(f"{block}.TIKTOK {a.get('report_date')}: sold+gift COGS delta {split:,.2f} != resolver delta {expected:,.2f}")
                    if block == "mtd_daily_detail_by_channel" and abs(expected) > MONEY_TOL:
                        deltas["tiktok_by_day"][str(a.get("report_date"))] = {
                            k: (f(b.get(k)), f(a.get(k))) for k in ("net_sales", "sold_cogs", "gift_cogs", "cogs_total", "gm1", "cm1", "cm2", "profit")}
                for k in set(a) | set(b):
                    va, vb = a.get(k), b.get(k)
                    if isinstance(va, (int, float)) and isinstance(vb, (int, float)) and not isinstance(va, bool):
                        if abs(float(va) - float(vb)) <= MONEY_TOL:
                            continue
                        if ch == "SHOPEE" and k in SHOPEE_CHANGEABLE:
                            continue
                        if ch == "TIKTOK" and k in (TIKTOK_COGS_UP | TIKTOK_COGS_DOWN | TIKTOK_RATIO):
                            continue  # amounts checked against the resolver audit above
                        errors.append(f"{block}.{ch} {a.get('report_date')}.{k}: {vb} -> {va} not allowed")
                    elif va != vb and not (ch == "SHOPEE" and k in SHOPEE_CHANGEABLE) and k != "source_map":
                        errors.append(f"{block}.{ch} {a.get('report_date')}.{k}: {vb!r} -> {va!r} not allowed")
                if ch == "SHOPEE" and block == "mtd_daily_detail_by_channel":
                    deltas["shopee_by_day"][str(a.get("report_date"))] = {
                        k: (f(b.get(k)), f(a.get(k))) for k in
                        ("gross_sales", "gross_cancelled_sales", "seller_discount", "other_sales_adjustment", "net_sales",
                         "sold_cogs", "gift_cogs", "cogs_total", "gm1", "cm1", "cm2", "profit", "orders", "cancelled_orders")}
    deltas["changed_non_protected_leaves"] = dict(changed.most_common())
    return errors, deltas


# ---------------------------------------------------------------------------
# Independent raw replay check.
# ---------------------------------------------------------------------------
def raw_replay_check(p: Mapping[str, Any], summary: Mapping[str, Any]) -> List[str]:
    errors: List[str] = []
    days = summary.get("days") or {}
    mapping = {
        "gross_sales": "gross_after", "gross_cancelled_sales": "cancel_after", "seller_discount": "seller_discount_after",
        "seller_voucher": "seller_voucher", "other_sales_adjustment": "other_sales_adjustment_after", "net_sales": "net_sales",
        "orders": "orders", "cancelled_orders": "cancelled_orders", "sold_cogs": "sold_cogs_after", "gift_cogs": "gift_cogs_after",
        "cogs_total": "cogs_total",
    }
    rows = {str(r.get("report_date")): r for r in _rows(p, "mtd_daily_detail_by_channel", "SHOPEE")}
    rows.update({str(r.get("report_date")): r for r in _rows(p, "previous_mtd_daily_detail_by_channel", "SHOPEE")})
    for day, d in sorted(days.items()):
        r = rows.get(day)
        if r is None:
            errors.append(f"RAW REPLAY {day}: no SHOPEE package row")
            continue
        for pk, rk in mapping.items():
            if abs(f(r.get(pk)) - f(d.get(rk))) > MONEY_TOL:
                errors.append(f"RAW REPLAY {day}.{pk}: package {f(r.get(pk)):,.2f} != raw {f(d.get(rk)):,.2f}")
    return errors


def self_test() -> int:
    failures: List[str] = []

    def row(day, **kw):
        base = {"report_date": day, "gross_sales": 300.0, "gross_cancelled_sales": 50.0, "seller_discount": 40.0, "seller_voucher": 10.0,
                "other_sales_adjustment": 0.0, "net_sales": 200.0, "sold_cogs": 60.0, "gift_cogs": 7.0, "cogs_total": 67.0,
                "orders": 3, "cancelled_orders": 1, "gm1": 133.0, "cm1": 100.0, "cm2": 80.0, "profit": 50.0}
        base.update(kw)
        return base

    day = "2026-10-10"
    audit_day = {"rules": {"FREE_GIFT_EFFECTIVE_PRICE_ZERO": {"rows": 1, "qty": 1, "cogs": 7.0}, "SOLD_POSITIVE_EFFECTIVE_PRICE": {"rows": 2, "qty": 2, "cogs": 60.0}},
                 "gift_cogs_v4_7_9": 7.0, "gift_rows_with_positive_effective_price": 0, "evidence_incomplete_rows": 0,
                 "stored_flag_gross_replay_gap": 0, "stored_flag_cogs_split_gap": 0, "seller_subsidy_rowsum_gap": 0, "total_cogs_gap": 0}
    good = {
        "metadata": {"report_date": day},
        "mtd_daily_detail_by_channel": {ch: [row(day)] for ch in CHANNELS},
        "sku_daily_fact": [{"channel": "SHOPEE", "report_date": day, "sold_cogs": 60.0, "gift_cogs": 7.0},
                           {"channel": "TIKTOK", "report_date": day, "sold_cogs": 60.0, "gift_cogs": 7.0}],
        AUDIT_KEY: {"hooks": dict({"v4_5.fetch_shopee_detail": 1, "v4_7.shopee_sku_fact_query": 1}, **{k: 1 for k in TIKTOK_HOOKS}), "days": {day: audit_day}},
        TIKTOK_COGS_KEY: {"current_mtd": {"skus": [{"source_sku": "ST01172 x 2", "status": "RESOLVED", "qty": 1.0, "unit_cogs_resolved": 80.0, "cogs_after": 80.0,
                                                     "components": [{"component_sku": "ST01172", "qty_per_bundle": 2.0, "status": "RESOLVED", "unit_cogs": 40.0}]}],
                                          "resolved_cogs_delta": 80.0},
                          "previous_mtd": {"skus": [], "resolved_cogs_delta": 0.0},
                          "delta_by_day": {day: {"sold_cogs": 80.0, "gift_cogs": 0.0}}},
        RESIDUAL_KEY: {"threshold": None, "rows": [{"channel": ch, "report_date": day, "net_sales": 200.0, "other_sales_adjustment": 0.0, "abs_adjustment_to_net_ratio": 0.0} for ch in CHANNELS]},
        CONFLICTS_KEY: {"conflicts": [{"conflict_id": c} for c in REQUIRED_CONFLICTS], "missing_authoritative_cost": []},
        "data_quality": {"warnings": []},
    }
    e: List[str] = []
    validate_shopee_v479(good, e, [])
    if e:
        failures.append(f"clean fixture must pass: {e}")
    bad = json.loads(json.dumps(good))
    bad[AUDIT_KEY]["days"][day]["gift_rows_with_positive_effective_price"] = 2
    bad[AUDIT_KEY]["days"][day]["rules"]["FREE_GIFT_NAME_KEYWORD"] = {"rows": 1, "qty": 1, "cogs": 0}
    bad["mtd_daily_detail_by_channel"]["SHOPEE"][0]["cogs_total"] = 70.0
    bad["mtd_daily_detail_by_channel"]["TIKTOK"][0]["other_sales_adjustment"] = -9.0
    bad[RESIDUAL_KEY]["threshold"] = 0.01
    bad[RESIDUAL_KEY]["rows"][4]["other_sales_adjustment"] = -9.0
    bad[RESIDUAL_KEY]["rows"][4]["abs_adjustment_to_net_ratio"] = 0.045
    e = []
    validate_shopee_v479(bad, e, [])
    for gate in ("GATE 1", "GATE 2", "GATE 3", "GATE 4", "GATE 5"):
        if not any(x.startswith(gate) for x in e):
            failures.append(f"{gate} must fire on the broken fixture: {e}")
    bad = json.loads(json.dumps(good))
    bad[TIKTOK_COGS_KEY]["current_mtd"]["skus"][0]["components"][0]["status"] = "MISSING_AUTHORITATIVE_COST"
    bad[CONFLICTS_KEY]["missing_authoritative_cost"] = [{"source_sku": "ST01172 x 2"}]
    bad["sku_daily_fact"][1]["sold_cogs"] = 0.0
    e = []
    validate_shopee_v479(bad, e, [])
    for gate in ("inconsistent with components", "SKU FACT PARITY TIKTOK"):
        if not any(gate in x for x in e):
            failures.append(f"TikTok COGS gate '{gate}' must fire on the broken fixture: {e}")

    base = {"metadata": {"package_version": "v4.7.8", "report_date": day}, "mtd_daily_detail_by_channel": {ch: [row(day)] for ch in CHANNELS},
            "daily_summary": {"current": {"net_sales": 1000.0, "gross_sales": 1500.0}}}
    cand = json.loads(json.dumps(base))
    cand["metadata"]["package_version"] = "v4.7.9"
    cand["mtd_daily_detail_by_channel"]["SHOPEE"][0].update(gross_sales=360.0, other_sales_adjustment=60.0, sold_cogs=64.0, gift_cogs=3.0)
    cand["daily_summary"]["current"]["gross_sales"] = 1560.0
    errs, _d = financial_regression(cand, base)
    if errs:
        failures.append(f"allowed Shopee gross/split change must pass regression: {errs}")
    # TikTok resolver delta of 80 on 2026-10-10: allowed only with exact amounts.
    cand[TIKTOK_COGS_KEY] = {"delta_by_day": {day: {"sold_cogs": 80.0, "gift_cogs": 0.0}}, "current_mtd": {"resolved_cogs_delta": 80.0}}
    cand["mtd_daily_detail_by_channel"]["TIKTOK"][0].update(sold_cogs=140.0, cogs_total=147.0, gm1=53.0, cm1=20.0, cm2=0.0, profit=-30.0)
    cand["daily_summary"]["current"]["cogs_total"], base["daily_summary"]["current"]["cogs_total"] = 180.0, 100.0
    errs, _d = financial_regression(cand, base)
    if errs:
        failures.append(f"TikTok resolver delta that matches the audit must pass regression: {errs}")
    wrong = json.loads(json.dumps(cand))
    wrong["mtd_daily_detail_by_channel"]["TIKTOK"][0]["profit"] = -31.5
    wrong["mtd_daily_detail_by_channel"]["GT"][0].update(cogs_total=147.0, gm1=53.0)
    errs, _d = financial_regression(wrong, base)
    if not any("TIKTOK" in x and ".profit" in x for x in errs) or not any(".GT" in x and "cogs_total" in x for x in errs):
        failures.append(f"TikTok delta off the audit, or the same delta on GT, must fail: {errs}")
    cand["daily_summary"]["current"]["net_sales"] = 1001.5
    cand["mtd_daily_detail_by_channel"]["TIKTOK"][0]["gross_sales"] = 301.5
    errs, _d = financial_regression(cand, base)
    if not any("daily_summary.current.net_sales" in x for x in errs) or not any("TIKTOK" in x for x in errs):
        failures.append(f"protected Net change and non-Shopee change must fail: {errs}")

    if failures:
        print("SELF-TEST FAILED", file=sys.stderr)
        for x in failures:
            print("-", x, file=sys.stderr)
        return 1
    print("SELF-TEST PASSED")
    print("Gates 1-5 fire on broken fixture, clean fixture passes: PASS")
    print("Regression: protected leaves anywhere + non-Shopee isolation: PASS")
    print("TikTok COGS resolver: audit gates + exact-delta regression allowance: PASS")
    return 0


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("package", nargs="?")
    ap.add_argument("--sku-map", default=None)
    ap.add_argument("--regression-against", default=None, help="v4.7.8 package JSON built on the same DB snapshot")
    ap.add_argument("--regression-report", default=None, help="Write the regression delta report JSON here")
    ap.add_argument("--raw-replay-summary", action="append", default=[], help="Summary JSON from tools/audit_shopee_gift_classifier_v4_7_9.py")
    ap.add_argument("--xlsx", default=None, help="Rendered workbook: v4.7.8 Top20 cell-by-cell parity")
    ap.add_argument("--self-test", action="store_true")
    args = ap.parse_args()
    if args.self_test:
        return self_test()
    if not args.package:
        ap.error("package JSON path is required unless --self-test")
    path = Path(args.package)
    package = json.loads(path.read_text(encoding="utf-8"))
    alias = Path(args.sku_map) if args.sku_map else Path(__file__).resolve().parents[1] / "config/product_sku_alias_master_v4_7_6.csv"
    errors, warnings = validate_package(package, alias_file=alias)
    deltas: Dict[str, Any] = {}
    if args.regression_against:
        base = json.loads(Path(args.regression_against).read_text(encoding="utf-8"))
        reg_errors, deltas = financial_regression(package, base)
        errors.extend(reg_errors)
        if args.regression_report:
            Path(args.regression_report).write_text(json.dumps(deltas, ensure_ascii=False, indent=2), encoding="utf-8")
    for s in args.raw_replay_summary:
        errors.extend(raw_replay_check(package, json.loads(Path(s).read_text(encoding="utf-8"))))
    checked: Dict[str, int] = {}
    if args.xlsx:
        wb_errors, checked = _load_v478_validator().workbook_parity(package, Path(args.xlsx))
        errors.extend(wb_errors)
    for w in warnings:
        print("WARNING:", w)
    if errors:
        print("VALIDATION FAILED")
        for e in errors:
            print("-", e)
        return 1
    audit = (package.get(AUDIT_KEY) or {}).get("current_mtd") or {}
    print("VALIDATION PASSED")
    print(f"Package: {path}")
    print(f"Shopee MTD rows gift->sold {audit.get('rows_true_to_false', 0):,.0f}, sold->gift {audit.get('rows_false_to_true', 0):,.0f}")
    if args.regression_against:
        print(f"Financial regression vs {args.regression_against}: PASS (protected leaves unchanged within {MONEY_TOL} VND, except TikTok COGS moved by exactly the resolver audit delta)")
    for s in args.raw_replay_summary:
        print(f"Raw replay {s}: PASS")
    if args.xlsx:
        print(f"Workbook parity {args.xlsx}: PASS ({', '.join(f'{s}={n} rows' for s, n in checked.items())})")
    print("v4.7.9 Gates 1-5 + inherited v4.7.8 contract: PASS")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
