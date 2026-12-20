import json
import math
import time
from datetime import datetime, timezone
from typing import Dict, List
import requests
import config
import database as db
import risk_manager as rm
import brokers
import telegram_bot as tg

SESSION = requests.Session()
SESSION.headers.update({"User-Agent": config.USER_AGENT, "Accept": "application/json"})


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


def fetch_binance_15m(symbol: str, limit: int = 360) -> List[Dict]:
    url = f"https://data-api.binance.vision/api/v3/klines?symbol={symbol}&interval=15m&limit={limit}"
    r = SESSION.get(url, timeout=15)
    r.raise_for_status()
    rows = r.json()
    bars: List[Dict] = []
    for row in rows:
        o = float(row[1])
        h = float(row[2])
        l = float(row[3])
        c = float(row[4])
        v = float(row[5])
        tbv = float(row[9])
        vdelta = 2.0 * tbv - v
        dratio = (vdelta / v) if v > 0.0 else 0.0
        dt = datetime.fromtimestamp(int(row[0]) / 1000.0, tz=timezone.utc)
        bars.append({
            "date": dt.date(),
            "open": o, "high": h, "low": l, "close": c,
            "volume": v, "vol_delta": vdelta, "delta_ratio": dratio,
        })
    return bars


def fetch_delta_live_telemetry(delta_sym: str) -> Dict[str, float]:
    """Fetches live Delta India mark/close price and funding Z-score."""
    out = {"delta_close": 0.0, "funding_z": 0.0}
    try:
        r = SESSION.get(f"{config.DELTA_BASE_URL}/v2/tickers/{delta_sym}", timeout=8)
        if r.status_code == 200:
            res = r.json().get("result", {})
            out["delta_close"] = float(res.get("close") or res.get("mark_price") or 0.0)
        now = int(time.time())
        rf = SESSION.get(
            f"{config.DELTA_BASE_URL}/v2/history/candles?resolution=15m&symbol=FUNDING:{delta_sym}&start={now - 86400}&end={now}",
            timeout=8,
        )
        if rf.status_code == 200:
            frows = rf.json().get("result", [])
            vals = [float(x["close"]) for x in frows if x.get("close") is not None]
            if len(vals) >= 10:
                mean = sum(vals) / len(vals)
                var = sum((x - mean) ** 2 for x in vals) / (len(vals) - 1)
                std = math.sqrt(var)
                if std > 1e-9:
                    out["funding_z"] = float((vals[-1] - mean) / std)
    except Exception:
        pass
    return out


def compute_indicators(bars: List[Dict]) -> List[Dict]:
    n = len(bars)
    if n < 5:
        return bars

    closes = [b["close"] for b in bars]
    highs = [b["high"] for b in bars]
    lows = [b["low"] for b in bars]
    vols = [b["volume"] for b in bars]

    tr = [highs[0] - lows[0]]
    plus_dm = [0.0]
    minus_dm = [0.0]
    for i in range(1, n):
        tr.append(max(highs[i] - lows[i], abs(highs[i] - closes[i - 1]), abs(lows[i] - closes[i - 1])))
        up = highs[i] - highs[i - 1]
        dn = lows[i - 1] - lows[i]
        plus_dm.append(up if (up > dn and up > 0.0) else 0.0)
        minus_dm.append(dn if (dn > up and dn > 0.0) else 0.0)

    atr = _ewm_alpha(tr, 1.0 / 14.0)
    pdi_raw = _ewm_alpha(plus_dm, 1.0 / 14.0)
    mdi_raw = _ewm_alpha(minus_dm, 1.0 / 14.0)
    dx = []
    for i in range(n):
        if atr[i] > 1e-12:
            pdi = 100.0 * pdi_raw[i] / atr[i]
            mdi = 100.0 * mdi_raw[i] / atr[i]
            denom = pdi + mdi
            dx.append((100.0 * abs(pdi - mdi) / denom) if denom > 1e-12 else 0.0)
        else:
            dx.append(0.0)
    adx = _ewm_alpha(dx, 1.0 / 14.0)

    ema20 = _ema(closes, 20)
    ema_1h_fast = _ema(closes, 80)
    ema_1h_slow = _ema(closes, 200)
    ema_4h_trend = _ema(closes, 320)

    cur_date = None
    cum_tpv = 0.0
    cum_vol = 0.0
    cum_cvd = 0.0
    cvd_list: List[float] = []

    for i, b in enumerate(bars):
        if b["date"] != cur_date:
            cur_date = b["date"]
            cum_tpv = 0.0
            cum_vol = 0.0
            cum_cvd = 0.0
        tp = (b["high"] + b["low"] + b["close"]) / 3.0
        cum_tpv += tp * b["volume"]
        cum_vol += b["volume"]
        cum_cvd += b["vol_delta"]
        cvd_list.append(cum_cvd)

        vwap = (cum_tpv / cum_vol) if cum_vol > 0.0 else b["close"]
        w_start = max(0, i - 19)
        w_vols = vols[w_start : i + 1]
        avg_vol = (sum(w_vols) / len(w_vols)) if len(w_vols) >= 5 else 0.0
        rvol = (b["volume"] / avg_vol) if avg_vol > 0.0 else 0.0

        c_start = max(0, i - 4)
        cvd_ma5 = sum(cvd_list[c_start : i + 1]) / (i - c_start + 1)

        sq_z = ((b["close"] - ema_1h_fast[i]) / atr[i]) if atr[i] > 1e-12 else 0.0
        bar_rng = ((b["high"] - b["low"]) / b["close"] * 100.0) if b["close"] > 0.0 else 0.0

        b["atr"] = atr[i]
        b["adx"] = adx[i]
        b["bar_range_pct"] = bar_rng
        b["rvol"] = rvol
        b["vwap"] = vwap
        b["cvd"] = cum_cvd
        b["cvd_ma5"] = cvd_ma5
        b["ema20"] = ema20[i]
        b["ema_1h_fast"] = ema_1h_fast[i]
        b["ema_1h_slow"] = ema_1h_slow[i]
        b["ema_4h_trend"] = ema_4h_trend[i]
        b["squeeze_z"] = sq_z
        b["touched_val_long"] = (b["low"] <= max(vwap, ema20[i]) * 1.0015) and (b["close"] > vwap) and (b["close"] > ema20[i])
        b["touched_val_short"] = (b["high"] >= min(vwap, ema20[i]) * 0.9985) and (b["close"] < vwap) and (b["close"] < ema20[i])

    return bars


def _update_open_paper_positions(price_map: Dict[str, Dict]) -> None:
    mode = db.get_kv("trading_mode", "PAPER")
    if mode == "LIVE":
        return
    eq = float(db.get_kv("crypto_equity_usd", str(config.CRYPTO_PAPER_CAPITAL_USD)))
    peak = float(db.get_kv("crypto_peak_usd", str(eq)))

    for pos in db.get_open_positions("CRYPTO"):
        sym = pos["symbol"]
        if sym not in price_map:
            continue
        row = price_map[sym]
        exit_p, reason, is_tp = None, None, False
        if pos["side"] == "LONG":
            if row["low"] <= pos["sl_price"]:
                exit_p, reason, is_tp = pos["sl_price"], "SL_HIT", False
            elif pos["tp_price"] and row["high"] >= pos["tp_price"]:
                exit_p, reason, is_tp = pos["tp_price"], "TP_HIT", True
        else:
            if row["high"] >= pos["sl_price"]:
                exit_p, reason, is_tp = pos["sl_price"], "SL_HIT", False
            elif pos["tp_price"] and row["low"] <= pos["tp_price"]:
                exit_p, reason, is_tp = pos["tp_price"], "TP_HIT", True

        if exit_p is not None:
            gross = (exit_p - pos["entry_price"]) * pos["qty"] if pos["side"] == "LONG" else (pos["entry_price"] - exit_p) * pos["qty"]
            cost = brokers.calc_delta_india_cost(pos["entry_price"], exit_p, pos["qty"], is_tp=is_tp)
            net = gross - cost
            eq += net
            peak = max(peak, eq)
            db.set_kv("crypto_equity_usd", round(eq, 4))
            db.set_kv("crypto_peak_usd", round(peak, 4))
            db.close_position(pos["id"], exit_p, gross, cost, net, "USD", reason)
            emoji = "✅" if net >= 0 else "🛑"
            tg.send_alert(
                f"{emoji} *CRYPTO {reason}* ({pos['mode']})\n"
                f"Pair: `{sym}` ({pos['side']})\n"
                f"Net P&L: `${net:+.2f}` (Fees+GST: `${cost:.2f}`)\n"
                f"Equity: `${eq:.2f}`"
            )


def run_crypto_cycle() -> Dict:
    """Runs every 15 minutes on closed candle: V5 Core + V6 Non-Blocking Safety Shields (Pure Python)."""
    telemetry = json.loads(db.get_kv("last_telemetry_json", "{}"))
    price_map: Dict[str, Dict] = {}
    btc_bull, btc_bear = False, False
    p = config.CRYPTO_PARAMS

    for item in config.CRYPTO_PAIRS:
        try:
            bars = compute_indicators(fetch_binance_15m(item["binance"], 360))
            if len(bars) >= 2:
                price_map[item["delta"]] = bars[-2]
        except Exception as e:
            db.log_signal("CRYPTO", item["delta"], "ERROR", "-", 0.0, f"Feed error: {e}")

    if "BTCUSD" in price_map:
        btc = price_map["BTCUSD"]
        btc_bull = bool(btc["close"] > btc["ema_1h_fast"])
        btc_bear = bool(btc["close"] < btc["ema_1h_fast"])
        telemetry["btc_price"] = round(float(btc["close"]), 2)
        telemetry["crypto_regime"] = "TRENDING" if btc["adx"] >= 20 else "CHOPPY"
        telemetry["last_crypto_scan_utc"] = datetime.now(timezone.utc).strftime("%H:%M:%S UTC")

    _update_open_paper_positions(price_map)

    allowed, block_reason = rm.can_open_crypto_trade()
    mode = db.get_kv("trading_mode", "PAPER")
    st = rm.get_crypto_risk_state()
    open_syms = {pos["symbol"] for pos in db.get_open_positions("CRYPTO")}
    signals_found = []

    for item in config.CRYPTO_PAIRS:
        dsym = item["delta"]
        if dsym not in price_map:
            continue
        row = price_map[dsym]
        d_tel = fetch_delta_live_telemetry(dsym)
        basis_pct = abs(d_tel["delta_close"] - row["close"]) / row["close"] * 100.0 if d_tel["delta_close"] > 0 else 0.0
        fund_z = d_tel["funding_z"]

        if dsym == "BTCUSD":
            telemetry["basis_diff_pct"] = round(basis_pct, 3)
            telemetry["funding_z"] = round(fund_z, 2)

        if dsym in open_syms or not allowed:
            continue

        hour_utc = datetime.now(timezone.utc).hour
        if dsym == "PAXGUSD" and not (7 <= hour_utc <= 20):
            continue

        raw_long = bool(row["touched_val_long"] and row["delta_ratio"] >= p["min_delta_ratio"] and row["cvd"] > row["cvd_ma5"] and row["rvol"] >= p["min_rvol"])
        raw_short = bool(row["touched_val_short"] and row["delta_ratio"] <= -p["min_delta_ratio"] and row["cvd"] < row["cvd_ma5"] and row["rvol"] >= p["min_rvol"])
        if not (raw_long or raw_short):
            continue

        side = "LONG" if raw_long else "SHORT"
        score = min(100.0, round(55.0 + min(20.0, abs(row["delta_ratio"]) * 75.0) + min(15.0, row["rvol"] * 6.0) + min(10.0, row["adx"] * 0.25), 1))

        if row["adx"] < p["min_adx"]:
            db.log_signal("CRYPTO", dsym, "BLOCKED", "WAIT", score, f"Choppy market (ADX {row['adx']:.1f} < 20)")
            continue
        if row["bar_range_pct"] > p["max_bar_range_pct"]:
            db.log_signal("CRYPTO", dsym, "BLOCKED", "WAIT", score, f"News wick guard ({row['bar_range_pct']:.2f}%)")
            continue

        if side == "LONG":
            if not (row["close"] > row["ema_1h_fast"] > row["ema_1h_slow"] and row["close"] > row["ema_4h_trend"]):
                continue
            if row["squeeze_z"] > p["max_squeeze_z"] or (dsym not in ("BTCUSD", "PAXGUSD") and not btc_bull):
                db.log_signal("CRYPTO", dsym, "BLOCKED", "WAIT", score, "MTF/BTC alignment or Squeeze block")
                continue
        else:
            if not (row["close"] < row["ema_1h_fast"] < row["ema_1h_slow"] and row["close"] < row["ema_4h_trend"]):
                continue
            if row["squeeze_z"] < -p["max_squeeze_z"] or (dsym not in ("BTCUSD", "PAXGUSD") and not btc_bear):
                db.log_signal("CRYPTO", dsym, "BLOCKED", "WAIT", score, "MTF/BTC alignment or Squeeze block")
                continue

        if basis_pct > p["max_basis_diff_pct"]:
            db.log_signal("CRYPTO", dsym, "BLOCKED", "SHIELD", score, f"Basis divergence ({basis_pct:.2f}% > 0.25%)")
            continue
        if (side == "LONG" and fund_z > p["max_funding_z"]) or (side == "SHORT" and fund_z < -p["max_funding_z"]):
            db.log_signal("CRYPTO", dsym, "BLOCKED", "SHIELD", score, f"Extreme crowded funding (Z={fund_z:.2f})")
            continue

        entry = float(row["close"])
        sl_dist = p["sl_atr_mult"] * float(row["atr"])
        tp_dist = p["tp_atr_mult"] * float(row["atr"])
        if sl_dist <= 0 or (entry * 0.001026) > (tp_dist * 0.14):
            db.log_signal("CRYPTO", dsym, "BLOCKED", "SHIELD", score, "Fee-edge filter (Delta fee+GST > 14% TP)")
            continue

        grade = "A+" if (abs(row["delta_ratio"]) >= p["aplus_delta_ratio"] and row["rvol"] >= p["aplus_rvol"] and row["adx"] >= p["aplus_adx"]) else "A"
        risk_pct = (p["risk_aplus_pct"] if grade == "A+" else p["risk_a_pct"]) * (0.5 if st["profit_lock"] else 1.0)
        qty = min((st["equity_usd"] * risk_pct) / sl_dist, (st["equity_usd"] * p["max_leverage"]) / entry)
        sl = entry - sl_dist if side == "LONG" else entry + sl_dist
        tp = entry + tp_dist if side == "LONG" else entry - tp_dist

        res = brokers.delta_broker.place_maker_bracket(item["product_id"], dsym, side, qty, entry, sl, tp, mode)
        if res.get("status") in ("FILLED_PAPER", "PLACED_LIVE"):
            db.add_position({
                "engine": "CRYPTO", "symbol": dsym, "side": side, "qty": qty,
                "entry_price": res["fill_price"], "sl_price": sl, "tp_price": tp,
                "grade": grade, "client_order_id": res["client_order_id"],
                "broker_order_id": res.get("broker_order_id", ""), "mode": mode,
            })
            db.log_signal("CRYPTO", dsym, side, grade, score, f"Executed ({mode}) · Delta {row['delta_ratio']*100:+.1f}% · RVOL {row['rvol']:.1f}x")
            signals_found.append({"symbol": dsym, "side": side, "grade": grade, "score": score})
            tg.send_alert(
                f"🚀 *CRYPTO {side} [{grade} · {score}/100]* ({mode})\n"
                f"Pair: `{dsym}` (Delta India Maker 0.02%)\n"
                f"Entry: `${entry:.2f}` | SL: `${sl:.2f}` | TP: `${tp:.2f}` (2.25R)\n"
                f"Orderflow: Delta `{row['delta_ratio']*100:+.1f}%` · RVOL `{row['rvol']:.1f}x` · Basis `{basis_pct:.2f}%`"
            )

    db.set_kv("last_telemetry_json", json.dumps(telemetry))
    return {"status": "OK", "signals": signals_found, "telemetry": telemetry}
