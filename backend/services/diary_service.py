"""AI 操盤日記服務 — 每日 21:00 推播或手動查詢"""
import os
from datetime import datetime
from loguru import logger
import asyncio


async def generate_diary(uid: str = "") -> str:
    """生成今日操盤日記，包含大盤、自選股、法人動向、明日建議。"""
    today = datetime.now().strftime("%Y/%m/%d")
    lines = [f"📔 {today} 操盤日記", "─" * 22, ""]

    # 1. 大盤數據
    market_idx = "N/A"
    market_chg_pct = None
    fresh, day = False, ""      # 今天的收盤到了沒
    from backend.services.report_screener import _iso_day, is_today
    sentiment_score = None      # 查不到就不給倉位建議
    sentiment_label = ""
    try:
        from backend.services.twse_service import fetch_market_overview
        ov = await fetch_market_overview()
        market_idx = f"{float(ov['value']):,.1f}"
        market_chg_pct = float(ov["change_pct"])
        day = _iso_day(ov.get("date"))
        fresh = is_today(day)
        sign = "+" if market_chg_pct >= 0 else ""
        lines.append(f"📈 大盤（{day or '日期不明'} 收盤）：{market_idx}  {sign}{market_chg_pct:.2f}%")
    except Exception as e:
        logger.debug(f"[diary] market overview error: {e}")
        lines.append("📈 大盤：資料取得失敗")

    # 2. 大盤情緒評分
    try:
        from backend.services.market_sentiment import get_sentiment_score
        sdata = await get_sentiment_score()
        sentiment_score = sdata["score"] if sdata.get("session") == day.replace("-", "") else None      # 情緒和大盤要同一天
        if sentiment_score is None:
            raise ValueError("sentiment from another session")
        sentiment_label = sdata.get("label", "")
        lines.append(f"🌡️ 市場情緒：{sentiment_score}/100（{sentiment_label}）")
    except Exception as e:
        logger.debug(f"[diary] sentiment error: {e}")

    lines.append("")

    # 3. 自選股表現（若有 uid）或全市場前3漲/跌
    try:
        if uid:
            from backend.models.database import AsyncSessionLocal
            from backend.models.models import Watchlist
            from sqlalchemy import select
            async with AsyncSessionLocal() as db:
                r = await db.execute(select(Watchlist).where(Watchlist.user_id == uid).limit(20))
                watches = r.scalars().all()
            watch_codes = [w.stock_code for w in watches]
        else:
            watch_codes = []

        if watch_codes:
            import asyncio
            from backend.services.twse_service import fetch_realtime_quote
            quotes = await asyncio.gather(
                *[fetch_realtime_quote(c) for c in watch_codes],
                return_exceptions=True,
            )
            perf = []
            for code, q in zip(watch_codes, quotes):
                if isinstance(q, Exception) or not q:
                    continue
                if q.get("change_pct") is None:
                    continue
                pct = float(q["change_pct"])
                name = q.get("name", code)
                perf.append((code, name, pct))
            perf.sort(key=lambda x: x[2], reverse=True)
            if perf:
                lines.append("📊 自選股表現（最近收盤）：")
                for code, name, pct in perf[:3]:
                    sign = "+" if pct >= 0 else ""
                    lines.append(f"  {code} {name}  {sign}{pct:.2f}%")
                lines.append("")
        else:
            # Fallback: top movers from rt_cache
            from backend.services.report_screener import _fetch_rt_cache, is_today
            prices = {c: v for c, v in (await _fetch_rt_cache()).get("prices", {}).items()
                      if len(c) == 4 and c.isdigit() and c[0] != "0" and is_today(v.get("date", ""))}      # 今天的普通股才叫今日強弱勢
            if prices:
                movers = sorted(
                    [(c, v) for c, v in prices.items() if "change_pct" in v],
                    key=lambda x: float(x[1].get("change_pct", 0) or 0),
                    reverse=True,
                )
                lines.append("🏆 今日強勢股：")
                for code, v in movers[:3]:
                    pct = float(v.get("change_pct", 0) or 0)
                    name = v.get("name", code)
                    lines.append(f"  {code} {name}  {pct:+.2f}%")
                lines.append("")
                lines.append("💔 今日弱勢股：")
                for code, v in reversed(movers[-3:]):
                    pct = float(v.get("change_pct", 0) or 0)
                    name = v.get("name", code)
                    lines.append(f"  {code} {name}  {pct:.2f}%")
                lines.append("")
    except Exception as e:
        logger.debug(f"[diary] watchlist/movers error: {e}")

    # 5. 明日操作建議
    lines.append("📌 明日重點：")
    if sentiment_score is None or not fresh:
        lines.append("  還沒有今天的收盤和市場情緒，不給倉位方向")
    elif sentiment_score >= 70:
        lines.append("  情緒偏多，可維持七~九成倉")
        lines.append("  注意強勢股是否有追高風險")
    elif sentiment_score >= 50:
        lines.append("  情緒中性偏多，維持五~七成倉")
        lines.append("  選擇外資買超個股佈局")
    elif sentiment_score >= 30:
        lines.append("  情緒偏空，控制倉位於五成以下")
        lines.append("  避免追漲，等待回測支撐再買")
    else:
        lines.append("  市場極度恐慌，建議三成倉或空手")
        lines.append("  等待恐慌消化後再考慮進場")

    lines.append("")

    # 6. AI 點評（若有 Anthropic API key）
    try:
        import anthropic as _anthropic
        api_key = os.getenv("ANTHROPIC_API_KEY", "")
        if api_key and fresh and sentiment_score is not None:
            client = _anthropic.AsyncAnthropic(api_key=api_key)
            prompt = (
                f"今日台股大盤漲跌{market_chg_pct:+.2f}%，"
                f"市場情緒{sentiment_score}/100（{sentiment_label}）。"
                "請用繁體中文給出2-3行今日台股操盤點評，簡潔直接。"
            )
            resp = await client.messages.create(
                model="claude-haiku-4-5-20251001",
                max_tokens=150,
                messages=[{"role": "user", "content": prompt}],
            )
            ai_text = resp.content[0].text.strip()
            lines.append("🤖 AI 點評：")
            lines.append(f"  {ai_text}")
    except Exception as e:
        logger.debug(f"[diary] AI comment error: {e}")

    return "\n".join(lines)
