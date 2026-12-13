"""Weekly Picks Service — 每週精選報告（週五收盤後推播）"""
from __future__ import annotations

import time
from datetime import datetime, date, timedelta
from loguru import logger
import asyncio

_cache: dict = {}
_cache_ts: float = 0.0
_TTL = 3600 * 8  # 8 小時（週五緩存到週末）

# 追蹤清單（廣泛）
_UNIVERSE = [
    ("2330", "台積電"),  ("2317", "鴻海"),   ("2454", "聯發科"),
    ("2382", "廣達"),    ("2308", "台達電"),  ("3008", "大立光"),
    ("2303", "聯電"),    ("2412", "中華電"),  ("6669", "緯穎"),
    ("3443", "創意"),    ("2379", "瑞昱"),    ("2357", "華碩"),
    ("2609", "陽明"),    ("2615", "萬海"),    ("2376", "技嘉"),
    ("2881", "富邦金"),  ("2882", "國泰金"),  ("2886", "兆豐金"),
    ("2337", "旺宏"),    ("3037", "欣興"),    ("4938", "和碩"),
    ("2345", "智邦"),    ("6505", "台塑化"),  ("1301", "台塑"),
    ("2002", "中鋼"),    ("1303", "南亞"),    ("2207", "和泰車"),
    ("5880", "合庫金"),  ("2884", "玉山金"),  ("0050", "台灣50"),
]


async def get_weekly_picks() -> dict:
    global _cache, _cache_ts
    now = time.time()
    today = date.today().isoformat()
    if _cache and _cache.get("week") == _get_week_key() and now - _cache_ts < _TTL:
        return _cache
    result = await _fetch_weekly_picks()
    _cache = result
    _cache_ts = now
    return result


def _get_week_key() -> str:
    today = date.today()
    mon = today - timedelta(days=today.weekday())
    return mon.isoformat()


async def _fetch_weekly_picks() -> dict:
    import httpx, asyncio

    async def fetch_stock_week(code: str, name: str):
        try:
            url = f"https://query1.finance.yahoo.com/v8/finance/chart/{code}.TW"
            async with httpx.AsyncClient(timeout=10) as c:
                r = await c.get(url, params={"interval": "1d", "range": "1mo"},
                                headers={"User-Agent": "Mozilla/5.0"})
            q = r.json()["chart"]["result"][0]["indicators"]["quote"][0]
            closes = [x for x in q.get("close", []) if x is not None]
            vols   = [x for x in q.get("volume", []) if x is not None]

            if len(closes) < 5:
                return None

            # 本週漲跌（取最近5日）
            week_ret = (closes[-1] - closes[-5]) / closes[-5] * 100 if closes[-5] else 0
            # 月均量
            vol_avg  = sum(vols) / len(vols) if vols else 1
            vol_week = sum(vols[-5:]) / 5 if len(vols) >= 5 else vol_avg
            vol_ratio = vol_week / vol_avg if vol_avg else 1

            # 動能評分
            momentum = week_ret * 0.6 + (vol_ratio - 1) * 10 * 0.4

            return {
                "code": code, "name": name,
                "price": round(closes[-1], 1),
                "week_ret": round(week_ret, 2),
                "vol_ratio": round(vol_ratio, 2),
                "momentum": round(momentum, 2),
            }
        except Exception as e:
            return None

    tasks   = [fetch_stock_week(c, n) for c, n in _UNIVERSE]
    results = await asyncio.gather(*tasks, return_exceptions=True)
    valid   = [r for r in results if isinstance(r, dict)]

    if not valid:
        return {"error": "無法取得本週市場資料"}

    # 本週最強（周漲幅最大）
    sorted_by_ret  = sorted(valid, key=lambda x: x["week_ret"], reverse=True)
    top3_picks     = sorted_by_ret[:3]

    # 黑馬股（動能高 + 成交量放大 + 漲幅正）
    dark_horses = sorted(
        [v for v in valid if v["week_ret"] > 3 and v["vol_ratio"] > 1.5],
        key=lambda x: x["momentum"], reverse=True
    )
    dark_horse = dark_horses[0] if dark_horses else None

    # 地雷股（跌最多）
    bottom3    = sorted(valid, key=lambda x: x["week_ret"])
    landmine   = bottom3[0] if bottom3 else None

    # 市場整體
    avg_ret    = sum(v["week_ret"] for v in valid) / len(valid)
    bull_count = sum(1 for v in valid if v["week_ret"] > 0)
    bear_count = sum(1 for v in valid if v["week_ret"] < 0)

    return {
        "week":         _get_week_key(),
        "date":         date.today().isoformat(),
        "top3_picks":   top3_picks,
        "dark_horse":   dark_horse,
        "landmine":     landmine,
        "avg_ret":      round(avg_ret, 2),
        "bull_count":   bull_count,
        "bear_count":   bear_count,
        "total":        len(valid),
        "updated_at":   datetime.now().strftime("%Y-%m-%d %H:%M"),
    }


def format_weekly_picks_report(data: dict) -> str:
    if data.get("error"):
        return f"❌ {data['error']}"

    top3    = data.get("top3_picks", [])
    horse   = data.get("dark_horse")
    mine    = data.get("landmine")
    avg_ret = data.get("avg_ret", 0)
    bull    = data.get("bull_count", 0)
    bear    = data.get("bear_count", 0)
    total   = data.get("total", 0)
    updated = data.get("updated_at", "")

    mkt_icon = "📈" if avg_ret >= 0 else "📉"
    lines = [
        "📋 本週精選週報",
        "─" * 32, "",
        f"市場總覽（{total} 檔）：{mkt_icon} 平均{avg_ret:+.1f}%",
        f"上漲 {bull} 檔 / 下跌 {bear} 檔",
        f"更新：{updated}",
        "",
        "🏆 追蹤清單本週漲幅前三名（只是漲最多，不是推薦）：",
        "",
    ]

    for i, s in enumerate(top3):
        icon = ["🥇", "🥈", "🥉"][i]
        lines += [
            f"  {icon} {s['name']}（{s['code']}）",
            f"     本週：{s['week_ret']:+.1f}%  量比：{s['vol_ratio']:.1f}x  現價：{s['price']:.1f}",
            "",
        ]

    if horse:
        lines += [
            "🐎 漲幅與量能都高：",
            f"  {horse['name']}（{horse['code']}）",
            f"  本週漲幅：{horse['week_ret']:+.1f}%  量比：{horse['vol_ratio']:.1f}x",
                        "",
        ]

    if mine:
        lines += [
            "💣 本週跌最多：",
            f"  {mine['name']}（{mine['code']}）",
            f"  本週跌幅：{mine['week_ret']:+.1f}%",
            "  需確認利空是否已充分反映，未確認前勿輕易接刀",
            "",
        ]

    lines += [
        "─" * 28,
        "📋 怎麼看",
        _gen_picks_verdict(data),
        "",
        "輸入 /screener 選股 | /index 台灣50 | /feargreed 恐慌指數",
    ]
    return "\n".join(lines)


def _gen_picks_verdict(data: dict) -> str:
    avg_ret = data.get("avg_ret", 0)
    bull    = data.get("bull_count", 0)
    bear    = data.get("bear_count", 0)
    top3    = data.get("top3_picks", [])

    return f"追蹤清單本週 {bull} 漲 {bear} 跌，平均 {avg_ret:+.1f}%。名單只按漲跌和成交量排序，沒有看基本面或法人。"


async def push_weekly_picks() -> bool:
    """每週五 15:30 推播精選週報給管理員"""
    import os
    from .line_push import push_line_messages
    admin_uid = os.getenv("ADMIN_LINE_UID", "")
    if not admin_uid:
        return False
    try:
        data   = await get_weekly_picks()
        report = format_weekly_picks_report(data)
        ok = await push_line_messages(
            admin_uid,
            [{"type": "text", "text": report[:4000]}],
            context="weekly_picks.push",
        )
        logger.info(f"[weekly_picks] pushed: {ok}")
        return ok
    except Exception as e:
        logger.error(f"[weekly_picks] push error: {e}")
        return False
