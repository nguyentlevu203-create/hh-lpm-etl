# CEO Daily P&L v4.7.9 — Shopee gift classification / revenue bridge hotfix

Layered on v4.7.8 (Top20 inventory parity) → v4.7.7 → … → v4.5. **Candidate** until the DB-snapshot regression
in §7 passes.
Unchanged: Net Sales, total COGS, GM1, CM1, CM2, Profit, orders, cancellations, every cost line, every non-Shopee
channel, status/cancellation semantics, Nhanh reconciliation, targets, inventory, NV001 split. No EBITDA. No DB
write. v4.7.8 and earlier builder/validator files are not modified.
**Sole exception (§9):** TikTok item rows stored with `unit_cogs = 0` whose base product has a deterministic
authoritative cost are re-costed; TikTok COGS and the GM1/CM1/CM2/Profit built on it move by exactly the
resolver audit delta. Net Sales and every other channel stay unchanged.

Files:
- `scripts/shopee_gift_classifier_v4_7_9.py` — the one gift rule, shared by the ETL and the builder
- `scripts/shopee_etl.py` (`v4.51_price_evidence_gift_classifier_v4_7_9`) — `is_shopee_gift_row()` uses the rule
- `scripts/build_ceo_daily_pnl_package_v4_7_9.py` (`PACKAGE_VERSION = "v4.7.9"`, `PACKAGE_VERSION_INT = 479`)
- `scripts/validate_ceo_daily_pnl_package_v4_7_9.py` — runs the full v4.7.8 validator + Gates 1–5
- `config/ceo_pnl_open_conflicts_v4_7_9.csv` — open decisions carried as WARNINGs, numbers untouched
- `tools/audit_shopee_gift_classifier_v4_7_9.py` — offline raw-export replay / confusion matrix (no DB)
- `run_daily_pnl_v4_7_9.ps1` — build → optional Top20 render → validate; never sends email
- `scripts/render_ceo_daily_top20_v4_7_8.py` — accepts v4.7.9 packages (Top20 contract unchanged)

## 1. Root cause (raw audit 10–11/10/2026)

`shopee_etl.py::is_shopee_gift_row()` flagged a row as gift when `"Giá gốc" <= 0` **or** the product name
contained `quà tặng / gift / bông tắm / túi / lược / kệ / găng tay`. Paid gift sets (`BOX QUÀ TẶNG "NÀNG THANH
LỊCH"`, `"NÀNG THƠM"`, …, `Hộp đựng quà tặng`) were booked as gifts:

- COGS landed in `gift_cogs` (10/10: 10,612,075.83; 11/10: 6,255,986.51);
- Gross excluded their list value while `seller_revenue` (Net) still contained it, and their seller subsidy stayed
  in `seller_discount` ⇒ `other_sales_adjustment` = −71,055,000 (10/10), −38,683,000 (11/10), −524,626,000 MTD.

## 2. Raw field proof (SHOPMALL exports, 4,569 Oct-MTD rows)

| Field | Meaning (proved) |
|---|---|
| ETL `price` | exact header `Giá gốc` = original list price |
| `Giá ưu đãi` | effective unit selling price: `(Giá gốc − Giá ưu đãi) × Số lượng = Người bán trợ giá + Được Shopee trợ giá` on every row (max gap 0 VND) |
| rows with `Giá ưu đãi = 0` | 970 rows, all `[QUÀ TẶNG KHÔNG BÁN] Bông tắm`, 100% seller-subsidised, `Được Shopee trợ giá = 0` |
| `BOX QUÀ TẶNG …` / `Hộp đựng quà tặng` | `Giá ưu đãi` 25,000 – 1,039,000, paid by the buyer |

`Giá ưu đãi` and `Được Shopee trợ giá` arrive as **NFD** headers; matching is NFC-normalised.

## 3. Approved rule

```
FREE_GIFT  <=> "Giá ưu đãi" <= 0          (rule FREE_GIFT_EFFECTIVE_PRICE_ZERO)
               fallback only when the cell is blank: "Giá gốc" <= 0   (FREE_GIFT_ORIGINAL_PRICE_ZERO)
SOLD       otherwise                       (SOLD_POSITIVE_EFFECTIVE_PRICE / SOLD_EFFECTIVE_PRICE_MISSING)
```

Product-name keywords are never used to classify. The ETL fails closed if the `Giá ưu đãi` header is missing.
Review flag only: SOLD rows whose name contains `không bán` (listing says not-for-sale but the buyer paid) are
reported as WARNING `PRODUCT_NAME_CONFLICT_WITH_TRANSACTION_ECONOMICS` (Oct MTD: 6 rows, 2 of them in cancelled orders; e.g. order `261005T1W50YD3` bought the
sponge alone at 49,000 with no seller subsidy, and that 49,000 is already inside Net).

## 4. Builder (read path)

The builder re-classifies every `shopee.order_items` row from `raw_payload` (the full Excel row the ETL stores).
Stored `is_gift` is audit-only, so the package is correct before **and** after the v4.51 ETL re-loads the rolling
window, including the previous same-period MTD.

A build-scoped hook on `SourceFileLoader.exec_module` patches every freshly loaded
`build_ceo_daily_pnl_package_v4_5.py` (`fetch_shopee_detail`) and `build_ceo_daily_pnl_package_v4_7.py`
(the Shopee query of `_fetch_sku_daily_fact`), so current MTD, previous MTD and growth harmonisation share one
classification. Order-level fields (counts, fees, voucher, affiliate, packaging, return fee) come from the
unchanged v4.5 query; only these Shopee fields are re-derived:

| Field | v4.7.9 source |
|---|---|
| `gross_all_orders` / non-cancelled / cancelled | Σ `Giá gốc × qty` of SOLD rows (all statuses / split by exact `Đã hủy`) |
| `cancelled_orders_with_gross` | cancelled orders with SOLD gross ≠ 0 |
| `seller_discount` | Σ `Người bán trợ giá` of SOLD rows, non-cancelled orders |
| `sold_cogs` / `gift_cogs` | `quantity × unit_cogs` split by the v4.7.9 rule (same scope as v4.5) |
| SKU fact Shopee `sold_qty/gift_qty/sold_cogs/gift_cogs` | same rule, same grouping/order (DB collation) as v4.7 |

Unchanged: `seller_voucher` (order-level `Mã giảm giá của Shop`), Net (`seller_revenue`), `cogs_total`.
`other_sales_adjustment = Gross − Net − cancelled − discount − voucher` stays a derived residual; it is never
forced. For a free gift it equals `Giá gốc × qty − Người bán trợ giá` = `Được Shopee trợ giá + Giá ưu đãi × qty` = 0
on current data.

`shopee_gift_classification_audit_v4_7_9.days.<date>`: v4.7.8 vs v4.7.9 gross / discount / sold / gift COGS,
confusion counts (`rows_true_to_false`, `rows_false_to_true`, COGS), changed SKUs, rule counts, and raw
reconciliation gaps against the stored ETL fields (each must be ≤ 1 VND): `stored_flag_gross_replay_gap`,
`stored_flag_cogs_split_gap`, `seller_subsidy_rowsum_gap`, `total_cogs_gap`.

## 5. Gates (builder DQ errors and independent validator checks)

1. No Shopee gift row has a positive effective price (no keyword-only gift).
2. Every gift row has an approved price-evidence rule; no row lacks `Giá ưu đãi` evidence; gift COGS = Σ approved-rule COGS.
3. Shopee `sold_cogs + gift_cogs = cogs_total` on every daily row (current/previous MTD, reporting blocks), ≤ 1 VND.
4. `Gross − cancelled − discount − voucher − other_sales_adjustment = Net` on every daily row of every channel, ≤ 1 VND.
5. `revenue_bridge_residual_v4_7_9`: `|other_sales_adjustment| / Net` per channel/day is always exposed. No business
   threshold is approved, so none is applied by default; `--residual-warn-ratio` turns breaches into WARNINGs.

Plus: Shopee SKU-fact sold/gift COGS = daily sold/gift COGS; both source hooks ran; open-conflict register present.

## 6. Out of scope — carried as open items (numbers unchanged)

| ID | Status | Owner |
|---|---|---|
| `MT_TRADE_SETTLEMENT_861564133` (MT 10/10, 65 × 3574661701431, trade settlement in goods; COGS vs CM2; ledger 26,212.09 vs dim 40,134.75) | `CONFLICT` | CFO/accounting |
| `NHANH_FAILED_ORDER_864354981` (Thất bại, ST54463 × 21 gift) | `OWNER_DECISION_REQUIRED` | Business owner |
| `GTMT_VAT_BASIS` (Gross pre-VAT vs Net incl. VAT) | `KNOWN_LIMITATION` | CFO/accounting |
| TikTok SKUs pushed with 0 COGS that the §9 resolver cannot cost (no approved identity / no positive cost) | `MISSING_AUTHORITATIVE_COST` WARNING | — (no cost invented) |

## 7. Acceptance and regression

Offline raw replay (`tools/audit_shopee_gift_classifier_v4_7_9.py`, last-writer-wins over archived exports)
reproduces the v4.7.8 package Shopee daily rows with gap 0.00 on Gross, cancelled gross, discount, voucher,
adjustment, Net, orders, cancellations, sold/gift/total COGS for all 19 days of Oct MTD. Under the v4.7.9 rule:

| | 10/10 before → after | 11/10 before → after |
|---|---|---|
| Gross | 263,582,000 → 344,582,000 | 92,427,000 → 135,072,000 |
| Cancelled gross | 35,928,000 → 61,014,000 | 16,413,000 → 26,010,000 |
| Seller discount | 112,228,000 → 97,087,000 | 43,357,000 → 37,722,000 |
| other_sales_adjustment | −71,055,000 → 0 | −38,683,000 → 0 |
| Net | 182,274,200 (unchanged) | 70,880,000 (unchanged) |
| Sold / gift COGS | 36,423,924.18 / 12,775,075.83 → 47,036,000.01 / 2,163,000.00 | 11,937,839.47 / 7,060,986.51 → 18,193,825.98 / 805,000.00 |
| Total COGS | 49,199,000.01 (Δ 0) | 18,998,825.98 (Δ 0) |

Previous same-period MTD (01–19/09, replayed in 3 sequential chunks) also reproduces v4.7.8 with gap 0.00 on
every revenue/order field. Confusion matrix (raw replay, both periods):

| Period | Rows | Gift rows old → new | Gift→Sold | Sold→Gift | Gift lost | other_sales_adjustment old → new |
|---|---|---|---|---|---|---|
| 01–19/09 | 3,112 | 193 → 201 | 9 | 17 | 0 | −8,314,000 → 0 |
| 01–19/10 | 4,569 | 1,660 → 970 | 690 | 0 | 0 | −524,626,000 → 0 |

Sold→Gift (09/2026): 17 rows of DG37467 on 15/09 at `Giá gốc` 350,000 / `Giá ưu đãi` 0, 100% seller-subsidised,
inside multi-item paid orders (gift-with-purchase). The legacy rule missed them (positive list price, no keyword);
v4.7.9 books them as gifts. No row with `Giá ưu đãi = 0` is ever SOLD, and none of the 7,681 replayed rows
(last-writer state of both periods) has a blank `Giá ưu đãi`, so the `Giá gốc` fallback is not exercised on that
data. An archive-wide blank scan over all 44 exports (every historical row, not only last-writer rows) is still open.

Release gate (requires DB credentials; same DB snapshot for both builds):

```
run_daily_pnl_v4_7_8.ps1 -ReportDate <d>
run_daily_pnl_v4_7_9.ps1 -ReportDate <d> `
    -RegressionAgainst outbox\packages\ceo_daily_pnl_package_v4_7_8_<d>.json `
    -RegressionReport  outbox\packages\regression_v4_7_9_vs_v4_7_8_<d>.json `
    -RawReplaySummary  <replay summary json for the current and previous MTD>
```

The regression fails on any protected leaf (`net_sales, cogs_total, gm1, cm1, cm2, profit, orders,
cancelled_orders, costs, …`) changing anywhere in the package by > 1 VND, and on any GT/MT/NHANH/TIKTOK daily
field changing at all. Allowed to change: Shopee gross / cancelled gross / seller discount / adjustment /
deduction subtotals, sold/gift COGS and quantities, and their downstream SKU/Top20/growth displays; TikTok
COGS-derived leaves only by the exact §9 resolver delta.

## 8. ETL write-path effect (after the next Shopee ETL run, not executed here)

`shopee.order_items.is_gift`, `shopee.orders.gross_sales` and `shopee.order_financials_extra.gross_sales` follow
the new rule for orders in the re-loaded rolling window; `seller_revenue`, `est_payout`, fees, `seller_discount`,
`platform_voucher`, `unit_cogs` are unchanged. Consumers of the stored Shopee gross (control_tower scorecard view
and the staff scorecard email) will show the corrected, higher Shopee Gross from then on.

## 9. TikTok zero-COGS resolver (`tiktok_cogs_resolution_v4_7_9`)

Root cause (audit 2026-10-27, read-only): `scripts/tiktok_etl.py::combo_unit_cogs` splits combos only on `+` and
looks codes up exactly in `dim.product_costs`. It has no `A x N` multiplier syntax and does not use the approved
alias master, so these rows were stored with `unit_cogs = 0` although the base product is costed:

| Raw TikTok SKU | Cause | Base / identity | Authoritative cost (`dim.product_costs`, `Giá nhập 25.06.2026.xlsx`) |
|---|---|---|---|
| `ST01172 x 2`, `ST01318 x 2`, `ST01356 x 2` | composite multiplier not parsed (code defect) | `ST01172` / `ST01318` / `ST01356` × 2 | 40,134.75 each → combo 80,269.50 |
| `1172`, `4371` | alias not applied (code defect) | approved alias (`product_sku_alias_master_v4_7_6.csv` rows 104/105) → EAN 3574661701172 / 3574661704371 | 40,134.75 |
| `1356` | no approved alias | none — a `ST01356` match would be string inference | stays `MISSING_AUTHORITATIVE_COST` |
| `TUIQUALPT` (price 0, gift) | no cost row; gift master only has `TUIQUALPT-xanh-16x22x5` | none | stays `MISSING_AUTHORITATIVE_COST` |

Rule (builder, read path; one resolver shared with inventory/Top20):

- scope: TikTok item rows with stored `unit_cogs = 0` and quantity ≠ 0 only — stored non-zero costs are never touched;
- composite: `v4.7.4 parse_composite_sku` with the approved v4.7.6 bundle map (explicit `A+B`, `A x N`);
- identity: exact `dim.product_costs` code, or approved v4.7.6 short SKU → EAN (plus that EAN's other approved
  short SKUs); every costed identity of one product must agree (else `COST_CONFLICT`); cost must be > 0;
- `combo_unit_cogs = Σ component_cost × qty_per_bundle`; `line_cogs = quantity × combo_unit_cogs`; a composite is
  costed only when every component resolves;
- applied consistently to `fetch_scorecard_range` (TikTok total COGS + DB legacy profit), `fetch_tiktok_detail`
  (sold/gift split) and the v4.7 TikTok SKU fact, for the current period, previous MTD and growth rebuilds.

Validator: resolver hooks ran; RESOLVED ⇔ every component RESOLVED with cost > 0; unit/line COGS follow the formula;
no RESOLVED SKU still listed as missing; TikTok SKU-fact sold/gift COGS == daily rows. In the v4.7.8 regression,
TikTok daily rows must move by exactly `delta_by_day`, and any other protected leaf may move only by a day /
current-MTD / previous-MTD resolver total and never on a GT/MT/NHANH/SHOPEE path.

2026-10-27 result (same DB snapshot): TikTok current-MTD COGS +1,043,503.50 (GM1/CM1/CM2/Profit −1,043,503.50);
previous MTD (01–27/09) COGS +2,087,007.00 (`1172`, `ST01172 x 2`, `ST01356 x 2`, `ST01431 x 2`); Net Sales Δ 0;
GT/MT/NHANH/SHOPEE Δ 0; missing-cost SKUs 7 → 2 (`1356`, `TUIQUALPT`).

Follow-up (not done here): the same multiplier/alias rule belongs in `tiktok_etl.py` so stored `unit_cogs` and
`tiktok.orders_pnl.cogs_amount` become correct at the source; after that ETL re-load the resolver finds no
zero-cost rows to fill and becomes a no-op.
