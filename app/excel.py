"""Builds Excel workbooks from extracted documents.

Every table found in a document gets its own sheet with the document's own columns
and rows. Invoices and receipts also go on a Summary sheet and a Line Items sheet.
"""
from __future__ import annotations

import re
from datetime import date
from io import BytesIO
from typing import Any

from openpyxl import Workbook
from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
from openpyxl.utils import get_column_letter

HEADER_FILL = PatternFill("solid", fgColor="0B1F4D")
HEADER_FONT = Font(bold=True, color="FFFFFF")
TOTAL_FONT = Font(bold=True)
TOTAL_FILL = PatternFill("solid", fgColor="E8EEF9")
THIN = Side(style="thin", color="D5DCE8")
BORDER = Border(left=THIN, right=THIN, top=THIN, bottom=THIN)
MONEY = "#,##0.00"

SUMMARY_COLS = [
    ("File", "filename", 28), ("Type", "document_type", 14), ("Vendor", "vendor_name", 28),
    ("Vendor Tax ID", "vendor_tax_id", 18), ("Customer", "customer_name", 22), ("Invoice #", "invoice_number", 16),
    ("Date", "invoice_date", 12), ("Due Date", "due_date", 12), ("Currency", "currency", 10),
    ("Subtotal", "subtotal", 14), ("Tax", "tax_amount", 12), ("Discount", "discount", 12),
    ("Total", "total_amount", 14), ("Payment Method", "payment_method", 16), ("Warnings", "warnings", 40),
]
ITEM_COLS = [
    ("File", "filename", 28), ("Vendor", "vendor_name", 28), ("Invoice #", "invoice_number", 16),
    ("Date", "invoice_date", 12), ("Description", "description", 44), ("Quantity", "quantity", 10),
    ("Unit Price", "unit_price", 14), ("Amount", "amount", 14), ("Currency", "currency", 10),
]
MONEY_KEYS = {"subtotal", "tax_amount", "discount", "total_amount", "unit_price", "amount"}
DATE_KEYS = {"invoice_date", "due_date"}


def _cell_value(key: str, value: Any) -> Any:
    if value is None:
        return None
    if key in DATE_KEYS:
        try:
            return date.fromisoformat(value)
        except (TypeError, ValueError):
            return value
    if key == "warnings":
        return "; ".join(value) if isinstance(value, list) else value
    return value


def _header(ws, titles_widths) -> None:
    for c, (title, width) in enumerate(titles_widths, 1):
        cell = ws.cell(row=1, column=c, value=title)
        cell.fill, cell.font, cell.border = HEADER_FILL, HEADER_FONT, BORDER
        cell.alignment = Alignment(vertical="center", wrap_text=True)
        ws.column_dimensions[get_column_letter(c)].width = width
    ws.row_dimensions[1].height = 24
    ws.freeze_panes = "A2"


def _write_records(ws, cols, rows) -> None:
    _header(ws, [(t, w) for t, _, w in cols])
    r = 1
    for r, row in enumerate(rows, 2):
        for c, (_, key, _) in enumerate(cols, 1):
            cell = ws.cell(row=r, column=c, value=_cell_value(key, row.get(key)))
            cell.border = BORDER
            if key in MONEY_KEYS:
                cell.number_format = MONEY
            elif key in DATE_KEYS and isinstance(cell.value, date):
                cell.number_format = "yyyy-mm-dd"
    if r > 1:
        ws.auto_filter.ref = f"A1:{get_column_letter(len(cols))}{r}"


# ---------------------------------------------------------------- document tables

def _num(v: str) -> float | int | None:
    s = str(v).replace("/-", "").strip()
    neg = s.startswith("(") and s.endswith(")") or s.startswith("-")
    m = re.search(r"\d[\d,]*(?:\.\d+)?", s)
    if not m:
        return None
    n = float(m.group(0).replace(",", ""))
    n = -n if neg else n
    return int(n) if n.is_integer() and "." not in m.group(0) else n


def _date(v: str):
    from .extractor import _to_date
    iso = _to_date(v)
    return date.fromisoformat(iso) if iso else None


def _write_table(ws, table: dict[str, Any]) -> None:
    from .extractor import _coerce_tables, finalize_table
    if len(table.get("types") or []) != len(table.get("columns") or []):   # edited in the browser: re-type columns
        coerced = _coerce_tables([table])
        table = finalize_table(coerced[0]) if coerced else table
    cols = table.get("columns") or []
    rows = table.get("rows") or []
    types = table.get("types") or ["text"] * len(cols)
    widths = []
    for i, c in enumerate(cols):
        longest = max([len(str(c))] + [len(str(r[i])) for r in rows if i < len(r)])
        widths.append(min(60, max(9, longest + 2)))
    _header(ws, list(zip(cols, widths)))

    money_like = [types[i] == "number" and any("." in str(r[i]) or "," in str(r[i]) for r in rows if i < len(r))
                  for i in range(len(cols))]
    last_r = 1
    for ri, row in enumerate(rows, 2):
        last_r = ri
        for ci in range(len(cols)):
            raw = row[ci] if ci < len(row) else ""
            val: Any = raw if raw != "" else None
            t = types[ci] if ci < len(types) else "text"
            if val is not None and t == "number":
                n = _num(raw)
                val = n if n is not None else raw
            elif val is not None and t == "date":
                d = _date(raw)
                val = d if d is not None else raw
            cell = ws.cell(row=ri, column=ci + 1, value=val)
            cell.border = BORDER
            if isinstance(val, date):
                cell.number_format = "dd-mmm-yyyy"
            elif isinstance(val, (int, float)) and money_like[ci]:
                cell.number_format = MONEY
    # Style a trailing totals row.
    if rows:
        last = rows[-1]
        label = " ".join(str(c) for c in last).lower()
        filled = sum(1 for c in last if str(c).strip())
        if "total" in label or filled <= max(2, len(cols) // 3):
            for ci in range(len(cols)):
                cell = ws.cell(row=last_r, column=ci + 1)
                cell.font, cell.fill = TOTAL_FONT, TOTAL_FILL
    if rows:
        ws.auto_filter.ref = f"A1:{get_column_letter(len(cols))}{last_r}"


_BAD = re.compile(r"[\\/*?:\[\]]")


def _sheet_name(base: str, used: set[str]) -> str:
    name = _BAD.sub(" ", base).strip()[:28] or "Table"
    candidate, n = name, 2
    while candidate.lower() in used:
        candidate = f"{name[:25]} {n}"
        n += 1
    used.add(candidate.lower())
    return candidate


def build_workbook(documents: list[dict[str, Any]]) -> bytes:
    """documents: rows with 'filename' plus the extracted data fields (and optional 'tables')."""
    wb = Workbook()
    used: set[str] = set()
    first = True

    def new_sheet(title: str):
        nonlocal first
        name = _sheet_name(title, used)
        if first:
            ws = wb.active
            ws.title = name
            first = False
            return ws
        return wb.create_sheet(name)

    # Tables first: when someone uploads a sheet, the sheet is what they want to see.
    for d in documents:
        tables = [t for t in (d.get("tables") or []) if t.get("rows")]
        base = d.get("vendor_name") or re.sub(r"\.\w+$", "", str(d.get("filename") or "Document"))
        for i, t in enumerate(tables, 1):
            title = t.get("title") or base
            if len(tables) > 1 and not t.get("title"):
                title = f"{base} {i}"
            _write_table(new_sheet(title), t)

    invoices = [d for d in documents if d.get("document_type") != "table"]
    if invoices or first:
        _write_records(new_sheet("Summary"), SUMMARY_COLS, invoices)
        items = []
        for d in invoices:
            for it in d.get("line_items") or []:
                items.append({"filename": d.get("filename"), "vendor_name": d.get("vendor_name"),
                              "invoice_number": d.get("invoice_number"), "invoice_date": d.get("invoice_date"),
                              "currency": d.get("currency"), **it})
        if items:
            _write_records(new_sheet("Line Items"), ITEM_COLS, items)

    buf = BytesIO()
    wb.save(buf)
    return buf.getvalue()
