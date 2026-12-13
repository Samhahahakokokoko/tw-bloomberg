"""來源規則（擋主站、不補亂數）與早上的 AI 討論。"""
import asyncio
import json
import pathlib
import re
from datetime import datetime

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
    monkeypatch.setenv("GEMINI_API_KEY", "test-key")
    monkeypatch.setenv("YOUTUBE_API_KEY", "yt-key")
    monkeypatch.setattr(ac, "_now", lambda: datetime(2026, 12, 14, 7, 45, tzinfo=dj.TPE))
    return tmp_path


def answer(text, sec=None, finish="STOP", **cand):
    js = {"candidates": [{"finishReason": finish, "content": {"parts": [{"text": "想一下", "thought": True}, {"text": text}]}, **cand}]}
    if sec is not None:
        js["usageMetadata"] = {"promptTokensDetails": [{"modality": "AUDIO", "tokenCount": sec * 25}, {"modality": "TEXT", "tokenCount": 9}]}
    return httpx.Response(200, json=js)


VIDEO = dict(view="偏空", summary="先不要追高", points=["大盤在 39424 有壓力", "加入會員看更多"], levels=["39424 月線"], stocks=[], promotes=True, last_at="09:55")
JUDGE = dict(stance="等待確認", summary="先等指數站回 20 日線再說", bull="美股半導體上漲", bear="會跌到 12345", disagree="反彈是否延續", wait_for=["收盤站回 60 日線", "看 99999"])


def client(fn):
    return httpx.AsyncClient(transport=httpx.MockTransport(fn))


def test_durations_and_chunks():
    assert ac.seconds("PT1H2M3S") == 3723 and ac.seconds("P0D") == 0 and ac.seconds("bad") == 0
    assert ac.chunks(8000) == [(0, 3600), (3600, 7200), (7200, 8000)]


def test_video_counts_only_when_every_second_was_processed():
    async def a(sec, last="16:30"):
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


def test_news_counts_only_pages_that_were_opened(store):
    meta = {"urlMetadata": [{"retrievedUrl": "https://a/1", "urlRetrievalStatus": "URL_RETRIEVAL_STATUS_SUCCESS"}, {"retrievedUrl": "https://a/2", "urlRetrievalStatus": "URL_RETRIEVAL_STATUS_ERROR"}]}

    async def a(m):
        async with client(lambda r: answer("- 外資賣超\n- 詳見 https://evil", urlContextMetadata=m)) as c:
            return await ac.read_news(c, ac.Budget(), [("t", "https://a/1"), ("t2", "https://a/2")])
    assert go(a(meta)) == ("外資賣超", 1)
    assert go(a({})) == ("", 0)


def test_conclusions_may_not_carry_figures():
    for ok in ("先等指數站回 20 日線", "觀察 3 天", "外資態度一致"):
        assert ac.no_figures(ok), ok
    for bad in ("外資賣超 80 億", "外資賣超八十億", "跌破 39,424", "跌五成", "上漲 3%", "看１２３", "預估上漲三個百分點", "300月營收"):
        assert not ac.no_figures(bad), bad


def test_gemini_is_never_asked_to_open_a_blocked_site():
    for bad in ("https://mops.twse.com.tw/x", "https://www.twse.com.tw/", "http://TWSE.com.tw./", "ftp://a.b/c", "", None, "https://[bad", "https://a.b/1\nhttps://www.twse.com.tw/x", "https://a.b/1 x", "https://u:p@a.b/", "https://a.b/?token=abc", "https://a.b/?u=https://www.twse.com.tw/"):
        assert not ac.may_read(bad), bad
    assert ac.may_read("https://news.example.com/1")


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
    assert "等待確認（未驗證" in t and "整支處理完的影片 1/2 支、新聞 0 篇" in t and "不算互相印證" in t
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
    monkeypatch.setattr(rs, "_rt_cache", {"prices": {}})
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
    monkeypatch.setattr(rs, "_rt_cache", {"prices": {"2330": {"close": 10.0}}})
    assert "無法取得" in str(go(h._cmd_strategy_analyze("9999")))
    assert "不做比較" in str(go(h._cmd_compare("2330", "9999")))


def test_screener_never_shows_demo_or_extrapolated_flows():
    from backend.services import report_screener as rs
    assert all(d["chip_5d"] == d["chip_20d"] == d["foreign_buy_days"] == 0 for d in rs._POOL_RAW)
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
