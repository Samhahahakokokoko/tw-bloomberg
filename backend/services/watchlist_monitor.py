"""Watchlist Monitor — 自選股每日掃描與日報推送"""
from __future__ import annotations

import httpx
from datetime import datetime, timedelta
from loguru import logger


async def _fetch_rsi(code: str) -> float | None:
    """取得個股 RSI(14)，失敗回傳 None"""
    try:
        from .twse_service import fetch_kline
        from ..services.health_service import _calc_rsi
        klines = await fetch_kline(code)
        if not klines or len(klines) < 15:
            return None
        closes = [float(k.get("close", 0) or 0) for k in klines if k.get("close")]
        if len(closes) < 15:
            return None
        return round(_calc_rsi(closes), 1)
    except Exception as e:
        logger.debug(f"[watchlist_monitor] RSI fetch failed for {code}: {e}")
        return None


async def scan_user_watchlist(uid: str) -> list[dict]:
    """掃描單一用戶的自選股，回傳分析結果列表"""
    import asyncio as _asyncio
    from ..models.database import AsyncSessionLocal
    from ..models.models import Watchlist
    from sqlalchemy import select
    from .twse_service import fetch_realtime_quote, fetch_trigger_quote

    async with AsyncSessionLocal() as db:
        r     = await db.execute(select(Watchlist).where(Watchlist.user_id == uid))
        items = r.scalars().all()

    if not items:
        return []

    # Fetch quotes and RSI for all stocks in parallel
    async def _fetch_quote_safe(code):
        try:
            live = await fetch_trigger_quote(code)
            if live:
                return code, {**live, "can_trigger": True}
            return code, await fetch_realtime_quote(code)      # 只拿來顯示，不觸發停損停利
        except Exception as e:
            return code, {}

    quote_results, rsi_results = await _asyncio.gather(
        _asyncio.gather(*[_fetch_quote_safe(item.stock_code) for item in items]),
        _asyncio.gather(*[_fetch_rsi(item.stock_code) for item in items]),
    )
    quotes = {c: q for c, q in quote_results}
    rsi_map = {item.stock_code: rsi for item, rsi in zip(items, rsi_results)}

    results = []
    for item in items:
        code  = item.stock_code
        q     = quotes.get(code) or {}
        price = q.get("price", 0) or 0
        chg   = q.get("change_pct") if price else None      # None = 不知道
        name  = item.stock_name or q.get("name", code) or code
        vol   = q.get("volume", 0) or 0
        rsi   = rsi_map.get(code)
        if isinstance(rsi, Exception):
            rsi = None

        today = str(q.get("as_of") or "")[:10] == (datetime.utcnow() + timedelta(hours=8)).strftime("%Y-%m-%d")
        target, stop = (item.target_price, item.stop_loss) if q.get("can_trigger") else (None, None)      # 停損停利只看今天的成交報價
        signal = _evaluate_signal(price, chg, vol, target, stop)

        results.append({
            "code":          code,
            "name":          name,
            "price":         price,
            "as_of":         str(q.get("as_of") or "")[:10],
            "is_today":      today,
            "change_pct":    chg,
            "rsi":           rsi,
            "signal":        signal["label"],
            "signal_icon":   signal["icon"],
            "detail":        signal["detail"],
            "sl_triggered":  bool(stop and price > 0 and price <= stop),
            "tp_triggered":  bool(target and price > 0 and price >= target),
        })

    return results


def _evaluate_signal(price: float, chg: float | None, vol: float,
                     target: float | None, stop: float | None) -> dict:
    """根據技術指標判斷訊號"""
    if not price:
        return {"label": "查無報價", "icon": "❔", "detail": "查無報價，不判斷"}
    if stop and price > 0 and price <= stop:
        return {"label": "低於停損", "icon": "🛑", "detail": f"低於停損 {stop:.1f}"}
    if target and price > 0 and price >= target:
        return {"label": "達到目標", "icon": "🎯", "detail": f"達到目標 {target:.1f}"}
    if chg is None:
        return {"label": "漲跌不明", "icon": "❔", "detail": "查不到前一日收盤"}
    if chg >= 3.0:
        return {"label": "強勢上攻", "icon": "🔥", "detail": f"漲幅 +{chg:.1f}%"}
    if chg <= -3.0:
        return {"label": "下跌注意", "icon": "⚠️", "detail": f"跌幅 {chg:.1f}%"}
    if chg >= 1.0:
        return {"label": "趨勢持續", "icon": "✅", "detail": f"+{chg:.1f}%"}
    if chg <= -1.0:
        return {"label": "量縮注意", "icon": "⚠️", "detail": f"{chg:.1f}%"}
    return {"label": "盤整觀察", "icon": "👁️", "detail": f"{chg:+.1f}%"}


def format_watchlist_report(uid: str, results: list[dict]) -> str:
    """格式化自選股日報文字（依漲跌幅排序）"""
    today = datetime.now().strftime("%m/%d")
    if not results:
        return f"👁️ 自選股日報 {today}\n\n尚未加入自選股\n輸入 /watch 代碼 加入"

    # 依漲跌幅由高到低排序，方便一眼看出今日強弱
    sorted_results = sorted(results, key=lambda r: r.get("change_pct", 0) or 0, reverse=True)
    up_cnt   = sum(1 for r in results if (r.get("change_pct") or 0) > 0)
    unknown  = sum(1 for r in results if r.get("change_pct") is None)
    down_cnt = sum(1 for r in results if (r.get("change_pct") or 0) < 0)

    lines = [
        f"👁️ 自選股日報 {today}（{len(results)} 檔）",
        (f"📈 上漲 {up_cnt}  📉 下跌 {down_cnt}" + (f"  漲跌不明 {unknown}" if unknown else "") + "  ─ 依漲跌排序") if unknown < len(results) else "目前查不到任何一檔的漲跌",
        "─" * 22,
    ]
    for r in sorted_results:
        price = r.get("price", 0)
        chg   = r.get("change_pct")
        rsi   = r.get("rsi")
        price_str = ("--" if not price else f"{price:,.2f}元" + ("（漲跌不明）" if chg is None else f" ({chg:+.1f}%)"))

        # RSI 標籤
        if rsi is not None:
            if rsi <= 30:
                rsi_str = f"  RSI:{rsi:.0f}（超賣）"
            elif rsi >= 70:
                rsi_str = f"  RSI:{rsi:.0f}（超買）"
            else:
                rsi_str = f"  RSI:{rsi:.0f}"
        else:
            rsi_str = "  RSI:--"

        status = "" if not price else "（今天）" if r["is_today"] else f"（{r['as_of'][5:].replace('-', '/')} 收盤）" if r["as_of"] else "（日期不明）"
        if r["sl_triggered"]:
            status += "  🛑低於停損"
        elif r["tp_triggered"]:
            status += "  🎯達到目標"

        lines.append(f"{r['signal_icon']} {r['code']} {r['name']}  {price_str}{rsi_str}{status}")
        lines.append(f"   └ {r['detail']}")
    return "\n".join(lines)


async def push_daily_watchlist_reports():
    """收盤後推送每個有自選股用戶的日報"""
    from ..models.database import AsyncSessionLocal, settings
    from ..models.models import Watchlist
    from sqlalchemy import select, distinct

    async with AsyncSessionLocal() as db:
        r    = await db.execute(select(distinct(Watchlist.user_id)))
        uids = [row[0] for row in r.fetchall() if row[0]]

    if not uids:
        logger.info("[watchlist_monitor] no watchlist users")
        return

    async with httpx.AsyncClient(timeout=30) as c:
        for uid in uids:
            try:
                results = await scan_user_watchlist(uid)
                if not results:
                    continue
                text = format_watchlist_report(uid, results)
                qr   = _build_watchlist_qr(results)
                from .line_push import push_line_messages
                await push_line_messages(
                    uid,
                    [{"type": "text", "text": text, "quickReply": qr}],
                    client=c,
                    context="watchlist_monitor",
                )
            except Exception as e:
                logger.warning(f"[watchlist_monitor] push failed uid={uid[:8]}: {e}")

    logger.info(f"[watchlist_monitor] pushed to {len(uids)} users")


def _build_watchlist_qr(results: list[dict]) -> dict:
    items = []
    # 加入個股分析按鈕（最多 3 檔，留空間給工具按鈕）
    for r in results[:3]:
        items.append({"type": "action", "action": {
            "type": "postback",
            "label": f"🔍{r['code']}",
            "data":  f"act=recommend_detail&code={r['code']}",
            "displayText": f"分析 {r['code']}",
        }})
    items.append({"type": "action", "action": {
        "type": "message", "label": "🌡️ 情緒指數", "text": "/sentiment",
    }})
    items.append({"type": "action", "action": {
        "type": "message", "label": "🔔 警報清單", "text": "/alerts",
    }})
    items.append({"type": "action", "action": {
        "type": "postback", "label": "💼 看庫存",
        "data": "act=portfolio_view", "displayText": "看庫存",
    }})
    return {"items": items[:13]}
