#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""GT_PICARE reporting split for the CEO Daily P&L v4.7.9 package.

Owner decision 2026-12-04
-------------------------
Picare (Long Châu exclusive distribution, incl. customer 0316784287 CÔNG TY TNHH THƯƠNG MẠI DƯỢC PHẨM
TRÍ NGUYỄN) is reported as its own child channel ``GT_PICARE``, NOT inside displayed GT:

- Scope = the WHOLE Picare group, defined by ``config/gt_picare_scope.csv`` (exact, normalised match on
  the ledger "Mã công trình" / "Tên nhóm khách hàng" stored in ``mtgt.sales_lines.raw_payload``, or on
  ``customer_code``). Only ``channel_group = 'GT'`` non-CVC lines are considered.
- Picare takes precedence over the NV001 employee split: a Picare line sold by NV001 leaves GT_NV001,
  any other Picare line leaves displayed GT. Source data (mtgt.sales_lines) is unchanged.
- Costs = the GT_NV001 rule: COGS from the ledger, logistics 2% and backoffice 15% of Net Sales, no ads,
  no platform/packaging cost. No own target (target = None); GT / company targets unchanged.
- Company TOTAL = GT + GT_NV001 + GT_PICARE + MT + Ecom is unchanged by construction and is gated.

Runs after ``postprocess_v479`` on the finished ``reporting_*_v4_7_5`` blocks, reusing the v4.7.5 split
helpers and the v4.7.8 identity/inventory enrichment, so every reporting block (day, MTD, previous MTD,
target progress, SKU summary, Top20, gifts) carries the same three-way GT split.
"""
from __future__ import annotations

import calendar
import copy
import csv
import datetime as dt
import re
import unicodedata
from collections import defaultdict
from pathlib import Path
from typing import Any, Dict, Iterable, List, Mapping, MutableMapping, Optional, Sequence, Tuple

CHANNEL_KEY = "GT_PICARE"
DISPLAY = "GT - Picare (Long Châu)"
PARENT = "GT"
NV001_KEY = "GT_NV001"
NV001_CODE = "NV001"
BLOCK_KEY = "gt_picare_v4_7_9"
DQ_KEY = "v4_7_9_gt_picare_split"
DEFAULT_SCOPE_FILE = "config/gt_picare_scope.csv"
REPORTING_CHANNELS: Tuple[str, ...] = ("GT", NV001_KEY, CHANNEL_KEY, "MT", "NHANH", "SHOPEE", "TIKTOK")
GT_FAMILY: Tuple[str, ...] = ("GT", NV001_KEY, CHANNEL_KEY)
MATCH_FIELDS = {
    "project_code": "raw_payload->>'Mã công trình'",
    "customer_group": "raw_payload->>'Tên nhóm khách hàng'",
    "customer_code": "customer_code",
}
EPSILON = 1.0
SKU_FIELDS = ("sold_qty", "gift_qty", "return_qty", "cancelled_qty", "sold_cogs", "gift_cogs", "source_net_sales", "source_order_count")
IDENTITY_FIELDS = ("product_id", "canonical_sku", "primary_ean", "master_product_name", "product_mapping_status",
                   "source_product_name", "candidate_product_ids")


def _f(v: Any) -> float:
    try:
        x = float(v)
    except Exception:
        return 0.0
    return 0.0 if x != x or x in (float("inf"), float("-inf")) else x


def norm(value: Any) -> str:
    text = unicodedata.normalize("NFC", str(value or ""))
    return re.sub(r"\s+", " ", text).strip().casefold()


def load_scope(path: Path) -> Dict[str, List[str]]:
    if not path.exists():
        raise FileNotFoundError(f"GT_PICARE scope file missing: {path}")
    scope: Dict[str, List[str]] = {k: [] for k in MATCH_FIELDS}
    with path.open(encoding="utf-8-sig", newline="") as fh:
        for row in csv.DictReader(fh):
            field = str(row.get("match_field") or "").strip()
            value = norm(row.get("match_value"))
            if not field and not value:
                continue
            if field not in MATCH_FIELDS or not value:
                raise ValueError(f"{path}: bad scope row {row!r}; match_field must be one of {sorted(MATCH_FIELDS)}")
            if value not in scope[field]:
                scope[field].append(value)
    if not any(scope.values()):
        raise ValueError(f"{path}: GT_PICARE scope is empty")
    return scope


def _sql_norm(expr: str) -> str:
    return f"lower(regexp_replace(btrim(COALESCE(s.{expr},'')), '[[:space:]]+', ' ', 'g'))"


def _scope_where(scope: Mapping[str, Sequence[str]]) -> Tuple[str, List[Any]]:
    parts, params = [], []
    for field, expr in MATCH_FIELDS.items():
        values = list(scope.get(field) or [])
        if values:
            parts.append(f"{_sql_norm(expr)} = ANY(%s)")
            params.append(values)
    return "(" + " OR ".join(parts) + ")", params


def _date_range(a: dt.date, b: dt.date) -> Iterable[dt.date]:
    while a <= b:
        yield a
        a += dt.timedelta(days=1)


# ---------------------------------------------------------------------------
# Source queries (read-only).
# Gross basis (fix 2026-12-07): gross_sales must use the SAME basis as the GT
# parent row (control_tower.v_scorecard_by_channel_daily.mtgt_sales:
# SALE lines quantity_sale * unit_price, pre-VAT). mtgt.sales_lines.gross_revenue
# is "Doanh số bán" * 1.08 (incl. VAT); subtracting it from the pre-VAT parent
# made GT gross negative (GT 2026-12-03: -25.5M) and left all Picare VAT in GT.
# ---------------------------------------------------------------------------
def fetch_picare(base, scope: Mapping[str, Sequence[str]], start: dt.date, end: dt.date, mtd_start: dt.date,
                 prev_start: dt.date, prev_end: dt.date) -> Dict[str, Any]:
    import psycopg2.extras
    where, wparams = _scope_where(scope)
    common = f"""
        FROM mtgt.sales_lines s
        WHERE s.sale_date BETWEEN %s AND %s
          AND upper(btrim(COALESCE(s.channel_group,''))) = 'GT'
          AND COALESCE(s.line_type,'') <> 'CVC'
          AND {where}
    """
    is_nv = "(btrim(COALESCE(s.employee_code,'')) = %s)"
    with base.connect() as conn:
        with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
            cols = base.relation_columns(cur, "mtgt", "sales_lines")
            need = {"raw_payload", "customer_code", "employee_code", "quantity_sale", "quantity_gift", "quantity_return",
                    "unit_cogs", "unit_price", "document_no", "line_type", "product_code"}
            if not need.issubset(cols):
                raise RuntimeError(f"GT_PICARE split needs mtgt.sales_lines columns {sorted(need - cols)}")
            daily = base.fetch_all(cur, f"""
                SELECT s.sale_date::date AS report_date, {is_nv} AS is_nv001,
                       SUM(CASE WHEN COALESCE(s.line_type,'') = 'SALE' THEN COALESCE(s.quantity_sale,0) * COALESCE(s.unit_price,0) ELSE 0 END)::numeric AS gross_sales,
                       SUM(COALESCE(s.net_revenue,0))::numeric AS net_sales,
                       SUM((COALESCE(s.quantity_sale,0) - COALESCE(s.quantity_return,0)) * COALESCE(s.unit_cogs,0))::numeric AS sold_cogs,
                       SUM(COALESCE(s.quantity_gift,0) * COALESCE(s.unit_cogs,0))::numeric AS gift_cogs,
                       COUNT(DISTINCT s.document_no)::numeric AS orders
                {common}
                GROUP BY 1, 2 ORDER BY 1, 2
            """, (NV001_CODE, start, end, *wparams))
            sku = base.fetch_all(cur, f"""
                SELECT s.sale_date::date AS report_date, {is_nv} AS is_nv001,
                       s.product_code::text AS source_sku, s.barcode::text AS ean, max(s.product_name)::text AS product_name,
                       SUM(GREATEST(COALESCE(s.quantity_sale,0),0))::numeric AS sold_qty,
                       SUM(GREATEST(COALESCE(s.quantity_gift,0),0))::numeric AS gift_qty,
                       SUM(GREATEST(COALESCE(s.quantity_return,0),0))::numeric AS return_qty,
                       0::numeric AS cancelled_qty,
                       SUM(GREATEST(COALESCE(s.quantity_sale,0),0) * COALESCE(s.unit_cogs,0))::numeric AS sold_cogs,
                       SUM(GREATEST(COALESCE(s.quantity_gift,0),0) * COALESCE(s.unit_cogs,0))::numeric AS gift_cogs,
                       SUM(COALESCE(s.net_revenue,0))::numeric AS source_net_sales,
                       COUNT(DISTINCT s.document_no)::numeric AS source_order_count
                {common}
                GROUP BY 1, 2, 3, 4 ORDER BY 1, 3
            """, (NV001_CODE, mtd_start, end, *wparams))

            def customers(a: dt.date, b: dt.date) -> List[Dict[str, Any]]:
                return base.fetch_all(cur, f"""
                    SELECT NULLIF(btrim(COALESCE(s.customer_code,'')),'')::text AS customer_code,
                           max(s.customer_name)::text AS customer_name,
                           string_agg(DISTINCT NULLIF(btrim(COALESCE(s.employee_code,'')),''), ', ') AS employee_codes,
                           COUNT(DISTINCT s.document_no)::numeric AS documents,
                           SUM(COALESCE(s.quantity_sale,0))::numeric AS qty_sale,
                           SUM(COALESCE(s.quantity_gift,0))::numeric AS qty_gift,
                           SUM(COALESCE(s.quantity_return,0))::numeric AS qty_return,
                           SUM(CASE WHEN COALESCE(s.line_type,'') = 'SALE' THEN COALESCE(s.quantity_sale,0) * COALESCE(s.unit_price,0) ELSE 0 END)::numeric AS gross_sales,
                           SUM(COALESCE(s.net_revenue,0))::numeric AS net_sales,
                           MIN(s.sale_date)::date AS first_purchase_date,
                           MAX(s.sale_date)::date AS last_purchase_date
                    {common}
                    GROUP BY 1 ORDER BY net_sales DESC, 1
                """, (a, b, *wparams))

            cust_cur = customers(mtd_start, end)
            cust_prev = customers(prev_start, prev_end)
    return {"daily": daily, "sku": sku, "customers_current": cust_cur, "customers_previous": cust_prev}


# ---------------------------------------------------------------------------
# Row arithmetic.
# ---------------------------------------------------------------------------
def picare_row(v475, raw: Mapping[str, Any]) -> Dict[str, Any]:
    """Same cost rule as GT_NV001 (2% logistics, 15% backoffice, no ads), relabelled as GT_PICARE."""
    row = v475._staff_pnl_from_raw(raw)
    row.update({"channel": CHANNEL_KEY, "display_channel": DISPLAY, "parent_channel": PARENT})
    row.pop("employee_code", None)
    row.pop("employee_name", None)
    sm = dict(row.get("source_map") or {})
    sm.pop("employee_filter", None)
    sm["scope_filter"] = f"channel_group=GT AND Picare scope ({DEFAULT_SCOPE_FILE}); any employee"
    sm["ads"] = "FORCED_ZERO_BY_OWNER_POLICY (same as GT_NV001)"
    row["source_map"] = sm
    return row


def subtract(v475, parent: Mapping[str, Any], part: Mapping[str, Any]) -> Dict[str, Any]:
    """parent − part on additive fields; parent's ads stay on the parent (Picare has no ads)."""
    out = copy.deepcopy(dict(parent))
    for key in v475.ADDITIVE_PNL_FIELDS:
        if key in out or abs(_f(part.get(key))) > 1e-12:
            out[key] = _f(out.get(key)) - _f(part.get(key))
    for key in ("ads_product", "ads_live", "teaser_campaign", "ads_other", "ads_total", "ads_cost_reported_legacy"):
        out[key] = _f(parent.get(key))
    v475._recalc_pnl(out)
    sm = copy.deepcopy(out.get("source_map") or {})
    sm["v4_7_9_gt_picare_exclusion"] = f"Excludes Picare scope lines ({DEFAULT_SCOPE_FILE}); reported in {CHANNEL_KEY}."
    out["source_map"] = sm
    return out


def _raw_sum(rows: Sequence[Mapping[str, Any]], day: str) -> Dict[str, Any]:
    out = {"report_date": day}
    for k in ("gross_sales", "net_sales", "sold_cogs", "gift_cogs", "orders"):
        out[k] = sum(_f(r.get(k)) for r in rows)
    return out


def split_days(v475, detail: Mapping[str, Sequence[Mapping[str, Any]]], by_day: Mapping[str, Mapping[bool, Mapping[str, Any]]],
               start: dt.date, end: dt.date) -> Dict[str, List[Dict[str, Any]]]:
    out = copy.deepcopy(dict(detail))
    gt_map = {str(r.get("report_date")): r for r in detail.get("GT") or []}
    nv_map = {str(r.get("report_date")): r for r in detail.get(NV001_KEY) or []}
    gt_rows, nv_rows, pc_rows = [], [], []
    for d in _date_range(start, end):
        k = d.isoformat()
        parts = by_day.get(k) or {}
        non, nv = parts.get(False), parts.get(True)
        gt = gt_map.get(k) or {"report_date": k, "channel": "GT"}
        nvr = nv_map.get(k) or v475._zero_special_row(d)
        gt_rows.append(subtract(v475, gt, picare_row(v475, non)) if non else copy.deepcopy(dict(gt)))
        nv_rows.append(_keep_nv_meta(subtract(v475, nvr, picare_row(v475, nv)), nvr) if nv else copy.deepcopy(dict(nvr)))
        pc_rows.append(picare_row(v475, _raw_sum([x for x in (non, nv) if x], k)))
    out["GT"], out[NV001_KEY], out[CHANNEL_KEY] = gt_rows, nv_rows, pc_rows
    return out


def _keep_nv_meta(row: Dict[str, Any], src: Mapping[str, Any]) -> Dict[str, Any]:
    for k in ("channel", "display_channel", "parent_channel", "employee_code", "employee_name"):
        if k in src:
            row[k] = src[k]
    return row


def _summary(v475, base, rows, end, ch) -> Dict[str, Any]:
    s = v475._sum_summary(base, rows, end, ch)
    if ch == CHANNEL_KEY:
        s.update({"display_channel": DISPLAY, "parent_channel": PARENT, "ads_total": 0.0})
    return base.clean(s)


# ---------------------------------------------------------------------------
# SKU split.
# ---------------------------------------------------------------------------
def split_sku_fact(fact: Sequence[Mapping[str, Any]], sku_rows: Sequence[Mapping[str, Any]]) -> Tuple[List[Dict[str, Any]], List[str]]:
    problems: List[str] = []

    def key(r):
        return (str(r.get("report_date")), str(r.get("source_sku") or ""), str(r.get("ean") or ""))

    parts: Dict[Tuple[str, Tuple[str, str, str]], Dict[str, float]] = {}
    for r in sku_rows:
        parent = NV001_KEY if r.get("is_nv001") else "GT"
        acc = parts.setdefault((parent, key(r)), defaultdict(float))
        for fld in SKU_FIELDS:
            acc[fld] += _f(r.get(fld))
    out: List[Dict[str, Any]] = []
    used = set()
    identity_src: Dict[Tuple[str, str, str], Mapping[str, Any]] = {}
    for row in fact:
        ch = str(row.get("channel"))
        p = parts.get((ch, key(row))) if ch in ("GT", NV001_KEY) else None
        if ch in ("GT", NV001_KEY):
            identity_src.setdefault(key(row), row)
        if not p:
            out.append(row)
            continue
        used.add((ch, key(row)))
        new = copy.deepcopy(dict(row))
        for fld in SKU_FIELDS:
            if new.get(fld) is not None or p.get(fld):
                new[fld] = _f(new.get(fld)) - p.get(fld, 0.0)
        new["sold_qty"] = max(_f(new.get("sold_qty")), 0.0)
        new["gift_qty"] = max(_f(new.get("gift_qty")), 0.0)
        new["total_push_qty"] = new["sold_qty"] + new["gift_qty"]
        new["total_push_cogs"] = _f(new.get("sold_cogs")) + _f(new.get("gift_cogs"))
        out.append(new)
    for pk_ in parts:
        if pk_ not in used:
            problems.append(f"Picare SKU line {pk_[1]} not found in reporting {pk_[0]} SKU fact")
    merged: Dict[Tuple[str, str, str], Dict[str, Any]] = {}
    for r in sku_rows:
        k = key(r)
        m = merged.get(k)
        if m is None:
            m = merged[k] = {"report_date": k[0], "source_sku": r.get("source_sku"), "ean": r.get("ean"), "product_name": r.get("product_name"),
                             **{fld: 0.0 for fld in SKU_FIELDS}}
        for fld in SKU_FIELDS:
            m[fld] += _f(r.get(fld))
    for k, m in merged.items():
        sold, gift = max(m["sold_qty"], 0.0), max(m["gift_qty"], 0.0)
        src = identity_src.get(k) or {}
        row = {**m, "channel": CHANNEL_KEY, "subchannel": DISPLAY, "sold_qty": sold, "gift_qty": gift, "total_push_qty": sold + gift,
               "total_push_cogs": m["sold_cogs"] + m["gift_cogs"],
               "is_composite_sku": "+" in str(m.get("source_sku") or ""),
               "component_skus": [x.strip() for x in str(m.get("source_sku") or "").split("+") if x.strip()] if "+" in str(m.get("source_sku") or "") else [],
               "gift_classification_rule": "mtgt.sales_lines.quantity_gift",
               "sold_classification_rule": "mtgt.sales_lines.quantity_sale filtered by GT_PICARE scope",
               "net_sales_allocation": "exact_line_net_revenue", "source_relation": "mtgt.sales_lines"}
        for fld in IDENTITY_FIELDS:
            if fld in src:
                row[fld] = copy.deepcopy(src[fld])
        if row.get("master_product_name"):
            row["product_name"] = row["master_product_name"]
        out.append(row)
    return out, problems


# ---------------------------------------------------------------------------
# Target progress.
# ---------------------------------------------------------------------------
def _target_actuals(row: MutableMapping[str, Any], rows: Sequence[Mapping[str, Any]], summ: Mapping[str, Any], report_date: dt.date) -> None:
    dim = calendar.monthrange(report_date.year, report_date.month)[1]
    days_left = max(dim - report_date.day, 0)
    mtd, cm2 = _f(summ.get("net_sales")), _f(summ.get("cm2"))
    day = _f(rows[-1].get("net_sales")) if rows else 0.0
    day_cm2 = _f(rows[-1].get("cm2")) if rows else 0.0
    tgt = row.get("monthly_target_net_sales")
    forecast = mtd / max(report_date.day, 1) * dim
    remaining = None if tgt is None else max(_f(tgt) - mtd, 0.0)
    row.update({
        "mtd_net_sales": mtd, "day_net_sales": day, "mtd_cm2": cm2, "day_cm2": day_cm2,
        "forecast_month_end_net_sales": forecast, "forecast_month_end_cm2": cm2 / max(report_date.day, 1) * dim,
        "days_remaining_after_report_date": days_left,
    })
    if tgt is not None:
        row.update({
            "achievement_mtd_pct": (mtd / _f(tgt)) if _f(tgt) else None,
            "remaining_target_net_sales": remaining,
            "required_daily_net_sales_remaining": (remaining / days_left) if (remaining is not None and days_left > 0) else (0.0 if remaining == 0 else None),
            "forecast_achievement_pct": (forecast / _f(tgt)) if _f(tgt) else None,
            "daily_target_achievement_pct": (day / _f(row["target_day_net_sales"])) if _f(row.get("target_day_net_sales")) else None,
            "mtd_daily_plan_achievement_pct": (mtd / _f(row["target_mtd_net_sales"])) if _f(row.get("target_mtd_net_sales")) else None,
        })


# ---------------------------------------------------------------------------
# Main entry point.
# ---------------------------------------------------------------------------
def apply(package: MutableMapping[str, Any], base, v475, v474, v47, v476, v478, alias_file: Path, bundle_file: Path,
          gift_master_file: Path, scope_file: Path, require_top20_mapping: bool = True) -> None:
    meta = package.get("metadata") or {}
    report_date = dt.date.fromisoformat(str(meta.get("report_date"))[:10])
    periods = meta.get("mtd_comparison_periods") or {}
    mtd_start = report_date.replace(day=1)
    prev_start = dt.date.fromisoformat(str(periods.get("previous_start") or (mtd_start - dt.timedelta(days=1)).replace(day=1)))
    prev_end = dt.date.fromisoformat(str(periods.get("previous_end") or (mtd_start - dt.timedelta(days=1))))
    daily_map = package.get("reporting_daily_pnl_by_channel_map_v4_7_5") or {}
    compare_date = dt.date.fromisoformat(str(((daily_map.get("GT") or {}).get("previous") or {}).get("report_date")
                                             or (report_date - dt.timedelta(days=1)).isoformat())[:10])
    for key in ("reporting_mtd_daily_detail_by_channel_v4_7_5", "reporting_previous_mtd_daily_detail_by_channel_v4_7_5",
                "reporting_mtd_pnl_comparison_by_channel_v4_7_5", "reporting_daily_pnl_by_channel_map_v4_7_5",
                "reporting_target_progress_v4_7_5", "reporting_sku_daily_fact_v4_7_5", "reporting_sku_inventory_summary_v4_7_5"):
        if not package.get(key):
            raise RuntimeError(f"GT_PICARE split requires {key}")

    scope = load_scope(scope_file)
    src = fetch_picare(base, scope, min(prev_start, compare_date, mtd_start), report_date, mtd_start, prev_start, prev_end)
    by_day: Dict[str, Dict[bool, Dict[str, Any]]] = defaultdict(dict)
    for r in src["daily"]:
        by_day[str(r["report_date"])][bool(r["is_nv001"])] = {k: r.get(k) for k in ("report_date", "gross_sales", "net_sales", "sold_cogs", "gift_cogs", "orders")}
        by_day[str(r["report_date"])][bool(r["is_nv001"])]["report_date"] = str(r["report_date"])

    old_cmp = copy.deepcopy(package["reporting_mtd_pnl_comparison_by_channel_v4_7_5"])
    old_total = copy.deepcopy(package.get("reporting_mtd_pnl_comparison_total_v4_7_5") or {})
    old_day_total = copy.deepcopy(package.get("reporting_daily_summary_v4_7_5") or {})
    old_target_total = copy.deepcopy((package["reporting_target_progress_v4_7_5"] or {}).get("total") or {})

    # 1. Daily detail (current + previous MTD).
    cur = split_days(v475, package["reporting_mtd_daily_detail_by_channel_v4_7_5"], by_day, mtd_start, report_date)
    prev = split_days(v475, package["reporting_previous_mtd_daily_detail_by_channel_v4_7_5"], by_day, prev_start, prev_end)
    package["reporting_mtd_daily_detail_by_channel_v4_7_5"] = cur
    package["reporting_previous_mtd_daily_detail_by_channel_v4_7_5"] = prev

    # 2. MTD comparison.
    cmp_ = copy.deepcopy(dict(old_cmp))
    for ch in GT_FAMILY:
        c = _summary(v475, base, cur.get(ch) or [], report_date, ch)
        p = _summary(v475, base, prev.get(ch) or [], prev_end, ch)
        entry = copy.deepcopy(dict(old_cmp.get(ch) or {"channel": ch}))
        entry.update({"channel": ch, "current_mtd": c, "previous_mtd": p, "pnl_lines": base.pnl_lines(c, p)})
        if ch == CHANNEL_KEY:
            entry["display_channel"] = DISPLAY
        cmp_[ch] = entry
    cmp_ = {ch: cmp_[ch] for ch in REPORTING_CHANNELS if ch in cmp_} | {k: v for k, v in cmp_.items() if k not in REPORTING_CHANNELS}
    package["reporting_mtd_pnl_comparison_by_channel_v4_7_5"] = base.clean(cmp_)
    tc = dict(base.aggregate([cmp_[ch]["current_mtd"] for ch in REPORTING_CHANNELS if ch in cmp_], report_date)); tc["channel"] = "TOTAL"
    tp = dict(base.aggregate([cmp_[ch]["previous_mtd"] for ch in REPORTING_CHANNELS if ch in cmp_], prev_end)); tp["channel"] = "TOTAL"

    # 3. Report day / compare day.
    def day_parts(d: dt.date) -> Tuple[Optional[Dict[str, Any]], Optional[Dict[str, Any]], Dict[str, Any]]:
        parts = by_day.get(d.isoformat()) or {}
        non, nv = parts.get(False), parts.get(True)
        return non, nv, picare_row(v475, _raw_sum([x for x in (non, nv) if x], d.isoformat()))

    dm = copy.deepcopy(dict(daily_map))
    for which, d in (("current", report_date), ("previous", compare_date)):
        non, nv, pc = day_parts(d)
        if non:
            dm["GT"][which] = subtract(v475, dm["GT"][which], picare_row(v475, non))
        if nv:
            dm[NV001_KEY][which] = _keep_nv_meta(subtract(v475, dm[NV001_KEY][which], picare_row(v475, nv)), dm[NV001_KEY][which])
        dm.setdefault(CHANNEL_KEY, {"channel": CHANNEL_KEY, "display_channel": DISPLAY, "parent_channel": PARENT})[which] = pc
    for ch in GT_FAMILY:
        dm[ch]["pnl_lines"] = base.pnl_lines(dm[ch]["current"], dm[ch]["previous"])
    package["reporting_daily_pnl_by_channel_map_v4_7_5"] = dm
    package["reporting_daily_pnl_by_channel_v4_7_5"] = [dm[ch] for ch in REPORTING_CHANNELS if ch in dm]
    dc = dict(base.aggregate([dm[ch]["current"] for ch in REPORTING_CHANNELS if ch in dm], report_date)); dc["channel"] = "TOTAL"
    dp = dict(base.aggregate([dm[ch]["previous"] for ch in REPORTING_CHANNELS if ch in dm], compare_date)); dp["channel"] = "TOTAL"

    # 4. Target progress (no Picare target; GT target unchanged, actual excludes Picare).
    tprog = copy.deepcopy(package["reporting_target_progress_v4_7_5"])
    rows = [r for r in tprog.get("rows") or [] if r.get("channel") != CHANNEL_KEY]
    for r in rows:
        if r.get("channel") in ("GT", NV001_KEY):
            ch = r["channel"]
            _target_actuals(r, cur.get(ch) or [], cmp_[ch]["current_mtd"], report_date)
            if ch == "GT":
                r["v4_7_9_picare_scope"] = "GT actual excludes NV001 and GT_PICARE"
    pc_row = {"channel": CHANNEL_KEY, "display_channel": DISPLAY, "parent_channel": PARENT, "monthly_target_net_sales": None,
              "achievement_mtd_pct": None, "remaining_target_net_sales": None, "required_daily_net_sales_remaining": None,
              "forecast_achievement_pct": None, "target_cm2": None, "cm2_target_achievement_pct": None, "target_day_net_sales": None,
              "target_mtd_net_sales": None, "daily_target_achievement_pct": None, "mtd_daily_plan_achievement_pct": None,
              "target_source_channel_codes": [], "target_note": "No target (owner 2026-12-04); reported separately, excluded from GT target actual."}
    _target_actuals(pc_row, cur.get(CHANNEL_KEY) or [], cmp_[CHANNEL_KEY]["current_mtd"], report_date)
    idx = next((i + 1 for i, r in enumerate(rows) if r.get("channel") == NV001_KEY), 1)
    rows.insert(idx, pc_row)
    tprog["rows"] = rows
    if isinstance(tprog.get("total"), dict):
        tprog["total"]["v4_7_9_total_policy"] = "TOTAL includes GT + GT_NV001 + GT_PICARE. Monthly company target is unchanged."
    package["reporting_target_progress_v4_7_5"] = tprog

    # 5. SKU fact, channel summaries, Top20 and gift views for the GT family.
    fact, sku_problems = split_sku_fact(package["reporting_sku_daily_fact_v4_7_5"], src["sku"])
    package["reporting_sku_daily_fact_v4_7_5"] = fact
    inventory = package.get("inventory") or {}
    fam_fact = [r for r in fact if str(r.get("channel")) in GT_FAMILY]
    original = v47._build_sku_inventory_summary(fam_fact, inventory, report_date, company_level=False)
    v47._attach_inventory_alerts_to_sku_summaries(original, inventory)
    catalog, alias_index, pid_index = v474.build_inventory_catalog(package)
    ctx = {"alias_master": v476.load_alias_master_v476(alias_file), "bundle_map": v476.load_bundle_map_v476(bundle_file),
           "gift_master": v476.load_non_revenue_gift_master(gift_master_file), "catalog": catalog,
           "alias_index": alias_index, "pid_index": pid_index}
    enriched = [v478.enrich_reporting_row(r, ctx, v476, v474) for r in original]
    v47._attach_inventory_alerts_to_sku_summaries(enriched, inventory)
    saved = (v475.REPORTING_CHANNELS, v478.REPORTING_CHANNELS)
    v475.REPORTING_CHANNELS = REPORTING_CHANNELS
    v478.REPORTING_CHANNELS = REPORTING_CHANNELS
    try:
        top = v478._rebuild_in_v475_order(v475._build_top20_from_summary, original, enriched)
        gifts = v478._rebuild_in_v475_order(v475._build_gift_view, original, enriched)
        summary = [r for r in package["reporting_sku_inventory_summary_v4_7_5"] if str(r.get("channel")) not in GT_FAMILY]
        package["reporting_sku_inventory_summary_v4_7_5"] = enriched + summary
        top_all = dict(package.get("reporting_top_20_sku_by_channel_v4_7_5") or {})
        gift_all = dict(package.get("reporting_gift_sku_mtd_by_channel_v4_7_5") or {})
        for ch in GT_FAMILY:
            top_all[ch] = top.get(ch) or []
            gift_all[ch] = gifts.get(ch) or []
        package["reporting_top_20_sku_by_channel_v4_7_5"] = {ch: top_all.get(ch) or [] for ch in REPORTING_CHANNELS}
        package["reporting_gift_sku_mtd_by_channel_v4_7_5"] = {ch: gift_all.get(ch) or [] for ch in REPORTING_CHANNELS}
        audit478 = v478.audit_reporting_top20(package, sorted(v476.RESOLVED_ROW_STATUSES))
    finally:
        v475.REPORTING_CHANNELS, v478.REPORTING_CHANNELS = saved
    old_audit = package.get("reporting_top20_mapping_audit_v4_7_8") or {}
    for k in ("summary_status_counts", "company_summary_status_counts", "inventory_snapshot_date"):
        if k in old_audit:
            audit478[k] = old_audit[k]
    package["reporting_top20_mapping_audit_v4_7_8"] = audit478

    # 6. NV001 block follows the post-Picare NV001 numbers.
    nvb = package.get("gt_special_employee_v4_7_5")
    if isinstance(nvb, MutableMapping):
        nvb["current_mtd"] = cmp_[NV001_KEY]["current_mtd"]
        nvb["previous_mtd"] = cmp_[NV001_KEY]["previous_mtd"]
        nvb["daily_detail_current_mtd"] = cur[NV001_KEY]
        nvb["v4_7_9_picare_note"] = "Picare-scope lines sold by NV001 are reported in GT_PICARE, not GT_NV001."

    # 7. Customers.
    prev_by_code = {str(r.get("customer_code") or ""): r for r in src["customers_previous"]}
    customers = []
    for i, r in enumerate(src["customers_current"], 1):
        p = prev_by_code.get(str(r.get("customer_code") or ""))
        pn = _f(p.get("net_sales")) if p else 0.0
        customers.append({**{k: (v.isoformat() if isinstance(v, dt.date) else (float(v) if hasattr(v, "as_tuple") else v)) for k, v in r.items()},
                          "rank_by_net_sales_mtd": i, "net_sales_prev_mtd_same_period": pn, "comparison_available": bool(p),
                          "net_sales_delta_pct": ((_f(r.get("net_sales")) - pn) / pn) if p and pn else None})

    # 8. Reconciliation gates.
    errors, recon = [], {"gt_family_mtd_equals_before": {}, "company_mtd_preserved": {}, "company_day_preserved": {}, "company_target_actual_preserved": {}}
    for field in v475.RECON_FIELDS:
        before = sum(_f(((old_cmp.get(ch) or {}).get("current_mtd") or {}).get(field)) for ch in ("GT", NV001_KEY))
        after = sum(_f(cmp_[ch]["current_mtd"].get(field)) for ch in GT_FAMILY)
        recon["gt_family_mtd_equals_before"][field] = before - after
        recon["company_mtd_preserved"][field] = _f((old_total.get("current_mtd") or {}).get(field)) - _f(tc.get(field))
        recon["company_day_preserved"][field] = _f((old_day_total.get("current") or {}).get(field)) - _f(dc.get(field))
    for field in ("mtd_net_sales", "day_net_sales", "mtd_cm2", "day_cm2"):
        recon["company_target_actual_preserved"][field] = _f(old_target_total.get(field)) - sum(_f(r.get(field)) for r in rows)
    for name, gaps in recon.items():
        for field, gap in gaps.items():
            if abs(gap) > EPSILON:
                errors.append(f"v4.7.9 GT_PICARE split {name}.{field} gap={gap:,.2f}")
    parent_sold = defaultdict(float)
    for r in package.get("sku_inventory_summary") or []:
        if str(r.get("channel")) == "GT":
            parent_sold[str(r.get("sku_identity"))] += _f(r.get("sold_qty_mtd"))
    split_sold = defaultdict(float)
    for r in package["reporting_sku_inventory_summary_v4_7_5"]:
        if str(r.get("channel")) in GT_FAMILY:
            split_sold[str(r.get("sku_identity"))] += _f(r.get("sold_qty_mtd"))
    for sid in set(parent_sold) | set(split_sold):
        if abs(parent_sold[sid] - split_sold[sid]) > 1e-6:
            errors.append(f"v4.7.9 GT_PICARE SKU split {sid}: parent GT sold {parent_sold[sid]} != GT+NV001+PICARE {split_sold[sid]}")
    errors.extend(f"v4.7.9 {p}" for p in sku_problems)
    if abs(_f(cmp_[CHANNEL_KEY]["current_mtd"].get("ads_total"))) > EPSILON:
        errors.append("v4.7.9 GT_PICARE advertising cost is not zero")
    cov = (audit478.get("mapping_coverage_by_channel") or {}).get(CHANNEL_KEY)
    if cov is not None and cov < 0.999999:
        (errors.append if require_top20_mapping else lambda t: v474._append_warning(package, t))(
            f"v4.7.9 reporting Top20 {CHANNEL_KEY} mapping coverage is {cov:.1%}; unresolved rows remain.")
    for field in v475.RECON_FIELDS:
        gap = _f((old_total.get("previous_mtd") or {}).get(field)) - _f(tp.get(field))
        recon.setdefault("company_previous_mtd_preserved", {})[field] = gap
        if abs(gap) > EPSILON:
            errors.append(f"v4.7.9 GT_PICARE split company_previous_mtd_preserved.{field} gap={gap:,.2f}")
    for e in errors:
        v474._append_error(package, e)
    # Company totals (reporting_mtd_pnl_comparison_total / reporting_daily_summary / target total) are left
    # exactly as built: the gates above prove GT + GT_NV001 + GT_PICARE + MT + Ecom equals them.

    package[BLOCK_KEY] = base.clean({
        "reporting_channel": CHANNEL_KEY,
        "display_name": DISPLAY,
        "parent_channel": PARENT,
        "scope_file": str(scope_file),
        "scope": scope,
        "policy": {
            "owner_decision": "2026-12-04: Picare group (incl. 0316784287 TRÍ NGUYỄN) is its own child channel, not displayed GT",
            "precedence_over_nv001": True,
            "exclude_from_displayed_gt_total": True,
            "include_in_company_total": True,
            "shipping_rate": v475.GT_SHIPPING_RATE,
            "backoffice_rate": v475.GT_BACKOFFICE_RATE,
            "advertising_cost": 0,
            "target": None,
        },
        "current_mtd": cmp_[CHANNEL_KEY]["current_mtd"],
        "previous_mtd": cmp_[CHANNEL_KEY]["previous_mtd"],
        "current_mtd_from_nv001": sum(_f((by_day.get(d.isoformat()) or {}).get(True, {}).get("net_sales")) for d in _date_range(mtd_start, report_date)),
        "customers_mtd": customers,
        "customer_codes_mtd": sorted({str(c.get("customer_code")) for c in customers if c.get("customer_code")}),
        "reconciliation": recon,
    })
    contract = package.setdefault("excel_render_contract", {})
    contract["v4_7_9_gt_picare"] = {
        "sheet": "01_GT",
        "channel": CHANNEL_KEY,
        "block": BLOCK_KEY,
        "channel_order": list(REPORTING_CHANNELS),
        "gt_rule": "01_GT KPIs/daily/Top20 render reporting GT = GT excluding NV001 and GT_PICARE.",
    }
    package.setdefault("pnl_rules", {})["v4_7_9_gt_picare"] = (
        "Picare scope lines (config/gt_picare_scope.csv) are reported as GT_PICARE with GT_NV001 cost rules "
        "(2% logistics, 15% backoffice, zero ads, no target); they leave displayed GT or GT_NV001; company total unchanged.")
    dq = package.setdefault("data_quality", {})
    dq[DQ_KEY] = {"reconciliation": recon, "errors": errors, "picare_mtd_net_sales": cmp_[CHANNEL_KEY]["current_mtd"].get("net_sales")}
    v474._refresh_dq(package)
