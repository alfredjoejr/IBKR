-- Run this in your Supabase project's SQL Editor (or via migration) to store per-user watchlists securely.

create table if not exists public.user_watchlists (
  user_id uuid primary key references auth.users(id) on delete cascade,
  symbols jsonb not null default '[]'::jsonb,
  updated_at timestamptz not null default now()
);

alter table public.user_watchlists enable row level security;

revoke all on public.user_watchlists from anon, public;
grant select, insert, update on public.user_watchlists to authenticated;

drop policy if exists "Users can read own watchlist" on public.user_watchlists;
create policy "Users can read own watchlist"
  on public.user_watchlists
  for select
  to authenticated
  using ((select auth.uid()) = user_id);

drop policy if exists "Users can insert own watchlist" on public.user_watchlists;
create policy "Users can insert own watchlist"
  on public.user_watchlists
  for insert
  to authenticated
  with check ((select auth.uid()) = user_id);

drop policy if exists "Users can update own watchlist" on public.user_watchlists;
create policy "Users can update own watchlist"
  on public.user_watchlists
  for update
  to authenticated
  using ((select auth.uid()) = user_id)
  with check ((select auth.uid()) = user_id);
