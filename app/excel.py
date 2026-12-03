"""Builds Excel workbooks from extracted documents."""
from __future__ import annotations

from datetime import date
from io import BytesIO
from typing import Any, Iterable

from openpyxl import Workbook
from openpyxl.styles import Alignment, Font, PatternFill
from openpyxl.utils import get_column_letter

HEADER_FILL = PatternFill("solid", fgColor="1F3A5F")
HEADER_FONT = Font(bold=True, color="FFFFFF")
MONEY = "#,##0.00"

SUMMARY_COLS = [
    ("File", "filename", 28),
    ("Type", "document_type", 14),
    ("Vendor", "vendor_name", 28),
    ("Vendor Tax ID", "vendor_tax_id", 18),
    ("Customer", "customer_name", 22),
    ("Invoice #", "invoice_number", 16),
    ("Date", "invoice_date", 12),
    ("Due Date", "due_date", 12),
    ("Currency", "currency", 10),
    ("Subtotal", "subtotal", 14),
    ("Tax", "tax_amount", 12),
    ("Discount", "discount", 12),
    ("Total", "total_amount", 14),
    ("Payment Method", "payment_method", 16),
    ("Warnings", "warnings", 40),
]
ITEM_COLS = [
    ("File", "filename", 28),
    ("Vendor", "vendor_name", 28),
    ("Invoice #", "invoice_number", 16),
    ("Date", "invoice_date", 12),
    ("Description", "description", 44),
    ("Quantity", "quantity", 10),
    ("Unit Price", "unit_price", 14),
    ("Amount", "amount", 14),
    ("Currency", "currency", 10),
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


def _write_sheet(ws, cols, rows: Iterable[dict[str, Any]]) -> None:
    for c, (title, _, width) in enumerate(cols, 1):
        cell = ws.cell(row=1, column=c, value=title)
        cell.fill, cell.font = HEADER_FILL, HEADER_FONT
        cell.alignment = Alignment(vertical="center")
        ws.column_dimensions[get_column_letter(c)].width = width
    r = 1
    for r, row in enumerate(rows, 2):
        for c, (_, key, _) in enumerate(cols, 1):
            cell = ws.cell(row=r, column=c, value=_cell_value(key, row.get(key)))
            if key in MONEY_KEYS:
                cell.number_format = MONEY
            elif key in DATE_KEYS and isinstance(cell.value, date):
                cell.number_format = "yyyy-mm-dd"
    ws.freeze_panes = "A2"
    if r > 1:
        ws.auto_filter.ref = f"A1:{get_column_letter(len(cols))}{r}"


def build_workbook(documents: list[dict[str, Any]]) -> bytes:
    """documents: rows with 'filename' plus the extracted data fields."""
    wb = Workbook()
    summary = wb.active
    summary.title = "Summary"
    _write_sheet(summary, SUMMARY_COLS, documents)

    items = []
    for d in documents:
        for it in d.get("line_items") or []:
            items.append({
                "filename": d.get("filename"),
                "vendor_name": d.get("vendor_name"),
                "invoice_number": d.get("invoice_number"),
                "invoice_date": d.get("invoice_date"),
                "currency": d.get("currency"),
                **it,
            })
    _write_sheet(wb.create_sheet("Line Items"), ITEM_COLS, items)

    buf = BytesIO()
    wb.save(buf)
    return buf.getvalue()
