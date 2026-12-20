import json
import math
import time
import urllib.parse
import uuid
from datetime import datetime, timedelta, timezone
from typing import Dict, List, Optional
import requests
import config
import database as db
import risk_manager as rm
import brokers
import telegram_bot as tg

IST = timezone(timedelta(hours=5, minutes=30))
SESSION = requests.Session()
SESSION.headers.update({
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36",
    "Accept": "application/json, text/plain, */*",
    "Accept-Language": "en-US,en;q=0.9",
})


def _ewm_alpha(vals: List[float], alpha: float) -> List[float]:
    if not vals:
        return []
    out = [vals[0]]
    one_m = 1.0 - alpha
    for x in vals[1:]:
        out.append(alpha * x + one_m * out[-1])
    return out


def _ema(vals: List[float], span: int) -> List[float]:
    return _ewm_alpha(vals, 2.0 / (span + 1.0))


def fetch_yahoo_daily(symbol: str, range_str: str = "1y") -> Optional[Dict]:
    enc = urllib.parse.quote(symbol)
    data = None
    for host in ("query1.finance.yahoo.com", "query2.finance.yahoo.com"):
        try:
            url = f"https://{host}/v8/finance/chart/{enc}?interval=1d&range={range_str}"
            r = SESSION.get(url, timeout=12)
            if r.status_code == 200:
                payload = r.json()
                results = (payload.get("chart") or {}).get("result") or []
                if results:
                    data = results[0]
                    break
        except Exception:
            continue
    if not data:
        return None

    ts_list = data.get("timestamp") or []
    quote_list = (data.get("indicators") or {}).get("quote") or [{}]
    q = quote_list[0]
    opens = q.get("open") or []
    highs = q.get("high") or []
    lows = q.get("low") or []
    closes = q.get("close") or []
    vols = q.get("volume") or []

    seen_dates = set()
    bars: List[Dict] = []
    for i in range(min(len(ts_list), len(opens), len(highs), len(lows), len(closes))):
        o, h, l, c = opens[i], highs[i], lows[i], closes[i]
        v = vols[i] if i < len(vols) and vols[i] is not None else 0.0
        if o is None or h is None or l is None or c is None:
            continue
        d = datetime.fromtimestamp(int(ts_list[i]), tz=IST).date()
        if d in seen_dates:
            continue
        seen_dates.add(d)
        bars.append({"open": float(o), "high": float(h), "low": float(l), "close": float(c), "volume": float(v)})

    n = len(bars)
    if n < 20:
        return None

    c_arr = [b["close"] for b in bars]
    h_arr = [b["high"] for b in bars]
    l_arr = [b["low"] for b in bars]

    tr = [h_arr[0] - l_arr[0]]
    for i in range(1, n):
        tr.append(max(h_arr[i] - l_arr[i], abs(h_arr[i] - c_arr[i - 1]), abs(l_arr[i] - c_arr[i - 1])))
    atr14 = _ewm_alpha(tr, 1.0 / 14.0)[-1]
    atr_pct = (atr14 / c_arr[-1] * 100.0) if c_arr[-1] > 0 else 0.0

    w20 = bars[-20:]
    clv_vol_sum = 0.0
    vol20_sum = 0.0
    up_v_sum = 0.0
    dn_v_sum = 0.0
    for b in w20:
        hl = b["high"] - b["low"]
        clv = (((b["close"] - b["low"]) - (b["high"] - b["close"])) / hl) if hl > 1e-12 else 0.0
        clv_vol_sum += clv * b["volume"]
        vol20_sum += b["volume"]
        if b["close"] >= b["open"]:
            up_v_sum += b["volume"]
        else:
            dn_v_sum += b["volume"]
    cmf20 = (clv_vol_sum / vol20_sum) if vol20_sum > 0 else 0.0
    up_dn_vol = (up_v_sum / dn_v_sum) if dn_v_sum > 0 else 1.0

    ret_63 = ((c_arr[-1] / c_arr[-64]) - 1.0) if n >= 64 and c_arr[-64] > 0 else None
    ret_126 = ((c_arr[-1] / c_arr[-127]) - 1.0) if n >= 127 and c_arr[-127] > 0 else None

    inst_score = None
    if ret_63 is not None and ret_126 is not None and n >= 65:
        rets = [(c_arr[i] / c_arr[i - 1]) - 1.0 for i in range(n - 63, n) if c_arr[i - 1] > 0]
        if len(rets) >= 20:
            mean_r = sum(rets) / len(rets)
            var_r = sum((x - mean_r) ** 2 for x in rets) / (len(rets) - 1)
            vol_63 = math.sqrt(var_r) * math.sqrt(252.0)
            if vol_63 > 1e-9:
                inst_score = ((0.6 * ret_63 + 0.4 * ret_126) / vol_63) + (0.5 * cmf20)

    return {
        "open": bars[-1]["open"],
        "high": bars[-1]["high"],
        "low": bars[-1]["low"],
        "close": bars[-1]["close"],
        "volume": bars[-1]["volume"],
        "atr_pct": atr_pct,
        "cmf20": cmf20,
        "up_dn_vol": up_dn_vol,
        "ret_63": ret_63,
        "ret_126": ret_126,
        "inst_score": inst_score,
        "ema50": _ema(c_arr, 50)[-1],
        "ema100": _ema(c_arr, 100)[-1],
        "ema200": _ema(c_arr, 200)[-1],
    }


def get_auto_scaling_tier(port_val_inr: float) -> Dict:
    if port_val_inr < 25000.0:
        return {"tier": "<₹25K Starter", "slots": 3, "rebal_weeks": 4}
    if port_val_inr < 75000.0:
        return {"tier": "₹25K–₹75K Growth", "slots": 4, "rebal_weeks": 2}
    return {"tier": "₹75K+ Scale", "slots": 5, "rebal_weeks": 2}


def execute_nse_plan(plan: Dict) -> None:
    """Executes approved or auto-scheduled NSE CNC sells, buys, and -15% DhanHQ Forever SL orders."""
    mode = db.get_kv("trading_mode", "PAPER")
    cash = float(db.get_kv("nse_cash_inr", str(config.NSE_PAPER_CAPITAL_INR)))
    unsettled = float(db.get_kv("nse_unsettled_inr", "0.0"))

    for sell_item in plan.get("sells", []):
        pos = sell_item["pos"]
        px = sell_item["price"]
        res = brokers.dhan_broker.place_cnc_order(pos["symbol"], "SELL", int(pos["qty"]), px, mode)
        if res.get("status") in ("FILLED_PAPER", "PLACED_LIVE"):
            sell_val = px * pos["qty"]
            cost = brokers.calc_dhanhq_delivery_cost(pos["entry_price"] * pos["qty"], sell_val)
            gross = (px - pos["entry_price"]) * pos["qty"]
            net = gross - cost
            unsettled += max(0.0, sell_val - cost)
            db.close_position(pos["id"], px, gross, cost, net, "INR", sell_item["reason"])
            tg.send_alert(f"📤 *NSE SELL* `{pos['symbol']}` ({sell_item['reason']})\nNet: `₹{net:+.2f}` (Dhan+STT+DP: `₹{cost:.2f}`)")

    db.set_kv("nse_unsettled_inr", round(unsettled, 2))

    for buy_item in plan.get("buys", []):
        sym = buy_item["symbol"]
        px = buy_item["price"]
        qty = int(buy_item["qty"])
        if qty < 1 or (qty * px) > cash:
            continue
        res = brokers.dhan_broker.place_cnc_order(sym, "BUY", qty, px, mode)
        if res.get("status") in ("FILLED_PAPER", "PLACED_LIVE"):
            sl_px = round(px * (1.0 + config.NSE_PARAMS["forever_sl_pct"] / 100.0), 2)
            fsl = brokers.dhan_broker.place_forever_sl(sym, qty, sl_px, mode)
            cash -= qty * px
            db.add_position({
                "engine": "NSE", "symbol": sym, "side": "LONG", "qty": qty,
                "entry_price": res["fill_price"], "sl_price": sl_px, "tp_price": None,
                "grade": f"RS {buy_item['rs_pct']:+.1f}%", "client_order_id": res["client_order_id"],
                "broker_order_id": res.get("broker_order_id", ""), "forever_sl_id": fsl.get("forever_sl_id", ""),
                "mode": mode,
            })
            db.log_signal("NSE", sym, "BUY", "A+", buy_item["score"], f"CNC Buy · Forever SL ₹{sl_px} · RS {buy_item['rs_pct']:+.1f}%")
            tg.send_alert(
                f"🇮🇳 *NSE BUY (DhanHQ CNC)* ({mode})\n"
                f"Stock: `{sym}` × `{qty}` @ `₹{px:.2f}`\n"
                f"Forever SL (-15%): `₹{sl_px:.2f}` | RS vs Nifty: `{buy_item['rs_pct']:+.1f}%`"
            )

    db.set_kv("nse_cash_inr", round(cash, 2))


def run_nse_daily_cycle(force_rebalance: bool = False) -> Dict:
    """Runs daily at 3:15 PM IST (Mon-Fri): T+1 settlement, LIQUIDBEES sweep, EOD stops, & Friday rotation."""
    telemetry = json.loads(db.get_kv("last_telemetry_json", "{}"))
    now_ist = datetime.now(IST)
    today_str = now_ist.strftime("%Y-%m-%d")

    cash = float(db.get_kv("nse_cash_inr", str(config.NSE_PAPER_CAPITAL_INR)))
    unsettled = float(db.get_kv("nse_unsettled_inr", "0.0"))
    if unsettled > 0:
        cash += unsettled
        unsettled = 0.0
        db.set_kv("nse_unsettled_inr", "0.0")

    # Accrue LIQUIDBEES yield at most once per trading day (Mon-Fri)
    if now_ist.weekday() < 5 and db.get_kv("nse_last_yield_date", "") != today_str:
        daily_rate = (1.0 + config.NSE_PARAMS["liquidbees_annual_yield"]) ** (1.0 / 252.0) - 1.0
        if cash > 100.0:
            y = cash * daily_rate
            cash += y
            total_y = float(db.get_kv("nse_liquidbees_yield_inr", "0.0")) + y
            db.set_kv("nse_liquidbees_yield_inr", round(total_y, 2))
            db.set_kv("nse_liquidbees_inr", round(cash, 2))
        db.set_kv("nse_last_yield_date", today_str)
    db.set_kv("nse_cash_inr", round(cash, 2))

    try:
        n_last = fetch_yahoo_daily("^NSEI", "1y")
    except Exception:
        n_last = None
    if not n_last:
        return {"status": "DEGRADED", "detail": "Yahoo Nifty feed temporarily unavailable", "telemetry": telemetry}

    nifty_bull = bool(n_last["close"] > n_last["ema100"])
    nifty_ret_63 = float(n_last["ret_63"]) if n_last["ret_63"] is not None else 0.0

    stock_last: Dict[str, Dict] = {}
    above_50 = 0
    for sym in config.NSE_SECTORS:
        try:
            row = fetch_yahoo_daily(sym, "1y")
            if row:
                stock_last[sym] = row
                if row["close"] > row["ema50"]:
                    above_50 += 1
            time.sleep(0.12)
        except Exception:
            pass

    breadth_pct = round((above_50 / len(stock_last) * 100.0), 1) if stock_last else 0.0
    telemetry.update({
        "nifty_price": round(float(n_last["close"]), 2),
        "nifty_regime": "BULL (EMA100+)" if nifty_bull else "CASH SHIELD (LIQUIDBEES)",
        "nse_breadth_pct": breadth_pct,
        "last_nse_scan_ist": now_ist.strftime("%H:%M IST"),
    })

    open_nse = db.get_open_positions("NSE")
    sells = []
    for pos in open_nse:
        ys = pos["symbol"] + ".NS"
        if ys not in stock_last:
            continue
        row = stock_last[ys]
        cat_sl = pos["entry_price"] * 0.85
        eod_pct = (row["close"] - pos["entry_price"]) / pos["entry_price"] * 100.0
        if row["low"] <= cat_sl:
            sells.append({"pos": pos, "price": cat_sl, "reason": "FOREVER_SL_15"})
        elif not nifty_bull:
            sells.append({"pos": pos, "price": float(row["close"]), "reason": "REGIME_CASH_SHIELD"})
        elif eod_pct <= config.NSE_PARAMS["eod_stop_pct"] or row["close"] < row["ema100"]:
            sells.append({"pos": pos, "price": float(row["close"]), "reason": "EOD_RISK_STOP"})

    is_friday = (now_ist.weekday() == 4) or force_rebalance
    mtm_holdings = sum(float(stock_last[p["symbol"] + ".NS"]["close"]) * p["qty"] for p in open_nse if (p["symbol"] + ".NS") in stock_last)
    port_val = cash + unsettled + mtm_holdings
    tier = get_auto_scaling_tier(port_val)
    telemetry["nse_tier"] = tier["tier"]
    telemetry["nse_equity_inr"] = round(port_val, 2)
    db.set_kv("nse_peak_inr", round(max(port_val, float(db.get_kv("nse_peak_inr", str(port_val)))), 2))
    db.set_kv("last_telemetry_json", json.dumps(telemetry))

    allowed, block_reason = rm.can_open_nse_trade()
    buys = []
    if nifty_bull and is_friday and allowed:
        slot_budget = port_val / float(tier["slots"])
        ranked = []
        for sym, row in stock_last.items():
            if row["inst_score"] is None or row["ret_63"] is None:
                continue
            if not (row["close"] > row["ema50"] and row["close"] > row["ema200"] and row["ret_63"] > config.NSE_PARAMS["min_ret_63"]):
                continue
            if row["cmf20"] < config.NSE_PARAMS["min_cmf20"] or row["up_dn_vol"] < config.NSE_PARAMS["min_up_dn_vol"] or row["atr_pct"] > config.NSE_PARAMS["max_atr_pct"]:
                continue
            if row["close"] > slot_budget:
                continue
            rs_pct = (float(row["ret_63"]) - nifty_ret_63) * 100.0
            ranked.append((float(row["inst_score"]), sym.replace(".NS", ""), float(row["close"]), round(rs_pct, 1)))

        ranked.sort(reverse=True, key=lambda x: x[0])
        top_keep = {x[1] for x in ranked[: tier["slots"] + 3]}
        held_syms = {p["symbol"] for p in open_nse}
        selling_ids = {s["pos"]["id"] for s in sells}

        for pos in open_nse:
            if pos["id"] not in selling_ids and pos["symbol"] not in top_keep and (pos["symbol"] + ".NS") in stock_last:
                sells.append({"pos": pos, "price": float(stock_last[pos["symbol"] + ".NS"]["close"]), "reason": "FRIDAY_ROTATION"})

        rem_slots = tier["slots"] - (len(open_nse) - len(sells))
        sim_cash = cash
        for sc, clean_sym, px, rs_pct in ranked:
            if rem_slots <= 0:
                break
            if clean_sym in held_syms:
                continue
            alloc = sim_cash / float(rem_slots)
            qty = int(alloc // px)
            if qty >= 1:
                buys.append({"symbol": clean_sym, "price": px, "qty": qty, "score": round(sc, 2), "rs_pct": rs_pct})
                sim_cash -= qty * px
                rem_slots -= 1

    plan = {"sells": sells, "buys": buys, "telemetry": telemetry}
    if sells or buys:
        semi_auto = db.get_kv("nse_semi_auto", "false").lower() == "true"
        if semi_auto and db.get_kv("trading_mode", "PAPER") == "LIVE":
            aid = f"NSE-{uuid.uuid4().hex[:6].upper()}"
            db.save_pending_approval(aid, "NSE", plan)
            buy_txt = ", ".join(f"{b['symbol']}×{b['qty']}" for b in buys) or "None"
            sell_txt = ", ".join(s["pos"]["symbol"] for s in sells) or "None"
            tg.send_alert(
                f"🟡 *NSE REBALANCE APPROVAL REQUIRED* (`{aid}`)\n"
                f"Sells: `{sell_txt}`\nBuys: `{buy_txt}`\n"
                f"Reply `/approve {aid}` or `/skip {aid}` (or approve in Dashboard)."
            )
        else:
            execute_nse_plan(plan)

    return {"status": "OK", "sells": len(sells), "buys": len(buys), "telemetry": telemetry}
