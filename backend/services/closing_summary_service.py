"""收盤總結 — 15:00 推播
整合：自選股今日表現 + 模擬觀察股 + 明日注意事項
設計原則：LINE 一則可讀完
"""
from __future__ import annotations
from datetime import datetime, date, timedelta
from loguru import logger


async def generate_closing_summary(uid: str) -> str:
    """生成單一使用者的收盤總結"""
    today = datetime.now().strftime("%m/%d")
    parts: list[str] = [f"📉 {today} 收盤總結"]

    # ── 1. 自選股今日表現 ──────────────────────────────────────────
    try:
        from .watchlist_monitor import scan_user_watchlist
        items = await scan_user_watchlist(uid)
        if items:
            parts.append("─" * 16)
            parts.append("📊 自選股表現")
            for it in items[:5]:
                chg   = it.get("change_pct")
                price = it.get("price", 0)
                if not price:
                    parts.append(f"❔ {it['code']} {it['name']}  查無報價")
                    continue
                day   = "" if it["is_today"] else f"（{it['as_of'][5:] or '日期不明'} 收盤）"
                icon  = "❔" if chg is None else "🔴" if chg <= -2 else ("🟠" if chg < 0 else ("🟢" if chg >= 2 else "⚪"))
                sl    = " 🛑低於停損" if it.get("sl_triggered") else ""
                tp    = " 🎯達到目標" if it.get("tp_triggered") else ""
                parts.append(
                    f"{icon} {it['code']} {it['name']}  "
                    f"{price:,.2f}元" + ("（漲跌不明）" if chg is None else f"({chg:+.1f}%)") + f"{day}{sl}{tp}"
                )
    except Exception as e:
        logger.debug(f"[closing_summary] watchlist: {e}")

    try:
        from .daily_judgement import closing_lines
        lines = await closing_lines()
        if lines:
            parts += ["─" * 16, lines]
    except Exception as e:
        logger.warning(f"[closing_summary] watch list: {e}")
        parts += ["─" * 16, "👀 模擬觀察股：今天抓不到資料"]

    # ── 3. 明日注意事項 ────────────────────────────────────────────
    tomorrow_notes: list[str] = []
    tomorrow = (date.today() + timedelta(days=1)).isoformat()
    try:
        from .dividend_service import fetch_upcoming_dividends
        divs = await fetch_upcoming_dividends(days_ahead=2)
        tmr_divs = [d for d in divs if str(d.get("ex_date", "")).startswith(tomorrow[:10])]
        if tmr_divs:
            names = "、".join(f"{d.get('code','')} {d.get('name','')}" for d in tmr_divs[:3])
            tomorrow_notes.append(f"💰 除息：{names}")
    except Exception as e:
        pass

    try:
        from .conference_service import get_conferences
        confs = await get_conferences(days_ahead=2)
        tmr_confs = [c for c in confs if str(c.get("date", "")).startswith(tomorrow[:10])]
        if tmr_confs:
            names = "、".join(c.get("company_name") or c.get("name", "") for c in tmr_confs[:2])
            tomorrow_notes.append(f"🏢 法說：{names}")
    except Exception as e:
        pass

    try:
        from .earnings_service import check_and_push_reminders
        # just check for upcoming earnings, don't push here
        pass
    except Exception as e:
        pass

    if tomorrow_notes:
        parts.append("─" * 16)
        parts.append("📌 明日注意")
        for note in tomorrow_notes[:2]:
            parts.append(note)

    parts.append("─" * 16)
    parts.append("/today 查今日狀態 • /p 庫存 • /risk 風控")
    return "\n".join(parts)


async def push_closing_summary_all() -> None:
    """15:00 推播收盤總結給所有訂閱者（安靜模式時跳過）"""
    from .notify_config import is_quiet_mode
    if is_quiet_mode():
        logger.info("[closing_summary] 安靜模式中，跳過推播")
        return
    import httpx
    from .daily_judgement import fit, is_trading_day, now_tpe
    async with httpx.AsyncClient(timeout=20) as c:
        if await is_trading_day(c, now_tpe().date()) is False:
            logger.info("[closing_summary] 今天休市，跳過推播")
            return
    from ..models.database import AsyncSessionLocal
    from ..models.models import Subscriber
    from sqlalchemy import select
    from .line_push import push_line_messages

    try:
        async with AsyncSessionLocal() as db:
            r    = await db.execute(select(Subscriber).where(Subscriber.subscribed_morning == True))
            subs = r.scalars().all()
    except Exception as e:
        logger.error(f"[closing_summary] DB query failed: {e}")
        return

    if not subs:
        return

    qr = {"items": [
        {"type": "action", "action": {"type": "message", "label": "📊 今日總覽", "text": "/today"}},
        {"type": "action", "action": {"type": "message", "label": "💼 我的庫存", "text": "/p"}},
        {"type": "action", "action": {"type": "message", "label": "🔍 選股",   "text": "/screen"}},
    ]}

    sent = 0
    async with httpx.AsyncClient(timeout=30) as c:
        for sub in subs:
            try:
                text = await generate_closing_summary(sub.line_user_id)
                sent += await push_line_messages(
                    sub.line_user_id,
                    [{"type": "text", "text": fit([text], "模擬與統計資料，不是投資建議"), "quickReply": qr}],
                    client=c, context="closing_summary",
                )
            except Exception as e:
                logger.warning(f"[closing_summary] push failed {sub.line_user_id[:8]}: {e}")

    logger.info(f"[closing_summary] 送達 LINE {sent}/{len(subs)} 位訂閱者")
