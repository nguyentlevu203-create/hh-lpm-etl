#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""CEO Daily P&L package v4.7.7 — Nhanh approved label aliases + Parent /
Mapped-leaf / Unallocated reconciliation.

Layered on v4.7.6 (product mapping / gift / bundle, unchanged) which is layered
on v4.7.5 ... v4.5. Financial waterfall (Gross -> Net Sales -> GM1 -> CM1 ->
CM2 -> Profit, no EBITDA), exact-cancel/status semantics, Shopee/TikTok/MT/GT
logic, target logic, inventory math and the NV001 split are NOT changed.

v4.7.7 changes exactly two things:

1. Approved Nhanh label aliases (business-owner decision). Five exact
   ``nhanh.orders.label`` / ``nhanh.ads_costs.shop_label`` values are mapped
   onto the EXISTING canonical leaf catalog (no new leaf channel):

       "FB - LPM Vietnam, SET QUA 20/10"      -> FB_LPM_VIETNAM
       "FB - LPM Việt Nam"                    -> FB_LPM_VIETNAM
       "FB - LPM Việt Nam, SET QUA 20/10"     -> FB_LPM_VIETNAM
       "FB - LPM Vietnam 168, SET QUA 20/10"  -> FB_LPM_VIETNAM_168
       "OA - LPM Vietnam, SET QUA 20/10"      -> ZALO_OA_LPM

   Matching stays exact after outer trim (SQL btrim, as in v4.6.1). No fuzzy,
   startswith, accent folding or regex. ``VN Shop``, blank and any other label
   are never auto-mapped and stay in the ``_UNALLOCATED`` control bucket.

   The canonical label map ``NHANH_LABEL_TO_KEY`` lives in the v4.5 chain root
   and every layer re-imports that file through ``importlib`` (a fresh module
   object per load). Instead of editing the v4.5 root (which would silently
   change v4.5..v4.7.6 rollback behaviour), v4.7.7 installs a scoped import
   overlay for the duration of its own build only: every load of
   ``build_ceo_daily_pnl_package_v4_5.py`` made while the v4.7.7 build runs
   gets the five aliases added to its ``NHANH_LABEL_TO_KEY``. Outside the
   v4.7.7 build (v4.7.6 runner, rollback) the root map is untouched.

2. Parent NHANH = financial truth. Parent NHANH is (unchanged since v4.6) the
   direct aggregate of ALL ``nhanh.orders`` + ``nhanh.order_items`` +
   ``nhanh.ads_costs`` rows regardless of label; it is never
   SUM(mapped leaf). v4.7.7 makes the contract explicit:

       PARENT NHANH ACTUAL = MAPPED LEAF + UNALLOCATED

   and exposes ``nhanh_reconciliation_v4_7_7`` (current day, MTD, daily MTD
   history) for every additive financial metric. The v4.5 rule "any sales on
   an unmapped label => ERROR" is replaced by the v4.7.7 gates:

     GATE 1  |Parent - Mapped - Unallocated| > 1 VND on any metric => ERROR
     GATE 2  Unallocated net sales > 1 VND but Gate 1 PASS        => WARNING
     GATE 3  Company/channel totals must use Parent NHANH ACTUAL  => else ERROR
     GATE 4  An approved alias found in _UNALLOCATED               => ERROR
     GATE 5  A leaf carrying a label that is not approved for it   => ERROR;
             unknown labels (VN Shop, blank, ...) found in _UNALLOCATED
             stay in Parent and are listed (WARNING via Gate 2 when they
             carry sales).
"""
from __future__ import annotations

import argparse
import contextlib
import copy
import importlib.util
import json
import os
import sys
from pathlib import Path
from typing import Any, Dict, Iterator, List, Mapping, MutableMapping, Optional, Sequence, Tuple

PACKAGE_VERSION = "v4.7.7"
PACKAGE_VERSION_INT = 477
BASE_FILENAME = "build_ceo_daily_pnl_package_v4_7_6.py"
CHAIN_ROOT_FILENAME = "build_ceo_daily_pnl_package_v4_5.py"
CHANNELS: Tuple[str, ...] = ("GT", "MT", "NHANH", "SHOPEE", "TIKTOK")
UNALLOCATED_KEY = "_UNALLOCATED"
MONEY_TOL = 1.0

# Business-owner approved exact aliases (v4.7.7). Canonical leaf keys must
# already exist in the v4.5 NHANH_LEAF_CATALOG; no leaf channel is created.
NHANH_APPROVED_LABEL_ALIASES_V477: Dict[str, str] = {
    "FB - LPM Vietnam, SET QUA 20/10": "FB_LPM_VIETNAM",
    "FB - LPM Việt Nam": "FB_LPM_VIETNAM",
    "FB - LPM Việt Nam, SET QUA 20/10": "FB_LPM_VIETNAM",
    "FB - LPM Vietnam 168, SET QUA 20/10": "FB_LPM_VIETNAM_168",
    "OA - LPM Vietnam, SET QUA 20/10": "ZALO_OA_LPM",
}

# Additive metrics reconciled Parent vs Mapped leaf + Unallocated. Ratios/margins
# are intentionally excluded (not additive).
RECON_FIELDS: Tuple[str, ...] = (
    "gross_sales", "net_sales", "orders", "success_orders", "cancelled_orders",
    "sold_cogs", "gift_cogs", "cogs_total", "logistics_order_cost", "packaging_cost",
    "backoffice_cost", "ads_total", "gm1", "cm1", "cm2", "profit",
)
COMPANY_FIELDS: Tuple[str, ...] = ("gross_sales", "net_sales", "cogs_total", "gm1", "cm1", "cm2", "profit")

LEGACY_UNMAPPED_LABEL_ERROR = "NHANH has sales on an unmapped label. Fix nhanh.orders.label mapping before using the package."


# ---------------------------------------------------------------------------
# Scoped label-alias overlay on the v4.5 chain root.
# ---------------------------------------------------------------------------
def apply_label_alias_overlay(base_module: Any) -> None:
    """Add the approved aliases to a loaded v4.5 module's NHANH_LABEL_TO_KEY."""
    label_map = getattr(base_module, "NHANH_LABEL_TO_KEY")
    key_meta = getattr(base_module, "NHANH_KEY_TO_META")
    for label, key in NHANH_APPROVED_LABEL_ALIASES_V477.items():
        if key not in key_meta:
            raise RuntimeError(f"v4.7.7 alias target {key!r} is not a canonical Nhanh leaf")
        existing = label_map.get(label)
        if existing is not None and existing != key:
            raise RuntimeError(f"v4.7.7 alias {label!r} conflicts with existing mapping {existing!r}")
        label_map[label] = key
    base_module.NHANH_LABEL_ALIAS_OVERLAY_V477 = dict(NHANH_APPROVED_LABEL_ALIASES_V477)


class _AliasOverlayLoader:
    """Delegating loader that applies the alias overlay right after exec."""

    def __init__(self, inner: Any, counter: Dict[str, int]):
        self._inner = inner
        self._counter = counter

    def create_module(self, spec):
        return self._inner.create_module(spec)

    def exec_module(self, module) -> None:
        self._inner.exec_module(module)
        apply_label_alias_overlay(module)
        self._counter["chain_root_loads_with_overlay"] += 1

    def __getattr__(self, name: str) -> Any:
        return getattr(self._inner, name)


@contextlib.contextmanager
def nhanh_label_alias_overlay() -> Iterator[Dict[str, int]]:
    original = importlib.util.spec_from_file_location
    counter = {"chain_root_loads_with_overlay": 0}

    def patched(name, location=None, *args, **kwargs):
        spec = original(name, location, *args, **kwargs)
        if (
            spec is not None
            and spec.loader is not None
            and location is not None
            and Path(str(location)).name == CHAIN_ROOT_FILENAME
        ):
            spec.loader = _AliasOverlayLoader(spec.loader, counter)
        return spec

    importlib.util.spec_from_file_location = patched
    try:
        yield counter
    finally:
        importlib.util.spec_from_file_location = original


def _load_v476():
    path = Path(__file__).resolve().with_name(BASE_FILENAME)
    if not path.exists():
        raise FileNotFoundError(f"Missing {path}; v4.7.7 must be installed on top of v4.7.6")
    spec = importlib.util.spec_from_file_location("hh_ceo_daily_pnl_v476_base", path)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"Cannot import {path}")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


# ---------------------------------------------------------------------------
# Reconciliation helpers (pure functions on a package dict).
# ---------------------------------------------------------------------------
def _f(value: Any) -> float:
    try:
        out = float(value or 0.0)
    except (TypeError, ValueError):
        return 0.0
    return 0.0 if out != out or out in (float("inf"), float("-inf")) else out


def _pct(num: float, den: float) -> Optional[float]:
    return None if abs(den) <= 1e-9 else num / den


def _canonical_label_map(package: Mapping[str, Any]) -> Dict[str, str]:
    out: Dict[str, str] = {}
    for row in package.get("nhanh_leaf_channel_catalog") or []:
        if isinstance(row, Mapping) and row.get("key") and row.get("source_label") is not None:
            out[str(row["source_label"])] = str(row["key"])
    return out


def approved_labels_by_leaf(package: Mapping[str, Any]) -> Dict[str, List[str]]:
    by_leaf: Dict[str, List[str]] = {}
    for label, key in _canonical_label_map(package).items():
        by_leaf.setdefault(key, []).append(label)
    for label, key in NHANH_APPROVED_LABEL_ALIASES_V477.items():
        by_leaf.setdefault(key, []).append(label)
    return {k: sorted(set(v)) for k, v in by_leaf.items()}


def _leaf_keys(package: Mapping[str, Any]) -> List[str]:
    return [str(r["key"]) for r in package.get("nhanh_leaf_channel_catalog") or [] if isinstance(r, Mapping) and r.get("key")]


def _sum_rows(rows: Sequence[Mapping[str, Any]]) -> Dict[str, float]:
    return {field: sum(_f(r.get(field)) for r in rows) for field in RECON_FIELDS}


def _recon_entry(parent: Mapping[str, float], mapped: Mapping[str, float], unalloc: Mapping[str, float]) -> Dict[str, Any]:
    metrics: Dict[str, Dict[str, float]] = {}
    max_gap = 0.0
    for field in RECON_FIELDS:
        p, m, u = _f(parent.get(field)), _f(mapped.get(field)), _f(unalloc.get(field))
        gap = p - m - u
        if abs(gap) < 1e-6:
            gap = 0.0
        metrics[field] = {"parent_actual": p, "mapped_leaf": m, "unallocated": u, "reconciliation_gap": gap}
        max_gap = max(max_gap, abs(gap))
    parent_net = _f(parent.get("net_sales"))
    mapped_net = _f(mapped.get("net_sales"))
    unalloc_net = _f(unalloc.get("net_sales"))
    return {
        "parent_net_sales_actual": parent_net,
        "mapped_leaf_net_sales": mapped_net,
        "unallocated_net_sales": unalloc_net,
        "mapped_coverage_pct": _pct(mapped_net, parent_net),
        "reconciliation_gap": parent_net - mapped_net - unalloc_net if abs(parent_net - mapped_net - unalloc_net) >= 1e-6 else 0.0,
        "max_abs_gap_all_metrics": max_gap,
        "unallocated_orders": _f(unalloc.get("orders")),
        "status": "PASS" if max_gap <= MONEY_TOL else "FAIL",
        "metrics": metrics,
    }


def compute_nhanh_reconciliation(package: Mapping[str, Any]) -> Dict[str, Any]:
    """Recompute Parent / Mapped leaf / Unallocated from raw package blocks."""
    meta = package.get("metadata") or {}
    report_date = str(meta.get("report_date") or "")
    parent_rows = list(((package.get("mtd_daily_detail_by_channel") or {}).get("NHANH")) or [])
    leaf_daily = package.get("nhanh_leaf_daily_detail") or {}
    internal = package.get("nhanh_leaf_internal_cost_bucket") or {}
    unalloc_rows = list(internal.get("daily") or [])
    leaf_keys = _leaf_keys(package)

    def by_date(rows: Sequence[Mapping[str, Any]]) -> Dict[str, Mapping[str, Any]]:
        return {str(r.get("report_date")): r for r in rows if isinstance(r, Mapping)}

    parent_by = by_date(parent_rows)
    unalloc_by = by_date(unalloc_rows)
    leaf_by = {k: by_date(leaf_daily.get(k) or []) for k in leaf_keys}
    dates = sorted(set(parent_by) | set(unalloc_by) | {d for m in leaf_by.values() for d in m})

    daily: List[Dict[str, Any]] = []
    for day in dates:
        parent = _sum_rows([parent_by[day]] if day in parent_by else [])
        mapped = _sum_rows([leaf_by[k][day] for k in leaf_keys if day in leaf_by[k]])
        unalloc = _sum_rows([unalloc_by[day]] if day in unalloc_by else [])
        entry = _recon_entry(parent, mapped, unalloc)
        entry["report_date"] = day
        entry["unallocated_source_labels"] = sorted(set((unalloc_by.get(day) or {}).get("source_labels") or []))
        daily.append(entry)

    mtd_parent = _sum_rows(parent_rows)
    mtd_mapped = _sum_rows([r for k in leaf_keys for r in (leaf_daily.get(k) or [])])
    mtd_unalloc = _sum_rows(unalloc_rows)
    mtd = _recon_entry(mtd_parent, mtd_mapped, mtd_unalloc)
    current = next((d for d in daily if d["report_date"] == report_date), None)
    if current is None:
        current = _recon_entry({}, {}, {})
        current["report_date"] = report_date
        current["unallocated_source_labels"] = []
    unalloc_labels = sorted({lab for r in unalloc_rows for lab in (r.get("source_labels") or [])})
    mtd["unallocated_source_labels"] = unalloc_labels
    mtd["mtd_start"] = dates[0] if dates else None
    mtd["mtd_end"] = report_date
    return {"current": current, "mtd": mtd, "daily_mtd": daily}


def check_leaf_label_scope(package: Mapping[str, Any]) -> Dict[str, Any]:
    """Gate 4 + Gate 5 evidence: which labels landed in which leaf/bucket."""
    approved = approved_labels_by_leaf(package)
    all_approved = {lab for labs in approved.values() for lab in labs}
    leaf_daily = package.get("nhanh_leaf_daily_detail") or {}
    violations: List[str] = []
    leaf_labels: Dict[str, List[str]] = {}
    for key in _leaf_keys(package):
        seen = sorted({lab for r in (leaf_daily.get(key) or []) for lab in (r.get("source_labels") or [])})
        leaf_labels[key] = seen
        bad = [lab for lab in seen if lab not in approved.get(key, [])]
        if bad:
            violations.append(f"leaf {key} carries non-approved label(s) {bad}")
    internal = package.get("nhanh_leaf_internal_cost_bucket") or {}
    unalloc_labels = sorted({lab for r in (internal.get("daily") or []) for lab in (r.get("source_labels") or [])})
    aliases_in_unalloc = sorted(lab for lab in unalloc_labels if lab in NHANH_APPROVED_LABEL_ALIASES_V477)
    approved_in_unalloc = sorted(lab for lab in unalloc_labels if lab in all_approved)
    unknown = sorted(lab for lab in unalloc_labels if lab not in all_approved)
    return {
        "approved_labels_by_leaf": approved,
        "observed_labels_by_leaf_mtd": leaf_labels,
        "unallocated_labels_mtd": unalloc_labels,
        "approved_aliases_found_in_unallocated": aliases_in_unalloc,
        "approved_labels_found_in_unallocated": approved_in_unalloc,
        "unknown_labels_in_unallocated": unknown,
        "leaf_label_violations": violations,
    }


def check_company_uses_parent(package: Mapping[str, Any], recon: Mapping[str, Any]) -> Dict[str, Any]:
    """Gate 3: company and channel totals must carry Parent NHANH ACTUAL."""
    errors: List[str] = []
    checks: List[Dict[str, Any]] = []
    cur_parent = recon["current"]["metrics"]
    mtd_parent = recon["mtd"]["metrics"]

    def record(scope: str, field: str, expected: float, got: Any) -> None:
        if got is None:
            return
        gap = _f(got) - expected
        ok = abs(gap) <= MONEY_TOL
        checks.append({"scope": scope, "field": field, "expected": expected, "actual": _f(got), "gap": gap, "status": "PASS" if ok else "FAIL"})
        if not ok:
            errors.append(f"v4.7.7 GATE 3 {scope}.{field}: {_f(got):,.0f} != expected {expected:,.0f} (gap {gap:,.0f})")

    # NHANH channel rows must equal Parent ACTUAL.
    dmap = package.get("daily_pnl_by_channel_map") or {}
    nh_cur = ((dmap.get("NHANH") or {}).get("current")) or {}
    for field in COMPANY_FIELDS:
        if field in nh_cur:
            record("daily_pnl_by_channel_map.NHANH.current", field, cur_parent[field]["parent_actual"], nh_cur.get(field))
    comp = package.get("mtd_pnl_comparison_by_channel") or {}
    nh_mtd = ((comp.get("NHANH") or {}).get("current_mtd")) or {}
    for field in COMPANY_FIELDS:
        if field in nh_mtd:
            record("mtd_pnl_comparison_by_channel.NHANH.current_mtd", field, mtd_parent[field]["parent_actual"], nh_mtd.get(field))
    rcomp = package.get("reporting_mtd_pnl_comparison_by_channel_v4_7_5") or {}
    rnh_mtd = ((rcomp.get("NHANH") or {}).get("current_mtd")) or {}
    for field in COMPANY_FIELDS:
        if field in rnh_mtd:
            record("reporting_mtd_pnl_comparison_by_channel_v4_7_5.NHANH.current_mtd", field, mtd_parent[field]["parent_actual"], rnh_mtd.get(field))

    # Company totals must equal the sum of parent channel rows.
    ds_cur = ((package.get("daily_summary") or {}).get("current")) or {}
    for field in COMPANY_FIELDS:
        if field in ds_cur:
            expected = sum(_f(((dmap.get(ch) or {}).get("current") or {}).get(field)) for ch in CHANNELS)
            record("daily_summary.current", field, expected, ds_cur.get(field))
    tot = ((package.get("mtd_pnl_comparison_total") or {}).get("current_mtd")) or {}
    for field in COMPANY_FIELDS:
        if field in tot:
            expected = sum(_f(((comp.get(ch) or {}).get("current_mtd") or {}).get(field)) for ch in CHANNELS)
            record("mtd_pnl_comparison_total.current_mtd", field, expected, tot.get(field))
    rtot = ((package.get("reporting_mtd_pnl_comparison_total_v4_7_5") or {}).get("current_mtd")) or {}
    if rtot and tot:
        for field in COMPANY_FIELDS:
            if field in rtot and field in tot:
                record("reporting_mtd_pnl_comparison_total_v4_7_5.current_mtd(=company)", field, _f(tot.get(field)), rtot.get(field))

    # Explicit trap: company NHANH equal to mapped-leaf only while unallocated exists.
    for scope, entry, row in (("current", recon["current"], nh_cur), ("mtd", recon["mtd"], nh_mtd)):
        if abs(_f(entry["unallocated_net_sales"])) > MONEY_TOL and row and abs(_f(row.get("net_sales")) - _f(entry["mapped_leaf_net_sales"])) <= MONEY_TOL:
            errors.append(f"v4.7.7 GATE 3 {scope}: NHANH channel net_sales equals SUM(mapped leaf) and drops unallocated actual")
    return {"status": "PASS" if not errors else "FAIL", "errors": errors, "checks": checks}


def postprocess_v477(package: MutableMapping[str, Any], overlay_counter: Optional[Mapping[str, int]], v474) -> None:
    dq = package.setdefault("data_quality", {})
    dq["errors"] = [e for e in (dq.get("errors") or []) if e != LEGACY_UNMAPPED_LABEL_ERROR]

    recon = compute_nhanh_reconciliation(package)
    scope = check_leaf_label_scope(package)
    company = check_company_uses_parent(package, recon)

    scopes = recon["daily_mtd"] + [recon["mtd"]]
    if not any(recon["current"] is d for d in recon["daily_mtd"]):
        scopes.append(recon["current"])
    gate1_failures = [e for e in scopes if e["status"] != "PASS"]
    gate1 = "PASS" if not gate1_failures else "FAIL"
    if gate1_failures:
        for e in gate1_failures:
            label = e.get("report_date") or "MTD"
            v474._append_error(package, f"v4.7.7 GATE 1 Nhanh Parent != Mapped + Unallocated ({label}): max gap {e['max_abs_gap_all_metrics']:,.2f}")
    unalloc_mtd = recon["mtd"]["unallocated_net_sales"]
    gate2 = "PASS"
    if abs(unalloc_mtd) > MONEY_TOL:
        gate2 = "WARNING"
        if gate1 == "PASS":
            v474._append_warning(
                package,
                f"v4.7.7 NHANH MTD has {unalloc_mtd:,.0f} VND net sales on unclassified labels "
                f"{recon['mtd']['unallocated_source_labels']} ({recon['mtd']['mapped_coverage_pct'] or 0:.1%} mapped). "
                "Parent NHANH ACTUAL still includes it; leaf attribution shows it as 'Chưa phân loại nhãn'.",
            )
    for e in company["errors"]:
        v474._append_error(package, e)
    gate4 = "PASS" if not scope["approved_aliases_found_in_unallocated"] else "FAIL"
    if gate4 == "FAIL":
        v474._append_error(package, f"v4.7.7 GATE 4 approved alias label(s) fell into _UNALLOCATED: {scope['approved_aliases_found_in_unallocated']}")
    gate5 = "PASS" if not scope["leaf_label_violations"] else "FAIL"
    for v in scope["leaf_label_violations"]:
        v474._append_error(package, f"v4.7.7 GATE 5 {v}")
    loads = int((overlay_counter or {}).get("chain_root_loads_with_overlay", 0))
    if overlay_counter is not None and loads <= 0:
        v474._append_error(package, "v4.7.7 label alias overlay was never applied to the v4.5 chain root")

    visible = list(package.get("nhanh_leaf_visible_channels_mtd") or [])
    if UNALLOCATED_KEY in visible:
        v474._append_error(package, "v4.7.7 _UNALLOCATED must never be a visible/top Nhanh sales channel")

    package["nhanh_reconciliation_v4_7_7"] = {
        "contract": "PARENT NHANH ACTUAL = MAPPED LEAF + UNALLOCATED. Parent is direct nhanh.orders + nhanh.order_items + nhanh.ads_costs (all labels); never SUM(mapped leaf).",
        "parent_source": "mtd_daily_detail_by_channel.NHANH (DIRECT_NHANH_ORDERS_ITEMS_ADS)",
        "mapped_leaf_source": "nhanh_leaf_daily_detail (canonical leaf catalog, exact label + approved v4.7.7 aliases)",
        "unallocated_source": "nhanh_leaf_internal_cost_bucket.daily (_UNALLOCATED control bucket; not a sales channel)",
        "tolerance_vnd": MONEY_TOL,
        "fields": list(RECON_FIELDS),
        "current": recon["current"],
        "mtd": recon["mtd"],
        "daily_mtd": recon["daily_mtd"],
        "label_scope": scope,
        "company_parent_source_check": company,
        "gates": {
            "gate1_parent_reconciliation": gate1,
            "gate2_unallocated": gate2,
            "gate3_company_uses_parent": company["status"],
            "gate4_aliases_not_unallocated": gate4,
            "gate5_no_unapproved_leaf_mapping": gate5,
        },
    }
    package["nhanh_label_alias_map_v4_7_7"] = {
        "rule": "Exact nhanh label after outer trim; no fuzzy/startswith/accent folding/regex. VN Shop and blank labels are never mapped.",
        "aliases": [{"source_label": k, "leaf_channel": v} for k, v in NHANH_APPROVED_LABEL_ALIASES_V477.items()],
        "approved_labels_by_leaf": scope["approved_labels_by_leaf"],
        "chain_root_loads_with_overlay": loads,
    }

    contract = package.setdefault("excel_render_contract", {})
    contract["nhanh_reconciliation_source_v4_7_7"] = "nhanh_reconciliation_v4_7_7"
    contract["v4_7_7_nhanh_reconciliation"] = {
        "rows": [
            {"label": "NHANH MTD ACTUAL", "field": "nhanh_reconciliation_v4_7_7.mtd.parent_net_sales_actual"},
            {"label": "Đã phân loại subchannel", "field": "nhanh_reconciliation_v4_7_7.mtd.mapped_leaf_net_sales"},
            {"label": "Chưa phân loại nhãn", "field": "nhanh_reconciliation_v4_7_7.mtd.unallocated_net_sales"},
            {"label": "Tỷ lệ đã phân loại", "field": "nhanh_reconciliation_v4_7_7.mtd.mapped_coverage_pct"},
            {"label": "Reconciliation gap", "field": "nhanh_reconciliation_v4_7_7.mtd.reconciliation_gap"},
        ],
        "current_day_prefix": "nhanh_reconciliation_v4_7_7.current",
        "parent_total_rule": "Company and NHANH channel totals always use Parent NHANH ACTUAL.",
        "unallocated_rule": "_UNALLOCATED is a control bucket: never in Top Channel/leaf ranking, never re-allocated to FB/Landing/Web/OA/Instagram.",
    }

    meta = package.setdefault("metadata", {})
    meta["package_version"] = PACKAGE_VERSION
    meta["package_version_int"] = PACKAGE_VERSION_INT
    meta["upgrade_scope_v4_7_7"] = (
        "Approved exact Nhanh label aliases mapped onto existing canonical leaves; "
        "Parent NHANH = financial ACTUAL with explicit Mapped + Unallocated reconciliation and v4.7.7 gates. "
        "Financial waterfall unchanged."
    )
    rules = package.setdefault("pnl_rules", {})
    if isinstance(rules, MutableMapping):
        rules["nhanh_parent_daily"] = (
            "Parent NHANH daily P&L is direct from nhanh.orders/order_items/ads_costs (all labels) and is the financial ACTUAL. "
            "Leaves are attribution only: Parent = canonical mapped leaves (exact label + v4.7.7 approved aliases) + hidden _UNALLOCATED control bucket."
        )
    dq["v4_7_7_scope"] = {
        "gates": copy.deepcopy(package["nhanh_reconciliation_v4_7_7"]["gates"]),
        "parent_net_sales_mtd": recon["mtd"]["parent_net_sales_actual"],
        "mapped_leaf_net_sales_mtd": recon["mtd"]["mapped_leaf_net_sales"],
        "unallocated_net_sales_mtd": recon["mtd"]["unallocated_net_sales"],
        "mapped_coverage_pct_mtd": recon["mtd"]["mapped_coverage_pct"],
        "reconciliation_gap_mtd": recon["mtd"]["reconciliation_gap"],
        "unallocated_source_labels_mtd": recon["mtd"]["unallocated_source_labels"],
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
    v476 = _load_v476()
    v474 = v476._load_v475()._load_v474()
    with nhanh_label_alias_overlay() as counter:
        base45, package = v476.build_package(
            report_date_str, compare_mode, explicit_compare_date, vat_rates,
            alias_file, bundle_file, gift_master_file,
            include_growth_context=include_growth_context,
            require_targets=require_targets,
            require_inventory=require_inventory,
            require_top20_mapping=require_top20_mapping,
        )
    postprocess_v477(package, counter, v474)
    base45.PACKAGE_VERSION = PACKAGE_VERSION
    base45.PACKAGE_VERSION_INT = PACKAGE_VERSION_INT
    return base45, base45.clean(package)


def markdown_reconciliation(package: Mapping[str, Any]) -> str:
    rec = package.get("nhanh_reconciliation_v4_7_7") or {}
    lines = ["", "## NHANH reconciliation v4.7.7", ""]
    for scope in ("current", "mtd"):
        e = rec.get(scope) or {}
        cov = e.get("mapped_coverage_pct")
        lines.append(
            f"- {scope.upper()}: ACTUAL {_f(e.get('parent_net_sales_actual')):,.0f} | Đã phân loại {_f(e.get('mapped_leaf_net_sales')):,.0f} | "
            f"Chưa phân loại {_f(e.get('unallocated_net_sales')):,.0f} | Tỷ lệ {('n/a' if cov is None else f'{cov:.1%}')} | "
            f"Gap {_f(e.get('reconciliation_gap')):,.0f} | {e.get('status')}"
        )
    lines.append(f"- Gates: {json.dumps(rec.get('gates') or {}, ensure_ascii=False)}")
    return "\n".join(lines) + "\n"


def self_test() -> int:
    failures: List[str] = []
    root = Path(__file__).resolve().with_name(CHAIN_ROOT_FILENAME)

    def load_root():
        spec = importlib.util.spec_from_file_location("hh_ceo_daily_pnl_v45_selftest", root)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        return module

    with nhanh_label_alias_overlay() as counter:
        m = load_root()
    if counter["chain_root_loads_with_overlay"] != 1:
        failures.append("overlay must apply exactly once per chain-root load")
    for label, key in NHANH_APPROVED_LABEL_ALIASES_V477.items():
        if m.NHANH_LABEL_TO_KEY.get(label) != key:
            failures.append(f"alias {label!r} must map to {key}")
    if len(m.NHANH_LABEL_TO_KEY) != 12:
        failures.append(f"overlay map must hold exactly 12 approved labels, got {len(m.NHANH_LABEL_TO_KEY)}")
    if m.NHANH_LABEL_TO_KEY.get("OA - LPM Vietnam") != "ZALO_OA_LPM" or m.NHANH_LABEL_TO_KEY.get("OA - LPM Vietnam, SET QUA 20/10") != "ZALO_OA_LPM":
        failures.append("OA canonical + campaign alias must both map to ZALO_OA_LPM")
    if len(m.NHANH_LEAF_CATALOG) != 7:
        failures.append("canonical leaf catalog must stay at 7 leaves")
    for label in ("VN Shop", "", "UNALLOCATED", "FB - LPM Vietnam ", "fb - lpm vietnam", "FB - LPM Viet Nam", "OA - LPM Vietnam,SET QUA 20/10", "OA - LPM Vietnam SET QUA 20/10"):
        if label in m.NHANH_LABEL_TO_KEY:
            failures.append(f"label {label!r} must NOT be mapped")
    plain = load_root()
    if len(plain.NHANH_LABEL_TO_KEY) != 7 or any(l in plain.NHANH_LABEL_TO_KEY for l in NHANH_APPROVED_LABEL_ALIASES_V477):
        failures.append("outside the v4.7.7 build the v4.5 root map must stay untouched (rollback safety)")

    class _DQ:
        @staticmethod
        def _append_error(p, t):
            p.setdefault("data_quality", {}).setdefault("errors", []).append(t)

        @staticmethod
        def _append_warning(p, t):
            p.setdefault("data_quality", {}).setdefault("warnings", []).append(t)

        @staticmethod
        def _refresh_dq(p):
            dq = p["data_quality"]
            dq["status"] = "ERROR" if dq.get("errors") else ("WARNING" if dq.get("warnings") else "PASS")
            dq["can_send"] = not dq.get("errors")

    def row(day, net, labels=None, **kw):
        r = {"report_date": day, "net_sales": net, "gross_sales": net, "orders": 1 if net else 0, "profit": net / 10}
        r.update(kw)
        if labels is not None:
            r["source_labels"] = labels
        return r

    def fixture(unalloc_net, unalloc_labels, company_nhanh_net=None):
        parent_net = 100.0 + unalloc_net
        cn = parent_net if company_nhanh_net is None else company_nhanh_net
        return {
            "metadata": {"report_date": "2026-10-16"},
            "data_quality": {"errors": [LEGACY_UNMAPPED_LABEL_ERROR] if unalloc_net else [], "warnings": []},
            "nhanh_leaf_channel_catalog": [{"key": "FB_LPM_VIETNAM", "source_label": "FB - LPM Vietnam"}, {"key": "LANDING_PAGE", "source_label": "landing page"}],
            "mtd_daily_detail_by_channel": {"NHANH": [row("2026-10-16", parent_net, orders=2 + (1 if unalloc_net else 0))]},
            "nhanh_leaf_daily_detail": {
                "FB_LPM_VIETNAM": [row("2026-10-16", 60.0, ["FB - LPM Vietnam", "FB - LPM Việt Nam"])],
                "LANDING_PAGE": [row("2026-10-16", 40.0, ["landing page"])],
            },
            "nhanh_leaf_internal_cost_bucket": {"daily": [row("2026-10-16", unalloc_net, unalloc_labels)]},
            "daily_pnl_by_channel_map": {"NHANH": {"current": {"net_sales": cn}}},
            "mtd_pnl_comparison_by_channel": {"NHANH": {"current_mtd": {"net_sales": cn}}},
            "mtd_pnl_comparison_total": {"current_mtd": {"net_sales": cn}},
            "daily_summary": {"current": {"net_sales": cn}},
            "nhanh_leaf_visible_channels_mtd": ["FB_LPM_VIETNAM", "LANDING_PAGE"],
        }

    p = fixture(0.0, [])
    postprocess_v477(p, None, _DQ)
    if p["data_quality"]["status"] != "PASS" or p["nhanh_reconciliation_v4_7_7"]["mtd"]["reconciliation_gap"] != 0:
        failures.append(f"clean fixture must PASS: {p['data_quality']}")
    p = fixture(25.0, ["VN Shop"])
    postprocess_v477(p, None, _DQ)
    if p["data_quality"]["status"] != "WARNING" or LEGACY_UNMAPPED_LABEL_ERROR in p["data_quality"]["errors"]:
        failures.append(f"unknown label with reconciled parent must be WARNING, not ERROR: {p['data_quality']}")
    if p["nhanh_reconciliation_v4_7_7"]["label_scope"]["unknown_labels_in_unallocated"] != ["VN Shop"]:
        failures.append("VN Shop must be reported as unknown label in _UNALLOCATED")
    for alias in NHANH_APPROVED_LABEL_ALIASES_V477:
        p = fixture(25.0, [alias])
        postprocess_v477(p, None, _DQ)
        if p["data_quality"]["can_send"] or p["nhanh_reconciliation_v4_7_7"]["gates"]["gate4_aliases_not_unallocated"] != "FAIL":
            failures.append(f"approved alias {alias!r} in _UNALLOCATED must be ERROR (Gate 4)")
    p = fixture(25.0, ["VN Shop"], company_nhanh_net=100.0)
    postprocess_v477(p, None, _DQ)
    if p["data_quality"]["can_send"] or p["nhanh_reconciliation_v4_7_7"]["gates"]["gate3_company_uses_parent"] != "FAIL":
        failures.append("company total using SUM(mapped leaf) must be ERROR (Gate 3)")
    p = fixture(0.0, [])
    p["mtd_daily_detail_by_channel"]["NHANH"][0]["net_sales"] = 105.0
    postprocess_v477(p, None, _DQ)
    if p["nhanh_reconciliation_v4_7_7"]["gates"]["gate1_parent_reconciliation"] != "FAIL" or p["data_quality"]["can_send"]:
        failures.append("parent/leaf gap > 1 VND must be ERROR (Gate 1)")
    p = fixture(0.0, [])
    p["nhanh_leaf_daily_detail"]["LANDING_PAGE"][0]["source_labels"] = ["landing page", "VN Shop"]
    postprocess_v477(p, None, _DQ)
    if p["nhanh_reconciliation_v4_7_7"]["gates"]["gate5_no_unapproved_leaf_mapping"] != "FAIL":
        failures.append("unapproved label inside a leaf must be ERROR (Gate 5)")
    p = fixture(0.0, [])
    postprocess_v477(p, {"chain_root_loads_with_overlay": 0}, _DQ)
    if p["data_quality"]["can_send"]:
        failures.append("missing overlay application must be ERROR")

    if failures:
        print("SELF-TEST FAILED", file=sys.stderr)
        for f in failures:
            print("-", f, file=sys.stderr)
        return 1
    print("SELF-TEST PASSED")
    print("Alias overlay scoped to v4.7.7 build; v4.5 root untouched otherwise: PASS")
    print("VN Shop / blank / near-miss labels not mapped: PASS")
    print("Gates 1-5 + legacy unmapped-label ERROR downgrade: PASS")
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

    v476 = _load_v476()
    v475 = v476._load_v475()
    v474 = v475._load_v474()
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
    json_path = out_dir / f"ceo_daily_pnl_package_v4_7_7_{report_date}.json"
    md_path = out_dir / f"ceo_daily_pnl_package_v4_7_7_{report_date}.md"
    json_path.write_text(json.dumps(package, ensure_ascii=False, indent=2, default=base.json_default), encoding="utf-8")
    md = base.markdown_summary(package) + markdown_reconciliation(package)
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
