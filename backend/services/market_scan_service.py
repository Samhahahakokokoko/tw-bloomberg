"""Market Scan Service — 全市場掃描（漲幅/成交量前10）"""
from __future__ import annotations

import time
from loguru import logger

from ..utils.source_policy import no_data
import asyncio

_cache: dict | None = None
_cache_ts: float = 0.0
_TTL = 300  # 5 min


async def run_market_scan() -> dict:
    """執行全市場掃描，回傳三大榜單"""
    global _cache, _cache_ts
    now = time.time()
    if _cache and _cache["markets"] == "上市＋上櫃" and now - _cache_ts < _TTL:      # 缺一個市場的結果不重複使用
        return _cache

    result = await _do_scan()
    _cache = result
    _cache_ts = now
    return result


async def _do_scan() -> dict:
    import asyncio

    try:
        from .twse_service import _raw_twse_daily_all, _raw_tpex_daily_all
        twse_raw, tpex_raw = await asyncio.gather(
            _raw_twse_daily_all(), _raw_tpex_daily_all(), return_exceptions=True
        )
        twse_list = twse_raw if isinstance(twse_raw, list) else []
        tpex_list = tpex_raw if isinstance(tpex_raw, list) else []
        all_raw = twse_list + tpex_list
    except Exception as e:
        logger.error(f"[market_scan] fetch raw all failed: {e}")
        all_raw = []

    if not all_raw:
        no_data("全市場掃描")

    def sf(v):
        try: return float(str(v).replace(",", ""))
        except (ValueError, TypeError): return 0.0

    from .report_screener import _iso_day
    from .twse_service import _change, lots
    day = max((_iso_day(s.get("Date")) for s in all_raw), default="")
    all_raw = [s for s in all_raw if _iso_day(s.get("Date")) == day]      # 只排同一天

    def calc_chg_pct(item):
        return _change(item.get("ClosingPrice") or item.get("Close"), item.get("Change")).get("change_pct")

    stocks_with_data = []
    for s in all_raw:
        code = str(s.get("Code") or s.get("SecuritiesCompanyCode") or s.get("code") or "").strip()
        name = str(s.get("Name") or s.get("CompanyName") or s.get("name") or code)
        if not code or len(code) != 4 or not code.isdigit():
            continue

        price   = sf(s.get("ClosingPrice") or s.get("Close") or s.get("close") or s.get("price") or 0)
        volume  = lots(s.get("TradeVolume") or s.get("TradingShares")).get("volume")
        chg_pct = calc_chg_pct(s)

        if price <= 0 or chg_pct is None or volume is None:
            continue

        stocks_with_data.append({
            "code":     code,
            "name":     name,
            "chg_pct":  chg_pct,
            "volume":   volume,
            "price":    price,
            "market":   "上櫃" if s.get("SecuritiesCompanyCode") else "上市",
        })

    if not stocks_with_data:
        no_data("全市場掃描")
    gainers = sorted(stocks_with_data, key=lambda x: x["chg_pct"], reverse=True)[:10]
    by_vol  = sorted(stocks_with_data, key=lambda x: x["volume"], reverse=True)[:10]


    return {
        "gainers": gainers,
        "volume":  by_vol,
        "date":    day,
        "markets": "＋".join(m for m in ("上市", "上櫃") if any(s["market"] == m for s in stocks_with_data)),      # 只算真的排進來的
        "ts":      time.strftime("%H:%M"),
    }


def _parse_int(v) -> int:
    try: return int(str(v).replace(",", ""))
    except (ValueError, TypeError): return 0


def format_scan_report(data: dict) -> str:
    lines = [f"🔍 市場掃描（{data.get('date') or '日期不明'} 收盤，{data.get('markets') or '市場不明'}）", "─" * 30]

    lines += ["", "🚀 漲幅前10名"]
    for i, s in enumerate(data.get("gainers", []), 1):
        lines.append(f"  {i:2}. {s['code']} {s['name'][:5]:<5}  {s['chg_pct']:+.2f}%  ${s['price']:,.0f}")

    lines += ["", "💥 成交量前10名"]
    for i, s in enumerate(data.get("volume", []), 1):
        lines.append(f"  {i:2}. {s['code']} {s['name'][:5]:<5}  {s['volume']:,}張  {s['chg_pct']:+.1f}%")

    lines += ["", "🏦 外資買超：目前沒有可用的資料來源"]

    return "\n".join(lines)


async def push_scan_to_admin() -> None:
    """排程推播給管理員"""
    import os
    try:
        data = await run_market_scan()
        text = format_scan_report(data)
        admin_uid = os.getenv("ADMIN_LINE_UID", "")
        if not admin_uid:
            return
        from .line_push import push_line_messages
        await push_line_messages(admin_uid, [{"type": "text", "text": text[:4800]}])
        logger.info("[market_scan] pushed to admin")
    except Exception as e:
        logger.error(f"[market_scan] push failed: {e}")


async def push_scan_to_subscribers() -> None:
    """推播給訂閱用戶"""
    try:
        data = await run_market_scan()
        from .report_screener import is_today
        if not is_today(data["date"]) or data["markets"] != "上市＋上櫃":      # 兩個市場今天的收盤都到齊才推
            logger.info(f"[market_scan] not pushed: {data['date']} {data['markets']}")
            return
        text = format_scan_report(data)

        from ..models.database import AsyncSessionLocal
        from sqlalchemy import select
        try:
            from ..models.models import Subscriber
            async with AsyncSessionLocal() as db:
                result = await db.execute(select(Subscriber))
                subs = result.scalars().all()
            uids = [s.line_user_id for s in subs]
        except Exception as e:
            uids = []

        if not uids:
            await push_scan_to_admin()
            return

        from .line_push import push_line_messages
        for uid in uids[:50]:
            try:
                await push_line_messages(uid, [{"type": "text", "text": text[:4800]}])
            except Exception as e:
                pass
        logger.info(f"[market_scan] pushed to {len(uids)} subscribers")
    except Exception as e:
        logger.error(f"[market_scan] push_subscribers failed: {e}")
