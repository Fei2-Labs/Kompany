"""API access guard: origin/CSRF refusal, token gate, exemptions, bind refusal."""

from __future__ import annotations

from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from kompany.interfaces import api
from kompany.interfaces.api_guard import assert_bind_allowed, is_loopback_host, origin_allowed


class _FakeEngine:
    def __init__(self, token: str = ""):
        self.settings = SimpleNamespace(web_dashboard_token=token, dashboard_session_ttl_seconds=3600)

    def health_check(self):
        return {"status": "ok"}

    def dashboard_session_secret(self):
        return "0" * 64  # made-up server secret for the login cookie

    def get_runtime_state(self):
        return {"status": "running"}

    def observability_snapshot(self):
        return {"ok": True}

    def workflows_list(self):
        return []

    def process_directive(self, text, **kw):
        return {"ok": True}

    def handle_remote_command(self, req, *, actor):
        return {"status": "denied", "message": "engine-level auth"}


@pytest.fixture()
def client(monkeypatch):
    def _make(token=""):
        monkeypatch.setattr(api, "_engine", _FakeEngine(token))
        return TestClient(api.app)

    return _make


def test_cross_site_origin_is_refused_even_without_token(client):
    c = client()
    r = c.get("/observability", headers={"Origin": "https://evil.example"})
    assert r.status_code == 403
    r = c.post("/workflows/x/run", json={"inputs": {}}, headers={"Origin": "http://attacker.local"})
    assert r.status_code == 403
    r = c.get("/observability", headers={"Origin": "null"})
    assert r.status_code == 403


def test_same_origin_and_loopback_origins_pass(client):
    c = client()
    assert c.get("/observability", headers={"Origin": "http://127.0.0.1"}).status_code == 200
    c2 = TestClient(api.app, base_url="http://127.0.0.1:8000")
    assert c2.get("/observability", headers={"Origin": "http://localhost:5173"}).status_code == 200
    assert c2.get("/observability", headers={"Origin": "tauri://localhost"}).status_code == 200


def test_cors_configured_origin_passes(client, monkeypatch):
    monkeypatch.setenv("KOMPANY_CORS_ORIGINS", "https://world.example")
    c = client()
    assert c.get("/observability", headers={"Origin": "https://world.example"}).status_code == 200
    assert c.get("/observability", headers={"Origin": "https://other.example"}).status_code == 403


def test_no_token_configured_keeps_local_api_open(client):
    c = client()
    assert c.get("/observability").status_code == 200


def test_token_gate_blocks_api_and_redirects_browsers(client):
    c = client("secret-1")
    r = c.get("/observability")
    assert r.status_code == 401 and r.headers["www-authenticate"] == "Bearer"
    r = c.get("/", headers={"Accept": "text/html"}, follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] .startswith("/dashboard/login")
    assert c.get("/observability", headers={"Authorization": "Bearer secret-1"}).status_code == 200
    assert c.get("/observability?token=secret-1").status_code == 200
    assert c.get("/observability", headers={"Authorization": "Bearer wrong"}).status_code == 401


def test_login_cookie_unlocks_every_route(client):
    c = client("secret-2")
    r = c.post("/dashboard/login", data={"dashboard_token": "secret-2"}, follow_redirects=False)
    assert r.status_code == 303 and "kompany_dashboard_session" in r.cookies
    assert c.get("/observability").status_code == 200  # cookie jar carries the session


def test_exempt_routes_stay_reachable_with_token_set(client):
    c = client("secret-3")
    assert c.get("/health").status_code in (200, 500)  # reachable (fake engine may lack fields)
    assert c.get("/dashboard/login").status_code == 200
    r = c.post("/remote/command", json={"source": "mobile", "text": "status", "bearer_token": "x"})
    assert r.status_code != 401  # engine-level auth decides, not the guard


def test_host_allowlist_when_configured(client, monkeypatch):
    monkeypatch.setenv("KOMPANY_ALLOWED_HOSTS", "kompany.example.com")
    c = client("secret-8")
    auth = {"Authorization": "Bearer secret-8"}
    assert c.get("/observability", headers={"Host": "attacker.example", **auth}).status_code == 421
    assert c.get("/observability", headers={"Host": "kompany.example.com", **auth}).status_code == 200
    assert c.get("/observability", headers={"Host": "127.0.0.1:8000", **auth}).status_code == 200


def test_origin_allowed_helper_and_loopback():
    assert origin_allowed("http://127.0.0.1:8000", "127.0.0.1:8000")
    assert origin_allowed("http://localhost:3000", "127.0.0.1:8000")
    assert not origin_allowed("http://localhost:3000", "kompany.example.com")
    assert not origin_allowed("file://", "127.0.0.1:8000")
    assert is_loopback_host("[::1]:8000") and is_loopback_host("localhost") and not is_loopback_host("10.0.0.5")


def test_public_bind_refused_without_token(monkeypatch):
    monkeypatch.delenv("KOMPANY_ALLOW_OPEN_BIND", raising=False)
    monkeypatch.delenv("WEB_DASHBOARD_TOKEN", raising=False)
    assert_bind_allowed("127.0.0.1", SimpleNamespace(web_dashboard_token=""))
    with pytest.raises(SystemExit):
        assert_bind_allowed("0.0.0.0", SimpleNamespace(web_dashboard_token=""))
    assert_bind_allowed("0.0.0.0", SimpleNamespace(web_dashboard_token="t"))
    monkeypatch.setenv("KOMPANY_ALLOW_OPEN_BIND", "1")
    assert_bind_allowed("0.0.0.0", SimpleNamespace(web_dashboard_token=""))


def test_mcp_proxy_sends_bearer_when_token_configured(monkeypatch):
    from kompany.interfaces import mcp_proxy

    monkeypatch.setenv("WEB_DASHBOARD_TOKEN", "proxy-secret")
    seen = {}

    class _Resp:
        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def read(self):
            return b'{"ok": true, "result": {"fine": 1}}'

    def fake_urlopen(request, timeout):
        seen["auth"] = request.get_header("Authorization")
        return _Resp()

    monkeypatch.setattr(mcp_proxy.urllib.request, "urlopen", fake_urlopen)
    out = mcp_proxy.proxy_tool_call(1234, "kompany_status", {})
    assert out == {"fine": 1} and seen["auth"] == "Bearer proxy-secret"


def _routes():
    """Every (method, path) in the API schema, with path parameters filled in."""
    import re

    for path, operations in api.app.openapi()["paths"].items():
        for method in operations:
            yield method.upper(), re.sub(r"\{[^}]+\}", "x", path)


def test_only_the_named_routes_answer_without_the_token(client):
    from kompany.interfaces.api_guard import TOKEN_EXEMPT_PATHS

    c = client("secret-4")
    routes = set(_routes())
    assert len(routes) > 100 and TOKEN_EXEMPT_PATHS <= {path for _, path in routes}
    open_routes = {
        (method, path)
        for method, path in routes - {(m, p) for m, p in routes if p in TOKEN_EXEMPT_PATHS}
        if c.request(method, path, follow_redirects=False).status_code != 401
    }
    assert open_routes == set()


@pytest.mark.parametrize("path", [
    "/health/", "/health/events", "/health/events/he_1", "//health", "/healthz", "/dashboard/", "/dashboard/x",
    "/remote/", "/remote/command/", "/intake/", "/intakes", "/onboarding/ping/", "/onboarding/pings",
])
def test_paths_near_an_exempt_one_need_the_token(client, path):
    c = client("secret-5")
    assert c.get(f"http://127.0.0.1{path}", follow_redirects=False).status_code == 401
    assert c.post(f"http://127.0.0.1{path}", json={}, follow_redirects=False).status_code == 401


class _HealthEngine(_FakeEngine):
    def list_health_events(self, **kw):
        return [{"id": "he_1", "status": kw["status"]}]

    def get_health_event(self, event_id):
        return {"id": event_id, "status": "open"}

    def resolve_health_event(self, event_id, **kw):
        return {"id": event_id, "status": "resolved"}


class _Ticker:
    running = True
    last_tick_at = "2026-06-12T00:00:00+00:00"
    tick_count = 7
    tick_interval_seconds = 300


class _TickerEngine(_HealthEngine):
    ticker = _Ticker()


def test_health_is_exempt_and_still_reports_ticker(monkeypatch):
    monkeypatch.setattr(api, "_engine", _TickerEngine("secret-11"))
    c = TestClient(api.app)
    r = c.get("/health")
    assert r.status_code == 200
    assert r.json()["status"] == "ok"
    assert r.json()["ticker"]["running"] is True and r.json()["ticker"]["tick_count"] == 7
    assert c.get("/health/events").status_code == 401
    assert c.get("/health/events/he_1").status_code == 401
    assert c.post("/health/events/he_1/resolve", json={"action": "continue"}).status_code == 401
    auth = {"Authorization": "Bearer secret-11"}
    assert c.get("/health/events", headers=auth).status_code == 200
    assert c.get("/health/events/he_1", headers=auth).json()["id"] == "he_1"
    assert c.post("/health/events/he_1/resolve", json={"action": "continue"}, headers=auth).status_code == 200


def test_health_panel_works_with_login_cookie_and_bearer(monkeypatch):
    monkeypatch.setattr(api, "_engine", _HealthEngine("secret-6"))
    c = TestClient(api.app)
    assert c.post("/health/events/he_1/resolve", json={"action": "continue"}).status_code == 401
    bearer = {"Authorization": "Bearer secret-6"}
    assert c.get("/health/events?status=open", headers=bearer).json() == [{"id": "he_1", "status": "open"}]
    c.post("/dashboard/login", data={"dashboard_token": "secret-6"}, follow_redirects=False)
    assert c.get("/health/events?status=open").status_code == 200
    assert c.post("/health/events/he_1/resolve", json={"action": "continue"}).json()["status"] == "resolved"


def test_exempt_dashboard_routes_check_the_token_themselves(client):
    c = client("secret-7")
    assert c.get("/dashboard").status_code == 401
    assert c.post("/dashboard/action", json={"action": "approvals"}).status_code == 401
    r = c.post("/dashboard/login", data={"dashboard_token": "wrong"}, follow_redirects=False)
    assert r.status_code == 401 and not r.cookies
    r = c.get("/dashboard/session?token=wrong", follow_redirects=False)
    assert r.headers["location"] == "/dashboard/login" and not r.cookies
    r = c.get("/dashboard/logout", follow_redirects=False)
    assert r.headers["location"] == "/dashboard/login" and not r.cookies


def test_intake_checks_its_own_token(monkeypatch):
    engine = _FakeEngine("secret-8")
    monkeypatch.setattr(api, "_engine", engine)
    c = TestClient(api.app)
    assert c.post("/intake", json={"url": "https://a.example"}).status_code == 503  # not configured
    engine.settings.intake_token = "intake-secret"
    assert c.post("/intake", json={"url": "https://a.example"}).status_code == 401
    wrong = {"Authorization": "Bearer secret-8"}  # the dashboard token is not the intake token
    assert c.post("/intake", json={"url": "https://a.example"}, headers=wrong).status_code == 401


def test_remote_commands_need_a_secret_not_a_chat_id(tmp_path, monkeypatch):
    """Real engine: a caller who only knows an allowed chat id gets nothing."""
    from kompany.core.engine import KompanyEngine

    monkeypatch.setenv("KOMPANY_DATA_DIR", str(tmp_path))
    engine = KompanyEngine()
    engine.settings.telegram_allowed_chat_ids = "456"
    engine.settings.mobile_remote_token = "mobile-secret"
    engine.settings.web_dashboard_token = "secret-9"
    monkeypatch.setattr(api, "_engine", engine)
    c = TestClient(api.app)
    update = {"update_id": 1, "message": {"chat": {"id": 456}, "text": "/approvals"}}
    assert c.post("/remote/telegram", json=update).status_code == 401
    assert c.post("/remote/telegram?token=secret-9", json=update).json()["status"] == "executed"
    update2 = {"update_id": 2, "message": {"chat": {"id": 456}, "text": "/approvals"}}
    assert c.post("/remote/telegram", json=update2, headers={"Authorization": "Bearer secret-9"}).json()["status"] == "executed"
    update3 = {"update_id": 3, "message": {"chat": {"id": 456}, "text": "/approvals"}}
    assert c.post("/remote/telegram", json=update3, headers={"Authorization": "Bearer wrong"}).status_code == 401
    chat = {"source": "telegram", "chat_id": "456", "text": "approvals"}
    assert c.post("/remote/command", json=chat).status_code == 401
    assert c.post("/remote/command?token=wrong", json=chat).status_code == 401
    ok = c.post("/remote/command", json=chat, headers={"Authorization": "Bearer secret-9"})
    assert ok.json()["status"] == "executed"
    body = {"source": "mobile", "text": "approvals"}
    assert c.post("/remote/command", json={**body, "bearer_token": "wrong"}).json()["status"] == "denied"
    assert c.post("/remote/command", json={**body, "bearer_token": "mobile-secret"}).json()["status"] == "executed"
    assert c.post("/remote/replays/cleanup", json={"ttl_seconds": 0}).status_code == 401
    cleanup = c.post("/remote/replays/cleanup", json={"ttl_seconds": 0}, headers={"Authorization": "Bearer secret-9"})
    assert cleanup.status_code == 200 and "deleted" in cleanup.json()


def test_desktop_app_sign_in_still_works(monkeypatch):
    """The desktop shell: health probe, token for cookie by POST, then the board with that cookie."""
    monkeypatch.setattr(api, "_engine", _HealthEngine("secret-10"))
    c = TestClient(api.app)
    assert c.get("/health").status_code in (200, 500)  # fake engine may lack fields; never 401
    r = c.post("/dashboard/login", data={"dashboard_token": "secret-10", "next": "/"}, follow_redirects=False)
    assert r.status_code == 303
    assert c.get("/observability").status_code == 200
    assert c.get("/health/events?status=open").status_code == 200


# --- host of local requests ---------------------------------------------------


@pytest.mark.parametrize("host", ["127.0.0.1:8000", "localhost:8000", "[::1]:8000", "127.0.0.1"])
def test_local_requests_with_a_local_host_pass_without_token(client, host):
    c = client()
    assert c.get("/observability", headers={"Host": host}).status_code == 200


@pytest.mark.parametrize("host", ["example.com", "example.com:8000", "10.0.0.5:8000", "127.0.0.1.example.com"])
def test_other_host_names_are_refused_without_token(client, host):
    c = client()
    assert c.get("/observability", headers={"Host": host}).status_code == 421
    assert c.get("/health", headers={"Host": host}).status_code == 421


def test_host_names_are_not_limited_once_a_token_is_set(client):
    c = client("secret-7")
    r = c.get("/observability", headers={"Host": "example.com", "Authorization": "Bearer secret-7"})
    assert r.status_code == 200


def test_missing_or_repeated_host_header_is_refused():
    from starlette.requests import Request

    from kompany.interfaces.api_guard import local_host_ok

    def req(headers):
        return Request({"type": "http", "method": "GET", "path": "/", "headers": headers, "query_string": b""})

    assert local_host_ok(req([(b"host", b"127.0.0.1:8000")]))
    assert not local_host_ok(req([]))
    assert not local_host_ok(req([(b"host", b"127.0.0.1"), (b"host", b"example.com")]))
