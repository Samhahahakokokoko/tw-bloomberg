"""來源規則（擋主站、不補亂數）與早上的 AI 討論。"""
import asyncio
import json
import pathlib
import re
from datetime import datetime, timedelta

import httpx
import pytest
import requests

from backend.services import ai_council as ac
from backend.services import daily_judgement as dj
from backend.utils import source_policy as sp

ROOT = pathlib.Path(__file__).resolve().parents[1]
go = asyncio.run


# ── 來源規則 ──────────────────────────────────────────────────────────────────

@pytest.mark.parametrize("host", ["www.twse.com.tw", "mis.twse.com.tw", "mops.twse.com.tw", "WWW.TWSE.COM.TW."])
def test_blocked_hosts_never_leave_the_process(host):
    async def a():
        async with httpx.AsyncClient() as c:
            await c.get(f"https://{host}/x")
    with pytest.raises(sp.SourceDisabled):
        go(a())
    with pytest.raises(sp.SourceDisabled), httpx.Client() as c:
        c.get(f"https://{host}/x")
    with pytest.raises(sp.SourceDisabled):
        requests.get(f"https://{host}/x", timeout=1)


def test_open_data_is_not_blocked():
    sp.check("openapi.twse.com.tw")
    sp.check("api.line.me")


def test_no_code_calls_the_main_site_for_the_removed_paths():
    for rel in ("backend/services/twse_service.py", "backend/services/closing_summary_service.py", "backend/services/report_screener.py", "backend/api/routes.py"):
        s = (ROOT / rel).read_text(encoding="utf-8")
        assert not re.search(r"https://(www|mis|mops)\.twse\.com\.tw", s), rel


def test_retry_gives_up_at_once_on_a_disabled_source():
    from backend.utils.retry import retry
    n = []

    @retry(max_attempts=3, delay=30)
    async def f():
        n.append(1)
        raise sp.SourceDisabled("x")
    with pytest.raises(sp.SourceDisabled):
        go(asyncio.wait_for(f(), 2))
    assert len(n) == 1


def test_a_gap_swallowed_by_gather_still_hides_the_whole_report():
    async def part():
        sp.no_data("融資")

    async def report():
        a, = await asyncio.gather(part(), return_exceptions=True)
        return {"balance": 0 if isinstance(a, Exception) else a}
    with pytest.raises(sp.NoRealData, match="市場"):
        go(sp.real_only(report(), "市場"))
    assert go(sp.real_only(asyncio.sleep(0, 5), "x")) == 5


def test_partial_reports_show_real_items_but_never_an_empty_one():
    async def rep(x):
        return {"rows": x}
    assert go(sp.some_real(rep([1]), "x", "rows")) == {"rows": [1]}
    with pytest.raises(sp.NoRealData):
        go(sp.some_real(rep([]), "x", "rows"))


@pytest.mark.parametrize("mod,fn", [("asset_rotation", "get_asset_rotation"), ("etf_flow", "get_etf_flow"), ("theme_tracker", "get_theme"), ("dashboard", "get_dashboard"), ("margin_tracker", "get_margin_tracker"),
                                    ("institutional_detail", "get_institutional_detail"), ("scorecard", "get_scorecard")])
def test_reports_that_needed_the_main_site_say_so(mod, fn, monkeypatch):
    import importlib

    async def offline(self, request):
        sp.check(request.url.host, request)
        raise httpx.ConnectError("offline", request=request)
    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", offline)
    m = importlib.import_module(f"backend.services.{mod}_service")
    with pytest.raises(sp.NoRealData, match="不顯示估計值"):
        go(getattr(m, fn)())


def test_no_random_numbers_are_used_as_market_data():
    allowed = {"copy_trade_service.py", "portfolio_opt_service.py", "portfolio_optimizer.py"}      # 分享碼、組合最佳化抽樣
    bad = [p.name for p in (ROOT / "backend" / "services").glob("*.py")
           if p.name not in allowed and re.search(r"\brandom\.(uniform|randint|choice|gauss|Random)\(", p.read_text(encoding="utf-8"))]
    assert bad == []


def test_screener_without_flow_data_shows_zero_not_the_demo_number(monkeypatch):
    from backend.services import report_screener as rs

    async def cache():
        return {"prices": {"2330": {"close": 1000.0, "change_pct": 1.0, "volume": 5}}, "chips": {}}
    monkeypatch.setattr(rs, "_fetch_rt_cache", cache)
    row = rs.safe_build_row({**rs._find_pool("2330")} if hasattr(rs, "_find_pool") else next(d for d in rs._POOL_RAW if d["stock_id"] == "2330"), rank=1)
    row, = go(rs.enrich_with_realtime([row]))
    assert (row.chip_5d, row.chip_20d, row.foreign_buy_days, row.foreign_net_5d) == (0, 0, 0, 0)


# ── AI 討論 ───────────────────────────────────────────────────────────────────

@pytest.fixture
def store(tmp_path, monkeypatch):
    monkeypatch.setattr(ac, "data_file", lambda n: tmp_path / n)
    monkeypatch.setattr(ac, "PAUSE", 0)
    monkeypatch.setattr(ac, "_mem", None)
    monkeypatch.setenv("GEMINI_API_KEY", "test-key")
    monkeypatch.setenv("YOUTUBE_API_KEY", "yt-key")
    monkeypatch.setattr(ac, "_now", lambda: datetime(2026, 12, 14, 7, 45, tzinfo=dj.TPE))
    return tmp_path


def answer(text, sec=None, finish="STOP", **cand):
    js = {"candidates": [{"finishReason": finish, "content": {"parts": [{"text": "想一下", "thought": True}, {"text": text}]}, **cand}]}
    if sec is not None:
        js["usageMetadata"] = {"promptTokensDetails": [{"modality": "AUDIO", "tokenCount": sec * 25}, {"modality": "TEXT", "tokenCount": 9}]}
    return httpx.Response(200, json=js)


VIDEO = dict(view="偏空", summary="先不要追高", points=["大盤在 39424 有壓力", "加入會員看更多"], levels=["39424 月線"], stocks=[], promotes=True, last_at="09:58")
JUDGE = dict(stance="等待確認", summary="先等指數站回 20 日線再說", bull="美股半導體上漲", bear="會跌到 12345", disagree="反彈是否延續", wait_for=["收盤站回 60 日線", "看 99999"])


def client(fn):
    return httpx.AsyncClient(transport=httpx.MockTransport(fn))


def test_durations_and_chunks():
    assert ac.seconds("PT1H2M3S") == 3723 and ac.seconds("P0D") == 0 and ac.seconds("bad") == 0
    assert ac.chunks(8000) == [(0, 3600), (3600, 7200), (7200, 8000)]


def test_video_counts_only_when_every_second_was_processed():
    async def a(sec, last="16:38"):
        async with client(lambda r: answer(json.dumps(VIDEO | {"last_at": last}), sec)) as c:
            return await ac.read_video(c, ac.Budget(), "abc", 1000)
    import os
    os.environ.setdefault("GEMINI_API_KEY", "test-key")
    n = go(a(1000))
    assert n["view"] == "偏空" and n["promotes"] and n["points"] == ["大盤在 39424 有壓力"]      # 招攬的那點拿掉
    with pytest.raises(ac.CouncilError, match="not fully processed"):
        go(a(300))
    with pytest.raises(ac.CouncilError, match="before the end"):
        go(a(1000, "05:00"))
    with pytest.raises(ac.CouncilError, match="before the end"):
        go(a(1000, "看完了"))


def test_cut_off_answer_is_a_failure(store):
    async def a():
        async with client(lambda r: answer("{}", 10, finish="MAX_TOKENS")) as c:
            await ac.gemini(c, ac.Budget(), [{"text": "x"}])
    with pytest.raises(ac.CouncilError, match="MAX_TOKENS"):
        go(a())


def test_daily_call_limit_includes_retries(store):
    async def a(b):
        async with client(lambda r: httpx.Response(429)) as c:
            await ac.gemini(c, b, [{"text": "x"}])
    with pytest.raises(ac.CouncilError, match="limit"):
        go(a(ac.Budget(1)))


def test_news_sends_full_text_only_and_never_a_link(store):
    sent = []

    async def a(rows):
        def fn(r):
            sent.append(r.content.decode())
            return answer("- 聯準會維持利率\n- 詳見 https://evil")
        async with client(fn) as c:
            return await ac.read_news(c, ac.Budget(), rows)
    assert go(a([("聯準會：聲明", "全文甲"), ("重大訊息 2330", "全文乙")])) == ("聯準會維持利率", 2)
    assert "http" not in sent[0] and "url_context" not in sent[0]
    assert go(a([])) == ("", 0) and len(sent) == 1


def test_official_texts_are_fetched_by_us_and_filtered_by_time(store, monkeypatch):
    from backend.services import report_screener as rs

    async def cache():
        return {"prices": {"2330": {"close": 100, "volume": 9}, "9999": {"close": 1, "volume": 1}}}
    monkeypatch.setattr(rs, "_fetch_rt_cache", cache)
    ann = lambda code, day: {"公司代號": code, "公司名稱": "甲", "主旨 ": "主旨", "說明": "說明全文", "發言日期": day, "發言時間": "70003"}
    feed = lambda url, text: f"""<rss version="2.0"><channel><title>x</title><item><title>新聞稿</title><link>{url}</link><description><![CDATA[{text}]]></description><pubDate>Mon, 14 Dec 2026 00:00:00 GMT</pubDate></item></channel></rss>"""

    def fn(r):
        u = str(r.url)
        if "t187ap04_L" in u:
            return httpx.Response(200, json=[ann("9999", "1151214"), ann("2330", "1151214"), ann("2330", "1151201"), ann("1111", "1151214")])
        if "t187ap04_O" in u:
            return httpx.Response(500)
        if u.endswith("rss-302-1.xml"):
            return httpx.Response(200, text=feed("https://www.cbc.gov.tw/tw/cp-302-1.html", "只是摘要" * 60))
        if "cp-302-1" in u:
            return httpx.Response(200, text="<nav>選單</nav><section class='cp'>" + "央行內文" * 40 + "</section>")
        if u.endswith("press_monetary.xml"):
            return httpx.Response(200, text=feed("https://evil.example/1", ""))
        raise AssertionError(u)

    real, seen = httpx.AsyncClient, []
    monkeypatch.setattr(ac.httpx, "AsyncClient", lambda **kw: seen.append(kw) or real(transport=httpx.MockTransport(fn)))
    rows = go(ac._news_rows())
    assert seen[0]["follow_redirects"] is False
    assert [t for t, _ in rows] == ["中央銀行：新聞稿", "重大訊息 9999 甲：主旨", "重大訊息 2330 甲：主旨", "重大訊息 1111 甲：主旨"] and rows[1][1] == "說明全文" and rows[0][1] == "央行內文" * 40


def test_impossible_timestamps_are_rejected():
    assert ac.clock("00:99") == -1 and ac.clock("61:30") == 3690 and ac.clock("1:02:03") == 3723


def test_conclusions_may_not_carry_figures():
    for ok in ("萬一跌破就停手", "千萬不要追高", "大陸與零售數據一致轉弱，參考第四季財報", "三大法人若一起賣，先退一步", "先等指數站回 20 日線", "觀察 3 天", "外資態度一致", "半導體先看下半年訂單", "籌碼還沒穩定", "AI 伺服器和 ETF 資金轉弱，等 Fed 談話"):
        assert ac.no_figures(ok), ok
    for bad in ("外資賣超 80 億", "外資賣超八十億", "跌破 39,424", "跌五成", "上漲 3%", "看１２３", "預估上漲三個百分點", "300月營收", "上看壹萬點", "看三百", "翻倍", "上看萬八", "挑戰千二", "守住萬一", "目標十七", "看二零二五", "上看一一", "上看①", "目標Ⅷ", "十分之一機會", "看參萬", "萬一點", "目標 500日高", "萬一 點", "每股 30日圓", "每股 30 日 圓", "每股 30 日 圆", "每股 30 日 円", "目標價 30 日¥", "預估漲幅半成", "漲幾成", "股價腰斬", "預估漲幅半個基點", "三個基點", "預估獲利倍增", "預估獲利將翻番", "獲利將成長雙位數", "預估獲利呈雙位增幅", "獲利恐打對折", "降息兩碼", "預估獲利將成長 double digits", "達 NT dollars twenty million"):
        assert not ac.no_figures(bad), bad


def test_debate_drops_unsupported_numbers_and_names_who_spoke(store, monkeypatch):
    async def no_claude(p):
        raise RuntimeError("no credit")
    monkeypatch.setattr(ac, "claude", no_claude)

    def fn(r):
        return answer(json.dumps(JUDGE) if b"responseSchema" in r.content else "我的理由")

    async def a():
        async with client(fn) as c:
            return await ac.debate(c, ac.Budget(), "月線 39424")
    r = go(a())
    assert r["stance"] == "等待確認" and r["bear"] == "" and r["wait_for"] == ["收盤站回 60 日線"] and r["who"] == ["Gemini", "Gemini"]


def wire(monkeypatch, fn, trading=True):
    real = httpx.AsyncClient
    monkeypatch.setattr(ac.httpx, "AsyncClient", lambda **kw: real(transport=httpx.MockTransport(fn)))

    async def yes(c, d):
        return trading

    async def vids(c):
        return [dict(id="v1", name="甲", title="盤勢"), dict(id="v2", name="乙", title="直播")], 2, 2

    async def rows():
        return []

    async def night(c):
        return "費半 +4.2%"

    async def no_claude(p):
        raise RuntimeError
    for m, k, v in ((dj, "is_trading_day", yes), (dj, "new_videos", vids), (ac, "_news_rows", rows), (dj, "overnight_text", night), (ac, "claude", no_claude),
                    (dj, "load_paper", lambda: {"scan": {"market": {"d": "2026-12-11"}}, "ideas": []}), (dj, "done_today", lambda s: True),
                    (dj, "risk_text", lambda r: "加權 36814，月線 39424"), (dj, "watch_text", lambda i, s=None: "")):
        monkeypatch.setattr(m, k, v)


def backend(calls):
    def fn(r):
        calls.append(r)
        if r.url.host == "www.googleapis.com":
            return httpx.Response(200, json={"items": [{"id": "v1", "contentDetails": {"duration": "PT10M"}}, {"id": "v2", "contentDetails": {"duration": "P0D"}}]})
        body = r.content.decode()
        if "file_uri" in body:
            return answer(json.dumps(VIDEO), 600)
        return answer(json.dumps(JUDGE) if "responseSchema" in body else "理由")
    return fn


def test_whole_morning_run_is_stored_once_and_shown_honestly(store, monkeypatch):
    calls = []
    wire(monkeypatch, backend(calls))
    go(ac.run_daily())
    t = ac.council_text()
    assert "等待確認（未驗證" in t and "整支處理完的影片 1/2 支、官方公告與新聞稿 0 篇" in t and "不算互相印證" in t
    assert ac.note("v1")["seconds"] == 600 and ac.note("v2") is None
    assert ac.load()["videos"]["v2"]["why"] == "查不到長度或還在直播"
    n = len(calls)
    go(ac.run_daily())
    assert len(calls) == n                                   # 做完就不重跑
    sent = "".join(r.content.decode() + str(r.url) for r in calls)
    assert "test-key" not in sent and "yt-key" not in sent   # 金鑰只放在標頭


def test_no_run_without_key_on_holidays_or_after_the_deadline(store, monkeypatch):
    calls = []
    wire(monkeypatch, backend(calls), trading=False)
    go(ac.run_daily())
    wire(monkeypatch, backend(calls))
    monkeypatch.setattr(ac, "_now", lambda: datetime(2026, 12, 14, 8, 41, tzinfo=dj.TPE))
    go(ac.run_daily())
    monkeypatch.delenv("GEMINI_API_KEY")
    go(ac.run_daily())
    assert calls == [] and "還沒設定" in ac.council_text()


def test_failure_is_reported_not_hidden(store, monkeypatch):
    wire(monkeypatch, lambda r: httpx.Response(500))
    go(ac.run_daily())
    assert "今天沒有完成（AI 服務沒有正常回應）" in ac.council_text()


def test_brief_has_no_holdings_or_user_ids():
    b = ac.make_brief("2026-12-14", "大盤", "美股", "觀察", [dict(name="甲", title="t", view="偏多", promotes=False, points=["p"], levels=[], stocks=[])], "")
    assert "持股" not in b and "整支讀完" in b
    src = (ROOT / "backend/services/ai_council.py").read_text(encoding="utf-8")
    assert "holdings_text" not in src and "line_user_id" not in src


def test_status_page_counts_an_existing_table():
    from backend.models.models import Base
    s = (ROOT / "backend/services/system_status_service.py").read_text(encoding="utf-8")
    for t in re.search(r"tables = \[(.*?)\]", s)[1].replace('"', "").split(", "):
        assert t in Base.metadata.tables, t


def test_no_video_is_started_when_only_debate_time_is_left(store, monkeypatch):
    calls = []
    wire(monkeypatch, backend(calls))
    monkeypatch.setattr(ac, "_now", lambda: datetime(2026, 12, 14, 8, 30, tzinfo=dj.TPE))
    go(ac.run_daily())
    assert ac.load()["videos"]["v1"]["why"] == "時間不夠"
    assert "整支處理完的影片 0/2 支" in ac.council_text()


@pytest.mark.parametrize("content", ["[]", "{\"days\": [1], \"videos\": {\"a\": 1}}", "not json"])
def test_a_damaged_council_file_does_not_stop_the_morning_message(store, content):
    (store / ac.FILE).write_text(content, encoding="utf-8")
    ac.load()
    assert ac.council_text().startswith("🤖 AI 討論：今天沒有完成") and ac.note("a") is None


def test_council_failure_is_contained_in_its_own_section(monkeypatch):
    monkeypatch.setattr(ac, "council_text", lambda: 1 / 0)
    assert "AI 討論" in go(dj._part("AI 討論", dj.talk_text()))


# ── 報價與警報 ────────────────────────────────────────────────────────────────

def yahoo(price, at, vol=5000, prev=100):
    return httpx.Response(200, json={"chart": {"result": [{"meta": {"regularMarketPrice": price, "regularMarketTime": int(at), "regularMarketVolume": vol, "chartPreviousClose": prev}}]}})


def test_alerts_only_use_a_price_from_today(monkeypatch):
    import time
    from backend.services import twse_service as tw
    real = httpx.AsyncClient
    for at, want in ((time.time(), 95.0), (time.time() - 3 * 86400, None)):
        monkeypatch.setattr(tw.httpx, "AsyncClient", lambda **kw: real(transport=httpx.MockTransport(lambda r: yahoo(95, at))))
        assert go(tw.fetch_trigger_quote("2330")).get("price") == want


def test_every_price_scanner_uses_the_trigger_quote():
    for rel in ("backend/utils/alert_checker.py", "backend/services/price_alert_zone_service.py"):
        assert "fetch_realtime_quote" not in (ROOT / rel).read_text(encoding="utf-8"), rel
    s = (ROOT / "backend/services/stop_loss_service.py").read_text(encoding="utf-8")
    assert "fetch_realtime_quote" not in s[s.index("async def scan_and_alert"):]


def test_a_stock_without_a_trade_has_no_quote_instead_of_zero(monkeypatch):
    from backend.services import report_screener as rs, twse_service as tw

    async def twse():
        return [{"Code": "9999", "ClosingPrice": "--", "Date": "1151211"}]

    async def tpex():
        return []
    monkeypatch.setattr(tw, "_rows_cache", {})
    monkeypatch.setattr(tw, "_raw_twse_daily_all", twse)
    monkeypatch.setattr(tw, "_raw_tpex_daily_all", tpex)
    assert go(tw.fetch_realtime_quote("9999")) == {}


def test_put_call_ratio_reads_named_fields_only(monkeypatch):
    from backend.services import pcr_service as pc
    real = httpx.AsyncClient
    row = {"Date": "20261211", "PutVolume": "324847", "CallVolume": "387129", "PutOI": "62493", "CallOI": "112104"}
    for body, ok in (([row], True), ("<html>1.0 123456 99999", False), ([], False)):
        monkeypatch.setattr(httpx, "AsyncClient", lambda **kw: real(transport=httpx.MockTransport(lambda r: httpx.Response(200, json=body))))
        if ok:
            d = go(pc._fetch_pcr())
            assert (d["pcr"], d["date"]) == (0.557, "20261211") and pc.format_pcr_report(d)
        else:
            with pytest.raises(sp.NoRealData):
                go(pc._fetch_pcr())


def test_weekly_plan_without_a_score_gives_no_position_advice():
    from backend.services import weekplan_service as wk
    plan = wk._build_plan({}, {}, {}, [])
    t = wk.format_weekplan_report({"plan": plan, "updated_at": "x"})
    assert "沒有真實資料" in t and "+0.0" not in t and "成倉" not in t


def test_unknown_previous_close_gives_no_change_and_no_volume_gives_no_quote(monkeypatch):
    import time
    from backend.services import twse_service as tw
    real = httpx.AsyncClient
    for kw, want in ((dict(prev=None), (95.0, None)), (dict(vol=0), (None, None))):
        monkeypatch.setattr(tw.httpx, "AsyncClient", lambda **k: real(transport=httpx.MockTransport(lambda r: yahoo(95, time.time(), **kw))))
        q = go(tw.fetch_trigger_quote("2330"))
        assert (q.get("price"), q.get("change_pct")) == want


def test_percentage_alert_waits_when_the_change_is_unknown(monkeypatch):
    from types import SimpleNamespace
    from backend.utils import alert_checker as al
    hit = []

    async def buf(*a):
        hit.append(a)
    monkeypatch.setattr(al, "_buffer_alert", buf)
    go(al._check_single(SimpleNamespace(stock_code="1", alert_type="change_pct_below", threshold=1, id=1), {"price": 95, "change": None}))
    assert hit == []


def test_every_imported_push_helper_exists():
    from backend.services import line_push, stock_favorites
    for p in [*ROOT.glob("backend/**/*.py"), *ROOT.glob("line_webhook/*.py")]:
        s = p.read_text(encoding="utf-8")
        for mod, m in ((line_push, "line_push"), (stock_favorites, "stock_favorites")):
            for names in re.findall(rf"from [\w.]*\b{m} import ([\w, ]+)", s):
                for n in names.split(","):
                    assert hasattr(mod, n.split(" as ")[0].strip()), (p.name, n)


def test_vix_failure_is_not_replaced_by_a_sample(monkeypatch):
    from backend.services import vix_service as vx
    real = httpx.AsyncClient
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kw: real(transport=httpx.MockTransport(lambda r: httpx.Response(500))))
    with pytest.raises(sp.NoRealData):
        go(vx._fetch_vix())


def test_strategy_command_refuses_without_a_real_close(monkeypatch):
    from backend.services import report_screener as rs
    from line_webhook import handler as h
    async def cache():
        return {"prices": {"2330": {"close": 10.0, "date": "2026-12-11"}}}

    async def quote(c):
        return {"price": 10.0} if c == "2330" else {}
    monkeypatch.setattr(rs, "_fetch_rt_cache", cache)
    monkeypatch.setattr(h, "fetch_realtime_quote", quote)
    assert "查不到" in str(go(h._cmd_strategy_analyze("9999")))
    t = str(go(h._cmd_strategy_analyze("2330")))
    assert "2026-12-11" in t and "沒有資料" in t and "停損" not in t and "目標：" not in t
    assert "不做比較" in str(go(h._cmd_compare_v2("2330", "9999", "U")))


def test_screener_never_shows_demo_or_extrapolated_flows():
    from backend.services import report_screener as rs
    assert all(set(d) == {"stock_id", "name", "sector"} for d in rs._POOL_RAW)
    assert "chip_5d * 4" not in (ROOT / "backend/services/report_screener.py").read_text(encoding="utf-8")
    assert rs._iso_day("1151211") == rs._iso_day("20261211") == "2026-12-11" and rs._iso_day("x") == ""


def test_all_user_favorites_joins_files_and_watchlist(monkeypatch, tmp_path):
    from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine
    from sqlalchemy.orm import sessionmaker
    from backend.models import database
    from backend.models.models import Base, Watchlist
    from backend.services import stock_favorites as sf
    monkeypatch.setattr(sf, "FAV_DIR", tmp_path)
    sf.save_favorite("U1", "2330")
    sf.clear_favorites("U3")

    async def run():
        eng = create_async_engine(f"sqlite+aiosqlite:///{tmp_path}/w.db")
        async with eng.begin() as c:
            await c.run_sync(Base.metadata.create_all)
        make = sessionmaker(eng, class_=AsyncSession, expire_on_commit=False)
        monkeypatch.setattr(database, "AsyncSessionLocal", make)
        async with make() as db:
            db.add_all([Watchlist(user_id="U1", stock_code="2330"), Watchlist(user_id="U2", stock_code="2317")])
            await db.commit()
        out = await sf.get_all_user_favorites(), await sf.get_all_user_ids()
        await eng.dispose()
        return out
    assert go(run()) == ({"U1": ["2330"], "U2": ["2317"]}, ["U1", "U2"])


# ── 沒有假數字 ────────────────────────────────────────────────────────────────

@pytest.fixture
def market(monkeypatch):
    from backend.services import report_screener as rs

    async def cache():
        return rs._rt_cache
    px = lambda n, c, p, v=5000: {"name": n, "close": c, "change_pct": p, "volume": v, "date": "2026-12-11"}
    monkeypatch.setattr(rs, "_rt_cache", {"prices": {"2330": px("台積電", 100, 2), "1101": px("台泥", 30, 5), "2882": px("國泰金", 60, -1), "0050": px("元大", 9, 9)}, "chips": {}})
    monkeypatch.setattr(rs, "_fetch_rt_cache", cache)
    monkeypatch.setattr(rs, "_fund", {"day": None, "rows": {"2330": {"pe_ratio": 20.5, "dividend_yield": 1.1, "rev_yoy": 63.5}, "2882": {"pe_ratio": 9.0, "dividend_yield": 4.0}}})
    return rs


def test_screeners_use_market_data_or_say_there_is_none(market):
    rs = market
    assert [r.stock_id for r in go(rs.async_run_screener("momentum"))] == ["1101", "2330", "2882"]
    assert [r.stock_id for r in go(rs.async_run_screener("value"))] == ["2882", "2330"]
    for t in ("chip", "breakout"):
        with pytest.raises(sp.NoRealData):
            go(rs.async_run_screener(t))
    r = next(r for r in rs.all_screener() if r.stock_id == "2330")
    assert (r.pe_ratio, r.rev_yoy, r.eps_growth, r.foreign_buy_days) == (20.5, 63.5, 0, 0)


def test_custom_conditions_filter_real_rows(market):
    rs = market
    assert [r.stock_id for r in go(rs.custom_screener("本益比<15"))] == ["2882"]
    assert [r.stock_id for r in go(rs.custom_screener("營收年增>10"))] == ["2330"]
    for bad in ("EPS成長>10", "突破", "隨便"):
        with pytest.raises(sp.NoRealData):
            go(rs.custom_screener(bad))


def test_official_fundamentals_are_read_by_field_name(monkeypatch):
    from backend.services import report_screener as rs
    monkeypatch.setattr(rs, "_fund", {"day": None, "rows": {}})

    def fn(r):
        if "BWIBBU" in str(r.url):
            return httpx.Response(200, json=[{"Code": "2330", "PEratio": "20.46", "DividendYield": "1.09", "PBratio": "7"}, {"Code": "1", "PEratio": ""}])
        return httpx.Response(200, json=[{"公司代號": "2330", "產業別": "半導體業", "資料年月": "11511", "營業收入-去年同月增減(%)": "63.5", "營業收入-上月比較增減(%)": "-2"}])

    async def a():
        async with client(fn) as c:
            await rs._fetch_fund(c)
    go(a())
    assert rs._fund["rows"]["2330"] == {"pe_ratio": 20.46, "dividend_yield": 1.09, "rev_yoy": 63.5, "rev_mom": -2.0, "industry": "半導體業", "rev_month": "11511"} and rs._fund["day"]


def test_invented_services_refuse():
    from backend.services import autonomous_research, earnings_intelligence, hedge_fund_agent, public_portfolio_service as pp
    from quant.portfolio_overlay import PortfolioOverlay
    assert go(earnings_intelligence.analyze_earnings("2330")) is None
    for c in (autonomous_research.run_daily_research(), hedge_fund_agent.run_agent_pipeline(), pp.get_strategy_list(), pp.get_top_portfolios(), PortfolioOverlay().scan("U")):
        with pytest.raises(sp.NoRealData):
            go(c)


def test_holdings_without_a_price_are_left_out_of_totals(monkeypatch):
    from types import SimpleNamespace as N
    from backend.services import portfolio_service as ps
    rows = [N(id=i, user_id="U", stock_code=c, stock_name=c, shares=1000, cost_price=100.0, created_at=None, buy_date=None) for i, c in enumerate(("2330", "9999"))]

    class DB:
        async def execute(self, q):
            return N(scalars=lambda: N(all=lambda: rows))

    async def quote(c):
        return {"price": 110} if c == "2330" else {}
    monkeypatch.setattr(ps, "fetch_realtime_quote", quote)
    h = go(ps.get_portfolio(DB(), "U"))
    assert [(x["market_value"], x["pnl"], x["price_missing"]) for x in h] == [(110000, 10000, False), (0, 0, True)]
    assert [x["stock_code"] for x in ps.priced(h)] == ["2330"] and "9999" in ps.missing_note(h)


def test_watchlist_without_a_quote_is_not_called_flat():
    from backend.services import compact_morning_service as cm, watchlist_monitor as wm
    assert wm._evaluate_signal(0, None, 0, None, None)["label"] == "查無報價"
    assert wm._evaluate_signal(10, None, 0, None, None)["label"] == "漲跌不明"
    assert cm._is_notable({"price": 0, "change_pct": None})


def test_paper_totals_say_what_they_leave_out():
    from backend.services.paper_trade_service import format_pnl
    p = dict(name="甲", code="1", shares=1, pnl=0, pnl_pct=0, price_missing=True)
    t = format_pnl(dict(positions=[p], realized_pnl=0, unrealized_pnl=0, total_pnl=0))
    assert "損益未知" in t and "1 檔查無現價" in t and "算不出來" in t


def test_put_call_alert_is_marked_only_after_line_accepted():
    s = (ROOT / "backend/utils/scheduler.py").read_text(encoding="utf-8")
    body = s[s.index("async def _run_pcr_alert"):][:2500]
    assert body.index("push_to_admin") < body.index('_pcr_alerted["date"] = data.get("date")')


def test_news_site_that_forbids_ai_is_never_sent_to_a_model():
    s = (ROOT / "scraper/news_scraper.py").read_text(encoding="utf-8")
    assert 'api_key = ""' in s and "udn.com" not in (ROOT / "backend/services/ai_council.py").read_text(encoding="utf-8")


def test_a_timestamp_past_the_end_or_an_old_rule_is_not_a_full_read(store):
    async def a(last):
        async with client(lambda r: answer(json.dumps({**VIDEO, "last_at": last}), 100)) as c:
            return await ac.read_video(c, ac.Budget(), "v", 100)
    assert go(a("01:40"))["view"] == "偏空"
    for bad in ("01:44", "01:41", "01:30"):
        with pytest.raises(ac.CouncilError):
            go(a(bad))
    (store / ac.FILE).write_text(json.dumps({"days": {}, "videos": {"old": {"ok": True, "day": "2026-12-14"}}}), encoding="utf-8")
    assert ac.note("old") is None


def test_an_overlong_release_is_skipped_not_cut(store, monkeypatch):
    real = httpx.AsyncClient
    body = "長" * (ac.MAX_TEXT + 1)
    xml = f"""<rss version="2.0"><channel><title>x</title><item><title>t</title><link>https://www.cbc.gov.tw/tw/cp-302-1.html</link><description>摘要</description><pubDate>Mon, 14 Dec 2026 00:00:00 GMT</pubDate></item></channel></rss>"""

    async def a():
        async with real(transport=httpx.MockTransport(lambda r: httpx.Response(200, text=xml if "rss" in str(r.url) else page))) as c:
            out = []
            await ac._press(c, datetime(2026, 12, 13), out)
            return out
    page = f"<section class='cp'>{body}</section>"
    assert go(a()) == []
    page = "<p>" + "找不到內文區塊" * 50 + "</p>"
    assert go(a()) == []
    page = "<section class='cp'>" + "全文" * 80 + "</section>"
    assert len(go(a())) == 1


def test_yesterdays_close_never_triggers_a_stop(monkeypatch):
    from types import SimpleNamespace as N
    from backend.models import database
    from backend.services import twse_service as tw, watchlist_monitor as wm
    item = N(stock_code="2330", stock_name="台積電", target_price=None, stop_loss=120)

    class DB:
        async def __aenter__(self): return self
        async def __aexit__(self, *a): return None
        async def execute(self, q): return N(scalars=lambda: N(all=lambda: [item]))
    day = {"as_of": "2020-01-02"}

    async def today(c): return {}
    async def last(c): return {"price": 100, "change_pct": -1.0, **day}
    async def rsi(c): return None
    for m, k, v in ((database, "AsyncSessionLocal", DB), (tw, "fetch_trigger_quote", today), (tw, "fetch_realtime_quote", last), (wm, "_fetch_rsi", rsi)):
        monkeypatch.setattr(m, k, v)
    r, = go(wm.scan_user_watchlist("U"))
    assert not r["sl_triggered"] and not r["is_today"] and "停損" not in r["signal"]
    day["as_of"] = datetime.now(dj.TPE).date().isoformat()
    r, = go(wm.scan_user_watchlist("U"))
    assert r["is_today"] and not r["sl_triggered"]                # 收盤檔案只拿來顯示

    async def live(c): return {"price": 100, "change_pct": -1.0, **day}
    monkeypatch.setattr(tw, "fetch_trigger_quote", live)
    assert go(wm.scan_user_watchlist("U"))[0]["sl_triggered"]


def test_unknown_valuation_is_null_in_the_api_and_unknown_in_text(monkeypatch):
    from backend.api import routes
    from backend.services.paper_trade_service import format_pnl

    async def port(db):
        return [dict(stock_code="1", market_value=0, pnl=0, pnl_pct=0, current_price=0, pnl_per_share=0, price_missing=True)]
    monkeypatch.setattr(routes.portfolio_service, "get_portfolio", port)
    r, = go(routes.list_portfolio(None))
    assert r["market_value"] is r["pnl"] is r["current_price"] is None
    p = dict(name="甲", code="1", shares=1, pnl=0, pnl_pct=0, price_missing=True)
    t = format_pnl(dict(positions=[p], realized_pnl=0, unrealized_pnl=0, total_pnl=0))
    assert "算不出來" in t and "總損益：+0" not in t



def test_mood_fetches_breadth_itself(monkeypatch):
    from backend.services import market_sentiment as ms, report_screener as rs, twse_service as tw

    async def ov():
        return {"value": 30000, "change": 100, "change_pct": 1.0, "date": "2026-12-11"}

    async def cache():
        return {"prices": {str(1000 + i): {"change_pct": 1 if i % 4 else -1, "date": "2026-12-11"} for i in range(400)}}
    monkeypatch.setattr(tw, "fetch_market_overview", ov)
    monkeypatch.setattr(rs, "_rt_cache", {})
    monkeypatch.setattr(rs, "_fetch_rt_cache", cache)
    monkeypatch.setattr(ms, "_cache", {})
    assert go(ms.get_sentiment_score())["score"] > 50


def test_admin_push_reports_when_nobody_is_configured(monkeypatch):
    from backend.models.database import settings
    from backend.services import line_push
    monkeypatch.setattr(settings, "admin_line_uid", "")
    assert go(line_push.push_to_admin("x")) is False


def test_web_pages_have_no_sample_data():
    for f in (ROOT / "frontend/src").rglob("*.jsx"):
        assert not re.search(r"MOCK|Math\.random|示範資料", f.read_text(encoding="utf-8")), f.name
    js = "".join(f.read_text(encoding="utf-8") for f in (ROOT / "frontend/dist/assets").glob("*.js"))
    assert "示範資料" not in js and "世芯-KY" not in js


def test_morning_message_never_waits_for_the_council_file(store, monkeypatch):
    def slow(*a):
        raise AssertionError("disk read")
    monkeypatch.setattr(ac, "read_json", slow)
    assert "AI 討論" in go(dj.talk_text())

    async def vids(c):
        return [dict(id="v", name="甲", title="題目")], 1, 1
    monkeypatch.setattr(dj, "new_videos", vids)
    assert "沒讀內容" in go(dj.analysts_text(None))


def test_keys_are_never_carried_to_a_redirect_target(store):
    hosts = []

    def fn(r):
        hosts.append(r.url.host)
        return httpx.Response(307, headers={"location": "https://evil.example/x"})

    async def a(call):
        async with httpx.AsyncClient(transport=httpx.MockTransport(fn), follow_redirects=True) as c:
            with pytest.raises(ac.CouncilError):
                await call(c)
    go(a(lambda c: ac.gemini(c, ac.Budget(), [{"text": "x"}])))
    go(a(lambda c: ac.durations(c, ["v"])))
    assert "evil.example" not in hosts


def test_missing_change_is_unknown_not_flat():
    from backend.services import report_screener as rs, twse_service as tw
    q = tw._normalize_twse_quote({"Code": "1", "ClosingPrice": "10", "Change": "--"})
    assert "change" not in q and "change_pct" not in q and q["price"] == 10
    q = tw._normalize_tpex_quote({"Close": "11", "Change": "+1.0 "})
    assert (q["change"], q["change_pct"]) == (1.0, 10.0)
    assert tw._change("10", "0.0000") == {"change": 0.0, "change_pct": 0.0}
    assert rs._live_row("1", {"1": {"close": 10.0}}, {}) is None


def test_mood_refetches_when_the_cache_is_from_an_older_day(monkeypatch):
    from backend.services import market_sentiment as ms, report_screener as rs, twse_service as tw
    rt = {"ts": 1, "prices": {str(1000 + i): {"change_pct": 1, "date": "2026-12-10"} for i in range(200)}}

    async def ov():
        return {"value": 30000, "change": 100, "change_pct": 1.0, "date": "2026-12-11"}

    async def cache():
        if not rt["ts"]:
            rt.update(ts=2, prices={k: {**v, "date": "2026-12-11"} for k, v in rt["prices"].items()})
        return rt
    for m, k, v in ((tw, "fetch_market_overview", ov), (rs, "_rt_cache", rt), (rs, "_fetch_rt_cache", cache), (ms, "_cache", {})):
        monkeypatch.setattr(m, k, v)
    assert "breadth" in go(ms.get_sentiment_score())["factors"]


def test_breadth_without_prices_gives_no_score(monkeypatch):
    from backend.services import market_breadth as mb, report_screener as rs

    async def empty():
        return {}
    monkeypatch.setattr(rs, "_fetch_rt_cache", empty)
    with pytest.raises(sp.NoRealData):
        go(mb.calculate_breadth())


def test_old_rule_results_are_not_shown_or_reused(store, monkeypatch):
    day = dj.now_tpe().date().isoformat()
    (store / ac.FILE).write_text(json.dumps({"videos": {"v": {"ok": True, "check": 2, "day": day}}, "days": {day: {"result": {"stance": "偏多"}}}}), encoding="utf-8")
    ac.load()
    assert ac.note("v") is None and "沒有完成" in ac.council_text()


def test_video_gap_allowance_is_one_frame():
    assert ac.TAIL == 5


def _cache(day, **over):
    return {"prices": {str(1000 + i): {"close": 10.0, "change_pct": -6.0, "change": -0.6, "volume": 500, "name": "甲", "date": day, "market": "上市" if i % 2 else "上櫃", **over} for i in range(50)}, "chips": {}}


def test_yesterdays_selloff_is_never_pushed_as_todays(monkeypatch):
    from backend.services import event_alert_service as ea, market_breadth as mb, report_screener as rs, twse_service as tw
    sent, box = [], {}

    async def cache(): return box["c"]
    async def push(s): sent.append(s.date)
    async def inst(c): return {"foreign_net": 9e9, "date": box["day"]}
    for m, k, v in ((rs, "_fetch_rt_cache", cache), (mb, "push_breadth_warning", push), (tw, "fetch_institutional", inst), (ea, "_ALERT_CACHE", {})):
        monkeypatch.setattr(m, k, v)
    today = dj.now_tpe().date().isoformat()
    for day, n in (("2026-01-05", 0), (today, 1)):
        box.update(c=_cache(day), day=day)
        go(mb.run_breadth_check())
        alerts = go(ea.scan_event_alerts())
        assert len(sent) == n and bool(alerts) == bool(n)
    assert "2026-01-05" in mb.BreadthSnapshot(date="2026-01-05").summary_text()


def test_breadth_failure_is_not_a_neutral_score(monkeypatch):
    from backend.services import market_breadth as mb, report_screener as rs

    async def boom(): raise ValueError("x")
    monkeypatch.setattr(rs, "_fetch_rt_cache", boom)
    with pytest.raises(sp.NoRealData):
        go(mb.calculate_breadth())


def test_index_alarm_uses_todays_index_only(monkeypatch):
    from backend.services import market_anomaly_service as ma
    q = {}

    async def quote(c):
        assert c == "^TWII"
        return q
    monkeypatch.setattr(ma, "fetch_trigger_quote", quote)
    assert not go(ma.check_market_anomaly())["has_anomaly"]
    q.update(price=30000.0, change=-1600.0, change_pct=-5.06)
    assert go(ma.check_market_anomaly())["level"] == "warning"


def test_market_scan_ranks_one_day_and_is_not_pushed_when_old(monkeypatch):
    from backend.services import line_push, market_scan_service as ms, twse_service as tw

    async def a(): return [dict(Code="2330", Name="甲", ClosingPrice="110", Change="10", TradeVolume="5000000", Date="1151211"), dict(Code="1101", Name="乙", ClosingPrice="10", Change="--", TradeVolume="1", Date="1151211")]
    async def b(): return [dict(SecuritiesCompanyCode="6488", CompanyName="丙", Close="5", Change="4", TradingShares="9", Date="1151210")]
    async def no(*x, **k): raise AssertionError("pushed")
    for m, k, v in ((tw, "_raw_twse_daily_all", a), (tw, "_raw_tpex_daily_all", b), (ms, "_cache", None), (line_push, "push_line_messages", no)):
        monkeypatch.setattr(m, k, v)
    d = go(ms.run_market_scan())
    assert [g["code"] for g in d["gainers"]] == ["2330"] and d["date"] == "2026-12-11" and d["gainers"][0]["volume"] == 5000
    assert "2026-12-11" in ms.format_scan_report(d)
    go(ms.push_scan_to_subscribers())


def test_missing_volume_is_unknown_not_zero():
    from backend.services import twse_service as tw
    assert "volume" not in tw._normalize_twse_quote({"ClosingPrice": "10", "Change": "1", "TradeVolume": "--"})
    assert tw.lots("1,234,567") == {"volume": 1234} and tw.lots("0") == {"volume": 0}


def test_watchlist_keeps_unknown_change_and_ignores_old_prices_for_stops(monkeypatch):
    from types import SimpleNamespace as N
    from backend.services import watchlist_service as ws
    item = N(id=1, stock_code="2330", stock_name="甲", target_price=None, stop_loss=120, note="", created_at=None)

    class DB:
        async def execute(self, q): return N(scalars=lambda: N(all=lambda: [item]))
    q = {"price": 100, "as_of": "2026-01-05"}

    async def quote(c): return q
    monkeypatch.setattr(ws, "fetch_realtime_quote", quote)
    r, = go(ws.get_watchlist(DB(), "U"))
    assert r["change"] is None and r["change_pct"] is None and not r["sl_triggered"]
    q["as_of"] = dj.now_tpe().date().isoformat()
    assert go(ws.get_watchlist(DB(), "U"))[0]["sl_triggered"]


def test_pattern_report_has_no_invented_prices(monkeypatch):
    from backend.services import price_forecast_service as pf

    async def hist(c): return [{"close": 100 + i % 7, "high": 108, "low": 99, "volume": 10} for i in range(60)]
    async def quote(c): return {"close": 103, "name": "甲"}
    monkeypatch.setattr(pf, "_get_hist", hist)
    monkeypatch.setattr(pf, "_get_quote", quote)
    t = pf.format_forecast_report(go(pf._build_forecast("2330")))
    assert "RSI" in t and "D+1" not in t and "信心" not in t and "目標" not in t


def test_unscored_analyst_shows_no_win_rate():
    from backend.services import analyst_tracker as at
    a = dict(name="甲", tier_label="新追蹤", specialty="", total_calls=3, win_rate=0.7, avg_return=0, reliability_score=70, scored=False, recent_calls=[])
    assert "70%" not in at.format_analyst_list([a]) and "70" not in at.format_analyst_stats(a)
    assert "70%" in at.format_analyst_list([{**a, "scored": True}])


def test_no_intraday_job_reports_the_previous_close():
    src = (ROOT / "backend/utils/scheduler.py").read_text(encoding="utf-8")
    assert "_run_breadth_check" not in src and 'id="market_breadth"' not in src


def test_audio_must_be_accounted_for():
    d = lambda **k: {"promptTokensDetails": [{"modality": m, "tokenCount": n} for m, n in k.items()]}   # noqa: E731
    assert not ac.covered(d(VIDEO=99999), 100) and not ac.covered({}, 100) and ac.covered(d(AUDIO=2500), 100)


def test_slow_first_read_does_not_undo_a_newer_save(store, monkeypatch):
    day = dj.now_tpe().date().isoformat()

    def slow(*a):
        ac._save({"videos": {}, "days": {day: {"check": ac.CHECK}}}, day)
        return {}
    monkeypatch.setattr(ac, "read_json", slow)
    ac.load()
    assert ac.peek()["days"][day]["check"] == ac.CHECK


def test_scan_without_usable_rows_says_no_data(monkeypatch):
    from backend.services import market_scan_service as ms, twse_service as tw

    async def a(): return [dict(Code="2330", Name="甲", ClosingPrice="110", Change="--", TradeVolume="5000", Date="1151211"), dict(Code="1101", Name="乙", ClosingPrice="11", Change="1", TradeVolume="--", Date="1151211")]
    async def b(): return []
    for m, k, v in ((tw, "_raw_twse_daily_all", a), (tw, "_raw_tpex_daily_all", b), (ms, "_cache", None)):
        monkeypatch.setattr(m, k, v)
    with pytest.raises(sp.NoRealData):
        go(ms.run_market_scan())


def test_watchlist_item_of_someone_else_cannot_be_deleted():
    from types import SimpleNamespace as N
    from backend.services.watchlist_service import remove_from_watchlist
    gone = []

    class DB:
        async def execute(self, q): return N(scalar_one_or_none=lambda: N(user_id="A"))
        async def delete(self, i): gone.append(i)
        async def commit(self): pass
    assert not go(remove_from_watchlist(DB(), 1, "B")) and not gone
    assert go(remove_from_watchlist(DB(), 1, "A")) and gone


def test_source_guard_has_no_off_switch():
    assert "environ" not in (src := (ROOT / "backend/utils/source_policy.py").read_text(encoding="utf-8")) and "getenv" not in src


def test_one_market_alone_never_triggers_the_breadth_warning(monkeypatch):
    from backend.services import market_breadth as mb, report_screener as rs
    today = dj.now_tpe().date().isoformat()

    async def cache(): return _cache(today, market="上市")
    pushed = []

    async def push(s): pushed.append(s)
    monkeypatch.setattr(rs, "_fetch_rt_cache", cache)
    monkeypatch.setattr(mb, "push_breadth_warning", push)
    go(mb.run_breadth_check())
    assert not pushed
    snap = go(mb.calculate_breadth())
    assert snap.warning and "上市" in snap.summary_text() and "上櫃" not in snap.summary_text()


def test_missing_open_high_low_are_unknown():
    from backend.services import twse_service as tw
    q = tw._normalize_twse_quote({"ClosingPrice": "10", "OpeningPrice": "--", "HighestPrice": "11"})
    assert "open" not in q and "low" not in q and q["high"] == 11


def test_news_outage_is_not_reported_as_no_news():
    assert "也可能抓不到" in ac.make_brief("d", "", "", "", [], "")



def test_a_mostly_flat_market_is_not_a_selloff(monkeypatch):
    from backend.services import market_breadth as mb, report_screener as rs
    c = _cache("2026-12-11")
    for i, p in enumerate(c["prices"].values()):
        p["change_pct"] = -1.0 if i < 2 else 0.0

    async def cache(): return c
    monkeypatch.setattr(rs, "_fetch_rt_cache", cache)
    assert not go(mb.calculate_breadth()).warning


def test_stock_signals_need_todays_trades(monkeypatch):
    from backend.services import ai_trading_advisor as ta, chip_service, twse_service as tw
    q = {}

    async def quote(c): return q
    async def bars(c): return [{"date": f"2026-11-{i + 1:02d}", "close": 100, "volume": 1000000} for i in range(25)]
    async def chips(c, n): return []
    for m, k, v in ((tw, "fetch_trigger_quote", quote), (tw, "fetch_kline", bars), (chip_service, "fetch_chip_history", chips)):
        monkeypatch.setattr(m, k, v)
    assert go(ta.check_realtime_alerts("2330")) == []
    q.update(price=101, volume=3000, as_of="2026-12-14T10:00:00+08:00")
    assert len(go(ta.check_realtime_alerts("2330"))) == 2


def test_incomplete_index_row_is_not_a_flat_market(monkeypatch):
    from backend.services import twse_service as tw
    real = httpx.AsyncClient
    monkeypatch.setattr(tw, "_overview_cache", {})
    monkeypatch.setattr(tw.httpx, "AsyncClient", lambda **k: real(transport=httpx.MockTransport(lambda r: httpx.Response(200, json=[{"指數": "發行量加權股價指數", "收盤指數": "30000", "漲跌點數": ""}]))))
    assert go(tw.fetch_market_overview()) == {}


def test_each_market_is_fetched_once_and_never_waits_for_the_other(monkeypatch):
    from backend.services import twse_service as tw
    calls = []

    async def twse():
        calls.append(1)
        await asyncio.sleep(0.01)
        return [{"Code": "2330", "ClosingPrice": "110", "Change": "10", "Date": "1151211"}]

    async def tpex():
        await asyncio.sleep(30)
    for k, v in (("_rows_cache", {}), ("_raw_twse_daily_all", twse), ("_raw_tpex_daily_all", tpex)):
        monkeypatch.setattr(tw, k, v)

    async def many():
        return await asyncio.wait_for(asyncio.gather(*[tw.fetch_realtime_quote("2330") for _ in range(20)]), 2)
    assert {(q["price"], q["change"]) for q in go(many())} == {(110.0, 10.0)} and len(calls) == 1
    tw._rows_cache["twse"] = (0, [{"Code": "2330", "ClosingPrice": "99", "Date": "1151210"}])      # 過期的不能再用
    assert go(many())[0]["price"] == 110.0


def test_trigger_quote_tries_otc_when_listed_answer_is_unusable(monkeypatch):
    from backend.services import twse_service as tw
    import time
    real = httpx.AsyncClient

    def fn(r):
        otc = r.url.path.endswith(".TWO")
        return httpx.Response(200, json={"chart": {"result": [{"meta": {"regularMarketPrice": 50 if otc else 9, "regularMarketTime": int(time.time()), "regularMarketVolume": 5000 if otc else 0}}]}})
    monkeypatch.setattr(tw.httpx, "AsyncClient", lambda **k: real(transport=httpx.MockTransport(fn)))
    assert go(tw.fetch_trigger_quote("6488"))["price"] == 50


def test_morning_report_without_index_has_no_zero_card(monkeypatch):
    from line_webhook import handler as h

    async def none(): return {}
    async def text(): return "早報文字"
    monkeypatch.setattr(h, "fetch_market_overview", none)
    monkeypatch.setattr(h, "generate_morning_report", text)
    m, = go(h._cmd_morning())
    assert "早報文字" in str(m) and "0.00" not in str(m)


def test_market_mood_pages_do_not_invent_missing_parts():
    from backend.services import ai_feed, market_cycle_service as mc, psychology_service as ps
    assert mc._money_flow_score({})["score"] is None
    assert ai_feed.build_ai_feed_text({"date": "12/14", "top_stocks": []}) == ""
    d = dict(fear_greed=ps._calc_fear_greed({}, {}, {}), chase_ratio=ps._calc_chase_ratio({}), retail_sent=ps._calc_retail_sentiment({}, {}), advice="x", updated_at="")
    assert d["fear_greed"]["score"] == 50 and "0.00%" not in ps.format_psychology_report(d)


def test_shared_portfolio_never_uses_cost_as_price(monkeypatch):
    from types import SimpleNamespace as N
    from backend.services import copy_trade_service as ct, performance_service as pf
    h = [N(stock_code="1", stock_name="甲", shares=10, cost_price=100.0), N(stock_code="2", stock_name="乙", shares=10, cost_price=100.0)]

    class DB:
        async def execute(self, q):
            return N(scalar_one_or_none=lambda: N(user_id="u", display_name="d", description=""), scalars=lambda: N(all=lambda: h))
        async def __aenter__(self): return self
        async def __aexit__(self, *a): pass

    async def quote(c): return {"price": 110} if c == "1" else {}
    monkeypatch.setattr(ct, "fetch_realtime_quote", quote)
    monkeypatch.setattr(pf, "fetch_realtime_quote", quote)
    monkeypatch.setattr(pf, "AsyncSessionLocal", DB)
    r = go(ct.get_shared_portfolio(DB(), "x"))
    assert r["holdings"][1]["current_price"] is None and (r["total_mv"], r["total_pnl_pct"], r["missing"]) == (1100, 10.0, 1)
    assert go(pf._calc_user_performance("u")) is None


def test_announcements_do_not_wait_for_prices(monkeypatch):
    from backend.services import report_screener as rs

    async def never(): raise AssertionError("waited for prices")
    monkeypatch.setattr(rs, "_fetch_rt_cache", never)
    row = {"公司代號": "2330", "公司名稱": "甲", "主旨 ": "主旨", "說明": "全文", "發言日期": "1151214", "發言時間": "70003"}

    async def run():
        async with httpx.AsyncClient(transport=httpx.MockTransport(lambda r: httpx.Response(200, json=[row] if "_L" in str(r.url) else []))) as c:
            rows = []
            await ac._announcements(c, datetime(2026, 12, 13), rows)
            return await ac._ranked(rows)
    assert len(go(run())) == 1


def test_stalled_press_pages_keep_the_announcements(monkeypatch):
    async def press(c, since, out):
        out.append(("央行", "已讀到的"))
        await asyncio.sleep(30)

    async def notes(c, since, rows):
        rows.append(("2330", "重大訊息", "全文"))
        await asyncio.sleep(30)
    for k, v in (("_press", press), ("_announcements", notes), ("FETCH_TIME", 0.05)):
        monkeypatch.setattr(ac, k, v)
    assert [t for t, _ in go(ac._news_rows())] == ["央行", "重大訊息"]


def test_mood_cycle_and_suggestion_refuse_without_inputs(monkeypatch):
    from backend.services import market_cycle_service as mc, portfolio_suggest_service as pg, psychology_service as ps

    async def none(*a): return {}
    for m, names in ((mc, ("_safe_kline", "_safe_overview", "_safe_sentiment")), (ps, ("_safe_vix", "_safe_overview", "_safe_sentiment")), (pg, ("_safe_cycle", "_safe_psychology", "_safe_sector", "_safe_watchlist"))):
        for n in names:
            monkeypatch.setattr(m, n, none)
    for f in (mc._analyze_cycle(), ps._analyze_psychology(), pg._build_suggestion("u")):
        with pytest.raises(sp.NoRealData):
            go(f)


def test_yesterdays_table_is_rechecked_soon(monkeypatch):
    from backend.services import twse_service as tw
    import time
    roc = lambda d: f"{d.year - 1911}{d:%m%d}"

    for day, low, high in ((datetime.now() - timedelta(days=3), 20, 31), (datetime.now(), 200, 301)):
        async def rows(): return [{"Code": "2330", "ClosingPrice": "1", "Date": roc(day)}]
        monkeypatch.setattr(tw, "_rows_cache", {})
        monkeypatch.setattr(tw, "_raw_twse_daily_all", rows)
        go(tw._daily_rows("twse"))
        assert low < tw._rows_cache["twse"][0] - time.monotonic() < high


def test_performance_report_without_any_price_shows_no_zero():
    from backend.services import personal_performance_service as pp
    d = dict(holdings_count=1, missing=1, total_cost=None, total_mv=None, unrealized_pnl=None, unrealized_pct=None, realized_pnl=0, month_ret=None, quarter_ret=None, year_ret=None, benchmark_ret=None, best_trade=None, worst_trade=None, win_rate=None, total_trades=0)
    t = pp.format_performance_report(d)
    assert "沒有資料" in t and "現值" not in t


def test_scan_of_one_market_says_so_and_is_not_pushed(monkeypatch):
    from backend.services import line_push, market_scan_service as ms, twse_service as tw
    roc = (lambda d: f"{d.year - 1911}{d:%m%d}")(dj.now_tpe())
    box = [dict(SecuritiesCompanyCode="6488", CompanyName="乙", Close="50", Change="1", TradingShares="5000", Date="1151201")]

    async def a(): return [dict(Code="2330", Name="甲", ClosingPrice="110", Change="1", TradeVolume="5000", Date=roc)]
    async def b(): return box
    for m, k, v in ((tw, "_raw_twse_daily_all", a), (tw, "_raw_tpex_daily_all", b), (ms, "_cache", None)):
        monkeypatch.setattr(m, k, v)
    d = go(ms.run_market_scan())
    assert d["markets"] == "上市" and "收盤，上市）" in ms.format_scan_report(d)
    box[0].update(Date=roc, Change="--")      # 有今天的列但不能用，也不算有上櫃
    assert go(ms.run_market_scan())["markets"] == "上市"
    box[0]["Change"] = "1"
    assert go(ms.run_market_scan())["markets"] == "上市＋上櫃"


def test_data_endpoints_say_unavailable_instead_of_empty(monkeypatch):
    from backend.api import routes

    async def none(*a): return []
    for n in ("fetch_kline", "fetch_market_overview", "fetch_stock_list", "fetch_institutional"):
        monkeypatch.setattr(routes.twse_service, n, none)
    for job in (routes.get_kline("2330", None), routes.market_overview(), routes.list_stocks(), routes.get_institutional("2330")):
        with pytest.raises(sp.NoRealData):
            go(job)


def test_diary_contrarian_and_digest_say_unknown_without_data(monkeypatch):
    from backend.services import contrarian_service as cs, diary_service as ds, market_sentiment as ms, report_screener as rs, twse_service as tw, watchlist_monitor as wm

    async def none(*a): return {}
    async def boom(): raise sp.NoRealData("x")
    for m, k, v in ((tw, "fetch_market_overview", none), (ms, "get_sentiment_score", boom), (rs, "_fetch_rt_cache", none)):
        monkeypatch.setattr(m, k, v)
    t = go(ds.generate_diary())
    assert "成倉" not in t and "不給倉位方向" in t
    real = httpx.AsyncClient
    monkeypatch.setattr(httpx, "AsyncClient", lambda **k: real(transport=httpx.MockTransport(lambda r: httpx.Response(500))))
    with pytest.raises(sp.NoRealData):
        go(cs._fetch_contrarian())
    row = dict(code="1", name="甲", price=0, as_of="", is_today=False, change_pct=None, rsi=None, signal="查無報價", signal_icon="", detail="", sl_triggered=False, tp_triggered=False)
    assert "上漲 0" not in wm.format_watchlist_report("u", [row])


def test_scores_without_sources_refuse_or_skip_the_missing_part(monkeypatch):
    import asyncio as a
    from backend.services import (catalyst_service as cat, factor_model_service as fm, feargreed_service as fg, health_service as hs, short_tracker_service as st,
                                  smart_money_stock_service as sm, stock_rating_service as sr, timeline_service as tl, why_service as why)
    real = httpx.AsyncClient
    monkeypatch.setattr(httpx, "AsyncClient", lambda **k: real(transport=httpx.MockTransport(lambda r: httpx.Response(500))))

    async def boom(*_): raise sp.NoRealData("x")
    for n in ("_tech_score", "_chip_score", "_valuation_score"):
        monkeypatch.setattr(hs, n, boom)
    for job in (st.get_short_tracker(), sr.get_stock_rating("1"), fm.get_factor_score("1"), sm.get_smart_money("1"), tl._fetch_timeline("2330"), fg._fetch_feargreed(), hs.check_stock_health("1")):
        with pytest.raises(sp.NoRealData):
            a.run(job)
    with pytest.raises(sp.NoRealData):
        cat._build_catalyst("1234")
    assert why._total(80, None, 80, None) == 80

    async def ok(*_): return 80.0, {}
    monkeypatch.setattr(hs, "_tech_score", ok)
    r = a.run(hs.check_stock_health("1"))
    assert r["overall_score"] == 80 and r["scores"]["chip"] is None


def test_reading_cannot_use_up_the_debate_calls():
    b = ac.Budget(10)
    b.keep = 8
    b.take(); b.take()
    with pytest.raises(ac.CouncilError):
        b.take()
    b.keep = 0
    for _ in range(8):
        b.take()


def test_diary_gives_no_position_from_an_older_session(monkeypatch):
    from backend.services import diary_service as ds, market_sentiment as ms, report_screener as rs, twse_service as tw

    async def ov(): return {"value": 30000, "change": 1, "change_pct": 1.0, "date": "1151201"}
    box = {"score": 80, "label": "偏多", "session": "20261201"}
    async def mood(): return box
    async def none(): return {}
    for m, k, v in ((tw, "fetch_market_overview", ov), (ms, "get_sentiment_score", mood), (rs, "_fetch_rt_cache", none)):
        monkeypatch.setattr(m, k, v)
    t = go(ds.generate_diary())
    assert "2026-12-01 收盤" in t and "成倉" not in t
    now = dj.now_tpe()

    async def today(): return {"value": 30000, "change": 1, "change_pct": 1.0, "date": f"{now.year - 1911}{now:%m%d}"}
    monkeypatch.setattr(tw, "fetch_market_overview", today)
    assert "成倉" not in go(ds.generate_diary())      # 大盤是今天、情緒是舊的
    box["session"] = f"{now:%Y%m%d}"
    assert "成倉" in go(ds.generate_diary())


def test_market_cards_show_the_close_date():
    from line_webhook import flex_messages as fm
    ov = {"value": 30000, "change": 1, "change_pct": 1.0, "volume": 0, "date": "1151211"}
    for card in (fm.flex_market_card(ov), fm.flex_morning_report("x", ov)):
        assert "2026-12-11 收盤" in str(card) and "即時" not in str(card)


def test_breadth_counts_only_ordinary_shares():
    from backend.services.report_screener import common
    assert common("2330") and common("6488")
    assert not any(map(common, ("0050", "00878", "030001", "70001P", "2881A", "")))


def test_institutional_days_with_a_missing_party_are_dropped(monkeypatch):
    from backend.services import finmind_service as fm
    row = lambda d, n, b: {"date": d, "name": n, "buy": b, "sell": 0}   # noqa: E731

    async def raw(*a): return [row("2026-12-10", "Foreign_Investor", 5000),
                               row("2026-12-11", "Foreign_Investor", 5000), row("2026-12-11", "Investment_Trust", 2000),
                               row("2026-12-11", "Dealer_self", 1000), row("2026-12-11", "Dealer_Hedging", 3000)]
    monkeypatch.setattr(fm, "_get", raw)
    out = go(fm.fetch_institutional_detail("2330"))
    assert [(r["date"], r["trust_net"], r["dealer_net"], r["total_net"]) for r in out] == [("2026-12-11", 2, 4, 11)]


def test_why_sentiment_has_nothing_to_say_without_data(monkeypatch):
    from backend.services import market_sentiment as ms, why_service as w

    async def none(): sp.no_data("情緒指數")
    monkeypatch.setattr(ms, "get_sentiment_score", none)
    with pytest.raises(sp.NoRealData):
        go(w.get_sentiment_why())
