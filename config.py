import os
from dotenv import load_dotenv

load_dotenv()

TRADING_MODE = os.getenv("TRADING_MODE", "PAPER").upper()  # PAPER | LIVE
FORCE_LIVE = os.getenv("FORCE_LIVE", "false").lower() == "true"
NSE_SEMI_AUTO = os.getenv("NSE_SEMI_AUTO", "false").lower() == "true"

CRYPTO_PAPER_CAPITAL_USD = float(os.getenv("CRYPTO_PAPER_CAPITAL_USD", "58.0"))
NSE_PAPER_CAPITAL_INR = float(os.getenv("NSE_PAPER_CAPITAL_INR", "10000.0"))
DASHBOARD_PIN = os.getenv("DASHBOARD_PIN", "1234")

DELTA_API_KEY = os.getenv("DELTA_API_KEY", "")
DELTA_API_SECRET = os.getenv("DELTA_API_SECRET", "")
DELTA_BASE_URL = os.getenv("DELTA_BASE_URL", "https://api.india.delta.exchange").rstrip("/")

DHAN_CLIENT_ID = os.getenv("DHAN_CLIENT_ID", "")
DHAN_ACCESS_TOKEN = os.getenv("DHAN_ACCESS_TOKEN", "")
DHAN_BASE_URL = os.getenv("DHAN_BASE_URL", "https://api.dhan.co/v2").rstrip("/")

TELEGRAM_BOT_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN", "")
TELEGRAM_CHAT_ID = os.getenv("TELEGRAM_CHAT_ID", "")
DB_PATH = os.getenv("DB_PATH", "sr_quantx_apex.db")

USER_AGENT = "SR-QuantX-Apex-V6/1.0 (+https://github.com)"

# Crypto V5 Core + V6 Non-Blocking Safety Shields
CRYPTO_PAIRS = [
    {"binance": "BTCUSDT", "delta": "BTCUSD", "product_id": 27},
    {"binance": "ETHUSDT", "delta": "ETHUSD", "product_id": 3136},
    {"binance": "SOLUSDT", "delta": "SOLUSD", "product_id": 14823},
    {"binance": "BNBUSDT", "delta": "BNBUSD", "product_id": 139},
    {"binance": "PAXGUSDT", "delta": "PAXGUSD", "product_id": 17854},
]

CRYPTO_PARAMS = {
    "min_delta_ratio": 0.12,
    "aplus_delta_ratio": 0.22,
    "min_rvol": 1.1,
    "aplus_rvol": 1.6,
    "min_adx": 20.0,
    "aplus_adx": 26.0,
    "max_bar_range_pct": 2.2,
    "max_squeeze_z": 3.5,
    "max_basis_diff_pct": 0.25,     # V6 Safety Shield: Binance vs Delta India sync guard
    "max_funding_z": 3.0,           # V6 Safety Shield: Extreme crowded funding guard
    "sl_atr_mult": 1.6,
    "tp_atr_mult": 3.6,             # 2.25:1 R:R
    "risk_a_pct": 0.010,
    "risk_aplus_pct": 0.015,
    "max_leverage": 3.0,
    "daily_halt_pct": -2.5,
    "daily_profit_lock_pct": 2.5,
    "weekly_halt_pct": -5.0,        # V6 Safety Shield
}

# NSE DhanHQ 25-Stock Liquid Affordable Universe + Sector Map
NSE_SECTORS = {
    "RELIANCE.NS": "Energy", "ONGC.NS": "Energy",
    "NTPC.NS": "Power", "POWERGRID.NS": "Power", "TATAPOWER.NS": "Power",
    "HDFCBANK.NS": "Banking", "ICICIBANK.NS": "Banking", "SBIN.NS": "Banking",
    "AXISBANK.NS": "Banking", "BANKBARODA.NS": "Banking",
    "PFC.NS": "NBFC", "RECLTD.NS": "NBFC",
    "INFY.NS": "IT", "BHARTIARTL.NS": "Telecom",
    "M&M.NS": "Auto", "SUNPHARMA.NS": "Pharma", "ITC.NS": "FMCG",
    "BEL.NS": "Defense", "BHEL.NS": "Infra", "ADANIPORTS.NS": "Infra", "DLF.NS": "Realty",
    "TATASTEEL.NS": "Metals", "HINDALCO.NS": "Metals", "COALINDIA.NS": "Metals", "VEDL.NS": "Metals",
}

# DhanHQ Security IDs (Populate/verify from official DhanHQ Scrip Master CSV before LIVE)
DHAN_SECURITY_IDS = {
    "RELIANCE": "2885", "HDFCBANK": "1333", "ICICIBANK": "4963", "SBIN": "3045",
    "AXISBANK": "5900", "INFY": "1594", "BHARTIARTL": "10604", "M&M": "2031",
    "SUNPHARMA": "3351", "BEL": "383", "TATASTEEL": "3499", "HINDALCO": "1363",
    "ADANIPORTS": "15083", "DLF": "14732", "NTPC": "11630", "POWERGRID": "14977",
    "COALINDIA": "20374", "ONGC": "2475", "ITC": "1660", "TATAPOWER": "3426",
    "PFC": "14299", "RECLTD": "15355", "BHEL": "438", "BANKBARODA": "4668",
    "VEDL": "3063", "LIQUIDBEES": "10576",
}

NSE_PARAMS = {
    "min_ret_63": 0.03,
    "min_cmf20": 0.03,
    "min_up_dn_vol": 1.10,
    "max_atr_pct": 5.5,
    "forever_sl_pct": -15.0,        # Broker-side DhanHQ Forever Order catastrophe net
    "eod_stop_pct": -10.0,          # Daily close hard stop
    "liquidbees_annual_yield": 0.062,
}

# 30-Trade Paper Readiness Gate
LIVE_GATE = {
    "min_paper_trades": 30,
    "min_profit_factor": 1.20,
    "max_drawdown_pct": 12.0,
}
