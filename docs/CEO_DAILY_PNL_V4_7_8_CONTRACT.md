# CEO Daily P&L v4.7.8 — Top20 inventory reporting parity

Layered on v4.7.7 (Nhanh aliases + Parent / Leaf / Unallocated reconciliation) → v4.7.6 (product mapping /
gift / bundle) → v4.7.5 (GT / NV001 split) → … → v4.5.
Unchanged: financial waterfall (Gross → Net Sales → GM1 → CM1 → CM2 → Profit, no EBITDA), status/cancellation
semantics, Nhanh reconciliation, targets, inventory snapshot, NV001 split, alias/bundle/gift config.
No DB write, no new alias, no invented stock. v4.7.7 and earlier files are not modified.

Files:
- `scripts/build_ceo_daily_pnl_package_v4_7_8.py` (builder, `PACKAGE_VERSION = "v4.7.8"`, `PACKAGE_VERSION_INT = 478`,
  `BASE_FILENAME = "build_ceo_daily_pnl_package_v4_7_7.py"`)
- `scripts/validate_ceo_daily_pnl_package_v4_7_8.py` (validator; runs the full v4.7.7 validator, which runs v4.7.6)
- `scripts/render_ceo_daily_top20_v4_7_8.py` (re-renders the Top20 blocks of an existing workbook; never sends email)
- `run_daily_pnl_v4_7_8.ps1` (build → optional render → validate, fail closed, never sends email)

## 1. Root cause

v4.7.5 built `reporting_sku_inventory_summary_v4_7_5` → `reporting_top_20_sku_by_channel_v4_7_5` with the v4.7
inventory link (`inventory_link_status`) **before** v4.7.6 introduced the fixed alias / bundle / non-revenue
resolver. v4.7.6 only overwrote `top_20_sku_by_channel_v4_7_4`. The `reporting_*_v4_7_5` SKU blocks — the ones
the workbook renders, because they carry the GT-ex-NV001 split — stayed stale: Shopee / TikTok / Nhanh rows
showed `UNMAPPED` / `COMPOSITE_REQUIRES_COMPONENT_ALLOCATION` with blank stock while the v4.7.6 audit was 100%.

## 2. Re-enrichment

After the v4.7.7 package is built, every row of

- `reporting_sku_inventory_summary_v4_7_5`
- `reporting_company_sku_inventory_summary_v4_7_5`

is passed again through `resolve_sales_row_v476()` with `load_alias_master_v476` / `load_bundle_map_v476` /
`load_non_revenue_gift_master` (v4.7.6 config) and the v4.7.4 inventory catalog built from the same package
(`inventory_sku_master` + `inventory.lot_detail`). Overlaid fields:

`mapping_resolution_status, mapping_method, bundle_components, inventory_key, product_id, canonical_sku,
primary_ean, current_stock_qty, stock_hn, stock_hcm, stock_hcm_nhan_tem, stock_hcm_total, inventory_lot_count,
earliest_expiry_date` (+ `lot_count, days_to_earliest_expiry, stock_by_warehouse, warehouse_count, uom_values,
stock_qty_unit_consistency, stock_after_mtd_push` from the same catalog row; inventory alerts re-attached).

- `MAPPED_SINGLE`: `sold_qty_mtd_to_current_stock_pct = sold_qty_mtd / current_stock_qty` (stock ≠ 0),
  `current_stock_qty_to_sold_qty_mtd = current_stock_qty / sold_qty_mtd` (sold ≠ 0). Denominator is the
  current snapshot, not opening stock — values > 100% are valid.
- Every other status: stock and both ratios are `null` (no invented stock; bundle component stock is never summed).
- `sku` = the v4.7.5 display identity (source `canonical_sku` or first source SKU), kept for rendering.
- The stale values are kept as evidence: `source_canonical_sku_v4_7_5`, `source_primary_ean_v4_7_5`,
  `inventory_link_status_legacy_v4_7_5`. `inventory_link_status` is overwritten with `mapping_resolution_status`
  so no renderer can fall back to the stale v4.7 link status.

## 3. Rebuilt reporting blocks

`reporting_top_20_sku_by_channel_v4_7_5` and `reporting_gift_sku_mtd_by_channel_v4_7_5` are rebuilt with the
unchanged v4.7.5 functions `_build_top20_from_summary()` / `_build_gift_view()`. Ranking is run on the original
v4.7.5 summary rows and each ranked row is then replaced by its enriched counterpart, so membership, order and
tie-breaks are exactly v4.7.5's; only identity / inventory changes. Channels: `GT, GT_NV001, MT, NHANH, SHOPEE,
TIKTOK`. Displayed GT is GT excluding NV001 — it is **never** replaced by `top_20_sku_by_channel_v4_7_4.GT`
(parent GT, includes NV001).

`reporting_top20_mapping_audit_v4_7_8`: per-channel row count / resolved / coverage / status counts, parity
mismatches vs the corrected v4.7.6 Top20, stale-status rows, summary status counts.

## 4. Excel render contract — `excel_render_contract.top20_source_v4_7_8`

| Sheet | Source (POST-v4.7.6 enriched) |
|---|---|
| `01_GT` | `reporting_top_20_sku_by_channel_v4_7_5.GT` |
| `02_MT` | `reporting_top_20_sku_by_channel_v4_7_5.MT` |
| `03_Nhanh` | `reporting_top_20_sku_by_channel_v4_7_5.NHANH` |
| `04_Shopee` | `reporting_top_20_sku_by_channel_v4_7_5.SHOPEE` |
| `05_TikTok` | `reporting_top_20_sku_by_channel_v4_7_5.TIKTOK` |

| Column | Field | Format |
|---|---|---|
| Hạng | `rank_by_sold_qty` | |
| SKU | `sku` | |
| EAN | `primary_ean` | |
| Tên sản phẩm | `product_name` | |
| SL bán ngày | `sold_qty_day` | |
| SL bán MTD | `sold_qty_mtd` | |
| SL KM ngày | `gift_qty_day` | |
| SL KM MTD | `gift_qty_mtd` | |
| Tổng đẩy MTD | `total_push_qty_mtd` | |
| Tổng tồn hiện tại | `current_stock_qty` | `#,##0` |
| Bán MTD / Tồn | `sold_qty_mtd_to_current_stock_pct` | `0.00%` |
| Tồn / Bán MTD | `current_stock_qty_to_sold_qty_mtd` | `0.00"x"` (shows `0.00x`) |
| HSD gần nhất | `earliest_expiry_date` | `dd/mm/yyyy` |
| Mapping status | `mapping_resolution_status` | |

- Mapping status always renders `mapping_resolution_status`, never `inventory_link_status` (legacy).
- `MAPPED_BUNDLE_COMPONENTS` renders as such (never `COMPOSITE_REQUIRES_COMPONENT_ALLOCATION`); stock and ratios
  blank; `bundle_components` is the component evidence.
- `MAPPED_IDENTITY_NO_STOCK` / `MAPPED_NON_STOCK_IDENTITY` are resolved identities, never `UNMAPPED`.
- `null` renders as an empty cell.
- Do not render `top_20_sku_by_channel`, `top_20_sku_rows`, or `top_20_sku_by_channel_v4_7_4` on 01..05.

`render_ceo_daily_top20_v4_7_8.py` applies this contract to an existing workbook by patching the sheet XML in
place (charts, comments, drawings, other blocks and hidden/collapsed rows are copied byte-for-byte; openpyxl
round-tripping would drop the charts). Only the 5 sheets and `styles.xml` (new cell formats) change. The
`00_Tong_quan` company Top20 block is not re-rendered by this tool.

## 5. Gates

Builder (`data_quality`): reporting Top20 coverage < 100% on a visible channel → ERROR (WARNING with
`--allow-unmapped-top20`); parity mismatch vs corrected v4.7.6 row → ERROR; stale status on a resolved row → ERROR.

Validator (independent recomputation, after the full v4.7.7 validator):

| Gate | Rule |
|---|---|
| A | every row of GT / MT / NHANH / SHOPEE / TIKTOK (and GT_NV001 when present) in `RESOLVED_ROW_STATUSES`; `inventory_link_status == mapping_resolution_status` |
| B | corrected v4.7.6 `MAPPED_SINGLE` row ⇒ reporting row is `MAPPED_SINGLE` (never `UNMAPPED` / `AMBIGUOUS_IDENTIFIER`) |
| C | `MAPPED_SINGLE` `primary_ean`, `current_stock_qty`, `stock_hn`, `stock_hcm` equal the corrected row and `inventory_sku_master` (tolerance 1e-6) |
| D | both ratios recomputed; never blank on `MAPPED_SINGLE` with a valid denominator; non-single rows carry no stock/ratio |
| E | resolved bundle = `MAPPED_BUNDLE_COMPONENTS` with resolved components; `COMPOSITE_REQUIRES_COMPONENT_ALLOCATION` nowhere in reporting summaries / Top20 / gift view |
| F | each reporting Top20 channel = v4.7.5 ranking of that channel's reporting summary rows; GT-ex-NV001 + NV001 sold = parent GT sold per SKU; 01_GT rows have channel `GT` |

`--regression-against <v4.7.7 package>` (same DB state): protected metrics `gross_sales, net_sales, orders,
success_orders, cancelled_orders, sold_cogs, gift_cogs, cogs_total, gm1, cm1, ads_total, cm2, profit` for GT,
MT, NHANH, SHOPEE, TIKTOK (day, MTD, reporting MTD), GT_NV001, COMPANY (day, MTD, reporting MTD) and
`nhanh_reconciliation_v4_7_7` must match within 1 VND, and every package block outside the v4.7.8 scope
(`reporting_sku_inventory_summary_v4_7_5`, `reporting_company_sku_inventory_summary_v4_7_5`,
`reporting_top_20_sku_by_channel_v4_7_5`, `reporting_gift_sku_mtd_by_channel_v4_7_5`,
`reporting_top20_mapping_audit_v4_7_8`, `metadata`, `data_quality`, `excel_render_contract`) must be identical.

`--xlsx <workbook>`: every Top20 row and all 14 columns of 01_GT..05_TikTok are compared with the package
(plus the 4 number formats); a resolved row rendering a stale status or a blank ratio on `MAPPED_SINGLE` fails.

## 6. Acceptance 2026-10-18

| Channel | SKU | EAN | Stock (HN / HCM) | Status / method | Bán/Tồn | Tồn/Bán |
|---|---|---|---|---|---|---|
| NHANH | ST48441 | 3574661148441 | 1,683 (1,457 / 226) | MAPPED_SINGLE | 41/1683 = 2.44% | 1683/41 = 41.05x |
| SHOPEE | ST01431 | 3574661701431 | 6,834 (5,435 / 1,399) | MAPPED_SINGLE / APPROVED_SHORT_SKU_TO_EAN | 236/6834 = 3.45% | 6834/236 = 28.96x |
| TIKTOK | ST01172 | 3574661701172 | 26 (26 / 0) | MAPPED_SINGLE / APPROVED_SHORT_SKU_TO_EAN | 241/26 = 926.92% | 26/241 = 0.11x |

## 7. Run

```powershell
.\run_daily_pnl_v4_7_8.ps1 -ReportDate 2026-10-18 `
  -RegressionAgainst .\outbox\packages\ceo_daily_pnl_package_v4_7_7_2026-10-18.json `
  -Template ".\outbox\reports\<approved workbook>.xlsx" -OutXlsx ".\outbox\reports\Bao_cao_ngay_18-10-2026_v4_7_8.xlsx"
```

Self-tests: `python scripts\build_ceo_daily_pnl_package_v4_7_8.py --self-test`,
`python scripts\validate_ceo_daily_pnl_package_v4_7_8.py --self-test`.
Rollback: `run_daily_pnl_v4_7_7.ps1` (v4.7.7 files untouched).
