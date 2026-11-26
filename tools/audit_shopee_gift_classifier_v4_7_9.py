#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Offline raw-replay audit: Shopee gift classifier v4.7.8 (legacy) vs v4.7.9.

Read-only. Never connects to the DB (etl_common.connect is disabled) and never
moves/archives files. Replays archived SHOPMALL order exports through the
Shopee ETL parser with last-writer-wins semantics per (order id, shop label),
exactly like repeated daily ETL upserts, then classifies every item row from
its raw Excel row (the same payload the ETL stores in
shopee.order_items.raw_payload) with:

- legacy: shopee_gift_classifier_v4_7_9.legacy_is_gift_v4_7_8 (price<=0 OR name keyword)
- v4.7.9: shopee_gift_classifier_v4_7_9.classify_raw_payload (effective price only)

and recomputes the CEO Daily P&L Shopee revenue bridge and COGS split with the
builder formulas under both rules.

Unit COGS: dim.product_costs is not readable offline, so --units-from-package
derives unit COGS per seller SKU from a package's sku_daily_fact
((sold_cogs+gift_cogs)/(sold_qty+gift_qty)). Cancelled orders carry 0 COGS
(shopee_etl.py forces unit_cogs=0 for exact "Đã hủy").

Usage:
  python tools/audit_shopee_gift_classifier_v4_7_9.py --start 2026-10-01 --end 2026-10-19 \
      --units-from-package outbox/packages/ceo_daily_pnl_package_v4_7_8_2026-10-19.json --out-dir <dir>
"""
from __future__ import annotations

import argparse
import collections
import csv
import datetime as dt
import gc
import json
import re
import os
import statistics
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "scripts"))
os.environ.setdefault("ETL_DB_PASSWORD", "__offline_replay_no_db__")  # never used: connect() is disabled below

import etl_common  # noqa: E402


def _no_db(*_a, **_k):
    raise RuntimeError("DB access is disabled in this offline audit")


etl_common.connect = _no_db
import shopee_etl  # noqa: E402
import shopee_gift_classifier_v4_7_9 as clf  # noqa: E402

shopee_etl.connect = _no_db


def load_units(package_path: Optional[Path]) -> Dict[str, float]:
    if not package_path:
        return {}
    pkg = json.loads(package_path.read_text(encoding="utf-8"))
    per_sku: Dict[str, List[float]] = collections.defaultdict(list)
    for r in pkg.get("sku_daily_fact") or []:
        if r.get("channel") != "SHOPEE":
            continue
        q = float(r.get("sold_qty") or 0) + float(r.get("gift_qty") or 0)
        if q > 0:
            per_sku[str(r.get("source_sku"))].append((float(r.get("sold_cogs") or 0) + float(r.get("gift_cogs") or 0)) / q)
    return {k: statistics.median(v) for k, v in per_sku.items()}


def select_files(orders_dir: Path, start: str, end: str, max_lag_days: int) -> List[Path]:
    """Exports SHOPMALL_YYYYMMDD_*.xlsx cover roughly the 30 days before the export
    date, so only exports dated in [start, end + max_lag_days] can carry (or be the
    last writer of) an order dated in [start, end]. Name order is chronological."""
    lo = dt.date.fromisoformat(start)
    hi = dt.date.fromisoformat(end) + dt.timedelta(days=max_lag_days)
    out = []
    for p in sorted(orders_dir.glob("SHOPMALL_*.xlsx")):
        m = re.match(r"SHOPMALL_(\d{8})_", p.name)
        if m and lo <= dt.datetime.strptime(m.group(1), "%Y%m%d").date() <= hi:
            out.append(p)
    return out


def replay_orders(files: List[Path], start: str, end: str) -> Dict[tuple, dict]:
    last: Dict[tuple, dict] = {}
    for f in files:
        shopee_etl.list_input_files = lambda kind, _f=f: [_f]
        orders, _ = shopee_etl.process_order_files({}, {})
        for o in orders:
            if o.get("date") and start <= str(o["date"]) <= end:
                o["__file"] = f.name
                last[(o["ext_id"], o["shop_label"])] = o
        del orders
        gc.collect()
    return last


def analyse(orders: Dict[tuple, dict], units: Dict[str, float]):
    days: Dict[str, Dict[str, Any]] = collections.defaultdict(lambda: collections.defaultdict(float))
    changed: List[Dict[str, Any]] = []
    blank_rows: List[Dict[str, Any]] = []
    name_conflicts: List[Dict[str, Any]] = []
    missing_units = collections.Counter()
    for o in orders.values():
        day = str(o["date"])
        d = days[day]
        cancelled = bool(o["is_cancelled"])
        d["orders"] += 1
        d["cancelled_orders"] += 1 if cancelled else 0
        if not cancelled:
            d["net_sales"] += o["seller_revenue"]
            d["seller_voucher"] += o["platform_voucher"]
            d["seller_discount_order_level"] += o["seller_discount"]
        for line_no, it in enumerate(o["items"], start=1):
            raw = it.get("raw") or {}
            legacy = clf.legacy_is_gift_v4_7_8(it.get("name"), it.get("price"))
            dec = clf.classify_raw_payload(raw)
            new = bool(dec["is_gift"])
            qty = float(it["qty"])
            list_value = float(it["price"]) * qty
            subsidy = dec["seller_subsidy"] or 0.0
            unit = 0.0
            if not cancelled:
                if it["sku"] in units:
                    unit = units[it["sku"]]
                else:
                    missing_units[it["sku"]] += qty
            cogs = unit * qty
            d["evidence_incomplete_rows"] += 0 if dec["evidence_complete"] else 1
            d["item_rows"] += 1
            d["gift_rows_before"] += 1 if legacy else 0
            d["gift_rows_after"] += 1 if new else 0
            detail = {
                "report_date": day, "source_file": o["__file"], "external_order_id": o["ext_id"], "line_no": line_no,
                "status": o["status"], "is_cancelled": cancelled, "seller_sku": it["sku"], "product_name": it["name"],
                "quantity": qty, "gia_goc": it["price"], "gia_uu_dai": dec["effective_price"], "seller_subsidy": subsidy,
                "shopee_subsidy": dec["platform_subsidy"], "current_classifier": "GIFT" if legacy else "SOLD",
                "new_classifier": "GIFT" if new else "SOLD", "new_rule": dec["rule"],
            }
            if dec["effective_price"] is None:
                d["blank_gia_uu_dai_rows"] += 1
                blank_rows.append(detail)
            if not new and "không bán" in str(it.get("name") or "").casefold():
                eff = dec["effective_price"] or 0.0
                name_conflicts.append(dict(
                    detail,
                    warning="PRODUCT_NAME_CONFLICT_WITH_TRANSACTION_ECONOMICS",
                    effective_price_positive=eff > 0,
                    buyer_charged=(eff * qty) > 0,
                    subsidy_brings_price_to_zero=abs(float(it["price"]) * qty - subsidy - (dec["platform_subsidy"] or 0.0)) < 0.5,
                    in_net_sales=(not cancelled),
                    net_contribution=0.0 if cancelled else float(it["price"]) * qty - subsidy,
                ))
            d["gift_positive_price_rows_v479"] += 1 if (new and (dec["effective_price"] or 0) > 0) else 0
            for tag, is_gift in (("before", legacy), ("after", new)):
                if not is_gift:
                    d[f"gross_{tag}"] += list_value
                    if cancelled:
                        d[f"cancel_{tag}"] += list_value
                    else:
                        d[f"disc_{tag}"] += subsidy
                if not cancelled:
                    d[f"{'gift' if is_gift else 'sold'}_cogs_{tag}"] += cogs
                    d[f"{'gift' if is_gift else 'sold'}_qty_{tag}"] += qty
            if not cancelled:
                d["cogs_total"] += cogs
            d["seller_subsidy_all_rows_active"] += 0 if cancelled else subsidy
            if legacy != new:
                changed.append({
                    "report_date": day, "external_order_id": o["ext_id"], "line_no": line_no, "status": o["status"],
                    "is_cancelled": cancelled, "seller_sku": it["sku"], "product_name": it["name"], "qty": qty,
                    "original_price": it["price"], "effective_price": dec["effective_price"], "seller_subsidy": subsidy,
                    "platform_subsidy": dec["platform_subsidy"], "list_value": list_value, "cogs": cogs,
                    "current_is_gift": legacy, "proposed_is_gift": new, "proposed_rule": dec["rule"],
                    "direction": "TRUE_TO_FALSE" if legacy else "FALSE_TO_TRUE", "source_file": o["__file"],
                })
    for d in days.values():
        for tag in ("before", "after"):
            # Builder v4.5 bridge: other = (Gross - Net) - cancel - seller discount - voucher.
            disc = d["seller_discount_order_level"] if tag == "before" else d["disc_after"]
            d[f"seller_discount_{tag}"] = disc
            d[f"other_sales_adjustment_{tag}"] = d[f"gross_{tag}"] - d["net_sales"] - d[f"cancel_{tag}"] - disc - d["seller_voucher"]
        d["legacy_discount_rowsum_gap"] = d["seller_subsidy_all_rows_active"] - d["seller_discount_order_level"]
        for tag in ("before", "after"):
            d[f"revenue_bridge_gap_{tag}"] = (d[f"gross_{tag}"] - d[f"cancel_{tag}"] - d[f"seller_discount_{tag}"]
                                              - d["seller_voucher"] - d[f"other_sales_adjustment_{tag}"] - d["net_sales"])
    return days, changed, missing_units, blank_rows, name_conflicts


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--orders-dir", default="processed/Shopee/1_orders")
    ap.add_argument("--start", required=True)
    ap.add_argument("--end", required=True)
    ap.add_argument("--units-from-package")
    ap.add_argument("--max-file-lag-days", type=int, default=35)
    ap.add_argument("--out-dir", required=True)
    args = ap.parse_args()
    out = Path(args.out_dir)
    out.mkdir(parents=True, exist_ok=True)
    units = load_units(Path(args.units_from_package) if args.units_from_package else None)
    files = select_files(ROOT / args.orders_dir, args.start, args.end, args.max_file_lag_days)
    orders = replay_orders(files, args.start, args.end)
    days, changed, missing, blank_rows, name_conflicts = analyse(orders, units)
    for name, rows in (("blank_gia_uu_dai_rows", blank_rows), ("product_name_conflicts", name_conflicts)):
        with (out / f"shopee_{name}_{args.start}_{args.end}.csv").open("w", encoding="utf-8-sig", newline="") as fh:
            w = csv.DictWriter(fh, fieldnames=list(rows[0].keys()) if rows else ["report_date"])
            w.writeheader()
            w.writerows(rows)
    with (out / f"shopee_gift_confusion_rows_{args.start}_{args.end}.csv").open("w", encoding="utf-8-sig", newline="") as fh:
        cols = list(changed[0].keys()) if changed else ["report_date"]
        w = csv.DictWriter(fh, fieldnames=cols)
        w.writeheader()
        w.writerows(changed)
    summary = {"start": args.start, "end": args.end, "orders": len(orders), "days": {k: dict(v) for k, v in sorted(days.items())},
               "missing_unit_cogs_qty": dict(missing), "changed_rows": len(changed),
               "files": [f.name for f in files], "blank_gia_uu_dai_rows": len(blank_rows),
               "product_name_conflicts": len(name_conflicts)}
    (out / f"shopee_gift_replay_summary_{args.start}_{args.end}.json").write_text(json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps({k: v for k, v in summary.items() if k not in ("days", "files")}, ensure_ascii=False), f"files={len(files)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
