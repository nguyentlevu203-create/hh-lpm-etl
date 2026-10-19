#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Strict validator for CEO Daily P&L package v4.7.7.

Runs the full inherited v4.7.6 contract (Top20 / gift / inventory push /
NV001 split) via importlib, then independently recomputes the v4.7.7 Nhanh
contract from the raw package blocks (does not trust the builder's own
``nhanh_reconciliation_v4_7_7`` numbers):

  GATE 1  Parent NHANH = Mapped leaf + _UNALLOCATED within 1 VND, every
          additive metric, every MTD day + MTD total            -> ERROR
  GATE 2  _UNALLOCATED net sales > 1 VND with Gate 1 PASS       -> WARNING
          (printed, does not fail validation; builder dq must say WARNING)
  GATE 3  Company / NHANH channel totals use Parent ACTUAL      -> ERROR
  GATE 4  No approved v4.7.7 alias inside _UNALLOCATED          -> ERROR
  GATE 5  No leaf carries a label not approved for that leaf    -> ERROR
Plus: builder data_quality must be consistent with the gates (an ERROR gate
must have can_send=false; the legacy v4.5 "unmapped label" ERROR must not
survive when Gate 1 passes).
"""
from __future__ import annotations

import argparse
import copy
import importlib.util
import json
import math
import sys
from pathlib import Path
from typing import Any, Dict, List, Mapping, Sequence, Tuple

PACKAGE_VERSION = "v4.7.7"
PACKAGE_VERSION_INT = 477
INHERITED_VALIDATOR = "validate_ceo_daily_pnl_package_v4_7_6.py"
CHANNELS: Tuple[str, ...] = ("GT", "MT", "NHANH", "SHOPEE", "TIKTOK")
MONEY_TOL = 1.0
UNALLOCATED_KEY = "_UNALLOCATED"
CANONICAL_LEAF_LABELS: Dict[str, str] = {
    "FB - LPM Vietnam": "FB_LPM_VIETNAM",
    "FB - LPM Vietnam 168": "FB_LPM_VIETNAM_168",
    "FB -Blédina Brasses VN": "FB_BLEDINA_BRASSES_VN",
    "landing page": "LANDING_PAGE",
    "Web - lepetitmarseillais.vn": "WEBSITE_LPM",
    "OA - LPM Vietnam": "ZALO_OA_LPM",
    "INSTAGRAM": "INSTAGRAM",
}
APPROVED_ALIASES: Dict[str, str] = {
    "FB - LPM Vietnam, SET QUA 20/10": "FB_LPM_VIETNAM",
    "FB - LPM Việt Nam": "FB_LPM_VIETNAM",
    "FB - LPM Việt Nam, SET QUA 20/10": "FB_LPM_VIETNAM",
    "FB - LPM Vietnam 168, SET QUA 20/10": "FB_LPM_VIETNAM_168",
    "OA - LPM Vietnam, SET QUA 20/10": "ZALO_OA_LPM",
}
RECON_FIELDS: Tuple[str, ...] = (
    "gross_sales", "net_sales", "orders", "success_orders", "cancelled_orders",
    "sold_cogs", "gift_cogs", "cogs_total", "logistics_order_cost", "packaging_cost",
    "backoffice_cost", "ads_total", "gm1", "cm1", "cm2", "profit",
)
COMPANY_FIELDS: Tuple[str, ...] = ("gross_sales", "net_sales", "cogs_total", "gm1", "cm1", "cm2", "profit")
LEGACY_UNMAPPED_LABEL_ERROR = "NHANH has sales on an unmapped label. Fix nhanh.orders.label mapping before using the package."


def f(value: Any) -> float:
    try:
        out = float(value or 0.0)
    except Exception:
        return 0.0
    return 0.0 if math.isnan(out) or math.isinf(out) else out


def _load_v476_validator():
    path = Path(__file__).resolve().with_name(INHERITED_VALIDATOR)
    spec = importlib.util.spec_from_file_location("hh_ceo_daily_pnl_validator_v476", path)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"Cannot import {path}")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _approved_by_leaf() -> Dict[str, set]:
    out: Dict[str, set] = {}
    for label, key in list(CANONICAL_LEAF_LABELS.items()) + list(APPROVED_ALIASES.items()):
        out.setdefault(key, set()).add(label)
    return out


def _sum(rows: Sequence[Mapping[str, Any]]) -> Dict[str, float]:
    return {k: sum(f(r.get(k)) for r in rows) for k in RECON_FIELDS}


def validate_nhanh_v477(p: Mapping[str, Any], errors: List[str], warnings: List[str]) -> None:
    report_date = str((p.get("metadata") or {}).get("report_date") or "")
    parent_rows = list(((p.get("mtd_daily_detail_by_channel") or {}).get("NHANH")) or [])
    leaf_daily = p.get("nhanh_leaf_daily_detail") or {}
    internal = p.get("nhanh_leaf_internal_cost_bucket") or {}
    unalloc_rows = list(internal.get("daily") or [])
    catalog = {str(r.get("source_label")): str(r.get("key")) for r in (p.get("nhanh_leaf_channel_catalog") or []) if isinstance(r, Mapping)}
    if catalog != CANONICAL_LEAF_LABELS:
        errors.append(f"canonical Nhanh leaf catalog changed: {catalog}")
    leaf_keys = sorted(set(CANONICAL_LEAF_LABELS.values()))
    if not parent_rows:
        errors.append("mtd_daily_detail_by_channel.NHANH missing (Parent ACTUAL)")
    if internal.get("show_in_report") is not False:
        errors.append("_UNALLOCATED internal bucket must never render")
    if UNALLOCATED_KEY in (p.get("nhanh_leaf_visible_channels_mtd") or []):
        errors.append("_UNALLOCATED must not be a visible/top Nhanh channel")
    if any(str(c).upper() == UNALLOCATED_KEY for c in (p.get("ai_analysis_channels") or []) if isinstance(c, str)):
        errors.append("_UNALLOCATED must not be an AI-analysis/top channel")

    # GATE 1 — independent recomputation.
    by = lambda rows: {str(r.get("report_date")): r for r in rows if isinstance(r, Mapping)}
    pb, ub = by(parent_rows), by(unalloc_rows)
    lb = {k: by(leaf_daily.get(k) or []) for k in leaf_keys}
    dates = sorted(set(pb) | set(ub) | {d for m in lb.values() for d in m})
    gate1_ok = True

    def check(scope: str, parent: Mapping[str, float], mapped: Mapping[str, float], unalloc: Mapping[str, float]) -> None:
        nonlocal gate1_ok
        for k in RECON_FIELDS:
            gap = f(parent.get(k)) - f(mapped.get(k)) - f(unalloc.get(k))
            if abs(gap) > MONEY_TOL:
                gate1_ok = False
                errors.append(f"GATE 1 {scope} {k}: parent {f(parent.get(k)):,.0f} - mapped {f(mapped.get(k)):,.0f} - unallocated {f(unalloc.get(k)):,.0f} = {gap:,.2f}")

    for d in dates:
        check(d, _sum([pb[d]] if d in pb else []), _sum([lb[k][d] for k in leaf_keys if d in lb[k]]), _sum([ub[d]] if d in ub else []))
    mtd_parent = _sum(parent_rows)
    mtd_mapped = _sum([r for k in leaf_keys for r in (leaf_daily.get(k) or [])])
    mtd_unalloc = _sum(unalloc_rows)
    check("MTD", mtd_parent, mtd_mapped, mtd_unalloc)
    cur_parent = _sum([pb[report_date]] if report_date in pb else [])

    # Builder block must exist and agree with the recomputation.
    rec = p.get("nhanh_reconciliation_v4_7_7") or {}
    if not rec:
        errors.append("nhanh_reconciliation_v4_7_7 block missing")
    else:
        for scope, parent, mapped, unalloc in (
            ("current", cur_parent, _sum([lb[k][report_date] for k in leaf_keys if report_date in lb[k]]), _sum([ub[report_date]] if report_date in ub else [])),
            ("mtd", mtd_parent, mtd_mapped, mtd_unalloc),
        ):
            e = rec.get(scope) or {}
            for name, expected in (("parent_net_sales_actual", parent["net_sales"]), ("mapped_leaf_net_sales", mapped["net_sales"]), ("unallocated_net_sales", unalloc["net_sales"])):
                if abs(f(e.get(name)) - expected) > MONEY_TOL:
                    errors.append(f"nhanh_reconciliation_v4_7_7.{scope}.{name}={f(e.get(name)):,.0f} != recomputed {expected:,.0f}")
            cov = e.get("mapped_coverage_pct")
            if abs(parent["net_sales"]) > 1e-9:
                if cov is None or abs(f(cov) - mapped["net_sales"] / parent["net_sales"]) > 1e-9:
                    errors.append(f"nhanh_reconciliation_v4_7_7.{scope}.mapped_coverage_pct wrong: {cov}")
            elif cov is not None:
                errors.append(f"nhanh_reconciliation_v4_7_7.{scope}.mapped_coverage_pct must be null when parent net sales is 0")
            if e.get("status") != ("PASS" if gate1_ok else "FAIL") and scope == "mtd":
                errors.append(f"nhanh_reconciliation_v4_7_7.mtd.status={e.get('status')} inconsistent with Gate 1")

    # GATE 3 — company / channel totals carry Parent ACTUAL.
    dmap = p.get("daily_pnl_by_channel_map") or {}
    comp = p.get("mtd_pnl_comparison_by_channel") or {}
    nh_cur = ((dmap.get("NHANH") or {}).get("current")) or {}
    nh_mtd = ((comp.get("NHANH") or {}).get("current_mtd")) or {}
    if not nh_cur or not nh_mtd:
        errors.append("GATE 3 cannot locate NHANH channel current / current_mtd totals")
    for k in COMPANY_FIELDS:
        if k in nh_cur and abs(f(nh_cur.get(k)) - cur_parent[k]) > MONEY_TOL:
            errors.append(f"GATE 3 daily_pnl_by_channel_map.NHANH.current.{k}={f(nh_cur.get(k)):,.0f} != Parent ACTUAL {cur_parent[k]:,.0f}")
        if k in nh_mtd and abs(f(nh_mtd.get(k)) - mtd_parent[k]) > MONEY_TOL:
            errors.append(f"GATE 3 mtd_pnl_comparison_by_channel.NHANH.current_mtd.{k}={f(nh_mtd.get(k)):,.0f} != Parent ACTUAL {mtd_parent[k]:,.0f}")
    ds = ((p.get("daily_summary") or {}).get("current")) or {}
    tot = ((p.get("mtd_pnl_comparison_total") or {}).get("current_mtd")) or {}
    for k in COMPANY_FIELDS:
        if k in ds:
            exp = sum(f(((dmap.get(ch) or {}).get("current") or {}).get(k)) for ch in CHANNELS)
            if abs(f(ds.get(k)) - exp) > MONEY_TOL:
                errors.append(f"GATE 3 daily_summary.current.{k}={f(ds.get(k)):,.0f} != SUM(channel parents) {exp:,.0f}")
        if k in tot:
            exp = sum(f(((comp.get(ch) or {}).get("current_mtd") or {}).get(k)) for ch in CHANNELS)
            if abs(f(tot.get(k)) - exp) > MONEY_TOL:
                errors.append(f"GATE 3 mtd_pnl_comparison_total.current_mtd.{k}={f(tot.get(k)):,.0f} != SUM(channel parents) {exp:,.0f}")
    if abs(mtd_unalloc["net_sales"]) > MONEY_TOL and abs(f(nh_mtd.get("net_sales")) - mtd_mapped["net_sales"]) <= MONEY_TOL:
        errors.append("GATE 3 NHANH MTD total equals SUM(mapped leaf) and drops unallocated ACTUAL")

    # GATE 4 / GATE 5 — label scope.
    approved = _approved_by_leaf()
    for k in leaf_keys:
        labels = {lab for r in (leaf_daily.get(k) or []) for lab in (r.get("source_labels") or [])}
        bad = sorted(labels - approved.get(k, set()))
        if bad:
            errors.append(f"GATE 5 leaf {k} carries non-approved label(s) {bad}")
    unalloc_labels = sorted({lab for r in unalloc_rows for lab in (r.get("source_labels") or [])})
    aliases_in = [lab for lab in unalloc_labels if lab in APPROVED_ALIASES or lab in CANONICAL_LEAF_LABELS]
    if aliases_in:
        errors.append(f"GATE 4 approved label(s) found in _UNALLOCATED: {aliases_in}")

    # GATE 2 + dq consistency.
    dq = p.get("data_quality") or {}
    if abs(mtd_unalloc["net_sales"]) > MONEY_TOL and gate1_ok:
        warnings.append(f"GATE 2 _UNALLOCATED MTD net sales {mtd_unalloc['net_sales']:,.0f} VND on labels {unalloc_labels}")
        if dq.get("status") == "PASS":
            errors.append("data_quality.status must not be PASS while _UNALLOCATED carries sales")
    if gate1_ok and LEGACY_UNMAPPED_LABEL_ERROR in (dq.get("errors") or []):
        errors.append("legacy v4.5 unmapped-label ERROR must be replaced by v4.7.7 Gate 2 WARNING when Gate 1 passes")
    alias_block = p.get("nhanh_label_alias_map_v4_7_7") or {}
    got_aliases = {str(a.get("source_label")): str(a.get("leaf_channel")) for a in (alias_block.get("aliases") or []) if isinstance(a, Mapping)}
    if got_aliases != APPROVED_ALIASES:
        errors.append(f"nhanh_label_alias_map_v4_7_7.aliases mismatch: {got_aliases}")
    if int(f(alias_block.get("chain_root_loads_with_overlay"))) <= 0:
        errors.append("nhanh_label_alias_map_v4_7_7.chain_root_loads_with_overlay must be > 0 (alias overlay not applied)")


def validate_package(p: Mapping[str, Any], alias_file: Path | None = None) -> Tuple[List[str], List[str]]:
    errors: List[str] = []
    warnings: List[str] = []
    meta = p.get("metadata") or {}
    if meta.get("package_version") != PACKAGE_VERSION:
        errors.append(f"package_version={meta.get('package_version')}, expected {PACKAGE_VERSION}")
    if meta.get("package_version_int") != PACKAGE_VERSION_INT:
        errors.append(f"package_version_int={meta.get('package_version_int')}, expected {PACKAGE_VERSION_INT}")
    # Inherited v4.7.6 contract: run it on a shallow copy carrying the v4.7.6
    # version stamp so only its version check is neutralised.
    v476 = _load_v476_validator()
    inherited = dict(p)
    inherited_meta = dict(meta)
    inherited_meta.update({"package_version": v476.PACKAGE_VERSION, "package_version_int": v476.PACKAGE_VERSION_INT})
    inherited["metadata"] = inherited_meta
    errors.extend(f"[v4.7.6] {e}" for e in v476.validate_package(inherited, alias_file=alias_file))
    validate_nhanh_v477(p, errors, warnings)
    dq = p.get("data_quality") or {}
    if errors and dq.get("can_send") is True and not any(e.startswith("[v4.7.6]") for e in errors):
        errors.append("builder data_quality.can_send=true although v4.7.7 gates fail")
    return list(dict.fromkeys(errors)), list(dict.fromkeys(warnings))


def self_test() -> int:
    def row(day, net, labels=None, orders=None):
        r = {"report_date": day, "net_sales": net, "gross_sales": net, "orders": orders if orders is not None else (1 if net else 0)}
        if labels is not None:
            r["source_labels"] = labels
        return r

    def fixture(unalloc_net=0.0, unalloc_labels=(), company_net=None, status="PASS"):
        parent = 100.0 + unalloc_net
        cn = parent if company_net is None else company_net
        catalog = [{"key": v, "source_label": k} for k, v in CANONICAL_LEAF_LABELS.items()]
        leaf = {k: [row("2026-10-16", 0.0, [])] for k in CANONICAL_LEAF_LABELS.values()}
        leaf["FB_LPM_VIETNAM"] = [row("2026-10-16", 100.0, ["FB - LPM Vietnam", "FB - LPM Việt Nam"])]
        return {
            "metadata": {"report_date": "2026-10-16", "package_version": PACKAGE_VERSION, "package_version_int": PACKAGE_VERSION_INT},
            "data_quality": {"status": status, "can_send": True, "errors": [], "warnings": []},
            "nhanh_leaf_channel_catalog": catalog,
            "mtd_daily_detail_by_channel": {"NHANH": [row("2026-10-16", parent, orders=1 + (1 if unalloc_net else 0))]},
            "nhanh_leaf_daily_detail": leaf,
            "nhanh_leaf_internal_cost_bucket": {"show_in_report": False, "daily": [row("2026-10-16", unalloc_net, list(unalloc_labels))]},
            "nhanh_leaf_visible_channels_mtd": ["FB_LPM_VIETNAM"],
            "daily_pnl_by_channel_map": {"NHANH": {"current": {"net_sales": cn}}},
            "mtd_pnl_comparison_by_channel": {"NHANH": {"current_mtd": {"net_sales": cn}}},
            "mtd_pnl_comparison_total": {"current_mtd": {"net_sales": cn}},
            "daily_summary": {"current": {"net_sales": cn}},
            "nhanh_reconciliation_v4_7_7": {
                "current": {"parent_net_sales_actual": parent, "mapped_leaf_net_sales": 100.0, "unallocated_net_sales": unalloc_net, "mapped_coverage_pct": 100.0 / parent, "status": "PASS"},
                "mtd": {"parent_net_sales_actual": parent, "mapped_leaf_net_sales": 100.0, "unallocated_net_sales": unalloc_net, "mapped_coverage_pct": 100.0 / parent, "status": "PASS"},
            },
            "nhanh_label_alias_map_v4_7_7": {"aliases": [{"source_label": k, "leaf_channel": v} for k, v in APPROVED_ALIASES.items()], "chain_root_loads_with_overlay": 3},
        }

    failures: List[str] = []

    def run(p):
        e: List[str] = []; w: List[str] = []
        validate_nhanh_v477(p, e, w)
        return e, w

    e, w = run(fixture())
    if e or w:
        failures.append(f"clean fixture must pass: {e} {w}")
    e, w = run(fixture(25.0, ["VN Shop"], status="WARNING"))
    if e or not w:
        failures.append(f"unknown-label unallocated with reconciled parent must be WARNING only: {e} {w}")
    for alias in APPROVED_ALIASES:
        e, _ = run(fixture(25.0, [alias], status="WARNING"))
        if not any(x.startswith("GATE 4") for x in e):
            failures.append(f"approved alias {alias!r} in _UNALLOCATED must fail Gate 4")
    if len(APPROVED_ALIASES) != 5 or len(set(CANONICAL_LEAF_LABELS) | set(APPROVED_ALIASES)) != 12:
        failures.append("approved Nhanh label scope must be exactly 7 canonical + 5 aliases = 12")
    p = fixture(); p["nhanh_leaf_daily_detail"]["ZALO_OA_LPM"] = [{"report_date": "2026-10-16", "net_sales": 0.0, "source_labels": ["OA - LPM Vietnam", "OA - LPM Vietnam, SET QUA 20/10"]}]
    e, _ = run(p)
    if e:
        failures.append(f"OA campaign alias inside ZALO_OA_LPM must pass Gate 5: {e}")
    e, _ = run(fixture(25.0, ["VN Shop"], company_net=100.0, status="WARNING"))
    if not any(x.startswith("GATE 3") for x in e):
        failures.append("company total = SUM(mapped leaf) must fail Gate 3")
    p = fixture(); p["mtd_daily_detail_by_channel"]["NHANH"][0]["net_sales"] = 103.0
    e, _ = run(p)
    if not any(x.startswith("GATE 1") for x in e):
        failures.append("parent/leaf gap must fail Gate 1")
    p = fixture(); p["nhanh_leaf_daily_detail"]["LANDING_PAGE"][0]["source_labels"] = ["VN Shop"]
    e, _ = run(p)
    if not any(x.startswith("GATE 5") for x in e):
        failures.append("VN Shop inside a leaf must fail Gate 5")
    p = fixture(25.0, ["VN Shop"], status="PASS")
    e, _ = run(p)
    if not any("must not be PASS" in x for x in e):
        failures.append("dq PASS with unallocated sales must fail")
    if failures:
        print("SELF-TEST FAILED", file=sys.stderr)
        for x in failures:
            print("-", x, file=sys.stderr)
        return 1
    print("SELF-TEST PASSED")
    print("Gate 1 parent reconciliation / Gate 2 warning / Gate 3 company parent / Gate 4 aliases / Gate 5 unknown labels: PASS")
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
    errors, warnings = validate_package(package, alias_file=alias)
    for w in warnings:
        print("WARNING:", w)
    if errors:
        print("VALIDATION FAILED")
        for e in errors:
            print("-", e)
        return 1
    rec = package.get("nhanh_reconciliation_v4_7_7") or {}
    mtd = rec.get("mtd") or {}
    print("VALIDATION PASSED")
    print(f"Package: {path}")
    print(
        f"NHANH MTD ACTUAL {f(mtd.get('parent_net_sales_actual')):,.0f} = mapped {f(mtd.get('mapped_leaf_net_sales')):,.0f} "
        f"+ unallocated {f(mtd.get('unallocated_net_sales')):,.0f} (gap {f(mtd.get('reconciliation_gap')):,.0f})"
    )
    print("v4.7.7 Nhanh reconciliation gates + inherited v4.7.6 contract: PASS")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
