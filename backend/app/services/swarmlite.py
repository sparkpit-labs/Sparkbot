"""Optional swarmlite controls for public Sparkbot Roundtable.

All controls default to off/unlimited so existing behavior stays unchanged when
no settings are configured. Activity events reuse CommandCenterSafetyEngine's
hash-chained JSONL audit log in ``SPARKBOT_DATA_DIR`` through a single
coordinated writer rather than introducing a parallel memory system.

MIT License (see repository root LICENSE).
"""

from __future__ import annotations

import http.client
import ipaddress
import json
import os
import socket
import ssl
import urllib.parse
from dataclasses import asdict
from pathlib import Path
from typing import Any
from uuid import uuid4

from app.core.command_center import (
    _AUDIT_FILE_LOCK,
    CommandCenterSafetyEngine,
    command_center_safety_engine,
)

SWARMLITE_AUDIT_FILENAME = "command_center_audit.jsonl"
LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})
VALID_TOOL_LIMIT_MODES = frozenset({"off", "observe", "enforce"})
DEFAULT_CONTROLLER_TIMEOUT_MS = 2000
MIN_CONTROLLER_TIMEOUT_MS = 100
MAX_CONTROLLER_TIMEOUT_MS = 15000

_COORDINATED_AUDIT_ENGINES: dict[Path, CommandCenterSafetyEngine] = {}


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
    """Validate syntax, authority, port, and loopback host for the controller hook."""
    cleaned = (url or "").strip().rstrip("/")
    if not cleaned:
        raise SwarmliteError("controller_url is required when controller hook is enabled")
    if any(ch.isspace() or ord(ch) < 0x20 for ch in cleaned):
        raise SwarmliteError("Controller hook URL must not contain whitespace or control characters")
    try:
        parsed = urllib.parse.urlparse(cleaned)
    except ValueError as error:
        raise SwarmliteError("Controller hook URL is malformed") from error
    if parsed.scheme not in {"http", "https"}:
        raise SwarmliteError("Controller hook URL must use http or https")
    if not parsed.netloc:
        raise SwarmliteError("Controller hook URL is missing a host")
    if parsed.username or parsed.password or "@" in parsed.netloc:
        raise SwarmliteError("Controller hook URL must not embed credentials")
    if parsed.query or parsed.fragment:
        raise SwarmliteError("Controller hook URL must not include a query string or fragment")
    # Reject trailing empty port like http://127.0.0.1: or http://[::1]:
    authority = parsed.netloc
    if authority.startswith("["):
        if "]" not in authority:
            raise SwarmliteError("Controller hook URL has malformed IPv6 authority")
        after_bracket = authority.split("]", 1)[1]
        if after_bracket == ":":
            raise SwarmliteError("Controller hook URL has an empty port")
    elif authority.endswith(":"):
        raise SwarmliteError("Controller hook URL has an empty port")
    try:
        port = parsed.port
    except ValueError as error:
        raise SwarmliteError("Controller hook URL has an invalid port") from error
    if port is not None and not (1 <= port <= 65535):
        raise SwarmliteError("Controller hook URL port must be between 1 and 65535")
    host = (parsed.hostname or "").lower()
    if host not in LOOPBACK_HOSTS:
        raise SwarmliteError("Controller hook URL must be a local loopback address (127.0.0.1, localhost, or ::1)")
    return cleaned


def resolve_loopback_target(url: str) -> tuple[urllib.parse.ParseResult, str, int, list[tuple[int, str]]]:
    """Validate URL and resolve hostname once, confirming every address is loopback."""
    validated = validate_local_controller_url(url)
    parsed = urllib.parse.urlparse(validated)
    host = (parsed.hostname or "").lower()
    port = parsed.port or (443 if parsed.scheme == "https" else 80)
    try:
        infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    except OSError as error:
        raise SwarmliteError(f"Could not resolve local controller host '{host}'") from error
    if not infos:
        raise SwarmliteError(f"Local controller host '{host}' resolved to no addresses")
    verified: list[tuple[int, str]] = []
    seen: set[tuple[int, str]] = set()
    for info in infos:
        family = int(info[0])
        raw_ip = str(info[4][0]).split("%", 1)[0]
        try:
            addr = ipaddress.ip_address(raw_ip)
        except ValueError as error:
            raise SwarmliteError(f"Invalid resolved controller address '{raw_ip}'") from error
        if not addr.is_loopback:
            raise SwarmliteError(f"Controller host '{host}' resolved to non-loopback address")
        entry = (family, raw_ip)
        if entry not in seen:
            seen.add(entry)
            verified.append(entry)
    return parsed, host, port, verified


def verify_loopback_destination(url: str) -> str:
    """Validate URL syntax and confirm every resolved IP address is loopback."""
    parsed, _, _, _ = resolve_loopback_target(url)
    return parsed.geturl()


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


# -- Activity log (coordinated single writer on CommandCenterSafetyEngine) ---


def audit_file_path(data_dir: Path) -> Path:
    configured = os.environ.get("COMMAND_CENTER_AUDIT_FILE", "").strip()
    if configured:
        return Path(configured).expanduser().resolve()
    return (data_dir / SWARMLITE_AUDIT_FILENAME).resolve()


def _coordinated_audit_engine(data_dir: Path) -> tuple[CommandCenterSafetyEngine, bool]:
    """Return ``(engine, is_singleton)`` sharing one writer per audit file path."""
    path = audit_file_path(data_dir)
    path.parent.mkdir(parents=True, exist_ok=True)
    singleton_file = command_center_safety_engine._audit_file
    if singleton_file is not None and singleton_file.expanduser().resolve() == path:
        return command_center_safety_engine, True
    signing_key = os.getenv("COMMAND_CENTER_AUDIT_SIGNING_KEY")
    engine = _COORDINATED_AUDIT_ENGINES.get(path)
    if engine is None:
        engine = CommandCenterSafetyEngine(audit_file=str(path), audit_signing_key=signing_key)
        _COORDINATED_AUDIT_ENGINES[path] = engine
    else:
        engine.audit_signing_key = signing_key
    return engine, False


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
    """Record a swarmlite activity event through the coordinated CommandCenterSafetyEngine writer."""
    action_id = f"swarmlite-{uuid4().hex[:12]}"
    with _AUDIT_FILE_LOCK:
        engine, is_singleton = _coordinated_audit_engine(data_dir)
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
        # Mirror into the in-process singleton only when it is in-memory only
        # (no audit file) so /operator/command-center/audit sees events without
        # creating a second file writer.
        if not is_singleton and command_center_safety_engine._audit_file is None:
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


# -- Local-only optional controller hook (pinned loopback, no redirects) -----


def _connect_pinned_socket(addresses: list[tuple[int, str]], port: int, timeout: float) -> socket.socket:
    """Connect directly to one of the already-verified loopback IP addresses."""
    last_error: OSError | None = None
    for family, ip in addresses:
        sock = socket.socket(family, socket.SOCK_STREAM)
        sock.settimeout(timeout)
        try:
            sock.connect((ip, port))
            return sock
        except OSError as error:
            sock.close()
            last_error = error
    raise last_error or OSError("Could not connect to verified loopback controller address")


class _PinnedLoopbackHTTPConnection(http.client.HTTPConnection):
    def __init__(
        self,
        host: str,
        port: int,
        *,
        addresses: list[tuple[int, str]],
        timeout: float,
    ) -> None:
        super().__init__(host=host, port=port, timeout=timeout)
        self._pinned_addresses = addresses

    def connect(self) -> None:
        self.sock = _connect_pinned_socket(self._pinned_addresses, self.port, self.timeout)


class _PinnedLoopbackHTTPSConnection(http.client.HTTPSConnection):
    def __init__(
        self,
        host: str,
        port: int,
        *,
        addresses: list[tuple[int, str]],
        timeout: float,
        context: ssl.SSLContext | None = None,
    ) -> None:
        super().__init__(
            host=host,
            port=port,
            timeout=timeout,
            context=context or ssl.create_default_context(),
        )
        self._pinned_addresses = addresses

    def connect(self) -> None:
        raw_sock = _connect_pinned_socket(self._pinned_addresses, self.port, self.timeout)
        try:
            self.sock = self._context.wrap_socket(raw_sock, server_hostname=self.host)
        except BaseException:
            raw_sock.close()
            raise


class LocalControllerHook:
    """Calls a local loopback controller when enabled.

    Resolves the hostname once, verifies every resolved IP is loopback, dials
    the verified IP directly (preventing DNS rebinding TOCTOU while preserving
    HTTPS SNI and certificate hostname verification), never uses proxies, never
    follows HTTP redirects, and requires explicit JSON booleans on decisions.
    """

    def __init__(self, url: str, timeout_ms: int = DEFAULT_CONTROLLER_TIMEOUT_MS) -> None:
        self.url = validate_local_controller_url(url)
        bounded = max(MIN_CONTROLLER_TIMEOUT_MS, min(int(timeout_ms), MAX_CONTROLLER_TIMEOUT_MS))
        self.timeout_seconds = bounded / 1000.0

    def _post(self, path: str, body: dict[str, Any]) -> tuple[int, Any]:
        parsed, host, port, addresses = resolve_loopback_target(self.url)
        base_path = parsed.path.rstrip("/")
        request_path = f"{base_path}{path}"
        encoded = json.dumps(body, ensure_ascii=True).encode("utf-8")
        headers = {
            "Host": parsed.netloc,
            "Content-Type": "application/json",
            "Accept": "application/json",
            "Content-Length": str(len(encoded)),
            "Connection": "close",
        }
        if parsed.scheme == "https":
            conn: http.client.HTTPConnection = _PinnedLoopbackHTTPSConnection(
                host=host,
                port=port,
                addresses=addresses,
                timeout=self.timeout_seconds,
            )
        else:
            conn = _PinnedLoopbackHTTPConnection(
                host=host,
                port=port,
                addresses=addresses,
                timeout=self.timeout_seconds,
            )
        try:
            conn.request("POST", request_path, body=encoded, headers=headers)
            response = conn.getresponse()
            status_code = response.status
            raw = response.read(1_048_576).decode("utf-8", "replace")
        finally:
            conn.close()
        try:
            parsed_body = json.loads(raw) if raw else {}
        except ValueError:
            parsed_body = {"raw": raw}
        return status_code, parsed_body

    def authorize_start(self, payload: dict[str, Any]) -> dict[str, Any]:
        """Request start approval from the local controller.

        Returns ``{"allowed": bool, "reachable": bool, "revoke": bool, "stop_all": bool, "reason": str}``.
        Any redirect, non-loopback resolution, non-200 response, non-boolean
        control flag, or timeout/connection failure fails closed without
        raising an unhandled exception.
        """
        try:
            status_code, data = self._post("/authorize", payload)
        except SwarmliteError as error:
            return {
                "allowed": False,
                "reachable": False,
                "revoke": False,
                "stop_all": False,
                "reason": str(error),
            }
        except (http.client.HTTPException, TimeoutError, OSError):
            return {
                "allowed": False,
                "reachable": False,
                "revoke": False,
                "stop_all": False,
                "reason": "Local controller did not respond",
            }
        if 300 <= status_code < 400:
            return {
                "allowed": False,
                "reachable": True,
                "revoke": False,
                "stop_all": False,
                "reason": f"Controller redirects are not permitted (HTTP {status_code})",
            }
        if not isinstance(data, dict):
            return {
                "allowed": False,
                "reachable": True,
                "revoke": False,
                "stop_all": False,
                "reason": "Local controller returned an invalid response",
            }

        raw_revoke = data.get("revoke", False)
        raw_stop_all = data.get("stop_all", False)
        if not isinstance(raw_revoke, bool) or not isinstance(raw_stop_all, bool):
            return {
                "allowed": False,
                "reachable": True,
                "revoke": False,
                "stop_all": False,
                "reason": "Local controller returned a non-boolean control flag",
            }

        has_allowed = "allowed" in data
        has_allow = "allow" in data
        if not has_allowed and not has_allow:
            return {
                "allowed": False,
                "reachable": True,
                "revoke": False,
                "stop_all": False,
                "reason": "Local controller reply is missing an explicit boolean allow/allowed field",
            }
        if has_allowed and has_allow:
            if not isinstance(data["allowed"], bool) or not isinstance(data["allow"], bool):
                return {
                    "allowed": False,
                    "reachable": True,
                    "revoke": False,
                    "stop_all": False,
                    "reason": "Local controller returned a non-boolean allow flag",
                }
            if data["allowed"] is not data["allow"]:
                return {
                    "allowed": False,
                    "reachable": True,
                    "revoke": False,
                    "stop_all": False,
                    "reason": "Local controller returned conflicting allow and allowed fields",
                }
            raw_allowed = data["allowed"]
        else:
            raw_allowed = data["allowed"] if has_allowed else data["allow"]
            if not isinstance(raw_allowed, bool):
                return {
                    "allowed": False,
                    "reachable": True,
                    "revoke": False,
                    "stop_all": False,
                    "reason": "Local controller returned a non-boolean allow flag",
                }

        # Inline control actions (stop_all / revoke) require an explicit denial (allow=False).
        if raw_allowed is True and (raw_revoke is True or raw_stop_all is True):
            return {
                "allowed": False,
                "reachable": True,
                "revoke": False,
                "stop_all": False,
                "reason": "Local controller returned contradictory allow=true with stop_all/revoke",
            }

        raw_stop_id = data.get("stop_id")
        if raw_stop_id is not None and not isinstance(raw_stop_id, str):
            return {
                "allowed": False,
                "reachable": True,
                "revoke": False,
                "stop_all": False,
                "reason": "Local controller returned a non-string stop_id",
            }
        cleaned_stop_id = raw_stop_id.strip()[:128] if isinstance(raw_stop_id, str) and raw_stop_id.strip() else None

        raw_stop_gen = data.get("stop_generation")
        if raw_stop_gen is not None and (isinstance(raw_stop_gen, bool) or not isinstance(raw_stop_gen, int) or raw_stop_gen < 1):
            return {
                "allowed": False,
                "reachable": True,
                "revoke": False,
                "stop_all": False,
                "reason": "Local controller returned an invalid stop_generation",
            }
        cleaned_stop_gen = int(raw_stop_gen) if isinstance(raw_stop_gen, int) and not isinstance(raw_stop_gen, bool) else None

        raw_ctrl_id = data.get("controller_id")
        if raw_ctrl_id is not None and not isinstance(raw_ctrl_id, str):
            return {
                "allowed": False,
                "reachable": True,
                "revoke": False,
                "stop_all": False,
                "reason": "Local controller returned a non-string controller_id",
            }
        cleaned_ctrl_id = raw_ctrl_id.strip()[:128] if isinstance(raw_ctrl_id, str) and raw_ctrl_id.strip() else None

        reason = str(data.get("reason") or data.get("detail") or "").strip()
        if status_code == 200 and raw_allowed is True:
            return {
                "allowed": True,
                "reachable": True,
                "revoke": False,
                "stop_all": False,
                "controller_id": cleaned_ctrl_id,
                "reason": reason or "allowed",
            }
        if raw_allowed is True:
            # Non-200 status with allow=true is contradictory; fail closed without side effects.
            return {
                "allowed": False,
                "reachable": True,
                "revoke": False,
                "stop_all": False,
                "reason": reason or f"Controller returned contradictory allow=true with HTTP {status_code}",
            }
        return {
            "allowed": False,
            "reachable": True,
            "revoke": raw_revoke,
            "stop_all": raw_stop_all,
            "stop_id": cleaned_stop_id if raw_stop_all else None,
            "stop_generation": cleaned_stop_gen if raw_stop_all else None,
            "controller_id": cleaned_ctrl_id if raw_stop_all else None,
            "reason": reason or f"Controller denied start (HTTP {status_code})",
        }

    def notify_stop(self, payload: dict[str, Any]) -> dict[str, Any]:
        """Notify the local controller about Stop All or per-agent stop. Never raises."""
        try:
            status_code, data = self._post("/stop", payload)
        except (SwarmliteError, http.client.HTTPException, TimeoutError, OSError) as error:
            return {"notified": False, "reason": str(error) or "Local controller did not respond"}
        if 300 <= status_code < 400:
            return {"notified": False, "status": status_code, "reason": f"Controller redirects are not permitted (HTTP {status_code})"}
        if 200 <= status_code < 300:
            return {"notified": True, "status": status_code, "response": data}
        return {"notified": False, "status": status_code, "reason": f"Controller returned HTTP {status_code}"}
