#!/usr/bin/env python3
"""Background BTC/ETH confirmation alerts. Read-only Binance market data."""
import json, os, time, urllib.parse, urllib.request
from pathlib import Path

TOKEN = os.environ["TELEGRAM_BOT_TOKEN"]
CHAT_ID = "-5324290558"
STATE_PATH = Path("alerts-state.json")
BASE = "https://fapi.binance.com"
SPOT = "https://api.binance.com"
NOW = int(time.time() * 1000)

def get(url):
    req = urllib.request.Request(url, headers={"User-Agent": "xsa-market-alert/1.0"})
    with urllib.request.urlopen(req, timeout=20) as r:
        return json.loads(r.read())

def api(root, path, params):
    return get(root + path + "?" + urllib.parse.urlencode(params))

def klines(symbol, interval, limit):
    return api(BASE, "/fapi/v1/klines", {"symbol": symbol, "interval": interval, "limit": limit})

def pivots(rows, field, high):
    vals = []
    for i in range(2, len(rows)-2):
        v = float(rows[i][field])
        left = [float(rows[i-1][field]), float(rows[i-2][field])]
        right = [float(rows[i+1][field]), float(rows[i+2][field])]
        if (v > max(left) and v >= max(right)) if high else (v < min(left) and v <= min(right)):
            vals.append(v)
    return vals[-2:]

def structure(k15, k1h):
    if len(k15) < 25 or len(k1h) < 10:
        return 0, 0, "Insufficient candle history"
    highs, lows = pivots(k15, 2, True), pivots(k15, 3, False)
    direction = 0
    if len(highs) == 2 and len(lows) == 2:
        if highs[1] > highs[0] and lows[1] > lows[0]: direction = 1
        elif highs[1] < highs[0] and lows[1] < lows[0]: direction = -1
    h_now, h_old = float(k1h[-1][4]), float(k1h[-5][4])
    hdir = 1 if h_now > h_old else -1 if h_now < h_old else 0
    return direction, hdir, "15m pivots and 1h close trend"

def oi_position(symbol, k15):
    rows = api(BASE, "/futures/data/openInterestHist", {"symbol": symbol, "period": "5m", "limit": 100})
    if len(rows) < 13: return 0
    values = [float(x["sumOpenInterest"]) for x in rows]
    p15 = (values[-1] / values[-4] - 1) * 100 if values[-4] else 0
    price15 = (float(k15[-1][4]) / float(k15[-2][4]) - 1) * 100
    if price15 > .05 and p15 > .05: return 1
    if price15 < -.05 and p15 > .05: return -1
    return 0

def trade_flow(root, path, symbol):
    start, end = NOW - 900_000, NOW
    rows, cursor = [], start
    # Page forward so the 15m imbalance is based on the full interval.
    for _ in range(30):
        batch = api(root, path, {"symbol": symbol, "startTime": cursor, "endTime": end, "limit": 1000})
        if not batch: break
        rows.extend(batch)
        last = int(batch[-1]["T"])
        if len(batch) < 1000 or last >= end - 1000: break
        cursor = last + 1
    rows = [x for x in rows if int(x["T"]) >= start]
    if not rows or NOW - int(rows[-1]["T"]) > 90_000:
        return None
    buy = sell = 0.0
    for x in rows:
        notional = float(x["p"]) * float(x["q"])
        # Binance aggTrade m=true means buyer was maker, hence seller initiated.
        if x["m"]: sell += notional
        else: buy += notional
    total = buy + sell
    return (buy - sell) / total if total else 0.0

def check(symbol):
    k15, k1h = klines(symbol, "15m", 100), klines(symbol, "1h", 60)
    direction, hdir, _ = structure(k15, k1h)
    if not direction or direction != hdir:
        return None
    position = oi_position(symbol, k15)
    spot_flow = trade_flow(SPOT, "/api/v3/aggTrades", symbol)
    fut_flow = trade_flow(BASE, "/fapi/v1/aggTrades", symbol)
    if spot_flow is None or fut_flow is None:
        return None
    flow = 1 if spot_flow > .08 and fut_flow > .08 else -1 if spot_flow < -.08 and fut_flow < -.08 else 0
    score = (0.35 * direction + 0.30 * flow + 0.20 * position) / 0.85 * 100
    side = "LONG" if score >= 55 and direction == 1 and (flow == 1 or position == 1) else "SHORT" if score <= -55 and direction == -1 and (flow == -1 or position == -1) else None
    if not side: return None
    book = api(BASE, "/fapi/v1/ticker/bookTicker", {"symbol": symbol})
    bid, ask = float(book["bidPrice"]), float(book["askPrice"])
    mid = (bid + ask) / 2
    spread_bps = (ask - bid) / mid * 10_000 if mid else 999
    if spread_bps > 5: return None
    price = float(k15[-1][4])
    return {"side": side, "score": round(score), "price": price, "spread_bps": round(spread_bps, 2),
            "spot_flow": round(spot_flow * 100, 1), "futures_flow": round(fut_flow * 100, 1)}

def send(text):
    payload = json.dumps({"chat_id": CHAT_ID, "text": text, "disable_web_page_preview": True}).encode()
    req = urllib.request.Request("https://api.telegram.org/bot" + TOKEN + "/sendMessage",
        data=payload, headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=20) as r:
        result = json.loads(r.read())
    if not result.get("ok"): raise RuntimeError("Telegram rejected the message")

def main():
    try: state = json.loads(STATE_PATH.read_text())
    except Exception: state = {}
    current = {}
    messages = []
    for symbol in ("BTCUSDT", "ETHUSDT"):
        try:
            result = check(symbol)
        except Exception as exc:
            print(symbol + " data check failed: " + str(exc))
            continue
        if result:
            key = symbol + ":" + result["side"]
            current[symbol] = key
            if state.get(symbol) != key:
                label = symbol.replace("USDT", "")
                messages.append(
                    f"🚨 {label} {result['side']} BIAS CONFIRMED\n"
                    f"Score: {result['score']:+d}/100\n"
                    f"15m structure + 1h trend aligned\n"
                    f"Spot taker imbalance: {result['spot_flow']:+.1f}%\n"
                    f"Futures taker imbalance: {result['futures_flow']:+.1f}%\n"
                    f"Open-interest positioning confirms or supports\n"
                    f"Spread: {result['spread_bps']:.2f} bps\n"
                    f"Last 15m close: {result['price']:,.2f}\n"
                    f"Signal only — not an entry instruction."
                )
    for msg in messages: send(msg)
    STATE_PATH.write_text(json.dumps(current, indent=2) + "\n")
    print("Checked BTC and ETH; sent " + str(len(messages)) + " new alert(s).")

if __name__ == "__main__":
    main()
