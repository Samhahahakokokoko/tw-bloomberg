"""融券追蹤：證交所主站不自動抓取，沒有融券餘額來源。以前的融券比是用股價和成交量編出來的，已拿掉。"""
from ..utils.source_policy import no_data


async def get_short_tracker() -> dict:
    no_data("融券餘額")


def format_short_report(data: dict) -> str:
    return ""
