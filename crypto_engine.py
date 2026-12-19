import json
import time
from datetime import datetime, timezone
from typing import Dict, Optional
import numpy as np
import pandas as pd
import requests
import config
import database as db
import risk_manager as rm
import brokers
import telegram_bot as tg

SESSION = requests.Session()
SESSION.headers.update({"User-Agent": config.USER_AGENT, "Accept": "application/json"})


def fetch_binance_15m(symbol: str, limit: int = 400) -> pd.DataFrame:
    url = f"https://data-api.binance.vision/api/v3/klines?symbol={symbol}&interval=15m&limit={limit}"
    r = SESSION.get(url, timeout=15)
    r.raise_for_status()
    rows = r.json()
    df = pd.DataFrame(rows, columns=[
        "open_time", "open", "high", "low", "close", "volume",
        "close_time", "quote_vol", "trades", "taker_buy_vol", "taker_buy_quote", "ignore"
    ])
    df["ts"] = pd.to_datetime(df["open_time"], unit="ms", utc=True)
    for c in ["open", "high", "low", "close", "volume", "taker_buy_vol"]:
        df[c] = df[c].astype(float)
    df["vol_delta"] = 2.0 * df["taker_buy_vol"] - df["volume"]
    df["delta_ratio"] = np.where(df["volume"] > 0, df["vol_delta"] / df["volume"], 0.0)
    return df


def fetch_delta_live_telemetry(delta_sym: str) -> Dict[str, float]:
    '''Fetches live Delta India mark/close price and funding Z-score.'''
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
            if len(frows) >= 10:
                vals = pd.Series([float(x["close"]) for x in frows if x.get("close") is not None])
                std = vals.std()
                if pd.notna(std) and std > 1e-9:
                    out["funding_z"] = float((vals.iloc[-1] - vals.mean()) / std)
    except Exception:
        pass
    return out


def compute_indicators(df: pd.DataFrame) -> pd.DataFrame:
    df = df.copy()
    prev_c = df["close"].shift(1)
    tr = pd.concat([df["high"] - df["low"], (df["high"] - prev_c).abs(), (df["low"] - prev_c).abs()], axis=1).max(axis=1)
    df["atr"] = tr.ewm(alpha=1 / 14, adjust=False).mean()
    df["bar_range_pct"] = (df["high"] - df["low"]) / df["close"] * 100.0

    up = df["high"].diff()
    dn = -df["low"].diff()
    plus_dm = np.where((up > dn) & (up > 0), up, 0.0)
    minus_dm = np.where((dn > up) & (dn > 0), dn, 0.0)
    atr_s = df["atr"].replace(0, np.nan)
    plus_di = 100 * pd.Series(plus_dm, index=df.index).ewm(alpha=1 / 14, adjust=False).mean() / atr_s
    minus_di = 100 * pd.Series(minus_dm, index=df.index).ewm(alpha=1 / 14, adjust=False).mean() / atr_s
    dx = (100 * (plus_di - minus_di).abs() / (plus_di + minus_di).replace(0, np.nan)).fillna(0.0)
    df["adx"] = dx.ewm(alpha=1 / 14, adjust=False).mean()

    df["rvol"] = (df["volume"] / df["volume"].rolling(20, min_periods=5).mean().replace(0, np.nan)).fillna(0.0)
    df["date"] = df["ts"].dt.date
    tp = (df["high"] + df["low"] + df["close"]) / 3.0
    df["tpv"] = tp * df["volume"]
    df["vwap"] = (df.groupby("date")["tpv"].cumsum() / df.groupby("date")["volume"].cumsum().replace(0, np.nan)).fillna(df["close"])
    df["cvd"] = df.groupby("date")["vol_delta"].cumsum()
    df["cvd_ma5"] = df["cvd"].rolling(5, min_periods=1).mean()

    df["ema20"] = df["close"].ewm(span=20, adjust=False).mean()
    df["ema_1h_fast"] = df["close"].ewm(span=80, adjust=False).mean()
    df["ema_1h_slow"] = df["close"].ewm(span=200, adjust=False).mean()
    df["ema_4h_trend"] = df["close"].ewm(span=320, adjust=False).mean()
    df["squeeze_z"] = ((df["close"] - df["ema_1h_fast"]) / df["atr"].replace(0, np.nan)).fillna(0.0)

    df["touched_val_long"] = (df["low"] <= df[["vwap", "ema20"]].max(axis=1) * 1.0015) & (df["close"] > df["vwap"]) & (df["close"] > df["ema20"])
    df["touched_val_short"] = (df["high"] >= df[["vwap", "ema20"]].min(axis=1) * 0.9985) & (df["close"] < df["vwap"]) & (df["close"] < df["ema20"])
    return df


def _update_open_paper_positions(price_map: Dict[str, pd.Series]) -> None:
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
    '''Runs every 15 minutes on closed candle: V5 Core + V6 Non-Blocking Safety Shields.'''
    telemetry = json.loads(db.get_kv("last_telemetry_json", "{}"))
    price_map: Dict[str, pd.Series] = {}
    btc_bull, btc_bear = False, False
    p = config.CRYPTO_PARAMS

    # 1. Fetch & prep BTC first for altcoin alignment
    frames: Dict[str, pd.DataFrame] = {}
    for item in config.CRYPTO_PAIRS:
        try:
            df = compute_indicators(fetch_binance_15m(item["binance"], 360))
            frames[item["delta"]] = df
            price_map[item["delta"]] = df.iloc[-2]  # Last fully closed 15m candle
        except Exception as e:
            db.log_signal("CRYPTO", item["delta"], "ERROR", "-", 0.0, f"Feed error: {e}")

    if "BTCUSD" in price_map:
        btc = price_map["BTCUSD"]
        btc_bull = bool(btc["close"] > btc["ema_1h_fast"])
        btc_bear = bool(btc["close"] < btc["ema_1h_fast"])
        telemetry["btc_price"] = round(float(btc["close"]), 2)
        telemetry["crypto_regime"] = "TRENDING" if btc["adx"] >= 20 else "CHOPPY"

    # 2. Check SL/TP exits on open Paper positions
    _update_open_paper_positions(price_map)

    # 3. Check Universal Risk Manager before scanning entries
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

        if dsym in open_syms:
            continue
        if not allowed:
            continue

        # PAXG session filter (07:00-20:00 UTC London/NY)
        hour_utc = datetime.now(timezone.utc).hour
        if dsym == "PAXGUSD" and not (7 <= hour_utc <= 20):
            continue

        # V5 Core Trigger
        raw_long = bool(row["touched_val_long"] and row["delta_ratio"] >= p["min_delta_ratio"] and row["cvd"] > row["cvd_ma5"] and row["rvol"] >= p["min_rvol"])
        raw_short = bool(row["touched_val_short"] and row["delta_ratio"] <= -p["min_delta_ratio"] and row["cvd"] < row["cvd_ma5"] and row["rvol"] >= p["min_rvol"])
        if not (raw_long or raw_short):
            continue

        side = "LONG" if raw_long else "SHORT"
        score = min(100.0, round(55.0 + min(20.0, abs(row["delta_ratio"]) * 75.0) + min(15.0, row["rvol"] * 6.0) + min(10.0, row["adx"] * 0.25), 1))

        # V5 Quality Guards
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

        # V6 Non-Blocking Safety Shields
        if basis_pct > p["max_basis_diff_pct"]:
            db.log_signal("CRYPTO", dsym, "BLOCKED", "SHIELD", score, f"Basis divergence ({basis_pct:.2f}% > 0.25%)")
            continue
        if (side == "LONG" and fund_z > p["max_funding_z"]) or (side == "SHORT" and fund_z < -p["max_funding_z"]):
            db.log_signal("CRYPTO", dsym, "BLOCKED", "SHIELD", score, f"Extreme crowded funding (Z={fund_z:.2f})")
            continue

        entry = float(row["close"])
        sl_dist = p["sl_atr_mult"] * float(row["atr"])
        tp_dist = p["tp_atr_mult"] * float(row["atr"])
        if (entry * 0.001026) > (tp_dist * 0.14):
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
