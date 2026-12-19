import json
import urllib.parse
import uuid
from datetime import datetime, timedelta, timezone
from typing import Dict, List
import numpy as np
import pandas as pd
import requests
import config
import database as db
import risk_manager as rm
import brokers
import telegram_bot as tg

IST = timezone(timedelta(hours=5, minutes=30))
SESSION = requests.Session()
SESSION.headers.update({"User-Agent": config.USER_AGENT, "Accept": "application/json"})


def fetch_yahoo_daily(symbol: str, range_str: str = "1y") -> pd.DataFrame:
    enc = urllib.parse.quote(symbol)
    url = f"https://query1.finance.yahoo.com/v8/finance/chart/{enc}?interval=1d&range={range_str}"
    r = SESSION.get(url, timeout=15)
    r.raise_for_status()
    res = r.json()["chart"]["result"][0]
    q = res["indicators"]["quote"][0]
    df = pd.DataFrame({
        "ts": pd.to_datetime(res["timestamp"], unit="s", utc=True).tz_convert(IST).normalize(),
        "open": q.get("open"), "high": q.get("high"), "low": q.get("low"),
        "close": q.get("close"), "volume": q.get("volume"),
    }).dropna(subset=["open", "high", "low", "close"]).drop_duplicates(subset=["ts"]).reset_index(drop=True)
    for c in ["open", "high", "low", "close", "volume"]:
        df[c] = df[c].fillna(0.0).astype(float)

    prev_c = df["close"].shift(1)
    tr = pd.concat([df["high"] - df["low"], (df["high"] - prev_c).abs(), (df["low"] - prev_c).abs()], axis=1).max(axis=1)
    df["atr_pct"] = (tr.ewm(alpha=1 / 14, adjust=False).mean() / df["close"]) * 100.0

    hl = (df["high"] - df["low"]).replace(0, np.nan)
    clv = (((df["close"] - df["low"]) - (df["high"] - df["close"])) / hl).fillna(0.0)
    df["cmf20"] = ((clv * df["volume"]).rolling(20, min_periods=10).sum() / df["volume"].rolling(20, min_periods=10).sum().replace(0, np.nan)).fillna(0.0)
    up_v = np.where(df["close"] >= df["open"], df["volume"], 0.0)
    dn_v = np.where(df["close"] < df["open"], df["volume"], 0.0)
    df["up_dn_vol"] = (pd.Series(up_v).rolling(20).sum() / pd.Series(dn_v).rolling(20).sum().replace(0, np.nan)).fillna(1.0)

    df["ret_63"] = df["close"].pct_change(63)
    df["ret_126"] = df["close"].pct_change(126)
    df["vol_63"] = df["close"].pct_change().rolling(63).std() * np.sqrt(252)
    df["inst_score"] = ((0.6 * df["ret_63"] + 0.4 * df["ret_126"]) / df["vol_63"].replace(0, np.nan)) + (0.5 * df["cmf20"])

    df["ema50"] = df["close"].ewm(span=50, adjust=False).mean()
    df["ema100"] = df["close"].ewm(span=100, adjust=False).mean()
    df["ema200"] = df["close"].ewm(span=200, adjust=False).mean()
    return df


def get_auto_scaling_tier(port_val_inr: float) -> Dict:
    if port_val_inr < 25000.0:
        return {"tier": "<₹25K Starter", "slots": 3, "rebal_weeks": 4}
    if port_val_inr < 75000.0:
        return {"tier": "₹25K–₹75K Growth", "slots": 4, "rebal_weeks": 2}
    return {"tier": "₹75K+ Scale", "slots": 5, "rebal_weeks": 2}


def execute_nse_plan(plan: Dict) -> None:
    '''Executes approved or auto-scheduled NSE CNC sells, buys, and -15% DhanHQ Forever SL orders.'''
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
            unsettled += max(0.0, sell_val - cost)  # T+1 verification buffer before LIQUIDBEES sweep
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
    '''Runs daily at 3:15 PM IST (Mon-Fri): T+1 settlement, LIQUIDBEES sweep, EOD stops, & Friday rotation.'''
    telemetry = json.loads(db.get_kv("last_telemetry_json", "{}"))

    # 1. Settle T+1 verified cash & accrue LIQUIDBEES yield on settled free cash
    cash = float(db.get_kv("nse_cash_inr", str(config.NSE_PAPER_CAPITAL_INR)))
    unsettled = float(db.get_kv("nse_unsettled_inr", "0.0"))
    if unsettled > 0:
        cash += unsettled
        unsettled = 0.0
        db.set_kv("nse_unsettled_inr", "0.0")

    daily_rate = (1.0 + config.NSE_PARAMS["liquidbees_annual_yield"]) ** (1.0 / 252.0) - 1.0
    if cash > 100.0:
        y = cash * daily_rate
        cash += y
        total_y = float(db.get_kv("nse_liquidbees_yield_inr", "0.0")) + y
        db.set_kv("nse_liquidbees_yield_inr", round(total_y, 2))
        db.set_kv("nse_liquidbees_inr", round(cash, 2))
    db.set_kv("nse_cash_inr", round(cash, 2))

    # 2. Fetch Nifty 50 + 25 NSE Stocks
    nifty = fetch_yahoo_daily("^NSEI", "1y")
    n_last = nifty.iloc[-1]
    nifty_bull = bool(n_last["close"] > n_last["ema100"])
    nifty_ret_63 = float(n_last["ret_63"]) if pd.notna(n_last["ret_63"]) else 0.0

    stock_last: Dict[str, pd.Series] = {}
    above_50 = 0
    for sym in config.NSE_SECTORS:
        try:
            df = fetch_yahoo_daily(sym, "1y")
            row = df.iloc[-1]
            stock_last[sym] = row
            if row["close"] > row["ema50"]:
                above_50 += 1
        except Exception:
            pass

    breadth_pct = round((above_50 / len(stock_last) * 100.0), 1) if stock_last else 0.0
    telemetry.update({
        "nifty_price": round(float(n_last["close"]), 2),
        "nifty_regime": "BULL (EMA100+)" if nifty_bull else "CASH SHIELD (LIQUIDBEES)",
        "nse_breadth_pct": breadth_pct,
    })

    # 3. Check Forever SL (-15%), Nifty Regime Cash Shield, & EOD Risk Stop (-10% / EMA100)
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

    # 4. Friday Rebalance Scan
    now_ist = datetime.now(IST)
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
            if pd.isna(row["inst_score"]) or pd.isna(row["ret_63"]):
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
