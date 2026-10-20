#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""CEO Daily P&L package v4.7.8 — Top20 inventory reporting parity.

Layered on v4.7.7 (Nhanh label aliases + Parent/Leaf/Unallocated
reconciliation, unchanged) -> v4.7.6 -> v4.7.5 -> ... -> v4.5. The financial
waterfall (Gross -> Net Sales -> GM1 -> CM1 -> CM2 -> Profit, no EBITDA),
status semantics, Nhanh reconciliation, targets, inventory snapshot and the
GT/NV001 split are NOT changed. No DB write, no alias added, no stock
invented.

Root cause fixed by v4.7.8
--------------------------
v4.7.5 builds ``reporting_sku_inventory_summary_v4_7_5`` (GT split into
GT-ex-NV001 + GT_NV001) and from it ``reporting_top_20_sku_by_channel_v4_7_5``
/ ``reporting_gift_sku_mtd_by_channel_v4_7_5``, using the v4.7 inventory link
(``inventory_link_status``). v4.7.6 then fixed product identity (alias loader,
non-revenue gift master, bundle components) but only overwrote the v4.7.4
blocks (``top_20_sku_by_channel_v4_7_4`` ...). The v4.7.5 ``reporting_*`` SKU
blocks -- the ones the Excel renderer must use for the GT split -- stayed
stale, so Shopee/TikTok/Nhanh Top20 rows rendered UNMAPPED /
COMPOSITE_REQUIRES_COMPONENT_ALLOCATION with blank stock although the v4.7.6
audit was 100% resolved.

v4.7.8 re-enriches every row of

    reporting_sku_inventory_summary_v4_7_5
    reporting_company_sku_inventory_summary_v4_7_5

with the current v4.7.6 resolver (``resolve_sales_row_v476`` + the v4.7.6
alias / bundle / non-revenue gift config + the v4.7.4 inventory catalog built
from this same package), then rebuilds

    reporting_top_20_sku_by_channel_v4_7_5
    reporting_gift_sku_mtd_by_channel_v4_7_5

with the unchanged v4.7.5 ranking functions (``_build_top20_from_summary`` /
``_build_gift_view``). Ranking membership and order are taken from the
original v4.7.5 summary rows, so the only thing that changes is identity /
inventory, never which SKU is ranked where. Displayed GT stays GT-ex-NV001;
it is never replaced by ``top_20_sku_by_channel_v4_7_4["GT"]`` (parent GT,
includes NV001).

``excel_render_contract.top20_source_v4_7_8`` pins the sheet -> block mapping
and the exact column bindings so the renderer never picks a legacy block.
"""
from __future__ import annotations

import argparse
import collections
import copy
import importlib.util
import json
import os
import sys
from pathlib import Path
from typing import Any, Callable, Dict, List, Mapping, MutableMapping, Optional, Sequence, Tuple

PACKAGE_VERSION = "v4.7.8"
PACKAGE_VERSION_INT = 478
BASE_FILENAME = "build_ceo_daily_pnl_package_v4_7_7.py"
CHANNELS: Tuple[str, ...] = ("GT", "MT", "NHANH", "SHOPEE", "TIKTOK")
REPORTING_CHANNELS: Tuple[str, ...] = ("GT", "GT_NV001", "MT", "NHANH", "SHOPEE", "TIKTOK")
QTY_TOL = 1e-6

SUMMARY_KEY = "reporting_sku_inventory_summary_v4_7_5"
COMPANY_SUMMARY_KEY = "reporting_company_sku_inventory_summary_v4_7_5"
TOP20_KEY = "reporting_top_20_sku_by_channel_v4_7_5"
GIFT_KEY = "reporting_gift_sku_mtd_by_channel_v4_7_5"
CORRECTED_TOP20_KEY = "top_20_sku_by_channel_v4_7_4"

# Sheet -> channel of the POST-v4.7.6 enriched reporting Top20 block.
TOP20_SHEET_SOURCES: Dict[str, str] = {
    "01_GT": "GT",
    "02_MT": "MT",
    "03_Nhanh": "NHANH",
    "04_Shopee": "SHOPEE",
    "05_TikTok": "TIKTOK",
}
# (Excel header, package field, number format or None)
TOP20_COLUMNS: Tuple[Tuple[str, str, Optional[str]], ...] = (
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
LEGACY_TOP20_BLOCKS_DO_NOT_RENDER: Tuple[str, ...] = (
    "top_20_sku_by_channel",
    "top_20_sku_rows",
    "top_20_sku_by_channel_v4_7_4 (parent GT includes NV001)",
)
LEGACY_COMPOSITE_STATUS = "COMPOSITE_REQUIRES_COMPONENT_ALLOCATION"
_ORDER_TAG = "__v478_source_index"


def _load_v477():
    path = Path(__file__).resolve().with_name(BASE_FILENAME)
    if not path.exists():
        raise FileNotFoundError(f"Missing {path}; v4.7.8 must be installed on top of v4.7.7")
    spec = importlib.util.spec_from_file_location("hh_ceo_daily_pnl_v477_base", path)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"Cannot import {path}")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _load_chain():
    """Return (v477, v476, v475, v474, v47) module objects."""
    v477 = _load_v477()
    v476 = v477._load_v476()
    v475 = v476._load_v475()
    v474 = v475._load_v474()
    v47 = v475._load_v47_from_v474(v474)
    return v477, v476, v475, v474, v47


def _display_sku(row: Mapping[str, Any]) -> Optional[str]:
    """Same display identity as v4.7.6's Top20 ``sku`` (source canonical SKU or first source SKU)."""
    if row.get("sku"):
        return row.get("sku")
    return row.get("canonical_sku") or ((row.get("source_skus") or [None])[0])


# ---------------------------------------------------------------------------
# Enrichment (pure functions on package rows).
# ---------------------------------------------------------------------------
def enrich_reporting_row(
    row: Mapping[str, Any],
    ctx: Mapping[str, Any],
    v476,
    v474,
) -> Dict[str, Any]:
    """Overlay current v4.7.6 identity + inventory on one v4.7.5 reporting SKU row."""
    res = v476.resolve_sales_row_v476(
        row, ctx["alias_master"], ctx["bundle_map"], ctx["catalog"], ctx["alias_index"], ctx["pid_index"], ctx["gift_master"], v474,
    )
    status = res.get("status")
    single = status == "MAPPED_SINGLE"
    inv = (ctx["catalog"].get(res.get("inventory_key")) or {}) if single else {}
    stock = res.get("current_stock_qty") if single else None
    sold_mtd = v474._f(row.get("sold_qty_mtd"))

    out = copy.deepcopy(dict(row))
    out["sku"] = _display_sku(row)
    out["source_canonical_sku_v4_7_5"] = row.get("canonical_sku")
    out["source_primary_ean_v4_7_5"] = row.get("primary_ean")
    out["inventory_link_status_legacy_v4_7_5"] = row.get("inventory_link_status")
    out.update({
        "mapping_resolution_status": status,
        "mapping_method": res.get("mapping_method"),
        "bundle_components": copy.deepcopy(res.get("components") or []),
        "inventory_key": res.get("inventory_key"),
        "product_id": res.get("product_id"),
        "canonical_sku": res.get("canonical_sku"),
        "primary_ean": res.get("canonical_ean"),
        "current_stock_qty": stock,
        "stock_hn": res.get("stock_hn") if single else None,
        "stock_hcm": res.get("stock_hcm") if single else None,
        "stock_hcm_nhan_tem": res.get("stock_hcm_nhan_tem") if single else None,
        "stock_hcm_total": res.get("stock_hcm_total") if single else None,
        "inventory_lot_count": res.get("lot_count") if single else None,
        "lot_count": res.get("lot_count") if single else None,
        "earliest_expiry_date": res.get("earliest_expiry_date") if single else None,
        "days_to_earliest_expiry": inv.get("days_to_earliest_expiry") if single else None,
        "stock_by_warehouse": copy.deepcopy(inv.get("stock_by_warehouse")) if single else None,
        "warehouse_count": inv.get("warehouse_count") if single else None,
        "uom_values": copy.deepcopy(inv.get("uom_values")) if single else None,
        "stock_qty_unit_consistency": inv.get("stock_qty_unit_consistency") if single else None,
        "stock_after_mtd_push": stock,
        # Legacy field kept in sync so no renderer can fall back to the stale v4.7 link status.
        "inventory_link_status": status,
        "sold_qty_mtd_to_current_stock_pct": v474._pct(sold_mtd, stock) if single else None,
        "current_stock_qty_to_sold_qty_mtd": v474._pct(stock, sold_mtd) if single else None,
        "ratio_note": "Single-SKU ratios use the current inventory snapshot only (not opening stock). Bundle rows expose component stocks and do not invent one combined stock figure.",
        "blocked_reason": None if status in v476.RESOLVED_ROW_STATUSES else "BLOCKED_BY_MISSING_PRODUCT_IDENTITY",
        "identity_enriched_by": "v4.7.8 resolve_sales_row_v476",
    })
    return out


def _rebuild_in_v475_order(
    builder: Callable[[Sequence[Mapping[str, Any]]], Dict[str, List[Dict[str, Any]]]],
    original_rows: Sequence[Mapping[str, Any]],
    enriched_rows: Sequence[Mapping[str, Any]],
) -> Dict[str, List[Dict[str, Any]]]:
    """Run an unchanged v4.7.5 ranking builder on the ORIGINAL summary rows (so
    membership/order/tie-breaks are exactly v4.7.5's), then substitute each
    ranked row with its enriched counterpart, keeping the builder's rank fields."""
    tagged = []
    for idx, row in enumerate(original_rows):
        r = dict(row)
        r[_ORDER_TAG] = idx
        tagged.append(r)
    ranked = builder(tagged)
    out: Dict[str, List[Dict[str, Any]]] = {}
    for ch, rows in ranked.items():
        out[ch] = []
        for r in rows:
            merged = copy.deepcopy(dict(enriched_rows[int(r[_ORDER_TAG])]))
            for key in ("rank_by_sold_qty", "rank_metric", "channel_sold_qty_share_pct"):
                if key in r:
                    merged[key] = r[key]
            merged.pop(_ORDER_TAG, None)
            out[ch].append(merged)
    return out


def _identity_key(row: Mapping[str, Any]) -> str:
    return str(_display_sku(row) or "|".join(str(s) for s in (row.get("source_skus") or [])))


def audit_reporting_top20(package: Mapping[str, Any], resolved_statuses: Sequence[str]) -> Dict[str, Any]:
    """Coverage + stale-regression + stock parity of the enriched reporting Top20."""
    top = package.get(TOP20_KEY) or {}
    corrected = package.get(CORRECTED_TOP20_KEY) or {}
    resolved = set(resolved_statuses)
    audit: Dict[str, Any] = {"row_count_by_channel": {}, "resolved_rows_by_channel": {}, "mapping_coverage_by_channel": {},
                             "status_counts_by_channel": {}, "parity_mismatches": [], "stale_status_rows": []}
    for ch in REPORTING_CHANNELS:
        rows = list(top.get(ch) or [])
        ok = sum(1 for r in rows if r.get("mapping_resolution_status") in resolved)
        audit["row_count_by_channel"][ch] = len(rows)
        audit["resolved_rows_by_channel"][ch] = ok
        audit["mapping_coverage_by_channel"][ch] = (ok / len(rows)) if rows else None
        audit["status_counts_by_channel"][ch] = dict(collections.Counter(str(r.get("mapping_resolution_status")) for r in rows))
        for r in rows:
            if r.get("mapping_resolution_status") in resolved and r.get("inventory_link_status") in ("UNMAPPED", "AMBIGUOUS_IDENTIFIER", LEGACY_COMPOSITE_STATUS):
                audit["stale_status_rows"].append({"channel": ch, "sku": r.get("sku"), "inventory_link_status": r.get("inventory_link_status")})
        parent = "GT" if ch == "GT_NV001" else ch
        corrected_by_key = {_identity_key(r): r for r in (corrected.get(parent) or [])}
        for r in rows:
            c = corrected_by_key.get(_identity_key(r))
            if not c or c.get("mapping_resolution_status") != "MAPPED_SINGLE":
                continue
            diffs = []
            if r.get("mapping_resolution_status") != "MAPPED_SINGLE":
                diffs.append(f"status {r.get('mapping_resolution_status')} != MAPPED_SINGLE")
            if str(r.get("primary_ean") or "") != str(c.get("primary_ean") or ""):
                diffs.append(f"primary_ean {r.get('primary_ean')} != {c.get('primary_ean')}")
            for field in ("current_stock_qty", "stock_hn", "stock_hcm"):
                a, b = r.get(field), c.get(field)
                if (a is None) != (b is None) or (a is not None and abs(float(a) - float(b)) > QTY_TOL):
                    diffs.append(f"{field} {a} != {b}")
            if diffs:
                audit["parity_mismatches"].append({"channel": ch, "sku": r.get("sku"), "diffs": diffs})
    return audit


def _top20_render_contract() -> Dict[str, Any]:
    return {
        "block": TOP20_KEY,
        "block_state": "POST_V4_7_6_ENRICHED (re-resolved by v4.7.8 with resolve_sales_row_v476)",
        "sheets": {sheet: f"{TOP20_KEY}.{ch}" for sheet, ch in TOP20_SHEET_SOURCES.items()},
        "columns": [{"header": h, "field": f, "number_format": fmt} for h, f, fmt in TOP20_COLUMNS],
        "status_field": "mapping_resolution_status",
        "status_rule": "Mapping status renders mapping_resolution_status. Never render legacy inventory_link_status / inventory_link_status_legacy_v4_7_5.",
        "bundle_rule": (
            "MAPPED_BUNDLE_COMPONENTS renders as MAPPED_BUNDLE_COMPONENTS (never COMPOSITE_REQUIRES_COMPONENT_ALLOCATION); "
            "current_stock_qty and both ratios stay blank; component evidence is bundle_components. Component stock is never summed."
        ),
        "no_stock_identity_rule": "MAPPED_IDENTITY_NO_STOCK / MAPPED_NON_STOCK_IDENTITY are resolved identities: render the status, never UNMAPPED; stock and ratios blank.",
        "ratio_rule": "Bán MTD / Tồn = sold_qty_mtd / current_stock_qty and Tồn / Bán MTD = current_stock_qty / sold_qty_mtd, MAPPED_SINGLE only, current snapshot denominator (values > 100% are valid).",
        "gt_rule": "01_GT renders reporting GT (GT excluding NV001). Never substitute top_20_sku_by_channel_v4_7_4.GT (parent GT, includes NV001).",
        "blank_rule": "None renders as an empty cell (no N/D).",
        "legacy_blocks_do_not_render": list(LEGACY_TOP20_BLOCKS_DO_NOT_RENDER),
    }


def postprocess_v478(
    package: MutableMapping[str, Any],
    alias_file: Path,
    bundle_file: Path,
    gift_master_file: Path,
    v476,
    v475,
    v474,
    v47,
    require_top20_mapping: bool = True,
) -> None:
    for key in (SUMMARY_KEY, COMPANY_SUMMARY_KEY):
        if not isinstance(package.get(key), list):
            raise RuntimeError(f"v4.7.8 requires {key} from v4.7.5")
    catalog, alias_index, pid_index = v474.build_inventory_catalog(package)
    ctx = {
        "alias_master": v476.load_alias_master_v476(alias_file),
        "bundle_map": v476.load_bundle_map_v476(bundle_file),
        "gift_master": v476.load_non_revenue_gift_master(gift_master_file),
        "catalog": catalog,
        "alias_index": alias_index,
        "pid_index": pid_index,
    }
    inventory = package.get("inventory") or {}

    original_summary = list(package[SUMMARY_KEY])
    enriched_summary = [enrich_reporting_row(r, ctx, v476, v474) for r in original_summary]
    original_company = list(package[COMPANY_SUMMARY_KEY])
    enriched_company = [enrich_reporting_row(r, ctx, v476, v474) for r in original_company]
    v47._attach_inventory_alerts_to_sku_summaries(enriched_summary, inventory)
    v47._attach_inventory_alerts_to_sku_summaries(enriched_company, inventory)

    package[SUMMARY_KEY] = enriched_summary
    package[COMPANY_SUMMARY_KEY] = enriched_company
    package[TOP20_KEY] = _rebuild_in_v475_order(v475._build_top20_from_summary, original_summary, enriched_summary)
    package[GIFT_KEY] = _rebuild_in_v475_order(v475._build_gift_view, original_summary, enriched_summary)

    audit = audit_reporting_top20(package, sorted(v476.RESOLVED_ROW_STATUSES))
    summary_counts = collections.Counter(str(r.get("mapping_resolution_status")) for r in enriched_summary)
    audit["summary_status_counts"] = dict(summary_counts)
    audit["company_summary_status_counts"] = dict(collections.Counter(str(r.get("mapping_resolution_status")) for r in enriched_company))
    audit["inventory_snapshot_date"] = inventory.get("snapshot_date")
    package["reporting_top20_mapping_audit_v4_7_8"] = audit

    contract = package.setdefault("excel_render_contract", {})
    contract["top20_source_v4_7_8"] = _top20_render_contract()
    gt_contract = contract.get("v4_7_5_gt_special_employee")
    if isinstance(gt_contract, MutableMapping):
        gt_contract["top20_source_state_v4_7_8"] = "reporting_top_20_sku_by_channel_v4_7_5 is POST-v4.7.6 enriched since v4.7.8"

    meta = package.setdefault("metadata", {})
    meta["package_version"] = PACKAGE_VERSION
    meta["package_version_int"] = PACKAGE_VERSION_INT
    meta["upgrade_scope_v4_7_8"] = (
        "Re-enriched v4.7.5 reporting SKU summaries with the v4.7.6 resolver and rebuilt reporting Top20/gift blocks "
        "(v4.7.5 ranking, GT excluding NV001); explicit Excel Top20 render contract. Financial waterfall unchanged."
    )

    dq = package.setdefault("data_quality", {})
    for ch in CHANNELS:
        cov = audit["mapping_coverage_by_channel"].get(ch)
        if cov is not None and cov < 0.999999:
            text = f"v4.7.8 reporting Top20 {ch} mapping coverage is {cov:.1%}; unresolved rows remain."
            if require_top20_mapping:
                v474._append_error(package, text)
            else:
                v474._append_warning(package, text)
    for m in audit["parity_mismatches"]:
        v474._append_error(package, f"v4.7.8 reporting Top20 {m['channel']} {m['sku']} differs from corrected v4.7.6 identity: {'; '.join(m['diffs'])}")
    for s in audit["stale_status_rows"]:
        v474._append_error(package, f"v4.7.8 reporting Top20 {s['channel']} {s['sku']} still carries stale status {s['inventory_link_status']}")
    dq["v4_7_8_scope"] = {
        "reporting_top20_mapping_coverage_by_channel": copy.deepcopy(audit["mapping_coverage_by_channel"]),
        "reporting_top20_parity_mismatches": len(audit["parity_mismatches"]),
        "reporting_top20_stale_status_rows": len(audit["stale_status_rows"]),
        "summary_status_counts": dict(summary_counts),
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
    include_growth_context: bool = True,
    require_targets: bool = True,
    require_inventory: bool = True,
    require_top20_mapping: bool = True,
):
    v477, v476, v475, v474, v47 = _load_chain()
    base45, package = v477.build_package(
        report_date_str, compare_mode, explicit_compare_date, vat_rates,
        alias_file, bundle_file, gift_master_file,
        include_growth_context=include_growth_context,
        require_targets=require_targets,
        require_inventory=require_inventory,
        require_top20_mapping=require_top20_mapping,
    )
    postprocess_v478(package, alias_file, bundle_file, gift_master_file, v476, v475, v474, v47, require_top20_mapping=require_top20_mapping)
    base45.PACKAGE_VERSION = PACKAGE_VERSION
    base45.PACKAGE_VERSION_INT = PACKAGE_VERSION_INT
    return base45, base45.clean(package)


def markdown_top20(package: Mapping[str, Any]) -> str:
    audit = package.get("reporting_top20_mapping_audit_v4_7_8") or {}
    lines = ["", "## Reporting Top20 identity v4.7.8", ""]
    for ch in REPORTING_CHANNELS:
        cov = (audit.get("mapping_coverage_by_channel") or {}).get(ch)
        lines.append(
            f"- {ch}: {(audit.get('resolved_rows_by_channel') or {}).get(ch, 0)}/{(audit.get('row_count_by_channel') or {}).get(ch, 0)} resolved "
            f"({'n/a' if cov is None else f'{cov:.1%}'}) {json.dumps((audit.get('status_counts_by_channel') or {}).get(ch) or {}, ensure_ascii=False)}"
        )
    lines.append(f"- Parity mismatches vs corrected v4.7.6 Top20: {len(audit.get('parity_mismatches') or [])}")
    return "\n".join(lines) + "\n"


def self_test() -> int:
    failures: List[str] = []
    _v477, v476, v475, v474, _v47 = _load_chain()
    catalog = {
        "K1": {"inventory_key": "K1", "product_id": "P1", "canonical_sku": "3574661701431", "primary_ean": "3574661701431",
               "product_name": "ST01431", "current_stock_qty": 6834.0, "stock_hn": 5435.0, "stock_hcm": 1399.0,
               "stock_hcm_nhan_tem": 0.0, "stock_hcm_total": 1399.0, "lot_count": 3, "earliest_expiry_date": "2029-01-01",
               "days_to_earliest_expiry": 800, "stock_by_warehouse": {"HN": 5435.0, "HCM": 1399.0}},
        "K2": {"inventory_key": "K2", "product_id": "P2", "canonical_sku": "3574661701318", "primary_ean": "3574661701318",
               "current_stock_qty": 100.0, "stock_hn": 100.0, "stock_hcm": 0.0},
    }
    alias_index = {"3574661701431": {"K1"}, "3574661701318": {"K2"}}
    ctx = {
        "alias_master": {"short_to_ean": {"st01431": "3574661701431", "st01318": "3574661701318"}},
        "bundle_map": {},
        "gift_master": {},
        "catalog": catalog,
        "alias_index": alias_index,
        "pid_index": {"P1": "K1", "P2": "K2"},
    }

    def src(ch, skus, sold, canonical=None, push=None, link="UNMAPPED"):
        return {"channel": ch, "source_skus": skus, "canonical_sku": canonical, "primary_ean": None, "product_name": "x",
                "sold_qty_day": 1.0, "sold_qty_mtd": sold, "gift_qty_day": 0.0, "gift_qty_mtd": 0.0,
                "total_push_qty_day": 1.0, "total_push_qty_mtd": push if push is not None else sold,
                "current_stock_qty": None, "inventory_link_status": link}

    single = enrich_reporting_row(src("SHOPEE", ["ST01431"], 236.0), ctx, v476, v474)
    if single["mapping_resolution_status"] != "MAPPED_SINGLE" or single["mapping_method"] != "APPROVED_SHORT_SKU_TO_EAN":
        failures.append(f"short SKU must resolve MAPPED_SINGLE via APPROVED_SHORT_SKU_TO_EAN: {single['mapping_resolution_status']} {single['mapping_method']}")
    if single["current_stock_qty"] != 6834.0 or single["stock_hn"] != 5435.0 or single["stock_hcm"] != 1399.0 or single["primary_ean"] != "3574661701431":
        failures.append("MAPPED_SINGLE must carry catalog EAN/stock")
    if abs(single["sold_qty_mtd_to_current_stock_pct"] - 236.0 / 6834.0) > 1e-12 or abs(single["current_stock_qty_to_sold_qty_mtd"] - 6834.0 / 236.0) > 1e-12:
        failures.append("MAPPED_SINGLE ratios wrong")
    if single["inventory_link_status"] != "MAPPED_SINGLE" or single["inventory_link_status_legacy_v4_7_5"] != "UNMAPPED" or single["sku"] != "ST01431":
        failures.append("legacy status must be preserved separately and display sku kept")

    bundle_map = {v476._norm("ST01431+ST01318"): [
        {"component_sku": "ST01431", "qty_per_bundle": 1.0, "component_role": "SOLD"},
        {"component_sku": "ST01318", "qty_per_bundle": 1.0, "component_role": "SOLD"},
    ]}
    bctx = dict(ctx, bundle_map=bundle_map)
    bundle = enrich_reporting_row(src("NHANH", ["ST01431+ST01318"], 32.0, link="COMPOSITE_REQUIRES_COMPONENT_ALLOCATION"), bctx, v476, v474)
    if bundle["mapping_resolution_status"] != "MAPPED_BUNDLE_COMPONENTS" or bundle["inventory_link_status"] == LEGACY_COMPOSITE_STATUS:
        failures.append(f"approved bundle must be MAPPED_BUNDLE_COMPONENTS: {bundle['mapping_resolution_status']}")
    if bundle["current_stock_qty"] is not None or bundle["sold_qty_mtd_to_current_stock_pct"] is not None or len(bundle["bundle_components"]) != 2:
        failures.append("bundle must not invent a combined stock / ratio and must keep components")

    unmapped = enrich_reporting_row(src("TIKTOK", ["ZZZ999"], 5.0), ctx, v476, v474)
    if unmapped["mapping_resolution_status"] != "UNMAPPED" or unmapped["current_stock_qty"] is not None or unmapped["blocked_reason"] is None:
        failures.append("unknown SKU must stay UNMAPPED with no stock")

    # v4.7.5 ranking/tie-break must be preserved even though canonical_sku changes.
    original = [
        src("GT", ["B"], 10.0, canonical="B"), src("GT", ["A"], 10.0, canonical="A"), src("GT_NV001", ["A"], 3.0, canonical="A"),
        src("SHOPEE", ["ST01431"], 236.0), src("SHOPEE", ["ST01318"], 50.0),
    ]
    enriched = [enrich_reporting_row(r, ctx, v476, v474) for r in original]
    top = _rebuild_in_v475_order(v475._build_top20_from_summary, original, enriched)
    if [r["sku"] for r in top["GT"]] != ["A", "B"] or [r["sku"] for r in top["GT_NV001"]] != ["A"]:
        failures.append(f"GT / GT_NV001 split + v4.7.5 order must be preserved: {[r['sku'] for r in top['GT']]}")
    if [r["rank_by_sold_qty"] for r in top["SHOPEE"]] != [1, 2] or top["SHOPEE"][0]["current_stock_qty"] != 6834.0:
        failures.append("rebuilt Top20 must carry enriched rows with v4.7.5 ranks")
    if any(_ORDER_TAG in r for rows in top.values() for r in rows):
        failures.append("internal order tag leaked into package rows")

    pkg = {TOP20_KEY: top, CORRECTED_TOP20_KEY: {"SHOPEE": [dict(top["SHOPEE"][0])], "GT": []}}
    a = audit_reporting_top20(pkg, sorted(v476.RESOLVED_ROW_STATUSES))
    if a["parity_mismatches"] or a["mapping_coverage_by_channel"]["SHOPEE"] != 1.0:
        failures.append(f"clean parity fixture must pass: {a['parity_mismatches']}")
    stale = copy.deepcopy(pkg)
    stale[TOP20_KEY]["SHOPEE"][0]["current_stock_qty"] = None
    stale[TOP20_KEY]["SHOPEE"][0]["mapping_resolution_status"] = "UNMAPPED"
    a = audit_reporting_top20(stale, sorted(v476.RESOLVED_ROW_STATUSES))
    if not a["parity_mismatches"] or a["mapping_coverage_by_channel"]["SHOPEE"] == 1.0:
        failures.append("stale UNMAPPED row vs corrected MAPPED_SINGLE must be detected")

    if failures:
        print("SELF-TEST FAILED", file=sys.stderr)
        for f in failures:
            print("-", f, file=sys.stderr)
        return 1
    print("SELF-TEST PASSED")
    print("Re-enrichment MAPPED_SINGLE / bundle / unmapped: PASS")
    print("v4.7.5 ranking + GT/NV001 split preserved: PASS")
    print("Stale-vs-corrected parity detection: PASS")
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
    ap.add_argument("--out-dir", default="outbox/packages")
    ap.add_argument("--store-db", action="store_true")
    ap.add_argument("--self-test", action="store_true")
    args = ap.parse_args()
    if args.self_test:
        return self_test()
    if not args.date:
        ap.error("--date is required unless --self-test is used")

    v477, v476, _v475, v474, _v47 = _load_chain()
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
    base, package = build_package(
        report_date, args.compare_mode, args.compare_date, vat_rates, alias_file, bundle_file, gift_master_file,
        include_growth_context=not args.without_growth_context,
        require_targets=not args.allow_missing_targets,
        require_inventory=not args.allow_missing_inventory,
        require_top20_mapping=not args.allow_unmapped_top20,
    )
    out_dir = Path(args.out_dir); out_dir.mkdir(parents=True, exist_ok=True)
    json_path = out_dir / f"ceo_daily_pnl_package_v4_7_8_{report_date}.json"
    md_path = out_dir / f"ceo_daily_pnl_package_v4_7_8_{report_date}.md"
    json_path.write_text(json.dumps(package, ensure_ascii=False, indent=2, default=base.json_default), encoding="utf-8")
    md = base.markdown_summary(package) + v477.markdown_reconciliation(package) + markdown_top20(package)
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
