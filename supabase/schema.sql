-- Run this in your Supabase project's SQL Editor to store per-user watchlists securely.

create table if not exists public.user_watchlists (
  user_id uuid primary key references auth.users(id) on delete cascade,
  symbols jsonb not null default '[]'::jsonb,
  updated_at timestamptz not null default now()
);

alter table public.user_watchlists enable row level security;

drop policy if exists "Users can read own watchlist" on public.user_watchlists;
create policy "Users can read own watchlist"
  on public.user_watchlists
  for select
  using (auth.uid() = user_id);

drop policy if exists "Users can insert own watchlist" on public.user_watchlists;
create policy "Users can insert own watchlist"
  on public.user_watchlists
  for insert
  with check (auth.uid() = user_id);

drop policy if exists "Users can update own watchlist" on public.user_watchlists;
create policy "Users can update own watchlist"
  on public.user_watchlists
  for update
  using (auth.uid() = user_id)
  with check (auth.uid() = user_id);
