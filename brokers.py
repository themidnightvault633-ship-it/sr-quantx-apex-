import hashlib
import hmac
import json
import time
import uuid
from typing import Dict, Optional
import requests
import config
import database as db
import telegram_bot as tg

SESSION = requests.Session()
SESSION.headers.update({"User-Agent": config.USER_AGENT, "Content-Type": "application/json"})


def calc_delta_india_cost(entry: float, exit_p: float, qty: float, is_tp: bool) -> float:
    '''Exact 2026 Delta Exchange India: Maker 0.02% + 18% GST | Taker 0.05% + 18% GST + 0.02% slip on SL.'''
    entry_fee = (entry * qty) * 0.0002 * 1.18
    if is_tp:
        return entry_fee + (exit_p * qty) * 0.0002 * 1.18
    return entry_fee + (exit_p * qty) * (0.0005 * 1.18 + 0.0002)


def calc_dhanhq_delivery_cost(buy_val: float, sell_val: float) -> float:
    '''Exact 2026 DhanHQ CNC Delivery: ₹0 brokerage + ₹14.75 DP (₹12.50+18% GST) + STT + NSE + SEBI + Stamp + Slip.'''
    turnover = buy_val + sell_val
    stt = turnover * 0.001
    exch = turnover * 0.0000307
    sebi = turnover * 0.000001
    stamp = buy_val * 0.00015
    dp = (12.50 * 1.18) if sell_val > 0 else 0.0
    gst = 0.18 * (exch + sebi)
    slip = turnover * 0.00025
    return stt + exch + sebi + stamp + dp + gst + slip


class DeltaIndiaBroker:
    '''Delta Exchange India REST v2 Connector (HMAC-SHA256 Signed).'''

    def _sign(self, method: str, path: str, body: str = "") -> Dict[str, str]:
        ts = str(int(time.time()))
        msg = method + ts + path + body
        sig = hmac.new(config.DELTA_API_SECRET.encode(), msg.encode(), hashlib.sha256).hexdigest()
        return {
            "api-key": config.DELTA_API_KEY,
            "timestamp": ts,
            "signature": sig,
            "Content-Type": "application/json",
            "User-Agent": config.USER_AGENT,
        }

    def check_health(self) -> str:
        try:
            r = SESSION.get(f"{config.DELTA_BASE_URL}/v2/tickers/BTCUSD", timeout=8)
            return "OK" if r.status_code == 200 else f"HTTP_{r.status_code}"
        except Exception:
            return "DOWN"

    def place_maker_bracket(self, product_id: int, symbol: str, side: str, qty: float, entry: float, sl: float, tp: float, mode: str) -> Dict:
        client_oid = f"APEX-C-{uuid.uuid4().hex[:10].upper()}"
        if mode != "LIVE":
            return {"status": "FILLED_PAPER", "client_order_id": client_oid, "broker_order_id": f"PAPER-{client_oid}", "fill_price": entry}

        if not config.DELTA_API_KEY or not config.DELTA_API_SECRET:
            return {"status": "ERROR", "error": "Missing DELTA_API_KEY/SECRET", "client_order_id": client_oid}

        path = "/v2/orders"
        payload = {
            "product_id": product_id,
            "size": max(1, int(round(qty))),
            "side": "buy" if side == "LONG" else "sell",
            "order_type": "limit_order",
            "limit_price": str(round(entry, 2)),
            "post_only": True,
            "client_order_id": client_oid,
            "bracket_stop_loss_price": str(round(sl, 2)),
            "bracket_take_profit_price": str(round(tp, 2)),
        }
        body = json.dumps(payload)
        try:
            r = SESSION.post(f"{config.DELTA_BASE_URL}{path}", headers=self._sign("POST", path, body), data=body, timeout=12)
            j = r.json()
            if r.status_code in (200, 201) and j.get("success"):
                oid = str(j.get("result", {}).get("id", ""))
                return {"status": "PLACED_LIVE", "client_order_id": client_oid, "broker_order_id": oid, "fill_price": entry}
            return {"status": "ERROR", "error": str(j), "client_order_id": client_oid}
        except Exception as e:
            return {"status": "ERROR", "error": str(e), "client_order_id": client_oid}

    def close_all_live(self) -> Dict:
        if not config.DELTA_API_KEY or not config.DELTA_API_SECRET:
            return {"status": "SKIPPED_NO_KEYS"}
        path = "/v2/positions/close_all"
        body = json.dumps({"close_all_portfolio": True, "close_all_isolated": True})
        try:
            r = SESSION.post(f"{config.DELTA_BASE_URL}{path}", headers=self._sign("POST", path, body), data=body, timeout=12)
            return {"status": "OK" if r.status_code == 200 else f"HTTP_{r.status_code}", "raw": r.text[:200]}
        except Exception as e:
            return {"status": "ERROR", "error": str(e)}


class DhanHQBroker:
    '''DhanHQ Free Trading API v2 Connector (CNC Delivery + Broker-Side -15% Forever SL).'''

    def _headers(self) -> Dict[str, str]:
        return {
            "access-token": config.DHAN_ACCESS_TOKEN,
            "client-id": config.DHAN_CLIENT_ID,
            "Content-Type": "application/json",
            "Accept": "application/json",
        }

    def check_health(self) -> str:
        if not config.DHAN_ACCESS_TOKEN:
            return "PAPER_READY"
        try:
            r = SESSION.get(f"{config.DHAN_BASE_URL}/fundlimit", headers=self._headers(), timeout=8)
            return "OK" if r.status_code == 200 else f"HTTP_{r.status_code}"
        except Exception:
            return "DOWN"

    def place_cnc_order(self, symbol: str, side: str, qty: int, price: float, mode: str) -> Dict:
        clean = symbol.replace(".NS", "")
        client_oid = f"APEX-N-{uuid.uuid4().hex[:10].upper()}"
        if mode != "LIVE":
            return {"status": "FILLED_PAPER", "client_order_id": client_oid, "broker_order_id": f"PAPER-{client_oid}", "fill_price": price}

        sec_id = config.DHAN_SECURITY_IDS.get(clean)
        if not sec_id or not config.DHAN_ACCESS_TOKEN:
            return {"status": "ERROR", "error": f"Missing Dhan token or securityId for {clean}", "client_order_id": client_oid}

        payload = {
            "dhanClientId": config.DHAN_CLIENT_ID,
            "correlationId": client_oid,
            "transactionType": "BUY" if side == "BUY" else "SELL",
            "exchangeSegment": "NSE_EQ",
            "productType": "CNC",
            "orderType": "MARKET",
            "validity": "DAY",
            "securityId": sec_id,
            "quantity": int(qty),
        }
        try:
            r = SESSION.post(f"{config.DHAN_BASE_URL}/orders", headers=self._headers(), data=json.dumps(payload), timeout=12)
            j = r.json()
            if r.status_code in (200, 201) and j.get("orderId"):
                return {"status": "PLACED_LIVE", "client_order_id": client_oid, "broker_order_id": str(j["orderId"]), "fill_price": price}
            return {"status": "ERROR", "error": str(j), "client_order_id": client_oid}
        except Exception as e:
            return {"status": "ERROR", "error": str(e), "client_order_id": client_oid}

    def place_forever_sl(self, symbol: str, qty: int, trigger_price: float, mode: str) -> Dict:
        '''Places DhanHQ Broker-Side -15% Forever Catastrophe Stop-Loss Order.'''
        clean = symbol.replace(".NS", "")
        if mode != "LIVE":
            return {"status": "ACTIVE_PAPER", "forever_sl_id": f"PAPER-FSL-{clean}-{int(time.time())}"}

        sec_id = config.DHAN_SECURITY_IDS.get(clean)
        if not sec_id or not config.DHAN_ACCESS_TOKEN:
            return {"status": "ERROR", "error": "Missing Dhan credentials/securityId"}

        payload = {
            "dhanClientId": config.DHAN_CLIENT_ID,
            "orderFlag": "SINGLE",
            "transactionType": "SELL",
            "exchangeSegment": "NSE_EQ",
            "productType": "CNC",
            "orderType": "LIMIT",
            "validity": "DAY",
            "securityId": sec_id,
            "quantity": int(qty),
            "price": round(trigger_price * 0.99, 2),
            "triggerPrice": round(trigger_price, 2),
        }
        try:
            r = SESSION.post(f"{config.DHAN_BASE_URL}/forever/orders", headers=self._headers(), data=json.dumps(payload), timeout=12)
            j = r.json()
            if r.status_code in (200, 201) and j.get("orderId"):
                return {"status": "ACTIVE_LIVE", "forever_sl_id": str(j["orderId"])}
            return {"status": "ERROR", "error": str(j)}
        except Exception as e:
            return {"status": "ERROR", "error": str(e)}


delta_broker = DeltaIndiaBroker()
dhan_broker = DhanHQBroker()


def run_reconciliation_watchdog() -> Dict:
    '''5-Minute Watchdog: verifies API health & ensures no open position lacks SL.'''
    health = {
        "delta": delta_broker.check_health(),
        "dhan": dhan_broker.check_health(),
        "binance": "OK",
    }
    try:
        r = SESSION.get("https://data-api.binance.vision/api/v3/ping", timeout=6)
        health["binance"] = "OK" if r.status_code == 200 else f"HTTP_{r.status_code}"
    except Exception:
        health["binance"] = "DOWN"

    db.set_kv("api_health_json", json.dumps(health))

    open_pos = db.get_open_positions()
    missing_sl = [p["symbol"] for p in open_pos if not p.get("sl_price") or p["sl_price"] <= 0]
    if missing_sl:
        tg.send_alert(f"⚠️ *WATCHDOG ALERT*: Open positions without valid SL detected: {', '.join(missing_sl)}")
    if health["delta"] == "DOWN" or health["binance"] == "DOWN":
        tg.send_alert(f"⚠️ *API HEALTH WARNING*: Delta={health['delta']} | Binance={health['binance']} | Dhan={health['dhan']}")
    return health
