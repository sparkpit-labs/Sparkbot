"""Optional swarmlite controls for public Sparkbot Roundtable.

All controls default to off/unlimited so existing behavior stays unchanged when
no settings are configured. Activity events reuse CommandCenterSafetyEngine's
hash-chained JSONL audit log in ``SPARKBOT_DATA_DIR`` rather than introducing a
parallel memory system.

MIT License (see repository root LICENSE).
"""

from __future__ import annotations

import json
import os
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import asdict
from pathlib import Path
from typing import Any
from uuid import uuid4

from app.core.command_center import (
    CommandCenterSafetyEngine,
    command_center_safety_engine,
)

SWARMLITE_AUDIT_FILENAME = "command_center_audit.jsonl"
LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})
VALID_TOOL_LIMIT_MODES = frozenset({"off", "observe", "enforce"})
DEFAULT_CONTROLLER_TIMEOUT_MS = 2000
MIN_CONTROLLER_TIMEOUT_MS = 100
MAX_CONTROLLER_TIMEOUT_MS = 15000


class SwarmliteError(ValueError):
    """Invalid swarmlite configuration or request."""


def _parse_bool_env(name: str) -> bool | None:
    raw = os.environ.get(name, "").strip().lower()
    if not raw:
        return None
    if raw in {"1", "true", "yes", "on"}:
        return True
    if raw in {"0", "false", "no", "off"}:
        return False
    return None


def _parse_positive_int_env(name: str, *, minimum: int = 1, maximum: int = 100000) -> int | None:
    raw = os.environ.get(name, "").strip()
    if not raw:
        return None
    try:
        value = int(raw)
    except ValueError:
        return None
    if value < minimum:
        return None
    return min(value, maximum)


def env_max_agents() -> int | None:
    return _parse_positive_int_env("SPARKBOT_SWARMLITE_MAX_AGENTS", minimum=1, maximum=1000)


def env_default_ttl_seconds() -> int | None:
    return _parse_positive_int_env("SPARKBOT_SWARMLITE_DEFAULT_TTL_SECONDS", minimum=1, maximum=31_536_000)


def env_controller_enabled() -> bool:
    return bool(_parse_bool_env("SPARKBOT_SWARMLITE_CONTROLLER_ENABLED"))


def env_controller_url() -> str | None:
    raw = os.environ.get("SPARKBOT_SWARMLITE_CONTROLLER_URL", "").strip()
    if not raw:
        return None
    try:
        return validate_local_controller_url(raw)
    except SwarmliteError:
        return None


def env_controller_timeout_ms() -> int:
    parsed = _parse_positive_int_env(
        "SPARKBOT_SWARMLITE_CONTROLLER_TIMEOUT_MS",
        minimum=MIN_CONTROLLER_TIMEOUT_MS,
        maximum=MAX_CONTROLLER_TIMEOUT_MS,
    )
    return parsed if parsed is not None else DEFAULT_CONTROLLER_TIMEOUT_MS


def validate_local_controller_url(url: str) -> str:
    """Ensure the optional controller hook only targets a loopback endpoint."""
    cleaned = (url or "").strip().rstrip("/")
    if not cleaned:
        raise SwarmliteError("controller_url is required when controller hook is enabled")
    parsed = urllib.parse.urlparse(cleaned)
    if parsed.scheme not in {"http", "https"}:
        raise SwarmliteError("Controller hook URL must use http or https")
    if parsed.username or parsed.password:
        raise SwarmliteError("Controller hook URL must not embed credentials")
    host = (parsed.hostname or "").lower()
    if host not in LOOPBACK_HOSTS:
        raise SwarmliteError("Controller hook URL must be a local loopback address (127.0.0.1, localhost, or ::1)")
    return cleaned


def validate_tool_limit_mode(mode: str) -> str:
    cleaned = (mode or "").strip().lower()
    if cleaned not in VALID_TOOL_LIMIT_MODES:
        raise SwarmliteError("tool_limit_mode must be one of: off, observe, enforce")
    return cleaned


def normalize_allowed_tools(tools: list[str] | None) -> list[str]:
    if not tools:
        return []
    seen: set[str] = set()
    normalized: list[str] = []
    for item in tools:
        cleaned = str(item or "").strip()
        if not cleaned or len(cleaned) > 120 or cleaned in seen:
            continue
        seen.add(cleaned)
        normalized.append(cleaned)
    return normalized


# -- Activity log (reuses CommandCenterSafetyEngine) -------------------------


def audit_file_path(data_dir: Path) -> Path:
    configured = os.environ.get("COMMAND_CENTER_AUDIT_FILE", "").strip()
    if configured:
        return Path(configured).expanduser().resolve()
    return (data_dir / SWARMLITE_AUDIT_FILENAME).resolve()


def _load_audit_engine(data_dir: Path) -> CommandCenterSafetyEngine:
    path = audit_file_path(data_dir)
    path.parent.mkdir(parents=True, exist_ok=True)
    return CommandCenterSafetyEngine(
        audit_file=str(path),
        audit_signing_key=os.getenv("COMMAND_CENTER_AUDIT_SIGNING_KEY"),
    )


def record_activity_event(
    data_dir: Path,
    *,
    action_name: str,
    decision_code: str,
    message: str,
    allowed: bool = True,
    action_class: str = "swarmlite",
    feature: str = "roundtable",
    payload: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Record a swarmlite activity event in the existing CommandCenterSafetyEngine log."""
    action_id = f"swarmlite-{uuid4().hex[:12]}"
    engine = _load_audit_engine(data_dir)
    event = engine.record_event(
        action_id=action_id,
        action_name=action_name,
        action_class=action_class,
        feature=feature,
        decision_code=decision_code,
        message=message,
        allowed=allowed,
        tenant_id="local",
        user_id="roundtable",
        payload=payload,
    )
    # Mirror into the in-process command_center singleton if it does not point
    # to a separate test audit file so /operator/command-center/audit sees it too.
    singleton_file = command_center_safety_engine._audit_file
    if singleton_file is None:
        command_center_safety_engine.record_event(
            action_id=action_id,
            action_name=action_name,
            action_class=action_class,
            feature=feature,
            decision_code=decision_code,
            message=message,
            allowed=allowed,
            tenant_id="local",
            user_id="roundtable",
            payload=payload,
        )
    return asdict(event)


def list_activity_events(
    data_dir: Path,
    *,
    limit: int = 100,
    action_prefix: str | None = "swarmlite.",
) -> list[dict[str, Any]]:
    """Read persisted events from the CommandCenterSafetyEngine JSONL log."""
    limit = max(1, min(limit, 500))
    path = audit_file_path(data_dir)
    if not path.exists():
        return []
    records: list[dict[str, Any]] = []
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except OSError:
        return []
    for line in lines:
        try:
            record = json.loads(line)
        except json.JSONDecodeError:
            continue
        if not isinstance(record, dict):
            continue
        action_name = str(record.get("action_name", ""))
        if action_prefix and not action_name.startswith(action_prefix):
            continue
        records.append(record)
    return records[-limit:]


# -- Local-only optional controller hook -------------------------------------


class LocalControllerHook:
    """Calls a local loopback controller when enabled. Fails closed on start."""

    def __init__(self, url: str, timeout_ms: int = DEFAULT_CONTROLLER_TIMEOUT_MS) -> None:
        self.url = validate_local_controller_url(url)
        bounded = max(MIN_CONTROLLER_TIMEOUT_MS, min(int(timeout_ms), MAX_CONTROLLER_TIMEOUT_MS))
        self.timeout_seconds = bounded / 1000.0
        # Never send loopback controller traffic through system proxies.
        self._opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))

    def _post(self, path: str, body: dict[str, Any]) -> tuple[int, Any]:
        encoded = json.dumps(body, ensure_ascii=True).encode("utf-8")
        request = urllib.request.Request(
            f"{self.url}{path}",
            data=encoded,
            headers={"Content-Type": "application/json", "Accept": "application/json"},
            method="POST",
        )
        try:
            with self._opener.open(request, timeout=self.timeout_seconds) as response:
                raw = response.read().decode("utf-8", "replace")
                status_code = response.status
        except urllib.error.HTTPError as error:
            raw = error.read().decode("utf-8", "replace")
            status_code = error.code
        try:
            parsed = json.loads(raw) if raw else {}
        except ValueError:
            parsed = {"raw": raw}
        return status_code, parsed

    def authorize_start(self, payload: dict[str, Any]) -> dict[str, Any]:
        """Request start approval from the local controller.

        Returns ``{"allowed": bool, "reachable": bool, "revoke": bool, "reason": str}``.
        Any non-200 response, missing allow flag, or timeout/connection failure
        refuses the start (fail-closed) without raising an unhandled exception.
        """
        try:
            status_code, data = self._post("/authorize", payload)
        except (urllib.error.URLError, TimeoutError, OSError):
            return {
                "allowed": False,
                "reachable": False,
                "revoke": False,
                "reason": "Local controller did not respond",
            }
        if not isinstance(data, dict):
            return {
                "allowed": False,
                "reachable": True,
                "revoke": False,
                "reason": "Local controller returned an invalid response",
            }
        revoke = bool(data.get("revoke", False))
        reason = str(data.get("reason") or data.get("detail") or "").strip()
        allowed_flag = data.get("allowed")
        if allowed_flag is None:
            allowed_flag = data.get("allow")
        if status_code == 200 and allowed_flag is True and not revoke:
            return {
                "allowed": True,
                "reachable": True,
                "revoke": False,
                "reason": reason or "allowed",
            }
        return {
            "allowed": False,
            "reachable": True,
            "revoke": revoke,
            "reason": reason or f"Controller denied start (HTTP {status_code})",
        }

    def notify_stop(self, payload: dict[str, Any]) -> dict[str, Any]:
        """Notify the local controller about Stop All. Never raises."""
        try:
            status_code, data = self._post("/stop", payload)
        except (urllib.error.URLError, TimeoutError, OSError):
            return {"notified": False, "reason": "Local controller did not respond"}
        if 200 <= status_code < 300:
            return {"notified": True, "status": status_code, "response": data}
        return {"notified": False, "status": status_code, "reason": f"Controller returned HTTP {status_code}"}
