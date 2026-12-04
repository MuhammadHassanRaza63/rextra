"""Tests for the parts that don't need network: cleaning, checks and Excel.

Run: python -m pytest tests  (or: python tests/test_core.py)
"""
import sys
import types
from io import BytesIO
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
if "httpx" not in sys.modules:  # allow running without httpx installed
    sys.modules["httpx"] = types.ModuleType("httpx")

from openpyxl import load_workbook  # noqa: E402

from app.excel import build_workbook  # noqa: E402
from app.extractor import normalize  # noqa: E402


def test_normalize_cleans_types():
    d = normalize({
        "document_type": "invoice", "vendor_name": "  Al-Noor Traders ", "currency": "pkr",
        "invoice_date": "2026-11-14T00:00:00", "subtotal": "27,500", "tax_amount": "Rs 4,950",
        "total_amount": 32450, "confidence": 1.4,
        "line_items": [{"description": "Paper", "quantity": "20", "unit_price": "900", "amount": "18,000"},
                       {"description": "Toner", "quantity": 2, "unit_price": 4750, "amount": 9500}],
    })
    assert d["vendor_name"] == "Al-Noor Traders"
    assert d["currency"] == "PKR"
    assert d["invoice_date"] == "2026-11-14"
    assert d["subtotal"] == 27500 and d["tax_amount"] == 4950
    assert d["confidence"] == 1.0
    assert d["warnings"] == [], d["warnings"]


def test_checks_flag_bad_math():
    d = normalize({
        "document_type": "invoice", "vendor_name": "X", "currency": "USD", "invoice_date": "2026-01-01",
        "subtotal": 100, "tax_amount": 10, "total_amount": 150, "confidence": 0.5,
        "line_items": [{"description": "A", "quantity": 2, "unit_price": 30, "amount": 50}],
    })
    w = " | ".join(d["warnings"])
    assert "subtotal" in w and "total is" in w and "Line 1" in w and "Low confidence" in w


def test_bad_dates_and_missing_total():
    d = normalize({"document_type": "receipt", "invoice_date": "14/11/2026", "line_items": []})
    assert d["invoice_date"] == "2026-11-14"
    assert normalize({"invoice_date": "Nov 3, 2026"})["invoice_date"] == "2026-11-03"
    assert normalize({"invoice_date": "31-12-26"})["invoice_date"] == "2026-12-31"
    assert normalize({"invoice_date": "garbage"})["invoice_date"] is None
    assert "Total amount not found." in d["warnings"]


def test_aliases_and_nesting():
    d = normalize({
        "type": "Tax Invoice", "vendor": {"name": "Al-Noor Traders", "ntn": "4417026-3"},
        "invoice_no": "INV-2041", "date": "14/11/2026", "currency": "Rs.",
        "items": [{"item": "A4 Paper", "qty": "20", "rate": "900", "total": "18,000"},
                  {"name": "Toner", "qty": 2, "price": "4,750"}],
        "totals": {"sub_total": "27,500", "gst": "4,950", "grand_total": "Rs. 32,450/-"},
    })
    assert d["vendor_name"] == "Al-Noor Traders" and d["vendor_tax_id"] == "4417026-3"
    assert d["invoice_number"] == "INV-2041" and d["invoice_date"] == "2026-11-14"
    assert d["currency"] == "PKR" and d["document_type"] == "invoice"
    assert d["subtotal"] == 27500 and d["tax_amount"] == 4950 and d["total_amount"] == 32450
    assert d["line_items"][1]["amount"] == 9500
    assert d["warnings"] == [], d["warnings"]


def test_printed_date_wins_when_ambiguous():
    d = normalize({"invoice_date": "2021-11-26", "invoice_date_as_printed": "20-11-26"})
    assert d["invoice_date"] == "2026-11-20"
    assert normalize({"invoice_date": "2026-11-14", "invoice_date_as_printed": "2026/11/14"})["invoice_date"] == "2026-11-14"
    assert normalize({"invoice_date": "2026-03-04", "invoice_date_as_printed": "Mar 4, 2026"})["invoice_date"] == "2026-03-04"


def test_parse_json_variants():
    from app.extractor import _parse_json
    assert _parse_json('```json\n{"a": 1,}\n```') == {"a": 1}
    assert _parse_json("no json here") is None


def test_excel_export():
    doc = normalize({
        "document_type": "invoice", "vendor_name": "Al-Noor", "currency": "PKR", "invoice_date": "2026-11-14",
        "subtotal": 100, "tax_amount": 18, "total_amount": 118, "confidence": 0.9,
        "line_items": [{"description": "Paper", "quantity": 1, "unit_price": 100, "amount": 100}],
    })
    doc["filename"] = "inv.pdf"
    wb = load_workbook(BytesIO(build_workbook([doc, doc])))
    assert wb.sheetnames == ["Summary", "Line Items"]
    s = wb["Summary"]
    assert s.max_row == 3 and s["C2"].value == "Al-Noor" and s["M2"].value == 118
    assert wb["Line Items"].max_row == 3


def test_table_document_to_excel():
    rows = [["1", "12-Aug-26", "Energy meter replaced at site 4331", "CP Rectification", "Junaid Shams", "4331", "9500"],
            ["2", "12-Aug-26", "Terpal/ Sheet placement at PTN at site 6385", "Civil Work", "Junaid Shams", "6385", "9000"],
            ["3", "12-Aug-26", "HT Insulated cable repaired at site 5638", "CP Rectification", "Junaid Shams", "5638", "8,500"],
            ["", "", "", "", "", "", "27000"]]
    d = normalize({"document_type": "expense sheet", "tables": [{"title": None, "columns":
        ["Sr. #", "Invoice Date(DD/MM/YYYY)", "Expense Description", "Expense Category", "Payee Name", "Site ID", "Amount"],
        "rows": rows}]})
    assert d["document_type"] == "table"
    t = d["tables"][0]
    assert t["types"] == ["number", "date", "text", "text", "text", "number", "number"], t["types"]
    assert t["total_check"] is None and d["warnings"] == [], d["warnings"]
    bad = normalize({"document_type": "table", "tables": [{"columns": ["Item", "Amount"],
        "rows": [["a", "10"], ["b", "20"], ["c", "30"], ["Total", "70"]]}]})
    assert any("adds up to 60.00" in w for w in bad["warnings"]), bad["warnings"]

    d["filename"] = "expenses.jpg"
    wb = load_workbook(BytesIO(build_workbook([d])))
    assert wb.sheetnames == ["expenses"], wb.sheetnames
    ws = wb["expenses"]
    assert ws["A1"].value == "Sr. #" and ws["G1"].value == "Amount"
    assert ws.max_row == 5 and ws["G4"].value == 8500 and ws["F2"].value == 4331
    assert ws["B2"].value.year == 2026 and ws["B2"].value.month == 8 and ws["B2"].value.day == 12
    assert ws["C3"].value == "Terpal/ Sheet placement at PTN at site 6385"


def test_mixed_export_has_tables_and_summary():
    inv = normalize({"document_type": "invoice", "vendor_name": "X", "total_amount": 5, "invoice_date": "2026-01-01",
                     "tables": [{"columns": ["Item", "Price"], "rows": [["Pen", "5"]]}]})
    inv["filename"] = "inv.pdf"
    wb = load_workbook(BytesIO(build_workbook([inv])))
    assert wb.sheetnames == ["X", "Summary"], wb.sheetnames


if __name__ == "__main__":
    for name, fn in list(globals().items()):
        if name.startswith("test_"):
            fn(); print("PASS", name)
