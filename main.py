import json
import os
import threading
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from fastapi import FastAPI, HTTPException
from fastapi.responses import FileResponse, HTMLResponse, PlainTextResponse
from pydantic import BaseModel
from apscheduler.schedulers.background import BackgroundScheduler

import config
import database as db
import risk_manager as rm
import crypto_engine
import nse_engine
import brokers
import telegram_bot as tg

IST = timezone(timedelta(hours=5, minutes=30))
scheduler = BackgroundScheduler(timezone="UTC")


def handle_approval(approval_id: str, approve: bool) -> dict:
    item = db.update_approval_status(approval_id, "APPROVED" if approve else "SKIPPED")
    if not item:
        return {"ok": False, "error": "Approval ID not found"}
    if approve and item["engine"] == "NSE":
        nse_engine.execute_nse_plan(item["payload"])
        tg.send_alert(f"✅ Approved & Executed `{approval_id}`")
    else:
        tg.send_alert(f"⏭️ Skipped `{approval_id}`")
    return {"ok": True, "status": "APPROVED" if approve else "SKIPPED"}


def activate_kill_switch() -> dict:
    db.set_kv("kill_switch", "true")
    if db.get_kv("trading_mode", "PAPER") == "LIVE":
        brokers.delta_broker.close_all_live()
    tg.send_alert("🚨 *EMERGENCY KILL SWITCH ACTIVATED* — All new signals halted.")
    return {"ok": True, "kill_switch": True}


def reset_daily_crypto_baseline() -> None:
    eq = db.get_kv("crypto_equity_usd", str(config.CRYPTO_PAPER_CAPITAL_USD))
    db.set_kv("crypto_day_start_usd", eq)
    if datetime.now(timezone.utc).weekday() == 0:
        db.set_kv("crypto_week_start_usd", eq)


def _startup_bootstrap() -> None:
    """Runs once in background on boot so dashboard immediately shows live prices, regime, & telemetry."""
    try:
        brokers.run_reconciliation_watchdog()
        crypto_engine.run_crypto_cycle()
        nse_engine.run_nse_daily_cycle(force_rebalance=False)
    except Exception:
        pass


@asynccontextmanager
async def lifespan(app: FastAPI):
    db.init_db()
    scheduler.add_job(crypto_engine.run_crypto_cycle, "cron", minute="0,15,30,45", second="15", id="crypto_15m")
    scheduler.add_job(nse_engine.run_nse_daily_cycle, "cron", day_of_week="mon-fri", hour=9, minute=45, id="nse_daily")
    scheduler.add_job(brokers.run_reconciliation_watchdog, "interval", minutes=5, id="watchdog_5m")
    scheduler.add_job(tg.poll_commands, "interval", seconds=10, kwargs={"on_approve_cb": handle_approval, "on_kill_cb": activate_kill_switch}, id="tg_poll")
    scheduler.add_job(reset_daily_crypto_baseline, "cron", hour=0, minute=0, id="daily_reset")
    scheduler.add_job(tg.send_sunday_weekly_report, "cron", day_of_week="sun", hour=15, minute=30, id="sunday_report")
    scheduler.start()
    threading.Thread(target=_startup_bootstrap, daemon=True).start()
    yield
    scheduler.shutdown(wait=False)


app = FastAPI(title="SR QUANTX APEX V6 Hybrid", lifespan=lifespan)
STATIC_DIR = os.path.join(os.path.dirname(__file__), "static")


class PinRequest(BaseModel):
    pin: str


class ModeRequest(BaseModel):
    pin: str
    mode: str


class ApprovalRequest(BaseModel):
    pin: str
    approval_id: str
    approve: bool


def _verify_pin(pin: str) -> None:
    if str(pin).strip() != str(config.DASHBOARD_PIN).strip():
        raise HTTPException(status_code=403, detail="Invalid PIN")


@app.get("/", response_class=HTMLResponse)
def serve_dashboard():
    with open(os.path.join(STATIC_DIR, "dashboard.html"), "r", encoding="utf-8") as f:
        return HTMLResponse(f.read())


@app.get("/manifest.json")
def serve_manifest():
    return FileResponse(os.path.join(STATIC_DIR, "manifest.json"), media_type="application/manifest+json")


@app.get("/health")
def health():
    return {"status": "ok", "version": "V6-HYBRID", "mode": db.get_kv("trading_mode", "PAPER")}


@app.post("/api/verify_pin")
def api_verify_pin(req: PinRequest):
    _verify_pin(req.pin)
    return {"ok": True}


@app.get("/api/state")
def api_state():
    return {
        "mode": db.get_kv("trading_mode", "PAPER"),
        "nse_semi_auto": db.get_kv("nse_semi_auto", "false").lower() == "true",
        "kill_switch": rm.is_kill_switch_active(),
        "crypto_risk": rm.get_crypto_risk_state(),
        "live_gate": rm.get_paper_readiness_gate(),
        "telemetry": json.loads(db.get_kv("last_telemetry_json", "{}")),
        "api_health": json.loads(db.get_kv("api_health_json", "{}")),
        "nse_cash_inr": float(db.get_kv("nse_cash_inr", str(config.NSE_PAPER_CAPITAL_INR))),
        "nse_liquidbees_yield_inr": float(db.get_kv("nse_liquidbees_yield_inr", "0.0")),
        "open_positions": db.get_open_positions(),
        "recent_signals": db.get_recent_signals(25),
        "recent_trades": db.get_trades(limit=25),
        "pending_approvals": db.get_pending_approvals(),
    }


@app.post("/api/kill")
def api_kill(req: PinRequest):
    _verify_pin(req.pin)
    if rm.is_kill_switch_active():
        db.set_kv("kill_switch", "false")
        tg.send_alert("🟢 *KILL SWITCH RESET* — Trading resumed.")
        return {"ok": True, "kill_switch": False}
    return activate_kill_switch()


@app.post("/api/mode")
def api_mode(req: ModeRequest):
    _verify_pin(req.pin)
    target = req.mode.upper()
    if target not in ("PAPER", "LIVE"):
        raise HTTPException(status_code=400, detail="Mode must be PAPER or LIVE")
    if target == "LIVE":
        gate = rm.get_paper_readiness_gate()
        if not gate["live_unlocked"]:
            raise HTTPException(status_code=400, detail=f"30-Trade Paper Gate locked ({gate['paper_trades']}/30 trades, PF {gate['profit_factor']})")
    db.set_kv("trading_mode", target)
    tg.send_alert(f"🔄 Trading Mode switched to *{target}*")
    return {"ok": True, "mode": target}


@app.post("/api/approve")
def api_approve(req: ApprovalRequest):
    _verify_pin(req.pin)
    return handle_approval(req.approval_id, req.approve)


@app.post("/api/scan/crypto")
def api_manual_crypto_scan():
    return crypto_engine.run_crypto_cycle()


@app.post("/api/scan/nse")
def api_manual_nse_scan():
    return nse_engine.run_nse_daily_cycle(force_rebalance=False)


@app.get("/api/tax_csv", response_class=PlainTextResponse)
def api_tax_csv():
    return PlainTextResponse(
        db.export_tax_csv(),
        headers={"Content-Disposition": "attachment; filename=sr_quantx_apex_tax_ledger.csv"},
    )
