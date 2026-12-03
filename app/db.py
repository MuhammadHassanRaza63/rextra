"""Thin async wrapper around Supabase Auth + PostgREST using the service-role key.

The service-role key bypasses Row Level Security, so every query here filters
by user_id explicitly. Never send this key to the browser.
"""
from __future__ import annotations

from datetime import datetime, timezone
from typing import Any

import httpx

from . import config


class AuthError(Exception):
    pass


def _rest_headers(prefer: str | None = None) -> dict[str, str]:
    key = config.SUPABASE_SERVICE_ROLE_KEY
    h = {"apikey": key, "Content-Type": "application/json"}
    # New sb_secret_ keys are not JWTs and must only go in the apikey header.
    # Legacy service_role JWTs also need the Authorization header.
    if not key.startswith("sb_secret_"):
        h["Authorization"] = f"Bearer {key}"
    if prefer:
        h["Prefer"] = prefer
    return h


async def get_user(access_token: str) -> dict[str, Any]:
    """Validates the user's Supabase JWT by asking Supabase Auth who it belongs to."""
    async with httpx.AsyncClient(timeout=15) as c:
        r = await c.get(
            f"{config.SUPABASE_URL}/auth/v1/user",
            headers={"apikey": config.SUPABASE_ANON_KEY, "Authorization": f"Bearer {access_token}"},
        )
    if r.status_code != 200:
        raise AuthError("Session expired. Please log in again.")
    return r.json()


async def _rest(method: str, path: str, *, params=None, json=None, prefer=None) -> Any:
    async with httpx.AsyncClient(timeout=20) as c:
        r = await c.request(
            method, f"{config.SUPABASE_URL}/rest/v1/{path}",
            params=params, json=json, headers=_rest_headers(prefer),
        )
    r.raise_for_status()
    return r.json() if r.content else None


# ---------------------------------------------------------------- profiles

async def get_profile(user_id: str, email: str | None = None) -> dict[str, Any]:
    rows = await _rest("GET", "profiles", params={"id": f"eq.{user_id}", "select": "*"})
    if rows:
        return rows[0]
    # Trigger normally creates it; this is a fallback.
    rows = await _rest("POST", "profiles", json={"id": user_id, "email": email},
                       prefer="return=representation,resolution=merge-duplicates")
    return rows[0]


def month_start() -> str:
    now = datetime.now(timezone.utc)
    return now.replace(day=1, hour=0, minute=0, second=0, microsecond=0).isoformat()


async def count_docs_this_month(user_id: str) -> int:
    async with httpx.AsyncClient(timeout=15) as c:
        r = await c.get(
            f"{config.SUPABASE_URL}/rest/v1/documents",
            params={"user_id": f"eq.{user_id}", "created_at": f"gte.{month_start()}", "select": "id"},
            headers={**_rest_headers("count=exact"), "Range": "0-0"},
        )
    r.raise_for_status()
    # Content-Range: 0-0/42
    total = r.headers.get("content-range", "*/0").split("/")[-1]
    return int(total) if total.isdigit() else 0


# ---------------------------------------------------------------- documents

LIST_FIELDS = ("id,filename,status,document_type,vendor_name,invoice_number,invoice_date,"
               "currency,total_amount,warnings,created_at")


async def insert_document(row: dict[str, Any]) -> dict[str, Any]:
    rows = await _rest("POST", "documents", json=row, prefer="return=representation")
    return rows[0]


async def list_documents(user_id: str, limit: int = 200) -> list[dict[str, Any]]:
    return await _rest("GET", "documents", params={
        "user_id": f"eq.{user_id}", "select": LIST_FIELDS,
        "order": "created_at.desc", "limit": str(limit),
    })


async def get_documents(user_id: str, ids: list[str] | None = None) -> list[dict[str, Any]]:
    params = {"user_id": f"eq.{user_id}", "select": "*", "order": "created_at.desc"}
    if ids:
        params["id"] = f"in.({','.join(ids)})"
    return await _rest("GET", "documents", params=params)


async def update_document(user_id: str, doc_id: str, patch: dict[str, Any]) -> dict[str, Any] | None:
    rows = await _rest("PATCH", "documents",
                       params={"id": f"eq.{doc_id}", "user_id": f"eq.{user_id}"},
                       json=patch, prefer="return=representation")
    return rows[0] if rows else None


async def delete_document(user_id: str, doc_id: str) -> None:
    await _rest("DELETE", "documents", params={"id": f"eq.{doc_id}", "user_id": f"eq.{user_id}"})
