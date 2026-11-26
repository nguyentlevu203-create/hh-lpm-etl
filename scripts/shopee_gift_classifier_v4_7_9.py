#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Shopee item gift classifier v4.7.9 (price evidence only, no name keywords).

Shared by ``scripts/shopee_etl.py`` (write path) and the CEO Daily P&L v4.7.9
builder (read path, re-classifies ``shopee.order_items.raw_payload``), so both
paths apply one rule.

Raw evidence (SHOPMALL order exports, Oct-2026 MTD audit, 4,569 rows):

- The ETL ``price`` field is the exact header "Giá gốc" (original list price).
- "Giá ưu đãi" is the effective unit selling price. On every row
  ``(Giá gốc - Giá ưu đãi) * Số lượng == Người bán trợ giá + Được Shopee trợ giá``
  (max gap 0 VND).
- Every row with "Giá ưu đãi" = 0 is "[QUÀ TẶNG KHÔNG BÁN] ..." and is 100%
  seller-subsidised (Được Shopee trợ giá = 0).
- Rows named "BOX QUÀ TẶNG ..." / "Hộp đựng quà tặng ..." have a positive
  "Giá ưu đãi" (25,000 - 1,039,000 VND) and are paid by the buyer. The legacy
  name-keyword rule classified them as gifts (v4.7.8 raw audit 10-11/10/2026).

Approved rule:

    FREE_GIFT  <=> effective selling price ("Giá ưu đãi") <= 0
                   (fallback when the effective price is absent: "Giá gốc" <= 0)
    SOLD       otherwise. Product-name keywords are never used.
"""
from __future__ import annotations

import functools
import json
import sys
import unicodedata
from pathlib import Path
from typing import Any, Dict, Mapping, Optional

CLASSIFIER_VERSION = "shopee_gift_classifier_v4_7_9"
EFFECTIVE_PRICE_HEADER = "Giá ưu đãi"
ORIGINAL_PRICE_HEADER = "Giá gốc"
SELLER_SUBSIDY_HEADER = "Người bán trợ giá"
PLATFORM_SUBSIDY_HEADER = "Được Shopee trợ giá"
QUANTITY_HEADER = "Số lượng"
PRODUCT_NAME_HEADER = "Tên sản phẩm"

RULE_EFFECTIVE_PRICE_ZERO = "FREE_GIFT_EFFECTIVE_PRICE_ZERO"
RULE_ORIGINAL_PRICE_ZERO = "FREE_GIFT_ORIGINAL_PRICE_ZERO"
RULE_POSITIVE_PRICE = "SOLD_POSITIVE_EFFECTIVE_PRICE"
RULE_EFFECTIVE_PRICE_MISSING = "SOLD_EFFECTIVE_PRICE_MISSING"
GIFT_RULES = (RULE_EFFECTIVE_PRICE_ZERO, RULE_ORIGINAL_PRICE_ZERO)


@functools.lru_cache(maxsize=1)
def _money_parser():
    # Same parser as the ETL write path, so read-path re-classification of
    # raw_payload strings matches what the ETL saw in the Excel cell.
    # (etl_common requires the normal ETL_DB_* environment at import.)
    root = str(Path(__file__).resolve().parents[1])
    if root not in sys.path:
        sys.path.append(root)
    from etl_common import parse_money_one

    return parse_money_one


def _parse_money(value: Any) -> float:
    return _money_parser()(value)


def header_key(value: Any) -> str:
    """Header identity: NFC + BOM/whitespace cleanup. Shopee exports mix NFC and
    NFD headers (e.g. "Giá ưu đãi", "Được Shopee trợ giá" arrive as NFD)."""
    text = str(value).replace("﻿", " ").replace("​", " ").replace("\n", " ")
    return " ".join(unicodedata.normalize("NFC", text).split())


def _is_blank(value: Any) -> bool:
    if value is None:
        return True
    if isinstance(value, float) and value != value:
        return True
    return str(value).strip().lower() in {"", "nan", "none", "null", "nat"}


def find_header(columns, required_name: str) -> Optional[Any]:
    target = header_key(required_name)
    for col in columns:
        if header_key(col) == target:
            return col
    return None


def classify_shopee_item(effective_price: Optional[float], original_price: Optional[float]) -> Dict[str, Any]:
    """Classify one Shopee item row. ``effective_price=None`` means the source
    carried no "Giá ưu đãi" value for the row."""
    if effective_price is not None:
        if effective_price <= 0:
            return {"is_gift": True, "rule": RULE_EFFECTIVE_PRICE_ZERO, "evidence_complete": True}
        return {"is_gift": False, "rule": RULE_POSITIVE_PRICE, "evidence_complete": True}
    if original_price is not None and original_price <= 0:
        return {"is_gift": True, "rule": RULE_ORIGINAL_PRICE_ZERO, "evidence_complete": True}
    return {"is_gift": False, "rule": RULE_EFFECTIVE_PRICE_MISSING, "evidence_complete": False}


def extract_raw_evidence(raw_payload: Any) -> Dict[str, Any]:
    """Read the classifier inputs back from shopee.order_items.raw_payload
    (the full Excel row stored by the ETL)."""
    if isinstance(raw_payload, str):
        try:
            raw_payload = json.loads(raw_payload)
        except Exception:
            raw_payload = None
    row = raw_payload if isinstance(raw_payload, Mapping) else {}
    by_key = {header_key(k): v for k, v in row.items()}

    def money(header: str) -> Optional[float]:
        value = by_key.get(header_key(header))
        return None if _is_blank(value) else _parse_money(value)

    return {
        "effective_price": money(EFFECTIVE_PRICE_HEADER),
        "original_price": money(ORIGINAL_PRICE_HEADER),
        "seller_subsidy": money(SELLER_SUBSIDY_HEADER),
        "platform_subsidy": money(PLATFORM_SUBSIDY_HEADER),
        "raw_quantity": money(QUANTITY_HEADER),
        "raw_product_name": by_key.get(header_key(PRODUCT_NAME_HEADER)),
    }


def classify_raw_payload(raw_payload: Any) -> Dict[str, Any]:
    ev = extract_raw_evidence(raw_payload)
    decision = classify_shopee_item(ev["effective_price"], ev["original_price"])
    decision.update(ev)
    return decision


def legacy_is_gift_v4_7_8(product_name: Any, price: Any) -> bool:
    """Exact copy of the pre-v4.7.9 ETL rule, kept only for confusion-matrix
    audits. Never use it to classify."""
    name = str(product_name or "").strip().lower()
    price_num = _parse_money(price)
    keywords = (
        "quà tặng", "qua tang", "gift",
        "bông tắm", "bong tam",
        "túi", "tui",
        "lược", "luoc",
        "kệ", "ke trung bay",
        "găng tay", "gang tay",
    )
    return price_num <= 0 or any(k in name for k in keywords)


def self_test() -> int:
    failures = []
    paid_set = {"Tên sản phẩm": 'BOX QUÀ TẶNG "NÀNG THANH LỊCH "', "Giá gốc": "605000.00",
                unicodedata.normalize("NFD", "Giá ưu đãi"): "385000.00", "Người bán trợ giá": "220000.00", "Số lượng": "1"}
    d = classify_raw_payload(paid_set)
    if d["is_gift"] or d["rule"] != RULE_POSITIVE_PRICE or d["effective_price"] != 385000.0:
        failures.append(f"paid gift-set must be SOLD via NFD header: {d}")
    if not legacy_is_gift_v4_7_8(paid_set["Tên sản phẩm"], paid_set["Giá gốc"]):
        failures.append("legacy rule must reproduce the keyword misclassification")
    free = {"Tên sản phẩm": "[QUÀ TẶNG KHÔNG BÁN] Bông Tạo Bọt", "Giá gốc": "49000.00", "Giá ưu đãi": "0.00",
            "Người bán trợ giá": "49000.00", "Được Shopee trợ giá": "0.00", "Số lượng": "1"}
    d = classify_raw_payload(json.dumps(free, ensure_ascii=False))
    if not d["is_gift"] or d["rule"] != RULE_EFFECTIVE_PRICE_ZERO or d["seller_subsidy"] != 49000.0:
        failures.append(f"price-zero gift must be FREE_GIFT from JSON text: {d}")
    d = classify_raw_payload({"Tên sản phẩm": "Quà tặng túi", "Giá gốc": "0"})
    if not d["is_gift"] or d["rule"] != RULE_ORIGINAL_PRICE_ZERO:
        failures.append(f"missing effective price + zero original price must be FREE_GIFT: {d}")
    d = classify_raw_payload({"Tên sản phẩm": "Quà tặng túi", "Giá gốc": "40000"})
    if d["is_gift"] or d["evidence_complete"]:
        failures.append(f"missing effective price must never fall back to name keywords: {d}")
    if find_header([unicodedata.normalize("NFD", "Giá ưu đãi") + " "], "Giá ưu đãi") is None:
        failures.append("NFD header must be found")
    if failures:
        print("SELF-TEST FAILED", file=sys.stderr)
        for f in failures:
            print("-", f, file=sys.stderr)
        return 1
    print("SELF-TEST PASSED")
    return 0


if __name__ == "__main__":
    raise SystemExit(self_test())
