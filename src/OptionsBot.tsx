import { useEffect, useState } from 'react'
import {
  Activity,
  CheckCircle2,
  CircleAlert,
  ClipboardList,
  LoaderCircle,
  Play,
  ShieldCheck,
  Sparkles,
  Square,
  XCircle,
} from 'lucide-react'
import {
  analyzeOptionsWithGemini,
  approveOptionsProposal,
  closeOptionsPosition,
  dismissOptionsProposal,
  getOptionsBotStatus,
  getSavedWatchlistSymbols,
  startOptionsMonitor,
  stopOptionsMonitor,
  type OptionsAnalyzeRequest,
  type OptionsBotStatus,
} from './api'
import './OptionsBot.css'

type OptionsTab = 'analyze' | 'positions' | 'audit'

const initialForm: OptionsAnalyzeRequest = {
  symbol: 'MSFT',
  max_loss_usd: 200,
  allowed_strategies: 'all_defined_risk',
  take_profit_pct: 40,
  stop_loss_pct: 50,
  min_dte_exit: 3,
  earnings_blackout: true,
}

const regimeLabels: Record<string, string> = {
  bullish: 'Bullish',
  bearish: 'Bearish',
  neutral_high_iv: 'Neutral · High IV',
  neutral_low_iv: 'Neutral · Low IV',
  uncertain: 'Uncertain',
}

function OptionsBot() {
  const [tab, setTab] = useState<OptionsTab>('analyze')
  const [form, setForm] = useState<OptionsAnalyzeRequest>(initialForm)
  const [watchlistChips, setWatchlistChips] = useState<string[]>(['MSFT', 'AAPL', 'NVDA', 'AMD'])
  const [status, setStatus] = useState<OptionsBotStatus | null>(null)
  const [analyzing, setAnalyzing] = useState(false)
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState('')

  useEffect(() => {
    let active = true
    void getOptionsBotStatus()
      .then((next) => {
        if (active) setStatus(next)
      })
      .catch((err: unknown) => {
        if (active) {
          setError(err instanceof Error ? err.message : 'Unable to load options bot status.')
        }
      })
    void getSavedWatchlistSymbols()
      .then((res) => {
        if (active && res.symbols.length > 0) {
          const usOnly = res.symbols.filter((sym) => !sym.includes('.')).slice(0, 6)
          if (usOnly.length > 0) setWatchlistChips(usOnly)
        }
      })
      .catch(() => {
        // Keep default US ticker chips if watchlist load fails.
      })
    return () => {
      active = false
    }
  }, [])

  useEffect(() => {
    if (status?.monitor_state !== 'running') return
    const timer = window.setInterval(() => {
      void getOptionsBotStatus()
        .then(setStatus)
        .catch(() => {
          // Next poll recovers cleanly.
        })
    }, 15_000)
    return () => window.clearInterval(timer)
  }, [status?.monitor_state])

  async function handleAnalyze() {
    setAnalyzing(true)
    setError('')
    try {
      const next = await analyzeOptionsWithGemini({
        ...form,
        symbol: form.symbol.trim().toUpperCase() || 'MSFT',
      })
      setStatus(next)
    } catch (err) {
      setError(err instanceof Error ? err.message : 'Gemini options analysis failed.')
    } finally {
      setAnalyzing(false)
    }
  }

  async function handleApprove(proposalId: string) {
    setBusy(true)
    setError('')
    try {
      const next = await approveOptionsProposal(proposalId)
      setStatus(next)
      if (next.open_positions.length > 0) {
        setTab('positions')
      }
    } catch (err) {
      setError(err instanceof Error ? err.message : 'Unable to execute paper options order.')
    } finally {
      setBusy(false)
    }
  }

  async function handleDismiss() {
    setBusy(true)
    setError('')
    try {
      setStatus(await dismissOptionsProposal())
    } catch (err) {
      setError(err instanceof Error ? err.message : 'Unable to dismiss proposal.')
    } finally {
      setBusy(false)
    }
  }

  async function handleToggleMonitor() {
    setBusy(true)
    setError('')
    try {
      const next =
        status?.monitor_state === 'running'
          ? await stopOptionsMonitor()
          : await startOptionsMonitor()
      setStatus(next)
    } catch (err) {
      setError(err instanceof Error ? err.message : 'Unable to update exit manager.')
    } finally {
      setBusy(false)
    }
  }

  async function handleClosePosition(positionId: string) {
    setBusy(true)
    setError('')
    try {
      setStatus(await closeOptionsPosition(positionId))
    } catch (err) {
      setError(err instanceof Error ? err.message : 'Unable to close position.')
    } finally {
      setBusy(false)
    }
  }

  const proposal = status?.active_proposal ?? null
  const openPositions = status?.open_positions ?? []
  const closedPositions = status?.closed_positions ?? []
  const auditLog = status?.audit_log ?? []

  return (
    <section className="opt-page">
      <header className="opt-heading">
        <div>
          <div className="opt-eyebrow">Gemini copilot · Defined-risk paper options</div>
          <h1>Options bot</h1>
          <p>
            Gemini selects defined-risk setups from live IV, volatility, news, and earnings data.
            Deterministic guardrails verify max loss, and orders submit only after you approve.
          </p>
        </div>
        <div className={`opt-monitor-pill state-${status?.monitor_state ?? 'stopped'}`}>
          <span />
          Exit manager: {status?.monitor_state ?? 'stopped'}
        </div>
      </header>

      <div className="opt-safety-notice" role="note">
        <ShieldCheck size={18} />
        <div>
          <strong>Paper account only · Defined-risk only · Phase 1 Copilot mode</strong>
          <p>
            Naked short options are blocked. Maximum 2 concurrent open positions, US RTH
            limit orders only, plus automated TP / SL / DTE exit monitoring.
          </p>
        </div>
      </div>

      <div className="opt-tabs" role="tablist" aria-label="Options bot sections">
        <button
          type="button"
          role="tab"
          aria-selected={tab === 'analyze'}
          className={`opt-tab ${tab === 'analyze' ? 'active' : ''}`}
          onClick={() => setTab('analyze')}
        >
          <Sparkles size={15} />
          Analyze &amp; Propose
        </button>
        <button
          type="button"
          role="tab"
          aria-selected={tab === 'positions'}
          className={`opt-tab ${tab === 'positions' ? 'active' : ''}`}
          onClick={() => setTab('positions')}
        >
          <Activity size={15} />
          Positions &amp; Exit Manager ({openPositions.length})
        </button>
        <button
          type="button"
          role="tab"
          aria-selected={tab === 'audit'}
          className={`opt-tab ${tab === 'audit' ? 'active' : ''}`}
          onClick={() => setTab('audit')}
        >
          <ClipboardList size={15} />
          Audit Log ({auditLog.length})
        </button>
      </div>

      {error && (
        <div className="opt-error" role="alert">
          <CircleAlert size={16} />
          <span>{error}</span>
        </div>
      )}

      {tab === 'analyze' && (
        <div className="opt-analyze-layout">
          <section className="opt-card">
            <div className="opt-card-title">
              <Sparkles size={16} />
              <h2>Scanner &amp; Risk Limits</h2>
            </div>

            <div className="opt-chips">
              {watchlistChips.map((sym) => (
                <button
                  key={sym}
                  type="button"
                  className={`opt-chip ${form.symbol === sym ? 'active' : ''}`}
                  disabled={analyzing || busy}
                  onClick={() => setForm((prev) => ({ ...prev, symbol: sym }))}
                >
                  {sym}
                </button>
              ))}
            </div>

            <div className="opt-form-grid">
              <label>
                US stock ticker
                <input
                  type="text"
                  maxLength={10}
                  value={form.symbol}
                  disabled={analyzing || busy}
                  onChange={(e) =>
                    setForm((prev) => ({ ...prev, symbol: e.target.value.toUpperCase() }))
                  }
                />
                <small>14–45 DTE US equity options on SMART.</small>
              </label>

              <label>
                Max loss per trade (USD)
                <input
                  type="number"
                  min="25"
                  max="1000"
                  step="5"
                  value={form.max_loss_usd}
                  disabled={analyzing || busy}
                  onChange={(e) =>
                    setForm((prev) => ({ ...prev, max_loss_usd: Number(e.target.value) }))
                  }
                />
                <small>Hard cap between USD 25 and USD 1,000.</small>
              </label>

              <label>
                Allowed strategies
                <select
                  value={form.allowed_strategies}
                  disabled={analyzing || busy}
                  onChange={(e) =>
                    setForm((prev) => ({
                      ...prev,
                      allowed_strategies: e.target.value as OptionsAnalyzeRequest['allowed_strategies'],
                    }))
                  }
                >
                  <option value="all_defined_risk">All defined-risk (spreads + long options)</option>
                  <option value="spreads_only">Vertical spreads only</option>
                  <option value="single_leg_only">Long calls / puts only</option>
                </select>
                <small>Gemini picks strictly from verified candidates.</small>
              </label>

              <label>
                Take profit target (%)
                <input
                  type="number"
                  min="10"
                  max="90"
                  step="5"
                  value={form.take_profit_pct}
                  disabled={analyzing || busy}
                  onChange={(e) =>
                    setForm((prev) => ({ ...prev, take_profit_pct: Number(e.target.value) }))
                  }
                />
                <small>Close automatically on +gain / +credit capture.</small>
              </label>

              <label>
                Stop loss limit (%)
                <input
                  type="number"
                  min="15"
                  max="90"
                  step="5"
                  value={form.stop_loss_pct}
                  disabled={analyzing || busy}
                  onChange={(e) =>
                    setForm((prev) => ({ ...prev, stop_loss_pct: Number(e.target.value) }))
                  }
                />
                <small>Close automatically if loss reaches threshold.</small>
              </label>

              <label>
                Time stop (exit at DTE &le;)
                <input
                  type="number"
                  min="1"
                  max="14"
                  step="1"
                  value={form.min_dte_exit}
                  disabled={analyzing || busy}
                  onChange={(e) =>
                    setForm((prev) => ({ ...prev, min_dte_exit: Number(e.target.value) }))
                  }
                />
                <small>Avoids expiration &amp; assignment pin risk.</small>
              </label>
            </div>

            <label className="opt-checkbox">
              <input
                type="checkbox"
                checked={form.earnings_blackout}
                disabled={analyzing || busy}
                onChange={(e) =>
                  setForm((prev) => ({ ...prev, earnings_blackout: e.target.checked }))
                }
              />
              <span>Block setups whose expiration spans an upcoming earnings date</span>
            </label>

            <div className="opt-actions">
              <button
                type="button"
                className="button button-primary"
                disabled={analyzing || busy}
                onClick={() => void handleAnalyze()}
              >
                {analyzing ? (
                  <LoaderCircle size={16} className="spinning" />
                ) : (
                  <Sparkles size={16} />
                )}
                Analyze with Gemini
              </button>
              <span className="opt-rth-note">
                Market hours:{' '}
                <strong>
                  {status?.market_hours_open === true
                    ? 'Open (US RTH)'
                    : status?.market_hours_open === false
                      ? 'Closed (approval disabled until RTH)'
                      : 'US RTH (09:30–16:00 ET)'}
                </strong>
              </span>
            </div>
          </section>

          <section className="opt-card">
            <div className="opt-card-title">
              <CheckCircle2 size={16} />
              <h2>Gemini Proposal</h2>
              {proposal && (
                <span className="opt-model-tag">{proposal.model}</span>
              )}
            </div>

            {!proposal ? (
              <p className="opt-empty">
                Choose a ticker and click <strong>Analyze with Gemini</strong> to score
                liquid defined-risk setups.
              </p>
            ) : (
              <div className="opt-proposal">
                <div className="opt-proposal-badges">
                  <span className={`opt-action-badge action-${proposal.action}`}>
                    {proposal.action === 'propose_trade' ? 'Trade Proposed' : 'No Trade'}
                  </span>
                  <span className="opt-meta-pill">
                    Regime: <strong>{regimeLabels[proposal.market_regime] ?? proposal.market_regime}</strong>
                  </span>
                  <span className="opt-meta-pill">
                    Confidence: <strong>{proposal.confidence}%</strong>
                  </span>
                </div>

                <div className="opt-context-grid">
                  <div>
                    <span>Spot</span>
                    <strong>${proposal.market_context.spot_price}</strong>
                  </div>
                  <div>
                    <span>20d HV / ATM IV</span>
                    <strong>
                      {proposal.market_context.hv_20_pct}% / {proposal.market_context.atm_iv_pct}%
                    </strong>
                  </div>
                  <div>
                    <span>Expiration</span>
                    <strong>
                      {proposal.market_context.expiration} ({proposal.market_context.dte}d)
                    </strong>
                  </div>
                  <div>
                    <span>Next earnings</span>
                    <strong>{proposal.market_context.next_earnings_date ?? 'None in window'}</strong>
                  </div>
                </div>

                {proposal.earnings_warning && (
                  <div className="opt-warning">
                    <CircleAlert size={15} />
                    <span>{proposal.earnings_warning}</span>
                  </div>
                )}

                <p className="opt-thesis">{proposal.thesis}</p>

                {proposal.key_risks.length > 0 && (
                  <ul className="opt-risks">
                    {proposal.key_risks.map((risk, idx) => (
                      <li key={idx}>{risk}</li>
                    ))}
                  </ul>
                )}

                {proposal.candidate && (
                  <div className="opt-candidate-box">
                    <div className="opt-candidate-header">
                      <strong>{proposal.candidate.strategy_label}</strong>
                      <span>
                        {proposal.candidate.contracts}x ·{' '}
                        {proposal.candidate.structure === 'credit' ? 'Net Credit' : 'Net Debit'} $
                        {proposal.candidate.limit_price}
                      </span>
                    </div>

                    <div className="opt-legs">
                      {proposal.candidate.legs.map((leg, i) => (
                        <div key={i} className="opt-leg-row">
                          <span className={`leg-side side-${leg.side.toLowerCase()}`}>
                            {leg.side}
                          </span>
                          <strong>
                            {proposal.symbol} ${leg.strike} {leg.right === 'C' ? 'Call' : 'Put'}
                          </strong>
                          <span>Mid ${leg.mid} (IV {leg.iv_pct}%)</span>
                        </div>
                      ))}
                    </div>

                    <div className="opt-payoff-row">
                      <span>
                        Max loss <strong className="negative">${proposal.candidate.max_loss_usd}</strong>
                      </span>
                      <span>
                        Max profit{' '}
                        <strong className="positive">
                          {proposal.candidate.max_profit_usd === 'Unlimited'
                            ? 'Unlimited'
                            : `$${proposal.candidate.max_profit_usd}`}
                        </strong>
                      </span>
                      <span>
                        Breakeven <strong>${proposal.candidate.breakeven_price}</strong>
                      </span>
                    </div>

                    <div className="opt-actions">
                      <button
                        type="button"
                        className="button button-primary"
                        disabled={busy || analyzing}
                        onClick={() => void handleApprove(proposal.proposal_id)}
                      >
                        {busy ? (
                          <LoaderCircle size={15} className="spinning" />
                        ) : (
                          <CheckCircle2 size={15} />
                        )}
                        Approve &amp; Submit Paper Order
                      </button>
                      <button
                        type="button"
                        className="button button-quiet"
                        disabled={busy || analyzing}
                        onClick={() => void handleDismiss()}
                      >
                        <XCircle size={15} />
                        Dismiss
                      </button>
                    </div>
                  </div>
                )}

                {!proposal.candidate && (
                  <div className="opt-actions">
                    <button
                      type="button"
                      className="button button-quiet"
                      disabled={busy || analyzing}
                      onClick={() => void handleDismiss()}
                    >
                      Clear proposal
                    </button>
                  </div>
                )}
              </div>
            )}
          </section>
        </div>
      )}

      {tab === 'positions' && (
        <div className="opt-positions-stack">
          <section className="opt-card">
            <div className="opt-card-title">
              <Activity size={16} />
              <h2>Deterministic Exit Manager (60s US RTH loop)</h2>
              <button
                type="button"
                className={`button ${status?.monitor_state === 'running' ? 'button-quiet' : 'button-primary'} opt-right-btn`}
                disabled={busy}
                onClick={() => void handleToggleMonitor()}
              >
                {status?.monitor_state === 'running' ? <Square size={14} /> : <Play size={14} />}
                {status?.monitor_state === 'running' ? 'Stop exit manager' : 'Start exit manager'}
              </button>
            </div>
            <p className="opt-subcopy">
              Automatically marks active option spreads/contracts and submits paper closing limit
              orders when Take-Profit, Stop-Loss, or DTE-floor rules trigger during US RTH.
            </p>
          </section>

          <section className="opt-card">
            <div className="opt-card-title">
              <CheckCircle2 size={16} />
              <h2>Open Paper Options Positions ({openPositions.length})</h2>
            </div>
            {openPositions.length === 0 ? (
              <p className="opt-empty">No open paper options positions yet.</p>
            ) : (
              <div className="opt-pos-list">
                {openPositions.map((pos) => (
                  <div key={pos.position_id} className="opt-pos-card">
                    <div className="opt-pos-top">
                      <div>
                        <strong>
                          {pos.symbol} · {pos.strategy_label}
                        </strong>
                        <small>
                          {pos.contracts}x · Exp {pos.expiration} ({pos.dte} DTE) ·{' '}
                          {pos.legs.map((l) => `${l.side} ${l.strike}${l.right}`).join(' / ')}
                        </small>
                      </div>
                      <button
                        type="button"
                        className="button button-quiet"
                        disabled={busy}
                        onClick={() => void handleClosePosition(pos.position_id)}
                      >
                        Close position
                      </button>
                    </div>
                    <div className="opt-pos-metrics">
                      <span>
                        Entry <strong>${pos.entry_price}</strong>
                      </span>
                      <span>
                        Mark <strong>${pos.mark_price}</strong>
                      </span>
                      <span>
                        Unrealized P&amp;L{' '}
                        <strong
                          className={Number(pos.unrealized_pnl_usd) >= 0 ? 'positive' : 'negative'}
                        >
                          ${pos.unrealized_pnl_usd} ({pos.pnl_pct >= 0 ? '+' : ''}
                          {pos.pnl_pct}%)
                        </strong>
                      </span>
                      <span>
                        Rules{' '}
                        <strong>
                          TP +{pos.exit_rules.take_profit_pct}% / SL -{pos.exit_rules.stop_loss_pct}%
                          / DTE &le; {pos.exit_rules.min_dte_exit}d
                        </strong>
                      </span>
                    </div>
                  </div>
                ))}
              </div>
            )}
          </section>

          <section className="opt-card">
            <div className="opt-card-title">
              <ClipboardList size={16} />
              <h2>Closed Paper Trades ({closedPositions.length})</h2>
            </div>
            {closedPositions.length === 0 ? (
              <p className="opt-empty">No closed paper options trades yet.</p>
            ) : (
              <div className="opt-closed-list">
                {closedPositions.map((item) => (
                  <div key={item.position_id} className="opt-closed-row">
                    <div>
                      <strong>
                        {item.symbol} · {item.strategy_label} ({item.contracts}x)
                      </strong>
                      <small>
                        {item.exit_reason} · {new Date(item.closed_at).toLocaleString()}
                      </small>
                    </div>
                    <strong
                      className={Number(item.realized_pnl_usd) >= 0 ? 'positive' : 'negative'}
                    >
                      ${item.realized_pnl_usd}
                    </strong>
                  </div>
                ))}
              </div>
            )}
          </section>
        </div>
      )}

      {tab === 'audit' && (
        <section className="opt-card">
          <div className="opt-card-title">
            <ClipboardList size={16} />
            <h2>Options Bot Audit Log</h2>
          </div>
          {auditLog.length === 0 ? (
            <p className="opt-empty">No audit events recorded yet.</p>
          ) : (
            <ol className="opt-audit-list">
              {auditLog.map((entry) => (
                <li key={entry.id}>
                  <time dateTime={entry.at}>{new Date(entry.at).toLocaleString()}</time>
                  <span className={`audit-kind kind-${entry.kind}`}>{entry.kind}</span>
                  <div>
                    <strong>{entry.event}</strong>
                    <small>{entry.detail}</small>
                  </div>
                </li>
              ))}
            </ol>
          )}
        </section>
      )}
    </section>
  )
}

export default OptionsBot
