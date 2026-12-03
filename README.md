# ReXtra

AI invoice, receipt and bank-statement extractor → clean Excel.

**Stack:** FastAPI · Supabase (Auth + Postgres) · Groq vision model (or Anthropic Claude) · Render

## How it works
1. User signs in with an email magic link (Supabase Auth).
2. Uploads PDF/images → `POST /api/extract` → the vision model reads the file (PDFs: text layer + rendered pages) and answers through a forced tool call, so the output always matches a fixed JSON schema.
3. `normalize()` cleans types and runs math checks (line items vs subtotal, subtotal + tax − discount vs total, qty × price).
4. Only the extracted data is saved; the file is discarded.
5. User reviews and edits in the dashboard, then exports to Excel (Summary sheet + Line Items sheet).

Plan limits (free 10 / starter 200 / pro 1000 docs per month) are enforced server-side.

## Setup
1. **Supabase:** run `supabase/migrations/001_init.sql`. Under Auth → URL Configuration, set the Site URL and add `https://YOUR-DOMAIN/login` to the redirect URLs.
2. **Env vars:** copy `.env.example`.
3. **Local:** `pip install -r requirements.txt && uvicorn app.main:app --reload`
4. **Deploy:** connect the repo on Render (uses `render.yaml`) and set the secret env vars.

## Upgrading a user to a paid plan (until payment webhooks are added)
```sql
update public.profiles set plan = 'starter' where email = 'customer@example.com';
```

## Before public launch
- Set up custom SMTP in Supabase Auth (e.g. Resend). The built-in email sender is rate-limited.
- Add your payment checkout links (`CHECKOUT_URL_STARTER`, `CHECKOUT_URL_PRO`).
- Point a custom domain at Render.

## Tests
`python tests/test_core.py`
