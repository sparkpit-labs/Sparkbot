"""Unit, API, MCP, and local test-controller verification for swarmlite (WO #004 Part A).

MIT License (see repository root LICENSE).
"""

from __future__ import annotations

import importlib.util
import io
import json
import sqlite3
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from app.main import app
from app.services.roundtable_store import RoundtableStore
from app.services.swarmlite import SWARMLITE_AUDIT_FILENAME

ROOT = Path(__file__).resolve().parents[2]
_spec = importlib.util.spec_from_file_location("sparkbot_roundtable_swarmlite", ROOT / "tools" / "sparkbot-roundtable.py")
rt = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(rt)

BASE = "http://127.0.0.1:8000"
OWNER = {"X-Sparkbot-Local": "1"}


@pytest.fixture()
def data_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setenv("SPARKBOT_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("ROUNDTABLE_HOME", str(tmp_path / "profiles"))
    for name in (
        "SPARKBOT_ROUNDTABLE_JOBS_PER_HOUR",
        "SPARKBOT_SWARMLITE_MAX_AGENTS",
        "SPARKBOT_SWARMLITE_DEFAULT_TTL_SECONDS",
        "SPARKBOT_SWARMLITE_CONTROLLER_ENABLED",
        "SPARKBOT_SWARMLITE_CONTROLLER_URL",
        "SPARKBOT_SWARMLITE_CONTROLLER_TIMEOUT_MS",
        "COMMAND_CENTER_AUDIT_FILE",
        "SPARKBOT_URL",
        "SPARKBOT_SEAT_KEY",
        "ROUNDTABLE_PROFILE",
    ):
        monkeypatch.delenv(name, raising=False)
    return tmp_path


@pytest.fixture()
def client(data_dir: Path) -> TestClient:
    return TestClient(app, base_url=BASE)


def make_room(client: TestClient, name: str = "Planning") -> dict[str, Any]:
    response = client.post("/roundtable/rooms", json={"name": name}, headers=OWNER)
    assert response.status_code == 201, response.text
    return response.json()


def make_seat(client: TestClient, room_id: str, slug: str, name: str | None = None, **extra: Any) -> dict[str, Any]:
    body = {"display_name": name or slug.title(), "slug": slug, **extra}
    response = client.post(f"/roundtable/rooms/{room_id}/seats", json=body, headers=OWNER)
    assert response.status_code == 201, response.text
    return response.json()


def seat_headers(seat: dict[str, Any]) -> dict[str, str]:
    return {"Authorization": f"Bearer {seat['key']}"}


def activity_events(client: TestClient) -> list[dict[str, Any]]:
    response = client.get("/roundtable/activity", headers=OWNER)
    assert response.status_code == 200, response.text
    return response.json()["events"]


class LocalControllerStub:
    """In-process loopback HTTP test controller for verifying S8."""

    def __init__(self) -> None:
        self.allow: Any = True
        self.revoke: Any = False
        self.stop_all: Any = False
        self.controller_id: str | None = None
        self.raw_authorize_body: dict[str, Any] | None = None
        self.raw_authorize_status: int | None = None
        self.redirect_to: str | None = None
        self.reason = "ok"
        self.delay_seconds = 0.0
        self.on_authorize: Any = None
        self.on_stop: Any = None
        self.authorize_requests: list[dict[str, Any]] = []
        self.stop_notifications: list[dict[str, Any]] = []
        self._server: ThreadingHTTPServer | None = None
        self._thread: threading.Thread | None = None

    def start(self, port: int = 0) -> str:
        controller = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, format: str, *args: object) -> None:
                return

            def do_POST(self) -> None:
                length = int(self.headers.get("Content-Length", "0"))
                raw = self.rfile.read(length).decode("utf-8", "replace")
                payload = json.loads(raw) if raw else {}
                if controller.delay_seconds > 0:
                    time.sleep(controller.delay_seconds)
                if controller.redirect_to:
                    self.send_response(302)
                    self.send_header("Location", controller.redirect_to)
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
                if self.path == "/authorize":
                    controller.authorize_requests.append(payload)
                    if callable(controller.on_authorize):
                        controller.on_authorize(payload)
                    if controller.raw_authorize_body is not None:
                        body = controller.raw_authorize_body
                        status_code = controller.raw_authorize_status or 200
                    else:
                        body = {
                            "allow": controller.allow,
                            "revoke": controller.revoke,
                            "stop_all": controller.stop_all,
                            "reason": controller.reason,
                        }
                        if controller.controller_id is not None:
                            body["controller_id"] = controller.controller_id
                        status_code = 200 if controller.allow else 403
                    encoded = json.dumps(body).encode("utf-8")
                    self.send_response(status_code)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(encoded)))
                    self.end_headers()
                    self.wfile.write(encoded)
                    return
                if self.path == "/stop":
                    controller.stop_notifications.append(payload)
                    if callable(controller.on_stop):
                        controller.on_stop(payload)
                    encoded = json.dumps({"ack": True}).encode("utf-8")
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(encoded)))
                    self.end_headers()
                    self.wfile.write(encoded)
                    return
                self.send_response(404)
                self.end_headers()

        self._server = ThreadingHTTPServer(("127.0.0.1", port), Handler)
        bound_port = self._server.server_address[1]
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)
        self._thread.start()
        return f"http://127.0.0.1:{bound_port}"

    def stop(self) -> None:
        if self._server is not None:
            self._server.shutdown()
            self._server.server_close()
            self._server = None


# -- S1: No settings leaves existing behavior unchanged ----------------------


def test_s1_defaults_leave_existing_behavior_unchanged(client: TestClient) -> None:
    status = client.get("/roundtable/swarmlite/status", headers=OWNER).json()
    assert status["max_agents"] is None
    assert status["default_ttl_seconds"] is None
    assert status["stopped_all"] is False
    assert status["controller_enabled"] is False
    assert status["controller_url"] is None

    room = make_room(client)
    seats = [make_seat(client, room["id"], f"agent-{idx}") for idx in range(4)]
    assert all(seat["enabled"] is True and seat["expires_at"] is None and seat["tool_limit_mode"] == "off" for seat in seats)
    assert client.get("/roundtable/rooms", headers=OWNER).json()["rooms"][0]["seat_count"] == 4


# -- S2: Agent cap refuses extra spawns and logs them ------------------------


def test_s2_agent_cap_refuses_extra_spawns_and_logs(client: TestClient, data_dir: Path) -> None:
    updated = client.patch("/roundtable/swarmlite/settings", json={"max_agents": 2}, headers=OWNER)
    assert updated.status_code == 200
    assert updated.json()["max_agents"] == 2

    room1 = make_room(client, "Room 1")
    room2 = make_room(client, "Room 2")
    s1 = make_seat(client, room1["id"], "alpha")
    make_seat(client, room2["id"], "beta")

    refused = client.post(
        f"/roundtable/rooms/{room2['id']}/seats",
        json={"display_name": "Gamma", "slug": "gamma"},
        headers=OWNER,
    )
    assert refused.status_code == 409
    assert "Agent cap reached (2/2)" in refused.json()["detail"]

    # Cap survives restart (fresh store instance reading same SQLite file).
    fresh = RoundtableStore(data_dir)
    assert fresh.get_swarmlite_status()["max_agents"] == 2

    # Removing one agent frees capacity for a new spawn.
    assert client.delete(f"/roundtable/rooms/{room1['id']}/seats/{s1['id']}", headers=OWNER).status_code == 204
    make_seat(client, room2["id"], "gamma")

    codes = [event["decision_code"] for event in activity_events(client)]
    assert "spawn-allowed" in codes
    assert "spawn-refused" in codes


# -- S3: Expiry survives restart and blocks mentions, seating, and tool use --


def test_s3_expiry_survives_restart_and_blocks_mentions_seating_and_tools(client: TestClient, data_dir: Path) -> None:
    room = make_room(client)

    # Already-past expiry is rejected at creation time.
    bad = client.post(
        f"/roundtable/rooms/{room['id']}/seats",
        json={"display_name": "Past", "slug": "past", "expires_at": "2000-01-01T00:00:00Z"},
        headers=OWNER,
    )
    assert bad.status_code == 400

    seat = make_seat(client, room["id"], "temp", "Temp Agent", ttl_seconds=3600)
    assert seat["expires_at"] is not None

    # Create a pending job before expiry.
    client.post(f"/roundtable/rooms/{room['id']}/messages", json={"content": "@temp before expiry"}, headers=OWNER)

    # Force expiry in SQLite and reopen via a fresh TestClient/store (simulating restart).
    with sqlite3.connect(data_dir / "sparkbot_public.sqlite3") as db:
        db.execute("UPDATE roundtable_seats SET expires_at = '2000-01-01T00:00:00Z' WHERE id = ?", (seat["id"],))

    restarted = TestClient(app, base_url=BASE)

    # Seating / seat access blocked.
    assert restarted.get("/roundtable/seat/me", headers=seat_headers(seat)).status_code == 403
    assert restarted.get("/roundtable/seat/jobs/next", headers=seat_headers(seat)).status_code == 403
    assert restarted.post("/roundtable/seat/messages", json={"content": "hi"}, headers=seat_headers(seat)).status_code == 403
    assert restarted.post(f"/roundtable/rooms/{room['id']}/seats/{seat['id']}/rotate", headers=OWNER).status_code == 409

    # Mentions blocked (both direct @slug and @all).
    restarted.post(f"/roundtable/rooms/{room['id']}/messages", json={"content": "@temp hello?"}, headers=OWNER)
    restarted.post(f"/roundtable/rooms/{room['id']}/messages", json={"content": "@all hello?"}, headers=OWNER)
    msgs = restarted.get(f"/roundtable/rooms/{room['id']}/messages", headers=OWNER).json()["messages"]
    assert any("has expired and was not woken" in m["content"] for m in msgs)

    # Tool use blocked and logged.
    tool_resp = restarted.post(
        "/roundtable/seat/tools/check",
        json={"tool_name": "roundtable_read"},
        headers=seat_headers(seat),
    )
    assert tool_resp.status_code == 403
    assert "expired" in tool_resp.json()["detail"].lower()

    # Open pre-expiry job was expired automatically.
    with sqlite3.connect(data_dir / "sparkbot_public.sqlite3") as db:
        statuses = [row[0] for row in db.execute("SELECT status FROM roundtable_jobs WHERE seat_id = ?", (seat["id"],)).fetchall()]
    assert statuses == ["expired"]

    codes = [event["decision_code"] for event in activity_events(restarted)]
    assert "agent-expired" in codes
    assert "tool-blocked" in codes


# -- S4: Per-agent off switch survives restart -------------------------------


def test_s4_switch_off_survives_restart(client: TestClient, data_dir: Path) -> None:
    room = make_room(client)
    seat = make_seat(client, room["id"], "worker", "Worker")
    client.post(f"/roundtable/rooms/{room['id']}/messages", json={"content": "@worker start"}, headers=OWNER)

    off = client.patch(f"/roundtable/rooms/{room['id']}/seats/{seat['id']}", json={"enabled": False}, headers=OWNER)
    assert off.status_code == 200
    assert off.json()["enabled"] is False

    # Reopen via a fresh client/store (restart simulation).
    restarted = TestClient(app, base_url=BASE)
    seats = restarted.get(f"/roundtable/rooms/{room['id']}/seats", headers=OWNER).json()["seats"]
    assert seats[0]["enabled"] is False
    assert seats[0]["presence"] == "offline"

    # Seat is blocked from polling, posting, tools, and mentions.
    assert restarted.get("/roundtable/seat/me", headers=seat_headers(seat)).status_code == 403
    assert restarted.get("/roundtable/seat/jobs/next", headers=seat_headers(seat)).status_code == 403
    assert restarted.post("/roundtable/seat/tools/check", json={"tool_name": "roundtable_read"}, headers=seat_headers(seat)).status_code == 403
    restarted.post(f"/roundtable/rooms/{room['id']}/messages", json={"content": "@worker still off?"}, headers=OWNER)
    msgs = restarted.get(f"/roundtable/rooms/{room['id']}/messages", headers=OWNER).json()["messages"]
    assert any("is switched off" in m["content"] for m in msgs)

    codes = [event["decision_code"] for event in activity_events(restarted)]
    assert "agent-switched-off" in codes

    # Switching back on restores operation.
    on = restarted.patch(f"/roundtable/rooms/{room['id']}/seats/{seat['id']}", json={"enabled": True}, headers=OWNER)
    assert on.status_code == 200 and on.json()["enabled"] is True
    assert restarted.get("/roundtable/seat/me", headers=seat_headers(seat)).status_code == 200


# -- S5: Stop All and Resume -------------------------------------------------


def test_s5_stop_all_and_resume_across_rooms_and_restart(client: TestClient) -> None:
    room1 = make_room(client, "Meeting A")
    room2 = make_room(client, "Meeting B")
    s1 = make_seat(client, room1["id"], "alice")
    s2 = make_seat(client, room2["id"], "bob")

    client.post(f"/roundtable/rooms/{room1['id']}/messages", json={"content": "@alice work"}, headers=OWNER)
    claimed = client.get("/roundtable/seat/jobs/next", headers=seat_headers(s1)).json()["job"]
    client.post(f"/roundtable/rooms/{room2['id']}/messages", json={"content": "@bob work"}, headers=OWNER)

    stopped = client.post("/roundtable/stop-all", json={"reason": "operator drill"}, headers=OWNER)
    assert stopped.status_code == 200
    body = stopped.json()
    assert body["stopped_all"] is True
    assert body["stopped_rooms"] == 2
    assert body["cancelled_jobs"] == 2

    # Survives restart; rooms paused; per-room resume refused; seats/spawns locked.
    restarted = TestClient(app, base_url=BASE)
    assert restarted.get("/roundtable/swarmlite/status", headers=OWNER).json()["stopped_all"] is True
    assert restarted.get(f"/roundtable/rooms/{room1['id']}", headers=OWNER).json()["paused"] is True
    assert restarted.get(f"/roundtable/rooms/{room2['id']}", headers=OWNER).json()["paused"] is True
    assert restarted.post(f"/roundtable/rooms/{room1['id']}/pause", json={"paused": False}, headers=OWNER).status_code == 423
    assert restarted.get("/roundtable/seat/jobs/next", headers=seat_headers(s2)).status_code == 423
    assert restarted.post(
        f"/roundtable/seat/jobs/{claimed['id']}/complete",
        json={"claim_token": claimed["claim_token"], "content": "late"},
        headers=seat_headers(s1),
    ).status_code == 423
    assert restarted.post(
        f"/roundtable/rooms/{room1['id']}/seats",
        json={"display_name": "New", "slug": "new-agent"},
        headers=OWNER,
    ).status_code == 423

    # Normal local chat continues working even during Stop All.
    chat = restarted.post("/local/chat/sessions", json={"title": "Normal chat"})
    assert chat.status_code == 201
    chat_msg = restarted.post(
        f"/local/chat/sessions/{chat.json()['id']}/messages",
        json={"role": "operator", "content": "Chat still works"},
    )
    assert chat_msg.status_code == 201

    # Resume All restores normal operation.
    resumed = restarted.post("/roundtable/resume-all", headers=OWNER)
    assert resumed.status_code == 200
    assert resumed.json()["stopped_all"] is False
    assert resumed.json()["resumed_rooms"] == 2

    restarted.post(f"/roundtable/rooms/{room1['id']}/messages", json={"content": "@alice back online"}, headers=OWNER)
    resumed_job = restarted.get("/roundtable/seat/jobs/next", headers=seat_headers(s1))
    assert resumed_job.status_code == 200

    codes = [event["decision_code"] for event in activity_events(restarted)]
    assert "stop-all-activated" in codes
    assert "stop-all-resumed" in codes


# -- S6: Per-agent tool limits (enforce, observe, off) + MCP integration -----


def test_s6_per_agent_tool_limits_enforce_observe_off_and_mcp(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    room = make_room(client)
    seat = make_seat(
        client,
        room["id"],
        "helper",
        "Helper",
        tool_limit_mode="enforce",
        allowed_tools=["roundtable_read", "roundtable_whoami"],
    )

    # Enforce mode: allowed tool passes, disallowed tool blocked and logged.
    ok = client.post("/roundtable/seat/tools/check", json={"tool_name": "roundtable_read"}, headers=seat_headers(seat))
    assert ok.status_code == 200 and ok.json()["allowed"] is True and ok.json()["mode"] == "enforce"

    blocked = client.post("/roundtable/seat/tools/check", json={"tool_name": "roundtable_post"}, headers=seat_headers(seat))
    assert blocked.status_code == 403
    assert "blocked" in blocked.json()["detail"].lower()

    # Verify MCP server enforces per-agent tool limits end-to-end.
    def transport(method: str, url: str, body: dict | None, headers: dict[str, str]):
        path = url[len(BASE):]
        response = client.request(method, path, json=body, headers=headers)
        return response.status_code, (response.json() if response.content else None)

    monkeypatch.setattr(rt, "urllib_transport", transport)
    rt._write_private_json(rt.config_path("helper"), {"url": BASE, "key": seat["key"]})

    def run_mcp_call(tool_name: str, arguments: dict[str, Any]) -> dict[str, Any]:
        req = {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": tool_name, "arguments": arguments}}
        stdin = io.BytesIO((json.dumps(req) + "\n").encode("utf-8"))
        stdout = io.BytesIO()
        rt.McpServer(lambda: rt.Session("helper")).serve(stdin, stdout)
        return json.loads(stdout.getvalue().decode("utf-8").splitlines()[0])

    # Enforce blocks roundtable_post over MCP without posting a message.
    mcp_blocked = run_mcp_call("roundtable_post", {"content": "should not post"})
    assert mcp_blocked["result"]["isError"] is True
    assert client.get(f"/roundtable/rooms/{room['id']}/messages", headers=OWNER).json()["messages"] == []

    # Switch to observe mode: disallowed tool is logged but allowed to execute.
    client.patch(f"/roundtable/rooms/{room['id']}/seats/{seat['id']}", json={"tool_limit_mode": "observe"}, headers=OWNER)
    obs = client.post("/roundtable/seat/tools/check", json={"tool_name": "shell_exec"}, headers=seat_headers(seat))
    assert obs.status_code == 200
    assert obs.json()["allowed"] is True
    assert obs.json()["decision"] == "observed"
    assert obs.json()["logged"] is True

    mcp_observed = run_mcp_call("roundtable_post", {"content": "posted in observe mode"})
    assert mcp_observed["result"]["isError"] is False
    msgs = client.get(f"/roundtable/rooms/{room['id']}/messages", headers=OWNER).json()["messages"]
    assert any(m["content"] == "posted in observe mode" for m in msgs)

    # Switch to off mode: skips limit and does not log.
    before_count = len(activity_events(client))
    client.patch(f"/roundtable/rooms/{room['id']}/seats/{seat['id']}", json={"tool_limit_mode": "off"}, headers=OWNER)
    off = client.post("/roundtable/seat/tools/check", json={"tool_name": "shell_exec"}, headers=seat_headers(seat))
    assert off.status_code == 200
    assert off.json()["allowed"] is True
    assert off.json()["decision"] == "skipped"
    assert off.json()["logged"] is False
    assert len(activity_events(client)) == before_count

    codes = [event["decision_code"] for event in activity_events(client)]
    assert "tool-blocked" in codes
    assert "tool-observed" in codes


# -- S7: Activity log reuses CommandCenterSafetyEngine without secrets -------


def test_s7_activity_log_reuses_command_center_audit_and_redacts_secrets(client: TestClient, data_dir: Path) -> None:
    room = make_room(client)
    seat = make_seat(client, room["id"], "audit-bot", "Audit Bot", tool_limit_mode="enforce", allowed_tools=[])
    client.post("/roundtable/seat/tools/check", json={"tool_name": "terminal"}, headers=seat_headers(seat))
    client.patch(f"/roundtable/rooms/{room['id']}/seats/{seat['id']}", json={"enabled": False}, headers=OWNER)
    client.post("/roundtable/stop-all", json={"reason": "audit check"}, headers=OWNER)

    audit_path = data_dir / SWARMLITE_AUDIT_FILENAME
    assert audit_path.exists()
    raw_text = audit_path.read_text(encoding="utf-8")
    assert "rts_" not in raw_text
    assert seat["key"] not in raw_text

    events = activity_events(client)
    assert all(len(event["chain_hash"]) == 64 for event in events)
    codes = {event["decision_code"] for event in events}
    assert {"spawn-allowed", "tool-blocked", "agent-switched-off", "stop-all-activated"} <= codes


# -- S8: Local-only controller hook, fail-closed starts, stop & revoke -------


def test_s8_controller_hook_local_only_deny_timeout_stop_and_revoke(client: TestClient) -> None:
    # Off by default.
    assert client.get("/roundtable/swarmlite/status", headers=OWNER).json()["controller_enabled"] is False

    # Rejects remote URLs and credential-bearing URLs.
    for bad_url in ("https://example.com", "http://10.0.0.5:9000", "http://user:pass@127.0.0.1:9000", "ftp://127.0.0.1:21"):
        rejected = client.patch(
            "/roundtable/swarmlite/settings",
            json={"controller_url": bad_url, "controller_enabled": True},
            headers=OWNER,
        )
        assert rejected.status_code == 400, f"Expected 400 for {bad_url}, got {rejected.status_code}"

    controller = LocalControllerStub()
    url = controller.start()
    try:
        enabled = client.patch(
            "/roundtable/swarmlite/settings",
            json={"controller_url": url, "controller_enabled": True, "controller_timeout_ms": 500},
            headers=OWNER,
        )
        assert enabled.status_code == 200
        assert enabled.json()["controller_enabled"] is True

        room = make_room(client)

        # Allow path.
        controller.allow = True
        seat = make_seat(client, room["id"], "ctrl-bot", "Ctrl Bot")
        assert len(controller.authorize_requests) == 1
        assert controller.authorize_requests[-1]["event"] == "seat_start"

        # Denial blocks new seat starts AND job starts without breaking chat.
        controller.allow = False
        controller.reason = "policy denied start"
        denied_seat = client.post(
            f"/roundtable/rooms/{room['id']}/seats",
            json={"display_name": "Blocked", "slug": "blocked"},
            headers=OWNER,
        )
        assert denied_seat.status_code == 403
        assert "policy denied start" in denied_seat.json()["detail"]

        # Job start denied by controller cancels pending job gracefully.
        client.post(f"/roundtable/rooms/{room['id']}/messages", json={"content": "@ctrl-bot run task"}, headers=OWNER)
        denied_claim = client.get("/roundtable/seat/jobs/next", headers=seat_headers(seat))
        assert denied_claim.status_code == 204

        # Normal chat works while controller denies starts.
        session = client.post("/local/chat/sessions", json={"title": "Chat During Deny"}).json()
        assert client.post(
            f"/local/chat/sessions/{session['id']}/messages",
            json={"role": "operator", "content": "Chat unaffected by controller deny"},
        ).status_code == 201

        # Stop All notifies test controller.
        stop_resp = client.post("/roundtable/stop-all", json={"reason": "controller stop test"}, headers=OWNER)
        assert stop_resp.status_code == 200
        assert stop_resp.json()["controller_notified"] is True
        assert len(controller.stop_notifications) == 1
        assert controller.stop_notifications[0]["event"] == "stop_all"
        client.post("/roundtable/resume-all", headers=OWNER)

        # Controller revokes seat explicitly via /roundtable/swarmlite/revoke.
        revoke_resp = client.post(
            "/roundtable/swarmlite/revoke",
            json={"seat_id": seat["id"], "reason": "lease revoked by test controller"},
            headers=OWNER,
        )
        assert revoke_resp.status_code == 200
        assert revoke_resp.json()["revoked"] is True
        assert client.get("/roundtable/seat/me", headers=seat_headers(seat)).status_code == 401
        assert client.get(f"/roundtable/rooms/{room['id']}/seats", headers=OWNER).json()["seats"][0]["revoked"] is True

        # Inline revocation response from controller during job_start also revokes seat.
        controller.allow = True
        controller.revoke = False
        seat2 = make_seat(client, room["id"], "inline-rev", "Inline Rev")
        client.post(f"/roundtable/rooms/{room['id']}/messages", json={"content": "@inline-rev check"}, headers=OWNER)
        controller.allow = False
        controller.revoke = True
        controller.reason = "inline revoke"
        rev_claim = client.get("/roundtable/seat/jobs/next", headers=seat_headers(seat2))
        assert rev_claim.status_code == 403
        assert client.get("/roundtable/seat/me", headers=seat_headers(seat2)).status_code == 401
    finally:
        controller.stop()

    # Controller is now unreachable (stopped): new starts fail closed (503) without taking down chat!
    unreachable = client.post(
        f"/roundtable/rooms/{room['id']}/seats",
        json={"display_name": "NoResp", "slug": "no-resp"},
        headers=OWNER,
    )
    assert unreachable.status_code == 503
    assert "did not respond" in unreachable.json()["detail"].lower()

    chat2 = client.post("/local/chat/sessions", json={"title": "Chat During Outage"})
    assert chat2.status_code == 201
    assert client.post(
        f"/local/chat/sessions/{chat2.json()['id']}/messages",
        json={"role": "operator", "content": "Chat still alive when controller is down"},
    ).status_code == 201

    codes = {event["decision_code"] for event in activity_events(client)}
    assert {"controller-denied", "controller-stop-notified", "agent-revoked", "controller-unreachable"} <= codes


# -- Codex review fix verification (Fixes 1-7) -------------------------------


def test_fix1_controller_blocks_redirects_and_non_loopback_resolution(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    import socket as std_socket

    controller = LocalControllerStub()
    url = controller.start()
    try:
        client.patch(
            "/roundtable/swarmlite/settings",
            json={"controller_url": url, "controller_enabled": True, "controller_timeout_ms": 500},
            headers=OWNER,
        )
        room = make_room(client)

        # Redirect on /authorize is rejected fail-closed without following.
        controller.redirect_to = "https://example.com/off-loopback"
        denied = client.post(
            f"/roundtable/rooms/{room['id']}/seats",
            json={"display_name": "Redir", "slug": "redir"},
            headers=OWNER,
        )
        assert denied.status_code == 403
        assert "redirect" in denied.json()["detail"].lower()

        # Redirect on /stop fails safely without following.
        stop_resp = client.post("/roundtable/stop-all", json={"reason": "redirect test"}, headers=OWNER)
        assert stop_resp.status_code == 200
        assert stop_resp.json()["controller_notified"] is False
        client.post("/roundtable/resume-all", headers=OWNER)

        # Non-loopback DNS resolution for localhost fails closed before socket connect.
        controller.redirect_to = None
        client.patch(
            "/roundtable/swarmlite/settings",
            json={"controller_url": "http://localhost:19999", "controller_enabled": True},
            headers=OWNER,
        )
        monkeypatch.setattr(
            std_socket,
            "getaddrinfo",
            lambda host, port, *args, **kwargs: [(std_socket.AF_INET, std_socket.SOCK_STREAM, 6, "", ("93.184.216.34", int(port)))],
        )
        blocked_dns = client.post(
            f"/roundtable/rooms/{room['id']}/seats",
            json={"display_name": "NonLoop", "slug": "non-loop"},
            headers=OWNER,
        )
        assert blocked_dns.status_code == 503
    finally:
        controller.stop()


def test_fix2_backend_seat_operations_enforce_observe_and_off_tool_limits(client: TestClient) -> None:
    room = make_room(client)
    seat = make_seat(
        client,
        room["id"],
        "direct",
        "Direct",
        tool_limit_mode="enforce",
        allowed_tools=["roundtable_read"],
    )
    headers = seat_headers(seat)

    # Enforce: GET /seat/messages (roundtable_read) allowed; POST /seat/messages (roundtable_post) blocked at backend.
    assert client.get("/roundtable/seat/messages", headers=headers).status_code == 200
    blocked_post = client.post("/roundtable/seat/messages", json={"content": "blocked direct post"}, headers=headers)
    assert blocked_post.status_code == 403
    assert client.get(f"/roundtable/rooms/{room['id']}/messages", headers=OWNER).json()["messages"] == []

    # Enforce with empty allowed_tools blocks GET /seat/messages too.
    client.patch(f"/roundtable/rooms/{room['id']}/seats/{seat['id']}", json={"allowed_tools": []}, headers=OWNER)
    assert client.get("/roundtable/seat/messages", headers=headers).status_code == 403

    # Observe: logs violation once and permits both GET and POST at backend.
    client.patch(f"/roundtable/rooms/{room['id']}/seats/{seat['id']}", json={"tool_limit_mode": "observe"}, headers=OWNER)
    before = len(activity_events(client))
    assert client.post("/roundtable/seat/messages", json={"content": "observed direct post"}, headers=headers).status_code == 201
    after_obs = activity_events(client)
    assert len(after_obs) == before + 1
    assert after_obs[-1]["decision_code"] == "tool-observed"

    # Off: skips limit completely without adding audit events.
    client.patch(f"/roundtable/rooms/{room['id']}/seats/{seat['id']}", json={"tool_limit_mode": "off"}, headers=OWNER)
    before_off = len(activity_events(client))
    assert client.post("/roundtable/seat/messages", json={"content": "off mode direct post"}, headers=headers).status_code == 201
    assert len(activity_events(client)) == before_off


def test_fix3_runner_stays_dormant_on_stop_all_and_resumes_without_restart(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    def transport(method: str, url: str, body: dict | None, headers: dict[str, str]):
        path = url[len(BASE):].replace("wait=25", "wait=0")
        response = client.request(method, path, json=body, headers=headers)
        return response.status_code, (response.json() if response.content else None)

    monkeypatch.setattr(rt, "urllib_transport", transport)
    room = make_room(client)
    seat = make_seat(client, room["id"], "claude", "Claude")
    rt._write_private_json(rt.config_path("claude"), {"url": BASE, "key": seat["key"]})

    class StubAdapter:
        def __init__(self) -> None:
            self.calls: list[str] = []

        def run(self, prompt: str, checkpoint) -> str:
            self.calls.append(prompt)
            checkpoint()
            return f"reply #{len(self.calls)}"

    stop_event = threading.Event()
    adapter = StubAdapter()
    session = rt.Session("claude", transport=transport)
    store = rt.RunnerStore("claude", hourly_cap=12)
    runner = rt.Runner(session.client, adapter, store, "Claude", sleep=lambda _: time.sleep(0.05), stop_event=stop_event)

    def wait_for(predicate, timeout: float = 5.0) -> None:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if predicate():
                return
            time.sleep(0.05)
        raise AssertionError("Timed out waiting for runner state")

    with store:
        thread = threading.Thread(target=runner.run, kwargs={"once": False}, daemon=True)
        thread.start()
        try:
            # 1. Normal reply before Stop All.
            client.post(f"/roundtable/rooms/{room['id']}/messages", json={"content": "@claude before stop"}, headers=OWNER)
            wait_for(lambda: len(adapter.calls) == 1)

            # 2. Stop All: runner must stay alive in dormant mode (no crash/exit).
            assert client.post("/roundtable/stop-all", json={"reason": "runner dormancy drill"}, headers=OWNER).status_code == 200
            log_path = rt._home() / "roundtable-claude-runner.log"
            wait_for(lambda: log_path.exists() and "stopped_all_waiting" in log_path.read_text(encoding="utf-8"))
            assert thread.is_alive(), "Runner exited during Stop All instead of staying dormant"

            # 3. Resume All: the same runner automatically handles the next mention without restart.
            assert client.post("/roundtable/resume-all", headers=OWNER).status_code == 200
            client.post(f"/roundtable/rooms/{room['id']}/messages", json={"content": "@claude after resume"}, headers=OWNER)
            wait_for(lambda: len(adapter.calls) == 2)
            wait_for(
                lambda: any(
                    m["content"] == "reply #2"
                    for m in client.get(f"/roundtable/rooms/{room['id']}/messages", headers=OWNER).json()["messages"]
                )
            )
            assert "resumed_from_stop_all" in log_path.read_text(encoding="utf-8")
        finally:
            stop_event.set()
            thread.join(timeout=5)
            assert not thread.is_alive()


def test_fix4_shared_audit_chain_stays_monotonic_across_mixed_writers(
    client: TestClient, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from app.core.command_center import CommandCenterSafetyEngine, command_center_safety_engine

    shared_file = tmp_path / "shared-audit.jsonl"
    monkeypatch.setenv("COMMAND_CENTER_AUDIT_FILE", str(shared_file))
    prev_file = command_center_safety_engine._audit_file
    command_center_safety_engine._audit_file = shared_file
    command_center_safety_engine.reset_for_tests()
    try:
        # 1. Command Center event -> seq 1
        r1 = client.post(
            "/operator/command-center/actions",
            json={
                "action_id": "cc-1",
                "action_name": "cc-check-1",
                "action_class": "read",
                "feature": "chat_execution",
            },
        )
        assert r1.status_code == 200

        # 2. Swarmlite spawn event -> seq 2
        room = make_room(client)
        make_seat(client, room["id"], "chain-bot", "Chain Bot")

        # 3. Command Center event -> seq 3
        r2 = client.post(
            "/operator/command-center/actions",
            json={
                "action_id": "cc-2",
                "action_name": "cc-check-2",
                "action_class": "read",
                "feature": "chat_execution",
            },
        )
        assert r2.status_code == 200

        # 4. Swarmlite Stop All -> seq 4
        client.post("/roundtable/stop-all", json={"reason": "chain test"}, headers=OWNER)

        # 5. Fresh CommandCenterSafetyEngine writer pointing at the same file -> seq 5
        second_writer = CommandCenterSafetyEngine(audit_file=str(shared_file))
        second_writer.record_event(
            action_id="cc-3",
            action_name="swarmlite.external_check",
            action_class="swarmlite",
            feature="roundtable",
            decision_code="chain-verified",
            message="second writer stays linked",
        )

        records = [json.loads(line) for line in shared_file.read_text(encoding="utf-8").splitlines() if line.strip()]
        assert [rec["sequence"] for rec in records] == [1, 2, 3, 4, 5]
        hashes = [rec["chain_hash"] for rec in records]
        assert len(set(hashes)) == 5 and all(len(h) == 64 for h in hashes)
    finally:
        command_center_safety_engine.reset_for_tests()
        command_center_safety_engine._audit_file = prev_file


def test_fix5_claim_rechecks_expiry_and_controller_config_after_pending_authorize(
    client: TestClient, data_dir: Path
) -> None:
    controller = LocalControllerStub()
    url = controller.start()
    try:
        client.patch(
            "/roundtable/swarmlite/settings",
            json={"controller_url": url, "controller_enabled": True, "controller_timeout_ms": 2000},
            headers=OWNER,
        )
        room = make_room(client)
        seat = make_seat(client, room["id"], "expiring-mid-auth", "Expiring Mid Auth", ttl_seconds=3600)
        client.post(f"/roundtable/rooms/{room['id']}/messages", json={"content": "@expiring-mid-auth run"}, headers=OWNER)

        # Expire the seat while /authorize is in flight!
        def expire_during_authorize(payload: dict[str, Any]) -> None:
            if payload.get("event") == "job_start":
                with sqlite3.connect(data_dir / "sparkbot_public.sqlite3") as db:
                    db.execute("UPDATE roundtable_seats SET expires_at = '2000-01-01T00:00:00Z' WHERE id = ?", (seat["id"],))

        controller.on_authorize = expire_during_authorize
        claim_resp = client.get("/roundtable/seat/jobs/next", headers=seat_headers(seat))
        assert claim_resp.status_code == 403
        assert "expired" in claim_resp.json()["detail"].lower()

        with sqlite3.connect(data_dir / "sparkbot_public.sqlite3") as db:
            status_val = db.execute("SELECT status FROM roundtable_jobs WHERE seat_id = ?", (seat["id"],)).fetchone()[0]
        assert status_val == "expired"

        # Controller config changes while /authorize is in flight -> job is NOT claimed.
        controller.on_authorize = None
        seat2 = make_seat(client, room["id"], "cfg-change", "Cfg Change")
        client.post(f"/roundtable/rooms/{room['id']}/messages", json={"content": "@cfg-change run"}, headers=OWNER)

        def swap_controller_url(payload: dict[str, Any]) -> None:
            if payload.get("event") == "job_start":
                with sqlite3.connect(data_dir / "sparkbot_public.sqlite3") as db:
                    db.execute("UPDATE swarmlite_state SET controller_url = 'http://127.0.0.1:1' WHERE id = 1")

        controller.on_authorize = swap_controller_url
        claim_resp2 = client.get("/roundtable/seat/jobs/next", headers=seat_headers(seat2))
        assert claim_resp2.status_code == 204
    finally:
        controller.stop()


def test_fix6_cap_enforced_atomically_when_renewing_expired_seat(client: TestClient, data_dir: Path) -> None:
    client.patch("/roundtable/swarmlite/settings", json={"max_agents": 1}, headers=OWNER)
    room = make_room(client)
    seat_a = make_seat(client, room["id"], "seat-a", "Seat A", ttl_seconds=3600)

    # Expire seat_a so capacity becomes 0/1.
    with sqlite3.connect(data_dir / "sparkbot_public.sqlite3") as db:
        db.execute("UPDATE roundtable_seats SET expires_at = '2000-01-01T00:00:00Z' WHERE id = ?", (seat_a["id"],))

    # Create seat_b -> takes the 1/1 active slot.
    seat_b = make_seat(client, room["id"], "seat-b", "Seat B")
    assert client.get("/roundtable/swarmlite/status", headers=OWNER).json()["active_agents"] == 1

    # Attempting to renew seat_a (either via ttl_seconds or clearing expires_at) must be refused (409).
    renew_ttl = client.patch(
        f"/roundtable/rooms/{room['id']}/seats/{seat_a['id']}",
        json={"ttl_seconds": 3600},
        headers=OWNER,
    )
    assert renew_ttl.status_code == 409
    assert "Agent cap reached (1/1)" in renew_ttl.json()["detail"]

    renew_clear = client.patch(
        f"/roundtable/rooms/{room['id']}/seats/{seat_a['id']}",
        json={"expires_at": None},
        headers=OWNER,
    )
    assert renew_clear.status_code == 409
    assert client.get("/roundtable/swarmlite/status", headers=OWNER).json()["active_agents"] == 1

    # Removing seat_b frees the slot so renewing seat_a succeeds cleanly.
    assert client.delete(f"/roundtable/rooms/{room['id']}/seats/{seat_b['id']}", headers=OWNER).status_code == 204
    renewed = client.patch(
        f"/roundtable/rooms/{room['id']}/seats/{seat_a['id']}",
        json={"ttl_seconds": 3600},
        headers=OWNER,
    )
    assert renewed.status_code == 200
    assert renewed.json()["expired"] is False
    assert client.get("/roundtable/swarmlite/status", headers=OWNER).json()["active_agents"] == 1


def test_fix7_controller_contract_requester_role_per_agent_stop_and_controller_stop_all(
    client: TestClient, data_dir: Path
) -> None:
    controller = LocalControllerStub()
    url = controller.start()
    try:
        client.patch(
            "/roundtable/swarmlite/settings",
            json={"controller_url": url, "controller_enabled": True, "controller_timeout_ms": 1000},
            headers=OWNER,
        )
        room = make_room(client)

        # 1. Start decisions include requester and role on both seat_start and job_start.
        seat = make_seat(
            client,
            room["id"],
            "reviewer",
            "Reviewer",
            role="security-reviewer",
            requester="operator-lead",
        )
        assert controller.authorize_requests[-1]["event"] == "seat_start"
        assert controller.authorize_requests[-1]["role"] == "security-reviewer"
        assert controller.authorize_requests[-1]["requester"] == "operator-lead"

        client.post(
            f"/roundtable/rooms/{room['id']}/messages",
            json={"content": "@reviewer inspect diff", "sender_name": "Alice"},
            headers=OWNER,
        )
        assert client.get("/roundtable/seat/jobs/next", headers=seat_headers(seat)).status_code == 200
        assert controller.authorize_requests[-1]["event"] == "job_start"
        assert controller.authorize_requests[-1]["role"] == "security-reviewer"
        assert controller.authorize_requests[-1]["requester"] == "Alice"

        # 2. Per-agent stop notifications for switched_off, removed, and expired.
        client.patch(f"/roundtable/rooms/{room['id']}/seats/{seat['id']}", json={"enabled": False}, headers=OWNER)
        assert controller.stop_notifications[-1]["event"] == "agent_stop"
        assert controller.stop_notifications[-1]["scope"] == "agent"
        assert controller.stop_notifications[-1]["reason"] == "switched_off"
        assert controller.stop_notifications[-1]["role"] == "security-reviewer"

        client.delete(f"/roundtable/rooms/{room['id']}/seats/{seat['id']}", headers=OWNER)
        assert controller.stop_notifications[-1]["event"] == "agent_stop"
        assert controller.stop_notifications[-1]["reason"] == "removed"

        exp_seat = make_seat(client, room["id"], "ephemeral", "Ephemeral", ttl_seconds=3600)
        with sqlite3.connect(data_dir / "sparkbot_public.sqlite3") as db:
            db.execute("UPDATE roundtable_seats SET expires_at = '2000-01-01T00:00:00Z' WHERE id = ?", (exp_seat["id"],))
        client.get("/roundtable/swarmlite/status", headers=OWNER)
        assert controller.stop_notifications[-1]["event"] == "agent_stop"
        assert controller.stop_notifications[-1]["reason"] == "expired"

        # 3. Controller-initiated Stop All (direct endpoint) stops rooms without echo-looping back to controller.
        stops_before = len(controller.stop_notifications)
        ctrl_stop = client.post(
            "/roundtable/swarmlite/stop-all",
            json={"reason": "controller halt", "requester": "local-controller"},
            headers=OWNER,
        )
        assert ctrl_stop.status_code == 200
        assert ctrl_stop.json()["stopped_all"] is True
        assert ctrl_stop.json()["source"] == "controller"
        assert len(controller.stop_notifications) == stops_before
        assert client.get(f"/roundtable/rooms/{room['id']}", headers=OWNER).json()["paused"] is True

        client.post("/roundtable/resume-all", headers=OWNER)

        # 4. Inline controller Stop All during /authorize also activates Stop All.
        controller.allow = False
        controller.stop_all = True
        controller.reason = "inline controller stop"
        resp = client.post(
            f"/roundtable/rooms/{room['id']}/seats",
            json={"display_name": "Blocked", "slug": "blocked"},
            headers=OWNER,
        )
        assert resp.status_code == 423
        assert client.get("/roundtable/swarmlite/status", headers=OWNER).json()["stopped_all"] is True
    finally:
        controller.stop()


# -- Codex re-review fix verification (Issues 1-6) ---------------------------


def test_rereview_fix1_pinned_loopback_resolves_once_and_preserves_https_sni(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import socket as std_socket
    from app.services import swarmlite

    controller = LocalControllerStub()
    url = controller.start()
    try:
        port = int(url.rsplit(":", 1)[1])
        calls = 0

        def flaky_getaddrinfo(host, p, *args, **kwargs):
            nonlocal calls
            calls += 1
            if calls == 1:
                return [(std_socket.AF_INET, std_socket.SOCK_STREAM, 6, "", ("127.0.0.1", int(p)))]
            # A second resolution would escape loopback if the transport re-resolved.
            return [(std_socket.AF_INET, std_socket.SOCK_STREAM, 6, "", ("93.184.216.34", int(p)))]

        monkeypatch.setattr(std_socket, "getaddrinfo", flaky_getaddrinfo)
        hook = swarmlite.LocalControllerHook(f"http://localhost:{port}", timeout_ms=1000)
        decision = hook.authorize_start({"event": "seat_start", "slug": "pinned"})
        assert decision["allowed"] is True
        assert calls == 1, f"Expected exactly 1 DNS resolution, saw {calls}"
    finally:
        controller.stop()

    # Verify HTTPS pinned connection dials verified IP directly and preserves SNI/hostname verification.
    connected_to: list[tuple[str, int]] = []
    wrapped_hostnames: list[str | None] = []

    class FakeSock:
        def settimeout(self, timeout):
            return None

        def connect(self, addr):
            connected_to.append(addr)

        def close(self):
            return None

    class FakeContext:
        def wrap_socket(self, sock, *, server_hostname=None):
            wrapped_hostnames.append(server_hostname)
            return sock

    monkeypatch.setattr(std_socket, "socket", lambda family, socktype: FakeSock())
    conn = swarmlite._PinnedLoopbackHTTPSConnection(
        host="localhost",
        port=8443,
        addresses=[(std_socket.AF_INET, "127.0.0.1")],
        timeout=1.0,
        context=FakeContext(),  # type: ignore[arg-type]
    )
    conn.connect()
    assert connected_to == [("127.0.0.1", 8443)]
    assert wrapped_hostnames == ["localhost"]


def test_rereview_fix2_seat_policy_evaluated_atomically_inside_protected_ops(
    client: TestClient, data_dir: Path
) -> None:
    room = make_room(client)
    seat = make_seat(client, room["id"], "atomic-seat", "Atomic Seat")
    headers = seat_headers(seat)

    # Policy updates take effect immediately inside seat_post_message and seat_list_messages.
    store = RoundtableStore(data_dir)
    client.patch(
        f"/roundtable/rooms/{room['id']}/seats/{seat['id']}",
        json={"tool_limit_mode": "enforce", "allowed_tools": ["roundtable_read"]},
        headers=OWNER,
    )
    with pytest.raises(Exception, match="blocked"):
        store.seat_post_message(seat["id"], "should fail atomically", None)
    assert store.seat_list_messages(seat["id"]) == []

    # Stop All blocks heartbeat/complete atomically even with a previously authenticated seat dict.
    client.patch(f"/roundtable/rooms/{room['id']}/seats/{seat['id']}", json={"tool_limit_mode": "off"}, headers=OWNER)
    client.post(f"/roundtable/rooms/{room['id']}/messages", json={"content": "@atomic-seat work"}, headers=OWNER)
    job = client.get("/roundtable/seat/jobs/next", headers=headers).json()["job"]
    client.post("/roundtable/stop-all", json={"reason": "atomic stop"}, headers=OWNER)
    assert client.post(
        f"/roundtable/seat/jobs/{job['id']}/heartbeat",
        json={"claim_token": job["claim_token"], "note": "still going"},
        headers=headers,
    ).status_code == 423
    assert client.post(
        f"/roundtable/seat/jobs/{job['id']}/complete",
        json={"claim_token": job["claim_token"], "content": "late reply"},
        headers=headers,
    ).status_code == 423


def test_rereview_fix3_expiry_committed_once_and_lock_released_before_notify(
    client: TestClient, data_dir: Path
) -> None:
    controller = LocalControllerStub()
    url = controller.start()
    lock_acquired_in_callback: list[bool] = []

    def verify_db_unlocked(payload: dict[str, Any]) -> None:
        # Must be able to take a SQLite write lock inside the callback (zero lock held by Sparkbot!).
        conn = sqlite3.connect(data_dir / "sparkbot_public.sqlite3", timeout=0.5, isolation_level=None)
        try:
            conn.execute("BEGIN IMMEDIATE")
            conn.execute("ROLLBACK")
            lock_acquired_in_callback.append(True)
        finally:
            conn.close()

    controller.on_stop = verify_db_unlocked
    try:
        client.patch(
            "/roundtable/swarmlite/settings",
            json={"controller_url": url, "controller_enabled": True, "controller_timeout_ms": 2000},
            headers=OWNER,
        )
        room = make_room(client)
        seat = make_seat(client, room["id"], "once-exp", "Once Exp", ttl_seconds=3600)
        with sqlite3.connect(data_dir / "sparkbot_public.sqlite3") as db:
            db.execute("UPDATE roundtable_seats SET expires_at = '2000-01-01T00:00:00Z' WHERE id = ?", (seat["id"],))

        # Poll the expired seat multiple times across both /me and /jobs/next.
        assert client.get("/roundtable/seat/me", headers=seat_headers(seat)).status_code == 403
        assert client.get("/roundtable/seat/me", headers=seat_headers(seat)).status_code == 403
        assert client.get("/roundtable/seat/jobs/next", headers=seat_headers(seat)).status_code == 403

        expired_events = [e for e in activity_events(client) if e["decision_code"] == "agent-expired"]
        expired_stops = [s for s in controller.stop_notifications if s.get("event") == "agent_stop" and s.get("reason") == "expired"]
        assert len(expired_events) == 1
        assert len(expired_stops) == 1
        assert lock_acquired_in_callback == [True]
    finally:
        controller.stop()


def test_rereview_fix4_strict_controller_booleans_and_stale_controller_binding(
    client: TestClient, data_dir: Path
) -> None:
    controller = LocalControllerStub()
    url = controller.start()
    try:
        client.patch(
            "/roundtable/swarmlite/settings",
            json={"controller_url": url, "controller_enabled": True, "controller_timeout_ms": 2000},
            headers=OWNER,
        )
        room = make_room(client)
        seat = make_seat(client, room["id"], "strict-bool", "Strict Bool")

        # 1. String "false" for stop_all/revoke must NOT activate Stop All or revoke seat.
        controller.allow = False
        controller.stop_all = "false"
        controller.revoke = "false"
        denied = client.post(
            f"/roundtable/rooms/{room['id']}/seats",
            json={"display_name": "BadBool", "slug": "bad-bool"},
            headers=OWNER,
        )
        assert denied.status_code == 403
        assert client.get("/roundtable/swarmlite/status", headers=OWNER).json()["stopped_all"] is False

        # Non-boolean allow="true" must fail closed.
        controller.allow = "true"
        controller.stop_all = False
        controller.revoke = False
        denied2 = client.post(
            f"/roundtable/rooms/{room['id']}/seats",
            json={"display_name": "StrTrue", "slug": "str-true"},
            headers=OWNER,
        )
        assert denied2.status_code == 403

        # 2. Stale controller stop_all on seat_start (disabled mid-flight) must NOT trigger Stop All.
        controller.allow = False
        controller.stop_all = True
        controller.revoke = False
        controller.on_authorize = lambda _: client.patch(
            "/roundtable/swarmlite/settings", json={"controller_enabled": False}, headers=OWNER
        )
        stale_seat = client.post(
            f"/roundtable/rooms/{room['id']}/seats",
            json={"display_name": "StaleStop", "slug": "stale-stop"},
            headers=OWNER,
        )
        assert stale_seat.status_code == 409
        assert client.get("/roundtable/swarmlite/status", headers=OWNER).json()["stopped_all"] is False

        # 3. Stale controller revoke & stop_all on job_start (controller URL changed mid-flight) must NOT apply.
        controller.on_authorize = None
        client.patch(
            "/roundtable/swarmlite/settings",
            json={"controller_url": url, "controller_enabled": True},
            headers=OWNER,
        )
        client.post(f"/roundtable/rooms/{room['id']}/messages", json={"content": "@strict-bool job 1"}, headers=OWNER)
        controller.allow = False
        controller.stop_all = False
        controller.revoke = True
        controller.on_authorize = lambda payload: (
            client.patch(
                "/roundtable/swarmlite/settings",
                json={"controller_url": "http://127.0.0.1:1", "controller_enabled": True},
                headers=OWNER,
            )
            if payload.get("event") == "job_start"
            else None
        )
        assert client.get("/roundtable/seat/jobs/next", headers=seat_headers(seat)).status_code == 204
        assert client.get("/roundtable/seat/me", headers=seat_headers(seat)).status_code == 200

        # Same for stale stop_all on job_start.
        controller.on_authorize = None
        client.patch(
            "/roundtable/swarmlite/settings",
            json={"controller_url": url, "controller_enabled": True},
            headers=OWNER,
        )
        controller.allow = False
        controller.stop_all = True
        controller.revoke = False
        controller.on_authorize = lambda payload: (
            client.patch("/roundtable/swarmlite/settings", json={"controller_enabled": False}, headers=OWNER)
            if payload.get("event") == "job_start"
            else None
        )
        assert client.get("/roundtable/seat/jobs/next", headers=seat_headers(seat)).status_code == 204
        assert client.get("/roundtable/swarmlite/status", headers=OWNER).json()["stopped_all"] is False

        codes = [e["decision_code"] for e in activity_events(client)]
        assert "controller-command-ignored" in codes
    finally:
        controller.stop()


def test_rereview_fix5_rejects_malformed_controller_urls_at_config_and_runtime(
    client: TestClient, data_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    malformed = (
        "http://127.0.0.1:notaport",
        "http://127.0.0.1:99999",
        "http://127.0.0.1:0",
        "http://127.0.0.1:",
        "http://[::1]:",
        "http://127.0.0.1:8000?bad=1",
        "http://127.0.0.1:8000/has space",
    )
    for bad_url in malformed:
        resp = client.patch(
            "/roundtable/swarmlite/settings",
            json={"controller_url": bad_url, "controller_enabled": True},
            headers=OWNER,
        )
        assert resp.status_code == 400, f"Expected 400 for {bad_url!r}, got {resp.status_code}"

    room = make_room(client)

    # Corrupted persisted URL in SQLite fails closed with controlled 503 (never raw ValueError/500).
    client.patch(
        "/roundtable/swarmlite/settings",
        json={"controller_url": "http://127.0.0.1:19999", "controller_enabled": True},
        headers=OWNER,
    )
    with sqlite3.connect(data_dir / "sparkbot_public.sqlite3") as db:
        db.execute("UPDATE swarmlite_state SET controller_url = 'http://127.0.0.1:notaport' WHERE id = 1")
    corrupt_resp = client.post(
        f"/roundtable/rooms/{room['id']}/seats",
        json={"display_name": "CorruptUrl", "slug": "corrupt-url"},
        headers=OWNER,
    )
    assert corrupt_resp.status_code == 503

    # Invalid URL supplied via environment variables also fails closed with controlled 503.
    with sqlite3.connect(data_dir / "sparkbot_public.sqlite3") as db:
        db.execute("DELETE FROM swarmlite_state")
    monkeypatch.setenv("SPARKBOT_SWARMLITE_CONTROLLER_ENABLED", "1")
    monkeypatch.setenv("SPARKBOT_SWARMLITE_CONTROLLER_URL", "http://127.0.0.1:notaport")
    env_resp = client.post(
        f"/roundtable/rooms/{room['id']}/seats",
        json={"display_name": "EnvBadUrl", "slug": "env-bad-url"},
        headers=OWNER,
    )
    assert env_resp.status_code == 503


def test_rereview_fix6_rechecks_absolute_expiry_and_starts_relative_ttl_at_insert(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    from datetime import UTC, datetime, timedelta
    from app.services import roundtable_store

    current_time = [datetime(2026, 12, 12, 12, 0, 0, tzinfo=UTC)]
    monkeypatch.setattr(roundtable_store, "_now", lambda: current_time[0])

    controller = LocalControllerStub()
    url = controller.start()
    try:
        client.patch(
            "/roundtable/swarmlite/settings",
            json={"controller_url": url, "controller_enabled": True, "controller_timeout_ms": 2000},
            headers=OWNER,
        )
        room = make_room(client)

        # Advance the controlled clock by 30 seconds while /authorize is pending.
        def slow_authorize(_payload: dict[str, Any]) -> None:
            current_time[0] = current_time[0] + timedelta(seconds=30)

        controller.on_authorize = slow_authorize

        # 1. Absolute expires_at (10s in future at request start) elapses during /authorize -> rejected (400), no seat created.
        abs_exp = (current_time[0] + timedelta(seconds=10)).isoformat().replace("+00:00", "Z")
        elapsed = client.post(
            f"/roundtable/rooms/{room['id']}/seats",
            json={"display_name": "ElapsedAbs", "slug": "elapsed-abs", "expires_at": abs_exp},
            headers=OWNER,
        )
        assert elapsed.status_code == 400
        assert "elapsed" in elapsed.json()["detail"].lower()
        assert client.get("/roundtable/swarmlite/status", headers=OWNER).json()["active_agents"] == 0

        # 2. Relative ttl_seconds=10 starts at insert time -> returned seat is usable with full 10s TTL!
        rel = client.post(
            f"/roundtable/rooms/{room['id']}/seats",
            json={"display_name": "UsableTtl", "slug": "usable-ttl", "ttl_seconds": 10},
            headers=OWNER,
        )
        assert rel.status_code == 201
        created = rel.json()
        assert client.get("/roundtable/seat/me", headers=seat_headers(created)).status_code == 200
        assert client.get("/roundtable/swarmlite/status", headers=OWNER).json()["active_agents"] == 1
    finally:
        controller.stop()


# -- Codex v3 re-review fix verification (4 remaining issues) ----------------


def test_v4_fix1_revalidates_seat_key_inside_protected_ops_and_after_controller_trip(
    client: TestClient, data_dir: Path
) -> None:
    from app.services.roundtable_store import RoundtableUnauthorized

    room = make_room(client)
    seat = make_seat(client, room["id"], "rot-seat", "Rot Seat")
    store = RoundtableStore(data_dir)
    stale_snapshot = store.authenticate_seat(seat["key"], allow_inactive=True)
    assert stale_snapshot is not None and stale_snapshot.get("_key_hash")

    # Claim a job before rotation so heartbeat/complete/fail can also be checked.
    client.post(f"/roundtable/rooms/{room['id']}/messages", json={"content": "@rot-seat task 1"}, headers=OWNER)
    job = client.get("/roundtable/seat/jobs/next", headers=seat_headers(seat)).json()["job"]

    # Rotate key after stale_snapshot was authenticated.
    rotated = client.post(f"/roundtable/rooms/{room['id']}/seats/{seat['id']}/rotate", headers=OWNER).json()
    assert rotated["key"] != seat["key"]

    with pytest.raises(RoundtableUnauthorized):
        store.seat_list_messages(seat["id"], expected_key_hash=stale_snapshot["_key_hash"])
    with pytest.raises(RoundtableUnauthorized):
        store.seat_post_message(seat["id"], "stale post", None, expected_key_hash=stale_snapshot["_key_hash"])
    with pytest.raises(RoundtableUnauthorized):
        store.check_seat_tool(stale_snapshot, "roundtable_read")
    with pytest.raises(RoundtableUnauthorized):
        store.heartbeat(stale_snapshot, job["id"], job["claim_token"], "stale beat")
    with pytest.raises(RoundtableUnauthorized):
        store.complete(stale_snapshot, job["id"], job["claim_token"], "stale reply")
    with pytest.raises(RoundtableUnauthorized):
        store.fail(stale_snapshot, job["id"], job["claim_token"], "stale fail", False)

    # Rotate key DURING the controller /authorize round trip on GET /seat/jobs/next.
    controller = LocalControllerStub()
    url = controller.start()
    try:
        client.patch(
            "/roundtable/swarmlite/settings",
            json={"controller_url": url, "controller_enabled": True, "controller_timeout_ms": 2000},
            headers=OWNER,
        )
        client.post(f"/roundtable/rooms/{room['id']}/messages", json={"content": "@rot-seat task 2"}, headers=OWNER)
        controller.on_authorize = lambda payload: (
            client.post(f"/roundtable/rooms/{room['id']}/seats/{seat['id']}/rotate", headers=OWNER)
            if payload.get("event") == "job_start"
            else None
        )
        claim_resp = client.get("/roundtable/seat/jobs/next", headers=seat_headers(rotated))
        assert claim_resp.status_code == 401
        with sqlite3.connect(data_dir / "sparkbot_public.sqlite3") as db:
            pending_count = db.execute(
                "SELECT COUNT(*) FROM roundtable_jobs WHERE seat_id = ? AND status = 'pending'",
                (seat["id"],),
            ).fetchone()[0]
        assert pending_count == 1
    finally:
        controller.stop()


def test_v4_fix2_discards_denial_from_replaced_controller_and_leaves_job_pending(
    client: TestClient, data_dir: Path
) -> None:
    ctrl_old = LocalControllerStub()
    ctrl_new = LocalControllerStub()
    url_old = ctrl_old.start()
    url_new = ctrl_new.start()
    try:
        client.patch(
            "/roundtable/swarmlite/settings",
            json={"controller_url": url_old, "controller_enabled": True, "controller_timeout_ms": 2000},
            headers=OWNER,
        )
        room = make_room(client)
        seat = make_seat(client, room["id"], "swap-deny", "Swap Deny")
        client.post(f"/roundtable/rooms/{room['id']}/messages", json={"content": "@swap-deny evaluate"}, headers=OWNER)

        # Old controller denies, but is replaced by ctrl_new while its denial is in flight!
        ctrl_old.allow = False
        ctrl_old.reason = "stale denial from old controller"
        ctrl_old.on_authorize = lambda payload: (
            client.patch(
                "/roundtable/swarmlite/settings",
                json={"controller_url": url_new, "controller_enabled": True},
                headers=OWNER,
            )
            if payload.get("event") == "job_start"
            else None
        )
        first_poll = client.get("/roundtable/seat/jobs/next", headers=seat_headers(seat))
        assert first_poll.status_code == 204

        # Job must remain pending (NOT cancelled) so the newly configured controller can approve it.
        with sqlite3.connect(data_dir / "sparkbot_public.sqlite3") as db:
            statuses = [r[0] for r in db.execute("SELECT status FROM roundtable_jobs WHERE seat_id = ?", (seat["id"],)).fetchall()]
        assert statuses == ["pending"]

        ctrl_new.allow = True
        second_poll = client.get("/roundtable/seat/jobs/next", headers=seat_headers(seat))
        assert second_poll.status_code == 200
        assert second_poll.json()["job"]["trigger"]["content"] == "@swap-deny evaluate"
    finally:
        ctrl_old.stop()
        ctrl_new.stop()


def test_v4_fix3_rejects_missing_or_contradictory_allow_without_stop_or_revoke(
    client: TestClient,
) -> None:
    controller = LocalControllerStub()
    url = controller.start()
    try:
        client.patch(
            "/roundtable/swarmlite/settings",
            json={"controller_url": url, "controller_enabled": True, "controller_timeout_ms": 2000},
            headers=OWNER,
        )
        room = make_room(client)
        seat = make_seat(client, room["id"], "combo-seat", "Combo Seat")

        # 1. Missing allow field with stop_all=true must NOT trigger Stop All.
        controller.raw_authorize_body = {"stop_all": True, "reason": "missing allow"}
        controller.raw_authorize_status = 200
        assert client.post(
            f"/roundtable/rooms/{room['id']}/seats",
            json={"display_name": "MissAllow", "slug": "miss-allow"},
            headers=OWNER,
        ).status_code == 403
        assert client.get("/roundtable/swarmlite/status", headers=OWNER).json()["stopped_all"] is False

        # 2. Contradictory allow=true + stop_all=true must NOT trigger Stop All.
        controller.raw_authorize_body = {"allow": True, "stop_all": True, "reason": "contradictory"}
        assert client.post(
            f"/roundtable/rooms/{room['id']}/seats",
            json={"display_name": "ContraStop", "slug": "contra-stop"},
            headers=OWNER,
        ).status_code == 403
        assert client.get("/roundtable/swarmlite/status", headers=OWNER).json()["stopped_all"] is False

        # 3. Conflicting allow=true + allowed=false + stop_all=true must NOT trigger Stop All.
        controller.raw_authorize_body = {"allow": True, "allowed": False, "stop_all": True}
        assert client.post(
            f"/roundtable/rooms/{room['id']}/seats",
            json={"display_name": "ConflictBool", "slug": "conflict-bool"},
            headers=OWNER,
        ).status_code == 403
        assert client.get("/roundtable/swarmlite/status", headers=OWNER).json()["stopped_all"] is False

        # 4. Contradictory allow=true + revoke=true on job_start must NOT revoke the seat.
        client.post(f"/roundtable/rooms/{room['id']}/messages", json={"content": "@combo-seat go"}, headers=OWNER)
        controller.raw_authorize_body = {"allow": True, "revoke": True, "reason": "contradictory revoke"}
        assert client.get("/roundtable/seat/jobs/next", headers=seat_headers(seat)).status_code == 204
        assert client.get("/roundtable/seat/me", headers=seat_headers(seat)).status_code == 200
    finally:
        controller.stop()


def test_v4_fix4_audits_concurrent_cap_refusal_from_final_transaction(
    client: TestClient, data_dir: Path
) -> None:
    controller = LocalControllerStub()
    url = controller.start()
    try:
        client.patch(
            "/roundtable/swarmlite/settings",
            json={"max_agents": 1, "controller_url": url, "controller_enabled": True, "controller_timeout_ms": 2000},
            headers=OWNER,
        )
        room = make_room(client)

        # Synchronize two concurrent spawns so both pass Tx 1 (0/1 active) and race into Tx 2.
        barrier = threading.Barrier(2, timeout=5)
        controller.on_authorize = lambda payload: barrier.wait() if payload.get("event") == "seat_start" else None

        results: list[int] = []
        lock = threading.Lock()

        def worker(slug: str) -> None:
            local_client = TestClient(app, base_url=BASE)
            resp = local_client.post(
                f"/roundtable/rooms/{room['id']}/seats",
                json={"display_name": slug.title(), "slug": slug},
                headers=OWNER,
            )
            with lock:
                results.append(resp.status_code)

        t1 = threading.Thread(target=worker, args=("racer-1",))
        t2 = threading.Thread(target=worker, args=("racer-2",))
        t1.start()
        t2.start()
        t1.join(timeout=10)
        t2.join(timeout=10)

        assert sorted(results) == [201, 409]
        refusals = [
            e
            for e in activity_events(client)
            if e["decision_code"] == "spawn-refused"
            and isinstance(e.get("payload"), dict)
            and e["payload"].get("reason") == "agent_cap_reached"
        ]
        assert len(refusals) == 1
    finally:
        controller.stop()


def test_v5_fix1_polling_key_rotation_blocks_denial_stop_all_and_revoke(
    client: TestClient, data_dir: Path
) -> None:
    controller = LocalControllerStub()
    url = controller.start()
    try:
        client.patch(
            "/roundtable/swarmlite/settings",
            json={"controller_url": url, "controller_enabled": True, "controller_timeout_ms": 2000},
            headers=OWNER,
        )
        room = make_room(client)
        current_seat = make_seat(client, room["id"], "rot-branch", "Rotate Branch")
        client.post(f"/roundtable/rooms/{room['id']}/messages", json={"content": "@rot-branch check"}, headers=OWNER)

        latest_seat: dict = {"seat": current_seat}

        def rotate_during_job_start(payload: dict) -> None:
            if payload.get("event") == "job_start":
                resp = client.post(
                    f"/roundtable/rooms/{room['id']}/seats/{current_seat['id']}/rotate",
                    headers=OWNER,
                )
                assert resp.status_code == 200
                latest_seat["seat"] = resp.json()

        controller.on_authorize = rotate_during_job_start

        # 1. Denial branch: rotated key must fail with 401 and leave the job pending.
        controller.allow = False
        controller.revoke = False
        controller.stop_all = False
        controller.reason = "denied mid-rotation"
        stale = latest_seat["seat"]
        deny_resp = client.get("/roundtable/seat/jobs/next", headers=seat_headers(stale))
        assert deny_resp.status_code == 401
        assert latest_seat["seat"]["key"] != stale["key"]
        with sqlite3.connect(data_dir / "sparkbot_public.sqlite3") as db:
            statuses = [r[0] for r in db.execute("SELECT status FROM roundtable_jobs WHERE seat_id = ?", (current_seat["id"],)).fetchall()]
        assert statuses == ["pending"]

        # 2. Inline revoke branch: rotated key must fail with 401 without revoking the seat or cancelling the job.
        controller.allow = False
        controller.revoke = True
        controller.stop_all = False
        controller.reason = "revoke mid-rotation"
        stale = latest_seat["seat"]
        revoke_resp = client.get("/roundtable/seat/jobs/next", headers=seat_headers(stale))
        assert revoke_resp.status_code == 401
        assert latest_seat["seat"]["key"] != stale["key"]
        assert client.get("/roundtable/seat/me", headers=seat_headers(latest_seat["seat"])).status_code == 200
        with sqlite3.connect(data_dir / "sparkbot_public.sqlite3") as db:
            statuses = [r[0] for r in db.execute("SELECT status FROM roundtable_jobs WHERE seat_id = ?", (current_seat["id"],)).fetchall()]
        assert statuses == ["pending"]

        # 3. Inline Stop All branch: rotated key must fail with 401 without activating Stop All or cancelling the job.
        controller.allow = False
        controller.revoke = False
        controller.stop_all = True
        controller.reason = "stop_all mid-rotation"
        stale = latest_seat["seat"]
        stop_resp = client.get("/roundtable/seat/jobs/next", headers=seat_headers(stale))
        assert stop_resp.status_code == 401
        assert latest_seat["seat"]["key"] != stale["key"]
        assert client.get("/roundtable/swarmlite/status", headers=OWNER).json()["stopped_all"] is False
        assert client.get(f"/roundtable/rooms/{room['id']}", headers=OWNER).json()["paused"] is False
        with sqlite3.connect(data_dir / "sparkbot_public.sqlite3") as db:
            statuses = [r[0] for r in db.execute("SELECT status FROM roundtable_jobs WHERE seat_id = ?", (current_seat["id"],)).fetchall()]
        assert statuses == ["pending"]

        # 4. Direct owner/controller Stop All and revoke endpoints continue to work normally.
        controller.on_authorize = None
        controller.allow = True
        controller.stop_all = False
        assert client.post(
            "/roundtable/swarmlite/stop-all",
            json={"reason": "direct stop", "source": "controller"},
            headers=OWNER,
        ).status_code == 200
        assert client.get("/roundtable/swarmlite/status", headers=OWNER).json()["stopped_all"] is True
        assert client.post("/roundtable/resume-all", headers=OWNER).status_code == 200
        assert client.post(
            "/roundtable/swarmlite/revoke",
            json={"seat_id": current_seat["id"], "reason": "direct revoke"},
            headers=OWNER,
        ).status_code == 200
        assert client.get("/roundtable/seat/me", headers=seat_headers(latest_seat["seat"])).status_code == 401
    finally:
        controller.stop()


def test_controller_held_stop_all_atomic_revoke_and_resume_hold(
    client: TestClient, data_dir: Path
) -> None:
    """Controller-held Stop All commits stop + exact-ID revocations (including in-flight
    seat IDs) in one transaction, keeps ordinary owner Stop All reversible, and holds
    Resume All closed until the local controller authorizes clearing that exact stop."""
    room = make_room(client, "Controller Stop Hold")
    controller = LocalControllerStub()
    url = controller.start()
    try:
        assert client.patch(
            "/roundtable/swarmlite/settings",
            json={"controller_enabled": True, "controller_url": url, "controller_timeout_ms": 5000},
            headers=OWNER,
        ).status_code == 200
        existing = make_seat(client, room["id"], "existing", "Existing")

        # 1. Ordinary owner Stop All stays reversible without consulting the controller.
        auth_before = len(controller.authorize_requests)
        owner_stop = client.post("/roundtable/stop-all", json={"reason": "owner pause"}, headers=OWNER)
        assert owner_stop.status_code == 200
        assert owner_stop.json()["controller_stop_held"] is False
        assert owner_stop.json()["stop_id"] is None
        controller.allow = False  # Controller would deny if consulted, but owner Stop All is reversible.
        owner_resume = client.post("/roundtable/resume-all", headers=OWNER)
        assert owner_resume.status_code == 200
        assert owner_resume.json()["stopped_all"] is False
        assert len(controller.authorize_requests) == auth_before
        assert client.get("/roundtable/seat/me", headers=seat_headers(existing)).status_code == 200
        controller.allow = True

        # 2. Controller-held Stop All commits stop + exact-ID revocations (existing + in-flight).
        inflight_id = "inflight_stop_seat_01"
        ctrl_stop = client.post(
            "/roundtable/swarmlite/stop-all",
            json={
                "reason": "controller retire all",
                "source": "controller",
                "stop_id": "ctrl-stop-1",
                "revoke_seat_ids": [existing["id"], inflight_id],
            },
            headers=OWNER,
        )
        assert ctrl_stop.status_code == 200
        body = ctrl_stop.json()
        assert body["stopped_all"] is True
        assert body["controller_stop_held"] is True
        assert body["stop_id"] == "ctrl-stop-1"
        assert body["revoked_seat_ids"] == [existing["id"], inflight_id]
        # Existing seat is already revoked in the same transaction; in-flight ID is tombstoned.
        assert client.get("/roundtable/seat/me", headers=seat_headers(existing)).status_code == 401
        recheck_inflight = client.post(
            "/roundtable/swarmlite/revoke",
            json={"seat_id": inflight_id, "reason": "confirm tombstone"},
            headers=OWNER,
        )
        assert recheck_inflight.status_code == 200
        assert recheck_inflight.json()["already_revoked"] is True
        assert recheck_inflight.json()["seat_exists"] is False

        # Ordinary owner Stop All on top of a controller-held stop must NOT clear the hold.
        owner_overlay = client.post("/roundtable/stop-all", json={"reason": "owner overlay"}, headers=OWNER)
        assert owner_overlay.status_code == 200
        assert owner_overlay.json()["controller_stop_held"] is True
        assert owner_overlay.json()["stop_id"] == "ctrl-stop-1"

        # 3. Controller denial holds Resume All blocked (423) and survives backend restart.
        controller.allow = False
        controller.reason = "retirements still pending"
        denied_resume = client.post("/roundtable/resume-all", headers=OWNER)
        assert denied_resume.status_code == 423
        assert controller.authorize_requests[-1]["event"] == "resume_all"
        assert controller.authorize_requests[-1]["stop_id"] == "ctrl-stop-1"

        restarted = TestClient(app, base_url=BASE)
        status_after_restart = restarted.get("/roundtable/swarmlite/status", headers=OWNER).json()
        assert status_after_restart["stopped_all"] is True
        assert status_after_restart["controller_stop_held"] is True
        assert status_after_restart["controller_stop_id"] == "ctrl-stop-1"

        # 4. Unreachable controller keeps the hold closed (503).
        orig_port = int(url.rsplit(":", 1)[1])
        controller.stop()
        unreach_resume = restarted.post("/roundtable/resume-all", headers=OWNER)
        assert unreach_resume.status_code == 503
        assert restarted.get("/roundtable/swarmlite/status", headers=OWNER).json()["stopped_all"] is True

        # 5. Switching to a DIFFERENT replacement controller MUST NOT release the originating hold (423),
        #    and the replacement controller must NEVER even be consulted.
        replacement = LocalControllerStub()
        replacement_url = replacement.start()
        try:
            assert restarted.patch(
                "/roundtable/swarmlite/settings",
                json={"controller_enabled": True, "controller_url": replacement_url, "controller_timeout_ms": 5000},
                headers=OWNER,
            ).status_code == 200
            wrong_ctrl_resume = restarted.post("/roundtable/resume-all", headers=OWNER)
            assert wrong_ctrl_resume.status_code == 423
            assert replacement.authorize_requests == []
            st_bound = restarted.get("/roundtable/swarmlite/status", headers=OWNER).json()
            assert st_bound["stopped_all"] is True
            assert st_bound["controller_stop_held"] is True
            assert st_bound["controller_stop_id"] == "ctrl-stop-1"
            assert st_bound["controller_stop_url"] == url
        finally:
            replacement.stop()

        # 6. Restoring the originating controller URL and authorizing resume succeeds (200)
        #    while the revoked seat remains permanently blocked (401).
        controller_restored = LocalControllerStub()
        restored_url = controller_restored.start(port=orig_port)
        assert restored_url == url
        try:
            assert restarted.patch(
                "/roundtable/swarmlite/settings",
                json={"controller_enabled": True, "controller_url": restored_url, "controller_timeout_ms": 5000},
                headers=OWNER,
            ).status_code == 200
            ok_resume = restarted.post("/roundtable/resume-all", headers=OWNER)
            assert ok_resume.status_code == 200
            assert ok_resume.json()["stopped_all"] is False
            assert ok_resume.json()["controller_stop_held"] is False
            assert ok_resume.json()["controller_stop_id"] is None
            assert ok_resume.json()["controller_stop_url"] is None
            assert restarted.get("/roundtable/seat/me", headers=seat_headers(existing)).status_code == 401
        finally:
            controller_restored.stop()
    finally:
        controller.stop()


def test_newer_stop_all_during_resume_authorization_blocks_delayed_approval(
    client: TestClient,
) -> None:
    """If a newer Stop All arrives while Resume All authorization is in flight, the delayed
    approval for the old stop_id must NOT clear the newer Stop All."""
    room = make_room(client, "Resume Stop Race")
    controller = LocalControllerStub()
    url = controller.start()
    try:
        assert client.patch(
            "/roundtable/swarmlite/settings",
            json={"controller_enabled": True, "controller_url": url, "controller_timeout_ms": 5000},
            headers=OWNER,
        ).status_code == 200
        first = client.post(
            "/roundtable/swarmlite/stop-all",
            json={"reason": "first stop", "source": "controller", "stop_id": "stop-race-1"},
            headers=OWNER,
        )
        assert first.status_code == 200
        assert first.json()["stop_id"] == "stop-race-1"

        entered = threading.Event()
        release = threading.Event()

        def _hold_resume(payload: dict[str, Any]) -> None:
            if payload.get("event") == "resume_all" and payload.get("stop_id") == "stop-race-1":
                entered.set()
                release.wait(timeout=10)

        controller.on_authorize = _hold_resume

        from concurrent.futures import ThreadPoolExecutor

        with ThreadPoolExecutor(max_workers=1) as pool:
            resume_future = pool.submit(client.post, "/roundtable/resume-all", headers=OWNER)
            assert entered.wait(timeout=5)
            # Newer controller Stop All arrives while resume for stop-race-1 is waiting.
            second = client.post(
                "/roundtable/swarmlite/stop-all",
                json={"reason": "second stop", "source": "controller", "stop_id": "stop-race-2"},
                headers=OWNER,
            )
            assert second.status_code == 200
            assert second.json()["stop_id"] == "stop-race-2"
            release.set()
            delayed_resume = resume_future.result(timeout=10)

        assert delayed_resume.status_code == 423
        status_now = client.get("/roundtable/swarmlite/status", headers=OWNER).json()
        assert status_now["stopped_all"] is True
        assert status_now["controller_stop_held"] is True
        assert status_now["controller_stop_id"] == "stop-race-2"
        assert client.get(f"/roundtable/rooms/{room['id']}", headers=OWNER).json()["paused"] is True

        # A fresh Resume All targeting stop-race-2 now succeeds cleanly.
        controller.on_authorize = None
        fresh_resume = client.post("/roundtable/resume-all", headers=OWNER)
        assert fresh_resume.status_code == 200
        assert fresh_resume.json()["stopped_all"] is False
        assert fresh_resume.json()["controller_stop_held"] is False
    finally:
        controller.stop()


def test_late_inline_denial_preserves_correlated_controller_stop_id(
    client: TestClient,
) -> None:
    """A delayed inline denial (with or without stop_id) must never replace an active
    correlated controller-held stop ID, and an uncorrelated inline denial without an
    existing hold must not invent a synthetic hold ID."""
    room = make_room(client, "Inline Stop Preserve")
    controller = LocalControllerStub()
    url = controller.start()
    try:
        assert client.patch(
            "/roundtable/swarmlite/settings",
            json={"controller_enabled": True, "controller_url": url, "controller_timeout_ms": 5000},
            headers=OWNER,
        ).status_code == 200

        # 1. Uncorrelated inline denial when no hold is active stops agents without inventing a hold ID.
        controller.allow = False
        controller.stop_all = True
        controller.reason = "uncorrelated inline stop"
        resp_uncorr = client.post(
            f"/roundtable/rooms/{room['id']}/seats",
            json={"display_name": "Uncorr", "slug": "uncorr"},
            headers=OWNER,
        )
        assert resp_uncorr.status_code == 423
        st_uncorr = client.get("/roundtable/swarmlite/status", headers=OWNER).json()
        assert st_uncorr["stopped_all"] is True
        assert st_uncorr["controller_stop_held"] is False
        assert st_uncorr["controller_stop_id"] is None
        assert client.post("/roundtable/resume-all", headers=OWNER).status_code == 200

        # 2. Delayed inline denial arriving AFTER a correlated controller Stop All must preserve the active stop ID.
        entered = threading.Event()
        release = threading.Event()

        def _delay_inline(payload: dict[str, Any]) -> None:
            if payload.get("event") == "seat_start" and payload.get("slug") == "inflight":
                entered.set()
                release.wait(timeout=10)

        controller.allow = False
        controller.stop_all = True
        controller.reason = "delayed inline halt"
        controller.on_authorize = _delay_inline

        from concurrent.futures import ThreadPoolExecutor

        with ThreadPoolExecutor(max_workers=1) as pool:
            seat_fut = pool.submit(
                client.post,
                f"/roundtable/rooms/{room['id']}/seats",
                json={"display_name": "Inflight", "slug": "inflight"},
                headers=OWNER,
            )
            assert entered.wait(timeout=5)
            ctrl_stop = client.post(
                "/roundtable/swarmlite/stop-all",
                json={"reason": "correlated stop", "source": "controller", "stop_id": "ctrl-corr-1"},
                headers=OWNER,
            )
            assert ctrl_stop.status_code == 200
            assert ctrl_stop.json()["stop_id"] == "ctrl-corr-1"
            release.set()
            seat_resp = seat_fut.result(timeout=10)

        assert seat_resp.status_code == 423
        st_after = client.get("/roundtable/swarmlite/status", headers=OWNER).json()
        assert st_after["stopped_all"] is True
        assert st_after["controller_stop_held"] is True
        assert st_after["controller_stop_id"] == "ctrl-corr-1"
        assert st_after["controller_stop_url"] == url

        # 3. Controller authorizes resume for ctrl-corr-1 cleanly.
        controller.on_authorize = None
        controller.allow = True
        controller.stop_all = False
        res_ok = client.post("/roundtable/resume-all", headers=OWNER)
        assert res_ok.status_code == 200
        assert res_ok.json()["stopped_all"] is False
    finally:
        controller.stop()


def test_stale_stop_generation_rejected_and_repeat_delivery_idempotent(
    client: TestClient,
) -> None:
    """Sparkbot validates controller-scoped stop_generation inside the hold transaction:
    a late older Stop All cannot overwrite a newer stop, repeated delivery of the active
    stop is idempotent, and a late duplicate of an already-cleared stop is ignored."""
    room = make_room(client, "Stop Generation Order")
    controller = LocalControllerStub()
    url = controller.start()
    try:
        assert client.patch(
            "/roundtable/swarmlite/settings",
            json={"controller_enabled": True, "controller_url": url, "controller_timeout_ms": 5000},
            headers=OWNER,
        ).status_code == 200
        seat = make_seat(client, room["id"], "worker", "Worker")

        # Newer generation (2) commits first.
        gen2 = client.post(
            "/roundtable/swarmlite/stop-all",
            json={"reason": "gen 2 stop", "source": "controller", "stop_id": "stop-gen-2", "stop_generation": 2},
            headers=OWNER,
        )
        assert gen2.status_code == 200
        assert gen2.json()["applied"] is True
        assert gen2.json()["stop_id"] == "stop-gen-2"
        seq_after_gen2 = gen2.json()["stop_seq"]

        # Older generation (1) arrives late -> ignored; gen 2 hold stays intact!
        gen1_late = client.post(
            "/roundtable/swarmlite/stop-all",
            json={"reason": "gen 1 late", "source": "controller", "stop_id": "stop-gen-1", "stop_generation": 1},
            headers=OWNER,
        )
        assert gen1_late.status_code == 200
        assert gen1_late.json()["applied"] is False
        assert gen1_late.json()["stale"] is True
        st_mid = client.get("/roundtable/swarmlite/status", headers=OWNER).json()
        assert st_mid["stopped_all"] is True
        assert st_mid["controller_stop_held"] is True
        assert st_mid["controller_stop_id"] == "stop-gen-2"
        assert st_mid["stop_seq"] == seq_after_gen2

        # Conflicting stop_id at the SAME generation (2) MUST NOT displace the active hold!
        gen2_conflict = client.post(
            "/roundtable/swarmlite/stop-all",
            json={"reason": "gen 2 conflict", "source": "controller", "stop_id": "stop-gen-2-conflict", "stop_generation": 2},
            headers=OWNER,
        )
        assert gen2_conflict.status_code == 200
        assert gen2_conflict.json()["applied"] is False
        assert gen2_conflict.json()["stale"] is True
        st_conflict = client.get("/roundtable/swarmlite/status", headers=OWNER).json()
        assert st_conflict["stopped_all"] is True
        assert st_conflict["controller_stop_held"] is True
        assert st_conflict["controller_stop_id"] == "stop-gen-2"
        assert st_conflict["stop_seq"] == seq_after_gen2

        # Repeated delivery of gen 2 with exact-ID revoke is idempotent (keeps stop_id and stop_seq).
        gen2_repeat = client.post(
            "/roundtable/swarmlite/stop-all",
            json={
                "reason": "gen 2 retry",
                "source": "controller",
                "stop_id": "stop-gen-2",
                "stop_generation": 2,
                "revoke_seat_ids": [seat["id"]],
            },
            headers=OWNER,
        )
        assert gen2_repeat.status_code == 200
        assert gen2_repeat.json()["applied"] is True
        assert gen2_repeat.json()["already_applied"] is True
        assert gen2_repeat.json()["stop_id"] == "stop-gen-2"
        assert gen2_repeat.json()["stop_seq"] == seq_after_gen2
        assert gen2_repeat.json()["revoked_seat_ids"] == [seat["id"]]
        assert client.get("/roundtable/seat/me", headers=seat_headers(seat)).status_code == 401

        # Clear gen 2 via Resume All.
        assert client.post("/roundtable/resume-all", headers=OWNER).status_code == 200
        assert client.get("/roundtable/swarmlite/status", headers=OWNER).json()["stopped_all"] is False

        # Late duplicate of already-cleared gen 2 must NOT re-stop Sparkbot.
        gen2_after_resume = client.post(
            "/roundtable/swarmlite/stop-all",
            json={"reason": "gen 2 late dup", "source": "controller", "stop_id": "stop-gen-2", "stop_generation": 2},
            headers=OWNER,
        )
        assert gen2_after_resume.status_code == 200
        assert gen2_after_resume.json()["applied"] is False
        assert gen2_after_resume.json()["stale"] is True
        assert client.get("/roundtable/swarmlite/status", headers=OWNER).json()["stopped_all"] is False
    finally:
        controller.stop()


def test_fresh_controller_lineage_cannot_displace_unresolved_hold_even_at_higher_generation(
    client: TestClient,
) -> None:
    """An unresolved controller-held stop is bound to its originating controller_id lineage.
    A fresh controller instance at the same URL cannot displace it at equal generation OR
    at a higher generation, while the originating controller_id can advance its own hold."""
    room = make_room(client, "Stop Lineage Continuity")
    controller = LocalControllerStub()
    url = controller.start()
    try:
        assert client.patch(
            "/roundtable/swarmlite/settings",
            json={"controller_enabled": True, "controller_url": url, "controller_timeout_ms": 5000},
            headers=OWNER,
        ).status_code == 200
        make_seat(client, room["id"], "worker", "Worker")

        # Original controller places generation 1 hold with controller_id='ctrl-orig'.
        orig = client.post(
            "/roundtable/swarmlite/stop-all",
            json={
                "reason": "orig retire",
                "source": "controller",
                "stop_id": "stop-orig-1",
                "stop_generation": 1,
                "controller_id": "ctrl-orig",
            },
            headers=OWNER,
        )
        assert orig.status_code == 200
        assert orig.json()["applied"] is True
        assert orig.json()["controller_stop_instance_id"] == "ctrl-orig"

        # Fresh controller instance ('ctrl-fresh') tries generation 1 -> rejected.
        fresh_g1 = client.post(
            "/roundtable/swarmlite/stop-all",
            json={
                "reason": "fresh gen 1",
                "source": "controller",
                "stop_id": "stop-fresh-1",
                "stop_generation": 1,
                "controller_id": "ctrl-fresh",
            },
            headers=OWNER,
        )
        assert fresh_g1.status_code == 200
        assert fresh_g1.json()["applied"] is False
        assert fresh_g1.json()["lineage_conflict"] is True

        # Fresh controller instance ('ctrl-fresh') tries HIGHER generation 2 -> STILL rejected!
        fresh_g2 = client.post(
            "/roundtable/swarmlite/stop-all",
            json={
                "reason": "fresh gen 2",
                "source": "controller",
                "stop_id": "stop-fresh-2",
                "stop_generation": 2,
                "controller_id": "ctrl-fresh",
            },
            headers=OWNER,
        )
        assert fresh_g2.status_code == 200
        assert fresh_g2.json()["applied"] is False
        assert fresh_g2.json()["lineage_conflict"] is True
        st_held = client.get("/roundtable/swarmlite/status", headers=OWNER).json()
        assert st_held["controller_stop_id"] == "stop-orig-1"
        assert st_held["controller_stop_generation"] == 1
        assert st_held["controller_stop_instance_id"] == "ctrl-orig"

        # Originating controller ('ctrl-orig') advancing to generation 2 succeeds cleanly.
        orig_g2 = client.post(
            "/roundtable/swarmlite/stop-all",
            json={
                "reason": "orig gen 2",
                "source": "controller",
                "stop_id": "stop-orig-2",
                "stop_generation": 2,
                "controller_id": "ctrl-orig",
            },
            headers=OWNER,
        )
        assert orig_g2.status_code == 200
        assert orig_g2.json()["applied"] is True
        assert orig_g2.json()["stop_id"] == "stop-orig-2"
        assert orig_g2.json()["controller_stop_generation"] == 2

        # Resume All passes controller_id='ctrl-orig' and requires matching controller_id to release the hold.
        controller.controller_id = "ctrl-fresh"
        assert client.post("/roundtable/resume-all", headers=OWNER).status_code == 423
        controller.controller_id = None
        assert client.post("/roundtable/resume-all", headers=OWNER).status_code == 423
        controller.controller_id = "ctrl-orig"
        res = client.post("/roundtable/resume-all", headers=OWNER)
        assert res.status_code == 200
        assert controller.authorize_requests[-1]["event"] == "resume_all"
        assert controller.authorize_requests[-1]["controller_id"] == "ctrl-orig"
        assert controller.authorize_requests[-1]["stop_id"] == "stop-orig-2"
    finally:
        controller.stop()


def test_resolved_handoff_scopes_generations_per_enrolled_controller_instance(
    client: TestClient,
) -> None:
    """After an original controller's hold is resolved, a replacement controller at the same
    URL establishes its stop authority atomically on admission with its own generation history,
    old controllers cannot replay prior generations, and unnamed responses fail closed."""
    room = make_room(client, "Resolved Handoff")
    controller = LocalControllerStub()
    url = controller.start()
    try:
        # Create an ordinary seat while controller is off, then enable the controller.
        ordinary = make_seat(client, room["id"], "ordinary", "Ordinary")
        assert client.patch(
            "/roundtable/swarmlite/settings",
            json={"controller_enabled": True, "controller_url": url, "controller_timeout_ms": 5000},
            headers=OWNER,
        ).status_code == 200

        # 1. Original controller ('ctrl-orig') admits a seat, runs gen 1 & gen 2, and resolves its hold.
        controller.controller_id = "ctrl-orig"
        tracked_old = make_seat(client, room["id"], "tracked-old", "Tracked Old")
        st_enr = client.get("/roundtable/swarmlite/status", headers=OWNER).json()
        assert st_enr["controller_enrolled_instance_id"] == "ctrl-orig"

        g1 = client.post(
            "/roundtable/swarmlite/stop-all",
            json={"reason": "orig g1", "source": "controller", "stop_id": "orig-s1", "stop_generation": 1, "controller_id": "ctrl-orig"},
            headers=OWNER,
        )
        assert g1.status_code == 200 and g1.json()["applied"] is True
        g2 = client.post(
            "/roundtable/swarmlite/stop-all",
            json={
                "reason": "orig g2",
                "source": "controller",
                "stop_id": "orig-s2",
                "stop_generation": 2,
                "controller_id": "ctrl-orig",
                "revoke_seat_ids": [tracked_old["id"]],
            },
            headers=OWNER,
        )
        assert g2.status_code == 200 and g2.json()["applied"] is True
        res1 = client.post("/roundtable/resume-all", headers=OWNER)
        assert res1.status_code == 200
        assert res1.json()["controller_last_stop_generation"] == 2
        assert res1.json()["controller_enrolled_instance_id"] == "ctrl-orig"
        assert client.get("/roundtable/seat/me", headers=seat_headers(ordinary)).status_code == 200
        assert client.get("/roundtable/seat/me", headers=seat_headers(tracked_old)).status_code == 401

        # 2. Before enrollment, a fresh instance cannot stop Sparkbot, and an unnamed controller
        #    cannot admit a seat at the same URL while a lineage-tracked controller is enrolled.
        pre_fresh = client.post(
            "/roundtable/swarmlite/stop-all",
            json={"reason": "unenrolled fresh", "source": "controller", "stop_id": "fresh-pre", "stop_generation": 1, "controller_id": "ctrl-fresh"},
            headers=OWNER,
        )
        assert pre_fresh.status_code == 200
        assert pre_fresh.json()["applied"] is False
        assert pre_fresh.json()["lineage_conflict"] is True

        controller.controller_id = None
        unnamed_resp = client.post(
            f"/roundtable/rooms/{room['id']}/seats",
            json={"display_name": "Unnamed", "slug": "unnamed"},
            headers=OWNER,
        )
        assert unnamed_resp.status_code == 409

        # 3. Replacement controller ('ctrl-fresh') admits a seat -> enrolled atomically with clean generation history.
        controller.controller_id = "ctrl-fresh"
        tracked_new = make_seat(client, room["id"], "tracked-new", "Tracked New")
        st_fresh = client.get("/roundtable/swarmlite/status", headers=OWNER).json()
        assert st_fresh["controller_enrolled_instance_id"] == "ctrl-fresh"
        assert st_fresh["controller_last_stop_generation"] is None

        # 4. Replacement's FIRST Stop All (generation 1) IS honored and stops both ordinary and new seats.
        fresh_g1 = client.post(
            "/roundtable/swarmlite/stop-all",
            json={
                "reason": "fresh g1",
                "source": "controller",
                "stop_id": "fresh-s1",
                "stop_generation": 1,
                "controller_id": "ctrl-fresh",
                "revoke_seat_ids": [tracked_new["id"]],
            },
            headers=OWNER,
        )
        assert fresh_g1.status_code == 200
        assert fresh_g1.json()["applied"] is True
        assert fresh_g1.json()["stopped_all"] is True
        assert fresh_g1.json()["controller_stop_instance_id"] == "ctrl-fresh"
        assert fresh_g1.json()["controller_stop_generation"] == 1
        assert client.get("/roundtable/seat/me", headers=seat_headers(ordinary)).status_code == 423
        assert client.get("/roundtable/seat/me", headers=seat_headers(tracked_new)).status_code == 401

        # 5. Old controller ('ctrl-orig') cannot displace ctrl-fresh's hold even at generation 3.
        old_g3 = client.post(
            "/roundtable/swarmlite/stop-all",
            json={"reason": "old g3", "source": "controller", "stop_id": "orig-s3", "stop_generation": 3, "controller_id": "ctrl-orig"},
            headers=OWNER,
        )
        assert old_g3.status_code == 200
        assert old_g3.json()["applied"] is False
        assert old_g3.json()["lineage_conflict"] is True

        # 6. Resolve ctrl-fresh's hold, then re-enroll ctrl-orig -> ctrl-orig's persisted high-water mark (2)
        #    still blocks replay of gen 2, while gen 3 succeeds.
        assert client.post("/roundtable/resume-all", headers=OWNER).status_code == 200
        controller.controller_id = "ctrl-orig"
        make_seat(client, room["id"], "tracked-return", "Tracked Return")
        st_ret = client.get("/roundtable/swarmlite/status", headers=OWNER).json()
        assert st_ret["controller_enrolled_instance_id"] == "ctrl-orig"
        assert st_ret["controller_last_stop_generation"] == 2

        old_replay_g2 = client.post(
            "/roundtable/swarmlite/stop-all",
            json={"reason": "orig replay g2", "source": "controller", "stop_id": "orig-s2", "stop_generation": 2, "controller_id": "ctrl-orig"},
            headers=OWNER,
        )
        assert old_replay_g2.status_code == 200
        assert old_replay_g2.json()["applied"] is False
        assert old_replay_g2.json()["stale"] is True

        old_new_g3 = client.post(
            "/roundtable/swarmlite/stop-all",
            json={"reason": "orig g3", "source": "controller", "stop_id": "orig-s3", "stop_generation": 3, "controller_id": "ctrl-orig"},
            headers=OWNER,
        )
        assert old_new_g3.status_code == 200
        assert old_new_g3.json()["applied"] is True
        assert old_new_g3.json()["controller_stop_generation"] == 3
    finally:
        controller.stop()


def test_delayed_authorization_cannot_roll_back_enrollment_on_seat_start_or_job_claim(
    client: TestClient, data_dir: Path
) -> None:
    """A delayed seat_start or job_start approval from an earlier controller enrollment
    revision must be rejected without starting work or rolling back controller enrollment."""
    from concurrent.futures import ThreadPoolExecutor

    room = make_room(client, "Enrollment Race")
    controller = LocalControllerStub()
    url = controller.start()
    try:
        assert client.patch(
            "/roundtable/swarmlite/settings",
            json={"controller_enabled": True, "controller_url": url, "controller_timeout_ms": 5000},
            headers=OWNER,
        ).status_code == 200

        # Enroll ctrl-old via an initial seat.
        controller.controller_id = "ctrl-old"
        worker_seat = make_seat(client, room["id"], "worker-race", "Worker Race")
        st0 = client.get("/roundtable/swarmlite/status", headers=OWNER).json()
        assert st0["controller_enrolled_instance_id"] == "ctrl-old"
        seq0 = st0["controller_enrollment_seq"]

        # 1. Delayed seat_start approval from ctrl-old arrives AFTER ctrl-new enrolls.
        seat_captured = threading.Event()
        seat_release = threading.Event()

        def _delay_old_seat(payload: dict[str, Any]) -> None:
            if payload.get("event") == "seat_start" and payload.get("slug") == "late-seat":
                seat_captured.set()
                seat_release.wait(timeout=10)

        controller.on_authorize = _delay_old_seat
        with ThreadPoolExecutor(max_workers=1) as pool:
            late_seat_fut = pool.submit(
                client.post,
                f"/roundtable/rooms/{room['id']}/seats",
                json={"display_name": "Late Seat", "slug": "late-seat"},
                headers=OWNER,
            )
            assert seat_captured.wait(timeout=5)
            # Replacement controller enrolls while late-seat is waiting on old approval.
            controller.on_authorize = None
            controller.controller_id = "ctrl-new"
            new_seat = make_seat(client, room["id"], "new-enrolled", "New Enrolled")
            st_new = client.get("/roundtable/swarmlite/status", headers=OWNER).json()
            assert st_new["controller_enrolled_instance_id"] == "ctrl-new"
            assert st_new["controller_enrollment_seq"] == seq0 + 1

            # Release delayed response (remember LocalControllerStub reads controller_id after on_authorize,
            # so use raw_authorize_body for exact old_id return before release).
            controller.raw_authorize_body = {"allow": True, "reason": "ok", "controller_id": "ctrl-old"}
            seat_release.set()
            late_seat_resp = late_seat_fut.result(timeout=10)
            controller.raw_authorize_body = None

        assert late_seat_resp.status_code == 409
        st_after_seat = client.get("/roundtable/swarmlite/status", headers=OWNER).json()
        assert st_after_seat["controller_enrolled_instance_id"] == "ctrl-new"
        assert st_after_seat["controller_enrollment_seq"] == seq0 + 1

        # 2. Delayed job_start approval from ctrl-new arrives AFTER ctrl-newer enrolls.
        client.post(f"/roundtable/rooms/{room['id']}/messages", json={"content": "@worker-race check"}, headers=OWNER)
        job_captured = threading.Event()
        job_release = threading.Event()

        def _delay_old_job(payload: dict[str, Any]) -> None:
            if payload.get("event") == "job_start" and payload.get("seat_id") == worker_seat["id"]:
                job_captured.set()
                job_release.wait(timeout=10)

        controller.on_authorize = _delay_old_job
        with ThreadPoolExecutor(max_workers=1) as pool:
            late_job_fut = pool.submit(
                client.get,
                "/roundtable/seat/jobs/next",
                headers=seat_headers(worker_seat),
            )
            assert job_captured.wait(timeout=5)
            controller.on_authorize = None
            controller.controller_id = "ctrl-newer"
            newest_seat = make_seat(client, room["id"], "newer-enrolled", "Newer Enrolled")
            st_newer = client.get("/roundtable/swarmlite/status", headers=OWNER).json()
            assert st_newer["controller_enrolled_instance_id"] == "ctrl-newer"
            assert st_newer["controller_enrollment_seq"] == seq0 + 2

            controller.raw_authorize_body = {"allow": True, "reason": "ok", "controller_id": "ctrl-new"}
            job_release.set()
            late_job_resp = late_job_fut.result(timeout=10)
            controller.raw_authorize_body = None

        assert late_job_resp.status_code == 204
        st_after_job = client.get("/roundtable/swarmlite/status", headers=OWNER).json()
        assert st_after_job["controller_enrolled_instance_id"] == "ctrl-newer"
        assert st_after_job["controller_enrollment_seq"] == seq0 + 2
        with sqlite3.connect(data_dir / "sparkbot_public.sqlite3") as db:
            statuses = [r[0] for r in db.execute("SELECT status FROM roundtable_jobs WHERE seat_id = ?", (worker_seat["id"],)).fetchall()]
        assert statuses == ["pending"]

        # Fresh retry under ctrl-newer claims the job cleanly, and ctrl-newer's first Stop All succeeds.
        fresh_job = client.get("/roundtable/seat/jobs/next", headers=seat_headers(worker_seat))
        assert fresh_job.status_code == 200
        stop_newer = client.post(
            "/roundtable/swarmlite/stop-all",
            json={
                "reason": "ctrl-newer first stop",
                "source": "controller",
                "stop_id": "newer-s1",
                "stop_generation": 1,
                "controller_id": "ctrl-newer",
                "revoke_seat_ids": [new_seat["id"], newest_seat["id"]],
            },
            headers=OWNER,
        )
        assert stop_newer.status_code == 200
        assert stop_newer.json()["applied"] is True
        assert stop_newer.json()["stopped_all"] is True
        assert client.get("/roundtable/seat/me", headers=seat_headers(newest_seat)).status_code == 401
    finally:
        controller.stop()


def test_controller_disable_reenable_fences_delayed_seat_job_and_resume_approvals(
    client: TestClient, data_dir: Path
) -> None:
    """Disabling and re-enabling the controller at the same URL advances controller_enrollment_seq
    (while same-value settings writes leave it unchanged), fencing delayed seat_start, job_start,
    and resume_all replies without clearing any unresolved hold."""
    from concurrent.futures import ThreadPoolExecutor

    room = make_room(client, "Disable Reenable Fence")
    controller = LocalControllerStub()
    url = controller.start()
    try:
        assert client.patch(
            "/roundtable/swarmlite/settings",
            json={"controller_enabled": True, "controller_url": url, "controller_timeout_ms": 5000},
            headers=OWNER,
        ).status_code == 200

        # Enroll ctrl-old via an initial seat, and verify same-value settings write keeps revision unchanged.
        controller.controller_id = "ctrl-old"
        worker_seat = make_seat(client, room["id"], "fence-worker", "Fence Worker")
        st_before = client.get("/roundtable/swarmlite/status", headers=OWNER).json()
        assert st_before["controller_enrolled_instance_id"] == "ctrl-old"
        rev0 = st_before["controller_enrollment_seq"]

        same_write = client.patch(
            "/roundtable/swarmlite/settings",
            json={"controller_enabled": True, "controller_url": url, "controller_timeout_ms": 4000},
            headers=OWNER,
        )
        assert same_write.status_code == 200
        assert same_write.json()["controller_enrollment_seq"] == rev0

        # 1. Pause a real seat_start approval, disable + re-enable at the SAME URL, then release old reply
        #    before any fresh admission occurs -> must fail closed with HTTP 409.
        seat_captured = threading.Event()
        seat_release = threading.Event()

        def _delay_seat(payload: dict[str, Any]) -> None:
            if payload.get("event") == "seat_start" and payload.get("slug") == "before-disable":
                seat_captured.set()
                seat_release.wait(timeout=10)

        controller.on_authorize = _delay_seat
        with ThreadPoolExecutor(max_workers=1) as pool:
            late_seat_fut = pool.submit(
                client.post,
                f"/roundtable/rooms/{room['id']}/seats",
                json={"display_name": "Before Disable", "slug": "before-disable"},
                headers=OWNER,
            )
            assert seat_captured.wait(timeout=5)
            controller.on_authorize = None
            assert client.patch(
                "/roundtable/swarmlite/settings",
                json={"controller_enabled": False},
                headers=OWNER,
            ).status_code == 200
            st_off = client.get("/roundtable/swarmlite/status", headers=OWNER).json()
            assert st_off["controller_enrollment_seq"] == rev0 + 1
            assert client.patch(
                "/roundtable/swarmlite/settings",
                json={"controller_enabled": True, "controller_url": url},
                headers=OWNER,
            ).status_code == 200
            st_on = client.get("/roundtable/swarmlite/status", headers=OWNER).json()
            assert st_on["controller_enrollment_seq"] == rev0 + 2
            assert st_on["controller_enrolled_instance_id"] == "ctrl-old"

            controller.raw_authorize_body = {"allow": True, "reason": "ok", "controller_id": "ctrl-old"}
            seat_release.set()
            late_seat_resp = late_seat_fut.result(timeout=10)
            controller.raw_authorize_body = None

        assert late_seat_resp.status_code == 409
        seats_now = client.get(f"/roundtable/rooms/{room['id']}", headers=OWNER).json()["seats"]
        assert not any(s["slug"] == "before-disable" for s in seats_now)

        # 2. Pause a real job_start approval, disable + re-enable at the SAME URL, then release old reply
        #    -> must return HTTP 204 and leave the job pending.
        client.post(f"/roundtable/rooms/{room['id']}/messages", json={"content": "@fence-worker run"}, headers=OWNER)
        job_captured = threading.Event()
        job_release = threading.Event()

        def _delay_job(payload: dict[str, Any]) -> None:
            if payload.get("event") == "job_start" and payload.get("seat_id") == worker_seat["id"]:
                job_captured.set()
                job_release.wait(timeout=10)

        controller.on_authorize = _delay_job
        with ThreadPoolExecutor(max_workers=1) as pool:
            late_job_fut = pool.submit(
                client.get,
                "/roundtable/seat/jobs/next",
                headers=seat_headers(worker_seat),
            )
            assert job_captured.wait(timeout=5)
            controller.on_authorize = None
            assert client.patch("/roundtable/swarmlite/settings", json={"controller_enabled": False}, headers=OWNER).status_code == 200
            assert client.patch("/roundtable/swarmlite/settings", json={"controller_enabled": True}, headers=OWNER).status_code == 200
            controller.raw_authorize_body = {"allow": True, "reason": "ok", "controller_id": "ctrl-old"}
            job_release.set()
            late_job_resp = late_job_fut.result(timeout=10)
            controller.raw_authorize_body = None

        assert late_job_resp.status_code == 204
        with sqlite3.connect(data_dir / "sparkbot_public.sqlite3") as db:
            statuses = [r[0] for r in db.execute("SELECT status FROM roundtable_jobs WHERE seat_id = ?", (worker_seat["id"],)).fetchall()]
        assert statuses == ["pending"]

        # 3. Fresh approval under replacement controller ('ctrl-fresh') succeeds for both seat and job,
        #    and its first Retire-All is acknowledged, stops Sparkbot, and durably revokes its seat.
        controller.controller_id = "ctrl-fresh"
        fresh_seat = make_seat(client, room["id"], "fresh-after-cycle", "Fresh After Cycle")
        assert client.get("/roundtable/swarmlite/status", headers=OWNER).json()["controller_enrolled_instance_id"] == "ctrl-fresh"
        assert client.get("/roundtable/seat/jobs/next", headers=seat_headers(worker_seat)).status_code == 200

        fresh_stop = client.post(
            "/roundtable/swarmlite/stop-all",
            json={
                "reason": "fresh first retire",
                "source": "controller",
                "stop_id": "fresh-cycle-s1",
                "stop_generation": 1,
                "controller_id": "ctrl-fresh",
                "revoke_seat_ids": [fresh_seat["id"]],
            },
            headers=OWNER,
        )
        assert fresh_stop.status_code == 200
        assert fresh_stop.json()["applied"] is True
        assert fresh_stop.json()["stopped_all"] is True
        assert client.get("/roundtable/seat/me", headers=seat_headers(fresh_seat)).status_code == 401

        # 4. Disable + re-enable while a Resume All approval is in flight preserves the unresolved hold
        #    and rejects the delayed Resume All approval (HTTP 423).
        res_captured = threading.Event()
        res_release = threading.Event()

        def _delay_resume(payload: dict[str, Any]) -> None:
            if payload.get("event") == "resume_all":
                res_captured.set()
                res_release.wait(timeout=10)

        controller.on_authorize = _delay_resume
        with ThreadPoolExecutor(max_workers=1) as pool:
            late_res_fut = pool.submit(client.post, "/roundtable/resume-all", headers=OWNER)
            assert res_captured.wait(timeout=5)
            controller.on_authorize = None
            assert client.patch("/roundtable/swarmlite/settings", json={"controller_enabled": False}, headers=OWNER).status_code == 200
            assert client.patch("/roundtable/swarmlite/settings", json={"controller_enabled": True}, headers=OWNER).status_code == 200
            res_release.set()
            late_res = late_res_fut.result(timeout=10)

        assert late_res.status_code == 423
        st_held = client.get("/roundtable/swarmlite/status", headers=OWNER).json()
        assert st_held["stopped_all"] is True
        assert st_held["controller_stop_held"] is True
        assert st_held["controller_stop_id"] == "fresh-cycle-s1"
        assert st_held["controller_stop_instance_id"] == "ctrl-fresh"

        # A fresh Resume All after the enable cycle succeeds cleanly while revoked seat stays 401.
        fresh_res = client.post("/roundtable/resume-all", headers=OWNER)
        assert fresh_res.status_code == 200
        assert fresh_res.json()["stopped_all"] is False
        assert client.get("/roundtable/seat/me", headers=seat_headers(fresh_seat)).status_code == 401
    finally:
        controller.stop()
