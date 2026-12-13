"""Price Forecast Service — 技術型態與指標"""
from __future__ import annotations

import time
from loguru import logger
import asyncio
import math

_cache: dict = {}
_cache_ts: dict = {}
_TTL = 1800  # 30 min

# Pattern definitions
PATTERNS = {
    "雙底":    "多",
    "頭肩底":  "多",
    "黃金交叉":"多",
    "突破壓力":"多",
    "雙頂":    "空",
    "頭肩頂":  "空",
    "死亡交叉":"空",
    "跌破支撐":"空",
    "三角整理":"盤",
    "箱型整理":"盤",
}


async def get_price_forecast(code: str) -> dict:
    key = code.strip()
    now = time.time()
    if key in _cache and now - _cache_ts.get(key, 0) < _TTL:
        return _cache[key]
    result = await _build_forecast(key)
    _cache[key] = result
    _cache_ts[key] = now
    return result


async def _build_forecast(code: str) -> dict:
    import asyncio
    hist_task  = _get_hist(code)
    quote_task = _get_quote(code)

    hist, quote = await asyncio.gather(hist_task, quote_task, return_exceptions=True)
    hist  = hist  if isinstance(hist, list)  else []
    quote = quote if isinstance(quote, dict) else {}

    price = float(quote.get("close") or (hist[-1]["close"] if hist else 0))
    if price == 0:
        return {"code": code, "error": "無法取得報價", "name": code}

    # Technical indicators
    indicators = _calc_indicators(hist)
    # Detect patterns
    pattern = _detect_pattern(hist, indicators)
    # Risk factors
    risks = _identify_risks(indicators, pattern)
    # Overall verdict
    verdict = _gen_verdict(pattern, risks)

    return {
        "code":        code,
        "name":        quote.get("name", code),
        "price":       price,
        "pattern":     pattern,
        "indicators":  indicators,
        "risks":       risks,
        "verdict":     verdict,
        "updated_at":  time.strftime("%Y-%m-%d %H:%M"),
    }


async def _get_hist(code: str) -> list:
    try:
        import httpx
        url = (f"https://query1.finance.yahoo.com/v8/finance/chart/{code}.TW"
               f"?interval=1d&range=60d")
        async with httpx.AsyncClient(timeout=12, headers={"User-Agent": "Mozilla/5.0"}) as cl:
            r = await cl.get(url)
        js = r.json()
        q  = js["chart"]["result"][0]["indicators"]["quote"][0]
        bars = []
        for c, h, lo, v in zip(
            q.get("close", []), q.get("high", []),
            q.get("low",   []), q.get("volume", [])
        ):
            if c:
                bars.append({"close": c, "high": h or c, "low": lo or c, "volume": v or 0})
        return bars
    except Exception as e:
        logger.debug(f"[forecast] hist {code}: {e}")
        return []


async def _get_quote(code: str) -> dict:
    try:
        from .twse_service import fetch_realtime_quote
        return await fetch_realtime_quote(code) or {}
    except Exception as e:
        return {}


def _calc_indicators(hist: list) -> dict:
    if len(hist) < 20:
        return {}
    closes = [b["close"] for b in hist]
    vols   = [b["volume"] for b in hist]

    def _ma(n):
        if len(closes) < n: return None
        return round(sum(closes[-n:]) / n, 2)

    ma5  = _ma(5);  ma10 = _ma(10)
    ma20 = _ma(20); ma60 = _ma(60)

    # RSI 14
    gains = [max(0, closes[i] - closes[i-1]) for i in range(1, len(closes))]
    losses= [max(0, closes[i-1] - closes[i]) for i in range(1, len(closes))]
    ag14  = sum(gains[-14:])  / 14 if len(gains) >= 14 else 0
    al14  = sum(losses[-14:]) / 14 if len(losses) >= 14 else 0.001
    rsi   = round(100 - 100 / (1 + ag14 / al14), 1)

    # Bollinger 20
    std = (sum((c - ma20) ** 2 for c in closes[-20:]) / 20) ** 0.5
    bb_upper = round(ma20 + 2 * std, 2)
    bb_lower = round(ma20 - 2 * std, 2)

    # Volume trend
    avg_vol   = sum(vols[-20:]) / 20
    vol_ratio = round(vols[-1] / avg_vol, 2) if avg_vol > 0 else 1.0

    return {
        "ma5": ma5, "ma10": ma10, "ma20": ma20, "ma60": ma60,
        "rsi": rsi, "bb_upper": bb_upper, "bb_lower": bb_lower,
        "vol_ratio": vol_ratio,
        "price": closes[-1],
        "price_52w_high": round(max(closes), 2),
        "price_52w_low":  round(min(closes), 2),
    }


def _detect_pattern(hist: list, ind: dict) -> str:
    if not ind or len(hist) < 20:
        return "無明顯型態"

    closes = [b["close"] for b in hist]
    price  = closes[-1]
    ma5    = ind.get("ma5",  price)
    ma20   = ind.get("ma20", price)
    ma60   = ind.get("ma60", price)
    rsi    = ind.get("rsi",  50)

    # Golden/death cross
    if ma5 and ma20:
        if ma5 > ma20 and (len(closes) > 6 and closes[-6] < ma20):
            return "黃金交叉"
        if ma5 < ma20 and (len(closes) > 6 and closes[-6] > ma20):
            return "死亡交叉"

    # Double bottom: last 20 bars have 2 lows near same level
    lows = [b["low"] for b in hist[-20:]]
    mn   = min(lows)
    low_hits = sum(1 for lo in lows if lo <= mn * 1.02)
    if low_hits >= 2 and rsi < 40 and price > mn * 1.03:
        return "雙底"

    # Double top
    highs = [b["high"] for b in hist[-20:]]
    mx    = max(highs)
    high_hits = sum(1 for hi in highs if hi >= mx * 0.98)
    if high_hits >= 2 and rsi > 65 and price < mx * 0.97:
        return "雙頂"

    # Breakout / breakdown
    bb_up = ind.get("bb_upper", 0); bb_lo = ind.get("bb_lower", 0)
    if price > bb_up:
        return "突破壓力"
    if price < bb_lo:
        return "跌破支撐"

    # Range bound
    rng = (max(closes[-15:]) - min(closes[-15:])) / price
    if rng < 0.05:
        return "箱型整理"

    return "趨勢持續"


def _identify_risks(ind: dict, pattern: str) -> list:
    risks = []
    rsi = ind.get("rsi", 50)
    vr  = ind.get("vol_ratio", 1.0)
    price = ind.get("price", 0)
    h52w  = ind.get("price_52w_high", price)

    if rsi >= 75:   risks.append(f"RSI {rsi:.0f} 超買，短線過熱")
    elif rsi <= 30: risks.append(f"RSI {rsi:.0f} 超賣，可能持續弱勢")
    if vr < 0.5:    risks.append("成交量萎縮，走勢確認度不足")
    if vr > 3.0:    risks.append("爆量，需確認是否主力出貨")
    if price >= h52w * 0.98:
        risks.append("接近近 60 日高點，壓力較大")
    if PATTERNS.get(pattern) == "空":
        risks.append(f"偵測到 {pattern} 型態，賣壓風險較高")

    return risks or ["無特別重大技術風險"]


def _gen_verdict(pattern, risks) -> str:
    side = {"多": "偏多", "空": "偏空"}.get(PATTERNS.get(pattern, "盤"), "盤整")
    return f"技術面{side}（{pattern}）；{risks[0]}"


def format_forecast_report(data: dict) -> str:
    if data.get("error"):
        return f"❌ {data['error']}"
    if not data:
        return "❌ 無法生成預測"

    code    = data["code"]; name = data["name"]; price = data["price"]
    pattern = data["pattern"]
    risks   = data["risks"]
    ind     = data["indicators"]; verdict = data["verdict"]
    ts      = data["updated_at"]

    lines = [
        f"📐 技術型態  [{code}] {name}",
        "─" * 32, "",
        f"現價：{price:,.1f} 元",
        "",
        f"📐 偵測型態：{pattern}",
    ]
    lines += [""]
    if ind:
        lines += [
            "📊 技術指標",
            f"  RSI：{ind.get('rsi', '─')}",
            f"  MA5/20：{ind.get('ma5','─')} / {ind.get('ma20','─')}",
            f"  布林：{ind.get('bb_lower','─')} — {ind.get('bb_upper','─')}",
            f"  量比：{ind.get('vol_ratio','─')}x",
            "",
        ]

    lines += ["⚠️ 主要風險"]
    for r in risks[:3]:
        lines.append(f"  • {r}")

    lines += [
        "",
        "─" * 28,
        "整理",
        verdict,
        "",
        f"更新：{ts}",
        "⚠️ 依歷史價格計算，不是預測，也不是投資建議",
    ]
    return "\n".join(lines)
