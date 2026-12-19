import json
import os
from datetime import datetime, timedelta, timezone
from typing import Dict, Tuple
import config
import database as db


def is_kill_switch_active() -> bool:
    return db.get_kv("kill_switch", "false").lower() == "true"


def check_macro_event_pause(market: str) -> Tuple[bool, str]:
    '''Returns (is_paused, reason) if within +/- 30 min of high-impact macro event in events.json.'''
    path = os.path.join(os.path.dirname(__file__), "events.json")
    if not os.path.exists(path):
        return False, ""
    try:
        with open(path, "r", encoding="utf-8") as f:
            cal = json.load(f)
        before = timedelta(minutes=int(cal.get("pause_minutes_before", 30)))
        after = timedelta(minutes=int(cal.get("pause_minutes_after", 30)))
        now = datetime.now(timezone.utc)
        for ev in cal.get("events", []):
            if ev.get("market") != market:
                continue
            ev_dt = datetime.fromisoformat(ev["utc"].replace("Z", "+00:00"))
            if (ev_dt - before) <= now <= (ev_dt + after):
                return True, f"Macro Event Pause: {ev['name']}"
    except Exception:
        return False, ""
    return False, ""


def get_crypto_risk_state() -> Dict:
    eq = float(db.get_kv("crypto_equity_usd", str(config.CRYPTO_PAPER_CAPITAL_USD)))
    peak = max(eq, float(db.get_kv("crypto_peak_usd", str(eq))))
    day_start = float(db.get_kv("crypto_day_start_usd", str(eq)))
    wk_start = float(db.get_kv("crypto_week_start_usd", str(eq)))

    day_ret = ((eq - day_start) / day_start * 100.0) if day_start > 0 else 0.0
    wk_ret = ((eq - wk_start) / wk_start * 100.0) if wk_start > 0 else 0.0
    dd_pct = ((peak - eq) / peak * 100.0) if peak > 0 else 0.0

    daily_halted = day_ret <= config.CRYPTO_PARAMS["daily_halt_pct"]
    weekly_halted = wk_ret <= config.CRYPTO_PARAMS["weekly_halt_pct"]
    profit_lock = day_ret >= config.CRYPTO_PARAMS["daily_profit_lock_pct"]
    max_slots = 3 if eq >= 150.0 else 2

    return {
        "equity_usd": round(eq, 2),
        "peak_usd": round(peak, 2),
        "day_ret_pct": round(day_ret, 2),
        "week_ret_pct": round(wk_ret, 2),
        "dd_pct": round(dd_pct, 2),
        "daily_halted": daily_halted,
        "weekly_halted": weekly_halted,
        "profit_lock": profit_lock,
        "max_slots": max_slots,
    }


def get_paper_readiness_gate() -> Dict:
    '''30-Trade Paper Validation Gate before unlocking Live Mode.'''
    paper_trades = db.get_trades(mode="PAPER", limit=500)
    n = len(paper_trades)
    wins = sum(t["net_pnl"] for t in paper_trades if t["net_pnl"] > 0)
    losses = abs(sum(t["net_pnl"] for t in paper_trades if t["net_pnl"] <= 0))
    pf = round(wins / losses, 2) if losses > 0 else (2.0 if wins > 0 else 0.0)
    c_state = get_crypto_risk_state()
    dd = c_state["dd_pct"]

    passed = (
        n >= config.LIVE_GATE["min_paper_trades"]
        and pf >= config.LIVE_GATE["min_profit_factor"]
        and dd <= config.LIVE_GATE["max_drawdown_pct"]
    )
    return {
        "paper_trades": n,
        "target_trades": config.LIVE_GATE["min_paper_trades"],
        "profit_factor": pf,
        "max_dd_pct": dd,
        "live_unlocked": passed or config.FORCE_LIVE,
    }


def can_open_crypto_trade() -> Tuple[bool, str]:
    if is_kill_switch_active():
        return False, "Emergency Kill Switch ACTIVE"
    paused, reason = check_macro_event_pause("CRYPTO")
    if paused:
        return False, reason
    st = get_crypto_risk_state()
    if st["daily_halted"]:
        return False, f"Daily DD Halt ({st['day_ret_pct']}%)"
    if st["weekly_halted"]:
        return False, f"Weekly DD Halt ({st['week_ret_pct']}%)"
    open_c = db.get_open_positions("CRYPTO")
    if len(open_c) >= st["max_slots"]:
        return False, f"Max concurrent slots full ({len(open_c)}/{st['max_slots']})"
    return True, "OK"


def can_open_nse_trade() -> Tuple[bool, str]:
    if is_kill_switch_active():
        return False, "Emergency Kill Switch ACTIVE"
    paused, reason = check_macro_event_pause("NSE")
    if paused:
        return False, reason
    return True, "OK"
