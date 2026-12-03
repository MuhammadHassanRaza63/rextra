"""ReXtra: AI invoice & receipt extractor.

Run locally:  uvicorn app.main:app --reload
"""
from __future__ import annotations

import logging
import re
from pathlib import Path
from typing import Any

import httpx
from fastapi import Depends, FastAPI, File, Header, HTTPException, Query, UploadFile
from fastapi.responses import FileResponse, JSONResponse, Response
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

from . import config, db, excel, extractor

log = logging.getLogger("rextra")
logging.basicConfig(level=logging.INFO)

STATIC = Path(__file__).resolve().parent.parent / "static"
app = FastAPI(title=config.APP_NAME, docs_url=None, redoc_url=None)
app.mount("/static", StaticFiles(directory=STATIC), name="static")


# ---------------------------------------------------------------- pages

def _page(name: str):
    return lambda: FileResponse(STATIC / name)


for route, page in {
    "/": "index.html", "/login": "login.html", "/app": "app.html",
    "/privacy": "privacy.html", "/terms": "terms.html",
}.items():
    app.add_api_route(route, _page(page), methods=["GET"], include_in_schema=False)


@app.get("/healthz")
def healthz():
    return {"ok": True}


@app.get("/api/config")
def public_config():
    """Values the browser needs. Only public keys here."""
    return {
        "app_name": config.APP_NAME,
        "supabase_url": config.SUPABASE_URL,
        "supabase_anon_key": config.SUPABASE_ANON_KEY,
        "plans": config.PLAN_LIMITS,
        "checkout": {"starter": config.CHECKOUT_URL_STARTER, "pro": config.CHECKOUT_URL_PRO},
        "support_email": config.SUPPORT_EMAIL,
        "max_file_mb": config.MAX_FILE_MB,
    }


# ---------------------------------------------------------------- auth

async def current_user(authorization: str = Header(default="")) -> dict[str, Any]:
    if not authorization.lower().startswith("bearer "):
        raise HTTPException(401, "Not logged in.")
    try:
        return await db.get_user(authorization[7:])
    except db.AuthError as e:
        raise HTTPException(401, str(e))


@app.exception_handler(httpx.HTTPStatusError)
async def _db_error(_, exc: httpx.HTTPStatusError):
    log.error("Database error: %s %s", exc.response.status_code, exc.response.text[:500])
    return JSONResponse({"detail": "Database error. Please try again."}, status_code=500)


# ---------------------------------------------------------------- account

@app.get("/api/me")
async def me(user=Depends(current_user)):
    profile = await db.get_profile(user["id"], user.get("email"))
    used = await db.count_docs_this_month(user["id"])
    plan = profile.get("plan") or "free"
    return {
        "email": user.get("email"),
        "plan": plan,
        "used": used,
        "limit": config.PLAN_LIMITS.get(plan, config.PLAN_LIMITS["free"]),
    }


# ---------------------------------------------------------------- extraction

DATA_FIELDS = (
    "document_type", "vendor_name", "vendor_address", "vendor_tax_id", "customer_name",
    "invoice_number", "invoice_date", "due_date", "currency", "subtotal", "tax_amount",
    "discount", "total_amount", "payment_method", "line_items", "notes", "confidence", "warnings",
)


def _safe_name(name: str | None) -> str:
    name = (name or "document").split("/")[-1].split("\\")[-1]
    return re.sub(r"[^\w.\- ()]", "_", name)[:120] or "document"


@app.post("/api/extract")
async def extract(file: UploadFile = File(...), user=Depends(current_user)):
    profile = await db.get_profile(user["id"], user.get("email"))
    plan = profile.get("plan") or "free"
    limit = config.PLAN_LIMITS.get(plan, config.PLAN_LIMITS["free"])
    if await db.count_docs_this_month(user["id"]) >= limit:
        raise HTTPException(402, f"You've used all {limit} documents in your {plan} plan this month. "
                                 "Upgrade to keep going.")

    media_type = (file.content_type or "").lower()
    if media_type == "image/jpg":
        media_type = "image/jpeg"
    if media_type not in config.ALLOWED_TYPES:
        raise HTTPException(415, "Please upload a PDF, JPG, PNG or WEBP file. "
                                 "iPhone HEIC photos: export as JPG first.")

    data = await file.read(config.MAX_FILE_MB * 1024 * 1024 + 1)
    if len(data) > config.MAX_FILE_MB * 1024 * 1024:
        raise HTTPException(413, f"File is larger than {config.MAX_FILE_MB} MB.")
    if not data:
        raise HTTPException(400, "The file is empty.")

    try:
        result = await extractor.extract(data, media_type)
    except extractor.ExtractionError as e:
        raise HTTPException(422, str(e))
    except httpx.HTTPError:
        raise HTTPException(504, "AI service timed out. Please try again.")

    meta = result.pop("_meta", {})
    # The file itself is never stored: only the extracted data.
    row = {
        "user_id": user["id"],
        "filename": _safe_name(file.filename),
        "media_type": media_type,
        "file_size": len(data),
        "status": "needs_review" if result.get("warnings") else "ready",
        "model": meta.get("model"),
        "input_tokens": meta.get("input_tokens"),
        "output_tokens": meta.get("output_tokens"),
        **{k: result.get(k) for k in DATA_FIELDS},
    }
    return await db.insert_document(row)


# ---------------------------------------------------------------- documents

@app.get("/api/documents")
async def list_documents(user=Depends(current_user)):
    return await db.list_documents(user["id"])


@app.get("/api/documents/{doc_id}")
async def get_document(doc_id: str, user=Depends(current_user)):
    rows = await db.get_documents(user["id"], [_uuid(doc_id)])
    if not rows:
        raise HTTPException(404, "Document not found.")
    return rows[0]


class DocumentPatch(BaseModel):
    document_type: str | None = None
    vendor_name: str | None = None
    vendor_address: str | None = None
    vendor_tax_id: str | None = None
    customer_name: str | None = None
    invoice_number: str | None = None
    invoice_date: str | None = None
    due_date: str | None = None
    currency: str | None = None
    subtotal: float | None = None
    tax_amount: float | None = None
    discount: float | None = None
    total_amount: float | None = None
    payment_method: str | None = None
    line_items: list[dict[str, Any]] | None = None
    notes: str | None = None


@app.patch("/api/documents/{doc_id}")
async def update_document(doc_id: str, patch: DocumentPatch, user=Depends(current_user)):
    rows = await db.get_documents(user["id"], [_uuid(doc_id)])
    if not rows:
        raise HTTPException(404, "Document not found.")
    merged = {**rows[0], **patch.model_dump(exclude_unset=True)}
    merged["confidence"] = 1.0  # a human has reviewed it
    clean = extractor.normalize(merged)
    update = {k: clean.get(k) for k in DATA_FIELDS}
    update["status"] = "reviewed"
    return await db.update_document(user["id"], doc_id, update)


@app.delete("/api/documents/{doc_id}")
async def delete_document(doc_id: str, user=Depends(current_user)):
    await db.delete_document(user["id"], _uuid(doc_id))
    return {"ok": True}


@app.get("/api/export.xlsx")
async def export_xlsx(ids: str | None = Query(default=None), user=Depends(current_user)):
    id_list = [_uuid(i) for i in ids.split(",") if i] if ids else None
    docs = await db.get_documents(user["id"], id_list)
    if not docs:
        raise HTTPException(404, "No documents to export.")
    content = excel.build_workbook(docs)
    return Response(
        content,
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": f'attachment; filename="{config.APP_NAME}-export.xlsx"'},
    )


_UUID = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$", re.I)


def _uuid(value: str) -> str:
    if not _UUID.match(value):
        raise HTTPException(400, "Invalid id.")
    return value
