"""每日判斷：規則重播、休市日、缺資料時怎麼寫、年份不當股票代號、不補假資料。"""
import asyncio
from datetime import date, datetime, timedelta

import pytest

from backend.services import daily_judgement as dj
from backend.services import youtube_alpha_engine as yt
from backend.utils import data_dir


def bar(i, o, h, l, c):
    return dict(d=(date(2026, 1, 1) + timedelta(days=i)).isoformat(), o=o, h=h, l=l, c=c, v=1, f=1.0)


IDEA = dict(code="1", name="x", d=bar(0, 1, 1, 1, 1)["d"], close=95, trigger=100, stop=90, t1=110, t2=120)
BASE = bar(0, 95, 96, 94, 95)


def run(*rows):
    return dj.replay(IDEA, [BASE] + [bar(i + 1, *r) for i, r in enumerate(rows)])


def test_waits_for_a_close_above_the_trigger_not_a_touch():
    assert run((96, 105, 95, 99))["status"] == "watch"
    assert run((96, 105, 95, 101))["status"] == "armed"


def test_buys_the_next_open_and_stops_at_the_stop():
    r = run((96, 101, 95, 101), (102, 103, 89, 95))
    assert (r["status"], r["entry"], r["exit"]) == ("closed", 102, 90)
    assert r["ret"] == pytest.approx(90 / 102 - 1 - dj.COST)


def test_gap_below_the_stop_fills_at_the_open():
    assert run((96, 101, 95, 101), (102, 103, 99, 100), (85, 88, 84, 86))["exit"] == 85


def test_stop_wins_when_both_levels_are_hit_on_one_day():
    assert run((96, 101, 95, 101), (102, 125, 89, 110))["exit"] == 90


def test_first_target_moves_the_stop_to_the_entry_from_the_next_day():
    r = run((96, 101, 95, 101), (102, 111, 95, 108), (107, 108, 100, 101))
    assert r["exit"] == 102


def test_second_target_closes_the_trade():
    assert run((96, 101, 95, 101), (102, 121, 101, 118))["exit"] == 120


def test_locked_limit_down_cannot_be_sold():
    r = run((96, 101, 95, 101), (102, 103, 99, 100), (90, 90, 90, 90), (85, 86, 84, 85))
    assert r["exit"] == 85


def test_limit_up_open_is_not_bought_and_ideas_expire():
    assert run((96, 101, 95, 101), (110.6, 111, 110, 111))["status"] == "skipped"
    assert run(*[(95, 96, 94, 95)] * dj.PENDING_DAYS)["status"] == "expired"


def test_split_rescales_the_frozen_levels():
    half = [{**b, **{k: b[k] / 2 for k in "ohlc"}} for b in [BASE, bar(1, 96, 101, 95, 101), bar(2, 102, 103, 89, 95)]]
    r = dj.replay(IDEA, half)
    assert (r["entry"], r["exit"]) == (51, 45)


def test_time_limit_exits_at_the_close():
    r = run((96, 101, 95, 101), *[(102, 104, 100, 103)] * dj.HOLD_DAYS)
    assert r["status"] == "closed" and r["exit"] == 103


def test_unfinished_day_is_ignored_until_the_close():
    rows = [dict(d="2026-12-11"), dict(d="2026-12-14")]
    assert len(dj.completed(rows, datetime(2026, 12, 14, 9, 0))) == 1
    assert len(dj.completed(rows, datetime(2026, 12, 14, 15, 0))) == 2


def test_holidays(monkeypatch):
    async def fake(c, url, **kw):
        return [{"Date": "1160101", "Name": "開國紀念日"}, {"Date": "1160104", "Name": "國曆新年開始交易日"}]
    monkeypatch.setattr(dj, "_json", fake)
    open_ = lambda *d: asyncio.run(dj.is_trading_day(None, date(*d)))
    assert not open_(2027, 1, 1) and open_(2027, 1, 4) and not open_(2026, 12, 25) and not open_(2026, 12, 13) and open_(2026, 12, 14)


def test_no_order_is_suggested_without_a_qualified_strategy():
    assert dj.QUALIFIED_STRATEGIES == ()
    assert "今天不做新單" in dj.verdict(None)


def test_message_survives_every_source_failing(monkeypatch, tmp_path):
    monkeypatch.setattr(data_dir, "DATA_DIR", tmp_path)

    async def boom(*a, **k):
        raise RuntimeError("down")
    for f in ("overnight_text", "holdings_text", "analysts_text", "news_text"):
        monkeypatch.setattr(dj, f, boom)
    t = asyncio.run(dj.build_message("u"))
    assert "今天不做新單" in t and t.count("抓不到資料") == 4 and "今天還沒有資料" in t and "不保證獲利" in t


def test_failed_market_download_keeps_the_old_files(monkeypatch, tmp_path):
    monkeypatch.setattr(data_dir, "DATA_DIR", tmp_path)

    async def none(*a, **k):
        return []
    monkeypatch.setattr(dj, "index_bars", none)
    with pytest.raises(RuntimeError):
        asyncio.run(dj.run_scan())
    assert not list(tmp_path.iterdir())


@pytest.mark.parametrize("title,codes", [
    ("【無量崩跌】AI融資暴雷?！ 2026.12.11", []),
    ("【台股沒救了! 唯一解方是..】2026/12/11(直播)", []),
    ("重挫2065點還有救嗎？2026.12.11", []),
    ("2025 展望 台積電2330 與 3231", ["2330", "3231"]),
    ("大成鋼2027 轉強", ["2027"]),
    ("2027 展望", []),
])
def test_years_are_not_stock_codes(title, codes):
    assert yt.find_codes(title) == codes


def test_ai_answers_pass_the_same_filter():
    assert yt.clean_codes(["2026", 2330, "2330", "abc"], "台積電 2026.12.11") == ["2330"]


def test_no_invented_data_is_left():
    from quant.movers_engine import MoversEngine
    from quant.sector_rotation_engine import SectorRotationEngine
    assert MoversEngine().scan_mock(60) == [] and SectorRotationEngine().scan_mock() == []
    assert not hasattr(yt, "_mock_videos")


def test_feed_is_read_and_unescaped():
    x = "<entry><yt:videoId>abc</yt:videoId><title>A &amp; B</title><published>2026-12-11T11:00:00+00:00</published></entry>"
    v = dj.parse_feed(x)[0]
    assert (v["id"], v["title"]) == ("abc", "A & B") and v["at"].utcoffset() is not None


def test_scheduler_has_the_scan_and_both_pushes():
    from backend.utils import scheduler as s

    async def jobs():
        sch = s.start_scheduler()
        ids = {j.id for j in sch.get_jobs()}
        sch.shutdown(wait=False)
        return ids
    ids = asyncio.run(jobs())
    assert {"judgement_scan", "compact_morning", "closing_summary"} <= ids and "agent_c_decision" not in ids
