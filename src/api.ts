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

export type GridRung = {
  index: number
  price: string
  status: 'waiting_buy' | 'above_spot' | 'holding' | 'sell_only'
  filled_quantity: string
  entry_price: string | null
  target_sell_price: string | null
}

export type GridPreview = {
  symbol: string
  source: string
  current_price: string
  atr_14: string
  lower_price: string
  upper_price: string
  grid_step: string
  stop_loss_price: string
  grid_levels: number
  levels: string[]
}

export type PaperBotSettings = {
  symbol: string
  strategy: 'grid' | 'trend'
  budget: number
  poll_interval_seconds: number
  cache_ttl_seconds: number
  trend_window: number
  grid_mode: 'auto' | 'manual'
  grid_levels: number
  lower_price?: number
  upper_price?: number
  stop_loss_price?: number
  stop_loss_flatten: boolean
  above_spot_mode: 'dip_only' | 'seed_once'
  allow_fractional_shares?: boolean
}

export type PaperBotStatus = {
  state:
    | 'stopped'
    | 'starting'
    | 'running'
    | 'paused'
    | 'degraded'
    | 'stopping'
    | 'stopping_unknown'
    | 'unknown'
  symbol: string
  strategy: 'grid' | 'trend'
  budget: string
  poll_interval_seconds: number
  cache_ttl_seconds: number
  trend_window: number
  grid_mode: 'auto' | 'manual'
  grid_levels: number
  lower_price: string | null
  upper_price: string | null
  stop_loss_price: string | null
  stop_loss_flatten: boolean
  above_spot_mode: 'dip_only' | 'seed_once'
  allow_fractional_shares?: boolean
  market_hours_open: boolean | null
  last_price: string | null
  realized_pnl: string
  bot_held_quantity: string
  grid_rungs: GridRung[]
  started_at: string | null
  updated_at: string
  last_evaluation_at: string | null
  last_quote_observed_at: string | null
  quote_provider: string
  last_error: string | null
  metrics: {
    evaluations: number
    fresh_quotes: number
    quote_errors: number
    manual_position_blocks: number
    order_attempts: number
    order_errors: number
    grid_buys: number
    grid_sells: number
    stop_loss_triggers: number
    last_latency_ms: number | null
  }
  persistence_status: string
  activity: { at: string; event: string }[]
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

export function getPaperBotStatus() {
  return request<PaperBotStatus>('/api/bot/status')
}

export function getBotGridPreview(symbol: string, gridLevels: number) {
  const params = new URLSearchParams({
    symbol: symbol.trim().toUpperCase(),
    grid_levels: String(gridLevels),
  })
  return request<GridPreview>(`/api/bot/grid-preview?${params.toString()}`)
}

export function startPaperBot(settings: PaperBotSettings) {
  return request<PaperBotStatus>('/api/bot/start', {
    method: 'POST',
    body: JSON.stringify(settings),
  })
}

export function stopPaperBot() {
  return request<PaperBotStatus>('/api/bot/stop', { method: 'POST' })
}

export async function streamPaperBotStatus(
  signal: AbortSignal,
  onStatus: (status: PaperBotStatus) => void,
  onConnection: (connected: boolean) => void,
) {
  let retryDelay = 1000

  while (!signal.aborted) {
    try {
      const session = supabase ? (await supabase.auth.getSession()).data.session : null
      const token = session?.access_token
      const response = await fetch('/api/bot/events', {
        headers: {
          Accept: 'text/event-stream',
          ...(token ? { Authorization: `Bearer ${token}` } : {}),
        },
        signal,
      })
      if (!response.ok || !response.body) {
        if (response.status === 401 && supabase) {
          await supabase.auth.signOut()
        }
        const payload = (await response.json().catch(() => null)) as
          | { detail?: string }
          | null
        throw new Error(payload?.detail ?? `Status stream failed (${response.status}).`)
      }

      onConnection(true)
      const reader = response.body.getReader()
      const decoder = new TextDecoder()
      let buffer = ''

      while (!signal.aborted) {
        const { value, done } = await reader.read()
        if (done) break
        buffer += decoder.decode(value, { stream: true })
        let boundary = buffer.indexOf('\n')
        while (boundary >= 0) {
          const line = buffer.slice(0, boundary).replace(/\r$/, '')
          buffer = buffer.slice(boundary + 1)
          if (line.startsWith('data:')) {
            try {
              const status = JSON.parse(line.slice(5).trim()) as PaperBotStatus
              retryDelay = 1000
              onStatus(status)
            } catch {
              // Ignore malformed stream frames; the next heartbeat/reconnect recovers state.
            }
          }
          boundary = buffer.indexOf('\n')
        }
      }
      if (!signal.aborted) throw new Error('Status stream ended.')
    } catch (error) {
      if (signal.aborted) return
      onConnection(false)
      if (error instanceof Error && error.name === 'AbortError') return
      if (signal.aborted) return
      await new Promise<void>((resolve) => {
        let timer = 0
        const finish = () => {
          window.clearTimeout(timer)
          signal.removeEventListener('abort', finish)
          resolve()
        }
        timer = window.setTimeout(finish, retryDelay)
        signal.addEventListener(
          'abort',
          finish,
          { once: true },
        )
        if (signal.aborted) finish()
      })
      retryDelay = Math.min(retryDelay * 2, 30_000)
    }
  }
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

export type OptionsAnalyzeRequest = {
  symbol: string
  max_loss_usd: number
  allowed_strategies: 'all_defined_risk' | 'spreads_only' | 'single_leg_only'
  take_profit_pct: number
  stop_loss_pct: number
  min_dte_exit: number
  earnings_blackout: boolean
}

export type OptionLeg = {
  side: 'BUY' | 'SELL'
  right: 'C' | 'P'
  strike: string
  bid: string
  ask: string
  mid: string
  iv_pct: number
}

export type OptionsCandidate = {
  candidate_id: string
  strategy: string
  strategy_label: string
  structure: 'debit' | 'credit'
  expiration: string
  dte: number
  legs: OptionLeg[]
  limit_price: string
  mid_price?: string
  natural_price?: string
  spread_drag_pct?: number
  quote_source?: string
  quote_updated_at?: string
  contracts: number
  max_loss_usd: string
  max_profit_usd: string
  breakeven_price: string
}

export type OptionsProposal = {
  proposal_id: string
  created_at: string
  expires_at: string
  symbol: string
  model: string
  action: 'propose_trade' | 'no_trade'
  market_regime: 'bullish' | 'bearish' | 'neutral_high_iv' | 'neutral_low_iv' | 'uncertain'
  confidence: number
  thesis: string
  key_risks: string[]
  earnings_warning: string | null
  market_context: {
    spot_price: string
    return_5d_pct: number
    return_20d_pct: number
    hv_20_pct: number
    atm_iv_pct: number
    expiration: string
    dte: number
    next_earnings_date: string | null
    days_to_earnings: number | null
    candidate_count: number
  }
  candidate: OptionsCandidate | null
  max_loss_budget_usd?: string
  exit_rules: {
    take_profit_pct: number
    stop_loss_pct: number
    min_dte_exit: number
  }
}

export type OptionsPosition = {
  position_id: string
  opened_at: string
  symbol: string
  strategy: string
  strategy_label: string
  structure: 'debit' | 'credit'
  expiration: string
  dte: number
  legs: OptionLeg[]
  contracts: number
  entry_price: string
  mark_price: string
  natural_close_price?: string
  max_loss_usd: string
  max_profit_usd: string
  unrealized_pnl_usd: string
  pnl_pct: number
  exit_rules: {
    take_profit_pct: number
    stop_loss_pct: number
    min_dte_exit: number
  }
  order_ref: string
}

export type OptionsClosedPosition = {
  position_id: string
  symbol: string
  strategy_label: string
  structure: 'debit' | 'credit'
  expiration: string
  contracts: number
  entry_price: string
  exit_price: string
  realized_pnl_usd: string
  exit_reason: string
  opened_at: string
  closed_at: string
}

export type OptionsAuditEntry = {
  id: string
  at: string
  kind: string
  event: string
  detail: string
}

export type OptionsBotStatus = {
  monitor_state: 'stopped' | 'running' | 'degraded'
  market_hours_open: boolean | null
  last_error: string | null
  persistence_status: string
  updated_at: string
  last_monitor_at: string | null
  active_proposal: OptionsProposal | null
  open_positions: OptionsPosition[]
  closed_positions: OptionsClosedPosition[]
  audit_log: OptionsAuditEntry[]
}

export function getOptionsBotStatus() {
  return request<OptionsBotStatus>('/api/options-bot/status')
}

export function analyzeOptionsWithGemini(payload: OptionsAnalyzeRequest) {
  return request<OptionsBotStatus>('/api/options-bot/analyze', {
    method: 'POST',
    body: JSON.stringify(payload),
  })
}

export function approveOptionsProposal(proposalId: string, limitPrice?: number) {
  return request<OptionsBotStatus>('/api/options-bot/approve', {
    method: 'POST',
    body: JSON.stringify({
      proposal_id: proposalId,
      ...(limitPrice !== undefined ? { limit_price: limitPrice } : {}),
    }),
  })
}

export function dismissOptionsProposal() {
  return request<OptionsBotStatus>('/api/options-bot/dismiss', { method: 'POST' })
}

export function refreshOptionsProposalQuotes() {
  return request<OptionsBotStatus>('/api/options-bot/refresh-quote', { method: 'POST' })
}

export function startOptionsMonitor() {
  return request<OptionsBotStatus>('/api/options-bot/monitor/start', { method: 'POST' })
}

export function stopOptionsMonitor() {
  return request<OptionsBotStatus>('/api/options-bot/monitor/stop', { method: 'POST' })
}

export function closeOptionsPosition(positionId: string, limitPrice?: number) {
  return request<OptionsBotStatus>(
    `/api/options-bot/positions/${encodeURIComponent(positionId)}/close`,
    {
      method: 'POST',
      body: JSON.stringify(limitPrice !== undefined ? { limit_price: limitPrice } : {}),
    },
  )
}
