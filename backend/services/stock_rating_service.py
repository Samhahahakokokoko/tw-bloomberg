"""股票評級：需要的法人、本益比、新聞都沒有接上，以前缺的一律當 50 分，已拿掉。"""
from ..utils.source_policy import no_data


async def get_stock_rating(code: str) -> dict:
    no_data("股票評級（法人、本益比、新聞）")


async def update_watchlist_ratings(uid: str) -> list[dict]:
    return []


def format_rating_report(data: dict) -> str:
    return ""
