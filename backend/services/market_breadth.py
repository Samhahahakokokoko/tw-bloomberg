"""Market Breadth Engine — 市場廣度監控

指標：
  - 上漲/下跌家數比
  - 跌停家數
  - 強勢股佔比（RS > 1 的比例）
  - 廣度警告：八成以上股票下跌
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from loguru import logger

from ..utils.source_policy import NoRealData, no_data


@dataclass
class BreadthSnapshot:
    date:           str
    advances:       int   = 0     # 上漲家數
    declines:       int   = 0     # 下跌家數
    unchanged:      int   = 0     # 平盤家數
    limit_down:     int   = 0     # 跌停家數
    strong_pct:     float = 0.0   # 強勢股佔比 %（change > 0）
    breadth_score:  float = 50.0  # 綜合廣度評分 0~100
    warning:        bool  = False # 廣度惡化警告
    markets:       str = ""

    @property
    def advance_decline_ratio(self) -> float:
        total = self.advances + self.declines
        return self.advances / max(total, 1)

    def summary_text(self) -> str:
        arrow = "▲" if self.advance_decline_ratio >= 0.5 else "▼"
        warn  = "  ⚠️ 廣度惡化" if self.warning else ""
        return (
            f"📊 市場廣度{warn}（{self.date} 收盤，{self.markets}）\n"
            f"  上漲 {self.advances} / 下跌 {self.declines}（成交 200 張以上）\n"
            f"  強勢股佔比 {self.strong_pct:.0f}%\n"
            f"  廣度評分 {self.breadth_score:.0f}/100"
        )


async def calculate_breadth() -> BreadthSnapshot:
    """
    用證交所與櫃買中心的收盤計算，只算成交 200 張以上的普通股。
    """
    snap = BreadthSnapshot(date=datetime.now().strftime("%Y-%m-%d"))
    try:
        from .report_screener import _fetch_rt_cache, _market_rows
        cache = await _fetch_rt_cache()
        prices = cache.get("prices", {})
        snap.date = max((p.get("date") or "" for p in prices.values()), default="")
        # 兩個市場更新時間不同，只算同一天的
        rows = _market_rows({**cache, "prices": {k: p for k, p in prices.items() if p.get("date") == snap.date}}, 5000) if snap.date else []
        snap.markets = "＋".join(sorted({prices[r.stock_id].get("market", "") for r in rows}))
        if not rows:
            no_data("市場廣度")

        advances   = sum(1 for r in rows if r.change_pct > 0)
        declines   = sum(1 for r in rows if r.change_pct < 0)
        unchanged  = len(rows) - advances - declines
        limit_down = sum(1 for r in rows if r.change_pct <= -9.5)
        strong     = sum(1 for r in rows if r.change_pct > 1.0)

        total      = len(rows)
        strong_pct = strong / max(total, 1) * 100

        # 廣度評分（0~100）
        ad_score  = (advances / max(advances + declines, 1)) * 60
        str_score = min(strong_pct, 60) / 60 * 40
        score     = ad_score + str_score

        snap.advances      = advances
        snap.declines      = declines
        snap.unchanged     = unchanged
        snap.limit_down    = limit_down
        snap.strong_pct    = round(strong_pct, 1)
        snap.breadth_score = round(score, 1)
        snap.warning       = advances / max(advances + declines, 1) < 0.2      # 全市場八成下跌

    except NoRealData:
        raise
    except Exception as e:
        logger.warning(f"[market_breadth] calculate failed: {e}")
        no_data("市場廣度")

    return snap


async def push_breadth_warning(snap: BreadthSnapshot):
    """廣度惡化時推送警告給訂閱者"""
    if not snap.warning:
        return

    from ..models.database import AsyncSessionLocal, settings
    from ..models.models import Subscriber
    from sqlalchemy import select
    import httpx

    async with AsyncSessionLocal() as db:
        r    = await db.execute(select(Subscriber).where(Subscriber.subscribed_morning == True))
        subs = r.scalars().all()

    if not subs:
        return

    text = (
        f"⚠️ 市場廣度警告（{snap.date} 收盤）\n\n"
        f"上漲 {snap.advances} 家、下跌 {snap.declines} 家\n"
        f"廣度評分：{snap.breadth_score:.0f}/100\n\n"
        "建議：市場轉弱，考慮降低倉位\n"
        "操作：優先保護獲利部位"
    )
    qr = {"items": [
        {"type": "action", "action": {
            "type": "postback", "label": "💼 看庫存",
            "data": "act=portfolio_view", "displayText": "看庫存",
        }},
        {"type": "action", "action": {
            "type": "postback", "label": "📊 大盤行情",
            "data": "act=market_card", "displayText": "大盤行情",
        }},
    ]}

    from .line_push import push_line_messages

    async with httpx.AsyncClient(timeout=20) as c:
        for sub in subs:
            await push_line_messages(
                sub.line_user_id,
                [{"type": "text", "text": text, "quickReply": qr}],
                client=c,
                context="market_breadth",
            )

    logger.info(f"[market_breadth] warning pushed to {len(subs)} subscribers")


async def run_breadth_check():
    """排程入口：計算廣度 + 必要時推送警告"""
    try:
        snap = await calculate_breadth()
        logger.info(
            f"[market_breadth] advances={snap.advances} declines={snap.declines}"
            f" strong={snap.strong_pct:.0f}% score={snap.breadth_score:.0f}"
            f" warning={snap.warning}"
        )
        from .report_screener import is_today
        if snap.warning and is_today(snap.date) and snap.markets == "上市＋上櫃":      # 昨天的、或只有一個市場的，都不當成今天全市場的警告
            await push_breadth_warning(snap)
    except Exception as e:
        logger.error(f"[market_breadth] run failed: {e}")
