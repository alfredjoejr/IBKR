# Glassfolio

A read-only IBKR portfolio dashboard with a React frontend, Python API, and Gemini function calling. The app starts in demo mode and does not include order-placement tools.

## Run locally

1. Install frontend dependencies with `npm install`.
2. Copy `.env.example` to `.env` and configure the backend if needed.
3. Start the API: create and activate a virtual environment, run `python -m pip install -r backend/requirements.txt`, then run `python -m uvicorn backend.app.main:app --reload`.
4. Start the frontend in another terminal with `npm run dev`.

Open the Vite URL printed in the terminal. The Vite server proxies `/api` requests to `http://127.0.0.1:8000`.

## Modes

- `IBKR_MODE=demo` (default) uses clearly labeled sample account data and requires no broker connection.
- `IBKR_MODE=paper` connects to a locally running TWS or IB Gateway paper account. Enable socket clients in TWS/Gateway and use its paper-trading API port. The backend only requests account, position, and historical market data.
- Set `GOOGLE_API_KEY` to enable Gemini. Gemini receives only the read-only account tools defined by the backend. No order tool is available.

Never put API keys in frontend code. Keep `.env` local and use paper trading when testing an IBKR connection.
