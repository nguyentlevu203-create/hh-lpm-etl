#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Re-render the Top20 SKU blocks of a CEO Daily workbook from a v4.7.8 package.

Rewrites ONLY the Top20 block (columns A..N of the ranked rows) on sheets
01_GT, 02_MT, 03_Nhanh, 04_Shopee, 05_TikTok, following
``excel_render_contract.top20_source_v4_7_8`` of the package. Everything else
(charts, comments, drawings, other blocks, row heights/hidden rows, styles of
untouched cells) is copied byte-for-byte: the sheet XML is patched in place
instead of being round-tripped through openpyxl, which would drop the charts.

The template workbook is never modified; the result is written to --out.
Never sends email. Verify the output with
``validate_ceo_daily_pnl_package_v4_7_8.py <package> --xlsx <out>``.
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import re
import sys
import zipfile
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional, Tuple
from xml.etree import ElementTree as ET
from xml.sax.saxutils import escape

PACKAGE_VERSION_REQUIRED = "v4.7.8"
# v4.7.9 (Shopee gift hotfix) inherits the top20_source_v4_7_8 contract unchanged.
PACKAGE_VERSIONS_ACCEPTED = (PACKAGE_VERSION_REQUIRED, "v4.7.9")
CONTRACT_KEY = "top20_source_v4_7_8"
TOP20_TITLE_MARKER = "TOP 20 SKU BÁN CHẠY"
NS = "http://schemas.openxmlformats.org/spreadsheetml/2006/main"
REL_NS = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
BUILTIN_NUMFMT = {"#,##0": 3, "0.00%": 10}
EXCEL_EPOCH = dt.date(1899, 12, 30)
TEXT_FIELDS = {"sku", "primary_ean", "product_name", "mapping_resolution_status"}

_ROW_RE = re.compile(r'<row\b[^>]*?\br="(\d+)"[^>]*?(?:/>|>.*?</row>)', re.S)
_CELL_RE = re.compile(r'<c\b[^>]*?\br="([A-Z]+)(\d+)"[^>]*?(?:/>|>.*?</c>)', re.S)


class RenderError(RuntimeError):
    pass


def _col_letter(idx: int) -> str:
    out = ""
    while idx:
        idx, rem = divmod(idx - 1, 26)
        out = chr(65 + rem) + out
    return out


def _col_index(letters: str) -> int:
    n = 0
    for ch in letters:
        n = n * 26 + (ord(ch) - 64)
    return n


def _cell_text(cell_xml: str) -> Optional[str]:
    el = ET.fromstring(cell_xml.replace("<c ", f'<c xmlns="{NS}" ', 1))
    t = el.get("t")
    if t == "inlineStr":
        return "".join(x.text or "" for x in el.iter(f"{{{NS}}}t"))
    v = el.find(f"{{{NS}}}v")
    return None if v is None else v.text


def _attr(xml: str, name: str) -> Optional[str]:
    m = re.search(rf'\b{name}="([^"]*)"', xml.split(">", 1)[0])
    return m.group(1) if m else None


# ---------------------------------------------------------------------------
# styles.xml: clone cell formats with the contract number formats.
# ---------------------------------------------------------------------------
class StylePatcher:
    def __init__(self, xml: str):
        self.xml = xml
        self._cache: Dict[Tuple[int, int], int] = {}
        m = re.search(r'<cellXfs\b[^>]*>(.*?)</cellXfs>', xml, re.S)
        if not m:
            raise RenderError("styles.xml has no cellXfs")
        self._xfs = re.findall(r'<xf\b[^>]*?/>|<xf\b[^>]*?>.*?</xf>', m.group(1), re.S)
        self._new_xfs: List[str] = []
        self._numfmts: Dict[str, int] = {}
        nm = re.search(r'<numFmts\b[^>]*>(.*?)</numFmts>', xml, re.S)
        if nm:
            for el in re.findall(r'<numFmt\b[^>]*/>', nm.group(1)):
                fid = int(_attr(el, "numFmtId") or 0)
                code = (_attr(el, "formatCode") or "").replace("&quot;", '"').replace("&amp;", "&")
                self._numfmts[code] = fid
        self._new_numfmts: Dict[str, int] = {}

    def numfmt_id(self, code: str) -> int:
        if code in BUILTIN_NUMFMT:
            return BUILTIN_NUMFMT[code]
        if code in self._numfmts:
            return self._numfmts[code]
        if code not in self._new_numfmts:
            used = set(self._numfmts.values()) | set(self._new_numfmts.values())
            self._new_numfmts[code] = max(used | {163}) + 1
        return self._new_numfmts[code]

    def style_with_format(self, base_style: int, code: str) -> int:
        fid = self.numfmt_id(code)
        key = (base_style, fid)
        if key not in self._cache:
            base = self._xfs[base_style] if base_style < len(self._xfs) else '<xf numFmtId="0" fontId="0" fillId="0" borderId="0" xfId="0"/>'
            open_tag = re.match(r'<xf\b[^>]*?/?>', base).group(0)
            new_tag = re.sub(r'\s(numFmtId|applyNumberFormat)="[^"]*"', "", open_tag)
            new_tag = new_tag.replace("<xf", f'<xf numFmtId="{fid}" applyNumberFormat="1"', 1)
            self._new_xfs.append(new_tag + base[len(open_tag):])
            self._cache[key] = len(self._xfs) + len(self._new_xfs) - 1
        return self._cache[key]

    def render(self) -> str:
        xml = self.xml
        if self._new_numfmts:
            items = "".join(
                f'<numFmt numFmtId="{fid}" formatCode="{escape(code, {chr(34): "&quot;"})}"/>' for code, fid in self._new_numfmts.items()
            )
            nm = re.search(r'<numFmts\b[^>]*>(.*?)</numFmts>', xml, re.S)
            if nm:
                count = len(re.findall(r'<numFmt\b', nm.group(1))) + len(self._new_numfmts)
                new = f'<numFmts count="{count}">{nm.group(1)}{items}</numFmts>'
                xml = xml[:nm.start()] + new + xml[nm.end():]
            else:
                m = re.search(r'<styleSheet\b[^>]*>', xml)
                xml = xml[:m.end()] + f'<numFmts count="{len(self._new_numfmts)}">{items}</numFmts>' + xml[m.end():]
        if self._new_xfs:
            m = re.search(r'<cellXfs\b[^>]*>(.*?)</cellXfs>', xml, re.S)
            body = m.group(1) + "".join(self._new_xfs)
            xml = xml[:m.start()] + f'<cellXfs count="{len(self._xfs) + len(self._new_xfs)}">{body}</cellXfs>' + xml[m.end():]
        return xml


# ---------------------------------------------------------------------------
# Cell XML.
# ---------------------------------------------------------------------------
def _num(value: float) -> str:
    return str(int(value)) if float(value).is_integer() else repr(float(value))


def _cell_xml(ref: str, style: Optional[str], field: str, value: Any) -> str:
    s = f' s="{style}"' if style is not None else ""
    if value is None or value == "":
        return f'<c r="{ref}"{s}/>'
    if field == "earliest_expiry_date":
        serial = (dt.date.fromisoformat(str(value)[:10]) - EXCEL_EPOCH).days
        return f'<c r="{ref}"{s} t="n"><v>{serial}</v></c>'
    if field in TEXT_FIELDS:
        text = str(value)
        space = ' xml:space="preserve"' if text != text.strip() else ""
        return f'<c r="{ref}"{s} t="inlineStr"><is><t{space}>{escape(text)}</t></is></c>'
    if field == "rank_by_sold_qty":
        return f'<c r="{ref}"{s} t="n"><v>{int(float(value))}</v></c>'
    return f'<c r="{ref}"{s} t="n"><v>{_num(float(value))}</v></c>'


def _sheet_paths(zf: zipfile.ZipFile) -> Dict[str, str]:
    wb = ET.fromstring(zf.read("xl/workbook.xml"))
    rels = ET.fromstring(zf.read("xl/_rels/workbook.xml.rels"))
    targets = {r.get("Id"): r.get("Target") for r in rels}
    out: Dict[str, str] = {}
    for sh in wb.iter(f"{{{NS}}}sheet"):
        target = targets[sh.get(f"{{{REL_NS}}}id")]
        out[sh.get("name")] = target.lstrip("/") if target.startswith("/") else f"xl/{target}"
    return out


def patch_sheet(xml: str, rows: List[Mapping[str, Any]], columns: List[Mapping[str, Any]], styles: StylePatcher, sheet: str) -> Tuple[str, int]:
    row_spans = {int(m.group(1)): m for m in _ROW_RE.finditer(xml)}
    ncols = len(columns)

    def cells(row_xml: str) -> Dict[int, str]:
        return {_col_index(m.group(1)): m.group(0) for m in _CELL_RE.finditer(row_xml)}

    title = next((r for r in sorted(row_spans) if TOP20_TITLE_MARKER in (_cell_text(cells(row_spans[r].group(0)).get(1, '<c r="A1"/>')) or "")), None)
    if title is None:
        raise RenderError(f"{sheet}: Top20 title not found")
    header = title + 1
    hcells = cells(row_spans[header].group(0)) if header in row_spans else {}
    headers = [_cell_text(hcells[c]) if c in hcells else None for c in range(1, ncols + 1)]
    if headers != [c["header"] for c in columns]:
        raise RenderError(f"{sheet}: Top20 header row {header} mismatch: {headers}")
    template_rows: List[int] = []
    r = header + 1
    while r in row_spans:
        a = cells(row_spans[r].group(0)).get(1)
        text = _cell_text(a) if a else None
        if text is None or not re.fullmatch(r"\d+(\.0+)?", text.strip()):
            break
        template_rows.append(r)
        r += 1
    if len(rows) > len(template_rows):
        raise RenderError(f"{sheet}: package has {len(rows)} Top20 rows but template block has only {len(template_rows)}; extend the template")

    replacements: List[Tuple[int, int, str]] = []
    for i, rnum in enumerate(template_rows):
        m = row_spans[rnum]
        row_xml = m.group(0)
        existing = cells(row_xml)
        open_tag = re.match(r'<row\b[^>]*?>', row_xml).group(0)
        if open_tag.endswith("/>"):
            open_tag = open_tag[:-2] + ">"
        data = rows[i] if i < len(rows) else None
        new_cells: List[str] = []
        for cidx in sorted(set(existing) | set(range(1, ncols + 1))):
            if cidx > ncols:
                new_cells.append(existing[cidx])
                continue
            col = columns[cidx - 1]
            ref = f"{_col_letter(cidx)}{rnum}"
            style = _attr(existing[cidx], "s") if cidx in existing else None
            if col.get("number_format"):
                style = str(styles.style_with_format(int(style or 0), col["number_format"]))
            value = data.get(col["field"]) if data is not None else None
            new_cells.append(_cell_xml(ref, style, col["field"], value))
        replacements.append((m.start(), m.end(), open_tag + "".join(new_cells) + "</row>"))
    for start, end, new in sorted(replacements, reverse=True):
        xml = xml[:start] + new + xml[end:]
    return xml, len(rows)


def render(package: Mapping[str, Any], template: Path, out: Path) -> Dict[str, int]:
    meta = package.get("metadata") or {}
    if meta.get("package_version") not in PACKAGE_VERSIONS_ACCEPTED:
        raise RenderError(f"package_version={meta.get('package_version')}; this renderer requires one of {PACKAGE_VERSIONS_ACCEPTED}")
    contract = ((package.get("excel_render_contract") or {}).get(CONTRACT_KEY)) or {}
    if not contract.get("sheets") or not contract.get("columns"):
        raise RenderError(f"package has no excel_render_contract.{CONTRACT_KEY}")
    if template.resolve() == out.resolve():
        raise RenderError("--out must differ from --template (template is never modified)")
    columns = list(contract["columns"])
    rendered: Dict[str, int] = {}
    with zipfile.ZipFile(template) as zin:
        paths = _sheet_paths(zin)
        styles = StylePatcher(zin.read("xl/styles.xml").decode("utf-8"))
        patched: Dict[str, bytes] = {}
        for sheet, source in contract["sheets"].items():
            block, _, channel = str(source).rpartition(".")
            if block != contract.get("block"):
                raise RenderError(f"{sheet}: contract source {source} is not the v4.7.8 block {contract.get('block')}")
            if sheet not in paths:
                raise RenderError(f"template has no sheet {sheet}")
            rows = list(((package.get(block) or {}).get(channel)) or [])
            xml, n = patch_sheet(zin.read(paths[sheet]).decode("utf-8"), rows, columns, styles, sheet)
            patched[paths[sheet]] = xml.encode("utf-8")
            rendered[sheet] = n
        patched["xl/styles.xml"] = styles.render().encode("utf-8")
        out.parent.mkdir(parents=True, exist_ok=True)
        tmp = out.with_suffix(out.suffix + ".tmp")
        with zipfile.ZipFile(tmp, "w") as zout:
            for info in zin.infolist():
                data = patched.get(info.filename, zin.read(info.filename))
                zout.writestr(info, data, compress_type=info.compress_type)
        tmp.replace(out)
    return rendered


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--package", required=True, help="v4.7.8 package JSON")
    ap.add_argument("--template", required=True, help="Existing CEO Daily workbook (not modified)")
    ap.add_argument("--out", required=True, help="Output workbook path")
    args = ap.parse_args()
    package = json.loads(Path(args.package).read_text(encoding="utf-8"))
    try:
        rendered = render(package, Path(args.template), Path(args.out))
    except RenderError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1
    print(f"Workbook: {args.out}")
    for sheet, n in rendered.items():
        print(f"  {sheet}: {n} Top20 rows rendered from {package['excel_render_contract'][CONTRACT_KEY]['sheets'][sheet]}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
