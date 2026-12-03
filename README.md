# ReXtra

Drop invoices, receipts or bank statements and get a clean Excel file. No accounts, nothing stored on the server.

**Stack:** FastAPI on Vercel · Groq vision model (or Anthropic Claude)

## How it works
1. The browser uploads a file to `POST /api/extract` (photos are shrunk in the browser first).
2. The vision model reads it (PDFs: text layer + rendered pages) and answers through a forced tool call, so the output always matches a fixed JSON schema.
3. `normalize()` cleans types and runs math checks (line items vs subtotal, subtotal + tax - discount vs total, qty x price).
4. The result goes back to the browser and is saved in localStorage. The file is discarded.
5. Edits are re-checked with `POST /api/check`; `POST /api/export` builds the Excel file (Summary + Line Items sheets).

Each IP address can process `DAILY_LIMIT_PER_IP` documents a day (in-memory per server instance).

## Environment variables
See `.env.example`.

## Local
`pip install -r requirements.txt && uvicorn app.main:app --reload`

## Tests
`python tests/test_core.py`
