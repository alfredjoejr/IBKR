# Glassfolio

A paper-only IBKR portfolio dashboard and fixed-scope trading bot with a React frontend, Python API, and Gemini function calling. The AI assistant remains read-only and has no order-placement tools.

## Run locally

1. Install frontend dependencies with `npm install`.
2. Create and activate a Python 3.12 virtual environment (`py -3.12 -m venv .venv` on Windows).
3. Copy `.env.example` to `.env` and configure the backend if needed.
4. Install backend requirements with `python -m pip install -r backend/requirements.txt`, then run `python -m uvicorn backend.app.main:app --reload`.
5. Start the frontend in another terminal with `npm run dev`.

Open the Vite URL printed in the terminal. The Vite server proxies `/api` requests to `http://127.0.0.1:8000`.

On Windows, run `.\start.ps1` to launch the API and frontend in separate PowerShell windows after creating `.venv` and installing the backend requirements.

GitHub Actions runs frontend lint/build checks, backend tests, and a Gitleaks scan of repository files on pushes to `main` and `glassfolio`, and on pull requests targeting `main`.

## Modes

- **Authentication & Supabase**: All API endpoints (except `GET /api/health`) require a verified Supabase Auth session and reject unauthenticated or non-allowlisted callers (`401`/`403`).
  1. Create a Supabase project and run [supabase/schema.sql](supabase/schema.sql) in the Supabase SQL Editor to create the RLS-protected `user_watchlists` and `user_bot_states` tables.
  2. Set `SUPABASE_URL`, `SUPABASE_ANON_KEY`, `ALLOWED_EMAILS` (comma-separated owner email allowlist), `VITE_SUPABASE_URL`, and `VITE_SUPABASE_ANON_KEY` in `.env`.
  3. Create your account user in Supabase Authentication → Users (with Email/Password) and disable public signups in Supabase Auth settings for single-owner use.
- `IBKR_MODE=paper` connects to a locally running TWS or IB Gateway paper account (required for the Holdings view). Enable socket clients in TWS/Gateway and use its paper-trading API port. The portfolio dashboard only requests account, position, and historical market data.
- **Paper bot** is a separately authenticated control surface that only places buy orders for MSFT, only through paper ports `7497` (TWS) or `4002` (Gateway), and only after IBKR reports a `DU` paper account. Its default per-order budget is USD 25 and the API caps it at USD 100. Polling, quote-cache TTL, and trend window are also bounded server-side. It waits for the configured number of unique, fresh Finnhub source timestamps, then signals a buy only when the recent half-window average exceeds the earlier half-window average; each start submits at most one order. The bot pauses when quotes are stale/unavailable or any MSFT position already exists. It never sells, adopts, or liquidates positions; existing MSFT shares block new bot orders. Orders are limit orders capped to the quote and configured budget. Startup reconciles only this bot's `GF-BOT-`-tagged orders for its dedicated `IBKR_BOT_CLIENT_ID`. A stop that cannot confirm cancellation is reported as unknown rather than successful.
- Bot status/activity is persisted in the user's RLS-protected `user_bot_states` row; access tokens and API keys are not stored there. The Paper bot page receives live status over an authenticated SSE stream with client reconnect/backoff. Configure `IBKR_BOT_CLIENT_ID` to a client ID dedicated to the bot and distinct from other TWS/Gateway clients.
- The Overview watchlist (`GET /api/watchlist` and `GET /api/symbols/search`) uses Finnhub (`FINNHUB_API_KEY`) for US prices, symbol search, and analyst ratings, and `yfinance` for non-US/London prices (such as `HSBA.L`) and analyst price-target forecasts.
- Set `GOOGLE_API_KEY` to enable Gemini. Gemini receives only the read-only account tools defined by the backend. No order tool is available.
- The assistant uses a LangGraph router: Flash-Lite classifies the request, then the graph selects Flash-Lite, Hydrogen, Neon, or Carbon for the response. Model IDs can be changed with `GEMINI_MODEL_*` settings in `.env`; Carbon and Neon require paid API access. Each answer reports the model used.
- On-demand market research is available at `POST /api/research`. Set `FINNHUB_API_KEY` (from [Finnhub](https://finnhub.io/)) alongside `GOOGLE_API_KEY` in the backend `.env` file. The endpoint coordinates Finnhub company news, daily quote/history signals, analyst recommendation trends, and the next 90 days of earnings dates, then asks Gemini for a neutral, evidence-grounded summary. Supply `{"question":"...","symbols":["AAPL"]}` to specify tickers; without `symbols`, Gemini resolves unambiguous public-company tickers from the question. At most five symbols are accepted. Responses include source links, observation/publication timestamps, retrieval times, and per-source freshness/status. Provider failures are reported per research section; no live data is simulated. Finnhub plan access and rate limits apply.

Never put API keys in frontend code. Keep `.env` local and use paper trading when testing an IBKR connection. The research endpoint and AI assistant are read-only and do not provide order tools. The paper bot is the only order-capable feature and its MSFT-only paper safeguards cannot be changed from the browser.
