"""
stock_favorites.py — 用戶自選股收藏管理

使用 JSON 檔案（per-user）儲存，路徑：<資料目錄>/favorites/{uid}.json
"""

from __future__ import annotations

import os
from datetime import datetime
from pathlib import Path
from typing import Optional

from backend.utils.data_dir import data_file, read_json, write_json

FAV_DIR = Path(os.getenv("FAV_DIR") or data_file("favorites"))

MAX_FAVORITES = 30


def _path(uid: str) -> Path:
    safe = uid.replace("/", "_").replace("\\", "_")
    return FAV_DIR / f"{safe}.json"


def _load(uid: str) -> dict:
    return read_json(_path(uid), {"stocks": []})


def _save(uid: str, data: dict) -> None:
    write_json(_path(uid), data)


def save_favorite(uid: str, stock_id: str, name: str = "") -> tuple[bool, str]:
    """
    新增一檔到收藏。
    回傳 (成功, 訊息)。
    """
    data = _load(uid)
    stocks = data["stocks"]
    existing = next((s for s in stocks if s["stock_id"] == stock_id), None)
    if existing:
        return False, f"{stock_id} {existing.get('name', '')} 已在收藏中"
    if len(stocks) >= MAX_FAVORITES:
        return False, f"收藏上限 {MAX_FAVORITES} 檔，請先移除部分"
    stocks.append({
        "stock_id": stock_id,
        "name":     name or stock_id,
        "added_at": datetime.now().strftime("%Y-%m-%d %H:%M"),
    })
    data["stocks"] = stocks
    _save(uid, data)
    return True, f"✅ {stock_id} {name} 已加入收藏"


def remove_favorite(uid: str, stock_id: str) -> tuple[bool, str]:
    """移除收藏。回傳 (成功, 訊息)。"""
    data  = _load(uid)
    before = len(data["stocks"])
    data["stocks"] = [s for s in data["stocks"] if s["stock_id"] != stock_id]
    if len(data["stocks"]) == before:
        return False, f"{stock_id} 不在收藏中"
    _save(uid, data)
    return True, f"🗑️ {stock_id} 已從收藏移除"


def get_favorites(uid: str) -> list[dict]:
    """回傳收藏列表 [{"stock_id": ..., "name": ..., "added_at": ...}]"""
    return _load(uid)["stocks"]


async def get_all_user_favorites() -> dict[str, list[str]]:
    """{uid: [代號]}：收藏檔加上自選股資料表"""
    from sqlalchemy import select
    from backend.models.database import AsyncSessionLocal
    from backend.models.models import Watchlist
    out = {p.stem: get_favorite_ids(p.stem) for p in FAV_DIR.glob("*.json")}
    async with AsyncSessionLocal() as db:
        for uid, code in (await db.execute(select(Watchlist.user_id, Watchlist.stock_code))).all():
            if uid and code not in out.setdefault(uid, []):
                out[uid].append(code)
    return {u: c for u, c in out.items() if c}


async def get_all_user_ids() -> list[str]:
    return sorted(await get_all_user_favorites())


def get_favorite_ids(uid: str) -> list[str]:
    return [s["stock_id"] for s in get_favorites(uid)]


def clear_favorites(uid: str) -> None:
    _save(uid, {"stocks": []})


def format_favorites_text(uid: str) -> str:
    favs = get_favorites(uid)
    if not favs:
        return "📭 收藏為空\n\n用 /save 代碼 加入收藏"
    lines = [f"⭐ 我的最愛（{len(favs)} 檔）", "─" * 20]
    for i, s in enumerate(favs, 1):
        lines.append(f"{i:2d}. {s['stock_id']}  {s.get('name', '')}  ({s.get('added_at', '')})")
    lines.append("\n/myfav report → 產生收藏選股圖\n/unsave 代碼  → 移除收藏")
    return "\n".join(lines)
