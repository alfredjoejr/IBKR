-- Run this in your Supabase project's SQL Editor (or via migration) for per-user watchlists and paper bot state.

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

create table if not exists public.user_bot_states (
  user_id uuid primary key references auth.users(id) on delete cascade,
  state jsonb not null default '{}'::jsonb,
  updated_at timestamptz not null default now(),
  constraint user_bot_states_state_object check (
    jsonb_typeof(state) = 'object'
    and octet_length(state::text) <= 32768
  )
);

alter table public.user_bot_states enable row level security;

revoke all on public.user_bot_states from anon, public;
grant select, insert, update on public.user_bot_states to authenticated;

drop policy if exists "Users can read own bot state" on public.user_bot_states;
create policy "Users can read own bot state"
  on public.user_bot_states
  for select
  to authenticated
  using ((select auth.uid()) = user_id);

drop policy if exists "Users can insert own bot state" on public.user_bot_states;
create policy "Users can insert own bot state"
  on public.user_bot_states
  for insert
  to authenticated
  with check ((select auth.uid()) = user_id);

drop policy if exists "Users can update own bot state" on public.user_bot_states;
create policy "Users can update own bot state"
  on public.user_bot_states
  for update
  to authenticated
  using ((select auth.uid()) = user_id)
  with check ((select auth.uid()) = user_id);

create table if not exists public.user_options_bot_states (
  user_id uuid primary key references auth.users(id) on delete cascade,
  state jsonb not null default '{}'::jsonb,
  updated_at timestamptz not null default now(),
  constraint user_options_bot_states_state_object check (
    jsonb_typeof(state) = 'object'
    and octet_length(state::text) <= 65536
  )
);

alter table public.user_options_bot_states enable row level security;

revoke all on public.user_options_bot_states from anon, public;
grant select, insert, update on public.user_options_bot_states to authenticated;

drop policy if exists "Users can read own options bot state" on public.user_options_bot_states;
create policy "Users can read own options bot state"
  on public.user_options_bot_states
  for select
  to authenticated
  using ((select auth.uid()) = user_id);

drop policy if exists "Users can insert own options bot state" on public.user_options_bot_states;
create policy "Users can insert own options bot state"
  on public.user_options_bot_states
  for insert
  to authenticated
  with check ((select auth.uid()) = user_id);

drop policy if exists "Users can update own options bot state" on public.user_options_bot_states;
create policy "Users can update own options bot state"
  on public.user_options_bot_states
  for update
  to authenticated
  using ((select auth.uid()) = user_id)
  with check ((select auth.uid()) = user_id);
