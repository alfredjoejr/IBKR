import { supabase } from './lib/supabase'

export type AccountSummary = {
  net_liquidation: number
  cash: number
  buying_power: number
  daily_pnl: number | null
  unrealized_pnl: number | null
  currency: string
}

export type Position = {
  symbol: string
  name: string
  quantity: number
  avg_cost: number | null
  market_price: number | null
  market_value: number | null
  unrealized_pnl: number | null
  change_pct: number | null
}

export type HistoryPoint = {
  date: string
  value: number
}

export type DashboardData = {
  mode: 'paper'
  last_updated: string
  account: AccountSummary
  positions: Position[]
  equity_curve: HistoryPoint[]
}

export type ResearchBrief = {
  question: string
  symbols: string[]
  generated_at: string
  summary: string
  model: string
  sections: {
    news: ResearchNewsSection[]
    market_signals: ResearchMarketSection[]
    analyst_ratings: ResearchAnalystSection[]
    upcoming_catalysts: ResearchCatalystSection[]
  }
}

export type ResearchNewsSection = {
  symbol: string
  status: 'available' | 'no_data' | 'unavailable'
  error?: string
  items: {
    headline: string | null
    summary: string | null
    source: string | null
    source_url: string | null
    published_at: string | null
  }[]
  provider: string
  source_url: string
  retrieved_at: string
  freshness: string
}

export type ResearchMarketSection = {
  symbol: string
  status: 'available' | 'no_data' | 'unavailable'
  error?: string
  current_price: number | null
  change: number | null
  change_pct: number | null
  latest_daily_return_pct: number | null
  latest_volume_vs_20_day_average: number | null
  observed_at: string | null
  provider: string
  source_url: string
  retrieved_at: string
  freshness: string
}

export type ResearchAnalystSection = {
  symbol: string
  status: 'available' | 'no_data' | 'unavailable'
  error?: string
  ratings: {
    period: string | null
    strong_buy: number | null
    buy: number | null
    hold: number | null
    sell: number | null
    strong_sell: number | null
  }[]
  provider: string
  source_url: string
  observed_at: string | null
  retrieved_at: string
  freshness: string
}

export type ResearchCatalystSection = {
  symbol: string
  status: 'available' | 'no_data' | 'unavailable'
  error?: string
  events: {
    event: string
    date: string | null
    hour: string | null
    quarter: number | null
    year: number | null
    eps_estimate: number | null
    revenue_estimate: number | null
    symbol: string
  }[]
  scope: string
  provider: string
  source_url: string
  retrieved_at: string
  freshness: string
}

async function request<T>(path: string, init?: RequestInit): Promise<T> {
  const session = supabase ? (await supabase.auth.getSession()).data.session : null
  const token = session?.access_token
  const authHeader: Record<string, string> = token
    ? { Authorization: `Bearer ${token}` }
    : {}

  const response = await fetch(path, {
    ...init,
    headers: {
      'Content-Type': 'application/json',
      ...authHeader,
      ...init?.headers,
    },
  })

  if (!response.ok) {
    const payload = (await response.json().catch(() => null)) as
      | { detail?: string }
      | null
    const detail = payload?.detail ?? `Request failed (${response.status}).`
    if (response.status === 401 && supabase) {
      await supabase.auth.signOut()
    }
    throw new Error(detail)
  }

  return (await response.json()) as T
}

export function getDashboard() {
  return request<DashboardData>('/api/dashboard')
}

export async function getHistory(symbol: string) {
  const response = await request<{ bars: HistoryPoint[] }>(
    `/api/market/${encodeURIComponent(symbol)}/history`,
  )
  return response.bars
}

export type AssistantHistoryTurn = {
  question: string
  answer: string
}

export function askAssistant(
  question: string,
  history: AssistantHistoryTurn[] = [],
) {
  return request<{ answer: string; model: string; route: string }>('/api/assistant', {
    method: 'POST',
    body: JSON.stringify({ question, history }),
  })
}

export type WatchlistRatings = {
  strong_buy: number
  buy: number
  hold: number
  sell: number
  strong_sell: number
  period: string | null
}

export type WatchlistPriceTarget = {
  mean: number
  high: number | null
  low: number | null
}

export type WatchlistItem = {
  symbol: string
  name: string | null
  exchange: string | null
  currency: string | null
  price: number | null
  change: number | null
  change_pct: number | null
  observed_at: string | null
  price_target: WatchlistPriceTarget | null
  upside_pct: number | null
  analyst_count: number | null
  ratings: WatchlistRatings | null
  consensus: 'Strong Buy' | 'Buy' | 'Hold' | 'Sell' | 'Strong Sell' | null
  status: 'available' | 'unavailable'
  error?: string
}

export type SymbolSearchResult = {
  symbol: string
  description: string
  type: string
}

export function getWatchlist(symbols: string[]) {
  const encoded = encodeURIComponent(symbols.join(','))
  return request<{ items: WatchlistItem[]; retrieved_at: string }>(
    `/api/watchlist?symbols=${encoded}`,
  )
}

export function searchSymbols(query: string) {
  return request<{ results: SymbolSearchResult[] }>(
    `/api/symbols/search?q=${encodeURIComponent(query)}`,
  )
}

export function getSavedWatchlistSymbols() {
  return request<{ symbols: string[] }>('/api/watchlist/symbols')
}

export function saveWatchlistSymbols(symbols: string[]) {
  return request<{ symbols: string[] }>('/api/watchlist/symbols', {
    method: 'PUT',
    body: JSON.stringify({ symbols }),
  })
}

export function getResearch(question: string) {
  return request<ResearchBrief>('/api/research', {
    method: 'POST',
    body: JSON.stringify({ question }),
  })
}
