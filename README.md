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

Never put API keys in frontend code. Keep `.env` local and use paper trading when testing an IBKR connection.
