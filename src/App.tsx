import { useCallback, useEffect, useRef, useState } from 'react'
import type { FormEvent } from 'react'
import type { Session } from '@supabase/supabase-js'
import {
  ArrowDownRight,
  ArrowUpRight,
  BarChart3,
  Bot,
  ChevronDown,
  CircleHelp,
  KeyRound,
  LayoutDashboard,
  LoaderCircle,
  LogOut,
  MessageSquareText,
  RefreshCw,
  Search,
  Send,
  Sparkles,
  Wallet,
} from 'lucide-react'
import './App.css'
import BotTrading from './BotTrading'
import LoginPage from './LoginPage'
import MarketResearch from './MarketResearch'
import OptionsBot from './OptionsBot'
import Watchlist from './Watchlist'
import { supabase } from './lib/supabase'
import {
  askAssistant,
  getDashboard,
  getOptionsBotStatus,
  getPaperBotStatus,
  type DashboardData,
} from './api'

type View = 'overview' | 'holdings' | 'assistant' | 'research' | 'bot' | 'options_bot'
type AssistantTurn = { question: string; answer?: string }

const preciseCurrency = new Intl.NumberFormat('en-US', {
  style: 'currency',
  currency: 'USD',
  minimumFractionDigits: 2,
  maximumFractionDigits: 2,
})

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

function App() {
  const [session, setSession] = useState<Session | null>(null)
  const [authLoading, setAuthLoading] = useState(Boolean(supabase))
  const [dashboard, setDashboard] = useState<DashboardData | null>(null)
  const [view, setView] = useState<View>('overview')
  const [loading, setLoading] = useState(false)
  const [error, setError] = useState('')
  const [selectedSymbol, setSelectedSymbol] = useState('')
  const [question, setQuestion] = useState('')
  const [assistantTurns, setAssistantTurns] = useState<AssistantTurn[]>([])
  const [assistantError, setAssistantError] = useState('')
  const [asking, setAsking] = useState(false)
  const [searchTerm, setSearchTerm] = useState('')
  const [passkeyNotice, setPasskeyNotice] = useState('')
  const transcriptRef = useRef<HTMLDivElement>(null)
  const holdingsRequestedRef = useRef(false)

  useEffect(() => {
    if (!supabase) return
    let active = true
    supabase.auth
      .getSession()
      .then(({ data }) => {
        if (active) setSession(data.session)
      })
      .finally(() => {
        if (active) setAuthLoading(false)
      })
    const {
      data: { subscription },
    } = supabase.auth.onAuthStateChange((event, nextSession) => {
      if (active) setSession(nextSession)
      if (event === 'TOKEN_REFRESHED' && nextSession) {
        void getPaperBotStatus().catch(() => {})
        void getOptionsBotStatus().catch(() => {})
      }
    })
    return () => {
      active = false
      subscription.unsubscribe()
    }
  }, [])

  const loadDashboard = useCallback(async () => {
    setLoading(true)
    setError('')
    try {
      const data = await getDashboard()
      setDashboard(data)
      setSelectedSymbol(data.positions[0]?.symbol ?? '')
    } catch (requestError) {
      setError(
        requestError instanceof Error
          ? requestError.message
          : 'Unable to load account data.',
      )
    } finally {
      setLoading(false)
    }
  }, [])

  useEffect(() => {
    if (view === 'holdings' && !holdingsRequestedRef.current) {
      holdingsRequestedRef.current = true
      void loadDashboard()
    }
  }, [view, loadDashboard])

  async function submitQuestion(event: FormEvent<HTMLFormElement>) {
    event.preventDefault()
    const prompt = question.trim()
    if (!prompt || asking) return

    const completedHistory = assistantTurns.filter(
      (turn): turn is { question: string; answer: string } => Boolean(turn.answer),
    )
    const turnIndex = assistantTurns.length
    setAssistantTurns((turns) => [...turns, { question: prompt }])
    setQuestion('')
    setAsking(true)
    setAssistantError('')
    try {
      const response = await askAssistant(prompt, completedHistory)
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
    { id: 'bot', label: 'Paper bot', icon: Bot },
    { id: 'options_bot', label: 'Options bot', icon: Sparkles },
  ]

  const title =
    view === 'overview'
      ? 'Overview'
      : view === 'holdings'
        ? 'Holdings'
        : view === 'assistant'
          ? 'AI assistant'
          : view === 'research'
            ? 'Market research'
            : view === 'options_bot'
              ? 'Options bot'
              : 'Paper bot'

  async function handleRegisterPasskey() {
    if (!supabase) return
    setPasskeyNotice('Adding passkey…')
    try {
      const { error: regError } = await supabase.auth.registerPasskey()
      if (regError) {
        setPasskeyNotice(regError.message)
        return
      }
      setPasskeyNotice('Passkey added')
    } catch (err) {
      setPasskeyNotice(
        err instanceof Error ? err.message : 'Could not register passkey.',
      )
    }
  }

  if (authLoading) {
    return (
      <div className="login-shell">
        <div className="loading-state">
          <LoaderCircle size={22} className="spinning" />
          <span>Checking session…</span>
        </div>
      </div>
    )
  }

  if (!session) {
    return <LoginPage />
  }

  const userEmail = session.user.email ?? 'Account owner'
  const avatarInitials = userEmail.slice(0, 2).toUpperCase()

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
            <small>Portfolio</small>
          </span>
          <ChevronDown size={15} />
        </div>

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
          {'PublicKeyCredential' in window && (
            <button
              className="help-link"
              type="button"
              onClick={() => void handleRegisterPasskey()}
              title={passkeyNotice || 'Register a passkey for passwordless sign-in'}
            >
              <KeyRound size={16} />
              <span>{passkeyNotice || 'Add passkey'}</span>
            </button>
          )}
          <button className="help-link" type="button">
            <CircleHelp size={16} />
            <span>Help & support</span>
          </button>
          <div className="profile-row">
            <div className="profile-avatar">{avatarInitials}</div>
            <div className="profile-copy">
              <strong title={userEmail}>{userEmail}</strong>
              <small>Signed in</small>
            </div>
            <button
              className="icon-button profile-menu"
              aria-label="Sign out"
              title="Sign out"
              type="button"
              onClick={() => void supabase?.auth.signOut()}
            >
              <LogOut size={15} />
            </button>
          </div>
        </div>
      </aside>

      <main className="main-area">
        <header className="topbar">
          <div className="breadcrumb">
            <strong>{title}</strong>
          </div>
          <div className="topbar-actions">
            {view === 'holdings' && dashboard && (
              <div className="mode-badge paper">
                <span className="status-dot" />
                Paper
              </div>
            )}
            {view === 'holdings' && (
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
            {view === 'holdings' && dashboard && (
              <div className="date-label">
                <span className="date-dot" />
                Updated {dashboard.last_updated}
              </div>
            )}
          </div>
        </header>

        <div className="content">
          {view === 'holdings' && error && (
            <div className="error-banner" role="alert">
              <span>{error}</span>
              <button type="button" onClick={() => void loadDashboard()}>
                Try again
              </button>
            </div>
          )}

          {view !== 'assistant' &&
            view !== 'overview' &&
            view !== 'bot' &&
            view !== 'options_bot' && (
            <section className="page-heading">
              <h1>{title}</h1>
              {view === 'holdings' && (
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
                    Refresh
                  </button>
                </div>
              )}
            </section>
          )}

          {view === 'overview' ? (
            <Watchlist />
          ) : view === 'bot' ? (
            <BotTrading />
          ) : view === 'options_bot' ? (
            <OptionsBot />
          ) : view === 'research' ? (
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
                    <strong>What would you like to research?</strong>
                    <p>
                      Ask to research any stock (quotes, fundamentals, analyst
                      ratings &amp; targets, news, earnings) or ask about your
                      portfolio.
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
                  aria-label="Ask about stocks or your portfolio"
                  placeholder="Research a stock (e.g. MSFT, HSBA.L) or ask about your portfolio..."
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
                      <span className="neutral-note">—</span>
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
                        ? '—'
                        : 'Across all holdings'}
                    </span>
                    <span>{dashboard.positions.length} assets</span>
                  </div>
                </article>
              </section>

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
                  onSelect={setSelectedSymbol}
                />
              </section>
            </>
          ) : (
            <div className="loading-state">No account data available.</div>
          )}
        </div>
      </main>
    </div>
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
            <th>Day change</th>
          </tr>
        </thead>
        <tbody>
          {positions.map((position) => (
            <tr
              key={`${position.symbol}-${position.name}`}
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
