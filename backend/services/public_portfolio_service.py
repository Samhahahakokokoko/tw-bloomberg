"""Public Portfolio & Strategy Marketplace"""
from __future__ import annotations

from datetime import datetime
from loguru import logger

from ..utils.source_policy import no_data
from sqlalchemy import select, desc


# ── 公開投組 ──────────────────────────────────────────────────────────────────

async def set_public(uid: str, is_public: bool, display_name: str = "") -> str:
    """設定用戶投組是否公開"""
    from ..models.database import AsyncSessionLocal
    from ..models.models import PublicPortfolio

    async with AsyncSessionLocal() as db:
        r    = await db.execute(select(PublicPortfolio).where(PublicPortfolio.user_id == uid))
        rec  = r.scalar_one_or_none()
        if rec is None:
            rec = PublicPortfolio(user_id=uid, display_name=display_name or uid[:8])
            db.add(rec)
        rec.is_public  = is_public
        rec.updated_at = datetime.utcnow()
        if display_name:
            rec.display_name = display_name
        await db.commit()

    return "公開" if is_public else "私人"


async def get_top_portfolios(limit: int = 10) -> list[dict]:
    """原本的報酬率與勝率是換算出來的假數字，已移除。"""
    no_data("投組週報酬")


def format_top_portfolios(items: list[dict]) -> str:
    if not items:
        return "🏆 績效排行榜\n\n目前沒有公開投組\n輸入 /public on 公開你的投組"

    medals = ["🥇", "🥈", "🥉"] + ["🎖️"] * 20
    lines  = ["🏆 本週投組績效排行", "─" * 18]
    for item in items[:8]:
        sign = "+" if item["weekly"] >= 0 else ""
        lines.append(
            f"{medals[item['rank']-1]} {item['name']}：{sign}{item['weekly']:.1f}%"
            f"（{item['style']}）"
        )
    lines += ["", "[查看冠軍持股] /copy @用戶名稱複製策略"]
    return "\n".join(lines)


async def update_weekly_returns():
    """原本的報酬率與勝率是換算出來的假數字，已移除。"""
    logger.info("[public_portfolio] weekly return has no real source, skipped")


# ── 策略市集 ──────────────────────────────────────────────────────────────────

async def publish_strategy(uid: str, name: str, screen_type: str = "momentum") -> dict:
    """原本的報酬率與勝率是換算出來的假數字，已移除。"""
    no_data("策略的真實績效")


async def get_strategy_list(limit: int = 10) -> list[dict]:
    """原本的報酬率與勝率是換算出來的假數字，已移除。"""
    no_data("策略的真實績效")


def format_strategy_list(items: list[dict]) -> str:
    if not items:
        return "📈 策略市集\n\n目前沒有公開策略\n輸入 /strategy publish [名稱] 上架你的策略"

    medals = ["🥇", "🥈", "🥉"] + ["📊"] * 20
    lines  = ["📈 策略排行榜", "─" * 18]
    for i, s in enumerate(items[:5]):
        ret  = s["return_3m"] * 100
        sign = "+" if ret >= 0 else ""
        lines.append(
            f"{medals[i]} {s['name']}：{sign}{ret:.1f}%  "
            f"勝率{s['win_rate']*100:.0f}%  "
            f"回撤{s['drawdown']*100:.1f}%"
        )
    lines += ["", "[訂閱] /strategy subscribe [ID]  [上架] /strategy publish [名稱]"]
    return "\n".join(lines)
