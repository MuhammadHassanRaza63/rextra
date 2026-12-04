"""Turns invoice / receipt / statement pages into structured data with a vision model.

Groq (default): JSON mode with an explicit template, reasoning off. If the first
pass misses the key fields, a second pass transcribes the text first and then
structures it. normalize() maps whatever key names the model used onto our
schema, cleans types and adds math-check warnings.
"""
from __future__ import annotations

import base64
import json
import logging
import re
from datetime import date, datetime
from typing import Any

import httpx

from . import config

log = logging.getLogger("rextra.extractor")

GROQ_URL = "https://api.groq.com/openai/v1/chat/completions"
ANTHROPIC_URL = "https://api.anthropic.com/v1/messages"

DOC_TYPES = ("invoice", "receipt", "bank_statement", "credit_note", "table", "other")

TEMPLATE = {
    "document_type": "invoice | receipt | bank_statement | credit_note | table | other",
    "vendor_name": "string or null",
    "vendor_address": "string or null",
    "vendor_tax_id": "string or null (NTN, STRN, VAT, GST, EIN of the seller)",
    "customer_name": "string or null",
    "invoice_number": "string or null",
    "invoice_date": "YYYY-MM-DD or null",
    "invoice_date_as_printed": "the date exactly as printed, e.g. 20-11-26, or null",
    "due_date": "YYYY-MM-DD or null",
    "currency": "3-letter ISO code like PKR, USD, AED, or null",
    "subtotal": "number or null",
    "tax_amount": "number or null",
    "discount": "number or null",
    "total_amount": "number or null",
    "payment_method": "string or null",
    "line_items": [{"description": "string", "quantity": "number or null",
                    "unit_price": "number or null", "amount": "number or null"}],
    "notes": "string or null",
    "tables": [{"title": "heading above the table or null",
                "columns": ["header text exactly as printed", "..."],
                "rows": [["cell text exactly as printed", "..."]]}],
    "confidence": "number from 0 to 1",
}

RULES = """You are an expert accountant doing data entry from a financial document (invoice, receipt, bill or bank statement).
Read EVERY part of the document carefully, including small print, headers, footers, stamps and handwriting.

Return ONLY one JSON object with exactly these keys:
{template}

Rules:
- Copy values exactly as printed. Never invent anything. Use null only when a value truly is not on the document.
- vendor_name is the business that issued the document (usually the name or logo at the top), not the customer.
- invoice_number: the invoice, receipt, bill or order number.
- Dates: convert to YYYY-MM-DD and also copy the date exactly as printed into invoice_date_as_printed.
  Short dates are day-month-year: 20-11-26 = 2026-11-20, 04/05/2026 = 2026-05-04, unless the document is clearly American.
- Numbers: plain numbers only, no currency symbols or thousands separators. "1,250.50" -> 1250.5. "Rs. 32,450/-" -> 32450.
- total_amount is the final amount payable (Grand Total, Total, Net Payable, Amount Due).
- tax_amount is the sum of all taxes (GST, sales tax, VAT, FED). subtotal is the amount before tax.
- currency: infer from symbols and country. Rs, Rs., PKR or a Pakistani address -> PKR. $ -> USD unless another country is clear. AED, SAR, GBP, EUR, INR etc. as printed.
- line_items: one entry per product, service or charge row. Do NOT put tax lines (GST, VAT, sales tax), subtotals or totals in line_items. For bank statements, one entry per transaction with description = "date narration" and amount = signed value (debits negative).
- document_type "table": the document is mainly a table or list (expense sheet, register, report, ledger,
  price list, attendance sheet) rather than a single invoice or receipt. Invoice fields may then be null.
- Fill EITHER line_items OR tables, never both:
  * invoice / receipt / bill / statement: fill the invoice fields and line_items, and set tables to [].
  * "table" document: set line_items to [] and copy the whole table into tables: the same columns in the same order
    with header text as printed, then EVERY row from top to bottom, including serial numbers and the totals row.
    One cell per column, copied exactly as written (same spelling, same date and number format), "" for empty cells.
    Never skip, merge, reorder, summarize or invent rows. Put the grand total, if printed, in total_amount.
- Text may be English, Urdu or mixed. Keep names in their original language.
- confidence: your honest estimate that every field is correct."""

TRANSCRIBE = """Transcribe ALL text in this document exactly as it appears, top to bottom, keeping each printed line on its own line
and keeping columns of tables aligned with spaces. Include numbers, dates, totals, tax lines and footers. Output only the text."""


class ExtractionError(Exception):
    pass


class BusyError(ExtractionError):
    """The AI provider is rate-limiting us. The browser should wait `retry_after` seconds and retry."""
    def __init__(self, retry_after: float):
        super().__init__("The AI is busy right now. Retrying shortly…")
        self.retry_after = retry_after


# ================================================================ entry point

async def extract_pages(pages: list[tuple[bytes, str]], debug: bool = False) -> dict[str, Any]:
    """pages: list of (file_bytes, media_type). Several images = pages of one document."""
    if not pages:
        raise ExtractionError("No file received.")
    for _, mt in pages:
        if mt not in config.ALLOWED_TYPES:
            raise ExtractionError(f"Unsupported file type: {mt}")
    if config.AI_PROVIDER == "anthropic":
        return await _extract_anthropic(pages)
    return await _extract_groq(pages, debug)


async def extract(file_bytes: bytes, media_type: str, debug: bool = False) -> dict[str, Any]:
    return await extract_pages([(file_bytes, media_type)], debug)


# ================================================================ Groq

def _prepare_images(pages: list[tuple[bytes, str]]) -> tuple[list[str], str]:
    """Returns (jpeg base64 images, PDF text layer)."""
    from . import files

    images: list[str] = []
    texts: list[str] = []
    try:
        for data, mt in pages:
            if mt == "application/pdf":
                t = files.pdf_text(data)
                if t:
                    texts.append(t)
                images.extend(files.pdf_page_images(data, config.GROQ_MAX_IMAGES))
            else:
                images.append(files.image_to_jpeg_b64(data))
    except Exception:
        log.exception("Could not open file")
        raise ExtractionError("Could not open this file. Is it damaged or password-protected?")
    if not images and not texts:
        raise ExtractionError("This PDF has no readable pages. Upload it as a photo instead.")
    return images[: config.GROQ_MAX_IMAGES], "\n\n".join(texts)[:40000]


async def _groq(messages: list[dict], json_mode: bool, max_tokens: int = 4096) -> str:
    if not config.GROQ_API_KEY:
        raise ExtractionError("AI service is not configured.")
    payload: dict[str, Any] = {
        "model": config.GROQ_MODEL, "temperature": 0, "max_completion_tokens": max_tokens, "messages": messages,
    }
    if json_mode:
        payload["response_format"] = {"type": "json_object"}
    if config.GROQ_REASONING_EFFORT:
        payload["reasoning_effort"] = config.GROQ_REASONING_EFFORT
    headers = {"Authorization": f"Bearer {config.GROQ_API_KEY}", "Content-Type": "application/json"}

    import asyncio
    waited = 0.0
    async with httpx.AsyncClient(timeout=90) as client:
        for attempt in range(5):
            resp = await client.post(GROQ_URL, json=payload, headers=headers)
            if resp.status_code == 200:
                msg = resp.json()["choices"][0]["message"]
                return msg.get("content") or ""
            body = resp.text[:800]
            log.warning("Groq %s (attempt %s): %s", resp.status_code, attempt + 1, body)
            if resp.status_code == 429:
                try:
                    wait = float(resp.headers.get("retry-after", "8"))
                except ValueError:
                    wait = 8.0
                if waited + wait <= 20:             # short waits: absorb them here
                    await asyncio.sleep(wait + 0.5)
                    waited += wait + 0.5
                    continue
                raise BusyError(min(max(wait, 5.0), 60.0))
            if resp.status_code == 400 and "reasoning" in body and "reasoning_effort" in payload:
                payload.pop("reasoning_effort")          # model does not accept it: retry without
                continue
            if resp.status_code == 400 and "failed_generation" in body:
                try:                                      # JSON mode rejected its own output: salvage it
                    gen = resp.json()["error"]["failed_generation"]
                    if gen:
                        return gen
                except Exception:
                    pass
                payload.pop("response_format", None)
                continue
            if resp.status_code >= 500 and attempt < 2:
                continue
            break
    raise ExtractionError(f"AI service error ({resp.status_code}). Please try again.")


def _image_parts(images: list[str]) -> list[dict]:
    return [{"type": "image_url", "image_url": {"url": f"data:image/jpeg;base64,{b}"}} for b in images]


async def _extract_groq(pages: list[tuple[bytes, str]], debug: bool) -> dict[str, Any]:
    images, pdf_text = _prepare_images(pages)
    system = RULES.format(template=json.dumps(TEMPLATE, indent=1))

    intro = "Extract the data from this document."
    if len(images) > 1:
        intro = f"These {len(images)} images are pages of ONE document. Extract the data from all pages together."
    if pdf_text:
        intro += f"\n\nThe PDF's own text layer is below; use it to read numbers exactly:\n<pdf_text>\n{pdf_text}\n</pdf_text>"

    raw_content = await _groq(
        [{"role": "system", "content": system},
         {"role": "user", "content": [{"type": "text", "text": intro}, *_image_parts(images)]}],
        json_mode=True, max_tokens=config.GROQ_MAX_OUTPUT_TOKENS,
    )
    raw = _parse_json(raw_content) or {}
    data = normalize(raw)
    if data["document_type"] == "table" and data["tables"]:
        data["line_items"] = []

    # Dedicated table pass: for table documents and long item lists, copy the table(s) verbatim.
    table_info = ""
    # Off by default: it needs about 3x the AI tokens, more than the free Groq tier allows per minute.
    if config.GROQ_TABLE_PASS and (data["document_type"] == "table" or len(data["line_items"]) >= 8):
        try:
            tables = await _extract_tables(pages, images, pdf_text)
            table_info = f"table pass: {[len(t['rows']) for t in tables]} rows"
            if tables:
                data["tables"] = tables
                if data["document_type"] == "table":
                    data["line_items"] = []
                data["warnings"] = check(data)
        except Exception as e:                       # never lose the first pass because of the second
            table_info = f"table pass failed: {e}"
            log.warning("Table pass failed: %s", e)
    strip_info = table_info

    # Second pass when key fields are missing: transcribe first, then structure the text.
    transcript = ""
    if images and data["document_type"] != "table" and not data["tables"] and _weak(data):
        try:
            transcript = await _groq(
                [{"role": "user", "content": [{"type": "text", "text": TRANSCRIBE}, *_image_parts(images)]}],
                json_mode=False, max_tokens=3500,
            )
            if transcript.strip():
                raw2 = _parse_json(await _groq(
                    [{"role": "system", "content": system},
                     {"role": "user", "content": [
                         {"type": "text", "text": f"Here is the exact text of the document:\n<document>\n{transcript[:30000]}\n</document>\n\nThe page images follow; use them to check the layout."},
                         *_image_parts(images)]}],
                    json_mode=True,
                )) or {}
                data = _merge(data, normalize(raw2))
        except ExtractionError:
            log.warning("Second pass failed; keeping first pass")

    if not any(data.get(k) for k in ("vendor_name", "total_amount", "invoice_number", "line_items", "tables")):
        raise ExtractionError("Couldn't read this document. Try a sharper, well-lit photo with the whole page in view.")

    if debug:
        data["_raw"] = {"first_pass": raw_content[:6000], "transcript": transcript[:4000], "strips": strip_info}
    return data


TABLE_PROMPT = """You copy tables from documents into spreadsheets with perfect accuracy.
{source}
Return ONLY a JSON object: {{"tables": [{{"title": "heading above the table or null", "columns": ["header", ...], "rows": [["cell", ...], ...]}}]}}
Rules:
- Copy EVERY table. Keep the columns in the same order, with header text exactly as printed.
- Copy EVERY row from top to bottom, including serial numbers and the totals row at the bottom.
- Each row must have exactly one cell per column. Copy each cell exactly as written: same spelling, same date format,
  same number format. Use "" for an empty cell.
- Never skip, merge, reorder, summarize or invent rows. Do not repeat the header row inside rows."""

TABLE_SRC_STRIPS = """These {n} images are consecutive horizontal slices of ONE page, from top to bottom.
Neighbouring slices overlap a little, so a row cut at a boundary can appear in two slices: include each row only ONCE."""
TABLE_SRC_PAGES = """The images are the page(s) of one document."""

STRIPS_PROMPT = """These {n} images are consecutive horizontal slices of ONE table, from top to bottom.
Neighbouring slices overlap slightly, so a row cut at a boundary can appear in two slices: include each row only ONCE.
The table has these {k} columns, in this order:
{columns}
Return ONLY a JSON object: {{"rows": [["cell", "cell", ...], ...]}}
- Every row of the table in order, top to bottom, each with exactly {k} cells in the column order above.
- Copy each cell exactly as written. Use "" for empty cells. Include the totals row if there is one.
- Do not include the header row. Do not skip, merge, reorder or invent rows."""


async def _extract_tables(pages: list[tuple[bytes, str]], images: list[str], pdf_text: str) -> list[dict[str, Any]]:
    from . import files
    single_photo = len(pages) == 1 and pages[0][1] != "application/pdf"
    if single_photo:
        parts = files.image_strips(pages[0][0], n=3, overlap=0.07)
        source = TABLE_SRC_STRIPS.format(n=len(parts))
    else:
        parts = images
        source = TABLE_SRC_PAGES
        if pdf_text:
            source += f"\nThe PDF's own text layer is below; use it to read cells exactly:\n<pdf_text>\n{pdf_text[:30000]}\n</pdf_text>"
    content = await _groq(
        [{"role": "user", "content": [{"type": "text", "text": TABLE_PROMPT.format(source=source)}, *_image_parts(parts)]}],
        json_mode=True, max_tokens=config.GROQ_MAX_OUTPUT_TOKENS,
    )
    obj = _parse_json(content) or {}
    tables = _coerce_tables(obj.get("tables") if isinstance(obj, dict) else None)
    out = []
    for t in tables:
        norm = lambda r: [str(c).strip().lower() for c in r]  # noqa: E731
        rows = [r for r in _dedupe_rows(t["rows"]) if norm(r) != norm(t["columns"])]
        if rows:
            out.append(finalize_table({**t, "rows": rows}))
    return out


async def _reread_table_in_strips(image_bytes: bytes, columns: list[str], first_count: int) -> tuple[list[list] | None, int]:
    from . import files
    strips = files.image_strips(image_bytes, n=3, overlap=0.07)
    content = await _groq(
        [{"role": "user", "content": [
            {"type": "text", "text": STRIPS_PROMPT.format(n=len(strips), k=len(columns), columns=json.dumps(columns))},
            *_image_parts(strips)]}],
        json_mode=True, max_tokens=8000,
    )
    obj = _parse_json(content) or {}
    rows = obj.get("rows") if isinstance(obj, dict) else None
    if not isinstance(rows, list):
        return None, 0
    rows = [r for r in rows if isinstance(r, list)]
    norm = lambda r: [str(c).strip().lower() for c in r]  # noqa: E731
    if rows and norm(rows[0]) == norm(columns):
        rows = rows[1:]                                   # model repeated the header
    rows = [[_cell_text(c) for c in r] for r in _dedupe_rows(rows)]
    width = len(columns)
    rows = [(r + [""] * width)[:width] for r in rows if any(str(c).strip() for c in r)]
    # Trust the strips read unless it clearly lost rows.
    return (rows if len(rows) >= max(1, int(first_count * 0.9)) else None), len(rows)


def _dedupe_rows(rows: list[list]) -> list[list]:
    out: list[list] = []
    for r in rows:
        key = [str(c).strip().lower() for c in r]
        if out and [str(c).strip().lower() for c in out[-1]] == key:
            continue                                      # same row repeated across a strip boundary
        out.append(r)
    return out


def _weak(d: dict[str, Any]) -> bool:
    missing = sum(d.get(k) in (None, "", []) for k in ("vendor_name", "total_amount", "invoice_date"))
    return missing >= 2 or (d.get("total_amount") is None and not d.get("line_items"))


def _merge(a: dict[str, Any], b: dict[str, Any]) -> dict[str, Any]:
    """Prefer the second pass where the first was empty; keep the richer line items."""
    out = dict(a)
    for k, v in b.items():
        if k in ("warnings", "confidence"):
            continue
        if out.get(k) in (None, "", []) and v not in (None, "", []):
            out[k] = v
    if len(b.get("line_items") or []) > len(a.get("line_items") or []):
        out["line_items"] = b["line_items"]
    out["confidence"] = max(a.get("confidence") or 0, b.get("confidence") or 0) or None
    out["warnings"] = check(out)
    return out


def _parse_json(value: Any) -> dict | None:
    if isinstance(value, dict):
        return value
    if not value or not isinstance(value, str):
        return None
    s = re.sub(r"<think>.*?</think>", "", value, flags=re.S).strip()
    s = re.sub(r"^```(?:json)?|```$", "", s.strip(), flags=re.M).strip()
    start, end = s.find("{"), s.rfind("}")
    if start < 0 or end <= start:
        return None
    chunk = s[start:end + 1]
    for candidate in (chunk, re.sub(r",\s*([}\]])", r"\1", chunk)):   # tolerate trailing commas
        try:
            obj = json.loads(candidate)
            return obj if isinstance(obj, dict) else None
        except json.JSONDecodeError:
            continue
    return None


# ================================================================ Anthropic (optional)

_num = {"type": ["number", "null"]}
_str = {"type": ["string", "null"]}
ANTHROPIC_SCHEMA = {
    "type": "object",
    "properties": {
        "document_type": {"type": "string", "enum": list(DOC_TYPES)},
        **{k: _str for k in ("vendor_name", "vendor_address", "vendor_tax_id", "customer_name", "invoice_number",
                             "invoice_date", "due_date", "currency", "payment_method", "notes")},
        **{k: _num for k in ("subtotal", "tax_amount", "discount", "total_amount")},
        "line_items": {"type": "array", "items": {"type": "object", "properties": {
            "description": _str, "quantity": _num, "unit_price": _num, "amount": _num}}},
        "confidence": {"type": "number"},
    },
    "required": ["document_type", "vendor_name", "total_amount", "line_items", "confidence"],
}


async def _extract_anthropic(pages: list[tuple[bytes, str]]) -> dict[str, Any]:
    if not config.ANTHROPIC_API_KEY:
        raise ExtractionError("AI service is not configured.")
    blocks = []
    for data, mt in pages:
        kind = config.ALLOWED_TYPES[mt]
        blocks.append({"type": kind, "source": {"type": "base64", "media_type": mt,
                                                "data": base64.standard_b64encode(data).decode()}})
    payload = {
        "model": config.ANTHROPIC_MODEL, "max_tokens": 8000,
        "system": RULES.format(template=json.dumps(TEMPLATE)) + "\nRespond by calling the record_document tool.",
        "tools": [{"name": "record_document", "description": "Record the extracted data.", "input_schema": ANTHROPIC_SCHEMA}],
        "tool_choice": {"type": "tool", "name": "record_document"},
        "messages": [{"role": "user", "content": [*blocks, {"type": "text", "text": "Extract the data."}]}],
    }
    headers = {"x-api-key": config.ANTHROPIC_API_KEY, "anthropic-version": "2023-06-01", "content-type": "application/json"}
    async with httpx.AsyncClient(timeout=120) as client:
        resp = await client.post(ANTHROPIC_URL, json=payload, headers=headers)
    if resp.status_code != 200:
        log.error("Anthropic error %s: %s", resp.status_code, resp.text[:800])
        raise ExtractionError(f"AI service error ({resp.status_code}). Please try again.")
    for block in resp.json().get("content", []):
        if block.get("type") == "tool_use":
            return normalize(block.get("input", {}))
    raise ExtractionError("Couldn't read this document. Try a clearer scan.")


# ================================================================ cleaning

def _key(k: str) -> str:
    return re.sub(r"[^a-z0-9]", "", str(k).lower())


ALIASES = {
    "vendor_name": ["vendorname", "vendor", "seller", "sellername", "merchant", "merchantname", "supplier",
                    "suppliername", "store", "storename", "company", "companyname", "businessname", "issuer", "from", "shop"],
    "vendor_address": ["vendoraddress", "address", "selleraddress", "merchantaddress", "supplieraddress", "storeaddress"],
    "vendor_tax_id": ["vendortaxid", "taxid", "ntn", "ntnno", "strn", "vatno", "vatnumber", "gstno",
                      "gstin", "taxnumber", "taxregistrationnumber", "trn", "ein", "sellertaxid", "suppliertaxid"],
    "customer_name": ["customername", "customer", "billto", "buyer", "buyername", "client", "clientname", "soldto"],
    "invoice_number": ["invoicenumber", "invoiceno", "invoice", "invoiceid", "receiptnumber", "receiptno", "billno",
                       "billnumber", "orderno", "ordernumber", "documentnumber", "number", "refno", "reference"],
    "invoice_date_as_printed": ["invoicedateasprinted", "dateasprinted", "printeddate", "rawdate"],
    "invoice_date": ["invoicedate", "date", "issuedate", "receiptdate", "billdate", "transactiondate", "documentdate", "dated"],
    "due_date": ["duedate", "paymentdue", "paymentduedate", "dueby"],
    "currency": ["currency", "currencycode"],
    "subtotal": ["subtotal", "subtotalamount", "nettotal", "netamount", "totalbeforetax", "amountbeforetax", "grossamount"],
    "tax_amount": ["taxamount", "tax", "totaltax", "gstamount", "vatamount", "salestax", "salestaxamount", "taxes",
                   "gst", "vat", "fed"],
    "discount": ["discount", "discountamount", "totaldiscount"],
    "total_amount": ["totalamount", "total", "grandtotal", "amountdue", "totaldue", "balancedue", "netpayable",
                     "amountpayable", "totalpayable", "finaltotal", "totalinclusive"],
    "payment_method": ["paymentmethod", "payment", "paymentmode", "paidby", "paymenttype", "tender"],
    "tables": ["tables", "table", "tabledata"],
    "line_items": ["lineitems", "items", "products", "lines", "transactions", "entries", "itemlist", "details"],
    "notes": ["notes", "remarks", "comments", "memo"],
    "document_type": ["documenttype", "type", "doctype", "kind"],
    "confidence": ["confidence", "confidencescore"],
}
ITEM_ALIASES = {
    "description": ["description", "item", "itemname", "name", "product", "productname", "details", "particulars",
                    "narration", "service", "title", "desc"],
    "quantity": ["quantity", "qty", "units", "count", "pcs"],
    "unit_price": ["unitprice", "price", "rate", "unitcost", "priceperunit", "unitrate"],
    "amount": ["amount", "total", "linetotal", "value", "subtotal", "lineamount", "totalprice", "net"],
}
_LOOKUP = {a: f for f, names in ALIASES.items() for a in names}
_ITEM_LOOKUP = {a: f for f, names in ITEM_ALIASES.items() for a in names}


def _flatten(raw: dict[str, Any]) -> dict[str, Any]:
    """{'vendor': {'name': x, 'address': y}, 'totals': {'total': z}} -> vendorname, vendoraddress, total ..."""
    flat: dict[str, Any] = {}
    for k, v in raw.items():
        kk = _key(k)
        if isinstance(v, dict):
            for k2, v2 in v.items():
                flat.setdefault(kk + _key(k2), v2)
            for k2, v2 in v.items():
                flat.setdefault(_key(k2), v2)
            if kk in _LOOKUP and _LOOKUP[kk] == "vendor_name" and "name" in {_key(x) for x in v}:
                continue
        else:
            flat[kk] = v
    return flat


def _remap(raw: dict[str, Any]) -> dict[str, Any]:
    flat = _flatten(raw) if isinstance(raw, dict) else {}
    out: dict[str, Any] = {}
    # exact field names win, then aliases in priority order
    for field, names in ALIASES.items():
        for name in names:
            if name in flat and flat[name] not in (None, "", [], {}):
                val = flat[name]
                if isinstance(val, dict) and field != "line_items":
                    continue
                out[field] = val
                break
    return out


def _to_num(v: Any) -> float | None:
    if v is None or v == "" or isinstance(v, bool):
        return None
    if isinstance(v, (int, float)):
        return round(float(v), 4)
    s = str(v).strip()
    neg = s.startswith("(") and s.endswith(")") or s.startswith("-") or s.endswith("-") and not s.endswith("/-")
    s = s.replace("/-", "")
    m = re.search(r"\d[\d.,]*", s)
    if not m:
        return None
    s = m.group(0).rstrip(".,")
    if "," in s and "." in s and s.rfind(",") > s.rfind("."):     # 1.234,56
        s = s.replace(".", "").replace(",", ".")
    else:
        s = s.replace(",", "")
    if s.count(".") > 1:
        s = s.replace(".", "", s.count(".") - 1)
    try:
        n = round(float(s), 4)
    except ValueError:
        return None
    return -n if neg else n


_MONTHS = {m: i for i, m in enumerate(["jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec"], 1)}


def _to_date(v: Any) -> str | None:
    if not v:
        return None
    s = str(v).strip()
    try:
        return date.fromisoformat(s[:10]).isoformat()
    except ValueError:
        pass
    m = re.match(r"^(\d{4})[/.\-](\d{1,2})[/.\-](\d{1,2})", s)
    if m:
        y, mo, d = map(int, m.groups())
        return _safe_date(y, mo, d)
    m = re.match(r"^(\d{1,2})[/.\-](\d{1,2})[/.\-](\d{2,4})", s)
    if m:
        a, b, y = map(int, m.groups())
        y = y + 2000 if y < 100 else y
        day, mon = (a, b) if a > 12 or b <= 12 else (b, a)     # day-first unless impossible
        return _safe_date(y, mon, day)
    m = re.match(r"^(\d{1,2})(?:st|nd|rd|th)?[\s\-]+([A-Za-z]{3,})[\s,\-]+(\d{2,4})", s)     # 14 Nov 2026
    if m and m.group(2)[:3].lower() in _MONTHS:
        y = int(m.group(3)); y = y + 2000 if y < 100 else y
        return _safe_date(y, _MONTHS[m.group(2)[:3].lower()], int(m.group(1)))
    m = re.match(r"^([A-Za-z]{3,})[\s\-]+(\d{1,2})(?:st|nd|rd|th)?,?[\s\-]+(\d{2,4})", s)     # Nov 14, 2026
    if m and m.group(1)[:3].lower() in _MONTHS:
        y = int(m.group(3)); y = y + 2000 if y < 100 else y
        return _safe_date(y, _MONTHS[m.group(1)[:3].lower()], int(m.group(2)))
    return None


def _safe_date(y: int, m: int, d: int) -> str | None:
    try:
        return datetime(y, m, d).date().isoformat()
    except ValueError:
        return None


def _to_str(v: Any) -> str | None:
    if v is None or isinstance(v, (dict, list)):
        return None
    s = str(v).strip()
    return None if s.lower() in ("", "null", "none", "n/a", "na", "-") else s


_CURRENCY = {"rs": "PKR", "rs.": "PKR", "rupees": "PKR", "pkr": "PKR", "$": "USD", "us$": "USD", "usd": "USD",
             "€": "EUR", "£": "GBP", "aed": "AED", "dhs": "AED", "sar": "SAR", "inr": "INR", "₹": "INR"}


def _to_currency(v: Any) -> str | None:
    s = _to_str(v)
    if not s:
        return None
    low = s.lower()
    if low in _CURRENCY:
        return _CURRENCY[low]
    letters = re.sub(r"[^A-Za-z]", "", s).upper()
    return letters[:3] if len(letters) >= 3 else None


def _doc_type(v: Any) -> str:
    s = _key(v or "")
    if "statement" in s or "bank" in s:
        return "bank_statement"
    if "credit" in s:
        return "credit_note"
    if "table" in s or "sheet" in s or "register" in s or "report" in s or "list" in s or "ledger" in s:
        return "table"
    if "receipt" in s or "bill" in s:
        return "receipt"
    if "invoice" in s:
        return "invoice"
    return "other"


def normalize(raw: dict[str, Any]) -> dict[str, Any]:
    r = _remap(raw or {})
    out: dict[str, Any] = {"document_type": _doc_type(r.get("document_type"))}
    for f in ("vendor_name", "vendor_address", "vendor_tax_id", "customer_name", "invoice_number", "payment_method", "notes"):
        out[f] = _to_str(r.get(f))
    out["currency"] = _to_currency(r.get("currency"))
    for f in ("invoice_date", "due_date"):
        out[f] = _to_date(r.get(f))
    # Our own day-first parsing of the printed date beats the model's guess for short or ambiguous dates.
    printed = _to_date(r.get("invoice_date_as_printed"))
    if printed and not re.match(r"^\d{4}", str(r.get("invoice_date_as_printed")).strip()):
        out["invoice_date"] = printed
    elif printed and not out["invoice_date"]:
        out["invoice_date"] = printed
    for f in ("subtotal", "tax_amount", "discount", "total_amount"):
        out[f] = _to_num(r.get(f))
    if out["discount"] is not None:
        out["discount"] = abs(out["discount"])

    items = []
    raw_items = r.get("line_items") or []
    if isinstance(raw_items, dict):
        raw_items = list(raw_items.values())
    for it in raw_items if isinstance(raw_items, list) else []:
        if isinstance(it, str):
            items.append({"description": it.strip(), "quantity": None, "unit_price": None, "amount": None})
            continue
        if not isinstance(it, dict):
            continue
        m: dict[str, Any] = {}
        for k, v in it.items():
            f = _ITEM_LOOKUP.get(_key(k))
            if f and f not in m:
                m[f] = v
        row = {"description": _to_str(m.get("description")), "quantity": _to_num(m.get("quantity")),
               "unit_price": _to_num(m.get("unit_price")), "amount": _to_num(m.get("amount"))}
        if row["amount"] is None and row["quantity"] is not None and row["unit_price"] is not None:
            row["amount"] = round(row["quantity"] * row["unit_price"], 2)
        if row["description"] or row["amount"] is not None:
            items.append(row)
    out["line_items"] = items

    # Fill obvious gaps from arithmetic.
    if out["subtotal"] is None and items and out["document_type"] != "bank_statement":
        amounts = [i["amount"] for i in items if i["amount"] is not None]
        if amounts and len(amounts) == len(items):
            out["subtotal"] = round(sum(amounts), 2)
    if out["total_amount"] is None and out["subtotal"] is not None and out["tax_amount"] is not None:
        out["total_amount"] = round(out["subtotal"] + out["tax_amount"] - (out["discount"] or 0), 2)

    out["tables"] = [finalize_table(t) for t in _coerce_tables(r.get("tables")) if t["rows"]]

    conf = _to_num(r.get("confidence"))
    if conf is not None and conf > 10:      # given as a percentage
        conf = conf / 100
    out["confidence"] = max(0.0, min(1.0, conf)) if conf is not None else None
    out["warnings"] = check(out)
    return out


# ---------------------------------------------------------------- tables

def _coerce_tables(v: Any) -> list[dict[str, Any]]:
    """Accepts the shapes models produce: list of {title, columns, rows}, a single table, or rows as dicts."""
    if isinstance(v, dict):
        v = [v]
    tables = []
    for t in v if isinstance(v, list) else []:
        if not isinstance(t, dict):
            continue
        cols = t.get("columns") or t.get("headers") or t.get("header") or []
        rows = t.get("rows") or t.get("data") or []
        if rows and isinstance(rows[0], dict):           # rows given as objects
            if not cols:
                cols = list(rows[0].keys())
            rows = [[r.get(c, "") for c in cols] for r in rows if isinstance(r, dict)]
        cols = [_cell_text(c) or f"Column {i + 1}" for i, c in enumerate(cols)] if isinstance(cols, list) else []
        rows = [[_cell_text(c) for c in r] if isinstance(r, list) else [_cell_text(r)] for r in rows if r is not None]
        width = max([len(cols)] + [len(r) for r in rows]) if (cols or rows) else 0
        while len(cols) < width:
            cols.append(f"Column {len(cols) + 1}")
        rows = [(r + [""] * width)[:width] for r in rows]
        rows = [r for r in rows if any(c != "" for c in r)]
        tables.append({"title": _to_str(t.get("title") or t.get("name")), "columns": cols, "rows": rows})
    return tables


def _cell_text(v: Any) -> str:
    if v is None:
        return ""
    if isinstance(v, float) and v.is_integer():
        v = int(v)
    s = str(v).strip()
    return "" if s.lower() in ("null", "none") else s


_NUMERIC_CELL = re.compile(r"^\(?-?\s*(?:rs\.?|pkr|usd|aed|\$|€|£)?\s*-?\d[\d,]*(?:\.\d+)?\s*(?:/-)?\)?$", re.I)


def finalize_table(t: dict[str, Any]) -> dict[str, Any]:
    """Decides a type per column (number, date or text) and finds a totals row to check against."""
    cols, rows = t["columns"], t["rows"]
    types = []
    for ci in range(len(cols)):
        vals = [r[ci] if isinstance(r[ci], str) else str(r[ci]) for r in rows if r[ci] not in ("", None)]
        if not vals:
            types.append("text"); continue
        nums = sum(bool(_NUMERIC_CELL.match(v.replace(" ", ""))) for v in vals)
        dates = sum(_to_date(v) is not None for v in vals)
        head = cols[ci].lower()
        if dates >= 0.8 * len(vals) and (dates > nums or "date" in head):
            types.append("date")
        elif nums >= 0.8 * len(vals):
            types.append("number")
        else:
            types.append("text")
    t = {**t, "types": types}
    t["total_check"] = _table_total_check(t)
    return t


def _table_total_check(t: dict[str, Any]) -> str | None:
    """If the last row looks like a totals row, compare it with the column sum."""
    cols, rows, types = t["columns"], t["rows"], t["types"]
    if len(rows) < 3:
        return None
    last = rows[-1]
    filled = [i for i, c in enumerate(last) if str(c).strip()]
    label = " ".join(str(c) for c in last).lower()
    num_cols = [i for i in filled if types[i] == "number"]
    looks_total = "total" in label or (len(filled) <= max(2, len(cols) // 3) and num_cols)
    if not looks_total:
        return None
    for i in num_cols:
        stated = _to_num(last[i])
        col_vals = [_to_num(r[i]) for r in rows[:-1]]
        col_vals = [v for v in col_vals if v is not None]
        if stated is None or len(col_vals) < 2:
            continue
        s = round(sum(col_vals), 2)
        if abs(s - stated) > max(1.0, abs(stated) * 0.001):
            return f'"{cols[i]}" adds up to {s:,.2f} but the total row says {stated:,.2f}.'
    return None


def check(d: dict[str, Any]) -> list[str]:
    """Cheap arithmetic sanity checks so users know what to double-check."""
    w: list[str] = []
    tol = lambda x: max(1.0, abs(x) * 0.005)  # noqa: E731

    for t in d.get("tables") or []:
        if t.get("total_check"):
            w.append(t["total_check"])
    if d.get("document_type") == "table":
        if d.get("confidence") is not None and d["confidence"] < 0.7:
            w.append("Low confidence: please review this document carefully.")
        return w

    if d.get("total_amount") is None:
        w.append("Total amount not found.")
    if not d.get("invoice_date"):
        w.append("Date not found.")
    if not d.get("vendor_name"):
        w.append("Vendor not found.")

    if d.get("document_type") != "bank_statement":
        amounts = [i["amount"] for i in d.get("line_items", []) if i.get("amount") is not None]
        if amounts and d.get("subtotal") is not None:
            s = sum(amounts)
            if abs(s - d["subtotal"]) > tol(d["subtotal"]):
                w.append(f"Line items add up to {s:,.2f} but subtotal is {d['subtotal']:,.2f}.")
        if d.get("subtotal") is not None and d.get("total_amount") is not None:
            expected = d["subtotal"] + (d.get("tax_amount") or 0) - (d.get("discount") or 0)
            if abs(expected - d["total_amount"]) > tol(d["total_amount"]):
                w.append(f"Subtotal + tax - discount = {expected:,.2f} but total is {d['total_amount']:,.2f}.")
        for i, it in enumerate(d.get("line_items", []), 1):
            q, p, a = it.get("quantity"), it.get("unit_price"), it.get("amount")
            if None not in (q, p, a) and abs(q * p - a) > tol(a):
                w.append(f"Line {i}: quantity x unit price does not match amount.")

    if d.get("confidence") is not None and d["confidence"] < 0.7:
        w.append("Low confidence: please review this document carefully.")
    return w
