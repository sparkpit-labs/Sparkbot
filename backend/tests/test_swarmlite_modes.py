"""End-to-end swarmlite acceptance tests in Windows local mode and server mode.

Runs real backend subprocesses in both modes:
  1. Server mode: ``python -m uvicorn app.main:app --host 127.0.0.1 --port <free>``
  2. Local desktop mode: ``python backend/desktop_launcher.py`` (port 18765, stdin-EOF lifecycle)

Verifies S1-S8 across real process restarts with a live loopback test controller.

MIT License (see repository root LICENSE).
"""

from __future__ import annotations

import json
import os
import queue
import socket
import sqlite3
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import pytest

ROOT = Path(__file__).resolve().parents[2]
BACKEND_DIR = ROOT / "backend"
OWNER_HEADERS = {"Content-Type": "application/json", "X-Sparkbot-Local": "1"}
OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _call(
    base_url: str,
    method: str,
    path: str,
    body: dict[str, Any] | None = None,
    headers: dict[str, str] | None = None,
) -> tuple[int, Any]:
    data = json.dumps(body).encode("utf-8") if body is not None else None
    req = urllib.request.Request(f"{base_url}{path}", data=data, headers=headers or {}, method=method)
    try:
        with OPENER.open(req, timeout=10) as resp:
            raw = resp.read().decode("utf-8", "replace")
            return resp.status, (json.loads(raw) if raw else None)
    except urllib.error.HTTPError as error:
        raw = error.read().decode("utf-8", "replace")
        try:
            parsed = json.loads(raw) if raw else None
        except ValueError:
            parsed = raw
        return error.code, parsed


def _wait_health(base_url: str, timeout: float = 20.0) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            code, body = _call(base_url, "GET", "/health")
            if code == 200 and isinstance(body, dict) and body.get("status") == "ok":
                return
        except (urllib.error.URLError, OSError):
            pass
        time.sleep(0.2)
    raise AssertionError(f"Backend at {base_url} did not become healthy")


class _BackendProcess:
    def __init__(self, mode: str, data_dir: Path, port: int | None = None) -> None:
        self.mode = mode
        self.data_dir = data_dir
        self.port = 18765 if mode == "windows-local" else (port or _free_port())
        self.base_url = f"http://127.0.0.1:{self.port}"
        self.proc: subprocess.Popen | None = None

    def start(self) -> None:
        env = {
            **os.environ,
            "PYTHONPATH": str(BACKEND_DIR),
            "SPARKBOT_DATA_DIR": str(self.data_dir),
        }
        for key in (
            "SPARKBOT_SWARMLITE_MAX_AGENTS",
            "SPARKBOT_SWARMLITE_DEFAULT_TTL_SECONDS",
            "SPARKBOT_SWARMLITE_CONTROLLER_ENABLED",
            "SPARKBOT_SWARMLITE_CONTROLLER_URL",
            "SPARKBOT_SWARMLITE_CONTROLLER_TIMEOUT_MS",
            "COMMAND_CENTER_AUDIT_FILE",
        ):
            env.pop(key, None)

        if self.mode == "windows-local":
            self.proc = subprocess.Popen(
                [sys.executable, str(BACKEND_DIR / "desktop_launcher.py")],
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                env=env,
            )
            ready: queue.Queue[bytes] = queue.Queue()
            threading.Thread(target=lambda: ready.put(self.proc.stdout.readline()), daemon=True).start()
            line = ready.get(timeout=30).strip()
            assert line == b"SPARKBOT_READY", f"desktop_launcher failed to become ready: {line!r}"
        else:
            self.proc = subprocess.Popen(
                [
                    sys.executable,
                    "-m",
                    "uvicorn",
                    "app.main:app",
                    "--host",
                    "127.0.0.1",
                    "--port",
                    str(self.port),
                    "--log-level",
                    "warning",
                ],
                cwd=str(BACKEND_DIR),
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                env=env,
            )
        _wait_health(self.base_url)

    def stop(self) -> None:
        if self.proc is None:
            return
        try:
            if self.mode == "windows-local" and self.proc.stdin and not self.proc.stdin.closed:
                self.proc.stdin.close()
            else:
                self.proc.terminate()
            self.proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            self.proc.kill()
            self.proc.wait(timeout=5)
        finally:
            self.proc = None


class _LocalTestController:
    def __init__(self) -> None:
        self.allow = True
        self.reason = "ok"
        self.stops: list[dict[str, Any]] = []
        self._server: ThreadingHTTPServer | None = None

    def start(self) -> str:
        ctrl = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, format: str, *args: object) -> None:
                return

            def do_POST(self) -> None:
                length = int(self.headers.get("Content-Length", "0"))
                payload = json.loads(self.rfile.read(length).decode("utf-8") or "{}")
                if self.path == "/authorize":
                    body = json.dumps({"allow": ctrl.allow, "reason": ctrl.reason}).encode("utf-8")
                    self.send_response(200 if ctrl.allow else 403)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                    return
                if self.path == "/stop":
                    ctrl.stops.append(payload)
                    body = json.dumps({"ack": True}).encode("utf-8")
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                    return
                self.send_response(404)
                self.end_headers()

        self._server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        port = self._server.server_address[1]
        threading.Thread(target=self._server.serve_forever, daemon=True).start()
        return f"http://127.0.0.1:{port}"

    def stop(self) -> None:
        if self._server is not None:
            self._server.shutdown()
            self._server.server_close()
            self._server = None


@pytest.mark.parametrize("mode", ["server", "windows-local"])
def test_swarmlite_full_acceptance_in_local_and_server_modes(mode: str, tmp_path: Path) -> None:
    backend = _BackendProcess(mode, tmp_path)
    controller = _LocalTestController()
    ctrl_url = controller.start()

    try:
        backend.start()
        base = backend.base_url

        # S1: Defaults are off/unlimited.
        code, status = _call(base, "GET", "/roundtable/swarmlite/status", headers=OWNER_HEADERS)
        assert code == 200
        assert status["max_agents"] is None and status["stopped_all"] is False and status["controller_enabled"] is False

        # Create room + set cap to 2 (S2).
        code, room = _call(base, "POST", "/roundtable/rooms", {"name": f"{mode}-room"}, OWNER_HEADERS)
        assert code == 201
        room_id = room["id"]

        code, _ = _call(base, "PATCH", "/roundtable/swarmlite/settings", {"max_agents": 2}, OWNER_HEADERS)
        assert code == 200

        code, s_exp = _call(
            base,
            "POST",
            f"/roundtable/rooms/{room_id}/seats",
            {"display_name": "Expiring", "slug": "expiring", "ttl_seconds": 3600},
            OWNER_HEADERS,
        )
        assert code == 201
        code, s_off = _call(
            base,
            "POST",
            f"/roundtable/rooms/{room_id}/seats",
            {
                "display_name": "Switchable",
                "slug": "switchable",
                "tool_limit_mode": "enforce",
                "allowed_tools": ["roundtable_read"],
            },
            OWNER_HEADERS,
        )
        assert code == 201

        # Third spawn refused by cap (S2).
        code, cap_err = _call(
            base,
            "POST",
            f"/roundtable/rooms/{room_id}/seats",
            {"display_name": "Extra", "slug": "extra"},
            OWNER_HEADERS,
        )
        assert code == 409 and "Agent cap reached" in cap_err["detail"]

        # S6: Tool limits enforce -> observe -> off (both direct backend seat ops and /tools/check).
        off_auth = {"Content-Type": "application/json", "Authorization": f"Bearer {s_off['key']}"}
        assert _call(base, "GET", "/roundtable/seat/messages", headers=off_auth)[0] == 200
        assert _call(base, "POST", "/roundtable/seat/messages", {"content": "blocked direct"}, off_auth)[0] == 403
        assert _call(base, "POST", "/roundtable/seat/tools/check", {"tool_name": "roundtable_read"}, off_auth)[0] == 200
        assert _call(base, "POST", "/roundtable/seat/tools/check", {"tool_name": "roundtable_post"}, off_auth)[0] == 403

        assert _call(base, "PATCH", f"/roundtable/rooms/{room_id}/seats/{s_off['id']}", {"tool_limit_mode": "observe"}, OWNER_HEADERS)[0] == 200
        code, obs = _call(base, "POST", "/roundtable/seat/tools/check", {"tool_name": "roundtable_post"}, off_auth)
        assert code == 200 and obs["allowed"] is True and obs["decision"] == "observed"
        assert _call(base, "POST", "/roundtable/seat/messages", {"content": "observed direct"}, off_auth)[0] == 201

        assert _call(base, "PATCH", f"/roundtable/rooms/{room_id}/seats/{s_off['id']}", {"tool_limit_mode": "off"}, OWNER_HEADERS)[0] == 200
        code, skipped = _call(base, "POST", "/roundtable/seat/tools/check", {"tool_name": "roundtable_post"}, off_auth)
        assert code == 200 and skipped["decision"] == "skipped" and skipped["logged"] is False

        # S4: Switch off agent before restart.
        assert _call(base, "PATCH", f"/roundtable/rooms/{room_id}/seats/{s_off['id']}", {"enabled": False}, OWNER_HEADERS)[0] == 200

        # S3: Backdate expiry before restart so it is expired upon restart.
        with sqlite3.connect(tmp_path / "sparkbot_public.sqlite3") as db:
            db.execute("UPDATE roundtable_seats SET expires_at = '2000-01-01T00:00:00Z' WHERE id = ?", (s_exp["id"],))

        # S8: Enable local controller hook before restart.
        assert _call(
            base,
            "PATCH",
            "/roundtable/swarmlite/settings",
            {"controller_enabled": True, "controller_url": ctrl_url, "controller_timeout_ms": 500},
            OWNER_HEADERS,
        )[0] == 200

        # Real process restart!
        backend.stop()
        backend.start()

        # Verify S3 expiry survived restart & blocks mentions, seating, and tool use.
        exp_auth = {"Content-Type": "application/json", "Authorization": f"Bearer {s_exp['key']}"}
        assert _call(base, "GET", "/roundtable/seat/me", headers=exp_auth)[0] == 403
        assert _call(base, "POST", "/roundtable/seat/tools/check", {"tool_name": "roundtable_read"}, exp_auth)[0] == 403
        _call(base, "POST", f"/roundtable/rooms/{room_id}/messages", {"content": "@expiring ping"}, OWNER_HEADERS)
        _, msgs = _call(base, "GET", f"/roundtable/rooms/{room_id}/messages", headers=OWNER_HEADERS)
        assert any("has expired" in m["content"] for m in msgs["messages"])

        # Verify S4 off switch survived restart.
        assert _call(base, "GET", "/roundtable/seat/me", headers=off_auth)[0] == 403

        # Verify S5 Stop All stops rooms + notifies test controller (alongside per-agent expiry stop) + survives restart + Resume restores.
        code, stop_res = _call(base, "POST", "/roundtable/stop-all", {"reason": f"{mode} stop"}, OWNER_HEADERS)
        assert code == 200 and stop_res["stopped_all"] is True and stop_res["controller_notified"] is True
        assert [s["event"] for s in controller.stops] == ["agent_stop", "stop_all"]
        assert controller.stops[0]["reason"] == "expired"
        assert controller.stops[1]["scope"] == "all"

        backend.stop()
        backend.start()
        assert _call(base, "GET", "/roundtable/swarmlite/status", headers=OWNER_HEADERS)[1]["stopped_all"] is True
        assert _call(base, "POST", "/roundtable/resume-all", headers=OWNER_HEADERS)[0] == 200

        # Verify S8 controller deny + revoke + unreachable without taking down normal chat.
        controller.allow = False
        controller.reason = "denied in mode test"
        assert _call(
            base,
            "POST",
            f"/roundtable/rooms/{room_id}/seats",
            {"display_name": "Denied", "slug": "denied"},
            OWNER_HEADERS,
        )[0] == 403

        # Revoke switchable seat via controller endpoint.
        assert _call(
            base,
            "POST",
            "/roundtable/swarmlite/revoke",
            {"seat_id": s_off["id"], "reason": "controller revoke test"},
            OWNER_HEADERS,
        )[0] == 200
        assert _call(base, "GET", "/roundtable/seat/me", headers=off_auth)[0] == 401

        # Stop controller so it does not respond -> new start refused (503), normal chat still works.
        controller.stop()
        assert _call(
            base,
            "POST",
            f"/roundtable/rooms/{room_id}/seats",
            {"display_name": "Unreach", "slug": "unreach"},
            OWNER_HEADERS,
        )[0] == 503
        code, chat = _call(
            base,
            "POST",
            "/local/chat/sessions",
            {"title": "Chat works during controller outage"},
            {"Content-Type": "application/json"},
        )
        assert code == 201 and chat["id"]

        # Verify S7 activity log persisted all required event types across restarts.
        code, act = _call(base, "GET", "/roundtable/activity", headers=OWNER_HEADERS)
        assert code == 200
        codes = {event["decision_code"] for event in act["events"]}
        assert {
            "spawn-allowed",
            "spawn-refused",
            "agent-expired",
            "agent-switched-off",
            "stop-all-activated",
            "stop-all-resumed",
            "tool-blocked",
            "tool-observed",
            "controller-stop-notified",
            "controller-denied",
            "agent-revoked",
            "controller-unreachable",
        } <= codes
    finally:
        controller.stop()
        backend.stop()
