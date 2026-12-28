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

def breakout_confirmation(symbol, direction, k15):
    # Require a completed 5m candle to break the latest confirmed 15m swing level.
    k5 = api(BASE, "/fapi/v1/klines", {"symbol": symbol, "interval": "5m", "limit": 30})
    k15_closed = [x for x in k15 if int(x[6]) < NOW]
    k5_closed = [x for x in k5 if int(x[6]) < NOW]
    if len(k15_closed) < 10 or len(k5_closed) < 4:
        return False, None, "Insufficient closed candles for breakout check"
    highs = pivots(k15_closed, 2, True)
    lows = pivots(k15_closed, 3, False)
    closes = [float(x[4]) for x in k5_closed]
    recent = range(max(1, len(closes) - 3), len(closes))
    if direction == 1 and highs:
        level = highs[-1]
        crossed = any(closes[i-1] <= level and closes[i] > level for i in recent)
        return closes[-1] > level and crossed, level, "5m close above latest 15m swing high"
    if direction == -1 and lows:
        level = lows[-1]
        crossed = any(closes[i-1] >= level and closes[i] < level for i in recent)
        return closes[-1] < level and crossed, level, "5m close below latest 15m swing low"
    return False, None, "No confirmed 15m swing level"
    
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
    imbalance_15m = (buy - sell) / total if total else 0.0
    recent = [x for x in rows if int(x["T"]) >= NOW - 60_000]
    buy60 = sum(float(x["p"]) * float(x["q"]) for x in recent if not x["m"])
    sell60 = sum(float(x["p"]) * float(x["q"]) for x in recent if x["m"])
    total60 = buy60 + sell60
    imbalance_60s = (buy60 - sell60) / total60 if total60 else 0.0
    return {"imbalance": imbalance_15m, "imbalance_60s": imbalance_60s}

def leverage_metrics(symbol, spot_flow_60s):
    # Mirrors the dashboard's 20x baseline and its volume/volatility/trend/flow factors.
    end = NOW
    start = end - 24 * 60 * 60 * 1000
    url = SPOT + "/api/v3/klines?"
    rows = api(SPOT, "/api/v3/klines", {"symbol": symbol, "interval": "1m",
                                         "startTime": start, "endTime": end, "limit": 1000})
    if len(rows) >= 1000:
        next_start = int(rows[-1][0]) + 60_000
        rows += api(SPOT, "/api/v3/klines", {"symbol": symbol, "interval": "1m",
                                              "startTime": next_start, "endTime": end, "limit": 1000})
    rows = [x for x in rows if int(x[0]) + 60_000 <= NOW]
    closes = [float(x[4]) for x in rows[-1441:]]
    returns = []
    for i in range(15, len(closes), 15):
        if closes[i-15] > 0 and closes[i] > 0:
            returns.append(__import__("math").log(closes[i] / closes[i-15]))
    if len(returns) < 20:
        raise RuntimeError("Insufficient 1m candle history for 15m volatility")
    mean = sum(returns) / len(returns)
    variance = sum((x-mean)**2 for x in returns) / (len(returns)-1)
    vol15 = (variance ** 0.5) * ((525600 / 15) ** 0.5) * 100

    # Completed spot candles: quote volume is traded notional in USDT.
    now_bucket_15 = (NOW // 900_000) * 900_000 - 900_000
    def qv(interval, bucket_ms, back):
        target = (NOW // bucket_ms) * bucket_ms - back * bucket_ms
        match = next((x for x in reversed(rows) if int(x[0]) == target), None) if interval == "15m" else None
        return float(match[7]) if match else None
    # Use dedicated 15m/1h candles to match the dashboard's completed-period volume ratios.
    k15_spot = api(SPOT, "/api/v3/klines", {"symbol": symbol, "interval": "15m", "limit": 8})
    k1h_spot = api(SPOT, "/api/v3/klines", {"symbol": symbol, "interval": "1h", "limit": 5})
    def completed_qv(candles, back):
        idx = len(candles) - 1 - back
        if idx < 0: return None
        candle = candles[idx]
        return float(candle[7]) if int(candle[6]) < NOW else None
    v15_now = completed_qv(k15_spot, 1)
    v15_base_values = [completed_qv(k15_spot, n) for n in (2, 3, 4, 5)]
    v1h_now = completed_qv(k1h_spot, 1)
    v1h_base_values = [completed_qv(k1h_spot, n) for n in (2, 3, 4)]
    ratio15 = v15_now / (sum(v15_base_values)/4) if v15_now is not None and all(x is not None for x in v15_base_values) and sum(v15_base_values)>0 else None
    ratio1h = v1h_now / (sum(v1h_base_values)/3) if v1h_now is not None and all(x is not None for x in v1h_base_values) and sum(v1h_base_values)>0 else None
    volume_ratio = (ratio15**0.4 * ratio1h**0.6) if ratio15 is not None and ratio1h is not None else (ratio1h if ratio1h is not None else ratio15)
    volume_factor = 1.0 if volume_ratio is None else 0.65 if volume_ratio < 0.5 else 0.85 if volume_ratio < 0.8 else 1.0 if volume_ratio < 1.5 else 1.25 if volume_ratio < 2.5 else 1.5
    vol_factor = 0.25 if vol15 > 100 else 0.5 if vol15 > 65 else 0.75 if vol15 > 40 else 1.0
    trend = (closes[-1] / closes[-16] - 1) * 100
    trend_factor = 0.8 if abs(trend) > 1.5 else 1.0
    flow_factor = 0.8 if abs(spot_flow_60s) > 0.35 else 1.0
    leverage = max(5.0, min(40.0, 20.0 * volume_factor * vol_factor * trend_factor * flow_factor))
    ticker = api(SPOT, "/api/v3/ticker/price", {"symbol": symbol})
    return {"price": float(ticker["price"]), "vol15": vol15, "leverage": leverage,
            "volume_ratio": volume_ratio, "trend_15m": trend, "flow_60s": spot_flow_60s}

def check(symbol):
    k15_raw, k1h_raw = klines(symbol, "15m", 100), klines(symbol, "1h", 60)
    k15 = [x for x in k15_raw if int(x[6]) < NOW]
    k1h = [x for x in k1h_raw if int(x[6]) < NOW]
    direction, hdir, _ = structure(k15, k1h)
    if not direction or direction != hdir:
        return None
    breakout_ok, breakout_level, breakout_text = breakout_confirmation(symbol, direction, k15_raw)
    if not breakout_ok:
        return None
    position = oi_position(symbol, k15)
    spot_data = trade_flow(SPOT, "/api/v3/aggTrades", symbol)
    fut_data = trade_flow(BASE, "/fapi/v1/aggTrades", symbol)
    if spot_data is None or fut_data is None:
        return None
    spot_flow, fut_flow = spot_data["imbalance"], fut_data["imbalance"]
    flow = 1 if spot_flow > .08 and fut_flow > .08 else -1 if spot_flow < -.08 and fut_flow < -.08 else 0
    score = (0.35 * direction + 0.30 * flow + 0.20 * position) / 0.85 * 100
    side = "LONG" if score >= 55 and direction == 1 and (flow == 1 or position == 1) else "SHORT" if score <= -55 and direction == -1 and (flow == -1 or position == -1) else None
    if not side: return None
    book = api(BASE, "/fapi/v1/ticker/bookTicker", {"symbol": symbol})
    bid, ask = float(book["bidPrice"]), float(book["askPrice"])
    mid = (bid + ask) / 2
    spread_bps = (ask - bid) / mid * 10_000 if mid else 999
    if spread_bps > 5: return None
    risk = leverage_metrics(symbol, spot_data["imbalance_60s"])
    return {"side": side, "score": round(score), "price": risk["price"], "vol15": risk["vol15"],
            "breakout_level": breakout_level, "breakout_text": breakout_text,
            "leverage": risk["leverage"], "oi_support": position == (1 if side == "LONG" else -1), "spread_bps": round(spread_bps, 2),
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
                    f"5m breakout: {result['breakout_text']}\n"
                    f"Break level: ${result['breakout_level']:,.2f}\n"
                    f"Spot taker imbalance: {result['spot_flow']:+.1f}%\n"
                    f"Futures taker imbalance: {result['futures_flow']:+.1f}%\n"
                    f"Open-interest: {'supports direction' if result['oi_support'] else 'neutral / not confirming'}\n"
                    f"Price: ${result['price']:,.2f}\n"
                    f"15m realised volatility: {result['vol15']:.1f}% annualised\n"
                    f"Model leverage ceiling: {result['leverage']:.1f}x (5x–40x heuristic)\n"
                    f"Spread: {result['spread_bps']:.2f} bps\n"
                    f"Signal only — leverage is a risk ceiling, not an entry instruction."
                )
    for msg in messages: send(msg)
    STATE_PATH.write_text(json.dumps(current, indent=2) + "\n")
    print("Checked BTC and ETH; sent " + str(len(messages)) + " new alert(s).")

if __name__ == "__main__":
    main()
