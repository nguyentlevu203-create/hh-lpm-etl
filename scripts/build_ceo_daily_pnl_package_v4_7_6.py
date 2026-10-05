#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""CEO Daily P&L package v4.7.6 — product mapping / gift / bundle fixes.

Layered on v4.7.5 (GT/NV001 split, unchanged). Financial math, exact-cancel
semantics, target logic, previous-MTD comparison, inventory snapshot math,
and the NV001 split are NOT changed by this version.

v4.7.6 fixes three v4.7.4 product-identity defects without touching any
revenue/COGS/P&L formula:

1. Alias loader bug: v4.7.4's `load_alias_master` incorrectly rejected a
   second short SKU approved for the same EAN as a "conflict". Business
   identity is: one exact source alias -> exactly one EAN, but one EAN MAY
   have several exact approved source aliases (e.g. TikTok sometimes
   exports a bare numeric Seller SKU such as "1172" instead of the usual
   "ST01172" for the very same physical product). v4.7.6 fixes the loader
   to allow this and only flags a real conflict (the same short SKU
   claimed for two different EANs).

2. Non-revenue gift/packaging identity: some MT/GT ledger lines record a
   free giveaway (gift bag, hair tie, gift box) under the "sold" quantity
   column with zero price/amount. mt_gt_etl.py v4.24 now reclassifies
   those exact zero-evidence rows from quantity_sale to quantity_gift at
   the source, which removes them from "Top20 SOLD SKU" entirely once
   sold_qty reaches zero. Separately, config/non_revenue_gift_skus.csv
   gives these (and a few TikTok bundle packaging/giveaway components, and
   one NHANH SKU that collides with an unrelated inventory_sku_master row)
   a stable non-stock product identity (`NONSTOCK:<normalized_source_sku>`)
   so they resolve cleanly instead of showing as UNMAPPED/AMBIGUOUS. No
   EAN is invented and no stock is invented (current_stock_qty stays
   null for these).

3. Bundle component roles: config/bundle_component_map_v4_7_6.csv adds
   explicit, approved component definitions for the two TikTok combo-box
   SKUs, with component_role extended to also allow PACKAGING and
   NON_STOCK_GIFT (in addition to the existing SOLD/GIFT/UNSPECIFIED).
   The lip-balm component in both boxes is deliberately left UNRESOLVED
   (no approved EAN) because the exact scent/pack variant implied by the
   source text ("1 son dưỡng - v" / "1 son dưỡng - vàng") could not be
   confirmed against the approved lip-balm EANs (SD72373, SD39787) from
   available evidence; both bundles therefore remain
   UNMAPPED_BUNDLE_COMPONENTS / BLOCKED_BY_MISSING_PRODUCT_IDENTITY until
   an owner confirms the exact variant. No guess is made.

All three fixes are applied on top of a SEPARATE v4.7.6 config file set
(config/product_sku_alias_master_v4_7_6.csv,
config/bundle_component_map_v4_7_6.csv, config/non_revenue_gift_skus.csv)
so the original v4.7.4/v4.7.5 config files and code are completely
untouched and still work standalone for rollback.
"""
from __future__ import annotations

import argparse
import copy
import csv
import importlib.util
import json
import os
import re
import sys
import unicodedata
from collections import defaultdict
from pathlib import Path
from typing import Any, Dict, List, Mapping, MutableMapping, Optional, Sequence, Tuple

PACKAGE_VERSION = "v4.7.6"
PACKAGE_VERSION_INT = 476
BASE_FILENAME = "build_ceo_daily_pnl_package_v4_7_5.py"
CHANNELS: Tuple[str, ...] = ("GT", "MT", "NHANH", "SHOPEE", "TIKTOK")
TOP_N = 20
DEFAULT_ALIAS_FILE = Path("config/product_sku_alias_master_v4_7_6.csv")
DEFAULT_BUNDLE_FILE = Path("config/bundle_component_map_v4_7_6.csv")
DEFAULT_GIFT_MASTER_FILE = Path("config/non_revenue_gift_skus.csv")
# Legacy v4.7.4/v4.7.5 config used ONLY for the inherited internal build call,
# so the untouched v4.7.4/v4.7.5 loader (with its known alias-conflict bug)
# never sees the new many-to-one rows. v4.7.6's own fixed loader below is the
# only code path that reads DEFAULT_ALIAS_FILE/DEFAULT_BUNDLE_FILE above.
LEGACY_ALIAS_FILE = Path("config/product_sku_alias_master_v4_7_4.csv")
LEGACY_BUNDLE_FILE = Path("config/bundle_component_map_v4_7_4.csv")

NON_STOCK_ROLES = {"PACKAGING", "NON_STOCK_GIFT"}
VALID_COMPONENT_ROLES = {"SOLD", "GIFT", "UNSPECIFIED", "PACKAGING", "NON_STOCK_GIFT"}
RESOLVED_IDENTITY_STATUSES = {"MAPPED", "IDENTITY_ONLY", "NON_STOCK_IDENTITY"}
RESOLVED_ROW_STATUSES = {
    "MAPPED_SINGLE", "MAPPED_IDENTITY_NO_STOCK", "MAPPED_BUNDLE_COMPONENTS", "MAPPED_NON_STOCK_IDENTITY",
}


def _load_v475():
    path = Path(__file__).resolve().with_name(BASE_FILENAME)
    if not path.exists():
        raise FileNotFoundError(f"Missing {path}; v4.7.6 must be installed on top of v4.7.5")
    spec = importlib.util.spec_from_file_location("hh_ceo_daily_pnl_v475_base", path)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"Cannot import {path}")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _repo_root() -> Path:
    return Path(__file__).resolve().parents[1]


def _resolve_config_path(raw: Optional[str], default_rel: Path) -> Path:
    if raw:
        path = Path(raw)
        return path if path.is_absolute() else (_repo_root() / path)
    return _repo_root() / default_rel


def _clean(value: Any) -> str:
    if value is None:
        return ""
    return re.sub(r"\s+", " ", str(value).replace("﻿", " ").replace("​", " ").replace("\xa0", " ")).strip()


def _norm(value: Any) -> str:
    if value is None:
        return ""
    text = unicodedata.normalize("NFC", str(value))
    text = text.replace("﻿", "").replace("​", "").replace("\xa0", " ")
    text = re.sub(r"\s+", " ", text).strip()
    return text.casefold()


def _is_probable_ean(value: Any) -> bool:
    return bool(re.fullmatch(r"\d{8,14}", _clean(value)))


def load_non_revenue_gift_master(path: Path) -> Dict[str, Dict[str, str]]:
    """Approved non-revenue gift/packaging identity master (section C/F).

    Returns {normalized_source_sku: {"classification": ..., "source_sku": ...}}.
    Used to resolve a standalone sales-row SKU or a bundle component to a
    stable NONSTOCK:<normalized> identity instead of UNMAPPED/AMBIGUOUS. No
    EAN or inventory_key is ever invented for these.
    """
    out: Dict[str, Dict[str, str]] = {}
    if not path.exists():
        raise FileNotFoundError(f"Missing non-revenue gift/packaging master: {path}")
    with path.open("r", encoding="utf-8-sig", newline="") as f:
        reader = csv.DictReader(f)
        for raw in reader:
            status = _clean(raw.get("status")).upper()
            classification = _clean(raw.get("classification")).upper()
            sku = _clean(raw.get("source_sku"))
            if status != "APPROVED" or classification not in {"GIFT", "PACKAGING"} or not sku:
                continue
            out[_norm(sku)] = {"classification": classification, "source_sku": sku}
    return out


def load_alias_master_v476(path: Path) -> Dict[str, Any]:
    """Fixed alias loader: one short SKU -> exactly one EAN, but one EAN MAY
    have several approved short SKUs (fixes the v4.7.4 false-conflict bug).
    """
    if not path.exists():
        raise FileNotFoundError(f"Missing alias master: {path}")
    short_to_ean: Dict[str, str] = {}
    ean_to_shorts: Dict[str, set] = defaultdict(set)
    rows: List[Dict[str, Any]] = []
    conflicts: List[str] = []
    with path.open("r", encoding="utf-8-sig", newline="") as f:
        reader = csv.DictReader(f)
        required = {"canonical_ean", "short_sku", "status"}
        if not required.issubset(set(reader.fieldnames or [])):
            raise ValueError(f"Alias master missing columns: {sorted(required - set(reader.fieldnames or []))}")
        for raw in reader:
            ean = _clean(raw.get("canonical_ean"))
            short = _clean(raw.get("short_sku"))
            status = _clean(raw.get("status")).upper()
            if status != "APPROVED":
                continue
            if not _is_probable_ean(ean):
                conflicts.append(f"invalid EAN {ean!r}")
                continue
            if not short:
                conflicts.append(f"blank short_sku for EAN {ean}")
                continue
            sn = _norm(short)
            if sn in short_to_ean and short_to_ean[sn] != ean:
                # Real conflict: the same exact short SKU is claimed for two
                # different EANs. Never silently pick one.
                conflicts.append(f"short SKU {short} maps to both {short_to_ean[sn]} and {ean}")
                continue
            short_to_ean[sn] = ean
            ean_to_shorts[_norm(ean)].add(sn)
            rows.append({
                "canonical_ean": ean,
                "short_sku": short,
                "source_row": raw.get("source_row"),
                "source_file": raw.get("source_file"),
            })
    if conflicts:
        raise ValueError("Alias master conflicts: " + "; ".join(conflicts[:20]))
    return {
        "path": str(path),
        "approved_rows": rows,
        "approved_count": len(rows),
        "short_to_ean": short_to_ean,
        "ean_to_shorts": {k: sorted(v) for k, v in ean_to_shorts.items()},
    }


def load_bundle_map_v476(path: Path) -> Dict[str, List[Dict[str, Any]]]:
    result: Dict[str, List[Dict[str, Any]]] = defaultdict(list)
    if not path.exists():
        return result
    with path.open("r", encoding="utf-8-sig", newline="") as f:
        reader = csv.DictReader(f)
        for raw in reader:
            approved = _clean(raw.get("approved")).lower() in {"1", "true", "yes", "y"}
            if not approved:
                continue
            bundle = _clean(raw.get("bundle_sku"))
            comp = _clean(raw.get("component_sku"))
            if not bundle or not comp:
                continue
            try:
                qty = float(raw.get("qty_per_bundle") or 1.0)
            except (TypeError, ValueError):
                qty = 1.0
            if qty <= 0:
                continue
            role = _clean(raw.get("component_role")).upper() or "UNSPECIFIED"
            if role not in VALID_COMPONENT_ROLES:
                role = "UNSPECIFIED"
            result[_norm(bundle)].append({
                "component_sku": comp,
                "qty_per_bundle": qty,
                "component_role": role,
                "source": "APPROVED_BUNDLE_MAP_V4_7_6",
            })
    return result


def _scalar_resolution_v476(
    identifier: Any,
    alias_master: Mapping[str, Any],
    alias_index: Mapping[str, set],
    gift_master: Mapping[str, Dict[str, str]],
) -> Dict[str, Any]:
    value = _clean(identifier)
    if not value:
        return {"status": "EMPTY", "identifier": value, "candidates": []}
    norm_value = _norm(value)
    gift_entry = gift_master.get(norm_value)
    if gift_entry:
        # Approved non-revenue identity takes priority over inventory-catalog
        # text matching, which is how an unrelated EAN row sharing the same
        # free-text name (e.g. "BONG TAM HQ") would otherwise show up as a
        # false AMBIGUOUS conflict. No EAN/inventory is invented; stock stays
        # null downstream.
        return {
            "status": "NON_STOCK_IDENTITY",
            "identifier": value,
            "canonical_ean": None,
            "inventory_key": f"NONSTOCK:{norm_value}",
            "candidates": [],
            "mapping_method": "APPROVED_NON_REVENUE_GIFT_MASTER",
            "non_stock_classification": gift_entry["classification"],
        }
    candidates: set = set(alias_index.get(norm_value) or set())
    ean: Optional[str] = value if _is_probable_ean(value) else None
    short_map = alias_master.get("short_to_ean") or {}
    if not ean:
        ean = short_map.get(norm_value)
    if ean:
        candidates |= set(alias_index.get(_norm(ean)) or set())
    if len(candidates) == 1:
        return {
            "status": "MAPPED",
            "identifier": value,
            "canonical_ean": ean,
            "inventory_key": next(iter(candidates)),
            "candidates": sorted(candidates),
            "mapping_method": "EXACT_EAN" if _is_probable_ean(value) else ("APPROVED_SHORT_SKU_TO_EAN" if ean else "EXACT_INVENTORY_IDENTIFIER"),
        }
    if len(candidates) > 1:
        return {"status": "AMBIGUOUS", "identifier": value, "canonical_ean": ean, "candidates": sorted(candidates)}
    if ean:
        return {
            "status": "IDENTITY_ONLY",
            "identifier": value,
            "canonical_ean": ean,
            "candidates": [],
            "mapping_method": "EXACT_EAN_NO_ACTIVE_STOCK" if _is_probable_ean(value) else "APPROVED_SHORT_SKU_TO_EAN_NO_ACTIVE_STOCK",
        }
    return {"status": "UNMAPPED", "identifier": value, "canonical_ean": ean, "candidates": []}


def resolve_sales_row_v476(
    row: Mapping[str, Any],
    alias_master: Mapping[str, Any],
    bundle_map: Mapping[str, List[Dict[str, Any]]],
    catalog: Mapping[str, Mapping[str, Any]],
    alias_index: Mapping[str, set],
    pid_index: Mapping[str, str],
    gift_master: Mapping[str, Dict[str, str]],
    v474,
) -> Dict[str, Any]:
    source_skus = [_clean(x) for x in (row.get("source_skus") or []) if _clean(x)]
    if row.get("source_sku") and _clean(row.get("source_sku")) not in source_skus:
        source_skus.append(_clean(row.get("source_sku")))
    composite_source = next((s for s in source_skus if v474.parse_composite_sku(s, bundle_map)), None)
    if composite_source:
        components = v474.parse_composite_sku(composite_source, bundle_map) or []
        resolved_components: List[Dict[str, Any]] = []
        all_mapped = True
        for comp in components:
            r = _scalar_resolution_v476(comp.get("component_sku"), alias_master, alias_index, gift_master)
            inv = catalog.get(r.get("inventory_key")) if r.get("inventory_key") else None
            rr = dict(comp)
            rr.update({
                "mapping_status": r.get("status"),
                "mapping_method": r.get("mapping_method"),
                "canonical_ean": r.get("canonical_ean") or ((inv or {}).get("primary_ean")),
                "inventory_key": r.get("inventory_key"),
                "product_id": (inv or {}).get("product_id"),
                "canonical_sku": (inv or {}).get("canonical_sku"),
                "product_name": (inv or {}).get("product_name") or r.get("identifier"),
                "current_stock_qty": (inv or {}).get("current_stock_qty"),
                "stock_hn": (inv or {}).get("stock_hn"),
                "stock_hcm": (inv or {}).get("stock_hcm"),
                "stock_hcm_nhan_tem": (inv or {}).get("stock_hcm_nhan_tem"),
                "earliest_expiry_date": (inv or {}).get("earliest_expiry_date"),
                "non_stock_classification": r.get("non_stock_classification"),
            })
            if r.get("status") not in RESOLVED_IDENTITY_STATUSES:
                all_mapped = False
                rr["blocked_reason"] = "BLOCKED_BY_MISSING_PRODUCT_IDENTITY"
            resolved_components.append(rr)
        return {
            "status": "MAPPED_BUNDLE_COMPONENTS" if all_mapped else "UNMAPPED_BUNDLE_COMPONENTS",
            "source_sku": composite_source,
            "is_bundle": True,
            "components": resolved_components,
            "inventory_key": None,
            "canonical_ean": None,
            "mapping_method": "BUNDLE_COMPONENT_RESOLUTION_V4_7_6",
        }

    candidates: Dict[str, Dict[str, Any]] = {}
    identity_only: Dict[str, Dict[str, Any]] = {}
    non_stock_only: Dict[str, Dict[str, Any]] = {}
    for value in source_skus + [row.get("canonical_sku"), row.get("primary_ean"), row.get("ean")]:
        r = _scalar_resolution_v476(value, alias_master, alias_index, gift_master)
        if r.get("status") == "MAPPED":
            candidates[str(r.get("inventory_key"))] = r
        elif r.get("status") == "IDENTITY_ONLY" and r.get("canonical_ean"):
            identity_only[str(r.get("canonical_ean"))] = r
        elif r.get("status") == "NON_STOCK_IDENTITY":
            non_stock_only[str(r.get("inventory_key"))] = r
        elif r.get("status") == "AMBIGUOUS":
            return {"status": "AMBIGUOUS", "source_skus": source_skus, "candidates": r.get("candidates") or [], "is_bundle": False}
    pid = _clean(row.get("product_id"))
    if pid and pid in pid_index:
        candidates.setdefault(pid_index[pid], {
            "status": "MAPPED", "inventory_key": pid_index[pid], "mapping_method": "PRODUCT_ID_FALLBACK", "identifier": pid,
        })
    if len(candidates) == 1:
        key, r = next(iter(candidates.items()))
        inv = catalog.get(key) or {}
        return {
            "status": "MAPPED_SINGLE",
            "is_bundle": False,
            "inventory_key": key,
            "mapping_method": r.get("mapping_method"),
            "matched_identifier": r.get("identifier"),
            "canonical_ean": r.get("canonical_ean") or inv.get("primary_ean"),
            "product_id": inv.get("product_id") or row.get("product_id"),
            "canonical_sku": inv.get("canonical_sku") or row.get("canonical_sku"),
            "product_name": inv.get("product_name") or row.get("product_name"),
            "current_stock_qty": inv.get("current_stock_qty"),
            "stock_hn": inv.get("stock_hn"),
            "stock_hcm": inv.get("stock_hcm"),
            "stock_hcm_nhan_tem": inv.get("stock_hcm_nhan_tem"),
            "stock_hcm_total": inv.get("stock_hcm_total"),
            "lot_count": inv.get("lot_count"),
            "earliest_expiry_date": inv.get("earliest_expiry_date"),
            "source_skus": source_skus,
        }
    if len(candidates) > 1:
        return {"status": "AMBIGUOUS", "is_bundle": False, "source_skus": source_skus, "candidates": sorted(candidates)}
    if len(identity_only) == 1:
        ean, r = next(iter(identity_only.items()))
        return {
            "status": "MAPPED_IDENTITY_NO_STOCK",
            "is_bundle": False,
            "inventory_key": None,
            "mapping_method": r.get("mapping_method"),
            "matched_identifier": r.get("identifier"),
            "canonical_ean": ean,
            "product_id": row.get("product_id"),
            "canonical_sku": row.get("canonical_sku") or ean,
            "product_name": row.get("product_name"),
            "current_stock_qty": None,
            "stock_hn": None,
            "stock_hcm": None,
            "stock_hcm_nhan_tem": None,
            "stock_hcm_total": None,
            "lot_count": None,
            "earliest_expiry_date": None,
            "source_skus": source_skus,
        }
    if len(identity_only) > 1:
        return {"status": "AMBIGUOUS_IDENTITY", "is_bundle": False, "source_skus": source_skus, "candidates": sorted(identity_only)}
    if len(non_stock_only) == 1:
        key, r = next(iter(non_stock_only.items()))
        return {
            "status": "MAPPED_NON_STOCK_IDENTITY",
            "is_bundle": False,
            "inventory_key": key,
            "mapping_method": r.get("mapping_method"),
            "matched_identifier": r.get("identifier"),
            "canonical_ean": None,
            "product_id": None,
            "canonical_sku": row.get("canonical_sku") or r.get("identifier"),
            "product_name": row.get("product_name"),
            "current_stock_qty": None,
            "stock_hn": None,
            "stock_hcm": None,
            "stock_hcm_nhan_tem": None,
            "stock_hcm_total": None,
            "lot_count": None,
            "earliest_expiry_date": None,
            "source_skus": source_skus,
            "non_stock_classification": r.get("non_stock_classification"),
        }
    if len(non_stock_only) > 1:
        return {"status": "AMBIGUOUS_NON_STOCK_IDENTITY", "is_bundle": False, "source_skus": source_skus, "candidates": sorted(non_stock_only)}
    return {"status": "UNMAPPED", "is_bundle": False, "source_skus": source_skus, "candidates": []}


def build_inventory_push_v476(
    package: Mapping[str, Any],
    alias_master: Mapping[str, Any],
    bundle_map: Mapping[str, List[Dict[str, Any]]],
    gift_master: Mapping[str, Dict[str, str]],
    v474,
) -> Tuple[Dict[str, List[Dict[str, Any]]], List[Dict[str, Any]], Dict[str, Any], List[Dict[str, Any]]]:
    catalog, alias_index, pid_index = v474.build_inventory_catalog(package)
    acc: Dict[Tuple[str, str], Dict[str, Any]] = {}
    unresolved: List[Dict[str, Any]] = []
    audit = {
        "source_sold_qty_by_channel": {ch: 0.0 for ch in CHANNELS},
        "source_push_qty_by_channel": {ch: 0.0 for ch in CHANNELS},
        "resolved_sold_qty_by_channel": {ch: 0.0 for ch in CHANNELS},
        "resolved_push_qty_by_channel": {ch: 0.0 for ch in CHANNELS},
        "resolved_rows_by_channel": {ch: 0 for ch in CHANNELS},
        "unresolved_rows_by_channel": {ch: 0 for ch in CHANNELS},
    }

    def _inv_for_key(key: str, fallback: Mapping[str, Any]) -> Dict[str, Any]:
        if key in catalog:
            return catalog[key]
        return {
            "product_id": fallback.get("product_id"),
            "canonical_sku": fallback.get("canonical_sku") or fallback.get("canonical_ean") or key,
            "primary_ean": fallback.get("canonical_ean"),
            "product_name": fallback.get("product_name"),
            "current_stock_qty": None,
            "stock_hn": None, "stock_hcm": None, "stock_hcm_nhan_tem": None, "stock_hcm_total": None,
            "lot_count": None, "earliest_expiry_date": None,
        }

    for src in package.get("sku_inventory_summary") or []:
        ch = _clean(src.get("channel")).upper()
        if ch not in CHANNELS:
            continue
        sold_day = v474._f(src.get("sold_qty_day")); gift_day = v474._f(src.get("gift_qty_day")); push_day = v474._f(src.get("total_push_qty_day"), sold_day + gift_day)
        sold_mtd = v474._f(src.get("sold_qty_mtd")); gift_mtd = v474._f(src.get("gift_qty_mtd")); push_mtd = v474._f(src.get("total_push_qty_mtd"), sold_mtd + gift_mtd)
        audit["source_sold_qty_by_channel"][ch] += sold_mtd
        audit["source_push_qty_by_channel"][ch] += push_mtd
        resolution = resolve_sales_row_v476(src, alias_master, bundle_map, catalog, alias_index, pid_index, gift_master, v474)
        status = resolution.get("status")
        if status in {"MAPPED_SINGLE", "MAPPED_IDENTITY_NO_STOCK", "MAPPED_NON_STOCK_IDENTITY"}:
            if status == "MAPPED_SINGLE":
                key = str(resolution.get("inventory_key"))
            elif status == "MAPPED_IDENTITY_NO_STOCK":
                key = "EAN:" + str(resolution.get("canonical_ean"))
            else:
                key = str(resolution.get("inventory_key"))
            inv = _inv_for_key(key, resolution)
            row = acc.setdefault((ch, key), v474._push_row_base(ch, inv, key))
            row["source_identifiers"].update(str(x) for x in (src.get("source_skus") or []) if _clean(x))
            row["sold_qty_day"] += sold_day; row["gift_qty_day"] += gift_day; row["total_push_qty_day"] += push_day
            row["sold_qty_mtd"] += sold_mtd; row["gift_qty_mtd"] += gift_mtd; row["total_push_qty_mtd"] += push_mtd
            row["normal_source_rows"] += 1
            audit["resolved_sold_qty_by_channel"][ch] += sold_mtd
            audit["resolved_push_qty_by_channel"][ch] += push_mtd
            audit["resolved_rows_by_channel"][ch] += 1
        elif status == "MAPPED_BUNDLE_COMPONENTS":
            audit["resolved_sold_qty_by_channel"][ch] += sold_mtd
            audit["resolved_push_qty_by_channel"][ch] += push_mtd
            audit["resolved_rows_by_channel"][ch] += 1
            for comp in resolution.get("components") or []:
                key = str(comp.get("inventory_key")) if comp.get("inventory_key") else ("EAN:" + str(comp.get("canonical_ean")))
                inv = _inv_for_key(key, comp)
                mult = v474._f(comp.get("qty_per_bundle"), 1.0)
                row = acc.setdefault((ch, key), v474._push_row_base(ch, inv, key))
                row["source_identifiers"].add(str(resolution.get("source_sku") or ""))
                role = str(comp.get("component_role") or "UNSPECIFIED").upper()
                if role == "SOLD":
                    row["sold_qty_day"] += push_day * mult; row["sold_qty_mtd"] += push_mtd * mult
                elif role in ({"GIFT"} | NON_STOCK_ROLES):
                    row["gift_qty_day"] += push_day * mult; row["gift_qty_mtd"] += push_mtd * mult
                else:
                    row["bundle_unallocated_push_qty_day"] += push_day * mult
                    row["bundle_unallocated_push_qty_mtd"] += push_mtd * mult
                row["total_push_qty_day"] += push_day * mult
                row["total_push_qty_mtd"] += push_mtd * mult
                row["bundle_component_source_rows"] += 1
        else:
            audit["unresolved_rows_by_channel"][ch] += 1
            unresolved.append({
                "channel": ch,
                "sku": src.get("canonical_sku") or ((src.get("source_skus") or [None])[0]),
                "source_skus": copy.deepcopy(src.get("source_skus") or []),
                "product_name": src.get("product_name"),
                "sold_qty_mtd": sold_mtd,
                "gift_qty_mtd": gift_mtd,
                "total_push_qty_mtd": push_mtd,
                "mapping_status": status,
                "mapping_detail": resolution,
                "blocked_reason": "BLOCKED_BY_MISSING_PRODUCT_IDENTITY" if status in {"UNMAPPED", "UNMAPPED_BUNDLE_COMPONENTS", "AMBIGUOUS", "AMBIGUOUS_IDENTITY", "AMBIGUOUS_NON_STOCK_IDENTITY"} else None,
            })
    by_channel: Dict[str, List[Dict[str, Any]]] = {ch: [] for ch in CHANNELS}
    flat: List[Dict[str, Any]] = []
    for (ch, _key), row in acc.items():
        row["source_identifiers"] = sorted(x for x in row["source_identifiers"] if x)
        row["push_mtd_to_current_stock_pct"] = v474._pct(row["total_push_qty_mtd"], row.get("current_stock_qty"))
        row["current_stock_to_push_mtd"] = v474._pct(row.get("current_stock_qty"), row["total_push_qty_mtd"])
        row["ratio_note"] = "Đẩy MTD/Tồn hiện tại chỉ là tỷ lệ so sánh với snapshot hiện tại; không phải sell-through/tồn đầu kỳ."
        by_channel[ch].append(row); flat.append(row)
    for ch in CHANNELS:
        by_channel[ch].sort(key=lambda r: (-v474._f(r.get("total_push_qty_mtd")), str(r.get("canonical_sku") or "")))
        audit["sold_mapping_coverage_by_channel"] = audit.get("sold_mapping_coverage_by_channel", {})
        audit["push_mapping_coverage_by_channel"] = audit.get("push_mapping_coverage_by_channel", {})
        audit["sold_mapping_coverage_by_channel"][ch] = v474._pct(audit["resolved_sold_qty_by_channel"][ch], audit["source_sold_qty_by_channel"][ch])
        audit["push_mapping_coverage_by_channel"][ch] = v474._pct(audit["resolved_push_qty_by_channel"][ch], audit["source_push_qty_by_channel"][ch])
    audit["unresolved_example_count"] = len(unresolved)

    company: Dict[str, Dict[str, Any]] = {}
    for row in flat:
        key = str(row["inventory_key"])
        c = company.setdefault(key, {
            "inventory_key": key, "product_id": row.get("product_id"), "canonical_sku": row.get("canonical_sku"),
            "primary_ean": row.get("primary_ean"), "product_name": row.get("product_name"),
            "sold_qty_mtd": 0.0, "gift_qty_mtd": 0.0, "bundle_unallocated_push_qty_mtd": 0.0, "total_push_qty_mtd": 0.0,
            "current_stock_qty": row.get("current_stock_qty"), "stock_hn": row.get("stock_hn"), "stock_hcm": row.get("stock_hcm"),
        })
        c["sold_qty_mtd"] += row.get("sold_qty_mtd", 0.0)
        c["gift_qty_mtd"] += row.get("gift_qty_mtd", 0.0)
        c["bundle_unallocated_push_qty_mtd"] += row.get("bundle_unallocated_push_qty_mtd", 0.0)
        c["total_push_qty_mtd"] += row.get("total_push_qty_mtd", 0.0)
    company_push = sorted(company.values(), key=lambda r: -v474._f(r.get("total_push_qty_mtd")))
    return by_channel, company_push, audit, unresolved


def build_top20_v476(
    package: Mapping[str, Any],
    alias_master: Mapping[str, Any],
    bundle_map: Mapping[str, List[Dict[str, Any]]],
    gift_master: Mapping[str, Dict[str, str]],
    v474,
) -> Tuple[Dict[str, List[Dict[str, Any]]], Dict[str, Any]]:
    catalog, alias_index, pid_index = v474.build_inventory_catalog(package)
    grouped: Dict[str, List[Mapping[str, Any]]] = defaultdict(list)
    for row in package.get("sku_inventory_summary") or []:
        ch = _clean(row.get("channel")).upper()
        if ch in CHANNELS and v474._f(row.get("sold_qty_mtd")) > 0:
            grouped[ch].append(row)
    out: Dict[str, List[Dict[str, Any]]] = {ch: [] for ch in CHANNELS}
    audit = {"resolved_rows_by_channel": {}, "row_count_by_channel": {}, "mapping_coverage_by_channel": {}}
    inv_snapshot = (package.get("inventory") or {}).get("snapshot_date")
    for ch in CHANNELS:
        rows = sorted(grouped[ch], key=lambda r: (-v474._f(r.get("sold_qty_mtd")), -v474._f(r.get("total_push_qty_mtd")), str(r.get("canonical_sku") or r.get("source_skus") or "")))[:TOP_N]
        resolved = 0
        total_sold = sum(v474._f(r.get("sold_qty_mtd")) for r in grouped[ch])
        for rank, src in enumerate(rows, 1):
            res = resolve_sales_row_v476(src, alias_master, bundle_map, catalog, alias_index, pid_index, gift_master, v474)
            row = {
                "channel": ch,
                "rank_by_sold_qty": rank,
                "rank_metric": "sold_qty_mtd_excluding_gifts",
                "sku": src.get("canonical_sku") or ((src.get("source_skus") or [None])[0]),
                "source_skus": copy.deepcopy(src.get("source_skus") or []),
                "product_name": src.get("product_name"),
                "sold_qty_day": v474._f(src.get("sold_qty_day")),
                "sold_qty_mtd": v474._f(src.get("sold_qty_mtd")),
                "gift_qty_day": v474._f(src.get("gift_qty_day")),
                "gift_qty_mtd": v474._f(src.get("gift_qty_mtd")),
                "total_push_qty_day": v474._f(src.get("total_push_qty_day")),
                "total_push_qty_mtd": v474._f(src.get("total_push_qty_mtd")),
                "channel_sold_qty_share_pct": v474._pct(src.get("sold_qty_mtd"), total_sold),
                "inventory_snapshot_date": inv_snapshot,
                "mapping_resolution_status": res.get("status"),
                "mapping_method": res.get("mapping_method"),
                "bundle_components": copy.deepcopy(res.get("components") or []),
                "inventory_key": res.get("inventory_key"),
                "product_id": res.get("product_id"),
                "canonical_sku": res.get("canonical_sku"),
                "primary_ean": res.get("canonical_ean"),
                "current_stock_qty": res.get("current_stock_qty"),
                "stock_hn": res.get("stock_hn"),
                "stock_hcm": res.get("stock_hcm"),
                "stock_hcm_nhan_tem": res.get("stock_hcm_nhan_tem"),
                "stock_hcm_total": res.get("stock_hcm_total"),
                "inventory_lot_count": res.get("lot_count"),
                "earliest_expiry_date": res.get("earliest_expiry_date"),
                "sold_qty_mtd_to_current_stock_pct": v474._pct(src.get("sold_qty_mtd"), res.get("current_stock_qty")) if res.get("status") == "MAPPED_SINGLE" else None,
                "current_stock_qty_to_sold_qty_mtd": v474._pct(res.get("current_stock_qty"), src.get("sold_qty_mtd")) if res.get("status") == "MAPPED_SINGLE" else None,
                "ratio_note": "Single-SKU ratios use current snapshot only. Bundle rows expose component stocks and do not invent one combined stock figure.",
                "blocked_reason": "BLOCKED_BY_MISSING_PRODUCT_IDENTITY" if res.get("status") not in RESOLVED_ROW_STATUSES else None,
            }
            if res.get("status") in RESOLVED_ROW_STATUSES:
                resolved += 1
            out[ch].append(row)
        audit["resolved_rows_by_channel"][ch] = resolved
        audit["row_count_by_channel"][ch] = len(rows)
        audit["mapping_coverage_by_channel"][ch] = v474._pct(resolved, len(rows))
    return out, audit


def build_gift_sku_view_v476(
    package: Mapping[str, Any],
    alias_master: Mapping[str, Any],
    bundle_map: Mapping[str, List[Dict[str, Any]]],
    gift_master: Mapping[str, Dict[str, str]],
    v474,
) -> Dict[str, List[Dict[str, Any]]]:
    catalog, alias_index, pid_index = v474.build_inventory_catalog(package)
    out: Dict[str, List[Dict[str, Any]]] = {ch: [] for ch in CHANNELS}
    for src in package.get("sku_inventory_summary") or []:
        ch = _clean(src.get("channel")).upper()
        if ch not in CHANNELS or v474._f(src.get("gift_qty_mtd")) <= 0:
            continue
        res = resolve_sales_row_v476(src, alias_master, bundle_map, catalog, alias_index, pid_index, gift_master, v474)
        out[ch].append({
            "channel": ch,
            "sku": src.get("canonical_sku") or ((src.get("source_skus") or [None])[0]),
            "source_skus": copy.deepcopy(src.get("source_skus") or []),
            "product_name": src.get("product_name"),
            "gift_qty_day": v474._f(src.get("gift_qty_day")),
            "gift_qty_mtd": v474._f(src.get("gift_qty_mtd")),
            "gift_cogs_mtd": v474._f(src.get("gift_cogs_mtd")),
            "mapping_resolution_status": res.get("status"),
            "primary_ean": res.get("canonical_ean"),
            "product_id": res.get("product_id"),
            "current_stock_qty": res.get("current_stock_qty"),
            "stock_hn": res.get("stock_hn"),
            "stock_hcm": res.get("stock_hcm"),
            "bundle_components": copy.deepcopy(res.get("components") or []),
        })
    for ch in CHANNELS:
        out[ch].sort(key=lambda r: (-v474._f(r.get("gift_qty_mtd")), -v474._f(r.get("gift_cogs_mtd")), str(r.get("sku") or "")))
    return out


def postprocess_v476(
    package: MutableMapping[str, Any],
    alias_file: Path,
    bundle_file: Path,
    gift_master_file: Path,
    v474,
    require_top20_mapping: bool = True,
) -> None:
    alias_master = load_alias_master_v476(alias_file)
    bundle_map = load_bundle_map_v476(bundle_file)
    gift_master = load_non_revenue_gift_master(gift_master_file)

    push_by_channel, company_push, mapping_audit, unresolved = build_inventory_push_v476(package, alias_master, bundle_map, gift_master, v474)
    top20, top20_audit = build_top20_v476(package, alias_master, bundle_map, gift_master, v474)
    gift_view = build_gift_sku_view_v476(package, alias_master, bundle_map, gift_master, v474)
    gift_audit = v474._shopee_gift_audit(package)

    # Overwrite the same v4.7.4-named keys in place with corrected values.
    # This is the same "later version refines an earlier computed block"
    # pattern already used across v4.7/v4.7.1/v4.7.2/v4.7.3/v4.7.4; nothing
    # downstream (excel_render_contract, API) needs a new key name.
    package["sku_alias_master_v4_7_4"] = {
        "available": True,
        "source_file": str(alias_file),
        "approved_mapping_count": alias_master["approved_count"],
        "mapping_rule": "Exact approved short SKU -> exactly one EAN; one EAN MAY have several approved short SKUs; exact EAN accepted directly; no truncation/fuzzy matching.",
        "fixed_in": "v4.7.6",
    }
    package["inventory_push_by_channel"] = push_by_channel
    package["company_inventory_push_by_product"] = company_push
    package["inventory_push_mapping_audit_v4_7_4"] = mapping_audit
    package["unmapped_sales_skus_v4_7_4"] = unresolved
    package["top_20_sku_by_channel_v4_7_4"] = top20
    package["top20_mapping_audit_v4_7_4"] = top20_audit
    package["gift_sku_mtd_by_channel"] = gift_view
    package["shopee_gift_classification_audit_v4_7_4"] = gift_audit

    meta = package.setdefault("metadata", {})
    meta["package_version"] = PACKAGE_VERSION
    meta["package_version_int"] = PACKAGE_VERSION_INT
    meta["upgrade_scope_v4_7_6"] = (
        "Fixed alias loader many-to-one EAN bug; added approved non-revenue "
        "gift/packaging identity master; added approved TikTok bundle "
        "component definitions with PACKAGING/NON_STOCK_GIFT roles."
    )
    meta["alias_master_approved_count"] = alias_master["approved_count"]
    meta["non_revenue_gift_master_count"] = len(gift_master)

    dq = package.setdefault("data_quality", {})
    # Drop stale v4.7.4-prefixed mapping messages from the inherited legacy
    # pass (that pass is always called with require_top20_mapping=False, see
    # build_package_v476, so these are purely residual/legacy text, never the
    # real gate) before applying v4.7.6's own gate below.
    dq["errors"] = [e for e in (dq.get("errors") or []) if not str(e).startswith("v4.7.4 ")]
    dq["warnings"] = [w for w in (dq.get("warnings") or []) if not str(w).startswith("v4.7.4 ")]

    if alias_master["approved_count"] <= 0:
        v474._append_error(package, "v4.7.6 alias master has no approved mappings.")
    for ch in CHANNELS:
        cov = top20_audit["mapping_coverage_by_channel"].get(ch)
        if cov is not None and cov < 0.999999:
            text = f"v4.7.6 Top20 {ch} mapping coverage is {cov:.1%}; unresolved Top20 rows remain."
            if require_top20_mapping:
                v474._append_error(package, text)
            else:
                v474._append_warning(package, text)
    if unresolved:
        blocked = [u for u in unresolved if u.get("blocked_reason")]
        v474._append_warning(
            package,
            f"v4.7.6 still has {len(unresolved)} unresolved sales SKU summary rows outside/including Top20 "
            f"({len(blocked)} BLOCKED_BY_MISSING_PRODUCT_IDENTITY); see unmapped_sales_skus_v4_7_4.",
        )
    if gift_audit["gift_qty_mtd"] <= 0:
        v474._append_warning(package, "v4.7.6 Shopee gift_qty_mtd is zero; verify ETL gift classifier/source promotion evidence before interpreting gift performance.")

    dq["v4_7_6_scope"] = {
        "alias_master_approved_count": alias_master["approved_count"],
        "non_revenue_gift_master_count": len(gift_master),
        "top20_mapping_coverage_by_channel": copy.deepcopy(top20_audit["mapping_coverage_by_channel"]),
        "push_mapping_coverage_by_channel": copy.deepcopy(mapping_audit.get("push_mapping_coverage_by_channel") or {}),
        "unresolved_sales_sku_rows": len(unresolved),
        "unresolved_sales_sku_rows_blocked": sum(1 for u in unresolved if u.get("blocked_reason")),
        "shopee_gift_qty_mtd": gift_audit["gift_qty_mtd"],
        "shopee_gift_cogs_mtd": gift_audit["gift_cogs_mtd"],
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
    v475 = _load_v475()
    # v4.7.4/v4.7.5's own build functions return (base, package) where `base`
    # is propagated all the way down to the v4.5-level module (it carries
    # .clean/.json_default/.markdown_summary/.store_best_effort/.parse_date),
    # NOT the v4.7.4 module itself. The v4.7.4-specific helper functions
    # (build_inventory_catalog, parse_composite_sku, _push_row_base, _f,
    # _pct, _shopee_gift_audit, _append_warning/_error, _refresh_dq) used by
    # postprocess_v476 below live only on a direct v4.7.4 module reference,
    # loaded separately here.
    v474 = v475._load_v474()
    # Legacy internal pass always uses the untouched v4.7.4 config and never
    # gates on it (require_top20_mapping=False here) -- v4.7.6's own gate
    # below, computed from the NEW config, is what actually controls
    # data_quality.status/can_send.
    base45, package = v475.build_package_v475(
        report_date_str,
        compare_mode,
        explicit_compare_date,
        vat_rates,
        LEGACY_ALIAS_FILE if LEGACY_ALIAS_FILE.is_absolute() else _repo_root() / LEGACY_ALIAS_FILE,
        LEGACY_BUNDLE_FILE if LEGACY_BUNDLE_FILE.is_absolute() else _repo_root() / LEGACY_BUNDLE_FILE,
        include_growth_context=include_growth_context,
        require_targets=require_targets,
        require_inventory=require_inventory,
        require_top20_mapping=False,
    )
    postprocess_v476(package, alias_file, bundle_file, gift_master_file, v474, require_top20_mapping=require_top20_mapping)
    base45.PACKAGE_VERSION = PACKAGE_VERSION
    base45.PACKAGE_VERSION_INT = PACKAGE_VERSION_INT
    return base45, base45.clean(package)


def self_test() -> int:
    failures: List[str] = []

    # 1) Alias loader: one EAN, two approved short SKUs -> must NOT conflict.
    import tempfile
    with tempfile.TemporaryDirectory() as td:
        p = Path(td) / "alias.csv"
        p.write_text(
            "canonical_ean,short_sku,status,source_row,source_file\n"
            "3574661701172,ST01172,APPROVED,1,test\n"
            "3574661701172,1172,APPROVED,2,test\n",
            encoding="utf-8",
        )
        alias = load_alias_master_v476(p)
        if alias["approved_count"] != 2:
            failures.append("many-to-one EAN alias rows must both load as approved")
        if alias["short_to_ean"].get(_norm("1172")) != "3574661701172":
            failures.append("bare numeric alias must resolve to the shared EAN")

        p2 = Path(td) / "alias_conflict.csv"
        p2.write_text(
            "canonical_ean,short_sku,status,source_row,source_file\n"
            "1111111111111,X,APPROVED,1,test\n"
            "2222222222222,X,APPROVED,2,test\n",
            encoding="utf-8",
        )
        try:
            load_alias_master_v476(p2)
            failures.append("same short SKU mapping to two different EANs must still be rejected")
        except ValueError:
            pass

        gm = Path(td) / "gift.csv"
        gm.write_text(
            "source_sku,classification,status,note\nBONG TAM HQ,GIFT,APPROVED,test\n",
            encoding="utf-8",
        )
        gift_master = load_non_revenue_gift_master(gm)
        r = _scalar_resolution_v476("BONG TAM HQ", {"short_to_ean": {}}, {}, gift_master)
        if r.get("status") != "NON_STOCK_IDENTITY":
            failures.append("approved non-revenue SKU must resolve as NON_STOCK_IDENTITY, not fall through to inventory ambiguity")
        if r.get("canonical_ean") is not None:
            failures.append("non-revenue identity must never invent an EAN")

        bm = Path(td) / "bundle.csv"
        bm.write_text(
            "bundle_sku,component_sku,qty_per_bundle,component_role,approved,note\n"
            "A+B,A,1,SOLD,1,test\n"
            "A+B,B,1,PACKAGING,1,test\n",
            encoding="utf-8",
        )
        bundle_map = load_bundle_map_v476(bm)
        roles = {c["component_role"] for c in bundle_map[_norm("A+B")]}
        if roles != {"SOLD", "PACKAGING"}:
            failures.append("bundle loader must accept PACKAGING component_role")

    if failures:
        print("SELF-TEST FAILED", file=sys.stderr)
        for f in failures:
            print("-", f, file=sys.stderr)
        return 1
    print("SELF-TEST PASSED")
    print("Alias many-to-one fix: PASS")
    print("Alias real-conflict still rejected: PASS")
    print("Non-revenue gift/packaging identity: PASS")
    print("Bundle PACKAGING/NON_STOCK_GIFT role: PASS")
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
    ap.add_argument("--sku-map", default=str(DEFAULT_ALIAS_FILE))
    ap.add_argument("--bundle-map", default=str(DEFAULT_BUNDLE_FILE))
    ap.add_argument("--gift-master", default=str(DEFAULT_GIFT_MASTER_FILE))
    ap.add_argument("--out-dir", default="outbox/packages")
    ap.add_argument("--store-db", action="store_true")
    ap.add_argument("--self-test", action="store_true")
    args = ap.parse_args()
    if args.self_test:
        return self_test()
    if not args.date:
        ap.error("--date is required unless --self-test is used")

    v475 = _load_v475()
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

    alias_file = _resolve_config_path(args.sku_map, DEFAULT_ALIAS_FILE)
    bundle_file = _resolve_config_path(args.bundle_map, DEFAULT_BUNDLE_FILE)
    gift_master_file = _resolve_config_path(args.gift_master, DEFAULT_GIFT_MASTER_FILE)
    base, package = build_package(
        report_date, args.compare_mode, args.compare_date, vat_rates, alias_file, bundle_file, gift_master_file,
        include_growth_context=not args.without_growth_context,
        require_targets=not args.allow_missing_targets,
        require_inventory=not args.allow_missing_inventory,
        require_top20_mapping=not args.allow_unmapped_top20,
    )
    out_dir = Path(args.out_dir); out_dir.mkdir(parents=True, exist_ok=True)
    json_path = out_dir / f"ceo_daily_pnl_package_v4_7_6_{report_date}.json"
    md_path = out_dir / f"ceo_daily_pnl_package_v4_7_6_{report_date}.md"
    json_path.write_text(json.dumps(package, ensure_ascii=False, indent=2, default=base.json_default), encoding="utf-8")
    md = base.markdown_summary(package)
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
