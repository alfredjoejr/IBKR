import { useState } from 'react'
import type { FormEvent } from 'react'
import {
  ArrowUpRight,
  CalendarDays,
  Check,
  Clock3,
  MessageSquareText,
  Newspaper,
  Radio,
  Search,
  Sparkles,
  Star,
} from 'lucide-react'
import './MarketResearch.css'

const promptSuggestions = [
  'Summarize the latest news for a company',
  'What catalysts are coming up this month?',
  'Compare recent analyst coverage',
]

function MarketResearch() {
  const [prompt, setPrompt] = useState('')
  const [submittedPrompt, setSubmittedPrompt] = useState('')

  function submitPrompt(event: FormEvent<HTMLFormElement>) {
    event.preventDefault()
    const trimmedPrompt = prompt.trim()
    if (!trimmedPrompt) return

    setSubmittedPrompt(trimmedPrompt)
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
              Ask a focused question. A connected version can bring together
              news, market signals, analyst coverage, and upcoming catalysts.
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
            <button type="submit" disabled={!prompt.trim()}>
              Preview request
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

        {submittedPrompt && (
          <div className="research-preview-notice" role="status">
            <Check size={15} />
            <span>
              <strong>Request captured:</strong> “{submittedPrompt}” — live
              research is not connected in this preview.
            </span>
          </div>
        )}
      </section>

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
    </div>
  )
}

export default MarketResearch
