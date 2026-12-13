"""AI Feed — 每日 08:30 智能市場簡報（Flex Message + Quick Reply）"""
from __future__ import annotations

import os
from datetime import datetime
from typing import Optional

import httpx
from loguru import logger

from .twse_service import fetch_market_overview


async def generate_ai_feed() -> dict:
    """
    組合 AI Feed 資料。
    回傳 dict 包含所有欄位；失敗欄位使用安全預設值。
    """
    today = datetime.now().strftime("%m/%d")
    data: dict = {
        "date":          today,
        "top_stocks":    [],
        "risk_warning":  "",
    }

    try:
        ov = await fetch_market_overview()
        if ov:
            from .report_screener import _iso_day
            chg = ov.get("change", 0) or 0
            pct = ov.get("change_pct", 0) or 0
            data["index_day"]    = _iso_day(ov.get("date"))
            data["index_value"]  = ov.get("value", 0)
            data["index_change"] = chg
            data["index_pct"]    = pct
            # 大盤情緒估算
            if pct >= 1.0:
                data["market_bias"] = "偏多"
            elif pct <= -1.0:
                data["market_bias"] = "偏空"
            else:
                data["market_bias"] = "中性"
    except Exception as e:
        logger.warning(f"[ai_feed] market_overview failed: {e}")

    try:
        from .report_screener import momentum_screener
        rows = momentum_screener(10)
        if rows:
            top = rows[:2]
            data["top_stocks"] = [
                {"code": r.stock_id, "name": r.name, "change_pct": r.change_pct}
                for r in top
            ]
    except Exception as e:
        logger.warning(f"[ai_feed] screener failed: {e}")

    return data


def build_ai_feed_text(data: dict) -> str:
    """把 AI Feed 資料轉成 LINE 文字訊息"""
    today = data.get("date", datetime.now().strftime("%m/%d"))
    lines = [f"🌅 市場簡報  {today}", "─" * 22]

    # 最強個股
    top = data.get("top_stocks", [])
    if top:
        parts = []
        for s in top[:2]:
            sign = "+" if s["change_pct"] >= 0 else ""
            parts.append(f"{s['code']} {sign}{s['change_pct']:.1f}%")
        lines.append(f"🔥 最強個股：{' / '.join(parts)}")

    # 風險警告
    risk = data.get("risk_warning", "")
    if risk:
        lines.append(f"⚠️ 風險警告：{risk}")

    if data.get("market_bias"):
        lines.append(f"📰 大盤：{data['market_bias']}（{data.get('index_day') or '日期不明'} 收盤 {data['index_value']:,.2f}，{data['index_pct']:+.2f}%）")

    return "\n".join(lines) if len(lines) > 2 else ""


def build_ai_feed_qr() -> dict:
    """AI Feed Quick Reply 按鈕"""
    return {"items": [
        {"type": "action", "action": {"type": "postback",
         "label": "📊 查看選股", "data": "act=screener_qr",
         "displayText": "查看選股"}},
        {"type": "action", "action": {"type": "postback",
         "label": "💼 看庫存",  "data": "act=portfolio_view",
         "displayText": "看庫存"}},
        {"type": "action", "action": {"type": "postback",
         "label": "🤖 AI分析", "data": "act=ai_menu",
         "displayText": "AI分析"}},
        {"type": "action", "action": {"type": "postback",
         "label": "📈 大盤行情", "data": "act=market_card",
         "displayText": "大盤行情"}},
    ]}


async def push_ai_feed():
    """推送 AI Feed 給所有訂閱早報的用戶"""
    from ..models.database import AsyncSessionLocal, settings
    from ..models.models import Subscriber
    from sqlalchemy import select

    async with AsyncSessionLocal() as db:
        r    = await db.execute(select(Subscriber).where(Subscriber.subscribed_morning == True))
        subs = r.scalars().all()

    if not subs:
        logger.info("[ai_feed] no subscribers")
        return

    data = await generate_ai_feed()
    text = build_ai_feed_text(data)
    if not text:
        logger.info("[ai_feed] no data, nothing sent")
        return
    qr   = build_ai_feed_qr()

    message = {
        "type": "text",
        "text": text,
        "quickReply": qr,
    }

    uids    = [s.line_user_id for s in subs]
    from .line_push import push_line_messages

    async with httpx.AsyncClient(timeout=20) as c:
        for uid in uids:
            await push_line_messages(uid, [message], client=c, context="ai_feed")

    logger.info(f"[ai_feed] pushed to {len(uids)} subscribers")
