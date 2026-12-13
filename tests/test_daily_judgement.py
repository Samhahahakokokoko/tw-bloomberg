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
    assert run((96, 101, 95, 101), (111, 111, 110, 111))["status"] == "skipped"
    assert run(*[(95, 96, 94, 95)] * dj.PENDING_DAYS)["status"] == "expired"


def test_split_keeps_the_trade_and_rescales_what_is_shown():
    rows = [BASE, bar(1, 96, 101, 95, 101), bar(2, 102, 103, 89, 95)]
    half = [{**b, **{k: b[k] / 2 for k in "ohlc"}} for b in rows]
    a, b = dj.replay(IDEA, rows), dj.replay(IDEA, half)
    assert (b["entry"], b["exit"], b["ret"]) == (a["entry"], a["exit"], a["ret"]) and b["scale"] == pytest.approx(0.5)


def test_cash_dividend_is_not_a_loss_and_does_not_hit_the_stop():
    # 除息 10 元：102 → 92 開，還原後沒有跌；股價 89 低於凍結停損 90，但還原後約 98.7
    f = 92 / 102
    rows = [{**BASE, "f": f}, {**bar(1, 96, 101, 95, 101), "f": f}, {**bar(2, 102, 103, 99, 102), "f": f}, bar(3, 92, 93, 89, 92)]
    r = dj.replay(IDEA, rows)
    assert r["status"] == "open" and r["ret"] == pytest.approx(-dj.COST) and r["scale"] == pytest.approx(f)


def test_a_missing_session_freezes_the_idea_instead_of_using_a_later_day():
    days = [bar(i, 1, 1, 1, 1)["d"] for i in range(4)]
    bars = [BASE, bar(1, 96, 101, 95, 101), bar(3, 102, 103, 89, 95)]
    r = dj.replay(IDEA, bars, days)
    assert r["status"] == "armed" and r["gap"]
    full = dj.replay(IDEA, bars[:2] + [bar(2, 102, 103, 99, 100)] + bars[2:], days)
    assert full["status"] == "closed" and "gap" not in full


def test_open_beyond_the_second_target_fills_before_a_later_stop():
    r = run((96, 101, 95, 101), (102, 111, 101, 110), (120, 121, 101, 103))
    assert r["exit"] == 120


def test_exchange_limits_use_ticks_not_a_flat_percentage():
    assert dj.limits(101) == (pytest.approx(111), pytest.approx(90.9))
    assert dj.limits(33.35) == (pytest.approx(36.65), pytest.approx(30.05))
    p = bar(0, 1, 1, 1, 100)
    assert not dj.limit_up_open(p, bar(1, 109.6, 110, 109, 110)) and not dj.limit_up_open(p, bar(1, 109.5, 110, 109, 110))
    assert dj.limit_up_open(p, bar(1, 110, 110, 109, 110))


def test_locked_limit_down_on_the_last_day_is_sold_on_the_next_tradable_day():
    hold = [(102, 104, 99.5, 100)] * (dj.HOLD_DAYS - 1)
    idea = {**IDEA, "stop": 80}
    rows = [BASE] + [bar(i + 1, *r) for i, r in enumerate([(96, 101, 95, 101), *hold, (90, 90, 90, 90), (88, 89, 87, 88.5)])]
    assert dj.replay(idea, rows[:-1])["status"] == "open"
    r = dj.replay(idea, rows)
    assert r["status"] == "closed" and r["exit"] == 88.5


def test_benchmark_average_uses_the_same_trades():
    st = lambda ret, b: {"state": {"status": "closed", "ret": ret, "bench": b}}
    s = dj.paper_stats([st(.30, None), st(-.10, .05)])
    assert (s["pairs"], s["pair_avg"], s["bench"]) == (1, -.10, .05) and "1 筆：策略 -10.0%，0050 +5.0%" in dj.paper_text([st(.30, None), st(-.10, .05)])


def test_time_limit_exits_at_the_close():
    r = run((96, 101, 95, 101), *[(102, 104, 100, 103)] * dj.HOLD_DAYS)
    assert r["status"] == "closed" and r["exit"] == 103


def test_unfinished_day_is_ignored_until_the_close():
    rows = [dict(d="2026-12-11"), dict(d="2026-12-14")]
    assert len(dj.completed(rows, datetime(2026, 12, 14, 9, 0))) == 1
    assert len(dj.completed(rows, datetime(2026, 12, 14, 15, 0))) == 2


def test_holidays(monkeypatch, tmp_path):
    monkeypatch.setattr(data_dir, "DATA_DIR", tmp_path)
    async def fake(c, url, **kw):
        return [{"Date": "1160101", "Name": "開國紀念日"}, {"Date": "1160104", "Name": "國曆新年開始交易日"}]
    monkeypatch.setattr(dj, "_json", fake)
    open_ = lambda *d: asyncio.run(dj.is_trading_day(None, date(*d)))
    assert not open_(2027, 1, 1) and open_(2027, 1, 4) and not open_(2026, 12, 25) and not open_(2026, 12, 13) and open_(2026, 12, 14)


    assert open_(2028, 1, 4) is None
    cal = asyncio.run(dj.closed_days(None))
    assert dj.last_session(datetime(2026, 12, 28, 7, 40), cal) == "2026-12-24"
    assert dj.last_session(datetime(2026, 12, 14, 15, 0), cal) == "2026-12-14"

    async def down(*a, **k):
        raise RuntimeError("down")
    monkeypatch.setattr(dj, "_json", down)
    assert not open_(2027, 1, 1)          # 用上次存的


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


def test_long_message_keeps_the_disclaimer():
    t = dj.fit(["頭", "👀" * 2000, "尾" * 3000], "不保證獲利")
    one = dj.fit(["👀" * 5000], "聲明")
    assert dj._units(one) <= 4900 and one.endswith("聲明")
    assert dj._units(t) <= 4900 and t.startswith("頭") and t.endswith("不保證獲利") and "沒列出" in t and "尾" not in t


def test_damaged_paper_account_is_not_shown_as_a_new_one(monkeypatch, tmp_path):
    monkeypatch.setattr(data_dir, "DATA_DIR", tmp_path)
    (tmp_path / dj.PAPER_FILE).write_text("{oops", encoding="utf-8")
    for _ in range(2):
        with pytest.raises(RuntimeError):
            dj.load_paper()


def test_old_rules_are_archived_and_bad_shapes_refused(monkeypatch, tmp_path):
    monkeypatch.setattr(data_dir, "DATA_DIR", tmp_path)
    for ret in (1, 2):
        data_dir.write_json(tmp_path / dj.PAPER_FILE, {"ideas": [{**IDEA, "state": {"status": "closed", "ret": ret}}]})
        assert dj.load_paper()["ideas"] == []
    kept = [data_dir.read_json(tmp_path / f"paper_account.rules1.{n}.json", None)["ideas"][0]["state"]["ret"] for n in (1, 2)]
    assert kept == [1, 2]
    data_dir.write_json(tmp_path / dj.PAPER_FILE, [1])
    with pytest.raises(RuntimeError):
        dj.load_paper()


def test_an_idea_made_after_an_unseen_session_is_void():
    assert dj.replay({**IDEA, "made": bar(2, 1, 1, 1, 1)["d"]}, [BASE, bar(1, 96, 101, 95, 101), bar(2, 102, 103, 99, 100)])["status"] == "void"


def test_split_does_not_unlock_a_limit_down_day():
    # 實際 112 → 跌停 101 鎖死；一拆二之後 Yahoo 改寫成 56 → 50.5
    p, b = bar(0, 56, 56, 56, 56), bar(1, 50.5, 50.5, 50.5, 50.5)
    assert dj.locked_down(p, {**b, "u": 2}) and not dj.locked_down(p, b)      # 分割之後同樣價位就不是跌停


def test_split_dates_decide_the_price_unit():
    from zoneinfo import ZoneInfo
    ts = [int(datetime(2026, 12, d, 9, tzinfo=ZoneInfo("Asia/Taipei")).timestamp()) for d in (10, 11)]
    q = {k: [50, 50] for k in ("open", "high", "low", "close", "volume")}
    ev = {"splits": {"x": dict(date=ts[1], numerator=2, denominator=1)}}
    b = dj.parse_bars({"chart": {"result": [{"timestamp": ts, "events": ev, "indicators": {"quote": [q]}}]}})
    assert [x["u"] for x in b] == [2, 1]


def test_float_noise_does_not_miss_an_exact_level():
    i = dict(d=BASE["d"], close=10, trigger=11, stop=9, t1=13, t2=15)
    b = [{**bar(0, 10, 10, 10, 10), "f": .95}, {**bar(1, 10, 11, 10, 11), "f": .95}]
    assert dj.replay(i, b)["status"] == "armed"


def test_sessions_come_from_the_calendar_too():
    cal = ({"2026-12-25"}, {2026})
    s = dj.session_list("2026-12-23", "2026-12-28", cal, [dict(d="2026-12-23")], [dict(d="2026-12-28")])
    assert s == ["2026-12-23", "2026-12-24", "2026-12-28"]      # 12/24 三個來源都缺也不會消失


def scan_with(monkeypatch, tmp_path, last, now, exchange=None):
    """大盤最後一根是 last、現在是 now，個股都正常時跑一次掃描。"""
    monkeypatch.setattr(data_dir, "DATA_DIR", tmp_path)
    days = [d for d in (date.fromisoformat(last) - timedelta(days=i) for i in range(400)) if d.weekday() < 5][::-1]
    mk = [dict(d=d.isoformat(), o=1, h=1, l=1, c=1, v=1, f=1.0) for d in days]

    async def index(*a, **k):
        return mk

    async def bars(*a, **k):
        return mk

    async def cal(c):
        return {d for d, o in data_dir.read_json(tmp_path / dj.CALENDAR_FILE, {}).items() if not o}, {2026}

    async def day(c):
        return exchange

    async def cand(*a):
        return [dict(code="2330", name="x", close=1, trigger=2, stop=.5, t1=3, t2=4, rs=1)], 0
    for k, v in dict(index_bars=index, bars_of=bars, closed_days=cal, _candidates=cand, _exchange_day=day, now_tpe=lambda: now).items():
        monkeypatch.setattr(dj, k, v)
    return asyncio.run(dj.run_scan())


def test_stale_market_adds_no_backdated_ideas(monkeypatch, tmp_path):
    s = scan_with(monkeypatch, tmp_path, "2026-12-11", datetime(2026, 12, 15, 7, 40, tzinfo=dj.TPE))
    assert dj.load_paper()["ideas"] == [] and "12/14" in s["missing"][0]


def test_current_market_adds_ideas(monkeypatch, tmp_path):
    s = scan_with(monkeypatch, tmp_path, "2026-12-11", datetime(2026, 12, 14, 7, 40, tzinfo=dj.TPE))
    i = dj.load_paper()["ideas"][0]
    assert s["missing"] == [] and (i["d"], i["made"][:10]) == ("2026-12-11", "2026-12-14")


def test_sudden_market_closure_is_not_a_data_gap(monkeypatch, tmp_path):
    s = scan_with(monkeypatch, tmp_path, "2026-12-11", datetime(2026, 12, 15, 7, 40, tzinfo=dj.TPE), exchange="2026-12-11")
    assert s["missing"] == [] and len(dj.load_paper()["ideas"]) == 1


def test_one_source_with_the_day_means_it_was_open(monkeypatch, tmp_path):
    now = datetime(2026, 12, 15, 7, 40, tzinfo=dj.TPE)
    scan_with(monkeypatch, tmp_path, "2026-12-11", now, exchange="2026-12-11")
    for f in tmp_path.iterdir():
        f.write_text("{}" if f.name == dj.CALENDAR_FILE else '{"rules": %d, "ideas": []}' % dj.RULES, encoding="utf-8")

    async def newer(c, code):
        return [dict(d="2026-12-11", o=1, h=1, l=1, c=1, v=1, f=1.0), dict(d="2026-12-14", o=1, h=1, l=1, c=1, v=1, f=1.0)]
    monkeypatch.setattr(dj, "bars_of", newer)
    s = asyncio.run(dj.run_scan())
    assert "12/14" in s["missing"][0] and dj.load_paper()["ideas"] == []


def test_nothing_is_added_while_the_market_is_open(monkeypatch, tmp_path):
    s = scan_with(monkeypatch, tmp_path, "2026-12-11", datetime(2026, 12, 14, 11, 0, tzinfo=dj.TPE))
    assert dj.load_paper()["ideas"] == [] and s["missing"] == []


def test_rescan_replaces_the_unstarted_list(monkeypatch, tmp_path):
    now = datetime(2026, 12, 14, 7, 40, tzinfo=dj.TPE)
    scan_with(monkeypatch, tmp_path, "2026-12-11", now)

    async def better(*a):
        return [dict(code="2454", name="y", close=1, trigger=2, stop=.5, t1=3, t2=4, rs=2)], 0
    monkeypatch.setattr(dj, "_candidates", better)
    asyncio.run(dj.run_scan())
    assert [i["code"] for i in dj.load_paper()["ideas"]] == ["2454"]


def test_a_finished_scan_is_not_repeated(monkeypatch, tmp_path):
    monkeypatch.setattr(data_dir, "DATA_DIR", tmp_path)
    data_dir.write_json(tmp_path / dj.PAPER_FILE, {"rules": dj.RULES, "ideas": [], "scan": {"made": dj.now_tpe().isoformat(), "missing": []}})

    async def yes(*a):
        return True

    ran = []

    async def never():
        ran.append(1)
        return {"missing": []}
    monkeypatch.setattr(dj, "is_trading_day", yes)
    monkeypatch.setattr(dj, "run_scan", never)
    asyncio.run(dj.morning_scan_job(1))
    assert ran == []


def test_incomplete_scan_is_retried(monkeypatch, tmp_path):
    monkeypatch.setattr(data_dir, "DATA_DIR", tmp_path)
    n = []

    async def scan():
        n.append(1)
        return {"missing": ["x"] if len(n) < 2 else []}

    async def yes(*a):
        return True

    async def nap(*a):
        pass
    monkeypatch.setattr(dj, "run_scan", scan)
    monkeypatch.setattr(dj, "is_trading_day", yes)
    monkeypatch.setattr(dj.asyncio, "sleep", nap)
    asyncio.run(dj.morning_scan_job())
    assert len(n) == 2


def test_restart_catches_up_only_inside_the_window():
    at = lambda h, m: datetime(2026, 12, 14, h, m)
    assert dj.catch_up_steps(at(7, 0), False) == (False, False)
    assert dj.catch_up_steps(at(7, 41), False) == (True, False)
    assert dj.catch_up_steps(at(8, 46), False) == (True, True)
    assert dj.catch_up_steps(at(8, 46), True) == (False, True)
    assert dj.catch_up_steps(at(14, 0), False) == (False, False)


def push_env(monkeypatch, tmp_path, answers):
    """真的用一個 SQLite 跑推播；answers 是 LINE 依序回覆的狀態碼。"""
    import httpx
    from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
    from backend.models import database
    from backend.models.models import PushLog, Subscriber
    from backend.services import line_push, notify_config
    eng = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 't.db'}")
    ses = async_sessionmaker(eng, expire_on_commit=False)

    async def make():
        async with eng.begin() as c:
            for t in (PushLog.__table__, Subscriber.__table__):
                await c.run_sync(t.create)
        async with ses() as db:
            db.add(Subscriber(line_user_id="U1", subscribed_morning=True))
            await db.commit()
    asyncio.run(make())
    keys = []

    def reply(req):
        keys.append(req.headers["X-Line-Retry-Key"])
        a = answers.pop(0)
        return httpx.Response(a, json={}, headers={"x-line-accepted-request-id": "r"} if a == 409 else {})
    real = httpx.AsyncClient

    async def yes(*a):
        return True

    async def msg(uid, notice=""):
        return "x"

    async def nap(*a):
        pass
    monkeypatch.setattr(database, "AsyncSessionLocal", ses)
    monkeypatch.setattr(line_push.httpx, "AsyncClient", lambda **k: real(transport=httpx.MockTransport(reply)))
    monkeypatch.setattr(line_push.settings, "line_channel_access_token", "test")
    monkeypatch.setattr(notify_config, "is_quiet_mode", lambda: False)
    monkeypatch.setattr(dj, "is_trading_day", yes)
    monkeypatch.setattr(dj, "build_message", msg)
    monkeypatch.setattr(line_push.asyncio, "sleep", nap)
    return keys


def test_a_failed_send_can_be_repeated_and_a_sent_one_is_not(monkeypatch, tmp_path):
    keys = push_env(monkeypatch, tmp_path, [400, 200])
    with pytest.raises(RuntimeError):
        asyncio.run(dj.push_all())
    assert asyncio.run(dj.push_all()) == 1 and asyncio.run(dj.push_all()) == 0
    assert len(keys) == 2 and len(set(keys)) == 1


def test_a_lost_answer_is_not_sent_twice(monkeypatch, tmp_path):
    keys = push_env(monkeypatch, tmp_path, [500, 409])      # 第一次其實有收到，重送時 LINE 回 409
    assert asyncio.run(dj.push_all()) == 1 and len(set(keys)) == 1


def test_a_send_that_was_not_recorded_raises_an_alarm(monkeypatch, tmp_path):
    push_env(monkeypatch, tmp_path, [200])

    async def down(*a):
        raise RuntimeError("db down")
    monkeypatch.setattr(dj, "_record_sent", down)
    with pytest.raises(RuntimeError, match="not recorded"):
        asyncio.run(dj.push_all())


def test_closing_report_uses_the_paper_rules():
    assert "沒買到（漲停買不到）" in dj.closing_tag(run((96, 101, 95, 101), (111, 111, 110, 111)))
    assert "模擬出場" in dj.closing_tag(run((96, 101, 95, 101), (102, 121, 101, 118)))
    assert "模擬持有" in dj.closing_tag(run((96, 101, 95, 101), (102, 103, 99, 100)))


def test_us_day_in_progress_is_left_out():
    rows = [dict(d="2026-12-11"), dict(d="2026-12-14")]
    assert len(dj.us_completed(rows, datetime(2026, 12, 15, 2, 0, tzinfo=dj.TPE))) == 1
    assert len(dj.us_completed(rows, datetime(2026, 12, 15, 7, 40, tzinfo=dj.TPE))) == 2


def test_mood_without_data_is_refused(monkeypatch):
    from backend.services import market_sentiment as ms
    from backend.services import twse_service as tw

    async def none():
        return {}

    def down(*a, **k):
        raise RuntimeError("offline")
    monkeypatch.setattr(tw, "fetch_market_overview", none)
    monkeypatch.setattr("httpx.AsyncClient", down)
    monkeypatch.setattr(ms, "_cache", {})
    from backend.utils.source_policy import NoRealData
    with pytest.raises(NoRealData, match="情緒指數"):
        asyncio.run(ms.get_sentiment_score())
    t = ms.format_sentiment(dict(score=60, label="中性", icon="", factors={"taiex": ""}))
    assert "倉位：" not in t and "不是倉位建議" in t


def test_movers_without_real_five_day_data_are_not_ranked():
    from quant.movers_engine import MoversEngine
    row = dict(code="2330", name="台積電", close=100, change_pct=3, volume=5000, foreign_buy_days=4, ret_5d_approx=.06, vol_ratio=2)
    assert MoversEngine()._eval(row) is None
    m = MoversEngine()._eval({**row, "ret_5d": .06, "ma20": 98, "ma60": 95})
    assert m and m.foreign_buy_5d == 0


def test_analyst_codes_need_evidence_and_negation_is_not_bullish():
    assert yt.mentioned(["9999", "2330"], "今天聊 2330") == ["2330"] and yt.mentioned(["2330"], "12330") == []
    assert all(yt._rule_based_analysis(t, "")["sentiment"] == "neutral" for t in ("不要 買進 2330", "不會大漲 2330"))
    assert yt._rule_based_analysis("不要買進 2330", "")["sentiment"] == "neutral"
    assert yt._rule_based_analysis("逢低買 2330", "")["sentiment"] == "bullish"


def test_news_time_is_stored_in_taipei_time():
    from scraper.news_scraper import _parse_date
    want = datetime(2026, 12, 14, 7, 0)
    assert _parse_date("Sun, 13 Dec 2026 23:00:00 GMT") == want and _parse_date("2026-12-13T23:00:00Z") == want
    assert _parse_date("Mon, 14 Dec 2026 07:00:00 +0800") == want and _parse_date("2026-12-14T07:00:00") == want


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
    assert {"judgement_scan", "compact_morning", "closing_summary"} <= ids and "agent_c_decision" not in ids and "judgement_catch_up" in ids
