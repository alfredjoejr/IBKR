import { useEffect, useState } from 'react'
import {
  Bot,
  CircleAlert,
  Layers,
  LoaderCircle,
  Radio,
  ShieldCheck,
  Sparkles,
} from 'lucide-react'
import {
  getBotGridPreview,
  getPaperBotStatus,
  startPaperBot,
  stopPaperBot,
  streamPaperBotStatus,
  type GridPreview,
  type GridRung,
  type PaperBotSettings,
  type PaperBotStatus,
} from './api'
import './BotTrading.css'

const initialSettings: PaperBotSettings = {
  symbol: 'MSFT',
  strategy: 'grid',
  budget: 2500,
  poll_interval_seconds: 30,
  cache_ttl_seconds: 10,
  trend_window: 5,
  grid_mode: 'auto',
  grid_levels: 6,
  stop_loss_flatten: true,
  above_spot_mode: 'dip_only',
  allow_fractional_shares: false,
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

const rungStatusLabels: Record<GridRung['status'], string> = {
  waiting_buy: 'Waiting buy',
  above_spot: 'Above spot · arms on rally',
  holding: 'Holding',
  sell_only: 'Top cap',
}

function optionalPrice(raw: string): number | undefined {
  const trimmed = raw.trim()
  if (!trimmed) return undefined
  const parsed = Number(trimmed)
  return Number.isFinite(parsed) && parsed > 0 ? parsed : undefined
}

function BotTrading() {
  const [settings, setSettings] = useState<PaperBotSettings>(initialSettings)
  const [lowerInput, setLowerInput] = useState('')
  const [upperInput, setUpperInput] = useState('')
  const [stopLossInput, setStopLossInput] = useState('')
  const [preview, setPreview] = useState<GridPreview | null>(null)
  const [previewBusy, setPreviewBusy] = useState(false)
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

  async function handleAutoCalculate() {
    setPreviewBusy(true)
    setError('')
    try {
      const nextPreview = await getBotGridPreview(settings.symbol, settings.grid_levels)
      setPreview(nextPreview)
      setLowerInput(nextPreview.lower_price)
      setUpperInput(nextPreview.upper_price)
      setStopLossInput(nextPreview.stop_loss_price)
    } catch (requestError) {
      setError(
        requestError instanceof Error
          ? requestError.message
          : 'Unable to calculate volatility grid.',
      )
    } finally {
      setPreviewBusy(false)
    }
  }

  async function handleStart() {
    setBusy(true)
    setError('')
    try {
      const payload: PaperBotSettings = {
        ...settings,
        symbol: settings.symbol.trim().toUpperCase() || 'MSFT',
        lower_price: settings.grid_mode === 'manual' ? optionalPrice(lowerInput) : undefined,
        upper_price: settings.grid_mode === 'manual' ? optionalPrice(upperInput) : undefined,
        stop_loss_price: optionalPrice(stopLossInput),
      }
      setStatus(await startPaperBot(payload))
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

  const displayedRungs: GridRung[] = status?.grid_rungs.length
    ? [...status.grid_rungs].reverse()
    : preview
      ? [...preview.levels]
          .map((price, index, all) => {
            const isTop = index === all.length - 1
            const isAboveSpot =
              !isTop &&
              settings.above_spot_mode === 'dip_only' &&
              Number(price) > Number(preview.current_price)
            const rungStatus: GridRung['status'] = isTop
              ? 'sell_only'
              : isAboveSpot
                ? 'above_spot'
                : 'waiting_buy'
            return {
              index,
              price,
              status: rungStatus,
              filled_quantity: '0',
              entry_price: null,
              target_sell_price: isTop ? null : all[index + 1],
            }
          })
          .reverse()
      : []

  const displayedStopLoss = status?.stop_loss_price ?? preview?.stop_loss_price ?? null
  const buyRungCount = Math.max(1, settings.grid_levels - 1)
  const perRungBudget = Number.isFinite(settings.budget)
    ? (settings.budget / buyRungCount).toFixed(2)
    : '0.00'

  return (
    <section className="bot-page">
      <header className="bot-heading">
        <div>
          <div className="bot-eyebrow">Automated paper trading</div>
          <h1>Paper grid bot</h1>
          <p>
            Deterministic ATR volatility grid with strict budget caps, automated
            buy-low / sell-high rungs, and a hard stop-loss floor.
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
          <strong>Paper account only · Hard stop-loss · Non-LLM deterministic rules</strong>
          <p>
            Pre-existing manual positions pause the bot without liquidating them.
            Fresh Finnhub quotes are required on every poll; a breach of the hard
            stop-loss cancels open bot orders and optionally flattens bot-bought shares.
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
            <h2>Grid configuration &amp; risk limits</h2>
            <button
              className="button button-quiet bot-calc-button"
              type="button"
              disabled={busy || active || previewBusy}
              onClick={() => void handleAutoCalculate()}
            >
              {previewBusy ? (
                <LoaderCircle size={14} className="spinning" />
              ) : (
                <Sparkles size={14} />
              )}
              Auto-calculate range
            </button>
          </div>

          <div className="bot-settings-grid">
            <label>
              US stock ticker
              <input
                type="text"
                maxLength={10}
                value={settings.symbol}
                disabled={active || busy}
                onChange={(event) =>
                  setSettings((current) => ({
                    ...current,
                    symbol: event.target.value.toUpperCase(),
                  }))
                }
              />
              <small>Any US equity ticker on IBKR SMART (default MSFT).</small>
            </label>

            <label>
              Range calculation mode
              <select
                value={settings.grid_mode}
                disabled={active || busy}
                onChange={(event) =>
                  setSettings((current) => ({
                    ...current,
                    grid_mode: event.target.value === 'manual' ? 'manual' : 'auto',
                  }))
                }
              >
                <option value="auto">Auto (14-day ATR volatility)</option>
                <option value="manual">Manual bounds</option>
              </select>
              <small>Auto derives bands &amp; stop-loss on start.</small>
            </label>

            <label>
              Total bot budget (USD)
              <input
                type="number"
                min="5"
                max="5000"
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
              <small>~${perRungBudget}/rung across {buyRungCount} buy rungs (max $5,000).</small>
            </label>

            <label>
              Above-spot rungs
              <select
                value={settings.above_spot_mode}
                disabled={active || busy}
                onChange={(event) =>
                  setSettings((current) => ({
                    ...current,
                    above_spot_mode:
                      event.target.value === 'seed_once' ? 'seed_once' : 'dip_only',
                  }))
                }
              >
                <option value="dip_only">Dip-only (wait for pullback)</option>
                <option value="seed_once">Seed once (1 combined buy at spot)</option>
              </select>
              <small>Controls rungs initialized above current price.</small>
            </label>

            <label>
              Grid levels
              <input
                type="number"
                min="3"
                max="20"
                step="1"
                value={settings.grid_levels}
                disabled={active || busy}
                onChange={(event) =>
                  setSettings((current) => ({
                    ...current,
                    grid_levels: Number(event.target.value),
                  }))
                }
              />
              <small>Bounded to 3–20 evenly spaced rungs.</small>
            </label>

            <label>
              Lower grid price (USD)
              <input
                type="number"
                min="0.01"
                step="0.01"
                placeholder={settings.grid_mode === 'auto' ? 'Auto on start' : 'Required'}
                value={lowerInput}
                disabled={active || busy || settings.grid_mode === 'auto'}
                onChange={(event) => setLowerInput(event.target.value)}
              />
              <small>Lowest buy rung price.</small>
            </label>

            <label>
              Upper grid price (USD)
              <input
                type="number"
                min="0.01"
                step="0.01"
                placeholder={settings.grid_mode === 'auto' ? 'Auto on start' : 'Required'}
                value={upperInput}
                disabled={active || busy || settings.grid_mode === 'auto'}
                onChange={(event) => setUpperInput(event.target.value)}
              />
              <small>Top sell target cap.</small>
            </label>

            <label>
              Hard stop-loss floor (USD)
              <input
                type="number"
                min="0.01"
                step="0.01"
                placeholder="Auto below lower grid"
                value={stopLossInput}
                disabled={active || busy}
                onChange={(event) => setStopLossInput(event.target.value)}
              />
              <small>Must stay below the lower grid price.</small>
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
          </div>

          <label className="bot-checkbox">
            <input
              type="checkbox"
              checked={settings.stop_loss_flatten}
              disabled={active || busy}
              onChange={(event) =>
                setSettings((current) => ({
                  ...current,
                  stop_loss_flatten: event.target.checked,
                }))
              }
            />
            <span>Sell bot-bought shares automatically if hard stop-loss triggers</span>
          </label>

          <label className="bot-checkbox">
            <input
              type="checkbox"
              checked={Boolean(settings.allow_fractional_shares)}
              disabled={active || busy}
              onChange={(event) =>
                setSettings((current) => ({
                  ...current,
                  allow_fractional_shares: event.target.checked,
                }))
              }
            />
            <span>Allow fractional shares (requires IBKR fractional trading permission)</span>
          </label>

          {preview && (
            <div className="bot-preview-strip">
              <span>
                {preview.symbol} spot <strong>${preview.current_price}</strong>
              </span>
              <span>
                14d ATR <strong>${preview.atr_14}</strong>
              </span>
              <span>
                Step <strong>${preview.grid_step}</strong>
              </span>
              <span>
                Stop floor <strong>${preview.stop_loss_price}</strong>
              </span>
            </div>
          )}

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
              {status?.state === 'unknown' ? 'Reconcile & start' : 'Start grid bot'}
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
            <Metric label="Last price" value={status?.last_price ? `$${status.last_price}` : '—'} />
            <Metric label="Realized P&L" value={status ? `$${status.realized_pnl}` : '—'} />
            <Metric label="Grid buys / sells" value={status ? `${status.metrics.grid_buys} / ${status.metrics.grid_sells}` : '—'} />
            <Metric label="Bot held shares" value={status?.bot_held_quantity ?? '0'} />
            <Metric label="Evaluations" value={status?.metrics.evaluations ?? '—'} />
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
            <span>Symbol <strong>{status?.symbol ?? settings.symbol}</strong></span>
            <span>Mode <strong>{status?.grid_mode ?? settings.grid_mode}</strong></span>
            <span>
              Market hours{' '}
              <strong>
                {status?.market_hours_open === true
                  ? 'Open (US RTH)'
                  : status?.market_hours_open === false
                    ? 'Closed (waiting for RTH)'
                    : 'US RTH (09:30–16:00 ET)'}
              </strong>
            </span>
            <span>Stop triggers <strong>{status?.metrics.stop_loss_triggers ?? 0}</strong></span>
            <span>Persistence <strong>{status?.persistence_status ?? '—'}</strong></span>
          </div>
        </section>
      </div>

      <section className="bot-card">
        <div className="bot-card-title">
          <Layers size={17} />
          <h2>Grid ladder</h2>
          <span className="bot-activity-live">
            {displayedRungs.length ? `${displayedRungs.length} rungs` : 'Click Auto-calculate range or start bot'}
          </span>
        </div>
        {displayedRungs.length ? (
          <div className="bot-ladder">
            {displayedRungs.map((rung) => (
              <div key={rung.index} className={`bot-rung rung-${rung.status}`}>
                <span className="bot-rung-index">#{rung.index + 1}</span>
                <strong className="bot-rung-price">${rung.price}</strong>
                <span className="bot-rung-status">
                  {rungStatusLabels[rung.status]}
                  {rung.status === 'holding' && rung.target_sell_price
                    ? ` → sell @ $${rung.target_sell_price}`
                    : rung.target_sell_price && rung.status === 'waiting_buy'
                      ? ` · target $${rung.target_sell_price}`
                      : ''}
                </span>
                <span className="bot-rung-qty">
                  {Number(rung.filled_quantity) > 0 ? `${rung.filled_quantity} sh` : '—'}
                </span>
              </div>
            ))}
            {displayedStopLoss && (
              <div className="bot-rung rung-stop-loss">
                <span className="bot-rung-index">SL</span>
                <strong className="bot-rung-price">${displayedStopLoss}</strong>
                <span className="bot-rung-status">
                  Hard stop-loss floor ({settings.stop_loss_flatten ? 'cancel & flatten' : 'cancel & pause'})
                </span>
                <span className="bot-rung-qty">Floor</span>
              </div>
            )}
          </div>
        ) : (
          <p className="bot-empty-activity">No grid levels configured yet.</p>
        )}
      </section>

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
