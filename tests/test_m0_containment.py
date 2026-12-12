"""M0: every route is private unless listed, user files live in one durable folder, and the build has no dead dependency."""
import asyncio
import base64
import importlib
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest
from fastapi.routing import APIRoute
from starlette.routing import Mount
from starlette.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

ROOT = Path(__file__).resolve().parents[1]
TOKEN = "m0-test-token-not-a-real-secret"

from backend.main import app                      # noqa: E402
from backend.models import database               # noqa: E402
from backend.utils import data_dir               # noqa: E402

# No `with`: the startup hook (database, scheduler, downloads) must not run in tests.
client = TestClient(app, raise_server_exceptions=False)


def basic(password, user="owner"):
    return {"Authorization": "Basic " + base64.b64encode(f"{user}:{password}".encode()).decode()}


@pytest.fixture(autouse=True)
def token(monkeypatch):
    monkeypatch.setattr(database.settings, "admin_api_token", TOKEN)


# ── Access ────────────────────────────────────────────────────────────────────

PUBLIC = {("GET", "/health"), ("GET", "/webhook_ping"), ("POST", "/webhook")}


def all_routes():
    for r in app.routes:
        if isinstance(r, APIRoute):
            for m in r.methods:
                yield m, r.path
        elif not isinstance(r, Mount) and getattr(r, "methods", None):    # /docs, /openapi.json, /redoc
            yield "GET", r.path


def test_every_route_needs_a_login_unless_listed():
    routes = sorted(set(all_routes()) - PUBLIC)
    assert len(routes) > 120
    assert ("GET", "/api/portfolio") in routes
    assert any(p.startswith("/api/quant/") for _, p in routes) and any(p.startswith("/api/backtest/") for _, p in routes)
    open_routes = [(m, p) for m, p in routes
                   if client.request(m, p.replace("{", "").replace("}", "").replace(":path", "")).status_code != 401]
    assert open_routes == []


@pytest.mark.parametrize("method,path", [("GET", "/api/portfolio"), ("DELETE", "/api/portfolio/1"),
                                         ("POST", "/api/system/kill-switch/deactivate")])
def test_wrong_credentials_are_refused(method, path):
    for headers in ({"X-Admin-Token": "wrong"}, basic("wrong"), {"Authorization": "Basic %%%"},
                    {"Authorization": f"Bearer {TOKEN}"}, {"X-Admin-Token": ""}):
        assert client.request(method, path, headers=headers).status_code == 401


def test_browser_is_asked_to_log_in():
    assert client.get("/").headers["www-authenticate"].startswith("Basic ")


def test_no_configured_token_closes_everything(monkeypatch):
    monkeypatch.setattr(database.settings, "admin_api_token", "")
    for headers in ({}, {"X-Admin-Token": ""}, basic("")):
        assert client.get("/api/portfolio", headers=headers).status_code == 503


def test_path_tricks_do_not_open_the_api():
    for path in ("//api/portfolio", "/api/portfolio/", "/static/reports/../../api/portfolio", "/health/../api/portfolio",
                 "/static/reports/%2e%2e/%2e%2e/api/portfolio", "/health/detail"):
        r = client.get(path)
        assert r.status_code in (401, 404), path
        assert "user_id" not in r.text


def test_the_right_token_works_both_ways():
    asyncio.run(database.init_db())
    for headers in ({"X-Admin-Token": TOKEN}, basic(TOKEN)):
        r = client.get("/api/portfolio", headers=headers)
        assert r.status_code == 200 and r.json() == []
    assert client.get("/", headers=basic(TOKEN)).status_code == 200


def test_another_site_cannot_use_the_browsers_login():
    r = client.post("/api/system/kill-switch/activate", headers={**basic(TOKEN), "Origin": "https://evil.example"})
    assert r.status_code == 403
    same = client.get("/api/portfolio", headers={**basic(TOKEN), "Origin": "http://testserver"})
    assert same.status_code == 200


def test_no_other_origin_is_allowed_by_default():
    r = client.get("/health", headers={"Origin": "https://evil.example"})
    assert "access-control-allow-origin" not in r.headers


def test_websocket_needs_a_login():
    with pytest.raises(WebSocketDisconnect):
        with client.websocket_connect("/ws/market"):
            pass


def test_health_images_and_line_webhook_stay_reachable():
    assert client.get("/health").status_code == 200
    assert client.get("/static/reports/chart_TEST_20260531.png").status_code == 200
    r = client.post("/webhook", content=b"{}", headers={"X-Line-Signature": "bad"})
    assert r.status_code == 400 and "signature" in r.text.lower()        # LINE's own check, not ours


# ── Files ─────────────────────────────────────────────────────────────────────

def test_railway_without_a_volume_refuses_to_start():
    with pytest.raises(RuntimeError, match="volume"):
        data_dir.resolve_data_dir({"RAILWAY_ENVIRONMENT_NAME": "production", "DATA_DIR": "/data"})
    assert data_dir.resolve_data_dir({"RAILWAY_ENVIRONMENT_NAME": "production",
                                      "RAILWAY_VOLUME_MOUNT_PATH": "/data"}) == Path("/data")


def test_user_files_survive_a_redeploy(tmp_path):
    """Two separate processes with different working folders share only the volume, like two deployments."""
    env = {**os.environ, "PYTHONPATH": str(ROOT), "RAILWAY_ENVIRONMENT_NAME": "production",
           "RAILWAY_VOLUME_MOUNT_PATH": str(tmp_path / "vol"), "PYTHONIOENCODING": "utf-8"}
    for k in ("FAV_DIR", "REPORT_HISTORY_DB", "QUANT_FEEDBACK_PATH", "QUANT_DB_URL", "SIGNAL_DB_URL", "DATABASE_URL"):
        env.pop(k, None)

    def deploy(name, code):
        cwd = tmp_path / name
        cwd.mkdir()
        r = subprocess.run([sys.executable, "-c", code], cwd=cwd, env=env, capture_output=True, text=True, encoding="utf-8")
        assert r.returncode == 0, r.stderr[-2000:]
        return r.stdout, sorted(p for p in cwd.rglob("*") if p.is_file())

    _, left_behind = deploy("first", """
import asyncio
from backend.services import ailearn_service as a, journal_service as j, notify_config as n, price_alert_zone_service as z
from backend.services import report_tracker as r, stock_favorites as f
from quant import prediction_market_engine as p
from quant.database import QuantDB
asyncio.run(j._save_entry('U1', {'id': 1, 'code': '2330', 'reason': '突破'}))
f.save_favorite('U1', '2330', '台積電'); z.set_price_zone('U1', '2330', 800, 1000)
n.set_push_enabled('weekly_report', True); a.save_weights({'rsi': 1.7}); r.init_db(); assert p._init_db()
asyncio.run(QuantDB().create_tables())
""")
    assert left_behind == []                       # nothing on the disk that a deploy throws away
    out, _ = deploy("second", """
import asyncio, json
from backend.services import ailearn_service as a, journal_service as j, notify_config as n, price_alert_zone_service as z
from backend.services import stock_favorites as f
print(json.dumps([asyncio.run(j.get_journal('U1'))[0]['reason'], f.get_favorite_ids('U1'),
                  z.get_user_zones('U1')['2330']['support'], n.is_push_enabled('weekly_report'), a.load_weights()['rsi']]))
""")
    assert json.loads(out.strip().splitlines()[-1]) == ["突破", ["2330"], 800, True, 1.7]
    files = {p.name for p in (tmp_path / "vol").rglob("*") if p.is_file()}
    assert {"U1.json", "price_zones.json", "notify_config.json", "report_history.db", "quant_signals.db", "quant_dev.db"} <= files


def test_a_damaged_file_is_kept_not_overwritten(tmp_path):
    f = tmp_path / "U1.json"
    f.write_text('[{"id": 1, "reason": "half', encoding="utf-8")
    assert data_dir.read_json(f, []) == []
    data_dir.write_json(f, [{"id": 2}])
    kept = list(tmp_path.glob("U1.json.corrupt-*"))
    assert len(kept) == 1 and "half" in kept[0].read_text(encoding="utf-8")
    assert json.loads(f.read_text(encoding="utf-8")) == [{"id": 2}]


def test_a_failed_save_keeps_the_previous_version(tmp_path):
    f = tmp_path / "a.json"
    data_dir.write_json(f, {"ok": 1})
    with pytest.raises(TypeError):
        data_dir.write_json(f, {"bad": object()})
    assert json.loads(f.read_text(encoding="utf-8")) == {"ok": 1}
    assert [p.name for p in tmp_path.iterdir()] == ["a.json"]


# ── Build ─────────────────────────────────────────────────────────────────────

def test_the_dead_dependency_is_gone_and_price_lookup_still_falls_back():
    for name in ("requirements.txt", "Dockerfile"):
        assert "tvdatafeed" not in (ROOT / name).read_text(encoding="utf-8").lower()
    tv = importlib.import_module("backend.services.tvdatafeed_service")
    assert tv._sync_fetch_tv("2330", "daily", 5) == []
