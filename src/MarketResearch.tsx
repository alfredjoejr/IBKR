import { useState } from 'react'
import type { FormEvent } from 'react'
import {
  ArrowUpRight,
  CalendarDays,
  Clock3,
  MessageSquareText,
  Newspaper,
  Radio,
  Search,
  Sparkles,
  Star,
} from 'lucide-react'
import {
  getResearch,
  type ResearchBrief,
  type ResearchCatalystSection,
  type ResearchMarketSection,
} from './api'
import './MarketResearch.css'

const promptSuggestions = [
  'Summarize the latest news for Nvidia (NVDA)',
  'What catalysts are coming up for Apple (AAPL)?',
  'Compare analyst trends for Microsoft (MSFT)',
]

function formatTimestamp(value: string | null | undefined) {
  if (!value) return 'Timestamp unavailable'
  const date = new Date(value)
  return Number.isNaN(date.getTime()) ? value : date.toLocaleString()
}

function unavailableMessage(status: string, error?: string) {
  if (status === 'unavailable') return error ?? 'This source is unavailable.'
  return 'No data was returned for this company.'
}

function ResearchSource({ url, provider, freshness, retrievedAt }: {
  url: string
  provider: string
  freshness: string
  retrievedAt: string
}) {
  return (
    <div className="research-source-line">
      <a href={url} target="_blank" rel="noreferrer">{provider} source</a>
      <span>{freshness} · Retrieved {formatTimestamp(retrievedAt)}</span>
    </div>
  )
}

function LiveResearch({ brief }: { brief: ResearchBrief }) {
  return (
    <>
      <div className="research-live-heading">
        <div>
          <span className="research-overline">SOURCED RESEARCH BRIEF</span>
          <h2>{brief.symbols.join(', ')}</h2>
        </div>
        <span className="research-live-timestamp">
          Generated {formatTimestamp(brief.generated_at)}
        </span>
      </div>
      <p className="research-summary">{brief.summary}</p>
      <section className="research-grid" aria-label="Live research results">
        {brief.sections.news.map((section) => (
          <article className="research-card glass-panel news-card" key={`news-${section.symbol}`}>
            <div className="research-card-heading">
              <span className="research-card-icon news-icon"><Newspaper size={17} /></span>
              <span className="research-card-tag">NEWS · {section.symbol}</span>
            </div>
            {section.status === 'available' ? section.items.map((item, index) => (
              <div className="research-live-item" key={`${item.source_url}-${index}`}>
                {item.source_url ? (
                  <a className="research-live-title" href={item.source_url} target="_blank" rel="noreferrer">
                    {item.headline || 'Untitled news item'}
                  </a>
                ) : (
                  <strong>{item.headline || 'Untitled news item'}</strong>
                )}
                <p>{item.summary || 'No article summary was provided.'}</p>
                <span>{item.source || 'Publisher unavailable'} · {formatTimestamp(item.published_at)}</span>
              </div>
            )) : <p className="research-empty">{unavailableMessage(section.status, section.error)}</p>}
            <ResearchSource
              url={section.source_url}
              provider={section.provider}
              freshness={section.freshness}
              retrievedAt={section.retrieved_at}
            />
          </article>
        ))}
        {brief.sections.market_signals.map((section: ResearchMarketSection) => (
          <article className="research-card glass-panel signal-card" key={`market-${section.symbol}`}>
            <div className="research-card-heading">
              <span className="research-card-icon signal-icon"><Radio size={17} /></span>
              <span className="research-card-tag">MARKET SIGNALS · {section.symbol}</span>
            </div>
            {section.status === 'available' ? (
              <div className="research-live-item">
                <strong>Latest price: {section.current_price == null ? '—' : section.current_price.toFixed(2)}</strong>
                <p>
                  Daily change {section.change_pct == null ? 'unavailable' : `${section.change_pct.toFixed(2)}%`}
                  {' · '}Latest daily move {section.latest_daily_return_pct == null ? 'unavailable' : `${section.latest_daily_return_pct.toFixed(2)}%`}
                </p>
                <span>
                  Volume vs. 20-day average {section.latest_volume_vs_20_day_average == null
                    ? 'unavailable'
                    : `${section.latest_volume_vs_20_day_average.toFixed(2)}×`}
                  {' · '}Observed {formatTimestamp(section.observed_at)}
                </span>
              </div>
            ) : <p className="research-empty">{unavailableMessage(section.status, section.error)}</p>}
            <ResearchSource
              url={section.source_url}
              provider={section.provider}
              freshness={section.freshness}
              retrievedAt={section.retrieved_at}
            />
          </article>
        ))}
        {brief.sections.analyst_ratings.map((section) => (
          <article className="research-card glass-panel analyst-card" key={`analysts-${section.symbol}`}>
            <div className="research-card-heading">
              <span className="research-card-icon analyst-icon"><Star size={17} /></span>
              <span className="research-card-tag">ANALYST TRENDS · {section.symbol}</span>
            </div>
            {section.status === 'available' ? section.ratings.slice(0, 3).map((rating) => (
              <div className="research-live-item" key={rating.period ?? 'unknown-period'}>
                <strong>Rating counts · {rating.period || 'Period unavailable'}</strong>
                <p>
                  Strong buy {rating.strong_buy ?? '—'} · Buy {rating.buy ?? '—'} · Hold {rating.hold ?? '—'}
                  {' · '}Sell {rating.sell ?? '—'} · Strong sell {rating.strong_sell ?? '—'}
                </p>
              </div>
            )) : <p className="research-empty">{unavailableMessage(section.status, section.error)}</p>}
            <ResearchSource
              url={section.source_url}
              provider={section.provider}
              freshness={section.freshness}
              retrievedAt={section.retrieved_at}
            />
          </article>
        ))}
        {brief.sections.upcoming_catalysts.map((section: ResearchCatalystSection) => (
          <article className="research-card glass-panel catalyst-card" key={`catalysts-${section.symbol}`}>
            <div className="research-card-heading">
              <span className="research-card-icon catalyst-icon"><CalendarDays size={17} /></span>
              <span className="research-card-tag">UPCOMING CATALYSTS · {section.symbol}</span>
            </div>
            {section.status === 'available' ? section.events.map((event, index) => (
              <div className="research-live-item" key={`${event.date}-${index}`}>
                <strong>{event.event} · {event.date || 'Date unavailable'}</strong>
                <p>
                  {event.hour || 'Time unavailable'}
                  {event.eps_estimate == null ? '' : ` · EPS estimate ${event.eps_estimate}`}
                  {event.revenue_estimate == null ? '' : ` · Revenue estimate ${event.revenue_estimate}`}
                </p>
              </div>
            )) : <p className="research-empty">{unavailableMessage(section.status, section.error)}</p>}
            <ResearchSource
              url={section.source_url}
              provider={section.provider}
              freshness={section.freshness}
              retrievedAt={section.retrieved_at}
            />
          </article>
        ))}
      </section>
      <div className="research-footnote">
        <span><MessageSquareText size={14} />Analyst trends are counts, not investment recommendations; events are earnings dates only.</span>
        <span>Summary model: {brief.model}</span>
      </div>
    </>
  )
}

function MarketResearch() {
  const [prompt, setPrompt] = useState('')
  const [research, setResearch] = useState<ResearchBrief | null>(null)
  const [error, setError] = useState('')
  const [isLoading, setIsLoading] = useState(false)

  async function submitPrompt(event: FormEvent<HTMLFormElement>) {
    event.preventDefault()
    const trimmedPrompt = prompt.trim()
    if (!trimmedPrompt || isLoading) return

    setResearch(null)
    setError('')
    setIsLoading(true)
    try {
      setResearch(await getResearch(trimmedPrompt))
    } catch (requestError) {
      setError(requestError instanceof Error ? requestError.message : 'Research could not be completed.')
    } finally {
      setIsLoading(false)
    }
  }

  return (
    <div className="research-page">
      <section className="research-composer glass-panel">
        <div className="research-composer-copy">
          <span className="research-sparkle">
            <Sparkles size={17} />
          </span>
          <div>
            <span className="research-overline">YOUR RESEARCH BRIEF</span>
            <h2>What would you like to understand?</h2>
            <p>
              Get a current, source-linked brief across news, market signals,
              analyst trends, and upcoming earnings dates.
            </p>
          </div>
        </div>

        <form className="research-prompt-form" onSubmit={submitPrompt}>
          <label className="research-prompt-label" htmlFor="research-prompt">
            Research question
          </label>
          <div className="research-prompt-input-wrap">
            <Search size={17} aria-hidden="true" />
            <input
              id="research-prompt"
              placeholder="Try a company, sector, or market question..."
              value={prompt}
              onChange={(event) => setPrompt(event.target.value)}
            />
            <button type="submit" disabled={!prompt.trim() || isLoading}>
              {isLoading ? 'Researching…' : 'Run research'}
              <ArrowUpRight size={15} />
            </button>
          </div>
          <div className="research-suggestions" aria-label="Example prompts">
            <span>Try</span>
            {promptSuggestions.map((suggestion) => (
              <button
                type="button"
                key={suggestion}
                onClick={() => setPrompt(suggestion)}
              >
                {suggestion}
              </button>
            ))}
          </div>
        </form>

        {isLoading && (
          <div className="research-preview-notice" role="status">
            <Sparkles size={15} />
            <span>Researching current provider data. This can take a few seconds.</span>
          </div>
        )}
        {error && <div className="research-error" role="alert">{error}</div>}
      </section>

      {research ? <LiveResearch brief={research} /> : <>
      <div className="research-section-heading">
        <div>
          <span className="research-overline">A GLIMPSE OF THE WORKSPACE</span>
          <h2>One question, four research lenses</h2>
        </div>
        <span className="sample-content-badge">
          <span />
          Illustrative content · Not live
        </span>
      </div>

      <section className="research-grid" aria-label="Example research categories">
        <article className="research-card glass-panel news-card">
          <div className="research-card-heading">
            <span className="research-card-icon news-icon">
              <Newspaper size={17} />
            </span>
            <span className="research-card-tag">NEWS</span>
            <span className="research-card-more" aria-hidden="true">
              <ArrowUpRight size={15} />
            </span>
          </div>
          <h3>Company updates, with context</h3>
          <p className="research-card-description">
            A concise summary linked back to its original source.
          </p>
          <div className="research-example-item">
            <div className="research-example-topline">
              <strong>Northstar Systems</strong>
              <span>Example</span>
            </div>
            <p>
              Sample product update summary. This placeholder shows how a
              source-linked news item could appear.
            </p>
            <div className="research-source-line">
              <span>Sample company newsroom</span>
              <span>
                <Clock3 size={12} /> Example timestamp
              </span>
            </div>
          </div>
        </article>

        <article className="research-card glass-panel signal-card">
          <div className="research-card-heading">
            <span className="research-card-icon signal-icon">
              <Radio size={17} />
            </span>
            <span className="research-card-tag">MARKET SIGNALS</span>
            <span className="research-card-more" aria-hidden="true">
              <ArrowUpRight size={15} />
            </span>
          </div>
          <h3>Activity worth a closer look</h3>
          <p className="research-card-description">
            Surface notable movement without turning it into a recommendation.
          </p>
          <div className="research-signal-example">
            <div className="research-signal-mark">
              <Radio size={16} />
            </div>
            <div>
              <strong>Trading activity</strong>
              <p>Illustrative volume context for a sample company.</p>
            </div>
            <span className="signal-neutral">Context</span>
          </div>
          <div className="research-source-line">
            <span>Sample market data feed</span>
            <span>
              <Clock3 size={12} /> Example timestamp
            </span>
          </div>
        </article>

        <article className="research-card glass-panel analyst-card">
          <div className="research-card-heading">
            <span className="research-card-icon analyst-icon">
              <Star size={17} />
            </span>
            <span className="research-card-tag">ANALYST COVERAGE</span>
            <span className="research-card-more" aria-hidden="true">
              <ArrowUpRight size={15} />
            </span>
          </div>
          <h3>Coverage changes, not just ratings</h3>
          <p className="research-card-description">
            Track published opinions and estimate updates with attribution.
          </p>
          <div className="research-coverage-example">
            <div>
              <span>Sample company</span>
              <strong>Coverage overview</strong>
            </div>
            <div className="coverage-count">
              <strong>3</strong>
              <span>sample notes</span>
            </div>
          </div>
          <div className="research-source-line">
            <span>Sample analyst publications</span>
            <span>
              <Clock3 size={12} /> Example timestamp
            </span>
          </div>
        </article>

        <article className="research-card glass-panel catalyst-card">
          <div className="research-card-heading">
            <span className="research-card-icon catalyst-icon">
              <CalendarDays size={17} />
            </span>
            <span className="research-card-tag">UPCOMING CATALYSTS</span>
            <span className="research-card-more" aria-hidden="true">
              <ArrowUpRight size={15} />
            </span>
          </div>
          <h3>Keep important dates in view</h3>
          <p className="research-card-description">
            A simple calendar of company and industry events.
          </p>
          <div className="research-event-example">
            <span className="event-date">
              <strong>—</strong>
              <small>SAMPLE</small>
            </span>
            <span>
              <strong>Quarterly earnings</strong>
              <small>Example event · Date not set</small>
            </span>
            <span className="event-type">Company</span>
          </div>
          <div className="research-source-line">
            <span>Sample company calendar</span>
            <span>
              <Clock3 size={12} /> Example timestamp
            </span>
          </div>
        </article>
      </section>

      <div className="research-footnote">
        <span>
          <MessageSquareText size={14} />
          Each brief is designed to show sources and freshness alongside context.
        </span>
        <span>
          <span className="research-footnote-dot" />
          Sample UI only — no live market data or recommendations
        </span>
      </div>
      </>}
    </div>
  )
}

export default MarketResearch
