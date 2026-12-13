"""聰明錢追蹤：沒有大單、分點、內部人申報的來源，以前是用漲跌猜的，已拿掉。"""
from ..utils.source_policy import no_data


async def get_smart_money(code: str) -> dict:
    no_data("大單、分點與內部人資料")


def format_smart_money_report(data: dict) -> str:
    return ""
