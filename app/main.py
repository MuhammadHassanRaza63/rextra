"""ReXtra: AI invoice & receipt extractor. No accounts, nothing stored on the server.

Run locally:  uvicorn app.main:app --reload
"""
from __future__ import annotations

import logging
import re
import time
import uuid
from collections import defaultdict, deque
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import httpx
from fastapi import FastAPI, File, HTTPException, Request, UploadFile
from fastapi.responses import FileResponse, RedirectResponse, Response
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from . import config, excel, extractor

log = logging.getLogger("rextra")
logging.basicConfig(level=logging.INFO)

STATIC = Path(__file__).resolve().parent.parent / "static"
app = FastAPI(title=config.APP_NAME, docs_url=None, redoc_url=None)
app.mount("/static", StaticFiles(directory=STATIC), name="static")


# ---------------------------------------------------------------- pages

def _page(name: str):
    return lambda: FileResponse(STATIC / name)


for route, page in {"/": "index.html", "/privacy": "privacy.html", "/terms": "terms.html"}.items():
    app.add_api_route(route, _page(page), methods=["GET"], include_in_schema=False)


@app.get("/app", include_in_schema=False)
@app.get("/login", include_in_schema=False)
def _old_routes():
    return RedirectResponse("/#workspace", status_code=308)


@app.get("/healthz")
def healthz():
    return {"ok": True}


@app.get("/api/config")
def public_config():
    return {
        "app_name": config.APP_NAME,
        "max_file_mb": config.MAX_FILE_MB,
        "daily_limit": config.DAILY_LIMIT_PER_IP,
        "support_email": config.SUPPORT_EMAIL,
    }


# ---------------------------------------------------------------- per-IP daily limit
# In-memory, so it is per server instance. Good enough to stop casual abuse of the
# free AI quota; use Redis/Upstash for a strict limit across instances.

_hits: dict[str, deque[float]] = defaultdict(deque)
DAY = 24 * 3600


def _client_ip(request: Request) -> str:
    fwd = request.headers.get("x-forwarded-for", "")
    return fwd.split(",")[0].strip() or (request.client.host if request.client else "unknown")


def _check_limit(ip: str) -> None:
    now = time.time()
    q = _hits[ip]
    while q and now - q[0] > DAY:
        q.popleft()
    if len(q) >= config.DAILY_LIMIT_PER_IP:
        hours = max(1, round((DAY - (now - q[0])) / 3600))
        raise HTTPException(429, f"Daily limit of {config.DAILY_LIMIT_PER_IP} documents reached. "
                                 f"Try again in about {hours} hour{'s' if hours > 1 else ''}.")
    q.append(now)


# ---------------------------------------------------------------- extraction

DATA_FIELDS = (
    "document_type", "vendor_name", "vendor_address", "vendor_tax_id", "customer_name",
    "invoice_number", "invoice_date", "due_date", "currency", "subtotal", "tax_amount",
    "discount", "total_amount", "payment_method", "line_items", "tables", "notes", "confidence", "warnings",
)


def _safe_name(name: str | None) -> str:
    name = (name or "document").split("/")[-1].split("\\")[-1]
    return re.sub(r"[^\w.\- ()]", "_", name)[:120] or "document"


@app.post("/api/extract")
async def extract(request: Request, file: list[UploadFile] = File(...), debug: bool = False):
    """One document. Several files in one request = pages of the same document (e.g. a live scan)."""
    if len(file) > config.GROQ_MAX_IMAGES:
        raise HTTPException(400, f"Up to {config.GROQ_MAX_IMAGES} pages per document.")
    pages: list[tuple[bytes, str]] = []
    total = 0
    for f in file:
        media_type = (f.content_type or "").lower()
        if media_type == "image/jpg":
            media_type = "image/jpeg"
        if media_type not in config.ALLOWED_TYPES:
            raise HTTPException(415, "Upload a PDF, JPG, PNG or WEBP file. iPhone HEIC photos: export as JPG first.")
        data = await f.read(config.MAX_FILE_MB * 1024 * 1024 + 1)
        total += len(data)
        if total > config.MAX_FILE_MB * 1024 * 1024:
            raise HTTPException(413, f"This upload is larger than {config.MAX_FILE_MB} MB.")
        if not data:
            raise HTTPException(400, "This file is empty.")
        pages.append((data, media_type))

    _check_limit(_client_ip(request))

    try:
        result = await extractor.extract_pages(pages, debug=debug)
    except extractor.BusyError as e:
        _hits[_client_ip(request)].pop()          # don't count a document we couldn't process
        raise HTTPException(503, str(e), headers={"Retry-After": str(int(e.retry_after))})
    except extractor.ExtractionError as e:
        raise HTTPException(422, str(e))
    except httpx.HTTPError:
        log.exception("AI request failed")
        raise HTTPException(504, "The AI service took too long. Try again.")

    raw = result.pop("_raw", None)
    name = _safe_name(file[0].filename)
    if len(file) > 1:
        name = f"{name} (+{len(file) - 1} pages)"
    # Files are never stored. The result goes back to the browser, which keeps it.
    out = {
        "id": str(uuid.uuid4()),
        "filename": name,
        "created_at": datetime.now(timezone.utc).isoformat(),
        "status": "needs_review" if result.get("warnings") else "ready",
        **{k: result.get(k) for k in DATA_FIELDS},
    }
    if debug and raw:
        out["_raw"] = raw
    return out


class Doc(BaseModel):
    model_config = {"extra": "allow"}
    id: str | None = None
    filename: str | None = None


@app.post("/api/check")
async def check(doc: Doc):
    """Re-cleans a document after the user edits it and recomputes warnings."""
    raw = doc.model_dump()
    raw["confidence"] = 1.0  # a person has reviewed it
    clean = extractor.normalize(raw)
    return {**{k: raw.get(k) for k in ("id", "filename", "created_at")},
            **{k: clean.get(k) for k in DATA_FIELDS}, "status": "reviewed"}


class ExportRequest(BaseModel):
    documents: list[dict[str, Any]] = Field(max_length=2000)


@app.post("/api/export")
async def export_xlsx(req: ExportRequest):
    if not req.documents:
        raise HTTPException(400, "Nothing to export yet.")
    content = excel.build_workbook(req.documents)
    return Response(
        content,
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": f'attachment; filename="{config.APP_NAME}-export.xlsx"'},
    )
