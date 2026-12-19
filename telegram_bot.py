import io
import json
from typing import Optional
import requests
import config
import database as db
import risk_manager as rm

SESSION = requests.Session()
_LAST_UPDATE_ID = 0


def send_alert(text: str) -> bool:
    if not config.TELEGRAM_BOT_TOKEN or not config.TELEGRAM_CHAT_ID:
        return False
    try:
        r = SESSION.post(
            f"https://api.telegram.org/bot{config.TELEGRAM_BOT_TOKEN}/sendMessage",
            json={"chat_id": config.TELEGRAM_CHAT_ID, "text": text, "parse_mode": "Markdown"},
            timeout=10,
        )
        return r.status_code == 200
    except Exception:
        return False


def send_csv_document(filename: str, csv_text: str, caption: str = "") -> bool:
    if not config.TELEGRAM_BOT_TOKEN or not config.TELEGRAM_CHAT_ID:
        return False
    try:
        files = {"document": (filename, io.BytesIO(csv_text.encode("utf-8")), "text/csv")}
        r = SESSION.post(
            f"https://api.telegram.org/bot{config.TELEGRAM_BOT_TOKEN}/sendDocument",
            data={"chat_id": config.TELEGRAM_CHAT_ID, "caption": caption},
            files=files,
            timeout=15,
        )
        return r.status_code == 200
    except Exception:
        return False


def send_sunday_weekly_report() -> None:
    c_st = rm.get_crypto_risk_state()
    gate = rm.get_paper_readiness_gate()
    tel = json.loads(db.get_kv("last_telemetry_json", "{}"))
    lb_y = float(db.get_kv("nse_liquidbees_yield_inr", "0.0"))
    msg = (
        "📊 *SR QUANTX APEX V6 — SUNDAY WEEKLY REPORT*\n"
        f"Mode: `{db.get_kv('trading_mode', 'PAPER')}`\n"
        f"Crypto Equity: `${c_st['equity_usd']:.2f}` (Week: `{c_st['week_ret_pct']:+.2f}%` | DD: `{c_st['dd_pct']:.2f}%`)\n"
        f"NSE Equity: `₹{tel.get('nse_equity_inr', config.NSE_PAPER_CAPITAL_INR):,.2f}` | LIQUIDBEES Yield: `₹{lb_y:,.2f}`\n"
        f"30-Trade Gate: `{gate['paper_trades']}/{gate['target_trades']}` | PF: `{gate['profit_factor']}`"
    )
    send_alert(msg)
    send_csv_document("sr_quantx_apex_tax_ledger.csv", db.export_tax_csv(), "Weekly Auto-Backup: Tax & Trade Ledger CSV")


def poll_commands(on_approve_cb=None, on_kill_cb=None) -> None:
    '''Lightweight command poller: /status, /approve <id>, /skip <id>, /kill, /tax_csv.'''
    global _LAST_UPDATE_ID
    if not config.TELEGRAM_BOT_TOKEN or not config.TELEGRAM_CHAT_ID:
        return
    try:
        r = SESSION.get(
            f"https://api.telegram.org/bot{config.TELEGRAM_BOT_TOKEN}/getUpdates",
            params={"offset": _LAST_UPDATE_ID + 1, "timeout": 1},
            timeout=6,
        )
        if r.status_code != 200:
            return
        for upd in r.json().get("result", []):
            _LAST_UPDATE_ID = max(_LAST_UPDATE_ID, upd["update_id"])
            msg = upd.get("message", {})
            if str(msg.get("chat", {}).get("id", "")) != str(config.TELEGRAM_CHAT_ID):
                continue
            txt = (msg.get("text") or "").strip()
            if txt.startswith("/status"):
                c = rm.get_crypto_risk_state()
                tel = json.loads(db.get_kv("last_telemetry_json", "{}"))
                send_alert(
                    f"🟢 *APEX V6 STATUS*\n"
                    f"Mode: `{db.get_kv('trading_mode')}` | Kill: `{db.get_kv('kill_switch')}`\n"
                    f"Crypto: `${c['equity_usd']}` (DD `{c['dd_pct']}%`) | Regime: `{tel.get('crypto_regime', '-')}`\n"
                    f"NSE: `₹{tel.get('nse_equity_inr', config.NSE_PAPER_CAPITAL_INR)}` | Nifty: `{tel.get('nifty_regime', '-')}`"
                )
            elif txt.startswith("/tax_csv"):
                send_csv_document("sr_quantx_apex_tax_ledger.csv", db.export_tax_csv(), "On-Demand Tax Ledger CSV")
            elif txt.startswith("/kill"):
                if on_kill_cb:
                    on_kill_cb()
            elif txt.startswith("/approve"):
                parts = txt.split()
                if len(parts) >= 2 and on_approve_cb:
                    on_approve_cb(parts[1], True)
            elif txt.startswith("/skip"):
                parts = txt.split()
                if len(parts) >= 2 and on_approve_cb:
                    on_approve_cb(parts[1], False)
    except Exception:
        pass
