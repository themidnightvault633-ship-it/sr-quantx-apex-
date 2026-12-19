# SR QUANTX APEX V6 HYBRID

Unified Dual-Engine Algorithmic Trading Platform combining **Delta Exchange India (Crypto 24/7)** and **DhanHQ (NSE Equity CNC Delivery)** in a single lightweight FastAPI server with a Mobile-First Dark Terminal and Telegram Bot.

> **Important:** Separate repository from `btc-live-terminal`. Starts in **PAPER Mode** by default with a **30-Trade Live Readiness Gate**. Historical backtests are benchmarks, not guaranteed future profits.

## Architecture
- **Crypto Engine (`crypto_engine.py`):** V5 Winning Signal Core (`15m VWAP/EMA20 Pullback + Real Binance Taker CVD Reclaim + 1H/4H MTF Lock + 1.6 ATR SL / 3.6 ATR TP`) + V6 Non-Blocking Safety Shields (`Binance-vs-Delta Basis <= 0.25%`, `Extreme Funding |z| <= 3.0`, `Daily -2.5%` / `Weekly -5%` Halt).
- **NSE Engine (`nse_engine.py`):** DhanHQ CNC Institutional Rotation (25 liquid NSE stocks, Nifty `EMA100` Cash Shield, `EMA50/200`, `CMF20 >= 0.03`, `Up/Dn Vol >= 1.10`, `-15%` Broker-Side Forever SL + `-10%` EOD Stop + Verified T+1 `LIQUIDBEES` Auto-Sweep + Auto Capital-Scaling).
- **Control & Safety:** Single-port FastAPI + Mobile PWA Dark UI (`/`), 4-digit PIN lock on `KILL` / `LIVE` / `Approve`, 5-minute Reconciliation Watchdog, Macro Event Auto-Pause (`events.json`), and Sunday Weekly Telegram Report + `tax_ledger.csv` backup.

## Quick GitHub Upload (Mobile Friendly)
1. Unzip `sr-quantx-apex-v6-hybrid.zip`.
2. Create a new **Private** GitHub repository named `sr-quantx-apex-v6-hybrid`.
3. Tap **Add file → Upload files** and upload all extracted files (including the `static/` folder).
4. **Never upload `.env`** — add your keys only inside Render / VPS Environment Variables.

## Deployment
- **Phase 1 — Paper Mode (Render Free Tier, ₹0/mo):**
  1. Connect your GitHub repo on [Render](https://render.com) → **New Blueprint / Web Service**.
  2. Set `TRADING_MODE=PAPER`, `DASHBOARD_PIN=1234`, `TELEGRAM_BOT_TOKEN`, and `TELEGRAM_CHAT_ID`.
  3. Open your Render URL on mobile → Chrome menu → **Add to Home Screen** (PWA native app feel).
- **Phase 2 — Live Mode (Mumbai VPS with Static IP):**
  - Under SEBI 2026 rules, DhanHQ requires a whitelisted **Static IP** for live order placement (and persistent disk for SQLite). Deploy on an India VPS, whitelist your VPS IP in DhanHQ & Delta Exchange India, verify `DHAN_SECURITY_IDS` in `config.py`, and switch to `TRADING_MODE=LIVE` after passing the 30-trade Paper Gate.
