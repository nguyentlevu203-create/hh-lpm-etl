#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Strict validator for CEO Daily P&L package v4.7.8.

Runs the full inherited v4.7.7 validator (which itself runs v4.7.6) via
importlib, then independently checks the v4.7.8 reporting Top20 contract
(does not trust the builder's own ``reporting_top20_mapping_audit_v4_7_8``):

  GATE A  every visible channel's reporting Top20 is 100% resolved
  GATE B  a corrected v4.7.6 MAPPED_SINGLE row never regresses to UNMAPPED /
          AMBIGUOUS_IDENTIFIER (or any non-MAPPED_SINGLE) in reporting Top20
  GATE C  MAPPED_SINGLE EAN / stock / HN / HCM equal the corrected v4.7.6 row
          and the package inventory master (qty tolerance 1e-6)
  GATE D  both ratios recomputed from sold_qty_mtd / current_stock_qty
  GATE E  resolved bundles render MAPPED_BUNDLE_COMPONENTS, never
          COMPOSITE_REQUIRES_COMPONENT_ALLOCATION, and carry no combined stock
  GATE F  01_GT Top20 = GT-ex-NV001 reporting rows (NV001 never back in GT)

Optional:
  --regression-against <v4.7.7 package.json>
          financial regression: every protected P&L metric (GT, MT, NHANH,
          SHOPEE, TIKTOK, COMPANY) and every package block outside the v4.7.8
          Top20/SKU scope must match within 1 VND.
  --xlsx <workbook.xlsx>
          workbook parity: sheets 01_GT..05_TikTok Top20 blocks are compared
          cell-by-cell (all rows, all 14 columns + number formats) with the
          package.
"""
from __future__ import annotations

import argparse
import collections
import datetime as dt
import importlib.util
import json
import math
import sys
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple

PACKAGE_VERSION = "v4.7.8"
PACKAGE_VERSION_INT = 478
INHERITED_VALIDATOR = "validate_ceo_daily_pnl_package_v4_7_7.py"
CHANNELS: Tuple[str, ...] = ("GT", "MT", "NHANH", "SHOPEE", "TIKTOK")
QTY_TOL = 1e-6
RATIO_TOL = 1e-9
MONEY_TOL = 1.0
TOP20_KEY = "reporting_top_20_sku_by_channel_v4_7_5"
SUMMARY_KEY = "reporting_sku_inventory_summary_v4_7_5"
COMPANY_SUMMARY_KEY = "reporting_company_sku_inventory_summary_v4_7_5"
GIFT_KEY = "reporting_gift_sku_mtd_by_channel_v4_7_5"
CORRECTED_TOP20_KEY = "top_20_sku_by_channel_v4_7_4"
SPECIAL = "GT_NV001"
# v4.7.9 (owner 2026-12-04): Picare group is a second GT child; optional so pre-split packages still validate.
PICARE = "GT_PICARE"
RESOLVED_ROW_STATUSES = {"MAPPED_SINGLE", "MAPPED_IDENTITY_NO_STOCK", "MAPPED_BUNDLE_COMPONENTS", "MAPPED_NON_STOCK_IDENTITY"}
LEGACY_COMPOSITE_STATUS = "COMPOSITE_REQUIRES_COMPONENT_ALLOCATION"
SHEETS: Dict[str, str] = {"01_GT": "GT", "02_MT": "MT", "03_Nhanh": "NHANH", "04_Shopee": "SHOPEE", "05_TikTok": "TIKTOK"}
COLUMNS: Tuple[Tuple[str, str, Optional[str]], ...] = (
    ("Hạng", "rank_by_sold_qty", None),
    ("SKU", "sku", None),
    ("EAN", "primary_ean", None),
    ("Tên sản phẩm", "product_name", None),
    ("SL bán ngày", "sold_qty_day", None),
    ("SL bán MTD", "sold_qty_mtd", None),
    ("SL KM ngày", "gift_qty_day", None),
    ("SL KM MTD", "gift_qty_mtd", None),
    ("Tổng đẩy MTD", "total_push_qty_mtd", None),
    ("Tổng tồn hiện tại", "current_stock_qty", "#,##0"),
    ("Bán MTD / Tồn", "sold_qty_mtd_to_current_stock_pct", "0.00%"),
    ("Tồn / Bán MTD", "current_stock_qty_to_sold_qty_mtd", '0.00"x"'),
    ("HSD gần nhất", "earliest_expiry_date", "dd/mm/yyyy"),
    ("Mapping status", "mapping_resolution_status", None),
)
TOP20_TITLE_MARKER = "TOP 20 SKU BÁN CHẠY"

# Blocks v4.7.8 is allowed to change; everything else must equal v4.7.7.
V478_SCOPE_KEYS = {
    SUMMARY_KEY, COMPANY_SUMMARY_KEY, TOP20_KEY, GIFT_KEY,
    "reporting_top20_mapping_audit_v4_7_8", "metadata", "data_quality", "excel_render_contract",
}
PROTECTED_FIELDS: Tuple[str, ...] = (
    "gross_sales", "net_sales", "orders", "success_orders", "cancelled_orders", "sold_cogs", "gift_cogs", "cogs_total",
    "gm1", "cm1", "ads_total", "cm2", "profit",
)


def f(value: Any) -> float:
    try:
        out = float(value or 0.0)
    except Exception:
        return 0.0
    return 0.0 if math.isnan(out) or math.isinf(out) else out


def _load_v477_validator():
    path = Path(__file__).resolve().with_name(INHERITED_VALIDATOR)
    spec = importlib.util.spec_from_file_location("hh_ceo_daily_pnl_validator_v477", path)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"Cannot import {path}")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _display_sku(row: Mapping[str, Any]) -> Optional[str]:
    if row.get("sku"):
        return row.get("sku")
    return row.get("canonical_sku") or ((row.get("source_skus") or [None])[0])


def _identity_key(row: Mapping[str, Any]) -> str:
    return str(_display_sku(row) or "|".join(str(s) for s in (row.get("source_skus") or [])))


def _qty_eq(a: Any, b: Any) -> bool:
    if a is None or b is None:
        return a is None and b is None
    return abs(float(a) - float(b)) <= QTY_TOL


def _ratio(num: Any, den: Any) -> Optional[float]:
    if den is None or abs(float(den)) < 1e-12:
        return None
    return f(num) / float(den)


# ---------------------------------------------------------------------------
# Package gates.
# ---------------------------------------------------------------------------
def validate_top20_v478(p: Mapping[str, Any], errors: List[str]) -> None:
    top = p.get(TOP20_KEY) or {}
    corrected = p.get(CORRECTED_TOP20_KEY) or {}
    master = {str(r.get("inventory_key")): r for r in (p.get("inventory_sku_master") or []) if r.get("inventory_key")}

    for ch in CHANNELS + (SPECIAL,) + ((PICARE,) if PICARE in top else ()):
        rows = top.get(ch)
        if not isinstance(rows, Sequence):
            errors.append(f"{TOP20_KEY} missing {ch}")
            continue
        corrected_by_key = {_identity_key(r): r for r in (corrected.get("GT" if ch == SPECIAL else ch) or [])}
        resolved = 0
        for idx, r in enumerate(rows, 1):
            tag = f"{ch} rank {idx} ({r.get('sku')})"
            status = str(r.get("mapping_resolution_status") or "")
            if int(f(r.get("rank_by_sold_qty"))) != idx:
                errors.append(f"reporting Top20 {tag} rank mismatch")
            if str(r.get("channel")) != ch:
                errors.append(f"reporting Top20 {tag} carries channel {r.get('channel')}")
            # GATE A
            if status in RESOLVED_ROW_STATUSES:
                resolved += 1
            else:
                errors.append(f"GATE A reporting Top20 {tag} unresolved: {status or 'missing mapping_resolution_status'}")
            if r.get("inventory_link_status") != status:
                errors.append(f"GATE A reporting Top20 {tag} legacy inventory_link_status {r.get('inventory_link_status')} != {status}")
            # GATE B / C (vs corrected v4.7.6 row)
            c = corrected_by_key.get(_identity_key(r))
            if c and c.get("mapping_resolution_status") == "MAPPED_SINGLE":
                if status != "MAPPED_SINGLE":
                    errors.append(f"GATE B reporting Top20 {tag} is {status} but corrected v4.7.6 row is MAPPED_SINGLE")
                else:
                    if str(r.get("primary_ean") or "") != str(c.get("primary_ean") or ""):
                        errors.append(f"GATE C reporting Top20 {tag} primary_ean {r.get('primary_ean')} != corrected {c.get('primary_ean')}")
                    for field in ("current_stock_qty", "stock_hn", "stock_hcm"):
                        if not _qty_eq(r.get(field), c.get(field)):
                            errors.append(f"GATE C reporting Top20 {tag} {field} {r.get(field)} != corrected {c.get(field)}")
            if status == "MAPPED_SINGLE":
                inv = master.get(str(r.get("inventory_key")))
                if not inv:
                    errors.append(f"GATE C reporting Top20 {tag} inventory_key {r.get('inventory_key')} not in inventory_sku_master")
                else:
                    for field in ("current_stock_qty", "stock_hn", "stock_hcm"):
                        if not _qty_eq(r.get(field), inv.get(field)):
                            errors.append(f"GATE C reporting Top20 {tag} {field} {r.get(field)} != inventory master {inv.get(field)}")
                    if inv.get("primary_ean") and str(r.get("primary_ean") or "") != str(inv.get("primary_ean")):
                        errors.append(f"GATE C reporting Top20 {tag} primary_ean {r.get('primary_ean')} != inventory master {inv.get('primary_ean')}")
                # GATE D
                stock, sold = r.get("current_stock_qty"), r.get("sold_qty_mtd")
                for field, expected in (
                    ("sold_qty_mtd_to_current_stock_pct", _ratio(sold, stock)),
                    ("current_stock_qty_to_sold_qty_mtd", _ratio(stock, sold) if stock is not None else None),
                ):
                    got = r.get(field)
                    if expected is None:
                        if got is not None:
                            errors.append(f"GATE D reporting Top20 {tag} {field} must be blank (denominator 0/None), got {got}")
                    elif got is None or abs(float(got) - expected) > RATIO_TOL * max(1.0, abs(expected)):
                        errors.append(f"GATE D reporting Top20 {tag} {field}={got} != {expected}")
            else:
                for field in ("current_stock_qty", "sold_qty_mtd_to_current_stock_pct", "current_stock_qty_to_sold_qty_mtd"):
                    if r.get(field) is not None:
                        errors.append(f"reporting Top20 {tag} {status} must not carry {field}={r.get(field)} (no invented stock)")
            # GATE E
            if status == "MAPPED_BUNDLE_COMPONENTS":
                comps = r.get("bundle_components") or []
                if not comps:
                    errors.append(f"GATE E reporting Top20 {tag} bundle has no bundle_components evidence")
                if any(str(cmp.get("mapping_status")) not in {"MAPPED", "IDENTITY_ONLY", "NON_STOCK_IDENTITY"} for cmp in comps):
                    errors.append(f"GATE E reporting Top20 {tag} bundle has an unresolved component")
            if LEGACY_COMPOSITE_STATUS in (status, str(r.get("inventory_link_status") or "")):
                errors.append(f"GATE E reporting Top20 {tag} still renders {LEGACY_COMPOSITE_STATUS}")
        if ch in CHANNELS and rows and resolved != len(rows):
            errors.append(f"GATE A reporting Top20 {ch} coverage {resolved}/{len(rows)}")

    # Summaries / gift view must all be enriched; no legacy composite status anywhere.
    for key in (SUMMARY_KEY, COMPANY_SUMMARY_KEY):
        for r in p.get(key) or []:
            if "mapping_resolution_status" not in r:
                errors.append(f"{key} row {r.get('channel')}/{_display_sku(r)} not enriched by v4.7.8")
                break
            if r.get("inventory_link_status") == LEGACY_COMPOSITE_STATUS:
                errors.append(f"GATE E {key} row {r.get('channel')}/{_display_sku(r)} still carries {LEGACY_COMPOSITE_STATUS}")
                break
    for ch, rows in (p.get(GIFT_KEY) or {}).items():
        for r in rows or []:
            if "mapping_resolution_status" not in r or r.get("inventory_link_status") == LEGACY_COMPOSITE_STATUS:
                errors.append(f"{GIFT_KEY}.{ch} row {_display_sku(r)} not rebuilt from enriched summary")
                break

    _validate_gt_split(p, errors)
    _validate_render_contract(p, errors)


def _v475_rank_key(r: Mapping[str, Any]):
    # Exact v4.7.5 _build_top20_from_summary key on the ORIGINAL (pre-enrichment) identity.
    original = {"canonical_sku": r.get("source_canonical_sku_v4_7_5"), "source_skus": r.get("source_skus")}
    return (-f(r.get("sold_qty_mtd")), -f(r.get("total_push_qty_mtd")), str(original.get("canonical_sku") or original.get("source_skus") or ""))


def _validate_gt_split(p: Mapping[str, Any], errors: List[str]) -> None:
    """GATE F: displayed GT Top20 = GT-ex-NV001 reporting rows."""
    summary = p.get(SUMMARY_KEY) or []
    top = p.get(TOP20_KEY) or {}
    for ch in ("GT", SPECIAL, "MT", "NHANH", "SHOPEE", "TIKTOK") + ((PICARE,) if PICARE in top else ()):
        pool = sorted((r for r in summary if str(r.get("channel")) == ch and f(r.get("sold_qty_mtd")) > 0), key=_v475_rank_key)[:20]
        expected = [(r.get("sku_identity"), f(r.get("sold_qty_mtd"))) for r in pool]
        got = [(r.get("sku_identity"), f(r.get("sold_qty_mtd"))) for r in (top.get(ch) or [])]
        if expected != got:
            errors.append(f"GATE F reporting Top20 {ch} is not the v4.7.5 ranking of {SUMMARY_KEY} channel {ch}")
    parent = collections.defaultdict(float)
    for r in p.get("sku_inventory_summary") or []:
        if str(r.get("channel")) == "GT":
            parent[str(r.get("sku_identity"))] += f(r.get("sold_qty_mtd"))
    split = collections.defaultdict(float)
    for r in summary:
        if str(r.get("channel")) in ("GT", SPECIAL, PICARE):
            split[str(r.get("sku_identity"))] += f(r.get("sold_qty_mtd"))
    for sid in set(parent) | set(split):
        if abs(parent[sid] - split[sid]) > QTY_TOL:
            errors.append(f"GATE F GT sold_qty_mtd for {sid}: parent {parent[sid]} != GT-ex + NV001 + PICARE {split[sid]}")
    for r in top.get("GT") or []:
        if str(r.get("channel")) != "GT":
            errors.append(f"GATE F 01_GT Top20 row {r.get('sku')} comes from channel {r.get('channel')}")


def _validate_render_contract(p: Mapping[str, Any], errors: List[str]) -> None:
    c = ((p.get("excel_render_contract") or {}).get("top20_source_v4_7_8")) or {}
    if not c:
        errors.append("excel_render_contract.top20_source_v4_7_8 missing")
        return
    expected_sheets = {sheet: f"{TOP20_KEY}.{ch}" for sheet, ch in SHEETS.items()}
    if c.get("sheets") != expected_sheets:
        errors.append(f"excel_render_contract.top20_source_v4_7_8.sheets wrong: {c.get('sheets')}")
    cols = [(x.get("header"), x.get("field"), x.get("number_format")) for x in (c.get("columns") or [])]
    if cols != list(COLUMNS):
        errors.append("excel_render_contract.top20_source_v4_7_8.columns differ from the v4.7.8 binding")
    if c.get("status_field") != "mapping_resolution_status":
        errors.append("excel_render_contract.top20_source_v4_7_8.status_field must be mapping_resolution_status")


def validate_package(p: Mapping[str, Any], alias_file: Path | None = None) -> Tuple[List[str], List[str]]:
    errors: List[str] = []
    meta = p.get("metadata") or {}
    if meta.get("package_version") != PACKAGE_VERSION:
        errors.append(f"package_version={meta.get('package_version')}, expected {PACKAGE_VERSION}")
    if meta.get("package_version_int") != PACKAGE_VERSION_INT:
        errors.append(f"package_version_int={meta.get('package_version_int')}, expected {PACKAGE_VERSION_INT}")
    v477 = _load_v477_validator()
    inherited = dict(p)
    inherited_meta = dict(meta)
    inherited_meta.update({"package_version": v477.PACKAGE_VERSION, "package_version_int": v477.PACKAGE_VERSION_INT})
    inherited["metadata"] = inherited_meta
    inh_errors, warnings = v477.validate_package(inherited, alias_file=alias_file)
    errors.extend(f"[v4.7.7] {e}" for e in inh_errors)
    validate_top20_v478(p, errors)
    dq = p.get("data_quality") or {}
    own = [e for e in errors if not e.startswith("[v4.7.7]")]
    if own and dq.get("can_send") is True:
        errors.append("builder data_quality.can_send=true although v4.7.8 gates fail")
    return list(dict.fromkeys(errors)), list(dict.fromkeys(warnings))


# ---------------------------------------------------------------------------
# Financial regression vs v4.7.7.
# ---------------------------------------------------------------------------
def _diff(a: Any, b: Any, path: str, out: List[str], limit: int = 200) -> None:
    if len(out) >= limit:
        return
    if isinstance(a, Mapping) and isinstance(b, Mapping):
        for k in sorted(set(a) | set(b), key=str):
            if k not in a or k not in b:
                out.append(f"{path}.{k}: present only in {'v4.7.8' if k in a else 'v4.7.7'}")
            else:
                _diff(a[k], b[k], f"{path}.{k}", out, limit)
    elif isinstance(a, list) and isinstance(b, list):
        if len(a) != len(b):
            out.append(f"{path}: length {len(a)} != {len(b)}")
            return
        for i, (x, y) in enumerate(zip(a, b)):
            _diff(x, y, f"{path}[{i}]", out, limit)
    elif isinstance(a, (int, float)) and isinstance(b, (int, float)) and not isinstance(a, bool) and not isinstance(b, bool):
        if abs(float(a) - float(b)) > MONEY_TOL:
            out.append(f"{path}: {a} != {b}")
    elif a != b:
        out.append(f"{path}: {a!r} != {b!r}")


def financial_regression(p478: Mapping[str, Any], p477: Mapping[str, Any]) -> Tuple[List[str], Dict[str, float]]:
    errors: List[str] = []
    m478, m477 = p478.get("metadata") or {}, p477.get("metadata") or {}
    if m477.get("package_version") != "v4.7.7":
        errors.append(f"regression baseline is {m477.get('package_version')}, expected v4.7.7")
    if m478.get("report_date") != m477.get("report_date"):
        errors.append(f"report_date differs: {m478.get('report_date')} != {m477.get('report_date')}")

    max_delta: Dict[str, float] = {}

    def protect(scope: str, a: Mapping[str, Any], b: Mapping[str, Any]) -> None:
        if not a and not b:
            errors.append(f"protected scope {scope} missing in both packages")
            return
        for field in PROTECTED_FIELDS:
            if field not in a and field not in b:
                continue
            d = abs(f(a.get(field)) - f(b.get(field)))
            max_delta[scope] = max(max_delta.get(scope, 0.0), d)
            if d > MONEY_TOL:
                errors.append(f"FINANCIAL {scope}.{field}: v4.7.8 {f(a.get(field)):,.2f} != v4.7.7 {f(b.get(field)):,.2f}")

    def g(pkg: Mapping[str, Any], *path: str) -> Mapping[str, Any]:
        cur: Any = pkg
        for k in path:
            cur = (cur or {}).get(k) if isinstance(cur, Mapping) else None
        return cur if isinstance(cur, Mapping) else {}

    for ch in CHANNELS:
        protect(f"{ch}.day", g(p478, "daily_pnl_by_channel_map", ch, "current"), g(p477, "daily_pnl_by_channel_map", ch, "current"))
        protect(f"{ch}.mtd", g(p478, "mtd_pnl_comparison_by_channel", ch, "current_mtd"), g(p477, "mtd_pnl_comparison_by_channel", ch, "current_mtd"))
        protect(f"{ch}.reporting_mtd", g(p478, "reporting_mtd_pnl_comparison_by_channel_v4_7_5", ch, "current_mtd"), g(p477, "reporting_mtd_pnl_comparison_by_channel_v4_7_5", ch, "current_mtd"))
    protect("GT_NV001.reporting_mtd", g(p478, "reporting_mtd_pnl_comparison_by_channel_v4_7_5", SPECIAL, "current_mtd"), g(p477, "reporting_mtd_pnl_comparison_by_channel_v4_7_5", SPECIAL, "current_mtd"))
    protect("COMPANY.day", g(p478, "daily_summary", "current"), g(p477, "daily_summary", "current"))
    protect("COMPANY.mtd", g(p478, "mtd_pnl_comparison_total", "current_mtd"), g(p477, "mtd_pnl_comparison_total", "current_mtd"))
    protect("COMPANY.reporting_mtd", g(p478, "reporting_mtd_pnl_comparison_total_v4_7_5", "current_mtd"), g(p477, "reporting_mtd_pnl_comparison_total_v4_7_5", "current_mtd"))
    for scope in ("current", "mtd"):
        a, b = g(p478, "nhanh_reconciliation_v4_7_7", scope), g(p477, "nhanh_reconciliation_v4_7_7", scope)
        for field in ("parent_net_sales_actual", "mapped_leaf_net_sales", "unallocated_net_sales", "reconciliation_gap"):
            d = abs(f(a.get(field)) - f(b.get(field)))
            max_delta[f"NHANH_RECON.{scope}"] = max(max_delta.get(f"NHANH_RECON.{scope}", 0.0), d)
            if d > MONEY_TOL:
                errors.append(f"FINANCIAL nhanh_reconciliation_v4_7_7.{scope}.{field} changed by {d:,.2f}")

    # Every block outside the v4.7.8 Top20/SKU scope must be identical (numbers within 1 VND).
    diffs: List[str] = []
    for key in sorted(set(p478) | set(p477)):
        if key in V478_SCOPE_KEYS:
            continue
        if key not in p478 or key not in p477:
            diffs.append(f"{key}: present only in {'v4.7.8' if key in p478 else 'v4.7.7'}")
            continue
        _diff(p478[key], p477[key], key, diffs)
    errors.extend(f"OUT-OF-SCOPE CHANGE {d}" for d in diffs)
    return errors, max_delta


# ---------------------------------------------------------------------------
# Workbook parity.
# ---------------------------------------------------------------------------
def _expected_cell(field: str, row: Mapping[str, Any]) -> Any:
    value = row.get(field)
    if field == "rank_by_sold_qty":
        return int(f(value))
    if field == "earliest_expiry_date":
        return dt.datetime.fromisoformat(str(value)[:10]) if value else None
    if field in ("sku", "primary_ean", "product_name", "mapping_resolution_status"):
        return None if value in (None, "") else str(value)
    return None if value is None else float(value)


def _cell_equal(expected: Any, got: Any) -> bool:
    if got == "":
        got = None
    if expected is None or got is None:
        return expected is None and got is None
    if isinstance(expected, dt.datetime):
        return isinstance(got, dt.datetime) and got.date() == expected.date()
    if isinstance(expected, (int, float)) and not isinstance(expected, bool):
        return isinstance(got, (int, float)) and abs(float(got) - float(expected)) <= RATIO_TOL * max(1.0, abs(float(expected)))
    return str(got) == str(expected)


def locate_top20_block(ws) -> Tuple[int, int]:
    """Return (header_row, template_data_rows) of the Top20 block on a sheet."""
    title = None
    for r in range(1, ws.max_row + 1):
        v = ws.cell(r, 1).value
        if isinstance(v, str) and TOP20_TITLE_MARKER in v:
            title = r
            break
    if title is None:
        raise ValueError(f"{ws.title}: Top20 title '{TOP20_TITLE_MARKER}' not found")
    header = title + 1
    headers = [ws.cell(header, c).value for c in range(1, len(COLUMNS) + 1)]
    if headers != [h for h, _f, _fmt in COLUMNS]:
        raise ValueError(f"{ws.title}: Top20 header row {header} mismatch: {headers}")
    n = 0
    while isinstance(ws.cell(header + 1 + n, 1).value, (int, float)) and not isinstance(ws.cell(header + 1 + n, 1).value, bool):
        n += 1
    return header, n


def workbook_parity(p: Mapping[str, Any], xlsx: Path) -> Tuple[List[str], Dict[str, int]]:
    import openpyxl  # read-only check; the workbook is never saved here

    errors: List[str] = []
    checked: Dict[str, int] = {}
    wb = openpyxl.load_workbook(xlsx, data_only=True)
    top = p.get(TOP20_KEY) or {}
    for sheet, ch in SHEETS.items():
        if sheet not in wb.sheetnames:
            errors.append(f"workbook missing sheet {sheet}")
            continue
        ws = wb[sheet]
        try:
            header, n = locate_top20_block(ws)
        except ValueError as exc:
            errors.append(str(exc))
            continue
        rows = list(top.get(ch) or [])
        if n != len(rows):
            errors.append(f"{sheet}: workbook Top20 has {n} ranked rows, package {TOP20_KEY}.{ch} has {len(rows)}")
        for i, row in enumerate(rows):
            r = header + 1 + i
            for c, (head, field, fmt) in enumerate(COLUMNS, 1):
                cell = ws.cell(r, c)
                exp = _expected_cell(field, row)
                if not _cell_equal(exp, cell.value):
                    errors.append(f"{sheet}!{cell.coordinate} [{head}] workbook {cell.value!r} != package {exp!r} (rank {i + 1}, {row.get('sku')})")
                if fmt and cell.number_format != fmt:
                    errors.append(f"{sheet}!{cell.coordinate} [{head}] number_format {cell.number_format!r} != {fmt!r}")
            status = ws.cell(r, len(COLUMNS)).value
            if row.get("mapping_resolution_status") in RESOLVED_ROW_STATUSES and status in ("UNMAPPED", "AMBIGUOUS_IDENTIFIER", LEGACY_COMPOSITE_STATUS):
                errors.append(f"{sheet} row {r}: resolved package row renders stale status {status}")
            if row.get("mapping_resolution_status") == "MAPPED_SINGLE" and row.get("current_stock_qty") not in (None, 0):
                if ws.cell(r, 11).value is None or ws.cell(r, 12).value is None:
                    errors.append(f"{sheet} row {r}: MAPPED_SINGLE ratio cell is blank")
        checked[sheet] = len(rows)
    return errors, checked


# ---------------------------------------------------------------------------
def self_test() -> int:
    failures: List[str] = []

    def row(ch, rank, sku, status="MAPPED_SINGLE", stock=100.0, sold=10.0, key="K1", ean="111"):
        r = {"channel": ch, "rank_by_sold_qty": rank, "sku": sku, "sku_identity": f"ID:{sku}", "source_skus": [sku],
             "source_canonical_sku_v4_7_5": None, "sold_qty_mtd": sold, "total_push_qty_mtd": sold,
             "mapping_resolution_status": status, "inventory_link_status": status, "inventory_key": key if status == "MAPPED_SINGLE" else None,
             "primary_ean": ean if status == "MAPPED_SINGLE" else None, "current_stock_qty": stock if status == "MAPPED_SINGLE" else None,
             "stock_hn": stock if status == "MAPPED_SINGLE" else None, "stock_hcm": 0.0 if status == "MAPPED_SINGLE" else None,
             "sold_qty_mtd_to_current_stock_pct": (sold / stock) if status == "MAPPED_SINGLE" else None,
             "current_stock_qty_to_sold_qty_mtd": (stock / sold) if status == "MAPPED_SINGLE" else None,
             "bundle_components": [{"mapping_status": "MAPPED"}] if status == "MAPPED_BUNDLE_COMPONENTS" else []}
        return r

    def fixture():
        top = {ch: [row(ch, 1, f"{ch}1")] for ch in CHANNELS}
        top[SPECIAL] = []
        summary = [dict(r[0]) for r in top.values() if r]
        return {
            TOP20_KEY: top,
            SUMMARY_KEY: summary,
            COMPANY_SUMMARY_KEY: [dict(summary[0])],
            GIFT_KEY: {},
            "sku_inventory_summary": [dict(summary[0])],
            CORRECTED_TOP20_KEY: {ch: [dict(top[ch][0])] for ch in CHANNELS},
            "inventory_sku_master": [{"inventory_key": "K1", "primary_ean": "111", "current_stock_qty": 100.0, "stock_hn": 100.0, "stock_hcm": 0.0}],
            "excel_render_contract": {"top20_source_v4_7_8": {
                "sheets": {s: f"{TOP20_KEY}.{c}" for s, c in SHEETS.items()},
                "columns": [{"header": h, "field": fl, "number_format": fm} for h, fl, fm in COLUMNS],
                "status_field": "mapping_resolution_status"}},
        }

    def run(p):
        e: List[str] = []
        validate_top20_v478(p, e)
        return e

    e = run(fixture())
    if e:
        failures.append(f"clean fixture must pass: {e}")
    p = fixture(); p[TOP20_KEY]["SHOPEE"][0].update(mapping_resolution_status="UNMAPPED", inventory_link_status="UNMAPPED", current_stock_qty=None)
    e = run(p)
    if not any(x.startswith("GATE A") for x in e) or not any(x.startswith("GATE B") for x in e):
        failures.append("stale UNMAPPED row must fail Gate A + Gate B")
    p = fixture(); p[TOP20_KEY]["TIKTOK"][0]["current_stock_qty"] = 25.0
    if not any(x.startswith("GATE C") for x in run(p)):
        failures.append("stock drift must fail Gate C")
    p = fixture(); p[TOP20_KEY]["NHANH"][0]["sold_qty_mtd_to_current_stock_pct"] = None
    if not any(x.startswith("GATE D") for x in run(p)):
        failures.append("blank ratio on MAPPED_SINGLE must fail Gate D")
    p = fixture(); p[TOP20_KEY]["MT"][0] = row("MT", 1, "MT1", status="MAPPED_BUNDLE_COMPONENTS"); p[TOP20_KEY]["MT"][0]["inventory_link_status"] = LEGACY_COMPOSITE_STATUS
    p[CORRECTED_TOP20_KEY]["MT"] = []
    if not any(x.startswith("GATE E") for x in run(p)):
        failures.append("legacy composite status must fail Gate E")
    p = fixture(); p[TOP20_KEY]["GT"][0]["channel"] = SPECIAL
    if not any(x.startswith("GATE F") for x in run(p)):
        failures.append("NV001 row inside displayed GT must fail Gate F")
    p = fixture(); p[SUMMARY_KEY].append(dict(row(SPECIAL, 1, "GT1"), sku_identity="ID:GT1"))
    if not any("GATE F GT sold_qty_mtd" in x for x in run(p)):
        failures.append("GT + NV001 exceeding parent GT must fail Gate F")

    a = {"metadata": {"package_version": "v4.7.8", "report_date": "2026-10-18"}, "daily_summary": {"current": {"net_sales": 100.0}}, TOP20_KEY: {"x": 1}}
    b = {"metadata": {"package_version": "v4.7.7", "report_date": "2026-10-18"}, "daily_summary": {"current": {"net_sales": 100.4}}, TOP20_KEY: {"x": 2}}
    e, _ = financial_regression(a, b)
    if any("daily_summary" in x for x in e):
        failures.append(f"sub-1 VND delta must pass regression: {e}")
    b["daily_summary"]["current"]["net_sales"] = 102.0
    e, _ = financial_regression(a, b)
    if not any(x.startswith("FINANCIAL COMPANY.day") for x in e):
        failures.append("2 VND company delta must fail regression")
    if failures:
        print("SELF-TEST FAILED", file=sys.stderr)
        for x in failures:
            print("-", x, file=sys.stderr)
        return 1
    print("SELF-TEST PASSED")
    print("Gates A-F + financial regression tolerance: PASS")
    return 0


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("package", nargs="?")
    ap.add_argument("--sku-map", default=None)
    ap.add_argument("--regression-against", default=None, help="v4.7.7 package JSON built on the same DB state")
    ap.add_argument("--xlsx", default=None, help="Rendered workbook to compare cell-by-cell with the package Top20")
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
    max_delta: Dict[str, float] = {}
    checked: Dict[str, int] = {}
    if args.regression_against:
        base = json.loads(Path(args.regression_against).read_text(encoding="utf-8"))
        reg_errors, max_delta = financial_regression(package, base)
        errors.extend(reg_errors)
    if args.xlsx:
        wb_errors, checked = workbook_parity(package, Path(args.xlsx))
        errors.extend(wb_errors)
    for w in warnings:
        print("WARNING:", w)
    if errors:
        print("VALIDATION FAILED")
        for e in errors:
            print("-", e)
        return 1
    audit = package.get("reporting_top20_mapping_audit_v4_7_8") or {}
    print("VALIDATION PASSED")
    print(f"Package: {path}")
    print("Reporting Top20 coverage: " + ", ".join(f"{ch}={(audit.get('resolved_rows_by_channel') or {}).get(ch, 0)}/{(audit.get('row_count_by_channel') or {}).get(ch, 0)}" for ch in CHANNELS))
    if args.regression_against:
        print(f"Financial regression vs {args.regression_against}: PASS (max |delta| {max(max_delta.values()) if max_delta else 0.0:,.6f} VND)")
    if args.xlsx:
        print(f"Workbook parity {args.xlsx}: PASS ({', '.join(f'{s}={n} rows' for s, n in checked.items())})")
    print("v4.7.8 Gates A-F + inherited v4.7.7/v4.7.6 contract: PASS")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
