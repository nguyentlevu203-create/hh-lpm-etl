#!/usr/bin/env python3
"""Render the 7-sheet CEO Daily workbook "Báo cáo ngày DD-MM-YYYY.xlsx" from a v4.7.9 package.

Presentation layer only. Every number comes from the canonical package
``outbox/packages/ceo_daily_pnl_package_v4_7_9_<DATE>.json``; the only extra figure is the
owner-approved Shopee "Campaign" management allocation (config/shopee_campaign_allocation.csv),
spread evenly over the days of each month and subtracted from Shopee CM2 (and therefore from the
company / Ecom CM2). Months before the first ``effective_from_month`` carry no allocation.

Layout follows the owner's sample ``data/input/Báo cáo ngày 25-11-2026.xlsx`` (sheet contract
00_Tong_quan … 06_Ton_kho_Can_date, required by scripts/send_ceo_daily_excel_individual.py), with the
sample's presentation defects fixed (stale "01-24" labels, duplicated MTD row, GT_NV001 row inside the
decision board, %-formatted stock quantities, wrong %CM2 delta formulas). Top20 blocks use the
v4.7.8 render contract columns/number formats so ``validate_ceo_daily_pnl_package_v4_7_9.py --xlsx``
can check them cell by cell. Values are written as static numbers (no formulas) so previews and
validators read the same values Excel shows.

Usage:
  python scripts/render_ceo_daily_workbook_v4_7_9.py --date 2026-11-25
  python scripts/render_ceo_daily_workbook_v4_7_9.py --package <json> --out <xlsx>
"""
from __future__ import annotations

import argparse
import calendar
import csv
import datetime as dt
import json
import os
import sys
import tempfile
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple

import openpyxl
from openpyxl.chart import BarChart, LineChart, Reference
from openpyxl.chart.series import SeriesLabel
from openpyxl.comments import Comment
from openpyxl.formatting.rule import DataBarRule
from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
from openpyxl.utils import get_column_letter

ROOT = Path(__file__).resolve().parents[1]
RENDERER_VERSION = "ceo_daily_workbook_v4_7_9_r1"
EXPECTED_PACKAGE_VERSION = "v4.7.9"
SHEET_ORDER = ["00_Tong_quan", "01_GT", "02_MT", "03_Nhanh", "04_Shopee", "05_TikTok", "06_Ton_kho_Can_date"]
CHANNELS = ["GT", "MT", "NHANH", "SHOPEE", "TIKTOK"]
ECOM = ["NHANH", "SHOPEE", "TIKTOK"]
NV001 = "GT_NV001"
PICARE = "GT_PICARE"  # owner 2026-12-04: Picare group = own GT child, not displayed GT
CAMPAIGN_CHANNEL = "SHOPEE"

# ---------------------------------------------------------------- formats & styles
NUM = "#,##0;[Red](#,##0);-"
NUM_KPI = '#,##0;[Red](#,##0);"-"'
PCT = "0.0%;[Red](0.0%);-"
INT = "#,##0"
DATE = "dd/mm/yyyy"
TEXT = "@"
FONT = "Times New Roman"

C_TITLE = "0B1F3A"
C_NAVY = "1F4E78"
C_MARKET_HDR = "0C2847"
C_TOP20_HDR = "0B1F33"
C_TOTAL = "FFCE3C"
C_SUB = "F4F6F8"
C_META = "EAF0F6"
C_LINE = "E5E7EB"
C_HDR_LINE = "D0D5DD"
C_ALERT = "FDE9E7"
C_PREV = "A5B4FC"
C_CM2 = "2E7D32"
C_ADS = "D97706"
C_CANCEL = "C62828"

SHEET_META = {
    "00_Tong_quan": {"color": C_NAVY, "title": "CEO DAILY CONTROL TOWER"},
    "01_GT": {"channel": "GT", "color": "008C8C", "hdr": "008C8C", "title": "GT — DAILY CM2 CONTROL TOWER"},
    "02_MT": {"channel": "MT", "color": "7030A0", "hdr": "7030A0", "title": "MT — DAILY CM2 CONTROL TOWER"},
    "03_Nhanh": {"channel": "NHANH", "color": "ED7D31", "hdr": "ED7D31", "title": "NHANH — DAILY CM2 CONTROL TOWER"},
    "04_Shopee": {"channel": "SHOPEE", "color": "F4511E", "hdr": C_MARKET_HDR, "title": "SHOPEE — DAILY CM2 CONTROL TOWER"},
    "05_TikTok": {"channel": "TIKTOK", "color": "243447", "hdr": C_MARKET_HDR, "title": "TIKTOK — DAILY CM2 CONTROL TOWER"},
}

THIN = Side(style="thin", color=C_HDR_LINE)
HAIR = Side(style="hair", color=C_LINE)


def fill(color: str) -> PatternFill:
    return PatternFill("solid", fgColor=color)


def font(size: float = 11, bold: bool = False, color: str = "000000", name: str = FONT) -> Font:
    return Font(name=name, size=size, bold=bold, color=color)


STYLE = {
    "title": (font(18, True, "FFFFFF"), fill(C_TITLE), Alignment(horizontal="left", vertical="center"), None),
    "subtitle": (font(11, True, "FFFFFF"), fill(C_NAVY), Alignment(horizontal="left", vertical="center"), None),
    "meta": (font(9, True, "9A6700"), fill(C_META), Alignment(horizontal="left", vertical="center"), None),
    "kpi_value": (font(17, True, C_TITLE), fill("FFFFFF"), Alignment(horizontal="center", vertical="center"), Border(left=THIN, right=THIN, top=THIN)),
    "kpi_sub": (font(8, False, "667085"), fill(C_SUB), Alignment(horizontal="center", vertical="center", wrap_text=True), Border(left=THIN, right=THIN, bottom=THIN)),
    "td": (font(11), fill("FFFFFF"), Alignment(vertical="center"), Border(bottom=HAIR)),
    "td_small": (font(9), fill("FFFFFF"), Alignment(vertical="center", wrap_text=True), Border(bottom=HAIR)),
    "total": (font(11, True), fill(C_TOTAL), Alignment(vertical="center"), Border(bottom=HAIR)),
    "note": (font(9, False, "1F2937"), fill(C_SUB), Alignment(vertical="center", wrap_text=True), None),
    "helper": (font(9, False, "667085", "Calibri"), None, None, None),
    "alert": (font(8, False, "1F1F1F", "Calibri"), fill(C_ALERT), Alignment(vertical="center", wrap_text=True), Border(bottom=Side(style="thin", color="D9E2F3"))),
}


def colored(kind: str, color: str):
    if kind == "section":
        return (font(11, True, "FFFFFF"), fill(color), Alignment(horizontal="left", vertical="center"), None)
    if kind == "kpi_label":
        return (font(9, True, "FFFFFF"), fill(color), Alignment(horizontal="center", vertical="center"), None)
    if kind == "th":
        return (font(9, True, "FFFFFF"), fill(color), Alignment(horizontal="center", vertical="center", wrap_text=True), Border(bottom=THIN))
    raise KeyError(kind)


# ---------------------------------------------------------------- small helpers
def f(value: Any) -> float:
    try:
        return float(value) if value not in (None, "") else 0.0
    except (TypeError, ValueError):
        return 0.0


def ratio(a: Any, b: Any) -> float:
    b = f(b)
    return f(a) / b if b else 0.0


def growth(a: Any, b: Any) -> Optional[float]:
    b = f(b)
    return f(a) / b - 1 if b else None


def tr(value: Any, signed: bool = False) -> str:
    v = f(value) / 1e6
    return f"{v:+,.1f} tr" if signed else f"{v:,.1f} tr"


def pct(value: Any, signed: bool = False) -> str:
    v = f(value) * 100
    return f"{v:+.1f}%" if signed else f"{v:.1f}%"


def ddmm(d: dt.date) -> str:
    return d.strftime("%d/%m")


def dmy(d: dt.date) -> str:
    return d.strftime("%d/%m/%Y")


def parse_date(value: Any) -> Optional[dt.date]:
    if not value:
        return None
    return dt.date.fromisoformat(str(value)[:10])


def as_datetime(value: Any) -> Optional[dt.datetime]:
    d = parse_date(value)
    return dt.datetime(d.year, d.month, d.day) if d else None


class RenderError(RuntimeError):
    pass


# ---------------------------------------------------------------- campaign allocation
class Campaign:
    """Owner-approved Shopee campaign allocation: monthly amount / days in month, per calendar day."""

    def __init__(self, rows: Sequence[Tuple[str, float]], source: str):
        self.rows = sorted(rows)
        self.source = source
        if not self.rows:
            raise RenderError(f"{source}: no campaign allocation rows")

    @classmethod
    def load(cls, path: Path) -> "Campaign":
        if not path.exists():
            raise RenderError(f"Campaign allocation config missing: {path}")
        rows = []
        with path.open(encoding="utf-8-sig", newline="") as fh:
            for i, r in enumerate(csv.DictReader(fh), 2):
                month = (r.get("effective_from_month") or "").strip()
                try:
                    dt.date.fromisoformat(month + "-01")
                    amount = float((r.get("monthly_amount_vnd") or "").replace(",", ""))
                except ValueError as exc:
                    raise RenderError(f"{path}:{i}: bad row {r}") from exc
                if amount < 0:
                    raise RenderError(f"{path}:{i}: negative campaign amount")
                rows.append((month, amount))
        months = [m for m, _a in rows]
        if len(months) != len(set(months)):
            raise RenderError(f"{path}: duplicate effective_from_month")
        return cls(rows, str(path))

    def monthly(self, d: dt.date) -> float:
        key = d.strftime("%Y-%m")
        amount = 0.0
        for month, value in self.rows:
            if month <= key:
                amount = value
        return amount

    def per_day(self, d: Optional[dt.date]) -> float:
        if d is None:
            return 0.0
        return self.monthly(d) / calendar.monthrange(d.year, d.month)[1]

    def period(self, start: dt.date, end: dt.date) -> float:
        total, d = 0.0, start
        while d <= end:
            total += self.per_day(d)
            d += dt.timedelta(days=1)
        return total


# ---------------------------------------------------------------- package access
class Pkg:
    def __init__(self, package: Mapping[str, Any], path: Path, campaign: Campaign):
        self.p = package
        self.path = path
        self.campaign = campaign
        md = package.get("metadata") or {}
        if md.get("package_version") != EXPECTED_PACKAGE_VERSION:
            raise RenderError(f"package_version {md.get('package_version')!r} != {EXPECTED_PACKAGE_VERSION}")
        self.date = parse_date(md.get("report_date"))
        if not self.date:
            raise RenderError("package metadata.report_date missing")
        periods = md.get("mtd_comparison_periods") or {}
        self.cur_start = parse_date(periods.get("current_start")) or self.date.replace(day=1)
        self.cur_end = parse_date(periods.get("current_end")) or self.date
        self.prev_start = parse_date(periods.get("previous_start"))
        self.prev_end = parse_date(periods.get("previous_end"))
        if not (self.prev_start and self.prev_end):
            raise RenderError("metadata.mtd_comparison_periods.previous_* missing")
        self.prev_day = self.date - dt.timedelta(days=1)
        self.pm_day = parse_date((package.get("previous_month_same_day_full_pnl") or {}).get("report_date"))
        self.days_in_month = calendar.monthrange(self.date.year, self.date.month)[1]
        self.days_elapsed = (self.cur_end - self.cur_start).days + 1
        self.days_left = self.days_in_month - self.date.day
        dq = package.get("data_quality") or {}
        self.dq_status = str(dq.get("status") or "UNKNOWN")
        self.can_send = bool(dq.get("can_send"))
        self.month_label = f"T{self.date.month}/{self.date.year}"
        self.prev_month_no = self.prev_start.month
        self.mtd_label = f"MTD {self.cur_start.day:02d}-{dmy(self.cur_end)}"
        self.prev_mtd_label = f"{self.prev_start.day:02d}-{ddmm(self.prev_end)}"

    # -- records (all share the daily P&L record schema)
    def _req(self, value: Any, where: str) -> Dict[str, Any]:
        if not isinstance(value, Mapping):
            raise RenderError(f"package block missing: {where}")
        return dict(value)

    def _adjust(self, rec: Dict[str, Any], ch: str, amount: float) -> Dict[str, Any]:
        rec = dict(rec)
        rec["cm2_before_campaign"] = f(rec.get("cm2"))
        rec["campaign_alloc"] = amount if ch in (CAMPAIGN_CHANNEL, "TOTAL", "ECOM") else 0.0
        rec["cm2"] = f(rec.get("cm2")) - rec["campaign_alloc"]
        rec["cm2_margin"] = ratio(rec["cm2"], rec.get("net_sales"))
        return rec

    def day(self, ch: str, which: str) -> Optional[Dict[str, Any]]:
        p = self.p
        if which == "pm":
            src = p.get("previous_month_same_day_full_pnl") or {}
            if not src.get("available"):
                return None
            raw = src.get("total") if ch == "TOTAL" else ((src.get("by_channel") or {}).get(ch) or {}).get("current")
            when = self.pm_day
        else:
            key = "current" if which == "cur" else "previous"
            if ch == "TOTAL":
                raw = (p.get("reporting_daily_summary_v4_7_5") or {}).get(key)
            else:
                raw = ((p.get("reporting_daily_pnl_by_channel_map_v4_7_5") or {}).get(ch) or {}).get(key)
            when = self.date if which == "cur" else self.prev_day
        if raw is None:
            return None
        rec = self._req(raw, f"day {ch} {which}")
        return self._adjust(rec, ch, self.campaign.per_day(when))

    def mtd(self, ch: str, which: str) -> Dict[str, Any]:
        key = "current_mtd" if which == "cur" else "previous_mtd"
        if ch == "TOTAL":
            raw = (self.p.get("reporting_mtd_pnl_comparison_total_v4_7_5") or {}).get(key)
        else:
            raw = ((self.p.get("reporting_mtd_pnl_comparison_by_channel_v4_7_5") or {}).get(ch) or {}).get(key)
        rec = self._req(raw, f"mtd {ch} {which}")
        start, end = (self.cur_start, self.cur_end) if which == "cur" else (self.prev_start, self.prev_end)
        return self._adjust(rec, ch, self.campaign.period(start, end))

    def days(self, ch: str, which: str) -> List[Dict[str, Any]]:
        key = "reporting_mtd_daily_detail_by_channel_v4_7_5" if which == "cur" else "reporting_previous_mtd_daily_detail_by_channel_v4_7_5"
        rows = (self.p.get(key) or {}).get(ch)
        if rows is None:
            raise RenderError(f"package block missing: {key}.{ch}")
        return [self._adjust(dict(r), ch, self.campaign.per_day(parse_date(r.get("report_date")))) for r in rows]

    def target(self, ch: str) -> Dict[str, Any]:
        tp = self.p.get("reporting_target_progress_v4_7_5") or {}
        if ch == "TOTAL":
            return dict(tp.get("total") or {})
        for row in tp.get("rows") or []:
            if row.get("channel") == ch:
                return dict(row)
        return {}

    def ecom(self, recs: Sequence[Mapping[str, Any]]) -> Dict[str, Any]:
        out: Dict[str, Any] = {}
        for k in ("net_sales", "cm2", "ads_total", "orders", "cancelled_orders", "campaign_alloc"):
            out[k] = sum(f(r.get(k)) for r in recs)
        out["cm2_margin"] = ratio(out["cm2"], out["net_sales"])
        out["cancellation_rate"] = ratio(out["cancelled_orders"], out["orders"])
        return out

    @property
    def header_line(self) -> str:
        pm = f" & {dmy(self.pm_day)}" if self.pm_day else ""
        return (f"Ngày báo cáo: {dmy(self.date)}  |  So sánh: {dmy(self.prev_day)}{pm}  |  Package {EXPECTED_PACKAGE_VERSION}"
                f"  |  can_send = {str(self.can_send).lower()} ({self.dq_status})")

    @property
    def source_note(self) -> str:
        return f"Nguồn: {self.path.name} | generated_at {(self.p.get('metadata') or {}).get('generated_at')} | renderer {RENDERER_VERSION}"


# ---------------------------------------------------------------- sheet writer
class Sheet:
    def __init__(self, ws, color: str, hdr: Optional[str] = None):
        self.ws = ws
        self.color = color
        self.hdr = hdr or color
        ws.sheet_view.showGridLines = False
        ws.sheet_view.zoomScale = 85

    def put(self, r: int, c: int, value: Any, style: Any = "td", fmt: Optional[str] = None,
            bold: Optional[bool] = None, align: Optional[str] = None, comment: Optional[str] = None):
        cell = self.ws.cell(r, c)
        cell.value = value
        st = STYLE[style] if isinstance(style, str) else style
        fnt, fil, aln, brd = st
        if fnt is not None:
            if bold is not None and bool(fnt.b) != bold:
                fnt = Font(name=fnt.name, size=fnt.sz, bold=bold, color=fnt.color)
            cell.font = fnt
        if fil is not None:
            cell.fill = fil
        if aln is not None:
            h = align or (aln.horizontal if aln.horizontal else ("right" if isinstance(value, (int, float)) and not isinstance(value, bool) else None))
            cell.alignment = Alignment(horizontal=h, vertical=aln.vertical or "center", wrap_text=aln.wrap_text)
        if brd is not None:
            cell.border = brd
        if fmt:
            cell.number_format = fmt
        if comment:
            cell.comment = Comment(comment, "HH CEO renderer", width=320, height=110)
        return cell

    def band(self, r: int, c1: int, c2: int, value: Any, style: Any, fmt: Optional[str] = None,
             height: Optional[float] = None, comment: Optional[str] = None):
        for c in range(c1, c2 + 1):
            self.put(r, c, value if c == c1 else None, style, fmt)
        if c2 > c1:
            self.ws.merge_cells(start_row=r, start_column=c1, end_row=r, end_column=c2)
        if comment:
            self.ws.cell(r, c1).comment = Comment(comment, "HH CEO renderer", width=320, height=110)
        if height:
            self.ws.row_dimensions[r].height = height

    def section(self, r: int, text: str, last_col: int = 16):
        self.band(r, 1, last_col, text, colored("section", self.color), height=21.95)

    def header(self, r: int, headers: Sequence[str], start_col: int = 1, color: Optional[str] = None):
        st = colored("th", color or self.hdr)
        for i, h in enumerate(headers):
            self.put(r, start_col + i, h, st)
        self.ws.row_dimensions[r].height = 30

    def widths(self, widths: Mapping[str, float]):
        for col, w in widths.items():
            self.ws.column_dimensions[col].width = w


def banner(sh: Sheet, pk: Pkg, title: str, subtitle: str):
    for r in (1, 2):
        for c in range(1, 17):
            sh.put(r, c, f"HOÀNG HÀ DISTRIBUTION  |  {title}" if (r, c) == (1, 1) else None, "title")
    sh.ws.merge_cells("A1:P2")
    sh.band(3, 1, 16, subtitle, "subtitle", comment=pk.source_note)
    sh.band(4, 1, 16, pk.header_line, "meta",
            comment=f"Campaign Shopee: {pk.campaign.monthly(pk.date):,.0f} VND/tháng chia đều {pk.days_in_month} ngày "
                    f"({pk.campaign.per_day(pk.date):,.0f}/ngày), trừ vào CM2 Shopee. Nguồn: {Path(pk.campaign.source).name}")
    for r, h in ((1, 30), (2, 20.1), (3, 20.1), (4, 18)):
        sh.ws.row_dimensions[r].height = h
    sh.ws.freeze_panes = "A6"


def kpi_grid(sh: Sheet, top: int, tiles: Sequence[Tuple[str, Any, str, str, Optional[str]]]):
    """tiles: (label, value, number_format, subtitle, comment) × 4 across A:D, E:H, I:L, M:P."""
    for i, (label, value, fmt, sub, comment) in enumerate(tiles):
        c1 = 1 + 4 * i
        sh.band(top, c1, c1 + 3, label, colored("kpi_label", sh.color))
        sh.band(top + 1, c1, c1 + 3, value, "kpi_value", fmt, comment=comment)
        sh.band(top + 2, c1, c1 + 3, sub, "kpi_sub")
    for r, h in ((top, 18.95), (top + 1, 30.95), (top + 2, 27.95)):
        sh.ws.row_dimensions[r].height = h


# ---------------------------------------------------------------- charts
HELPER_COL = 27  # AA: chart source data (kept visible: Excel charts skip hidden cells)


def helper_table(sh: Sheet, top: int, headers: Sequence[str], rows: Sequence[Sequence[Any]], fmts: Sequence[Optional[str]]) -> Tuple[int, int]:
    for i, h in enumerate(headers):
        sh.put(top, HELPER_COL + i, h, "helper")
    for j, row in enumerate(rows, 1):
        for i, v in enumerate(row):
            sh.put(top + j, HELPER_COL + i, v, "helper", fmts[i] if i < len(fmts) else None)
    return top + 1, top + len(rows)


def add_line(sh: Sheet, anchor: str, title: str, header_row: int, first: int, last: int, series_cols: Sequence[int],
             colors: Sequence[str], width_cm: float, y_fmt: str = "#,##0", secondary: bool = False):
    ch = LineChart()
    ch.title = title
    ch.height, ch.width = 6.7, width_cm
    ch.y_axis.number_format = y_fmt
    ch.y_axis.majorGridlines = None
    ch.legend.position = "b"
    for col, color in zip(series_cols, colors):
        data = Reference(sh.ws, min_col=col, min_row=header_row, max_row=last)
        ch.add_data(data, titles_from_data=True)
        s = ch.series[-1]
        s.graphicalProperties.line.solidFill = color
        s.graphicalProperties.line.width = 28000
        s.smooth = False
    ch.set_categories(Reference(sh.ws, min_col=HELPER_COL, min_row=first, max_row=last))
    ch.x_axis.delete = False
    ch.y_axis.delete = False
    sh.ws.add_chart(ch, anchor)


def add_bar(sh: Sheet, anchor: str, title: str, header_row: int, first: int, last: int, series_cols: Sequence[int],
            colors: Sequence[str], width_cm: float, horizontal: bool = False, y_fmt: str = "#,##0"):
    ch = BarChart()
    ch.type = "bar" if horizontal else "col"
    ch.title = title
    ch.height, ch.width = 6.7, width_cm
    ch.y_axis.number_format = y_fmt
    ch.y_axis.majorGridlines = None
    ch.legend.position = "b"
    for col, color in zip(series_cols, colors):
        ch.add_data(Reference(sh.ws, min_col=col, min_row=header_row, max_row=last), titles_from_data=True)
        ch.series[-1].graphicalProperties.solidFill = color
        ch.series[-1].graphicalProperties.line.solidFill = color
    ch.set_categories(Reference(sh.ws, min_col=HELPER_COL, min_row=first, max_row=last))
    ch.x_axis.delete = False
    ch.y_axis.delete = False
    sh.ws.add_chart(ch, anchor)


# ---------------------------------------------------------------- channel P&L specifications
B = "bold"
PNL_DAY = {
    "GT": [("Gross Sales", "gross_sales"), ("Tổng giảm trừ doanh thu", "sales_deductions_total"), ("Net Sales", "net_sales", B),
           ("COGS hàng bán", "sold_cogs"), ("COGS quà", "gift_cogs"), ("GM1", "gm1", B), ("Logistics đơn hàng", "logistics_order_cost"),
           ("CM1", "cm1", B), ("Ads khác/chưa tách", "ads_other"), ("CM2", "cm2", B), ("%CM2", "cm2_margin", "pct")],
    "MT": [("Gross Sales", "gross_sales"), ("Điều chỉnh/giảm trừ", "other_sales_adjustment"), ("Tổng giảm trừ doanh thu", "sales_deductions_total"),
           ("Net Sales", "net_sales", B), ("COGS hàng bán", "sold_cogs"), ("COGS quà", "gift_cogs"), ("GM1", "gm1", B),
           ("Logistics đơn hàng", "logistics_order_cost"), ("CM1", "cm1", B), ("Ads khác/chưa tách", "ads_other"), ("CM2", "cm2", B),
           ("%CM2", "cm2_margin", "pct")],
    "NHANH": [("Gross Sales", "gross_sales"), ("Điều chỉnh/giảm trừ", "other_sales_adjustment"), ("Tổng giảm trừ doanh thu", "sales_deductions_total"),
              ("Net Sales", "net_sales", B), ("COGS hàng bán", "sold_cogs"), ("COGS quà", "gift_cogs"), ("GM1", "gm1", B),
              ("Đóng gói", "packaging_cost"), ("Logistics đơn hàng", "logistics_order_cost"), ("CM1", "cm1", B),
              ("Ads khác/chưa tách", "ads_other"), ("CM2", "cm2", B), ("%CM2", "cm2_margin", "pct")],
    "SHOPEE": [("Gross Sales", "gross_sales"), ("Gross Sales không hủy", "gross_non_cancelled_sales"), ("DS hủy", "gross_cancelled_sales"),
               ("Seller discount", "seller_discount"), ("Seller voucher", "seller_voucher"), ("Điều chỉnh khác", "other_sales_adjustment"),
               ("Tổng giảm trừ doanh thu", "sales_deductions_total"), ("Net Sales", "net_sales", B), ("COGS hàng bán", "sold_cogs"),
               ("GM1", "gm1", B), ("Fixed fee", "fixed_fee"), ("Service fee", "service_fee"), ("Payment fee", "payment_fee"),
               ("VC/hoàn hủy", "cancel_related_shipping_fee"), ("Đóng gói", "packaging_cost"), ("CM1", "cm1", B),
               ("Ads khác/chưa tách", "ads_other"), ("Ads Total", "ads_total"), ("COGS quà (đã gồm trong GM1)", "gift_cogs"),
               ("Affiliate Total", "affiliate_total"), ("Campaign Shopee phân bổ", "campaign_alloc"), ("CM2 (sau Campaign)", "cm2", B),
               ("%CM2", "cm2_margin", "pct")],
    "TIKTOK": [("Gross Sales", "gross_sales"), ("Gross Sales không hủy", "gross_non_cancelled_sales"), ("DS hủy", "gross_cancelled_sales"),
               ("Seller discount", "seller_discount"), ("Điều chỉnh khác", "other_sales_adjustment"), ("Tổng giảm trừ doanh thu", "sales_deductions_total"),
               ("Net Sales", "net_sales", B), ("COGS hàng bán", "sold_cogs"), ("GM1", "gm1", B), ("Fixed fee", "fixed_fee"),
               ("Payment fee", "payment_fee"), ("VXP fee", "vxp_fee"), ("Phí hạ tầng", "infrastructure_fee"),
               ("VC/hoàn hủy", "cancel_related_shipping_fee"), ("Đóng gói", "packaging_cost"), ("CM1", "cm1", B), ("Ads Product", "ads_product"),
               ("Ads Live", "ads_live"), ("Teaser campaign", "teaser_campaign"), ("Ads Total", "ads_total"),
               ("COGS quà (đã gồm trong GM1)", "gift_cogs"), ("Affiliate Creator", "affiliate_creator"), ("Affiliate Partner", "affiliate_partner"),
               ("Affiliate khác", "affiliate_other"), ("Affiliate Total", "affiliate_total"), ("Booking/KOL/KOC", "booking_kol_koc"),
               ("Live in-house", "livestream_inhouse"), ("CM2", "cm2", B), ("%CM2", "cm2_margin", "pct")],
}
DAILY_COLS = {
    "GT": [("Gross Sales", "gross_sales"), ("Điều chỉnh DT", "sales_deductions_total"), ("Net Sales", "net_sales"), ("Đơn", "orders", INT),
           ("% hủy", "cancellation_rate", PCT), ("COGS bán", "sold_cogs"), ("COGS quà", "gift_cogs"), ("GM1", "gm1"),
           ("Logistics", "logistics_order_cost"), ("CM1", "cm1"), ("Ads", "ads_total"), ("CM2", "cm2"), ("%CM2", "cm2_margin", PCT)],
    "NHANH": [("Gross Sales", "gross_sales"), ("DS hủy", "gross_cancelled_sales"), ("Điều chỉnh DT", "sales_deductions_total"), ("Net Sales", "net_sales"),
              ("Đơn", "orders", INT), ("% hủy", "cancellation_rate", PCT), ("COGS bán", "sold_cogs"), ("COGS quà", "gift_cogs"), ("GM1", "gm1"),
              ("Đóng gói", "packaging_cost"), ("Logistics", "logistics_order_cost"), ("CM1", "cm1"), ("Ads", "ads_total"), ("CM2", "cm2"),
              ("%CM2", "cm2_margin", PCT)],
    "SHOPEE": [("Gross Sales", "gross_sales"), ("DS hủy", "gross_cancelled_sales"), ("Seller discount", "seller_discount"),
               ("Seller voucher", "seller_voucher"), ("Net Sales", "net_sales"), ("Đơn", "orders", INT), ("% hủy", "cancellation_rate", PCT),
               ("COGS bán", "sold_cogs"), ("COGS quà", "gift_cogs"), ("GM1", "gm1"), ("Fixed fee", "fixed_fee"), ("Service fee", "service_fee"),
               ("Payment fee", "payment_fee"), ("Đóng gói", "packaging_cost"), ("VC/hoàn hủy", "cancel_related_shipping_fee"), ("CM1", "cm1"),
               ("Ads Total", "ads_total"), ("Affiliate Total", "affiliate_total"), ("Campaign", "campaign_alloc"), ("CM2", "cm2"),
               ("%CM2", "cm2_margin", PCT)],
    "TIKTOK": [("Gross Sales", "gross_sales"), ("DS hủy", "gross_cancelled_sales"), ("Seller discount", "seller_discount"), ("Net Sales", "net_sales"),
               ("Đơn", "orders", INT), ("% hủy", "cancellation_rate", PCT), ("COGS bán", "sold_cogs"), ("COGS quà", "gift_cogs"), ("GM1", "gm1"),
               ("Fixed fee", "fixed_fee"), ("Payment fee", "payment_fee"), ("VXP fee", "vxp_fee"), ("Phí hạ tầng", "infrastructure_fee"),
               ("Đóng gói", "packaging_cost"), ("VC/hoàn hủy", "cancel_related_shipping_fee"), ("CM1", "cm1"), ("Ads Total", "ads_total"),
               ("Affiliate Total", "affiliate_total"), ("Booking/KOL/KOC", "booking_kol_koc"), ("Live in-house", "livestream_inhouse"),
               ("CM2", "cm2"), ("%CM2", "cm2_margin", PCT)],
}
DAILY_COLS["MT"] = DAILY_COLS["GT"]
COST_PANEL = {
    "SHOPEE": [("Fixed fee", "fixed_fee"), ("Service fee", "service_fee"), ("Payment fee", "payment_fee"), ("VC/hoàn hủy", "cancel_related_shipping_fee"),
               ("Đóng gói", "packaging_cost"), ("Ads Total", "ads_total"), ("COGS quà", "gift_cogs"), ("Affiliate", "affiliate_total"),
               ("Campaign phân bổ MTD", "campaign_alloc")],
    "TIKTOK": [("Fixed fee", "fixed_fee"), ("Payment fee", "payment_fee"), ("VXP fee", "vxp_fee"), ("Phí hạ tầng", "infrastructure_fee"),
               ("VC/hoàn hủy", "cancel_related_shipping_fee"), ("Đóng gói", "packaging_cost"), ("Ads Total", "ads_total"), ("COGS quà", "gift_cogs"),
               ("Affiliate", "affiliate_total"), ("Booking/KOL/KOC", "booking_kol_koc"), ("Live in-house", "livestream_inhouse")],
}
TOP20_COLUMNS = [("Hạng", "rank_by_sold_qty", INT), ("SKU", "sku", TEXT), ("EAN", "primary_ean", TEXT), ("Tên sản phẩm", "product_name", None),
                 ("SL bán ngày", "sold_qty_day", NUM), ("SL bán MTD", "sold_qty_mtd", NUM), ("SL KM ngày", "gift_qty_day", NUM),
                 ("SL KM MTD", "gift_qty_mtd", NUM), ("Tổng đẩy MTD", "total_push_qty_mtd", NUM), ("Tổng tồn hiện tại", "current_stock_qty", "#,##0"),
                 ("Bán MTD / Tồn", "sold_qty_mtd_to_current_stock_pct", "0.00%"), ("Tồn / Bán MTD", "current_stock_qty_to_sold_qty_mtd", '0.00"x"'),
                 ("HSD gần nhất", "earliest_expiry_date", DATE), ("Mapping status", "mapping_resolution_status", None)]


def is_pct_line(spec) -> bool:
    return len(spec) > 2 and spec[2] == "pct"


# ---------------------------------------------------------------- channel sheet
def channel_sheet(wb, pk: Pkg, name: str):
    meta = SHEET_META[name]
    ch = meta["channel"]
    ws = wb.create_sheet(name)
    sh = Sheet(ws, meta["color"], meta["hdr"])
    market = ch in ("SHOPEE", "TIKTOK")
    sh.widths({"A": 30 if not market else 30, "B": 16, "C": 16 if ch != "GT" else 16, "D": 16, **{get_column_letter(i): 13 for i in range(5, 24)}})
    banner(sh, pk, meta["title"], "Doanh số, CM2, Target, chi phí có phát sinh và Top 20 hàng bán chạy")
    cur, prev, pmr = pk.day(ch, "cur"), pk.day(ch, "prev"), pk.day(ch, "pm")
    mcur, mprev, tg = pk.mtd(ch, "cur"), pk.mtd(ch, "prev"), pk.target(ch)
    camp_note = " | đã trừ Campaign Shopee" if ch == CAMPAIGN_CHANNEL else ""
    target = f(tg.get("monthly_target_net_sales"))
    forecast = f(tg.get("forecast_month_end_net_sales"))
    sh.section(6, "1. KPI ĐIỀU HÀNH KÊNH — NGÀY / MTD / TARGET")
    src = f"Nguồn: {pk.path.name}"
    kpi_grid(sh, 7, [
        ("NET SALES NGÀY", f(cur["net_sales"]), NUM_KPI, f"Net Sales {tr(cur['net_sales'])} | {dmy(pk.date)}",
         f"{src}\nreporting_daily_pnl_by_channel_map_v4_7_5.{ch}.current.net_sales"),
        ("CM2 NGÀY", f(cur["cm2"]), NUM_KPI, f"%CM2 ngày {pct(cur['cm2_margin'])}{camp_note}",
         f"{src}\n{ch}.current.cm2" + (f" − Campaign {cur['campaign_alloc']:,.0f}" if cur["campaign_alloc"] else "")),
        ("ADS / DT NGÀY", ratio(cur["ads_total"], cur["net_sales"]), PCT, f"Ads ngày {tr(cur['ads_total'])}", None),
        ("HỦY ĐƠN NGÀY", f(cur.get("cancellation_rate")), PCT, f"Hủy ngày {pct(cur.get('cancellation_rate'))}", None),
    ])
    kpi_grid(sh, 11, [
        ("NET SALES MTD", f(mcur["net_sales"]), NUM_KPI, pk.mtd_label, f"{src}\nreporting_mtd_pnl_comparison_by_channel_v4_7_5.{ch}.current_mtd.net_sales"),
        ("TARGET THÁNG", target, NUM_KPI, f"vs {pk.prev_mtd_label} {pct(growth(mcur['net_sales'], mprev['net_sales']) or 0, True)}",
         f"{src}\nreporting_target_progress_v4_7_5.rows[{ch}].monthly_target_net_sales"),
        ("% THỰC HIỆN", ratio(mcur["net_sales"], target), PCT, f"Target Net Sales {pk.month_label}", None),
        ("CM2 MTD", f(mcur["cm2"]), NUM_KPI, f"Còn {tr(tg.get('remaining_target_net_sales'))} | {pk.days_left} ngày",
         None if not mcur["campaign_alloc"] else f"CM2 MTD đã trừ Campaign {mcur['campaign_alloc']:,.0f}"),
    ])
    kpi_grid(sh, 15, [
        ("DỰ BÁO CUỐI THÁNG", forecast, NUM_KPI, f"Actual/run-rate {tr(ratio(mcur['net_sales'], pk.days_elapsed))} / ngày",
         f"{src}\nreporting_target_progress_v4_7_5.rows[{ch}].forecast_month_end_net_sales"),
        ("DỰ BÁO / TARGET", ratio(forecast, target), PCT, f"Forecast/Target {pct(ratio(forecast, target))} | gap {tr(forecast - target, True)}", None),
        ("CM2 MTD", f(mcur["cm2"]), NUM_KPI, f"%CM2 MTD {pct(mcur['cm2_margin'])}{camp_note}", None),
        ("ADS / DT MTD", ratio(mcur["ads_total"], mcur["net_sales"]), PCT, f"Ads/DT MTD {pct(ratio(mcur['ads_total'], mcur['net_sales']))}", None),
    ])

    # -- section 2: charts (data in helper columns from row 200)
    sh.section(19, "2. BIỂU ĐỒ — NET SALES, CM2 & ADS THEO NGÀY")
    days, pdays = pk.days(ch, "cur"), pk.days(ch, "prev")
    by_day = {parse_date(r["report_date"]).day: r for r in days}
    p_by_day = {parse_date(r["report_date"]).day: r for r in pdays}
    helper_rows = []
    for d in range(1, pk.days_in_month + 1):
        r, pr = by_day.get(d), p_by_day.get(d)
        helper_rows.append([f"{d:02d}/{pk.date.month:02d}", f(r["net_sales"]) if r else None, f(pr["net_sales"]) if pr else None,
                            f(r["cm2"]) if r else None, ratio(r["ads_total"], r["net_sales"]) if r else None])
    hdr_row = 200
    first, last = helper_table(sh, hdr_row, ["Ngày", f"{pk.date.month:02d}/{pk.date.year}", f"{pk.prev_start.month:02d}/{pk.prev_start.year}",
                                             "CM2" + (" sau Campaign" if ch == CAMPAIGN_CHANNEL else ""), "Ads/DT"],
                               helper_rows, [TEXT, NUM, NUM, NUM, PCT])
    span = f"{pk.cur_start.day:02d}-{ddmm(pk.cur_end)}"
    pspan = f"{pk.prev_start.day:02d}-{ddmm(pk.prev_end)}"
    add_line(sh, "A20", f"Ads / Doanh thu theo ngày — {span}", hdr_row, first, last, [HELPER_COL + 4], [C_ADS], 17.5, "0%")
    add_bar(sh, "H20", f"CM2 theo ngày — {span}", hdr_row, first, last, [HELPER_COL + 3], [C_CM2], 17.5)
    add_line(sh, "A34", f"Net Sales theo ngày — {span} vs {pspan}", hdr_row, first, last, [HELPER_COL + 1, HELPER_COL + 2], [meta["color"], C_PREV], 35)

    # -- section 3: day P&L
    r = 50
    title3 = "3. P&L NGÀY VÀ SO SÁNH KỲ TRƯỚC" + (" — THÊM CÙNG NGÀY THÁNG TRƯỚC" if market else "")
    sh.section(r, title3)
    r += 1
    pm_label = ddmm(pk.pm_day) if pk.pm_day else "Cùng ngày tháng trước"
    heads = ["Chỉ tiêu", ddmm(pk.date), ddmm(pk.prev_day), pm_label, "∆ vs hôm qua", f"∆ vs cùng ngày T{pk.prev_month_no}"]
    if market:
        heads += ["% DT thuần", "∆ vs hôm qua (đ)", f"∆ vs cùng ngày T{pk.prev_month_no} (đ)"]
    sh.header(r, heads)
    pnl_top = r + 1
    for spec in PNL_DAY[ch]:
        r += 1
        label, key = spec[0], spec[1]
        bold = len(spec) > 2 and spec[2] == B
        vals = [f((x or {}).get(key)) if x is not None else None for x in (cur, prev, pmr)]
        isp = is_pct_line(spec)
        fmt = PCT if isp else NUM
        sh.put(r, 1, label, "td", bold=bold, align="left")
        for i, v in enumerate(vals):
            sh.put(r, 2 + i, v, "td", fmt, bold=bold)
        b0, c0, d0 = vals
        if isp:
            e = None if c0 is None else b0 - c0
            g_ = None if d0 is None else b0 - d0
        else:
            e = growth(b0, c0) if c0 is not None else None
            g_ = growth(b0, d0) if d0 is not None else None
        sh.put(r, 5, e, "td", PCT)
        sh.put(r, 6, g_, "td", PCT)
        if market:
            sh.put(r, 7, None if isp else ratio(b0, cur["net_sales"]), "td", PCT)
            sh.put(r, 8, None if (isp or c0 is None) else b0 - c0, "td", NUM)
            sh.put(r, 9, None if (isp or d0 is None) else b0 - d0, "td", NUM)
    pnl_bottom = r
    if market:
        cost_panel(sh, pk, ch, mcur, tg, pnl_top - 1)
    r = max(r, pnl_top + 20 if market else r) + 3

    # -- section 4: MTD control
    sh.section(r, "4. MTD CONTROL — TARGET, CM2, ADS & HỦY ĐƠN")
    r += 1
    sh.header(r, ["Chỉ tiêu", pk.mtd_label, f"Cùng kỳ {pk.prev_mtd_label}", "∆", "Target tháng", "% thực hiện", "Còn thiếu / yêu cầu", ""])
    remaining = f(tg.get("remaining_target_net_sales"))
    lines = [
        ("Net Sales", "net_sales", NUM, B, target, f"Còn {tr(remaining)}", f"Cần {tr(tg.get('required_daily_net_sales_remaining'))}/ngày | {pk.days_left} ngày"),
        ("Đơn hàng", "orders", INT, None, None, f"{f(mcur.get('cancelled_orders')):,.0f} hủy / {f(mcur.get('orders')):,.0f} đơn MTD", None),
        ("Tỷ lệ hủy", "cancellation_rate", PCT, None, None, f"{f(mcur.get('cancelled_orders')):,.0f}/{f(mcur.get('orders')):,.0f} đơn", None),
        ("COGS hàng bán", "sold_cogs", NUM, None, None, None, None),
        ("COGS quà", "gift_cogs", NUM, None, None, None, None),
        ("GM1", "gm1", NUM, B, None, None, None),
        ("Ads Total", "ads_total", NUM, None, None, f"Ads MTD {tr(mcur.get('ads_total'))}", None),
        ("Affiliate Total", "affiliate_total", NUM, None, None, f"Affiliate MTD {tr(mcur.get('affiliate_total'))}", None),
    ]
    if ch == CAMPAIGN_CHANNEL:
        lines.append(("Campaign Shopee phân bổ", "campaign_alloc", NUM, None, None,
                      f"{pk.campaign.monthly(pk.date):,.0f}đ / {pk.days_in_month} ngày × {pk.days_elapsed} ngày", None))
    tcm2 = tg.get("target_cm2")
    lines += [("CM2" + (" (sau Campaign)" if ch == CAMPAIGN_CHANNEL else ""), "cm2", NUM, B, tcm2,
               "Target CM2 chưa có trong nguồn" if tcm2 in (None, 0) else f"Target CM2 {tr(tcm2)}", None),
              ("%CM2", "cm2_margin", PCT, None, None, "CM2 / Net Sales", None)]
    for label, key, fmt, bold, tval, gtext, htext in lines:
        r += 1
        bv, cv = f(mcur.get(key)), f(mprev.get(key))
        sh.put(r, 1, label, "td", bold=bool(bold), align="left")
        sh.put(r, 2, bv, "td", fmt, bold=bool(bold))
        sh.put(r, 3, cv, "td", fmt)
        sh.put(r, 4, (bv - cv) if fmt == PCT else growth(bv, cv), "td", PCT)
        sh.put(r, 5, f(tval) if tval not in (None, 0) else None, "td", NUM)
        sh.put(r, 6, ratio(bv, tval) if tval not in (None, 0) else None, "td", PCT)
        sh.put(r, 7, gtext, "td", align="left")
        sh.put(r, 8, htext, "td", align="left")
    r += 2
    sh.put(r, 1, "Forecast Net Sales", "td", bold=True, align="left")
    sh.put(r, 2, forecast, "td", NUM, bold=True)
    sh.put(r, 5, target or None, "td", NUM)
    sh.put(r, 6, ratio(forecast, target) if target else None, "td", PCT)
    sh.put(r, 7, f"Forecast {tr(forecast)}", "td", align="left")
    sh.put(r, 8, f"{pct(ratio(forecast, target))} target" if target else "Chưa có target", "td", align="left")

    # -- section 5: daily detail
    r += 2
    cols = DAILY_COLS[ch]
    sh.section(r, "5. CHI TIẾT P&L TỪNG NGÀY — MTD" + (" | PHÍ SÀN TÁCH CHI TIẾT" if market else ""), max(16, len(cols) + 1))
    r += 1
    sh.header(r, [f"CHI TIẾT P&L TỪNG NGÀY — {pk.mtd_label}"] + [c[0] for c in cols])
    for d in range(1, pk.days_in_month + 1):
        r += 1
        rec = by_day.get(d)
        day_dt = dt.datetime(pk.date.year, pk.date.month, d)
        sh.put(r, 1, day_dt, "td", DATE, align="left")
        for i, spec in enumerate(cols):
            fmt = spec[2] if len(spec) > 2 else NUM
            sh.put(r, 2 + i, f(rec.get(spec[1])) if rec else None, "td", fmt)
    r += 1
    sh.put(r, 1, f"{pk.mtd_label}", "total", align="left")
    for i, spec in enumerate(cols):
        fmt = spec[2] if len(spec) > 2 else NUM
        sh.put(r, 2 + i, f(mcur.get(spec[1])), "total", fmt)

    n = 6
    if ch == "NHANH":
        r += 2
        r = nhanh_leaf_block(sh, pk, r, n)
        n += 1
    r += 2
    r = top20_block(sh, pk, ch, r, n)
    n += 1
    if ch in ("GT", "MT"):
        r += 2
        r = customer_block(sh, pk, ch, r, n)
        n += 1
    if ch == "GT":
        r += 2
        r = nv001_block(sh, pk, r, n)
        if pk.p.get("gt_picare_v4_7_9"):
            r += 2
            picare_block(sh, pk, r, n + 1)
    return sh


def cost_panel(sh: Sheet, pk: Pkg, ch: str, mcur: Mapping[str, Any], tg: Mapping[str, Any], top: int):
    """Right-hand panel J:P next to the day P&L (marketplaces)."""
    st_hdr = colored("th", sh.hdr)
    sh.band(top, 10, 16, "CHỈ SỐ ĐIỀU HÀNH", st_hdr)
    mprev = pk.mtd(ch, "prev")
    target = f(tg.get("monthly_target_net_sales"))
    forecast = f(tg.get("forecast_month_end_net_sales"))
    lines = [f"Net Sales MTD {tr(mcur['net_sales'])} | vs {pk.prev_mtd_label} {pct(growth(mcur['net_sales'], mprev['net_sales']) or 0, True)}",
             f"CM2 MTD {tr(mcur['cm2'])} | %CM2 {pct(mcur['cm2_margin'])}" + (" (sau Campaign)" if ch == CAMPAIGN_CHANNEL else ""),
             f"Ads/DT {pct(ratio(mcur['ads_total'], mcur['net_sales']))} | Hủy {pct(mcur.get('cancellation_rate'))}",
             f"Forecast {tr(forecast)} | {pct(ratio(forecast, target))} target" if target else f"Forecast {tr(forecast)}"]
    for i, text in enumerate(lines, 1):
        sh.band(top + i, 10, 16, text, "note")
    r = top + 6
    sh.band(r, 10, 16, "CƠ CẤU CHI PHÍ MTD — CHI TIẾT", st_hdr)
    r += 1
    for c1, c2, text in ((10, 11, "Nhóm chi phí"), (12, 13, "Giá trị"), (14, 14, "% DT thuần"), (15, 16, "Theo dõi")):
        sh.band(r, c1, c2, text, st_hdr)
    for label, key in COST_PANEL[ch]:
        r += 1
        value = f(mcur.get(key))
        note = "Theo dõi"
        if key == "campaign_alloc":
            note = f"Phân bổ quản trị {pk.campaign.monthly(pk.date):,.0f}đ / {pk.days_in_month} ngày; ngoài Ads và phí sàn"
        sh.band(r, 10, 11, label, "td")
        sh.band(r, 12, 13, value, "td", NUM)
        sh.put(r, 14, ratio(value, mcur["net_sales"]), "td", PCT)
        sh.band(r, 15, 16, note, "td_small")


def nhanh_leaf_block(sh: Sheet, pk: Pkg, r: int, n: int) -> int:
    p = pk.p
    sh.section(r, f"{n}. CHI TIẾT LŨY KẾ THEO KÊNH NHỎ — MTD")
    r += 1
    sh.header(r, ["Kênh nhỏ", "Net Sales MTD", "% DT Nhanh", "Đơn", "Tỷ lệ hủy", "COGS bán", "COGS quà", "GM1", "Đóng gói", "Logistics", "CM1",
                  "Ads Total", "Ads/DT", "CM2", "%CM2"])
    leaf_map = p.get("nhanh_leaf_channel_map") or {}
    parent = pk.mtd("NHANH", "cur")
    for key in p.get("nhanh_leaf_visible_channels_mtd") or []:
        leaf = leaf_map.get(key) or {}
        m = leaf.get("mtd") or {}
        r += 1
        sh.put(r, 1, leaf.get("display_name") or key, "td", align="left")
        vals = [(m.get("net_sales"), NUM), (ratio(m.get("net_sales"), parent["net_sales"]), PCT), (m.get("orders"), INT),
                (m.get("cancellation_rate"), PCT), (m.get("sold_cogs"), NUM), (m.get("gift_cogs"), NUM), (m.get("gm1"), NUM),
                (m.get("packaging_cost"), NUM), (m.get("logistics_order_cost"), NUM), (m.get("cm1"), NUM), (m.get("ads_total"), NUM),
                (ratio(m.get("ads_total"), m.get("net_sales")), PCT), (m.get("cm2"), NUM), (ratio(m.get("cm2"), m.get("net_sales")), PCT)]
        for i, (v, fmt) in enumerate(vals):
            sh.put(r, 2 + i, f(v), "td", fmt)
    rec = (p.get("nhanh_reconciliation_v4_7_7") or {}).get("mtd") or {}
    r += 2
    sh.band(r, 1, 15, f"Reconciliation MTD: {rec.get('status', 'N/A')} | Parent Net Sales {tr(rec.get('parent_net_sales_actual'))} | "
                      f"Mapped {tr(rec.get('mapped_leaf_net_sales'))}", "note")
    r += 1
    sh.band(r, 1, 15, f"Coverage {pct(rec.get('mapped_coverage_pct'))} | Gap {f(rec.get('reconciliation_gap')):,.0f} đ | Company dùng parent NHANH ACTUAL", "note")
    hidden = p.get("nhanh_leaf_hidden_zero_sales_channels") or []
    if hidden:
        r += 1
        sh.band(r, 1, 15, "Hidden zero-sales leaf: " + ", ".join(hidden), "note")
    return r


def top20_rows_ok(row: Mapping[str, Any], field: str) -> Any:
    v = row.get(field)
    if field == "earliest_expiry_date":
        return as_datetime(v)
    if field in ("sku", "primary_ean", "product_name", "mapping_resolution_status"):
        return None if v in (None, "") else str(v)
    if field == "rank_by_sold_qty":
        return int(f(v))
    return None if v is None else float(v)


def top20_block(sh: Sheet, pk: Pkg, ch: str, r: int, n: int) -> int:
    sh.section(r, f"{n}. TOP 20 SKU BÁN CHẠY — SL BÁN, KM & TỒN HIỆN TẠI")
    r += 1
    sh.header(r, [c[0] for c in TOP20_COLUMNS])
    rows = list(((pk.p.get("reporting_top_20_sku_by_channel_v4_7_5") or {}).get(ch)) or [])
    first = r + 1
    for row in rows:
        r += 1
        for i, (_h, field, fmt) in enumerate(TOP20_COLUMNS, 1):
            v = top20_rows_ok(row, field)
            sh.put(r, i, v, "td_small", fmt, align="left" if field in ("product_name", "sku", "primary_ean", "mapping_resolution_status") else None)
        sh.ws.row_dimensions[r].height = 30
    if rows:
        sh.ws.conditional_formatting.add(f"K{first}:K{r}", DataBarRule(start_type="min", end_type="max", color="63BE7B"))
    else:
        r += 1
        sh.band(r, 1, 14, "Không có SKU bán trong kỳ.", "note")
    return r


def customer_block(sh: Sheet, pk: Pkg, ch: str, r: int, n: int) -> int:
    title = ("TOÀN BỘ KHÁCH HÀNG MTD — NGUỒN GT GỐC (BAO GỒM NV001, KHÔNG GỒM PICARE)" if ch == "GT"
             else "TOÀN BỘ KHÁCH HÀNG PHÁT SINH TRONG THÁNG — MTD")
    sh.section(r, f"{n}. {title}")
    r += 1
    sh.header(r, ["Hạng", "Mã KH", "Tên khách hàng", "Số chứng từ MTD", "SL bán", "SL khuyến mại", "SL trả", "Gross Sales MTD", "Net Sales MTD",
                  "Net Sales cùng kỳ tháng trước", "Tăng trưởng", "Ngày mua đầu tiên", "Ngày mua gần nhất"], color=C_NAVY)
    rows = ((pk.p.get("mtgt_customer_mtd_all") or {}).get("by_channel") or {}).get(ch) or []
    if ch == "GT":
        picare_codes = {str(c) for c in (pk.p.get("gt_picare_v4_7_9") or {}).get("customer_codes_mtd") or []}
        rows = [dict(x, rank_by_net_sales_mtd=i) for i, x in enumerate((x for x in rows if str(x.get("customer_code") or "") not in picare_codes), 1)]
    for row in rows:
        r += 1
        vals = [(int(f(row.get("rank_by_net_sales_mtd"))), INT), (row.get("customer_code"), TEXT), (row.get("customer_name"), None),
                (f(row.get("documents_mtd")), NUM), (f(row.get("qty_sale_mtd")), NUM), (f(row.get("qty_gift_mtd")), NUM),
                (f(row.get("qty_return_mtd")), NUM), (f(row.get("gross_sales_mtd")), NUM), (f(row.get("net_sales_mtd")), NUM),
                (f(row.get("net_sales_prev_mtd_same_period")), NUM),
                (row.get("net_sales_delta_pct") if row.get("comparison_available") else None, PCT),
                (as_datetime(row.get("first_purchase_date")), DATE), (as_datetime(row.get("last_purchase_date")), DATE)]
        for i, (v, fmt) in enumerate(vals, 1):
            sh.put(r, i, v, "td_small", fmt, align="left" if i in (2, 3) else None)
    if not rows:
        r += 1
        sh.band(r, 1, 13, "Không có khách hàng phát sinh trong kỳ.", "note")
    return r


def nv001_block(sh: Sheet, pk: Pkg, r: int, n: int) -> int:
    g = pk.p.get("gt_special_employee_v4_7_5") or {}
    cm = g.get("current_mtd") or {}
    sh.section(r, f"{n}. GT_NV001 — THEO DÕI RIÊNG (KHÔNG GỘP VÀO GT HIỂN THỊ)")
    r += 1
    sh.header(r, ["Mã NV", "Nhân viên", "Đơn/chứng từ MTD", "Gross Sales MTD", "Net Sales MTD", "COGS", "GM1", "Logistics", "Ads", "CM2", "%CM2"], color="44546A")
    r += 1
    vals = [(g.get("employee_code"), None), (g.get("employee_name"), None), (f(cm.get("orders")), NUM), (f(cm.get("gross_sales")), NUM), (f(cm.get("net_sales")), NUM), (f(cm.get("cogs_total")), NUM), (f(cm.get("gm1")), NUM),
            (f(cm.get("logistics_order_cost")), NUM), (f(cm.get("ads_total")), NUM), (f(cm.get("cm2")), NUM), (ratio(cm.get("cm2"), cm.get("net_sales")), PCT)]
    for i, (v, fmt) in enumerate(vals, 1):
        sh.put(r, i, v, "td_small", fmt, align="left" if i <= 2 else None)
    r += 1
    sh.band(r, 1, 11, f"{g.get('display_name') or 'GT_NV001'} / {g.get('employee_name')}: MTD Net Sales {tr(cm.get('net_sales'))}, "
                      f"CM2 {tr(cm.get('cm2'))}; tách khỏi KPI GT hiển thị, vẫn tính trong tổng công ty.", "note")
    return r


def picare_block(sh: Sheet, pk: Pkg, r: int, n: int) -> int:
    g = pk.p.get("gt_picare_v4_7_9")
    sh.section(r, f"{n}. GT_PICARE — PICARE / LONG CHÂU THEO DÕI RIÊNG (KHÔNG THUỘC GT)")
    if not g:
        r += 1
        sh.band(r, 1, 11, "Package không có khối gt_picare_v4_7_9.", "note")
        return r
    cm, cd = pk.mtd(PICARE, "cur"), pk.day(PICARE, "cur") or {}
    r += 1
    sh.header(r, ["Kỳ", "Đơn/chứng từ", "Gross Sales", "Net Sales", "COGS", "GM1", "Logistics 2%", "Backoffice 15%", "Ads", "CM2", "%CM2"], color="44546A")
    for label, m in ((dmy(pk.date), cd), (pk.mtd_label, cm)):
        r += 1
        vals = [(label, None), (f(m.get("orders")), NUM), (f(m.get("gross_sales")), NUM), (f(m.get("net_sales")), NUM), (f(m.get("cogs_total")), NUM),
                (f(m.get("gm1")), NUM), (f(m.get("logistics_order_cost")), NUM), (f(m.get("backoffice_cost")), NUM), (f(m.get("ads_total")), NUM),
                (f(m.get("cm2")), NUM), (ratio(m.get("cm2"), m.get("net_sales")), PCT)]
        for i, (v, fmt) in enumerate(vals, 1):
            sh.put(r, i, v, "td_small", fmt, align="left" if i == 1 else None)
    r += 1
    sh.header(r, ["Hạng", "Mã KH", "Tên khách hàng", "Số chứng từ MTD", "SL bán", "SL khuyến mại", "SL trả", "Gross Sales MTD", "Net Sales MTD",
                  "Net Sales cùng kỳ tháng trước", "Tăng trưởng", "Ngày mua đầu tiên", "Ngày mua gần nhất"], color=C_NAVY)
    rows = g.get("customers_mtd") or []
    for row in rows:
        r += 1
        vals = [(int(f(row.get("rank_by_net_sales_mtd"))), INT), (row.get("customer_code"), TEXT), (row.get("customer_name"), None),
                (f(row.get("documents")), NUM), (f(row.get("qty_sale")), NUM), (f(row.get("qty_gift")), NUM), (f(row.get("qty_return")), NUM),
                (f(row.get("gross_sales")), NUM), (f(row.get("net_sales")), NUM), (f(row.get("net_sales_prev_mtd_same_period")), NUM),
                (row.get("net_sales_delta_pct") if row.get("comparison_available") else None, PCT),
                (as_datetime(row.get("first_purchase_date")), DATE), (as_datetime(row.get("last_purchase_date")), DATE)]
        for i, (v, fmt) in enumerate(vals, 1):
            sh.put(r, i, v, "td_small", fmt, align="left" if i in (2, 3) else None)
    if not rows:
        r += 1
        sh.band(r, 1, 13, "Không có khách hàng Picare phát sinh trong kỳ.", "note")
    r += 1
    sh.band(r, 1, 13, f"GT_PICARE: MTD Net Sales {tr(cm.get('net_sales'))}, CM2 {tr(cm.get('cm2'))} (trong đó qua NV001 {tr(g.get('current_mtd_from_nv001'))}). "
                      "Chi phí như GT_NV001 (2% logistics + 15% backoffice, không ads), không target; tách khỏi GT và GT_NV001, vẫn tính trong tổng công ty.",
            "note", height=24)
    return r


# ---------------------------------------------------------------- overview sheet
def overview_sheet(wb, pk: Pkg):
    ws = wb.create_sheet("00_Tong_quan")
    sh = Sheet(ws, C_NAVY)
    sh.widths({"A": 16, "B": 18, "C": 40, **{get_column_letter(i): 13 for i in range(4, 17)}})
    banner(sh, pk, "CEO DAILY CONTROL TOWER", "Executive view — Doanh số, CM2, Target, Ads, hủy đơn và hàng bán chạy")
    cur, mcur, mprev, tg = pk.day("TOTAL", "cur"), pk.mtd("TOTAL", "cur"), pk.mtd("TOTAL", "prev"), pk.target("TOTAL")
    target = f(tg.get("monthly_target_net_sales"))
    forecast = f(tg.get("forecast_month_end_net_sales"))
    src = f"Nguồn: {pk.path.name}"
    sh.section(6, "1. KPI ĐIỀU HÀNH — TẬP TRUNG DOANH SỐ, CM2 & TARGET")
    kpi_grid(sh, 7, [
        ("NET SALES NGÀY", f(cur["net_sales"]), NUM_KPI, f"Net Sales {tr(cur['net_sales'])} | {dmy(pk.date)}", f"{src}\nreporting_daily_summary_v4_7_5.current.net_sales"),
        ("CM2 NGÀY", f(cur["cm2"]), NUM_KPI, f"%CM2 ngày {pct(cur['cm2_margin'])} | trừ Campaign Shopee {tr(cur['campaign_alloc'])}",
         f"{src}\nreporting_daily_summary_v4_7_5.current.cm2 {cur['cm2_before_campaign']:,.0f} − Campaign {cur['campaign_alloc']:,.0f}"),
        ("ADS / DOANH THU NGÀY", ratio(cur["ads_total"], cur["net_sales"]), PCT, f"Ads ngày {tr(cur['ads_total'])}", None),
        ("TỶ LỆ HỦY ĐƠN NGÀY", f(cur.get("cancellation_rate")), PCT, f"Hủy ngày {pct(cur.get('cancellation_rate'))}", None),
    ])
    kpi_grid(sh, 11, [
        ("DOANH SỐ LŨY KẾ", f(mcur["net_sales"]), NUM_KPI, pk.mtd_label, f"{src}\nreporting_mtd_pnl_comparison_total_v4_7_5.current_mtd.net_sales"),
        ("CHỈ TIÊU THÁNG", target, NUM_KPI, f"vs {pk.prev_mtd_label} {pct(growth(mcur['net_sales'], mprev['net_sales']) or 0, True)}",
         f"{src}\nreporting_target_progress_v4_7_5.total.monthly_target_net_sales"),
        ("% THỰC HIỆN TARGET", ratio(mcur["net_sales"], target), PCT, f"Target Net Sales {pk.month_label}", None),
        ("CÒN THIẾU TARGET", f(tg.get("remaining_target_net_sales")), NUM_KPI, f"Còn {tr(tg.get('remaining_target_net_sales'))} | {pk.days_left} ngày", None),
    ])
    kpi_grid(sh, 15, [
        ("DỰ BÁO CUỐI THÁNG", forecast, NUM_KPI, f"Actual/run-rate {tr(ratio(mcur['net_sales'], pk.days_elapsed))} / ngày",
         f"{src}\nreporting_target_progress_v4_7_5.total.forecast_month_end_net_sales"),
        ("DỰ BÁO / TARGET", ratio(forecast, target), PCT, f"Forecast/Target {pct(ratio(forecast, target))} | gap {tr(forecast - target, True)}", None),
        ("CM2 LŨY KẾ", f(mcur["cm2"]), NUM_KPI, f"%CM2 MTD {pct(mcur['cm2_margin'])} | đã trừ Campaign Shopee",
         f"{src}\nreporting_mtd_pnl_comparison_total_v4_7_5.current_mtd.cm2 {mcur['cm2_before_campaign']:,.0f} − Campaign MTD {mcur['campaign_alloc']:,.0f}"),
        ("ADS / DT MTD", ratio(mcur["ads_total"], mcur["net_sales"]), PCT, f"Ads/DT MTD {pct(ratio(mcur['ads_total'], mcur['net_sales']))}", None),
    ])

    # -- channel scorecard data (also feeds the charts)
    has_picare = bool(pk.p.get("gt_picare_v4_7_9"))  # packages built before 2026-12-04 have no GT_PICARE
    split = [NV001] + ([PICARE] if has_picare else [])
    day = {c: pk.day(c, "cur") for c in CHANNELS + split}
    mtd = {c: pk.mtd(c, "cur") for c in CHANNELS + split}
    tgt = {c: pk.target(c) for c in CHANNELS + split}

    sh.section(19, "2. BIỂU ĐỒ ĐIỀU HÀNH — XU HƯỚNG, TARGET, CM2 & RỦI RO")
    trend = {int(t.get("day_no") or 0): t for t in pk.p.get("monthly_total_sales_trend_current_vs_previous") or []}
    rows = []
    for d in range(1, pk.days_in_month + 1):
        t = trend.get(d) or {}
        rows.append([f"{d:02d}/{pk.date.month:02d}", f(t["current_net_sales"]) if t and d <= pk.date.day else None,
                     f(t["previous_net_sales"]) if t else None])
    h1 = 200
    a, b = helper_table(sh, h1, ["Ngày", f"{pk.date.month:02d}/{pk.date.year}", f"{pk.prev_start.month:02d}/{pk.prev_start.year}"], rows, [TEXT, NUM, NUM])
    span = f"{pk.cur_start.day:02d}-{ddmm(pk.cur_end)}"
    add_line(sh, "A20", f"Net Sales từng ngày — {span} vs {pk.prev_mtd_label}", h1, a, b, [HELPER_COL + 1, HELPER_COL + 2], [C_NAVY, C_PREV], 18.5)
    h2 = h1 + pk.days_in_month + 3
    a2, b2 = helper_table(sh, h2, ["Kênh", "% thực hiện Target", "CM2 MTD sau Campaign", "Ads / DT MTD", "Hủy MTD"],
                          [[c, ratio(mtd[c]["net_sales"], tgt[c].get("monthly_target_net_sales")), f(mtd[c]["cm2"]),
                            ratio(mtd[c]["ads_total"], mtd[c]["net_sales"]), f(mtd[c].get("cancellation_rate"))] for c in CHANNELS],
                          [TEXT, PCT, NUM, PCT, PCT])
    add_bar(sh, "F20", f"Tiến độ target tháng {pk.date.month} — % thực hiện", h2, a2, b2, [HELPER_COL + 1], [C_NAVY], 21, horizontal=True, y_fmt="0%")
    add_bar(sh, "A34", "CM2 MTD theo kênh (Shopee sau Campaign)", h2, a2, b2, [HELPER_COL + 2], [C_CM2], 18.5)
    add_bar(sh, "F34", "Ads/Doanh thu & tỷ lệ hủy MTD", h2, a2, b2, [HELPER_COL + 3, HELPER_COL + 4], [C_ADS, C_CANCEL], 21, y_fmt="0%")

    # -- section 3: scorecard
    r = 50
    sh.section(r, "3. SCORECARD KÊNH — TARGET, CM2, ADS & HỦY ĐƠN")
    r += 1
    sh.header(r, ["Kênh", "Net Sales ngày", "CM2 ngày", "%CM2 ngày", "Ads/DT ngày", "Hủy ngày", "Net Sales MTD", "Target tháng", "% thực hiện",
                  "CM2 MTD", "%CM2 MTD", "Ads/DT MTD", "Hủy MTD", "Forecast Net Sales", "Forecast/Target"])
    fmts = [NUM, NUM, PCT, PCT, PCT, NUM, NUM, PCT, NUM, PCT, PCT, PCT, NUM, PCT]

    def score_row(rr: int, label: str, d: Mapping[str, Any], m: Mapping[str, Any], t: Mapping[str, Any], style: str = "td",
                  target_v: Optional[float] = None, forecast_v: Optional[float] = None):
        tv = f(t.get("monthly_target_net_sales")) if target_v is None else target_v
        fv = f(t.get("forecast_month_end_net_sales")) if forecast_v is None else forecast_v
        vals = [f(d["net_sales"]), f(d["cm2"]), ratio(d["cm2"], d["net_sales"]), ratio(d["ads_total"], d["net_sales"]), f(d.get("cancellation_rate")),
                f(m["net_sales"]), tv, ratio(m["net_sales"], tv), f(m["cm2"]), ratio(m["cm2"], m["net_sales"]), ratio(m["ads_total"], m["net_sales"]),
                f(m.get("cancellation_rate")), fv, ratio(fv, tv)]
        sh.put(rr, 1, label, style, align="left", bold=style == "total")
        for i, v in enumerate(vals):
            sh.put(rr, 2 + i, v, style, fmts[i])

    first = r + 1
    for c in CHANNELS:
        r += 1
        score_row(r, c, day[c], mtd[c], tgt[c])
    bar_last = r
    r += 1
    ed, em = pk.ecom([day[c] for c in ECOM]), pk.ecom([mtd[c] for c in ECOM])
    score_row(r, "Tổng Ecom", ed, em, {}, "total", sum(f(tgt[c].get("monthly_target_net_sales")) for c in ECOM),
              sum(f(tgt[c].get("forecast_month_end_net_sales")) for c in ECOM))
    r += 1
    score_row(r, NV001 + " (tách khỏi GT)", day[NV001], mtd[NV001], tgt[NV001])
    r += 1
    if has_picare:
        score_row(r, PICARE + " (tách khỏi GT)", day[PICARE], mtd[PICARE], tgt[PICARE])
        r += 1
    score_row(r, "Total toàn kênh", cur, mcur, tg, "total")
    sh.ws.conditional_formatting.add(f"I{first}:I{bar_last}", DataBarRule(start_type="num", start_value=0, end_type="num", end_value=1.2, color="5B9BD5"))
    r += 1
    sh.band(r, 1, 15, f"{', '.join(split)} tách khỏi GT; Total toàn kênh = GT + {' + '.join(split)} + MT + Ecom | NHANH parent-leaf "
                      f"{((pk.p.get('nhanh_reconciliation_v4_7_7') or {}).get('mtd') or {}).get('status', 'N/A')} | Campaign Shopee: ASSUMPTION quản trị | {pk.path.name}",
            "note", height=24)

    # -- section 4: decision board
    r += 2
    sh.section(r, "4. CEO DECISION BOARD — ĐIỂM CẦN HÀNH ĐỘNG")
    conflicts = len(((pk.p.get("open_conflicts_v4_7_9") or {}).get("conflicts")) or [])
    ch_mtd = " | ".join(f"{c} {tr(mtd[c]['net_sales'])}" for c in CHANNELS)
    split_mtd = ", ".join(f"{c} {tr(mtd[c]['net_sales'])}" for c in split)
    board = [
        ("TARGET", f"{pk.mtd_label} đạt {pct(ratio(mcur['net_sales'], target))} target; còn {pk.days_left} ngày, cần "
                   f"{tr(tg.get('required_daily_net_sales_remaining'))}/ngày để đạt {target / 1e9:,.2f} tỷ."),
        ("TĂNG TRƯỞNG", f"Net Sales MTD {tr(mcur['net_sales'])}; so cùng kỳ {pk.prev_mtd_label} {pct(growth(mcur['net_sales'], mprev['net_sales']) or 0, True)}."),
        ("TARGET KÊNH", f"{ch_mtd} | {split_mtd} tách riêng."),
        ("CM2", f"CM2 sau Campaign Shopee: {tr(mcur['cm2'])} MTD; {tr(cur['cm2'])} trong ngày; Campaign phân bổ {tr(mcur['campaign_alloc'])} MTD."),
        ("ADS", f"Ads MTD {tr(mcur['ads_total'])} = {pct(ratio(mcur['ads_total'], mcur['net_sales']))} Net Sales (không cộng Campaign Shopee phân bổ)."),
        ("HỦY ĐƠN", f"Tỷ lệ hủy MTD {pct(mcur.get('cancellation_rate'))} | can_send = {str(pk.can_send).lower()} ({pk.dq_status})"
                    + (f"; {conflicts} xung đột CFO/Accounting cần xác nhận." if conflicts else ".")),
    ]
    for label, text in board:
        r += 1
        sh.band(r, 1, 2, label, colored("kpi_label", C_NAVY))
        sh.band(r, 3, 16, text, "note", height=22)

    # -- section 5: company Top20
    r += 2
    sh.section(r, "5. TOP 20 HÀNG BÁN CHẠY TOÀN CÔNG TY — XẾP HẠNG THEO SL BÁN MTD")
    r += 1
    sh.header(r, ["Hạng", "SKU/EAN", "Tên sản phẩm", "Bán ngày", "Bán MTD", "KM ngày", "KM MTD", "Tổng đẩy MTD", "Tồn tổng", "Bán MTD/Tồn",
                  "HSD sớm nhất", "Mapping"], color=C_TOP20_HDR)
    # Same ranking rule as the channel Top20 (build_ceo_daily_pnl_package_v4_7_5._build_top20_from_summary).
    comp = sorted((x for x in pk.p.get("reporting_company_sku_inventory_summary_v4_7_5") or [] if f(x.get("sold_qty_mtd")) > 0),
                  key=lambda x: (-f(x.get("sold_qty_mtd")), -f(x.get("total_push_qty_mtd")), str(x.get("canonical_sku") or x.get("source_skus") or "")))[:20]
    first = r + 1
    for i, row in enumerate(comp, 1):
        r += 1
        code = row.get("canonical_sku") or (row.get("source_skus") or [None])[0]
        stock = row.get("current_stock_qty")
        vals = [(i, INT), (code, TEXT), (row.get("product_name"), None), (f(row.get("sold_qty_day")), NUM), (f(row.get("sold_qty_mtd")), NUM),
                (f(row.get("gift_qty_day")), NUM), (f(row.get("gift_qty_mtd")), NUM), (f(row.get("total_push_qty_mtd")), NUM),
                (None if stock is None else f(stock), "#,##0"), (ratio(row.get("sold_qty_mtd"), stock) if stock else None, "0.00%"),
                (as_datetime(row.get("earliest_expiry_date")), DATE), (row.get("inventory_link_status") or row.get("mapping_resolution_status"), None)]
        for c, (v, fmt) in enumerate(vals, 1):
            sh.put(r, c, v, "td_small", fmt, align="left" if c in (2, 3, 12) else None)
        if row.get("is_composite_sku"):
            ws.cell(r, 9).comment = Comment("SKU combo: không quy thành một EAN hay tồn kho đơn lẻ.", "HH CEO renderer")
        ws.row_dimensions[r].height = 30
    if comp:
        sh.ws.conditional_formatting.add(f"J{first}:J{r}", DataBarRule(start_type="min", end_type="max", color="63BE7B"))
    return sh


# ---------------------------------------------------------------- inventory sheet
def inventory_sheet(wb, pk: Pkg):
    ws = wb.create_sheet("06_Ton_kho_Can_date")
    sh = Sheet(ws, C_NAVY)
    sh.widths({"A": 12, "B": 24, "C": 17, "D": 15, "E": 44, "F": 30, "G": 13, "H": 13, "I": 16, "J": 13, "K": 13, "L": 14, "M": 13, "N": 15,
               "O": 13, "P": 34, "Q": 38})
    alerts = pk.p.get("inventory_expiry_alert_skus") or {}
    snap = alerts.get("inventory_snapshot_date") or (pk.p.get("inventory") or {}).get("snapshot_date")
    for r in (1, 2):
        for c in range(1, 18):
            sh.put(r, c, "HOÀNG HÀ DISTRIBUTION | CẢNH BÁO TỒN KHO THEO HSD" if (r, c) == (1, 1) else None, "title")
    ws.merge_cells("A1:Q2")
    sh.band(3, 1, 17, f"Tách riêng tồn kho HN và HCM | Chỉ hiển thị cảnh báo từ nguồn | Snapshot {snap}", "subtitle")
    sh.band(4, 1, 17, pk.header_line, "meta", comment=pk.source_note)
    for r, h in ((1, 24.95), (2, 24.95), (3, 21.95), (4, 18)):
        ws.row_dimensions[r].height = h
    sh.section(6, "1. CẢNH BÁO TỒN KHO THEO HSD — HN / HCM TÁCH RIÊNG", 17)
    sh.header(7, ["Mức cảnh báo", "Loại cảnh báo", "SKU", "EAN", "Tên sản phẩm", "Lot/HSD cảnh báo", "HSD", "Số ngày còn lại", "Tồn cảnh báo HN",
                  "Tồn cảnh báo HCM", "Tổng SL cảnh báo", "Tổng tồn HN", "Tổng tồn HCM", "Tổng tồn SKU", "Tỷ lệ bị ảnh hưởng", "Lý do cảnh báo",
                  "Hành động đề xuất"], color=C_NAVY)
    ws.freeze_panes = "A8"
    rows = alerts.get("rows") or []
    r = 7
    counts: Dict[str, int] = {}
    for a in rows:
        r += 1
        pr = str(a.get("priority") or "")
        counts[pr] = counts.get(pr, 0) + 1
        wh = a.get("stock_by_warehouse_at_alert_expiry_date") or {}
        affected = None if a.get("affected_qty") is None else f(a.get("affected_qty"))
        stock = f(a.get("current_stock_qty"))
        vals = [(pr, None), (a.get("alert_type"), None), (a.get("sku"), TEXT), (a.get("ean"), TEXT), (a.get("product_name"), None),
                (", ".join(a.get("lot_nos_at_alert_expiry_date") or []), None), (as_datetime(a.get("earliest_expiry_date")), DATE),
                (f(a.get("days_to_expiry")) if a.get("days_to_expiry") is not None else None, NUM), (f(wh.get("HN")), NUM), (f(wh.get("HCM")), NUM),
                (affected, NUM), (f(a.get("stock_hn")), NUM), (f(a.get("stock_hcm")), NUM), (stock, NUM),
                (ratio(affected, stock) if (stock and affected is not None) else None, PCT), (a.get("reason"), None),
                (a.get("suggested_action"), None)]
        for c, (v, fmt) in enumerate(vals, 1):
            cell = sh.put(r, c, v, "alert", fmt)
            if c == 1:
                cell.font = Font(name="Calibri", size=9, bold=True, color="B91C1C" if pr == "P1" else "9A6700")
        ws.row_dimensions[r].height = 39.95
    if not rows:
        r += 1
        sh.band(r, 1, 17, "Không có cảnh báo tồn kho/HSD từ nguồn.", "note")
    r += 1
    summary = ", ".join(f"{k} {v}" for k, v in sorted(counts.items()))
    sh.band(r, 1, 17, f"{len(rows)} cảnh báo tồn/HSD | Snapshot {snap} | {summary} | can_send={str(pk.can_send).lower()} ({pk.dq_status})", "note", height=24)
    return sh


# ---------------------------------------------------------------- main
def default_package(date: str) -> Path:
    return ROOT / "outbox" / "packages" / f"ceo_daily_pnl_package_v4_7_9_{date}.json"


def default_output(date: str) -> Path:
    d = dt.date.fromisoformat(date)
    return ROOT / "outbox" / "reports" / f"Báo cáo ngày {d.strftime('%d-%m-%Y')}.xlsx"


def supersede(out_path: Path) -> Path:
    """Move an existing workbook aside (it may already have been e-mailed) instead of overwriting it."""
    archive = out_path.parent / "_superseded"
    archive.mkdir(parents=True, exist_ok=True)
    stamp = dt.datetime.fromtimestamp(out_path.stat().st_mtime).strftime("%Y%m%d_%H%M%S")
    target = archive / f"{out_path.stem}__{stamp}{out_path.suffix}"
    n = 1
    while target.exists():
        target = archive / f"{out_path.stem}__{stamp}_{n}{out_path.suffix}"
        n += 1
    os.replace(out_path, target)
    return target


def render(package_path: Path, out_path: Path, campaign_path: Path, expected_date: Optional[str] = None,
           overwrite: bool = False) -> Dict[str, Any]:
    package = json.loads(package_path.read_text(encoding="utf-8"))
    pk = Pkg(package, package_path, Campaign.load(campaign_path))
    if expected_date and pk.date.isoformat() != expected_date:
        raise RenderError(f"package report_date {pk.date.isoformat()} != --date {expected_date}")
    if out_path.exists() and not overwrite:
        raise RenderError(f"output already exists (it may already have been e-mailed): {out_path}. "
                          f"Use --overwrite to move it to {out_path.parent / '_superseded'} and render again.")
    wb = openpyxl.Workbook()
    wb.remove(wb.active)
    overview_sheet(wb, pk)
    for name in SHEET_ORDER[1:6]:
        channel_sheet(wb, pk, name)
    inventory_sheet(wb, pk)
    if wb.sheetnames != SHEET_ORDER:
        raise RenderError(f"sheet order {wb.sheetnames} != {SHEET_ORDER}")
    wb.properties.title = f"Báo cáo ngày {dmy(pk.date)}"
    wb.properties.creator = "HH LPM ETL"
    out_path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=".render_", suffix=".xlsx", dir=str(out_path.parent))
    os.close(fd)
    superseded = None
    try:
        wb.save(tmp)
        if out_path.exists():
            superseded = supersede(out_path)
        os.replace(tmp, out_path)
    finally:
        if os.path.exists(tmp):
            os.remove(tmp)
    total_day, total_mtd = pk.day("TOTAL", "cur"), pk.mtd("TOTAL", "cur")
    return {"out": str(out_path), "superseded": str(superseded) if superseded else None,
            "report_date": pk.date.isoformat(), "can_send": pk.can_send, "dq_status": pk.dq_status,
            "net_sales_day": f(total_day["net_sales"]), "cm2_day": total_day["cm2"], "net_sales_mtd": f(total_mtd["net_sales"]),
            "cm2_mtd": total_mtd["cm2"], "campaign_day": total_day["campaign_alloc"], "campaign_mtd": total_mtd["campaign_alloc"],
            "target": f(pk.target("TOTAL").get("monthly_target_net_sales"))}


def main(argv: Optional[Sequence[str]] = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--date", help="Report date YYYY-MM-DD (selects the canonical package and output name)")
    ap.add_argument("--package", help="Package JSON (default outbox/packages/ceo_daily_pnl_package_v4_7_9_<date>.json)")
    ap.add_argument("--out", help="Output xlsx (default outbox/reports/Báo cáo ngày DD-MM-YYYY.xlsx)")
    ap.add_argument("--campaign-config", default=str(ROOT / "config" / "shopee_campaign_allocation.csv"))
    ap.add_argument("--overwrite", action="store_true",
                    help="Replace an existing workbook; the old file is moved to <out dir>/_superseded/ first")
    args = ap.parse_args(argv)
    if not (args.date or args.package):
        ap.error("--date or --package is required")
    package_path = Path(args.package) if args.package else default_package(args.date)
    if not package_path.exists():
        print(f"RENDER FAIL: package not found: {package_path}", file=sys.stderr)
        return 2
    try:
        date = args.date or json.loads(package_path.read_text(encoding="utf-8"))["metadata"]["report_date"]
        out = Path(args.out) if args.out else default_output(date)
        info = render(package_path, out, Path(args.campaign_config), args.date, args.overwrite)
    except (RenderError, KeyError, ValueError) as exc:
        print(f"RENDER FAIL: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 2
    print(f"Rendered {info['out']}")
    if info["superseded"]:
        print(f"  previous workbook moved to {info['superseded']}")
    print(f"  report_date={info['report_date']} data_quality={info['dq_status']} can_send={info['can_send']}")
    print(f"  Net Sales ngày {info['net_sales_day']:,.0f} | CM2 ngày {info['cm2_day']:,.0f} (Campaign {info['campaign_day']:,.0f})")
    print(f"  Net Sales MTD {info['net_sales_mtd']:,.0f} / target {info['target']:,.0f} | CM2 MTD {info['cm2_mtd']:,.0f} (Campaign {info['campaign_mtd']:,.0f})")
    if not info["can_send"]:
        print("  WARNING: package data_quality.can_send=false — the sender will refuse this report.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
