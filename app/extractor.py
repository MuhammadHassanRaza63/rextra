"""Turns an invoice / receipt / statement file into structured data using Claude.

Claude is forced to answer through a tool call, so the output always matches
INVOICE_SCHEMA. normalize() then cleans types and adds sanity-check warnings.
"""
from __future__ import annotations

import base64
import json
import logging
import re
from datetime import date
from typing import Any

import httpx

from . import config

log = logging.getLogger("rextra.extractor")

ANTHROPIC_URL = "https://api.anthropic.com/v1/messages"

_num = {"type": ["number", "null"]}
_str = {"type": ["string", "null"]}

INVOICE_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "document_type": {
            "type": "string",
            "enum": ["invoice", "receipt", "bank_statement", "credit_note", "other"],
        },
        "vendor_name": _str,
        "vendor_address": _str,
        "vendor_tax_id": {**_str, "description": "NTN / VAT / GST / EIN number of the seller"},
        "customer_name": _str,
        "invoice_number": _str,
        "invoice_date": {**_str, "description": "ISO format YYYY-MM-DD"},
        "due_date": {**_str, "description": "ISO format YYYY-MM-DD"},
        "currency": {**_str, "description": "ISO 4217 code, e.g. PKR, USD, EUR"},
        "subtotal": _num,
        "tax_amount": _num,
        "discount": _num,
        "total_amount": _num,
        "payment_method": _str,
        "line_items": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "description": _str,
                    "quantity": _num,
                    "unit_price": _num,
                    "amount": _num,
                },
                "required": ["description", "amount"],
            },
        },
        "notes": {**_str, "description": "Anything important that does not fit other fields"},
        "confidence": {
            "type": "number",
            "description": "0 to 1: how sure you are the extraction is correct and complete",
        },
    },
    "required": ["document_type", "vendor_name", "total_amount", "currency", "line_items", "confidence"],
}

SYSTEM_PROMPT = """You are a meticulous accounting data-entry expert.
Extract data from the attached financial document exactly as printed.
Rules:
- Never invent values. Use null when a field is missing or unreadable.
- Dates must be YYYY-MM-DD. Interpret ambiguous dates using the document's country conventions.
- Numbers must be plain numbers (no currency symbols, no thousands separators).
- Currency: infer from symbols, country or text (Rs/PKR -> PKR, $ -> USD unless clearly another dollar).
- For bank statements put each transaction in line_items (description = date + narration, amount = signed value).
- The document may be in English, Urdu or another language; output field values in their original language except dates and numbers.
Always respond by calling the record_document tool."""


class ExtractionError(Exception):
    pass


async def extract(file_bytes: bytes, media_type: str) -> dict[str, Any]:
    if media_type not in config.ALLOWED_TYPES:
        raise ExtractionError(f"Unsupported file type: {media_type}")
    if config.AI_PROVIDER == "anthropic":
        return await _extract_anthropic(file_bytes, media_type)
    return await _extract_groq(file_bytes, media_type)


# ---------------------------------------------------------------- Groq (OpenAI-compatible)

GROQ_URL = "https://api.groq.com/openai/v1/chat/completions"


async def _extract_groq(file_bytes: bytes, media_type: str) -> dict[str, Any]:
    if not config.GROQ_API_KEY:
        raise ExtractionError("AI service is not configured.")
    from . import files

    content: list[dict[str, Any]] = []
    images: list[str] = []
    note = ""
    try:
        if media_type == "application/pdf":
            text = files.pdf_text(file_bytes)
            images = files.pdf_page_images(file_bytes, config.GROQ_MAX_IMAGES)
            if text:
                note = f"Text layer extracted from the PDF (use it together with the page images):\n\n{text[:60000]}"
            if not text and not images:
                raise ExtractionError("This PDF looks scanned. Please upload it as a JPG or PNG photo instead.")
        else:
            images = [files.image_to_jpeg_b64(file_bytes)]
    except ExtractionError:
        raise
    except Exception:
        raise ExtractionError("Could not open this file. Is it damaged or password-protected?")

    content.append({"type": "text", "text": "Extract all data from this document." + (f"\n\n{note}" if note else "")})
    for b64 in images[: config.GROQ_MAX_IMAGES]:
        content.append({"type": "image_url", "image_url": {"url": f"data:image/jpeg;base64,{b64}"}})

    payload = {
        "model": config.GROQ_MODEL,
        "temperature": 0,
        "max_completion_tokens": 8000,
        "messages": [
            {"role": "system", "content": SYSTEM_PROMPT},
            {"role": "user", "content": content},
        ],
        "tools": [{
            "type": "function",
            "function": {
                "name": "record_document",
                "description": "Record the structured data extracted from the document.",
                "parameters": INVOICE_SCHEMA,
            },
        }],
        "tool_choice": {"type": "function", "function": {"name": "record_document"}},
    }
    headers = {"Authorization": f"Bearer {config.GROQ_API_KEY}", "Content-Type": "application/json"}

    async with httpx.AsyncClient(timeout=120) as client:
        resp = await client.post(GROQ_URL, json=payload, headers=headers)

    if resp.status_code == 429:
        raise ExtractionError("We're getting a lot of requests right now. Please try again in a minute.")
    if resp.status_code != 200:
        log.error("Groq error %s: %s", resp.status_code, resp.text[:800])
        raise ExtractionError(f"AI service error ({resp.status_code}). Please try again.")

    body = resp.json()
    msg = (body.get("choices") or [{}])[0].get("message", {})
    raw = None
    for call in msg.get("tool_calls") or []:
        if call.get("function", {}).get("name") == "record_document":
            raw = _parse_json(call["function"].get("arguments"))
            break
    if raw is None:  # some models answer in plain JSON instead of a tool call
        raw = _parse_json(msg.get("content"))
    if not isinstance(raw, dict):
        raise ExtractionError("Could not read this document. Try a clearer scan.")

    data = normalize(raw)
    usage = body.get("usage", {})
    data["_meta"] = {
        "model": body.get("model"),
        "input_tokens": usage.get("prompt_tokens"),
        "output_tokens": usage.get("completion_tokens"),
    }
    return data


def _parse_json(value: Any) -> Any:
    if isinstance(value, dict):
        return value
    if not value or not isinstance(value, str):
        return None
    s = re.sub(r"<think>.*?</think>", "", value, flags=re.S).strip()
    m = re.search(r"\{.*\}", s, flags=re.S)
    if not m:
        return None
    try:
        return json.loads(m.group(0))
    except json.JSONDecodeError:
        return None


# ---------------------------------------------------------------- Anthropic

async def _extract_anthropic(file_bytes: bytes, media_type: str) -> dict[str, Any]:
    if not config.ANTHROPIC_API_KEY:
        raise ExtractionError("AI service is not configured.")
    kind = config.ALLOWED_TYPES[media_type]
    b64 = base64.standard_b64encode(file_bytes).decode()
    file_block = {"type": kind, "source": {"type": "base64", "media_type": media_type, "data": b64}}

    payload = {
        "model": config.ANTHROPIC_MODEL,
        "max_tokens": 8000,
        "system": SYSTEM_PROMPT,
        "tools": [{
            "name": "record_document",
            "description": "Record the structured data extracted from the document.",
            "input_schema": INVOICE_SCHEMA,
        }],
        "tool_choice": {"type": "tool", "name": "record_document"},
        "messages": [{
            "role": "user",
            "content": [file_block, {"type": "text", "text": "Extract all data from this document."}],
        }],
    }
    headers = {
        "x-api-key": config.ANTHROPIC_API_KEY,
        "anthropic-version": "2023-06-01",
        "content-type": "application/json",
    }

    async with httpx.AsyncClient(timeout=120) as client:
        resp = await client.post(ANTHROPIC_URL, json=payload, headers=headers)

    if resp.status_code != 200:
        log.error("Anthropic error %s: %s", resp.status_code, resp.text[:800])
        raise ExtractionError(f"AI service error ({resp.status_code}). Please try again.")

    body = resp.json()
    for block in body.get("content", []):
        if block.get("type") == "tool_use" and block.get("name") == "record_document":
            data = normalize(block.get("input", {}))
            usage = body.get("usage", {})
            data["_meta"] = {
                "model": body.get("model"),
                "input_tokens": usage.get("input_tokens"),
                "output_tokens": usage.get("output_tokens"),
            }
            return data
    raise ExtractionError("Could not read this document. Try a clearer scan.")


# ---------------------------------------------------------------- cleaning

def _to_num(v: Any) -> float | None:
    if v is None or v == "":
        return None
    if isinstance(v, (int, float)):
        return round(float(v), 4)
    s = re.sub(r"[^\d.\-]", "", str(v).replace(",", ""))
    try:
        return round(float(s), 4) if s not in ("", "-", ".") else None
    except ValueError:
        return None


def _to_date(v: Any) -> str | None:
    if not v:
        return None
    s = str(v).strip()[:10]
    try:
        return date.fromisoformat(s).isoformat()
    except ValueError:
        return None


def _to_str(v: Any) -> str | None:
    if v is None:
        return None
    s = str(v).strip()
    return s or None


def normalize(raw: dict[str, Any]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    out["document_type"] = raw.get("document_type") or "other"
    for f in ("vendor_name", "vendor_address", "vendor_tax_id", "customer_name",
              "invoice_number", "payment_method", "notes"):
        out[f] = _to_str(raw.get(f))
    cur = _to_str(raw.get("currency"))
    out["currency"] = cur.upper()[:3] if cur else None
    for f in ("invoice_date", "due_date"):
        out[f] = _to_date(raw.get(f))
    for f in ("subtotal", "tax_amount", "discount", "total_amount"):
        out[f] = _to_num(raw.get(f))

    items = []
    for it in raw.get("line_items") or []:
        if not isinstance(it, dict):
            continue
        items.append({
            "description": _to_str(it.get("description")),
            "quantity": _to_num(it.get("quantity")),
            "unit_price": _to_num(it.get("unit_price")),
            "amount": _to_num(it.get("amount")),
        })
    out["line_items"] = items

    conf = _to_num(raw.get("confidence"))
    out["confidence"] = max(0.0, min(1.0, conf)) if conf is not None else None
    out["warnings"] = check(out)
    return out


def check(d: dict[str, Any]) -> list[str]:
    """Cheap arithmetic sanity checks so users know what to double-check."""
    w: list[str] = []
    tol = lambda x: max(0.02, abs(x) * 0.005)  # noqa: E731

    if d.get("total_amount") is None:
        w.append("Total amount not found.")
    if not d.get("invoice_date"):
        w.append("Date not found.")

    if d.get("document_type") != "bank_statement":
        amounts = [i["amount"] for i in d.get("line_items", []) if i.get("amount") is not None]
        if amounts and d.get("subtotal") is not None:
            s = sum(amounts)
            if abs(s - d["subtotal"]) > tol(d["subtotal"]):
                w.append(f"Line items add up to {s:,.2f} but subtotal is {d['subtotal']:,.2f}.")
        if d.get("subtotal") is not None and d.get("total_amount") is not None:
            expected = d["subtotal"] + (d.get("tax_amount") or 0) - (d.get("discount") or 0)
            if abs(expected - d["total_amount"]) > tol(d["total_amount"]):
                w.append(
                    f"Subtotal + tax - discount = {expected:,.2f} but total is {d['total_amount']:,.2f}."
                )
        for i, it in enumerate(d.get("line_items", []), 1):
            q, p, a = it.get("quantity"), it.get("unit_price"), it.get("amount")
            if None not in (q, p, a) and abs(q * p - a) > tol(a):
                w.append(f"Line {i}: quantity x unit price does not match amount.")

    if (d.get("confidence") or 1) < 0.7:
        w.append("Low confidence: please review this document carefully.")
    return w
