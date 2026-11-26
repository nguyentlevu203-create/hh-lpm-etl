# AUDIT — REVIEW_REQUIRED_HOPQUALPT_STOCK_CLASSIFICATION (v4.7.6)

Status: **REVIEW_REQUIRED** — no change made. Raised 2026-10-07 during the COTTOC
(`config/non_revenue_gift_skus.csv`) approval; deliberately **not** fixed in that change.

## Current classification

`config/non_revenue_gift_skus.csv`:

```
HOPQUALPT,PACKAGING,APPROVED,"TikTok bundle gift-box component (Hop qua LPT). Confirmed absent from data/tiktok/8_master_data/Bang gia von.xlsx cost master (no EAN); used only as a bundle_component_map component_sku."
```

The v4.7.6 resolver therefore returns `HOPQUALPT` as `NON_STOCK_IDENTITY`,
`inventory_key = NONSTOCK:hopqualpt`, `non_stock_classification = PACKAGING`, with stock = null.

## Contradicting evidence (read-only DB query, 2026-10-07)

| Source | Finding |
|---|---|
| `dim.product_costs` | `ma = HOPQUALPT`, `gia_von = 7,400`, `source_file = 01-M-ph-06.08.2026-Gi-v-n.xlsx` — it **is** in the shared cost master, so the note "absent from cost master" is wrong for `dim.product_costs` (it may only be absent from `data/tiktok/8_master_data/Bang gia von.xlsx`). |
| `dim.product_identifier_map` | 2 active INVENTORY SKU rows: `HOPQUALPT NHỎ` (product_id `8ecb1650-…`) and `HOPQUALPT TO` (product_id `46925855-…`). |
| `inventory.stock_lot_snapshots` | 8 rows, warehouse HN, UOM `Cái`, from `data/inventory/daily/2026-10-0{2,4,5,6}/HN/KhoHN.xlsx`: ~208–209 units and ~425–437 units (the two sizes), decreasing over time. |

So HOPQUALPT is a **physically stocked item** (two sizes, NHỎ / TO) with real stock movement,
not a non-stock identity.

## Open questions for the business owner

1. Should the bundle component `HOPQUALPT` resolve to a stocked inventory identity instead of `NONSTOCK:hopqualpt`?
2. If yes, which size does each TikTok bundle consume — `HOPQUALPT NHỎ` or `HOPQUALPT TO`? The seller SKU only says
   `HOPQUALPT`; mapping to either size without evidence would be a guess and is not allowed.
3. Correct the CSV note's "absent from cost master" wording either way.

## Financial impact

None expected from a reclassification: HOPQUALPT's 7,400 VND cost is already included in TikTok bundle
`unit_cogs` via `dim.product_costs`. Only inventory-push visibility / identity would change.
