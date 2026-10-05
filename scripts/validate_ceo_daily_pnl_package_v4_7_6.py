#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Strict validator for CEO Daily P&L package v4.7.6.

Re-validates the v4.7.4 product-identity contract (Top20 rank ordering,
100% Top20 mapping coverage, inventory push equation, gift COGS
reconciliation, alias conflicts) with v4.7.6's fixes recognized as valid
(many-to-one EAN aliases; MAPPED_NON_STOCK_IDENTITY / NON_STOCK_IDENTITY
statuses), PLUS the v4.7.5 NV001/GT-split contract (duplicated here because
validate_ceo_daily_pnl_package_v4_7_5.py does not expose a reusable
validate_package() function to chain to)."""
from __future__ import annotations

import argparse
import csv
import json
import math
import re
import sys
from pathlib import Path
from typing import Any, Dict, List, Mapping, Sequence, Tuple

PACKAGE_VERSION = "v4.7.6"
PACKAGE_VERSION_INT = 476
CHANNELS: Tuple[str, ...] = ("GT", "MT", "NHANH", "SHOPEE", "TIKTOK")
MONEY_TOL = 1.0
QTY_TOL = 1e-6
SPECIAL = "GT_NV001"

VALID_ROW_STATUS = {"MAPPED_SINGLE", "MAPPED_IDENTITY_NO_STOCK", "MAPPED_BUNDLE_COMPONENTS", "MAPPED_NON_STOCK_IDENTITY"}
VALID_COMPONENT_STATUS = {"MAPPED", "IDENTITY_ONLY", "NON_STOCK_IDENTITY"}


def f(value: Any, default: float = 0.0) -> float:
    if value is None:
        return default
    try:
        out = float(value)
        return default if math.isnan(out) or math.isinf(out) else out
    except Exception:
        return default


def close(a: Any, b: Any, tol: float = QTY_TOL) -> bool:
    return abs(f(a) - f(b)) <= tol


def _validate_alias_file(path: Path, errors: List[str]) -> None:
    if not path.exists():
        errors.append(f"alias master not found: {path}")
        return
    short_to_ean: Dict[str, str] = {}
    approved = 0
    with path.open("r", encoding="utf-8-sig", newline="") as fh:
        rd = csv.DictReader(fh)
        for row in rd:
            if str(row.get("status") or "").strip().upper() != "APPROVED":
                continue
            ean = str(row.get("canonical_ean") or "").strip()
            short = str(row.get("short_sku") or "").strip()
            approved += 1
            if not re.fullmatch(r"\d{8,14}", ean):
                errors.append(f"invalid approved EAN: {ean}")
            sn = short.casefold()
            # Real conflict only: the same exact short SKU claimed for two
            # different EANs. One EAN with several approved short SKUs is
            # valid (v4.7.6 fix) and must NOT be flagged.
            if sn in short_to_ean and short_to_ean[sn] != ean:
                errors.append(f"alias conflict: {short} -> {short_to_ean[sn]} and {ean}")
            short_to_ean[sn] = ean
    if approved <= 0:
        errors.append("alias master has no approved rows")


def _validate_mapping_contract(p: Mapping[str, Any], alias_file: Path | None, errors: List[str]) -> None:
    alias_block = p.get("sku_alias_master_v4_7_4") or {}
    if alias_block.get("available") is not True:
        errors.append("sku_alias_master_v4_7_4.available must be true")
    if f(alias_block.get("approved_mapping_count")) <= 0:
        errors.append("sku_alias_master_v4_7_4.approved_mapping_count must be > 0")
    if alias_file is not None:
        _validate_alias_file(alias_file, errors)

    top = p.get("top_20_sku_by_channel_v4_7_4") or {}
    top_audit = p.get("top20_mapping_audit_v4_7_4") or {}
    for ch in CHANNELS:
        rows = top.get(ch) if isinstance(top, Mapping) else None
        if not isinstance(rows, Sequence):
            errors.append(f"top_20_sku_by_channel_v4_7_4 missing {ch}")
            continue
        for idx, row in enumerate(rows, 1):
            if int(f(row.get("rank_by_sold_qty"))) != idx:
                errors.append(f"top20 {ch} rank mismatch at row {idx}")
            status = str(row.get("mapping_resolution_status") or "")
            if status not in VALID_ROW_STATUS:
                errors.append(f"top20 {ch} rank {idx} unresolved: {status} (sku={row.get('sku')})")
            if status == "MAPPED_SINGLE" and not row.get("inventory_key"):
                errors.append(f"top20 {ch} rank {idx} MAPPED_SINGLE without inventory_key")
            if status == "MAPPED_IDENTITY_NO_STOCK":
                if not row.get("primary_ean"):
                    errors.append(f"top20 {ch} rank {idx} identity-only row missing EAN")
                if row.get("current_stock_qty") is not None:
                    errors.append(f"top20 {ch} rank {idx} identity-only stock must be null")
            if status == "MAPPED_NON_STOCK_IDENTITY":
                if not str(row.get("inventory_key") or "").startswith("NONSTOCK:"):
                    errors.append(f"top20 {ch} rank {idx} non-stock identity key must start with NONSTOCK:")
                if row.get("primary_ean") is not None:
                    errors.append(f"top20 {ch} rank {idx} non-stock identity must not carry an EAN")
                if row.get("current_stock_qty") is not None:
                    errors.append(f"top20 {ch} rank {idx} non-stock identity stock must be null")
            if status == "MAPPED_BUNDLE_COMPONENTS":
                comps = row.get("bundle_components") or []
                if not comps:
                    errors.append(f"top20 {ch} rank {idx} bundle has no components")
                for c in comps:
                    if str(c.get("mapping_status")) not in VALID_COMPONENT_STATUS:
                        errors.append(f"top20 {ch} rank {idx} unresolved bundle component {c.get('component_sku')}")
        cov = ((top_audit.get("mapping_coverage_by_channel") or {}).get(ch))
        if rows and not close(cov, 1.0, 1e-9):
            errors.append(f"top20 {ch} mapping coverage must be 100%, got {cov}")

    push_by_ch = p.get("inventory_push_by_channel") or {}
    seen: set = set()
    for ch in CHANNELS:
        rows = push_by_ch.get(ch) if isinstance(push_by_ch, Mapping) else None
        if not isinstance(rows, Sequence):
            errors.append(f"inventory_push_by_channel missing {ch}")
            continue
        for row in rows:
            key = str(row.get("inventory_key") or "")
            if not key:
                errors.append(f"inventory_push_by_channel.{ch} row missing identity key")
                continue
            if (ch, key) in seen:
                errors.append(f"duplicate inventory push row {ch}/{key}")
            seen.add((ch, key))
            sold = f(row.get("sold_qty_mtd")); gift = f(row.get("gift_qty_mtd")); bundle = f(row.get("bundle_unallocated_push_qty_mtd")); push = f(row.get("total_push_qty_mtd"))
            if not close(push, sold + gift + bundle):
                errors.append(f"inventory push equation mismatch {ch}/{key}: {push} != {sold}+{gift}+{bundle}")

    company = p.get("company_inventory_push_by_product") or []
    company_by_key = {str(r.get("inventory_key")): r for r in company if r.get("inventory_key")}
    if len(company_by_key) != len(company):
        errors.append("company_inventory_push_by_product has duplicate/missing inventory_key")
    for key, row in company_by_key.items():
        sold = sum(f(r.get("sold_qty_mtd")) for ch in CHANNELS for r in (push_by_ch.get(ch) or []) if str(r.get("inventory_key")) == key)
        gift = sum(f(r.get("gift_qty_mtd")) for ch in CHANNELS for r in (push_by_ch.get(ch) or []) if str(r.get("inventory_key")) == key)
        bundle = sum(f(r.get("bundle_unallocated_push_qty_mtd")) for ch in CHANNELS for r in (push_by_ch.get(ch) or []) if str(r.get("inventory_key")) == key)
        push = sum(f(r.get("total_push_qty_mtd")) for ch in CHANNELS for r in (push_by_ch.get(ch) or []) if str(r.get("inventory_key")) == key)
        if not close(row.get("sold_qty_mtd"), sold) or not close(row.get("gift_qty_mtd"), gift) or not close(row.get("bundle_unallocated_push_qty_mtd"), bundle) or not close(row.get("total_push_qty_mtd"), push):
            errors.append(f"company inventory push reconciliation mismatch {key}")

    gift_audit = p.get("shopee_gift_classification_audit_v4_7_4") or {}
    if not close(gift_audit.get("total_cogs_mtd"), f(gift_audit.get("sold_cogs_mtd")) + f(gift_audit.get("gift_cogs_mtd")), MONEY_TOL):
        errors.append("Shopee gift audit COGS split does not reconcile")

    contract = p.get("excel_render_contract") or {}
    for key, expected in {
        "top20_sku_source_v4_7_4": "top_20_sku_by_channel_v4_7_4",
        "gift_sku_source": "gift_sku_mtd_by_channel",
        "inventory_push_source": "inventory_push_by_channel",
        "company_inventory_push_source": "company_inventory_push_by_product",
    }.items():
        if contract.get(key) != expected:
            errors.append(f"excel_render_contract.{key} changed")


def _validate_nv001_contract(p: Mapping[str, Any], errors: List[str]) -> None:
    block = p.get("gt_special_employee_v4_7_5") or {}
    if block.get("employee_code") != "NV001":
        errors.append("special employee code must be NV001")
    if str(block.get("employee_name") or "").upper() != "NGUYỄN XUÂN MẠNH":
        errors.append("special employee name mismatch")
    sp = block.get("current_mtd") or {}
    if abs(f(sp.get("ads_total"))) > MONEY_TOL:
        errors.append("NV001 ads_total must be zero")
    comp = p.get("reporting_mtd_pnl_comparison_by_channel_v4_7_5") or {}
    if "GT" not in comp or SPECIAL not in comp:
        errors.append("reporting MTD comparison must contain GT and GT_NV001")
    audit = ((p.get("data_quality") or {}).get("v4_7_5_gt_special_employee") or {})
    for name in ("mtd_gt_original_equals_gt_ex_plus_nv001", "company_total_preserved"):
        gaps = audit.get(name) or {}
        for k, v in gaps.items():
            if abs(f(v)) > MONEY_TOL:
                errors.append(f"{name}.{k} gap={f(v)}")
    contract = ((p.get("excel_render_contract") or {}).get("v4_7_5_gt_special_employee") or {})
    if not contract:
        errors.append("missing Excel v4.7.5 GT special employee render contract")


def validate_package(p: Mapping[str, Any], alias_file: Path | None = None) -> List[str]:
    errors: List[str] = []
    meta = p.get("metadata") or {}
    if meta.get("package_version") != PACKAGE_VERSION:
        errors.append(f"package_version={meta.get('package_version')}, expected {PACKAGE_VERSION}")
    if meta.get("package_version_int") != PACKAGE_VERSION_INT:
        errors.append(f"package_version_int={meta.get('package_version_int')}, expected {PACKAGE_VERSION_INT}")
    _validate_mapping_contract(p, alias_file, errors)
    _validate_nv001_contract(p, errors)
    return list(dict.fromkeys(errors))


def self_test() -> int:
    fixture = {
        "metadata": {"package_version": "v4.7.6", "package_version_int": 476},
        "sku_alias_master_v4_7_4": {"available": True, "approved_mapping_count": 1},
        "top_20_sku_by_channel_v4_7_4": {ch: [] for ch in CHANNELS},
        "top20_mapping_audit_v4_7_4": {"mapping_coverage_by_channel": {ch: None for ch in CHANNELS}},
        "inventory_push_by_channel": {ch: [] for ch in CHANNELS},
        "company_inventory_push_by_product": [],
        "shopee_gift_classification_audit_v4_7_4": {"sold_cogs_mtd": 90, "gift_cogs_mtd": 10, "total_cogs_mtd": 100, "gift_qty_mtd": 1},
        "gift_sku_mtd_by_channel": {ch: [] for ch in CHANNELS},
        "excel_render_contract": {
            "top20_sku_source_v4_7_4": "top_20_sku_by_channel_v4_7_4",
            "gift_sku_source": "gift_sku_mtd_by_channel",
            "inventory_push_source": "inventory_push_by_channel",
            "company_inventory_push_source": "company_inventory_push_by_product",
            "v4_7_5_gt_special_employee": {"present": True},
        },
        "gt_special_employee_v4_7_5": {"employee_code": "NV001", "employee_name": "NGUYỄN XUÂN MẠNH", "current_mtd": {"ads_total": 0}},
        "reporting_mtd_pnl_comparison_by_channel_v4_7_5": {"GT": {}, SPECIAL: {}},
        "data_quality": {"v4_7_5_gt_special_employee": {"mtd_gt_original_equals_gt_ex_plus_nv001": {}, "company_total_preserved": {}}},
    }
    errors = validate_package(fixture, alias_file=None)
    if errors:
        print("SELF-TEST FAILED", file=sys.stderr)
        for e in errors:
            print("-", e, file=sys.stderr)
        return 1
    # A top20 row with the new MAPPED_NON_STOCK_IDENTITY status must pass.
    fixture2 = json.loads(json.dumps(fixture))
    fixture2["top_20_sku_by_channel_v4_7_4"]["NHANH"] = [{
        "rank_by_sold_qty": 1, "mapping_resolution_status": "MAPPED_NON_STOCK_IDENTITY",
        "inventory_key": "NONSTOCK:bong tam hq", "primary_ean": None, "current_stock_qty": None,
    }]
    fixture2["top20_mapping_audit_v4_7_4"]["mapping_coverage_by_channel"]["NHANH"] = 1.0
    errors2 = validate_package(fixture2, alias_file=None)
    if errors2:
        print("SELF-TEST FAILED (MAPPED_NON_STOCK_IDENTITY)", file=sys.stderr)
        for e in errors2:
            print("-", e, file=sys.stderr)
        return 1
    print("SELF-TEST PASSED")
    print("Top20 contract (incl. MAPPED_NON_STOCK_IDENTITY): PASS")
    print("Push equation / gift reconciliation guard: PASS")
    print("NV001 GT-split contract: PASS")
    return 0


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("package", nargs="?")
    ap.add_argument("--sku-map", default=None)
    ap.add_argument("--self-test", action="store_true")
    args = ap.parse_args()
    if args.self_test:
        return self_test()
    if not args.package:
        ap.error("package JSON path is required unless --self-test")
    path = Path(args.package)
    package = json.loads(path.read_text(encoding="utf-8"))
    alias = Path(args.sku_map) if args.sku_map else Path(__file__).resolve().parents[1] / "config/product_sku_alias_master_v4_7_6.csv"
    errors = validate_package(package, alias_file=alias)
    if errors:
        print("VALIDATION FAILED")
        for e in errors:
            print("-", e)
        return 1
    print("VALIDATION PASSED")
    print(f"Package: {path}")
    print("v4.7.6 alias mapping / Top20 / gift / inventory-push / NV001-split contract: PASS")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
