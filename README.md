# Glassfolio

A read-only IBKR portfolio dashboard with a React frontend, Python API, and Gemini function calling. The app starts in demo mode and does not include order-placement tools.

## Run locally

1. Install frontend dependencies with `npm install`.
2. Create and activate a Python 3.12 virtual environment (`py -3.12 -m venv .venv` on Windows).
3. Copy `.env.example` to `.env` and configure the backend if needed.
4. Install backend requirements with `python -m pip install -r backend/requirements.txt`, then run `python -m uvicorn backend.app.main:app --reload`.
5. Start the frontend in another terminal with `npm run dev`.

Open the Vite URL printed in the terminal. The Vite server proxies `/api` requests to `http://127.0.0.1:8000`.

On Windows, run `.\start.ps1` to launch the API and frontend in separate PowerShell windows after creating `.venv` and installing the backend requirements.

GitHub Actions runs frontend lint/build checks and backend tests on pushes to `main` and `glassfolio`, and on pull requests targeting `main`.

## Modes

- `IBKR_MODE=demo` (default) uses clearly labeled sample account data and requires no broker connection.
- `IBKR_MODE=paper` connects to a locally running TWS or IB Gateway paper account. Enable socket clients in TWS/Gateway and use its paper-trading API port. The backend only requests account, position, and historical market data.
- Set `GOOGLE_API_KEY` to enable Gemini. Gemini receives only the read-only account tools defined by the backend. No order tool is available.
- The assistant uses a LangGraph router: Flash-Lite classifies the request, then the graph selects Flash-Lite, Hydrogen, Neon, or Carbon for the response. Model IDs can be changed with `GEMINI_MODEL_*` settings in `.env`; Carbon and Neon require paid API access. Each answer reports the model used.
- In demo mode, account and position values are simulated examples, not current market quotes; historical bars are unavailable. The assistant omits simulated position prices, labels demo account data, and gives concise period summaries instead of dumping bars. Live/current price requests use only a timestamped Finnhub quote no older than 15 minutes; missing, stale, or inaccessible quotes are reported as unavailable, never replaced with a historical bar or sample price. Finnhub does not disclose real-time/delayed status in every quote response, so the assistant reports it only when provided. News, ratings, and catalyst requests use the Finnhub research provider when configured and report unavailable data clearly otherwise.
- On-demand market research is available at `POST /api/research`. Set `FINNHUB_API_KEY` (from [Finnhub](https://finnhub.io/)) alongside `GOOGLE_API_KEY` in the backend `.env` file. The endpoint coordinates Finnhub company news, daily quote/history signals, analyst recommendation trends, and the next 90 days of earnings dates, then asks Gemini for a neutral, evidence-grounded summary. Supply `{"question":"...","symbols":["AAPL"]}` to specify tickers; without `symbols`, Gemini resolves unambiguous public-company tickers from the question. At most five symbols are accepted. Responses include source links, observation/publication timestamps, retrieval times, and per-source freshness/status. Provider failures are reported per research section; no live data is simulated. Finnhub plan access and rate limits apply.

Never put API keys in frontend code. Keep `.env` local and use paper trading when testing an IBKR connection. The research endpoint is read-only and does not provide buy/sell recommendations or order tools.
