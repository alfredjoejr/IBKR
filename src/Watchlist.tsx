import { useCallback, useEffect, useRef, useState } from 'react'
import type { KeyboardEvent } from 'react'
import { LoaderCircle, RefreshCw, Search, X } from 'lucide-react'
import {
  getSavedWatchlistSymbols,
  getWatchlist,
  saveWatchlistSymbols,
  searchSymbols,
  type SymbolSearchResult,
  type WatchlistItem,
  type WatchlistRatings,
} from './api'
import './Watchlist.css'

const STORAGE_KEY = 'glassfolio.watchlist'
const SNAPSHOT_KEY = 'glassfolio.watchlist.snapshot'
const DEFAULT_SYMBOLS = [
  'NVDA',
  'NFLX',
  'MSFT',
  'IBKR',
  'GOOGL',
  'GOOG',
  'AVGO',
  'AAPL',
  'AZN',
  'HSBA.L',
]

function loadStoredSymbols(): string[] {
  try {
    const raw = window.localStorage.getItem(STORAGE_KEY)
    if (!raw) return DEFAULT_SYMBOLS
    const parsed = JSON.parse(raw)
    if (
      Array.isArray(parsed) &&
      parsed.every((item) => typeof item === 'string' && item.trim().length > 0)
    ) {
      return parsed
    }
  } catch {
    // ignore storage errors
  }
  return DEFAULT_SYMBOLS
}

function loadStoredSnapshot(symbols: string[]): {
  items: WatchlistItem[]
  retrievedAt: string
} {
  try {
    const raw = window.localStorage.getItem(SNAPSHOT_KEY)
    if (!raw) return { items: [], retrievedAt: '' }
    const parsed = JSON.parse(raw) as {
      items?: WatchlistItem[]
      retrievedAt?: string
    }
    if (!Array.isArray(parsed?.items)) return { items: [], retrievedAt: '' }
    const bySymbol = new Map(parsed.items.map((item) => [item.symbol, item]))
    const matched = symbols
      .map((symbol) => bySymbol.get(symbol))
      .filter((item): item is WatchlistItem => item !== undefined)
    return {
      items: matched,
      retrievedAt: typeof parsed.retrievedAt === 'string' ? parsed.retrievedAt : '',
    }
  } catch {
    return { items: [], retrievedAt: '' }
  }
}

function saveSnapshot(items: WatchlistItem[], retrievedAt: string) {
  try {
    window.localStorage.setItem(
      SNAPSHOT_KEY,
      JSON.stringify({ items, retrievedAt }),
    )
  } catch {
    // ignore storage errors
  }
}

function formatPrice(value: number | null, currency: string | null): string {
  if (value === null) return '—'
  if (currency === 'GBp') {
    return `${value.toLocaleString('en-US', {
      minimumFractionDigits: 2,
      maximumFractionDigits: 2,
    })}p`
  }
  if (!currency || currency === 'USD') {
    return value.toLocaleString('en-US', {
      style: 'currency',
      currency: 'USD',
      minimumFractionDigits: 2,
      maximumFractionDigits: 2,
    })
  }
  return `${value.toLocaleString('en-US', {
    minimumFractionDigits: 2,
    maximumFractionDigits: 2,
  })} ${currency}`
}

function formatSignedPct(value: number | null): string {
  if (value === null) return '—'
  const sign = value >= 0 ? '+' : ''
  return `${sign}${value.toFixed(2)}%`
}

function formatUpdatedTime(iso: string): string {
  if (!iso) return ''
  const date = new Date(iso)
  if (Number.isNaN(date.getTime())) return ''
  return date.toLocaleTimeString([], { hour: '2-digit', minute: '2-digit', hour12: false })
}

function consensusTone(consensus: WatchlistItem['consensus']): string {
  if (consensus === 'Strong Buy' || consensus === 'Buy') return 'buy'
  if (consensus === 'Sell' || consensus === 'Strong Sell') return 'sell'
  return 'hold'
}

function RatingBar({ ratings }: { ratings: WatchlistRatings }) {
  const buy = ratings.strong_buy + ratings.buy
  const hold = ratings.hold
  const sell = ratings.sell + ratings.strong_sell
  const total = buy + hold + sell
  if (total <= 0) return null

  return (
    <>
      <div className="rating-bar" aria-hidden="true">
        {buy > 0 && <span className="seg-buy" style={{ flexGrow: buy }} />}
        {hold > 0 && <span className="seg-hold" style={{ flexGrow: hold }} />}
        {sell > 0 && <span className="seg-sell" style={{ flexGrow: sell }} />}
      </div>
      <div className="rating-breakdown">
        <span className={`rating-stat buy ${buy === 0 ? 'zero' : ''}`}>
          <i />Buy <strong>{buy}</strong>
        </span>
        <span className={`rating-stat hold ${hold === 0 ? 'zero' : ''}`}>
          <i />Hold <strong>{hold}</strong>
        </span>
        <span className={`rating-stat sell ${sell === 0 ? 'zero' : ''}`}>
          <i />Sell <strong>{sell}</strong>
        </span>
      </div>
    </>
  )
}

function Watchlist() {
  const [symbols, setSymbols] = useState<string[]>(loadStoredSymbols)
  const [initialSnapshot] = useState(() => loadStoredSnapshot(symbols))
  const [items, setItems] = useState<WatchlistItem[]>(initialSnapshot.items)
  const [retrievedAt, setRetrievedAt] = useState(initialSnapshot.retrievedAt)
  const [loading, setLoading] = useState(initialSnapshot.items.length === 0)
  const [error, setError] = useState('')

  const [query, setQuery] = useState('')
  const [results, setResults] = useState<SymbolSearchResult[]>([])
  const [searching, setSearching] = useState(false)
  const [dropdownOpen, setDropdownOpen] = useState(false)
  const [activeIndex, setActiveIndex] = useState(-1)
  const searchRef = useRef<HTMLDivElement>(null)

  useEffect(() => {
    let active = true
    getSavedWatchlistSymbols()
      .then((data) => {
        if (active && Array.isArray(data.symbols)) {
          setSymbols((current) =>
            JSON.stringify(current) === JSON.stringify(data.symbols)
              ? current
              : data.symbols,
          )
        }
      })
      .catch(() => {
        // fallback to localStorage symbols when offline or unconfigured
      })
    return () => {
      active = false
    }
  }, [])

  useEffect(() => {
    try {
      window.localStorage.setItem(STORAGE_KEY, JSON.stringify(symbols))
    } catch {
      // ignore storage errors
    }
  }, [symbols])

  const fetchWatchlist = useCallback(async (list: string[], showSpinner = true) => {
    if (list.length === 0) {
      setItems([])
      setLoading(false)
      setError('')
      return
    }
    if (showSpinner) setLoading(true)
    setError('')
    try {
      const data = await getWatchlist(list)
      setItems(data.items)
      setRetrievedAt(data.retrieved_at)
      saveSnapshot(data.items, data.retrieved_at)
    } catch (requestError) {
      setError(
        requestError instanceof Error
          ? requestError.message
          : 'Unable to load watchlist.',
      )
    } finally {
      if (showSpinner) setLoading(false)
    }
  }, [])

  useEffect(() => {
    if (symbols.length === 0) return
    let active = true

    const runFetch = () => {
      getWatchlist(symbols)
        .then((data) => {
          if (active) {
            setItems(data.items)
            setRetrievedAt(data.retrieved_at)
            saveSnapshot(data.items, data.retrieved_at)
            setError('')
          }
        })
        .catch((requestError: unknown) => {
          if (active) {
            setError(
              requestError instanceof Error
                ? requestError.message
                : 'Unable to load watchlist.',
            )
          }
        })
        .finally(() => {
          if (active) setLoading(false)
        })
    }

    runFetch()
    const timer = window.setInterval(runFetch, 60_000)
    return () => {
      active = false
      window.clearInterval(timer)
    }
  }, [symbols])

  useEffect(() => {
    const trimmed = query.trim()
    if (!trimmed) return
    const handle = window.setTimeout(async () => {
      setSearching(true)
      try {
        const data = await searchSymbols(trimmed)
        setResults(data.results)
        setDropdownOpen(true)
        setActiveIndex(-1)
      } catch {
        setResults([])
      } finally {
        setSearching(false)
      }
    }, 300)
    return () => window.clearTimeout(handle)
  }, [query])

  useEffect(() => {
    function handleOutsideClick(event: MouseEvent) {
      if (searchRef.current && !searchRef.current.contains(event.target as Node)) {
        setDropdownOpen(false)
      }
    }
    document.addEventListener('mousedown', handleOutsideClick)
    return () => document.removeEventListener('mousedown', handleOutsideClick)
  }, [])

  function addSymbol(rawSymbol: string) {
    const normalized = rawSymbol.trim().toUpperCase()
    if (!normalized) return
    if (!symbols.includes(normalized)) {
      const previous = symbols
      const next = [...symbols, normalized]
      setSymbols(next)
      setError('')
      void saveWatchlistSymbols(next).catch((saveErr: unknown) => {
        setSymbols(previous)
        setError(
          saveErr instanceof Error
            ? saveErr.message
            : 'Unable to save watchlist changes.',
        )
      })
    }
    setQuery('')
    setResults([])
    setDropdownOpen(false)
    setActiveIndex(-1)
  }

  function removeSymbol(symbol: string) {
    const previous = symbols
    const next = symbols.filter((item) => item !== symbol)
    setSymbols(next)
    setItems((current) => current.filter((item) => item.symbol !== symbol))
    if (next.length === 0) setLoading(false)
    setError('')
    void saveWatchlistSymbols(next).catch((saveErr: unknown) => {
      setSymbols(previous)
      setError(
        saveErr instanceof Error
          ? saveErr.message
          : 'Unable to save watchlist changes.',
      )
    })
  }

  function handleSearchKeyDown(event: KeyboardEvent<HTMLInputElement>) {
    if (event.key === 'ArrowDown') {
      if (!results.length) return
      event.preventDefault()
      setDropdownOpen(true)
      setActiveIndex((prev) => (prev + 1) % results.length)
    } else if (event.key === 'ArrowUp') {
      if (!results.length) return
      event.preventDefault()
      setDropdownOpen(true)
      setActiveIndex((prev) => (prev <= 0 ? results.length - 1 : prev - 1))
    } else if (event.key === 'Escape') {
      setDropdownOpen(false)
      setActiveIndex(-1)
    } else if (event.key === 'Enter') {
      event.preventDefault()
      if (dropdownOpen && activeIndex >= 0 && results[activeIndex]) {
        addSymbol(results[activeIndex].symbol)
      } else if (query.trim()) {
        addSymbol(query)
      }
    }
  }

  const updatedLabel = formatUpdatedTime(retrievedAt)

  return (
    <div className="watchlist-page">
      <div className="watchlist-header">
        <h1>Watchlist</h1>
        <div className="watchlist-controls">
          <div className="watchlist-search-wrap" ref={searchRef}>
            <div className="watchlist-search">
              <Search size={15} aria-hidden="true" />
              <input
                aria-label="Search stocks to add"
                placeholder="Search stocks to add…"
                value={query}
                onChange={(event) => {
                  const next = event.target.value
                  setQuery(next)
                  if (!next.trim()) {
                    setResults([])
                    setDropdownOpen(false)
                    setActiveIndex(-1)
                  }
                }}
                onFocus={() => {
                  if (results.length > 0) setDropdownOpen(true)
                }}
                onKeyDown={handleSearchKeyDown}
              />
              {searching && <LoaderCircle size={14} className="spinning" />}
            </div>
            {dropdownOpen && (
              <div className="search-dropdown" role="listbox">
                {results.length === 0 ? (
                  <div className="search-empty">No matching stocks</div>
                ) : (
                  results.map((item, index) => (
                    <button
                      key={item.symbol}
                      type="button"
                      role="option"
                      aria-selected={index === activeIndex}
                      className={`search-option ${index === activeIndex ? 'active' : ''}`}
                      onClick={() => addSymbol(item.symbol)}
                    >
                      <strong>{item.symbol}</strong>
                      <span>{item.description}</span>
                    </button>
                  ))
                )}
              </div>
            )}
          </div>
          {updatedLabel && (
            <span className="watchlist-updated">Updated {updatedLabel}</span>
          )}
          <button
            className="icon-button"
            type="button"
            onClick={() => void fetchWatchlist(symbols, true)}
            aria-label="Refresh watchlist"
            title="Refresh"
          >
            <RefreshCw size={15} className={loading ? 'spinning' : ''} />
          </button>
        </div>
      </div>

      {error && (
        <div className="error-banner" role="alert">
          <span>{error}</span>
          <button type="button" onClick={() => void fetchWatchlist(symbols, true)}>
            Try again
          </button>
        </div>
      )}

      {loading && items.length === 0 ? (
        <div className="loading-state">
          <LoaderCircle size={20} className="spinning" />
          <span>Loading watchlist…</span>
        </div>
      ) : (
        <section className="panel watchlist-panel glass-panel">
          <div className="watchlist-table-wrap">
            <table className="watchlist-table">
              <thead>
                <tr>
                  <th>Symbol</th>
                  <th>Price</th>
                  <th>Change</th>
                  <th>Analyst rating</th>
                  <th>Forecast</th>
                  <th aria-label="Actions" />
                </tr>
              </thead>
              <tbody>
                {items.map((item) => {
                  const targetTooltip =
                    item.price_target &&
                    item.price_target.low !== null &&
                    item.price_target.high !== null
                      ? `Low ${formatPrice(item.price_target.low, item.currency)} · High ${formatPrice(item.price_target.high, item.currency)}`
                      : undefined

                  return (
                    <tr key={item.symbol}>
                      <td>
                        <div className="wl-symbol-cell">
                          <strong>{item.symbol}</strong>
                          <small>
                            {(item.name ?? item.symbol).toUpperCase()}
                          </small>
                        </div>
                      </td>
                      {item.status === 'unavailable' ? (
                        <>
                          <td colSpan={4} className="wl-unavailable">
                            Data unavailable
                          </td>
                        </>
                      ) : (
                        <>
                          <td className="wl-price">
                            {formatPrice(item.price, item.currency)}
                          </td>
                          <td>
                            <span
                              className={`wl-change ${
                                item.change_pct === null
                                  ? 'neutral'
                                  : item.change_pct >= 0
                                    ? 'positive'
                                    : 'negative'
                              }`}
                            >
                              {formatSignedPct(item.change_pct)}
                            </span>
                          </td>
                          <td>
                            {item.consensus ? (() => {
                              const ratingTotal = item.ratings
                                ? item.ratings.strong_buy +
                                  item.ratings.buy +
                                  item.ratings.hold +
                                  item.ratings.sell +
                                  item.ratings.strong_sell
                                : null
                              const displayedCount =
                                ratingTotal && ratingTotal > 0
                                  ? ratingTotal
                                  : item.analyst_count

                              return (
                                <div className="wl-rating">
                                  <div className="wl-rating-top">
                                    <span
                                      className={`consensus-pill ${consensusTone(item.consensus)}`}
                                    >
                                      {item.consensus}
                                    </span>
                                    {displayedCount !== null && (
                                      <span className="wl-analyst-count">
                                        {displayedCount} analysts
                                      </span>
                                    )}
                                  </div>
                                  {item.ratings && <RatingBar ratings={item.ratings} />}
                                </div>
                              )
                            })() : (
                              <span className="neutral-note">—</span>
                            )}
                          </td>
                          <td>
                            {item.price_target ? (
                              <div className="wl-forecast" title={targetTooltip}>
                                <strong>
                                  {formatPrice(item.price_target.mean, item.currency)}
                                </strong>
                                {item.upside_pct !== null && (
                                  <small
                                    className={
                                      item.upside_pct >= 0 ? 'positive' : 'negative'
                                    }
                                  >
                                    {formatSignedPct(item.upside_pct)}
                                  </small>
                                )}
                              </div>
                            ) : (
                              <span className="neutral-note">—</span>
                            )}
                          </td>
                        </>
                      )}
                      <td className="wl-remove-cell">
                        <button
                          type="button"
                          className="wl-remove-btn"
                          onClick={() => removeSymbol(item.symbol)}
                          aria-label={`Remove ${item.symbol}`}
                          title={`Remove ${item.symbol}`}
                        >
                          <X size={14} />
                        </button>
                      </td>
                    </tr>
                  )
                })}
                {items.length === 0 && (
                  <tr>
                    <td colSpan={6} className="empty-table">
                      Search above to add stocks to your watchlist.
                    </td>
                  </tr>
                )}
              </tbody>
            </table>
          </div>
        </section>
      )}
    </div>
  )
}

export default Watchlist
