"""/today 用的精簡總覽（08:45 推播已改由 daily_judgement 負責）
整合：自選股重點 + 大盤情緒 + 今日重大事件
設計原則：LINE 一則可讀完，控制在 300 字以內
"""
from __future__ import annotations
from datetime import datetime, date
from loguru import logger

# 只有達到以下任一條件的股票才完整顯示，其餘只列代號+持平
_CHG_THRESHOLD  = 2.0   # 漲跌幅 >= 2%
_RSI_HIGH       = 70    # RSI 超買
_RSI_LOW        = 30    # RSI 超賣


def _is_notable(it: dict) -> bool:
    """判斷股票是否「有變化」，值得完整顯示"""
    chg = abs(it.get("change_pct", 0) or 0)
    rsi = it.get("rsi")
    if not it.get("price") or it.get("change_pct") is None:
        return True                     # 查不到報價不能算「持平」
    sl  = it.get("sl_triggered", False)
    tp  = it.get("tp_triggered", False)
    if sl or tp:
        return True
    if chg >= _CHG_THRESHOLD:
        return True
    if rsi is not None and (rsi >= _RSI_HIGH or rsi <= _RSI_LOW):
        return True
    return False


async def generate_compact_morning(uid: str) -> str:
    """生成單一使用者的精簡盤前摘要（< 300 字）"""
    today = datetime.now().strftime("%m/%d")
    parts: list[str] = [f"🌅 {today} 盤前摘要"]

    # ── 1. 自選股（有變化才完整顯示）────────────────────────────
    try:
        from .watchlist_monitor import scan_user_watchlist
        items = await scan_user_watchlist(uid)
        if items:
            parts.append("─" * 16)
            notable   = [it for it in items if _is_notable(it)]
            flat_codes = [it["code"] for it in items if not _is_notable(it)]

            for it in notable[:4]:
                price = it.get("price", 0)
                chg   = it.get("change_pct")
                if not price:
                    parts.append(f"❔ {it['code']}  查無報價")
                    continue
                day   = "" if it.get("is_today") else f" {(it.get('as_of') or '')[5:] or '日期不明'}收盤"
                rsi   = it.get("rsi")
                icon  = it.get("signal_icon", "📊")
                rsi_s = ""
                if rsi is not None:
                    if rsi >= _RSI_HIGH:
                        rsi_s = f" RSI{rsi:.0f}⚡"
                    elif rsi <= _RSI_LOW:
                        rsi_s = f" RSI{rsi:.0f}💧"
                    else:
                        rsi_s = f" RSI{rsi:.0f}"
                sl_s = " 🛑" if it.get("sl_triggered") else ""
                tp_s = " 🎯" if it.get("tp_triggered") else ""
                parts.append(
                    f"{icon} {it['code']}  "
                    f"{price:,.2f}" + ("(漲跌不明)" if chg is None else f"({chg:+.1f}%)") + f"{day}{rsi_s}{sl_s}{tp_s}"
                )

            if flat_codes:
                parts.append(f"⚪ 變動不大：{'、'.join(flat_codes)}")
    except Exception as e:
        logger.debug(f"[compact_morning] watchlist: {e}")

    # ── 2. 大盤情緒（一句話）────────────────────────────────────
    try:
        from .market_sentiment import get_sentiment_score
        data  = await get_sentiment_score()
        score = data.get("score") or data.get("total_score") or 0
        if score >= 70:
            mood = f"🟢 情緒 {score:.0f}/100 偏多"
        elif score >= 40:
            mood = f"⚪ 情緒 {score:.0f}/100 中性"
        else:
            mood = f"🔴 情緒 {score:.0f}/100 偏空"
        parts.append("─" * 16)
        parts.append(mood)
    except Exception as e:
        logger.debug(f"[compact_morning] sentiment: {e}")

    # ── 3. 今日重大事件（最多 2 件）──────────────────────────────
    events: list[str] = []
    try:
        from .dividend_service import fetch_upcoming_dividends
        divs = await fetch_upcoming_dividends(days_ahead=1)
        today_iso = date.today().isoformat()
        today_divs = [d for d in divs
                      if str(d.get("ex_date", "")).startswith(today_iso[:10])]
        if today_divs:
            codes = "、".join(str(d.get("code", "")) for d in today_divs[:3])
            events.append(f"💰 除息：{codes}")
    except Exception as e:
        pass

    try:
        from .conference_service import get_conferences
        confs = await get_conferences(days_ahead=1)
        if confs:
            name = confs[0].get("company_name") or confs[0].get("name", "")
            extra = f"等 {len(confs)} 場" if len(confs) > 1 else ""
            events.append(f"🏢 法說：{name}{extra}")
    except Exception as e:
        pass

    if events:
        parts.append("─" * 16)
        for ev in events[:2]:
            parts.append(ev)

    parts.append("─" * 16)
    parts.append("/today 完整 • /screen 選股 • /quiet 安靜模式")
    return "\n".join(parts)
