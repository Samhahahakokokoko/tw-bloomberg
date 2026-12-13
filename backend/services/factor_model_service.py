"""多因子評分：本益比、淨值比、ROE、法人都沒有接上，以前缺的一律當 50 分，已拿掉。"""
from ..utils.source_policy import no_data


async def get_factor_score(code: str) -> dict:
    no_data("多因子評分（本益比、淨值比、ROE、法人）")


def format_factor_report(data: dict) -> str:
    return ""
