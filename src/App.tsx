import { useEffect, useMemo, useRef, useState } from 'react'
import type { FormEvent } from 'react'
import {
  ArrowDownRight,
  ArrowUpRight,
  BarChart3,
  Bot,
  ChevronDown,
  CircleHelp,
  Command,
  LayoutDashboard,
  LoaderCircle,
  MessageSquareText,
  RefreshCw,
  Search,
  Send,
  ShieldCheck,
  Wallet,
} from 'lucide-react'
import './App.css'
import MarketResearch from './MarketResearch'
import {
  askAssistant,
  getDashboard,
  getHistory,
  type DashboardData,
  type HistoryPoint,
} from './api'

type View = 'overview' | 'holdings' | 'assistant' | 'research'
type AssistantTurn = { question: string; answer?: string }

const currency = new Intl.NumberFormat('en-US', {
  style: 'currency',
  currency: 'USD',
  maximumFractionDigits: 0,
})

const preciseCurrency = new Intl.NumberFormat('en-US', {
  style: 'currency',
  currency: 'USD',
  minimumFractionDigits: 2,
  maximumFractionDigits: 2,
})

function formatCompact(value: number) {
  return currency.format(value)
}

function formatAccount(value: number, currencyCode: string) {
  return new Intl.NumberFormat('en-US', {
    style: 'currency',
    currency: currencyCode,
    maximumFractionDigits: 0,
  }).format(value)
}

function formatSigned(value: number) {
  const formatted = preciseCurrency.format(Math.abs(value))
  return value >= 0 ? `+${formatted}` : `-${formatted}`
}

function EquityChart({ points }: { points: HistoryPoint[] }) {
  const chart = useMemo(() => {
    if (!points.length) return { line: '', area: '', min: 0, max: 0 }

    const values = points.map((point) => point.value)
    const min = Math.min(...values)
    const max = Math.max(...values)
    const spread = max - min || 1
    const coordinates = values.map((value, index) => {
      const x = (index / Math.max(values.length - 1, 1)) * 1000
      const y = 240 - ((value - min) / spread) * 205
      return `${x},${y}`
    })
    const line = coordinates.join(' ')
    return { line, area: `0,260 ${line} 1000,260`, min, max }
  }, [points])

  if (!points.length) {
    return <div className="chart-empty">No chart data available</div>
  }

  return (
    <div className="chart-wrap">
      <div className="chart-values">
        <span>{formatCompact(chart.max)}</span>
        <span>{formatCompact((chart.max + chart.min) / 2)}</span>
        <span>{formatCompact(chart.min)}</span>
      </div>
      <svg
        className="equity-chart"
        viewBox="0 0 1000 260"
        role="img"
        aria-label="Market price over time"
        preserveAspectRatio="none"
      >
        <defs>
          <linearGradient id="chart-fill" x1="0" x2="0" y1="0" y2="1">
            <stop offset="0%" stopColor="#8c7dff" stopOpacity=".24" />
            <stop offset="100%" stopColor="#8c7dff" stopOpacity="0" />
          </linearGradient>
        </defs>
        {[45, 115, 185, 255].map((y) => (
          <line
            key={y}
            x1="0"
            x2="1000"
            y1={y}
            y2={y}
            className="chart-grid"
          />
        ))}
        <polygon points={chart.area} fill="url(#chart-fill)" />
        <polyline points={chart.line} className="chart-line" />
      </svg>
      <div className="chart-dates">
        <span>{points[0]?.date}</span>
        <span>{points[Math.floor(points.length / 2)]?.date}</span>
        <span>{points[points.length - 1]?.date}</span>
      </div>
    </div>
  )
}

function App() {
  const [dashboard, setDashboard] = useState<DashboardData | null>(null)
  const [history, setHistory] = useState<HistoryPoint[]>([])
  const [view, setView] = useState<View>('overview')
  const [loading, setLoading] = useState(true)
  const [error, setError] = useState('')
  const [selectedSymbol, setSelectedSymbol] = useState('')
  const [question, setQuestion] = useState('')
  const [assistantTurns, setAssistantTurns] = useState<AssistantTurn[]>([])
  const [assistantError, setAssistantError] = useState('')
  const [asking, setAsking] = useState(false)
  const [searchTerm, setSearchTerm] = useState('')
  const transcriptRef = useRef<HTMLDivElement>(null)
  const historyChangePct =
    history.length > 1
      ? ((history[history.length - 1].value - history[0].value) /
          history[0].value) *
        100
      : null

  function applyDashboard(data: DashboardData) {
    setDashboard(data)
    setHistory(data.equity_curve)
    setSelectedSymbol(data.positions[0]?.symbol ?? '')
  }

  async function loadDashboard() {
    setLoading(true)
    setError('')
    try {
      applyDashboard(await getDashboard())
    } catch (requestError) {
      setError(
        requestError instanceof Error
          ? requestError.message
          : 'Unable to load account data.',
      )
    } finally {
      setLoading(false)
    }
  }

  useEffect(() => {
    let active = true
    getDashboard()
      .then((data) => {
        if (active) applyDashboard(data)
      })
      .catch((requestError: unknown) => {
        if (active) {
          setError(
            requestError instanceof Error
              ? requestError.message
              : 'Unable to load account data.',
          )
        }
      })
      .finally(() => {
        if (active) setLoading(false)
      })
    return () => {
      active = false
    }
  }, [])

  async function selectPosition(symbol: string) {
    setSelectedSymbol(symbol)
    try {
      setHistory(await getHistory(symbol))
    } catch (requestError) {
      setError(
        requestError instanceof Error
          ? requestError.message
          : 'Unable to load market history.',
      )
    }
  }

  async function submitQuestion(event: FormEvent<HTMLFormElement>) {
    event.preventDefault()
    const prompt = question.trim()
    if (!prompt || asking) return

    const turnIndex = assistantTurns.length
    setAssistantTurns((turns) => [...turns, { question: prompt }])
    setQuestion('')
    setAsking(true)
    setAssistantError('')
    try {
      const response = await askAssistant(prompt)
      setAssistantTurns((turns) =>
        turns.map((turn, index) =>
          index === turnIndex ? { ...turn, answer: response.answer } : turn,
        ),
      )
    } catch (requestError) {
      setAssistantError(
        requestError instanceof Error
          ? requestError.message
          : 'The assistant could not complete that request.',
      )
    } finally {
      setAsking(false)
    }
  }

  useEffect(() => {
    const transcript = transcriptRef.current
    if (transcript) transcript.scrollTop = transcript.scrollHeight
  }, [assistantTurns, asking, assistantError])

  const navItems: { id: View; label: string; icon: typeof LayoutDashboard }[] = [
    { id: 'overview', label: 'Overview', icon: LayoutDashboard },
    { id: 'holdings', label: 'Holdings', icon: Wallet },
    { id: 'research', label: 'Market research', icon: BarChart3 },
    { id: 'assistant', label: 'AI assistant', icon: MessageSquareText },
  ]

  const title =
    view === 'overview'
      ? 'Overview'
      : view === 'holdings'
        ? 'Holdings'
        : view === 'assistant'
          ? 'AI assistant'
          : 'Market research'

  return (
    <div className={`app-shell ${view === 'assistant' ? 'assistant-shell' : ''}`}>
      <aside className="sidebar glass-panel">
        <a className="brand" href="#" aria-label="Glassfolio home">
          <span className="brand-mark">
            <span />
            <span />
            <span />
          </span>
          <span>glassfolio</span>
        </a>

        <div className="workspace-switcher">
          <span className="account-avatar">A</span>
          <span className="workspace-copy">
            <strong>My portfolio</strong>
            <small>IBKR account</small>
          </span>
          <ChevronDown size={15} />
        </div>

        <div className="nav-caption">WORKSPACE</div>
        <nav className="main-nav" aria-label="Main navigation">
          {navItems.map(({ id, label, icon: Icon }) => (
            <button
              className={`nav-item ${view === id ? 'active' : ''}`}
              key={id}
              onClick={() => setView(id)}
              aria-label={label}
              type="button"
            >
              <Icon size={17} strokeWidth={1.8} />
              <span>{label}</span>
            </button>
          ))}
        </nav>

        <div className="sidebar-bottom">
          <div className="connection-card">
            <span className="connection-icon">
              <ShieldCheck size={16} />
            </span>
            <span>
              <strong>Read-only mode</strong>
              <small>No orders can be placed</small>
            </span>
            <span className="status-dot" />
          </div>
          <button className="help-link" type="button">
            <CircleHelp size={16} />
            <span>Help & support</span>
          </button>
          <div className="profile-row">
            <div className="profile-avatar">AJ</div>
            <div className="profile-copy">
              <strong>Account owner</strong>
              <small>Personal workspace</small>
            </div>
            <button className="icon-button profile-menu" aria-label="Account menu">
              <ChevronDown size={16} />
            </button>
          </div>
        </div>
      </aside>

      <main className="main-area">
        <header className="topbar">
          <div className="breadcrumb">
            <span>Workspace</span>
            <span className="breadcrumb-slash">/</span>
            <strong>{title}</strong>
          </div>
          <div className="topbar-actions">
            <div
              className={`mode-badge ${view === 'research' ? '' : dashboard?.mode === 'paper' ? 'paper' : ''} ${view !== 'research' && !dashboard && !loading ? 'offline' : ''}`}
            >
              <span className="status-dot" />
              {view === 'research'
                ? 'Sample preview'
                : dashboard?.mode === 'paper'
                  ? 'Paper account'
                  : dashboard
                    ? 'Demo data'
                    : loading
                      ? 'Connecting'
                      : 'Unavailable'}
            </div>
            {view !== 'research' && view !== 'assistant' && (
              <button
                className="icon-button refresh-button"
                onClick={() => void loadDashboard()}
                aria-label="Refresh account data"
                title="Refresh"
                type="button"
              >
                <RefreshCw size={16} className={loading ? 'spinning' : ''} />
              </button>
            )}
            <div className="date-label">
              <span className="date-dot" />
              {view === 'research'
                ? 'Not connected to market data'
                : dashboard
                  ? `Updated ${dashboard.last_updated}`
                  : loading
                    ? 'Connecting'
                    : 'Offline'}
            </div>
          </div>
        </header>

        <div className="content">
          {error && (
            <div className="error-banner" role="alert">
              <span>{error}</span>
              <button type="button" onClick={() => void loadDashboard()}>
                Try again
              </button>
            </div>
          )}

          <section className="page-heading">
            <div>
              {view !== 'assistant' && (
                <div className="eyebrow">
                  {view === 'research' ? 'MARKET CONTEXT' : 'YOUR ACCOUNT'}
                </div>
              )}
              <h1>{title}</h1>
              <p>
                {view === 'research'
                  ? 'A prompt-first workspace for sourced, timestamped market context.'
                  : view === 'assistant'
                    ? 'Ask about your portfolio data.'
                    : 'A clear view of your investments.'}
              </p>
            </div>
            {view !== 'research' && view !== 'assistant' && (
              <div className="heading-actions">
                <button
                  className="button button-quiet"
                  onClick={() => setView('assistant')}
                  type="button"
                >
                  <Bot size={16} />
                  Ask AI
                </button>
                <button
                  className="button button-primary"
                  onClick={() => void loadDashboard()}
                  type="button"
                >
                  <RefreshCw size={15} className={loading ? 'spinning' : ''} />
                  Refresh data
                </button>
              </div>
            )}
          </section>

          {view === 'research' ? (
            <MarketResearch />
          ) : view === 'assistant' ? (
            <section className="assistant-layout glass-panel">
              <div
                className="assistant-transcript"
                ref={transcriptRef}
                aria-live="polite"
                aria-label="Conversation"
                role="log"
              >
                {assistantTurns.length === 0 ? (
                  <div className="assistant-empty-state">
                    <strong>What would you like to know?</strong>
                    <p>
                      Ask about your account summary, holdings, or market
                      history. Answers use your account data, not live market
                      research.
                    </p>
                  </div>
                ) : (
                  assistantTurns.map((turn, index) => (
                    <article className="assistant-turn" key={index}>
                      <div className="chat-message user-message">
                        <span className="chat-role">You</span>
                        <p>{turn.question}</p>
                      </div>
                      {turn.answer && (
                        <div className="chat-message assistant-message">
                          <span className="chat-role">Assistant</span>
                          <p>{turn.answer}</p>
                        </div>
                      )}
                      {asking && index === assistantTurns.length - 1 && (
                        <div className="assistant-pending" aria-label="Thinking">
                          <LoaderCircle size={15} className="spinning" />
                          <span>Thinking…</span>
                        </div>
                      )}
                    </article>
                  ))
                )}
                {assistantError && (
                  <div className="inline-error" role="alert">
                    {assistantError}
                  </div>
                )}
              </div>
              <form className="prompt-form" onSubmit={submitQuestion}>
                <input
                  aria-label="Ask about your portfolio"
                  placeholder="Ask about your account or holdings..."
                  value={question}
                  onChange={(event) => setQuestion(event.target.value)}
                />
                <button
                  type="submit"
                  aria-label="Send question"
                  disabled={asking || !question.trim()}
                >
                  {asking ? (
                    <LoaderCircle size={17} className="spinning" />
                  ) : (
                    <Send size={17} />
                  )}
                </button>
              </form>
              <div className="assistant-disclaimer">
                AI responses can be inaccurate. Not financial advice.
              </div>
            </section>
          ) : loading && !dashboard ? (
            <div className="loading-state">
              <LoaderCircle size={22} className="spinning" />
              <span>Loading account data…</span>
            </div>
          ) : dashboard ? (
            <>
              <section className="metrics-grid">
                <article className="metric-card glass-panel primary-metric">
                  <div className="metric-topline">
                    <span>Net liquidation value</span>
                    <span className="metric-icon purple">
                      <Wallet size={16} />
                    </span>
                  </div>
                  <strong className="metric-value">
                    {formatAccount(
                      dashboard.account.net_liquidation,
                      dashboard.account.currency,
                    )}
                  </strong>
                  <div className="metric-foot">
                    {dashboard.account.daily_pnl === null ? (
                      <span className="neutral-note">Daily P&amp;L unavailable</span>
                    ) : (
                      <>
                        <span
                          className={
                            dashboard.account.daily_pnl >= 0
                              ? 'change-positive'
                              : 'change-negative'
                          }
                        >
                          {dashboard.account.daily_pnl >= 0 ? (
                            <ArrowUpRight size={14} />
                          ) : (
                            <ArrowDownRight size={14} />
                          )}
                          {formatSigned(dashboard.account.daily_pnl)}
                        </span>
                        <span>today</span>
                      </>
                    )}
                  </div>
                </article>
                <article className="metric-card glass-panel">
                  <div className="metric-topline">
                    <span>Cash balance</span>
                    <span className="metric-icon blue">
                      <Wallet size={16} />
                    </span>
                  </div>
                  <strong className="metric-value">
                    {formatAccount(
                      dashboard.account.cash,
                      dashboard.account.currency,
                    )}
                  </strong>
                  <div className="metric-foot">
                    <span className="neutral-note">Available funds</span>
                    <span>
                      {formatAccount(
                        dashboard.account.buying_power,
                        dashboard.account.currency,
                      )}
                    </span>
                  </div>
                </article>
                <article className="metric-card glass-panel">
                  <div className="metric-topline">
                    <span>Unrealized P&L</span>
                    <span className="metric-icon green">
                      <ArrowUpRight size={16} />
                    </span>
                  </div>
                  <strong
                    className={`metric-value ${dashboard.account.unrealized_pnl === null ? '' : dashboard.account.unrealized_pnl >= 0 ? 'positive' : 'negative'}`}
                  >
                    {dashboard.account.unrealized_pnl === null
                      ? '—'
                      : formatSigned(dashboard.account.unrealized_pnl)}
                  </strong>
                  <div className="metric-foot">
                    <span className="neutral-note">
                      {dashboard.account.unrealized_pnl === null
                        ? 'Unavailable from IBKR'
                        : 'Across all holdings'}
                    </span>
                    <span>{dashboard.positions.length} assets</span>
                  </div>
                </article>
              </section>

              {view === 'overview' ? (
                <div className="dashboard-grid">
                  <section className="panel chart-panel glass-panel">
                    <div className="panel-heading">
                      <div>
                        <h2>Market performance</h2>
                        <p>
                          {selectedSymbol
                            ? `${selectedSymbol} · 1 month`
                            : 'Portfolio value · 1 month'}
                        </p>
                      </div>
                      <button className="period-select" type="button">
                        1M <ChevronDown size={14} />
                      </button>
                    </div>
                    <div className="chart-summary">
                      <strong>
                        {preciseCurrency.format(
                          history[history.length - 1]?.value ??
                            dashboard.account.net_liquidation,
                        )}
                      </strong>
                      {historyChangePct === null ? (
                        <span className="neutral-note">—</span>
                      ) : (
                        <span
                          className={
                            historyChangePct >= 0
                              ? 'change-positive'
                              : 'change-negative'
                          }
                        >
                          {historyChangePct >= 0 ? (
                            <ArrowUpRight size={14} />
                          ) : (
                            <ArrowDownRight size={14} />
                          )}
                          {historyChangePct >= 0 ? '+' : ''}
                          {historyChangePct.toFixed(2)}%
                        </span>
                      )}
                    </div>
                    <EquityChart points={history} />
                  </section>

                  <HoldingsPanel
                    positions={dashboard.positions.slice(0, 5)}
                    selectedSymbol={selectedSymbol}
                    onSelect={selectPosition}
                    onViewAll={() => setView('holdings')}
                  />
                </div>
              ) : (
                <section className="panel holdings-full glass-panel">
                  <div className="panel-heading holdings-heading">
                    <div>
                      <h2>All holdings</h2>
                      <p>Positions in your account</p>
                    </div>
                    <label className="table-search">
                      <Search size={15} />
                      <input
                        aria-label="Search holdings"
                        placeholder="Search"
                        value={searchTerm}
                        onChange={(event) => setSearchTerm(event.target.value)}
                      />
                    </label>
                  </div>
                  <HoldingsTable
                    positions={dashboard.positions.filter((position) =>
                      `${position.symbol} ${position.name}`
                        .toLowerCase()
                        .includes(searchTerm.trim().toLowerCase()),
                    )}
                    selectedSymbol={selectedSymbol}
                    onSelect={selectPosition}
                  />
                </section>
              )}

              {view === 'overview' && (
                <div className="bottom-grid">
                  <section className="account-note glass-panel">
                    <div className="note-icon">
                      <ShieldCheck size={18} />
                    </div>
                    <div>
                      <strong>Read-only connection</strong>
                      <p>
                        This dashboard can view account data only. Trading
                        actions are not enabled.
                      </p>
                    </div>
                  </section>
                  <button
                    className="assistant-cta glass-panel"
                    onClick={() => setView('assistant')}
                    type="button"
                  >
                    <span className="cta-icon">
                      <Bot size={19} />
                    </span>
                    <span>
                      <strong>Ask assistant</strong>
                      <small>Get insights from your account data</small>
                    </span>
                    <ArrowUpRight size={17} />
                  </button>
                </div>
              )}
            </>
          ) : (
            <div className="loading-state">No account data available.</div>
          )}
        </div>
        <footer className="footer">
          <span>Glassfolio <span className="footer-separator">·</span> IBKR read-only dashboard</span>
          <span className="footer-safe"><ShieldCheck size={13} /> Local connection</span>
          <span className="keyboard-hint"><Command size={12} /> K</span>
        </footer>
      </main>
    </div>
  )
}

function HoldingsPanel({
  positions,
  selectedSymbol,
  onSelect,
  onViewAll,
}: {
  positions: DashboardData['positions']
  selectedSymbol: string
  onSelect: (symbol: string) => void
  onViewAll: () => void
}) {
  return (
    <section className="panel holdings-panel glass-panel">
      <div className="panel-heading">
        <div>
          <h2>Top holdings</h2>
          <p>By market value</p>
        </div>
        <button className="text-button" onClick={onViewAll} type="button">
          View all
          <ArrowUpRight size={14} />
        </button>
      </div>
      <HoldingsTable
        positions={positions}
        selectedSymbol={selectedSymbol}
        onSelect={onSelect}
        compact
      />
    </section>
  )
}

function HoldingsTable({
  positions,
  selectedSymbol,
  onSelect,
  compact = false,
}: {
  positions: DashboardData['positions']
  selectedSymbol: string
  onSelect: (symbol: string) => void
  compact?: boolean
}) {
  return (
    <div className={`holdings-table-wrap ${compact ? 'compact' : ''}`}>
      <table className="holdings-table">
        <thead>
          <tr>
            <th>Asset</th>
            <th>Quantity</th>
            <th>Price</th>
            {!compact && <th>Avg. cost</th>}
            <th>Market value</th>
            <th>Today</th>
          </tr>
        </thead>
        <tbody>
          {positions.map((position) => (
            <tr
              key={position.symbol}
              className={selectedSymbol === position.symbol ? 'selected-row' : ''}
              onClick={() => onSelect(position.symbol)}
            >
              <td>
                <div className="asset-cell">
                  <span className={`asset-logo logo-${position.symbol.slice(0, 1).toLowerCase()}`}>
                    {position.symbol.slice(0, 1)}
                  </span>
                  <span>
                    <strong>{position.symbol}</strong>
                    {!compact && <small>{position.name}</small>}
                  </span>
                </div>
              </td>
              <td>{position.quantity.toLocaleString('en-US')}</td>
              <td>
                {position.market_price === null
                  ? '—'
                  : preciseCurrency.format(position.market_price)}
              </td>
              {!compact && (
                <td>
                  {position.avg_cost === null
                    ? '—'
                    : preciseCurrency.format(position.avg_cost)}
                </td>
              )}
              <td className="value-cell">
                {position.market_value === null
                  ? '—'
                  : preciseCurrency.format(position.market_value)}
              </td>
              <td>
                {position.change_pct === null ? (
                  <span className="neutral-note">—</span>
                ) : (
                  <span
                    className={`table-change ${position.change_pct >= 0 ? 'positive' : 'negative'}`}
                  >
                    {position.change_pct >= 0 ? (
                      <ArrowUpRight size={13} />
                    ) : (
                      <ArrowDownRight size={13} />
                    )}
                    {position.change_pct >= 0 ? '+' : ''}
                    {position.change_pct.toFixed(2)}%
                  </span>
                )}
              </td>
            </tr>
          ))}
          {positions.length === 0 && (
            <tr>
              <td colSpan={6} className="empty-table">
                No positions in this account.
              </td>
            </tr>
          )}
        </tbody>
      </table>
    </div>
  )
}

export default App
