import csv
import io
import json
import sqlite3
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional
import config


def get_conn() -> sqlite3.Connection:
    conn = sqlite3.connect(config.DB_PATH, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    return conn


def init_db() -> None:
    conn = get_conn()
    cur = conn.cursor()
    cur.executescript('''
        CREATE TABLE IF NOT EXISTS kv_state (
            key TEXT PRIMARY KEY,
            value TEXT NOT NULL,
            updated_at TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS positions (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            engine TEXT NOT NULL,
            symbol TEXT NOT NULL,
            side TEXT NOT NULL,
            qty REAL NOT NULL,
            entry_price REAL NOT NULL,
            sl_price REAL NOT NULL,
            tp_price REAL,
            grade TEXT,
            client_order_id TEXT UNIQUE,
            broker_order_id TEXT,
            forever_sl_id TEXT,
            mode TEXT NOT NULL,
            opened_at TEXT NOT NULL,
            status TEXT NOT NULL DEFAULT 'OPEN'
        );
        CREATE TABLE IF NOT EXISTS trades (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            engine TEXT NOT NULL,
            symbol TEXT NOT NULL,
            side TEXT NOT NULL,
            qty REAL NOT NULL,
            entry_price REAL NOT NULL,
            exit_price REAL NOT NULL,
            gross_pnl REAL NOT NULL,
            fees_tax_slip REAL NOT NULL,
            net_pnl REAL NOT NULL,
            currency TEXT NOT NULL,
            reason TEXT NOT NULL,
            mode TEXT NOT NULL,
            slippage_bps REAL DEFAULT 0.0,
            opened_at TEXT NOT NULL,
            closed_at TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS signal_log (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            ts TEXT NOT NULL,
            engine TEXT NOT NULL,
            symbol TEXT NOT NULL,
            action TEXT NOT NULL,
            grade TEXT,
            score REAL,
            reason TEXT NOT NULL,
            meta_json TEXT
        );
        CREATE TABLE IF NOT EXISTS pending_approvals (
            id TEXT PRIMARY KEY,
            engine TEXT NOT NULL,
            payload_json TEXT NOT NULL,
            status TEXT NOT NULL DEFAULT 'PENDING',
            created_at TEXT NOT NULL
        );
    ''')
    conn.commit()

    defaults = {
        "trading_mode": config.TRADING_MODE,
        "nse_semi_auto": "true" if config.NSE_SEMI_AUTO else "false",
        "kill_switch": "false",
        "crypto_equity_usd": str(config.CRYPTO_PAPER_CAPITAL_USD),
        "crypto_peak_usd": str(config.CRYPTO_PAPER_CAPITAL_USD),
        "crypto_day_start_usd": str(config.CRYPTO_PAPER_CAPITAL_USD),
        "crypto_week_start_usd": str(config.CRYPTO_PAPER_CAPITAL_USD),
        "nse_cash_inr": str(config.NSE_PAPER_CAPITAL_INR),
        "nse_unsettled_inr": "0.0",
        "nse_liquidbees_inr": "0.0",
        "nse_liquidbees_yield_inr": "0.0",
        "nse_peak_inr": str(config.NSE_PAPER_CAPITAL_INR),
        "last_telemetry_json": json.dumps({}),
        "api_health_json": json.dumps({"delta": "INIT", "dhan": "INIT", "binance": "INIT"}),
    }
    now = datetime.now(timezone.utc).isoformat()
    for k, v in defaults.items():
        cur.execute("INSERT OR IGNORE INTO kv_state (key, value, updated_at) VALUES (?, ?, ?)", (k, v, now))
    conn.commit()
    conn.close()


def get_kv(key: str, default: str = "") -> str:
    conn = get_conn()
    row = conn.execute("SELECT value FROM kv_state WHERE key = ?", (key,)).fetchone()
    conn.close()
    return row["value"] if row else default


def set_kv(key: str, value: Any) -> None:
    conn = get_conn()
    now = datetime.now(timezone.utc).isoformat()
    conn.execute(
        "INSERT INTO kv_state (key, value, updated_at) VALUES (?, ?, ?) "
        "ON CONFLICT(key) DO UPDATE SET value=excluded.value, updated_at=excluded.updated_at",
        (key, str(value), now),
    )
    conn.commit()
    conn.close()


def log_signal(engine: str, symbol: str, action: str, grade: str, score: float, reason: str, meta: Optional[Dict] = None) -> None:
    conn = get_conn()
    conn.execute(
        "INSERT INTO signal_log (ts, engine, symbol, action, grade, score, reason, meta_json) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
        (datetime.now(timezone.utc).isoformat(), engine, symbol, action, grade, score, reason, json.dumps(meta or {})),
    )
    conn.commit()
    conn.close()


def get_open_positions(engine: Optional[str] = None) -> List[Dict]:
    conn = get_conn()
    if engine:
        rows = conn.execute("SELECT * FROM positions WHERE status='OPEN' AND engine=? ORDER BY id DESC", (engine,)).fetchall()
    else:
        rows = conn.execute("SELECT * FROM positions WHERE status='OPEN' ORDER BY id DESC").fetchall()
    conn.close()
    return [dict(r) for r in rows]


def add_position(pos: Dict) -> int:
    conn = get_conn()
    cur = conn.cursor()
    cur.execute(
        '''INSERT INTO positions
        (engine, symbol, side, qty, entry_price, sl_price, tp_price, grade, client_order_id, broker_order_id, forever_sl_id, mode, opened_at, status)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'OPEN')''',
        (
            pos["engine"], pos["symbol"], pos["side"], pos["qty"], pos["entry_price"],
            pos["sl_price"], pos.get("tp_price"), pos.get("grade", "A"),
            pos["client_order_id"], pos.get("broker_order_id", ""), pos.get("forever_sl_id", ""),
            pos["mode"], datetime.now(timezone.utc).isoformat(),
        ),
    )
    pid = cur.lastrowid
    conn.commit()
    conn.close()
    return pid


def close_position(pos_id: int, exit_price: float, gross_pnl: float, fees_tax_slip: float, net_pnl: float, currency: str, reason: str, slippage_bps: float = 0.0) -> None:
    conn = get_conn()
    row = conn.execute("SELECT * FROM positions WHERE id=?", (pos_id,)).fetchone()
    if not row:
        conn.close()
        return
    now = datetime.now(timezone.utc).isoformat()
    conn.execute("UPDATE positions SET status='CLOSED' WHERE id=?", (pos_id,))
    conn.execute(
        '''INSERT INTO trades
        (engine, symbol, side, qty, entry_price, exit_price, gross_pnl, fees_tax_slip, net_pnl, currency, reason, mode, slippage_bps, opened_at, closed_at)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)''',
        (
            row["engine"], row["symbol"], row["side"], row["qty"], row["entry_price"],
            exit_price, gross_pnl, fees_tax_slip, net_pnl, currency, reason,
            row["mode"], slippage_bps, row["opened_at"], now,
        ),
    )
    conn.commit()
    conn.close()


def get_recent_signals(limit: int = 20) -> List[Dict]:
    conn = get_conn()
    rows = conn.execute("SELECT * FROM signal_log ORDER BY id DESC LIMIT ?", (limit,)).fetchall()
    conn.close()
    return [dict(r) for r in rows]


def get_trades(engine: Optional[str] = None, mode: Optional[str] = None, limit: int = 200) -> List[Dict]:
    conn = get_conn()
    q = "SELECT * FROM trades WHERE 1=1"
    args: List[Any] = []
    if engine:
        q += " AND engine=?"
        args.append(engine)
    if mode:
        q += " AND mode=?"
        args.append(mode)
    q += " ORDER BY id DESC LIMIT ?"
    args.append(limit)
    rows = conn.execute(q, args).fetchall()
    conn.close()
    return [dict(r) for r in rows]


def save_pending_approval(approval_id: str, engine: str, payload: Dict) -> None:
    conn = get_conn()
    conn.execute(
        "INSERT OR REPLACE INTO pending_approvals (id, engine, payload_json, status, created_at) VALUES (?, ?, ?, 'PENDING', ?)",
        (approval_id, engine, json.dumps(payload), datetime.now(timezone.utc).isoformat()),
    )
    conn.commit()
    conn.close()


def get_pending_approvals() -> List[Dict]:
    conn = get_conn()
    rows = conn.execute("SELECT * FROM pending_approvals WHERE status='PENDING' ORDER BY created_at DESC").fetchall()
    conn.close()
    out = []
    for r in rows:
        d = dict(r)
        d["payload"] = json.loads(d["payload_json"])
        out.append(d)
    return out


def update_approval_status(approval_id: str, status: str) -> Optional[Dict]:
    conn = get_conn()
    row = conn.execute("SELECT * FROM pending_approvals WHERE id=?", (approval_id,)).fetchone()
    if not row:
        conn.close()
        return None
    conn.execute("UPDATE pending_approvals SET status=? WHERE id=?", (status, approval_id))
    conn.commit()
    conn.close()
    d = dict(row)
    d["payload"] = json.loads(d["payload_json"])
    return d


def export_tax_csv() -> str:
    trades = get_trades(limit=5000)
    buf = io.StringIO()
    writer = csv.writer(buf)
    writer.writerow([
        "id", "closed_at", "engine", "mode", "symbol", "side", "qty",
        "entry_price", "exit_price", "gross_pnl", "fees_tax_slip", "net_pnl", "currency", "reason", "slippage_bps"
    ])
    for t in trades:
        writer.writerow([
            t["id"], t["closed_at"], t["engine"], t["mode"], t["symbol"], t["side"],
            round(t["qty"], 6), round(t["entry_price"], 4), round(t["exit_price"], 4),
            round(t["gross_pnl"], 4), round(t["fees_tax_slip"], 4), round(t["net_pnl"], 4),
            t["currency"], t["reason"], round(t.get("slippage_bps", 0.0), 2)
        ])
    return buf.getvalue()
