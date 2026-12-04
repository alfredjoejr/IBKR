import { useEffect, useState } from 'react'
import { Bot, CircleAlert, LoaderCircle, Radio, ShieldCheck } from 'lucide-react'
import {
  getPaperBotStatus,
  startPaperBot,
  stopPaperBot,
  streamPaperBotStatus,
  type PaperBotSettings,
  type PaperBotStatus,
} from './api'
import './BotTrading.css'

const initialSettings: PaperBotSettings = {
  budget: 25,
  poll_interval_seconds: 30,
  cache_ttl_seconds: 10,
  trend_window: 5,
}

const stateLabels: Record<PaperBotStatus['state'], string> = {
  stopped: 'Stopped',
  starting: 'Starting',
  running: 'Running',
  paused: 'Paused',
  degraded: 'Degraded',
  stopping: 'Stopping',
  stopping_unknown: 'Stop unconfirmed',
  unknown: 'Previous state unknown',
}

function BotTrading() {
  const [settings, setSettings] = useState(initialSettings)
  const [status, setStatus] = useState<PaperBotStatus | null>(null)
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState('')
  const [streamConnected, setStreamConnected] = useState(false)

  useEffect(() => {
    const controller = new AbortController()
    let streamHasStatus = false
    void getPaperBotStatus()
      .then((nextStatus) => {
        if (!controller.signal.aborted && !streamHasStatus) setStatus(nextStatus)
      })
      .catch((requestError: unknown) => {
        if (!controller.signal.aborted) {
          setError(
            requestError instanceof Error
              ? requestError.message
              : 'Unable to load paper bot status.',
          )
        }
      })
    void streamPaperBotStatus(
      controller.signal,
      (nextStatus) => {
        streamHasStatus = true
        setStatus(nextStatus)
      },
      setStreamConnected,
    )
    return () => controller.abort()
  }, [])

  const active =
    status !== null &&
    status.state !== 'stopped' &&
    status.state !== 'unknown'

  async function handleStart() {
    setBusy(true)
    setError('')
    try {
      setStatus(await startPaperBot(settings))
    } catch (requestError) {
      setError(
        requestError instanceof Error
          ? requestError.message
          : 'Unable to start the paper bot.',
      )
    } finally {
      setBusy(false)
    }
  }

  async function handleStop() {
    setBusy(true)
    setError('')
    try {
      setStatus(await stopPaperBot())
    } catch (requestError) {
      setError(
        requestError instanceof Error
          ? requestError.message
          : 'Unable to stop the paper bot.',
      )
    } finally {
      setBusy(false)
    }
  }

  return (
    <section className="bot-page">
      <header className="bot-heading">
        <div>
          <div className="bot-eyebrow">Automated trading</div>
          <h1>Paper bot</h1>
          <p>
            One-symbol MSFT trend signal with a strict paper-account boundary.
            It waits for the configured sample window and submits at most one
            limit order per start.
          </p>
        </div>
        <div className={`bot-state-badge state-${status?.state ?? 'unknown'}`}>
          <span />
          {status ? stateLabels[status.state] : 'Loading'}
        </div>
      </header>

      <div className="bot-safety-notice" role="note">
        <ShieldCheck size={18} />
        <div>
          <strong>Paper trading only · MSFT only · Buy-only</strong>
          <p>
            Existing MSFT positions pause the bot. It never adopts, adds to, sells,
            or liquidates existing holdings. Quotes must have a fresh Finnhub source
            timestamp; outages pause trading without a simulated fallback.
          </p>
        </div>
      </div>

      {error && (
        <div className="bot-error" role="alert">
          <CircleAlert size={16} />
          <span>{error}</span>
        </div>
      )}

      {status?.last_error && (
        <div className="bot-warning" role="status">
          <CircleAlert size={16} />
          <span>{status.last_error}</span>
        </div>
      )}

      <div className="bot-layout">
        <section className="bot-card">
          <div className="bot-card-title">
            <Bot size={17} />
            <h2>Risk limits</h2>
          </div>
          <div className="bot-settings-grid">
            <label>
              Per-order budget (USD)
              <input
                type="number"
                min="5"
                max="100"
                step="0.01"
                value={settings.budget}
                disabled={active || busy}
                onChange={(event) =>
                  setSettings((current) => ({
                    ...current,
                    budget: Number(event.target.value),
                  }))
                }
              />
              <small>USD 5–100 maximum. Default USD 25.</small>
            </label>
            <label>
              Poll interval (seconds)
              <input
                type="number"
                min="10"
                max="120"
                step="1"
                value={settings.poll_interval_seconds}
                disabled={active || busy}
                onChange={(event) =>
                  setSettings((current) => ({
                    ...current,
                    poll_interval_seconds: Number(event.target.value),
                  }))
                }
              />
              <small>Bounded to 10–120 seconds.</small>
            </label>
            <label>
              Quote cache (seconds)
              <input
                type="number"
                min="2"
                max="30"
                step="1"
                value={settings.cache_ttl_seconds}
                disabled={active || busy}
                onChange={(event) =>
                  setSettings((current) => ({
                    ...current,
                    cache_ttl_seconds: Number(event.target.value),
                  }))
                }
              />
              <small>Source timestamp freshness is checked separately.</small>
            </label>
            <label>
              Trend samples
              <input
                type="number"
                min="5"
                max="20"
                step="1"
                value={settings.trend_window}
                disabled={active || busy}
                onChange={(event) =>
                  setSettings((current) => ({
                    ...current,
                    trend_window: Number(event.target.value),
                  }))
                }
              />
              <small>Bounded to 5–20 source-timestamped quotes.</small>
            </label>
          </div>
          <div className="bot-actions">
            <button
              className="button button-primary"
              type="button"
              onClick={() => void handleStart()}
              disabled={busy || active}
            >
              {busy && !active ? (
                <LoaderCircle size={16} className="spinning" />
              ) : (
                <Bot size={16} />
              )}
              {status?.state === 'unknown' ? 'Reconcile & start' : 'Start paper bot'}
            </button>
            <button
              className="button button-quiet"
              type="button"
              onClick={() => void handleStop()}
              disabled={busy || !active}
            >
              Stop
            </button>
            <span className="bot-stream-state">
              <Radio size={14} />
              {streamConnected ? 'Live status connected' : 'Reconnecting to live status'}
            </span>
          </div>
          <p className="bot-disclaimer">
            A stop timeout is reported as unconfirmed; verify the paper account
            before taking any further action. No live orders are permitted.
          </p>
        </section>

        <section className="bot-card">
          <div className="bot-card-title">
            <Radio size={17} />
            <h2>Runtime status</h2>
          </div>
          <div className="bot-metrics">
            <Metric label="Evaluations" value={status?.metrics.evaluations ?? '—'} />
            <Metric label="Fresh quotes" value={status?.metrics.fresh_quotes ?? '—'} />
            <Metric label="Quote errors" value={status?.metrics.quote_errors ?? '—'} />
            <Metric label="Orders submitted" value={status?.metrics.order_attempts ?? '—'} />
            <Metric label="Position blocks" value={status?.metrics.manual_position_blocks ?? '—'} />
            <Metric
              label="Last latency"
              value={
                status?.metrics.last_latency_ms === null ||
                status?.metrics.last_latency_ms === undefined
                  ? '—'
                  : `${status.metrics.last_latency_ms} ms`
              }
            />
          </div>
          <div className="bot-runtime-meta">
            <span>Symbol <strong>{status?.symbol ?? 'MSFT'}</strong></span>
            <span>Provider <strong>{status?.quote_provider ?? 'Finnhub'}</strong></span>
            <span>Persistence <strong>{status?.persistence_status ?? '—'}</strong></span>
          </div>
        </section>
      </div>

      <section className="bot-card bot-activity-card">
        <div className="bot-card-title">
          <Radio size={17} />
          <h2>Recent activity</h2>
          <span className="bot-activity-live">Bounded history</span>
        </div>
        {status?.activity.length ? (
          <ol className="bot-activity-list" aria-live="polite">
            {[...status.activity].reverse().map((item, index) => (
              <li key={`${item.at}-${index}`}>
                <time dateTime={item.at}>{new Date(item.at).toLocaleString()}</time>
                <span>{item.event}</span>
              </li>
            ))}
          </ol>
        ) : (
          <p className="bot-empty-activity">No bot activity yet.</p>
        )}
      </section>
    </section>
  )
}

function Metric({ label, value }: { label: string; value: string | number }) {
  return (
    <div className="bot-metric">
      <span>{label}</span>
      <strong>{value}</strong>
    </div>
  )
}

export default BotTrading
