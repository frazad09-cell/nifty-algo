import json
import logging
import re
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app.clock import FakeClock
from app.instruments import DemoInstrumentSource
from app.main import create_app
from app.market_data import ManualFeed
from app.webhooks import RedactingFilter, redact

from .conftest import PASSWORD, START, make_settings

SAMPLES = Path(__file__).resolve().parent.parent / "samples"
SECRET = "test-secret-123"
CK = f"/webhooks/chartink/nifty_signal/{SECRET}"
TV = f"/webhooks/tradingview/nifty_signal/{SECRET}"


@pytest.fixture
def client(tmp_path):
    app = create_app(make_settings(tmp_path), clock=FakeClock(START), feed=ManualFeed(),
                     instrument_source=DemoInstrumentSource(START.date()), start_engine=False)
    with TestClient(app, base_url="http://testserver") as c:
        c.st = app.state.s
        yield c


def sample(name):
    return json.loads((SAMPLES / name).read_text())


def login(c):
    r = c.post("/login", data={"username": "owner", "password": PASSWORD}, follow_redirects=False)
    assert r.status_code == 303
    page = c.get("/settings").text
    return re.search(r'name="csrf" value="([^"]+)"', page).group(1)


def events(c):
    return c.st.db.all("SELECT * FROM events ORDER BY id")


# ---------------------------------------------------------------- webhooks
def test_chartink_ce_and_pe(client):
    r = client.post(CK + "?side=C", json=sample("chartink_ce.json"))
    assert r.status_code == 202 and r.json()["status"] == "queued"
    r = client.post(CK + "?side=P", json=sample("chartink_pe.json"))
    assert r.status_code == 202
    ev = events(client)
    assert [e["side"] for e in ev] == ["C", "P"]
    assert ev[0]["scan_name"] and ev[0]["stocks"] and ev[0]["trigger_prices"] and ev[0]["signal_time_raw"]
    assert all(e["status"] == "QUEUED" for e in ev)


def test_tradingview_ce_and_pe_text_plain_body(client):
    for name in ("tradingview_ce.json", "tradingview_pe.json"):
        body = json.dumps(sample(name))
        r = client.post(TV, content=body, headers={"content-type": "text/plain; charset=utf-8"})
        assert r.status_code == 202
    assert [e["side"] for e in events(client)] == ["C", "P"]


def test_invalid_secret_and_unknown_indicator_are_404(client):
    assert client.post("/webhooks/chartink/nifty_signal/wrong?side=C", json=sample("chartink_ce.json")).status_code == 404
    assert client.post(f"/webhooks/chartink/other/{SECRET}?side=C", json=sample("chartink_ce.json")).status_code == 404
    assert events(client) == []


@pytest.mark.parametrize("path,body,ctype", [
    (CK, '{"stocks":"NIFTY"}', "application/json"),  # missing side
    (CK + "?side=X", '{"stocks":"NIFTY"}', "application/json"),
    (CK + "?side=C", "{not json", "application/json"),
    (CK + "?side=C", '{"stocks":"A, B","trigger_prices":"1.0"}', "application/json"),
    (CK + "?side=C", '{"stocks":"A","trigger_prices":"abc"}', "application/json"),
    (CK + "?side=C", '{"trigger_prices":"1"}', "application/json"),
    (TV, '{"underlying":"BANKNIFTY","action":"BUY","side":"C","signal_time":"1"}', "application/json"),
    (TV, '{"underlying":"NIFTY","action":"SELL","side":"C","signal_time":"1"}', "application/json"),
    (TV, '{"underlying":"NIFTY","action":"BUY","side":"X","signal_time":"1"}', "application/json"),
    (TV, '{"underlying":"NIFTY","action":"BUY","side":"C","signal_time":"{{time}}"}', "application/json"),
    (TV, '["array"]', "application/json"),
])
def test_invalid_payloads_rejected_and_audited(client, path, body, ctype):
    r = client.post(path, content=body, headers={"content-type": ctype})
    assert r.status_code == 400
    ev = events(client)
    assert len(ev) == 1 and ev[0]["status"] == "REJECTED" and ev[0]["outcome"] == "INVALID_PAYLOAD"


def test_duplicate_delivery_is_idempotent(client):
    body = sample("chartink_ce.json")
    assert client.post(CK + "?side=C", json=body).status_code == 202
    r = client.post(CK + "?side=C", json=body)
    assert r.status_code == 200 and r.json()["status"] == "duplicate"
    ev = events(client)
    assert len(ev) == 1 and ev[0]["duplicate_count"] == 1
    tv = sample("tradingview_ce.json")
    assert client.post(TV, json=tv).status_code == 202
    assert client.post(TV, json=tv).json()["status"] == "duplicate"


def test_simultaneous_sources_both_audited(client):
    assert client.post(CK + "?side=C", json=sample("chartink_ce.json")).status_code == 202
    assert client.post(TV, json=sample("tradingview_ce.json")).status_code == 202
    assert {e["source"] for e in events(client)} == {"chartink", "tradingview"}


def test_route_secret_redacted_in_stored_payload_and_logs(client, caplog):
    body = sample("chartink_ce.json")
    body["webhook_url"] = f"https://demo.duckdns.org{CK}?side=C"
    client.post(CK + "?side=C", json=body)
    stored = events(client)[0]["raw_payload"]
    assert SECRET not in stored and "[REDACTED]" in stored
    rec = logging.LogRecord("uvicorn.access", logging.INFO, "", 0, '%s "%s %s"', ("1.2.3.4", "POST", CK + "?side=C"), None)
    RedactingFilter().filter(rec)
    assert SECRET not in rec.getMessage()
    assert redact(f"GET {TV} 202") == "GET /webhooks/tradingview/nifty_signal/[REDACTED] 202"


def test_tradingview_disabled_returns_403(client):
    client.st.db.set_setting("tradingview_enabled", False)
    assert client.post(TV, json=sample("tradingview_ce.json")).status_code == 403


def test_scan_name_must_match_when_configured(client):
    inds = client.st.indicators()
    inds[0]["chartink_scan_name"] = "Some other scan"
    client.st.db.set_setting("indicators", inds)
    assert client.post(CK + "?side=C", json=sample("chartink_ce.json")).status_code == 400


def test_large_body_rejected(client):
    r = client.post(CK + "?side=C", content=b"{" + b" " * 70000 + b"}", headers={"content-type": "application/json"})
    assert r.status_code == 413


# ---------------------------------------------------------------- admin
def test_admin_requires_login(client):
    assert client.get("/", follow_redirects=False).status_code == 303
    assert client.get("/api/state").status_code == 401
    r = client.post("/login", data={"username": "owner", "password": "nope"})
    assert r.status_code == 401


def test_login_throttle(client):
    for _ in range(5):
        client.post("/login", data={"username": "owner", "password": "nope"})
    r = client.post("/login", data={"username": "owner", "password": PASSWORD})
    assert r.status_code == 429


def test_dashboard_and_state(client):
    login(client)
    page = client.get("/").text
    assert "PAPER TRADING" in page
    state = client.get("/api/state").json()
    assert state["mode"] == "paper" and "positions" in state and "market" in state


def test_settings_show_copyable_urls(client):
    login(client)
    page = client.get("/settings").text
    assert f"https://demo.duckdns.org/webhooks/chartink/nifty_signal/{SECRET}?side=C" in page
    assert f"https://demo.duckdns.org/webhooks/chartink/nifty_signal/{SECRET}?side=P" in page
    assert f"https://demo.duckdns.org/webhooks/tradingview/nifty_signal/{SECRET}" in page
    assert '{"underlying":"NIFTY","action":"BUY","side":"C","signal_time":"{{time}}"}' in page


def test_writes_need_csrf(client):
    login(client)
    assert client.post("/admin/kill-switch", data={"on": "1"}).status_code == 403
    assert client.post("/admin/kill-switch", data={"on": "1", "csrf": "bad"}).status_code == 403
    assert client.st.db.get_setting("kill_switch", False) is False


def test_cross_origin_write_rejected(client):
    csrf = login(client)
    r = client.post("/admin/kill-switch", data={"on": "1", "csrf": csrf}, headers={"origin": "https://evil.example"})
    assert r.status_code == 403


def test_kill_switch_with_csrf(client):
    csrf = login(client)
    r = client.post("/admin/kill-switch", data={"on": "1", "csrf": csrf}, follow_redirects=False)
    assert r.status_code == 303 and client.st.db.get_setting("kill_switch") is True


def test_dynamic_assignment_applies_without_restart(client):
    csrf = login(client)
    form = {
        "csrf": csrf, "lots": "1", "expiry": "", "strike": "", "tradingview_enabled": "1",
        "ind_name": ["nifty_signal", ""], "ind_enabled_0": "1", "ind_chartink_0": "1",
        "ind_side_C_0": "1",  # PE no longer assigned, TradingView no longer assigned
    }
    r = client.post("/admin/settings", data=form, follow_redirects=False)
    assert r.status_code == 303
    r = client.post(CK + "?side=P", json=sample("chartink_pe.json"))
    assert r.status_code == 202 and r.json()["reason"] == "SIDE_NOT_ASSIGNED"
    r = client.post(TV, json=sample("tradingview_ce.json"))
    assert r.json()["reason"] == "SOURCE_NOT_ASSIGNED"
    assert client.post(CK + "?side=C", json=sample("chartink_ce.json")).json()["status"] == "queued"
    statuses = [e["status"] for e in events(client)]
    assert statuses == ["REJECTED", "REJECTED", "QUEUED"]


def test_add_and_disable_indicator(client):
    csrf = login(client)
    form = {"csrf": csrf, "lots": "1", "ind_name": ["nifty_signal", "nifty_fast"],
            "ind_chartink_0": "1", "ind_side_C_0": "1",  # nifty_signal disabled
            "ind_enabled_1": "1", "ind_chartink_1": "1", "ind_side_C_1": "1", "ind_side_P_1": "1"}
    client.post("/admin/settings", data=form)
    assert client.post(CK + "?side=C", json=sample("chartink_ce.json")).json()["reason"] == "INDICATOR_DISABLED"
    r = client.post(f"/webhooks/chartink/nifty_fast/{SECRET}?side=P", json=sample("chartink_pe.json"))
    assert r.json()["status"] == "queued"


def test_indicator_stop_pct_saved_and_validated(client):
    csrf = login(client)
    base = {"csrf": csrf, "lots": "1", "ind_name": ["nifty_signal"], "ind_enabled_0": "1",
            "ind_chartink_0": "1", "ind_side_C_0": "1"}
    client.post("/admin/settings", data={**base, "ind_stop_0": "20"})
    ind = client.st.db.get_setting("indicators")[0]
    assert ind["stop_pct"] == "20"
    client.post("/admin/settings", data={**base, "ind_stop_0": "150"})
    assert client.st.db.get_setting("indicators")[0]["stop_pct"] == "20"  # rejected, unchanged
    client.post("/admin/settings", data={**base, "ind_stop_0": ""})
    assert "stop_pct" not in client.st.db.get_setting("indicators")[0]
    assert "Initial stop %" in client.get("/settings").text


def test_go1_strategies_seeded_with_20pct_stop(client):
    inds = {i["name"]: i for i in client.st.db.get_setting("indicators")}
    assert inds["go1_int"]["stop_pct"] == "20" and inds["go1_htf15"]["stop_pct"] == "20"
    assert "stop_pct" not in inds["cpr_am"]


def test_rotate_secret(client):
    csrf = login(client)
    client.post("/admin/rotate-secret", data={"csrf": csrf})
    assert client.post(CK + "?side=C", json=sample("chartink_ce.json")).status_code == 404
    new = client.st.route_secret()
    assert client.post(f"/webhooks/chartink/nifty_signal/{new}?side=C", json=sample("chartink_ce.json")).status_code == 202


def test_websocket_requires_session(client):
    from starlette.websockets import WebSocketDisconnect

    with pytest.raises(WebSocketDisconnect):
        with client.websocket_connect("/ws") as ws:
            ws.receive_text()
    login(client)
    with client.websocket_connect("/ws") as ws:
        data = json.loads(ws.receive_text())
        assert data["mode"] == "paper"


def test_same_origin_browser_post_is_accepted(client):
    # Browsers send Origin on POST; it must match the Host for admin writes to work.
    csrf = login(client)
    r = client.post("/admin/rotate-secret", data={"csrf": csrf},
                    headers={"origin": "http://testserver"}, follow_redirects=False)
    assert r.status_code == 303
    assert client.get("/settings").headers["referrer-policy"] == "same-origin"


def test_referrer_policy_does_not_make_browsers_send_null_origin(client):
    # "no-referrer" makes Chrome send `Origin: null` on same-origin form posts, which the
    # same-origin check rejects. Pages must use a policy that keeps the real Origin.
    login(client)
    page = client.get("/settings")
    assert "no-referrer" not in page.headers["referrer-policy"]
    assert 'content="no-referrer"' not in page.text


def test_chartink_alert_for_banknifty_only_is_ignored(client):
    body = sample("chartink_ce.json") | {"stocks": "BANKNIFTY", "trigger_prices": "51000"}
    r = client.post(CK + "?side=C", json=body)
    assert r.status_code == 202 and r.json()["reason"] == "SYMBOL_NOT_IN_ALERT"
    both = sample("chartink_ce.json") | {"stocks": "BANKNIFTY, NIFTY", "trigger_prices": "51000,24000",
                                         "triggered_at": "10:20 am"}
    assert client.post(CK + "?side=C", json=both).json()["status"] == "queued"
    statuses = [e["status"] for e in events(client)]
    assert statuses == ["REJECTED", "QUEUED"]


def test_existing_indicator_without_symbol_setting_defaults_to_nifty(client):
    inds = client.st.indicators()
    inds[0].pop("chartink_symbol", None)  # indicators saved by the first release
    client.st.db.set_setting("indicators", inds)
    body = sample("chartink_ce.json") | {"stocks": "BANKNIFTY"}
    assert client.post(CK + "?side=C", json=body).json()["reason"] == "SYMBOL_NOT_IN_ALERT"


def test_internal_strategies_seeded_once_and_preserved_on_save(client):
    inds = {i["name"]: i for i in client.st.indicators()}
    assert inds["macd"]["internal"] == "macd" and inds["bollinger"]["internal"] == "bollinger"
    assert inds["cpr"]["enabled"] is True and inds["cpr"]["chartink"] is False
    assert all(u["indicator"] not in ("macd", "bollinger", "cpr") for u in client.st.webhook_urls())
    csrf = login(client)
    form = {"csrf": csrf, "lots": "1", "ind_name": ["nifty_signal", "macd", ""],
            "ind_enabled_0": "1", "ind_chartink_0": "1", "ind_side_C_0": "1", "ind_side_P_0": "1",
            "ind_enabled_1": "1", "ind_side_C_1": "1", "ind_side_P_1": "1", "ind_internal_1": "macd"}
    assert client.post("/admin/settings", data=form, follow_redirects=False).status_code == 303
    saved = {i["name"]: i for i in client.st.indicators()}
    assert saved["macd"]["internal"] == "macd" and "cpr" not in saved
    client.st._init_settings()  # a restart must not bring removed strategies back
    assert "cpr" not in {i["name"] for i in client.st.indicators()}
    page = client.get("/settings").text
    assert "Internal strategy:" in page and "MACD histogram momentum" in page
    state = client.get("/api/state").json()
    assert state["signals"]["enabled"] is False
