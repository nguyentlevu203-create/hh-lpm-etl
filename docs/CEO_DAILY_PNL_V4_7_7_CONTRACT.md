# CEO Daily P&L v4.7.7 — Nhanh approved label aliases + Parent / Leaf / Unallocated reconciliation

Layered on v4.7.6 (product mapping / gift / bundle) → v4.7.5 (GT / NV001 split) → … → v4.5.
Unchanged: financial waterfall (Gross → Net Sales → GM1 → CM1 → CM2 → Profit, no EBITDA),
status/cancellation semantics, Shopee / TikTok / MT / GT logic, targets, inventory, NV001 split.

Files:
- `scripts/build_ceo_daily_pnl_package_v4_7_7.py` (builder, `PACKAGE_VERSION = "v4.7.7"`, `PACKAGE_VERSION_INT = 477`)
- `scripts/validate_ceo_daily_pnl_package_v4_7_7.py` (validator; also runs the full v4.7.6 validator)
- `run_daily_pnl_v4_7_7.ps1` (build → validate, fail closed, never sends email)
- `scripts/nhanh_etl.py` (`ALLOWED_LABELS` = 7 canonical labels + 5 approved aliases = 12; since 2026-12-07 also `VN Shop` = 13, see below)

## 1. Approved Nhanh label aliases (business owner)

Exact match after outer trim only — no fuzzy, startswith, accent folding or regex.

| Source label (`nhanh.orders.label` / `nhanh.ads_costs.shop_label`) | Canonical leaf |
|---|---|
| `FB - LPM Vietnam` (canonical) | `FB_LPM_VIETNAM` |
| `FB - LPM Vietnam, SET QUA 20/10` | `FB_LPM_VIETNAM` |
| `FB - LPM Việt Nam` | `FB_LPM_VIETNAM` |
| `FB - LPM Việt Nam, SET QUA 20/10` | `FB_LPM_VIETNAM` |
| `FB - LPM Vietnam 168` (canonical) | `FB_LPM_VIETNAM_168` |
| `FB - LPM Vietnam 168, SET QUA 20/10` | `FB_LPM_VIETNAM_168` |
| `OA - LPM Vietnam` (canonical) | `ZALO_OA_LPM` |
| `OA - LPM Vietnam, SET QUA 20/10` | `ZALO_OA_LPM` |

No new leaf channel is created; the canonical 7-leaf catalog is unchanged. `VN Shop`, blank labels and
every other label not approved by the business owner are never mapped.

**2026-12-07 (owner):** `VN Shop` orders are Nhanh revenue. `nhanh_etl.py` now admits the exact label
`VN Shop` into `nhanh.orders` (previously dropped by the ETL). It is still never mapped to a leaf: it lands
in `_UNALLOCATED` and is therefore counted in Parent NHANH ACTUAL / company total (Gate 2 WARNING expected
while VN Shop has sales).

ETL: `nhanh_etl.py` admits exactly these 12 labels (7 canonical + 5 approved aliases) plus `VN Shop` (2026-12-07) into `nhanh.orders`. Builder: `NHANH_LABEL_TO_KEY`
is defined in the v4.5 chain root and re-imported (fresh module object) by every layer. v4.7.7 does not
edit the v4.5 file; it installs a scoped import overlay for the duration of its own build that adds the
5 aliases to every v4.5 module loaded during that build
(`nhanh_label_alias_map_v4_7_7.chain_root_loads_with_overlay` > 0). Outside the v4.7.7 build
(v4.7.6 runner / rollback) the v4.5 map is untouched.

## 2. Parent NHANH = financial truth

Parent NHANH is the direct aggregate of all `nhanh.orders` + `nhanh.order_items` + `nhanh.ads_costs`
rows (all labels), as defined since v4.6/v4.6.1 (`mtd_daily_detail_by_channel.NHANH`,
`data_quality.nhanh_parent_daily_source = DIRECT_NHANH_ORDERS_ITEMS_ADS`). It is used for the NHANH
channel total, company total, dashboard, company Net Sales and the company waterfall. It is never
`SUM(mapped leaf)`.

```
PARENT NHANH ACTUAL = MAPPED LEAF + UNALLOCATED
```

Leaves are attribution only. `_UNALLOCATED` is a control bucket (Parent actual not yet mapped to a
canonical leaf); it is never a sales channel, never in Top Channel / leaf ranking, and never
re-allocated to FB / Landing / Web / OA / Instagram.

## 3. Package block `nhanh_reconciliation_v4_7_7`

`current` (report date), `mtd`, `daily_mtd` (one entry per MTD day). Each entry:
`parent_net_sales_actual`, `mapped_leaf_net_sales`, `unallocated_net_sales`, `mapped_coverage_pct`
(null when parent net sales = 0), `reconciliation_gap`, `max_abs_gap_all_metrics`, `unallocated_orders`,
`unallocated_source_labels`, `status`, and `metrics.<field>.{parent_actual, mapped_leaf, unallocated,
reconciliation_gap}` for every additive field:

`gross_sales, net_sales, orders, success_orders, cancelled_orders, sold_cogs, gift_cogs, cogs_total,
logistics_order_cost, packaging_cost, backoffice_cost, ads_total, gm1, cm1, cm2, profit`.

All are computed per leaf from the same direct source rows, so leaf COGS / costs belong to the same
orders as leaf sales (no "full parent net sales vs mapped-only COGS" margin distortion). Ads follow
the exact `shop_label` mapping; unmapped ad labels stay in `_UNALLOCATED` and in Parent.

Also: `label_scope` (approved labels per leaf, observed labels per leaf, labels in `_UNALLOCATED`,
unknown labels), `company_parent_source_check`, `gates`. `nhanh_label_alias_map_v4_7_7` lists the
aliases. `excel_render_contract.v4_7_7_nhanh_reconciliation` defines the rows
`NHANH MTD ACTUAL`, `Đã phân loại subchannel`, `Chưa phân loại nhãn`, `Tỷ lệ đã phân loại`,
`Reconciliation gap`.

## 4. Data-quality gates

| Gate | Rule | Result |
|---|---|---|
| 1 | `abs(Parent − MappedLeaf − Unallocated) <= 1 VND` for every field, every MTD day and MTD total | else ERROR, `can_send=false` |
| 2 | `unallocated_net_sales > 1` with Gate 1 PASS | WARNING (does not block send by itself) |
| 3 | NHANH channel rows and company totals (`daily_summary`, `mtd_pnl_comparison_total`, v4.7.5 reporting total) equal Parent ACTUAL / SUM(channel parents) | else ERROR |
| 4 | none of the 5 approved aliases (or canonical labels) appears in `_UNALLOCATED` | else ERROR |
| 5 | no leaf carries a label that is not approved for it; unknown labels stay in Parent and `_UNALLOCATED` | else ERROR |

The v4.5 rule "any sales on an unmapped label ⇒ ERROR" is replaced by Gates 1 + 2: when Parent
reconciles, unallocated sales are a WARNING. No unallocated + all gates PASS ⇒ normal package status.

## 5. Run

```powershell
.\run_daily_pnl_v4_7_7.ps1 -ReportDate "2026-10-16" -CompareMode "previous_day"
```

Never pass `-StoreDb` for QA. The runner never sends email. Rollback: `run_daily_pnl_v4_7_6.ps1`
(v4.7.6 behaviour unchanged; aliases fall into `_UNALLOCATED` there and v4.5's unmapped-label ERROR applies).

## 6. Code regression vs business scope delta

- **Code regression** (same DB state, v4.7.6 -> v4.7.7): protected financial metrics (gross, net sales,
  sold/gift/total COGS, GM1, CM1, Ads, CM2, Profit) for every channel and the company must differ by
  <= 1 VND. Only Nhanh leaf attribution may change (alias amounts move from `_UNALLOCATED` to their leaf).
- **Business scope delta** (after Nhanh ETL is re-run with the 12-label whitelist): orders that were
  previously excluded (e.g. `OA - LPM Vietnam, SET QUA 20/10`) enter `nhanh.orders`, so Parent NHANH for
  those dates is expected to increase by exactly those source orders, and the same amount lands in the
  mapped leaf (`ZALO_OA_LPM`), not in `_UNALLOCATED`. This is an expected business delta, not a regression.
