-- ReXtra initial schema

create table if not exists public.profiles (
  id          uuid primary key references auth.users(id) on delete cascade,
  email       text,
  plan        text not null default 'free' check (plan in ('free','starter','pro')),
  billing_customer_id text,
  created_at  timestamptz not null default now()
);

create table if not exists public.documents (
  id              uuid primary key default gen_random_uuid(),
  user_id         uuid not null references auth.users(id) on delete cascade,
  filename        text not null,
  media_type      text,
  file_size       integer,
  status          text not null default 'ready' check (status in ('ready','needs_review','reviewed')),
  document_type   text,
  vendor_name     text,
  vendor_address  text,
  vendor_tax_id   text,
  customer_name   text,
  invoice_number  text,
  invoice_date    date,
  due_date        date,
  currency        text,
  subtotal        numeric(18,4),
  tax_amount      numeric(18,4),
  discount        numeric(18,4),
  total_amount    numeric(18,4),
  payment_method  text,
  line_items      jsonb not null default '[]'::jsonb,
  notes           text,
  confidence      real,
  warnings        jsonb not null default '[]'::jsonb,
  model           text,
  input_tokens    integer,
  output_tokens   integer,
  created_at      timestamptz not null default now(),
  updated_at      timestamptz not null default now()
);

create index if not exists documents_user_created_idx
  on public.documents (user_id, created_at desc);

-- keep updated_at fresh
create or replace function public.touch_updated_at()
returns trigger language plpgsql
set search_path = ''
as $$
begin
  new.updated_at = now();
  return new;
end $$;

drop trigger if exists documents_touch on public.documents;
create trigger documents_touch before update on public.documents
  for each row execute function public.touch_updated_at();

-- create a profile row for every new sign-up
create or replace function public.handle_new_user()
returns trigger language plpgsql security definer
set search_path = ''
as $$
begin
  insert into public.profiles (id, email) values (new.id, new.email)
  on conflict (id) do nothing;
  return new;
end $$;

drop trigger if exists on_auth_user_created on auth.users;
create trigger on_auth_user_created after insert on auth.users
  for each row execute function public.handle_new_user();

-- Row Level Security: users can only ever see their own rows.
-- (The backend uses the service-role key and filters by user_id itself.)
alter table public.profiles  enable row level security;
alter table public.documents enable row level security;

drop policy if exists "own profile read" on public.profiles;
create policy "own profile read" on public.profiles
  for select to authenticated using ((select auth.uid()) = id);

drop policy if exists "own documents read" on public.documents;
create policy "own documents read" on public.documents
  for select to authenticated using ((select auth.uid()) = user_id);

drop policy if exists "own documents delete" on public.documents;
create policy "own documents delete" on public.documents
  for delete to authenticated using ((select auth.uid()) = user_id);
-- No insert/update policies: writes only go through the backend,
-- so users cannot change their own plan or fake usage.
