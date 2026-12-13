"""Market Sentiment Index — composite 0-100 score"""
import time
from datetime import date
from loguru import logger

from ..utils.source_policy import no_data

_cache: dict = {}
_cache_ts: float = 0.0
_TTL = 1800  # 30 min

# 跨快取週期追蹤「前次分數」（用於當日比較）
_prev_score: int | None = None
_prev_date: str = ""


def _day(x) -> str:
    """1151211、115/12/11、20261211 → 20261211；看不懂就空字串。"""
    s = "".join(ch for ch in str(x or "") if ch.isdigit())
    return str(int(s[:3]) + 1911) + s[3:] if len(s) == 7 else s if len(s) == 8 else ""


async def get_sentiment_score() -> dict:
    """Composite market sentiment 0-100"""
    global _cache, _cache_ts, _prev_score, _prev_date
    if _cache and time.time() - _cache_ts < (_TTL if _cache["session"] == f"{date.today():%Y%m%d}" else 60):      # 還是前一天的資料就常常重看
        return _cache

    # 儲存上一次分數供比較
    old_score = _cache.get("score") if _cache else None
    old_date  = _cache.get("session", "") if _cache else ""

    score = 50  # neutral baseline
    session = ""   # 大盤資料的日期，其他項目日期不同就不算
    factors = {}
    parts = {}
    raw = {}  # 原始數值，供組成 reasons

    # Factor 1: TAIEX change_pct (weight: 35)
    try:
        from .twse_service import fetch_market_overview
        ov = await fetch_market_overview()
        if not float(ov.get("value") or 0) > 0 or not (ov.get("change") and ov.get("change_pct")):
            raise ValueError("no index value")      # 漲跌剛好都是 0 幾乎只會是缺資料
        pct = float(ov["change_pct"])
        session = _day(ov.get("date"))
        delta = max(-20, min(20, pct * 13.3))
        score += delta
        factors["taiex"] = f"大盤 {pct:+.2f}%"
        parts["taiex"] = delta
        raw["taiex_pct"] = pct
    except Exception as e:
        logger.debug(f"[sentiment] taiex factor skip: {e}")

    # Factor 2: Advance/Decline breadth (weight: ±12)
    try:
        from .report_screener import _fetch_rt_cache, _rt_cache, common
        async def same_day() -> dict:
            return {k: v for k, v in (await _fetch_rt_cache()).get("prices", {}).items() if common(k) and "change_pct" in v and (not session or _day(v.get("date")) == session)}
        prices = await same_day()
        if not prices and _rt_cache.get("ts"):      # 快取是前一天的：重抓一次
            _rt_cache["ts"] = _rt_cache["tried"] = None
            prices = await same_day()
        if prices:
            up   = sum(1 for v in prices.values() if float(v.get("change_pct", 0) or 0) > 0)
            down = sum(1 for v in prices.values() if float(v.get("change_pct", 0) or 0) < 0)
            total_bd = up + down
            if total_bd >= 100:
                ratio = up / total_bd
                delta = max(-12, min(12, (ratio - 0.5) * 24))
                score += delta
                parts["breadth"] = delta
                factors["breadth"] = f"漲{up}跌{down}（{ratio*100:.0f}%上漲）"
                raw["breadth_up"] = up
                raw["breadth_down"] = down
                raw["breadth_ratio"] = ratio
    except Exception as e:
        logger.debug(f"[sentiment] breadth factor skip: {e}")

    if len(factors) < 2:
        no_data("情緒指數（大盤漲跌與漲跌家數）")
    score = max(0, min(100, round(score)))

    # ── 狀態描述（5 段）──────────────────────────────────────────────────
    if score >= 80:
        label = "極度樂觀"
        icon = "🔥"
        advice = ""
        state_desc = "氣氛很熱"
    elif score >= 65:
        label = "偏多"
        icon = "📈"
        advice = ""
        state_desc = "氣氛偏熱"
    elif score >= 50:
        label = "中性"
        icon = "↔️"
        advice = ""
        state_desc = "氣氛中間偏熱"
    elif score >= 40:
        label = "中性"
        icon = "↔️"
        advice = ""
        state_desc = "氣氛中間偏冷"
    elif score >= 25:
        label = "偏空"
        icon = "📉"
        advice = ""
        state_desc = "氣氛偏冷"
    else:
        label = "極度恐慌"
        icon = "🔻"
        advice = ""
        state_desc = "氣氛很冷"

    # ── 具體原因句子（2-3 條）────────────────────────────────────────────
    reasons: list[str] = []
    taiex_pct = raw.get("taiex_pct")
    if taiex_pct is not None:
        if taiex_pct > 1.0:
            reasons.append(f"大盤強勢上漲 {taiex_pct:+.2f}%，多頭動能強勁")
        elif taiex_pct > 0.3:
            reasons.append(f"大盤小幅上漲 {taiex_pct:+.2f}%，市場氣氛偏多")
        elif taiex_pct < -1.0:
            reasons.append(f"大盤大跌 {taiex_pct:+.2f}%，空頭壓力沉重")
        elif taiex_pct < -0.3:
            reasons.append(f"大盤小幅下跌 {taiex_pct:+.2f}%，市場氣氛偏空")
        else:
            reasons.append(f"大盤漲跌幅 {taiex_pct:+.2f}%，整體方向不明")

    br = raw.get("breadth_ratio")
    if br is not None and len(reasons) < 3:
        up_cnt = raw.get("breadth_up", 0)
        dn_cnt = raw.get("breadth_down", 0)
        if br >= 0.65:
            reasons.append(f"市場廣度強健：上漲 {up_cnt} 家（{br*100:.0f}%），多頭擴散")
        elif br <= 0.35:
            reasons.append(f"市場廣度疲弱：下跌 {dn_cnt} 家（{(1-br)*100:.0f}%），空頭擴散")
        else:
            reasons.append(f"漲跌家數約略均衡：漲 {up_cnt} / 跌 {dn_cnt}")

    # ── 與前次比較 ────────────────────────────────────────────────────────
    vs_yesterday: str | None = None
    if old_score is not None:
        diff = score - old_score
        if old_date != session:
            since = f"{old_date[4:6]}/{old_date[6:]}" if old_date else "上次"      # 上次算的那天，不一定是前一個交易日
            if diff > 5:
                vs_yesterday = f"較 {since} 收盤 +{diff} 分，情緒明顯改善 📈"
            elif diff > 0:
                vs_yesterday = f"較 {since} 收盤 +{diff} 分，情緒小幅樂觀"
            elif diff < -5:
                vs_yesterday = f"較 {since} 收盤 {diff} 分，情緒明顯轉保守 📉"
            elif diff < 0:
                vs_yesterday = f"較 {since} 收盤 {diff} 分，情緒略趨保守"
            else:
                vs_yesterday = f"與 {since} 收盤持平"
        else:
            # 同日：與上次快取比較
            if abs(diff) >= 3:
                direction = "上升" if diff > 0 else "下降"
                vs_yesterday = f"較上次更新 {direction} {abs(diff)} 分"

    result = {
        "score":       score,
        "label":       label,
        "icon":        icon,
        "advice":      advice,
        "state_desc":  state_desc,
        "reasons":     reasons,
        "vs_yesterday": vs_yesterday,
        "factors":     factors,
        "parts":       parts,
        "session":     session,      # 這個分數是哪個交易日的
    }
    _cache = result
    _cache_ts = time.time()
    return result


def format_sentiment(data: dict) -> str:
    score = data["score"]
    bar_filled = round(score / 10)
    bar = "█" * bar_filled + "░" * (10 - bar_filled)

    lines = [
        f"📊 大盤情緒指數（{data['session'][4:6]}/{data['session'][6:]} 收盤）" if data.get("session") else "📊 大盤情緒指數",
        "─" * 22,
        f"{data['icon']} {data['label']}  {score}/100",
        f"[{bar}]",
        "",
        f"📌 {data.get('state_desc', data['label'])}",
    ]

    # 具體原因
    reasons = data.get("reasons", [])
    if reasons:
        lines.append("")
        lines.append("📋 判斷依據：")
        for r in reasons[:3]:
            lines.append(f"  · {r}")

    # 與前次/昨日比較
    vs = data.get("vs_yesterday")
    if vs:
        lines.append("")
        lines.append(f"🔄 {vs}")

    lines += ["", f"用到 {len(data.get('factors', {}))}/2 項資料（大盤漲跌、漲跌家數）", "只描述市場氣氛，準確度沒有驗證過，不是倉位建議"]
    return "\n".join(lines)
