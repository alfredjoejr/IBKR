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
  mode: 'demo' | 'paper'
  last_updated: string
  account: AccountSummary
  positions: Position[]
  equity_curve: HistoryPoint[]
}

async function request<T>(path: string, init?: RequestInit): Promise<T> {
  const response = await fetch(path, {
    ...init,
    headers: {
      'Content-Type': 'application/json',
      ...init?.headers,
    },
  })

  if (!response.ok) {
    const payload = (await response.json().catch(() => null)) as
      | { detail?: string }
      | null
    throw new Error(payload?.detail ?? `Request failed (${response.status}).`)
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

export function askAssistant(question: string) {
  return request<{ answer: string; model: string; route: string }>('/api/assistant', {
    method: 'POST',
    body: JSON.stringify({ question }),
  })
}
