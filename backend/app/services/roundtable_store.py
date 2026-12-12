"""Local Roundtable rooms: people and AI agents in one room on this computer.

Storage is the same local SQLite file as the workstation store. Sparkbot
never calls a model here. An agent takes part through a *seat*: the owner
creates a seat, gets a one-time key, and a runner on this computer (started
by the owner) uses that key to pick up @mention jobs and post replies.

Optional swarmlite controls (agent cap, per-seat expiry, per-seat off switch,
global Stop All / Resume, per-seat tool limits, activity log, and local-only
controller hook) are off/unlimited by default so existing behavior stays
unchanged when no settings are configured.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import re
import secrets
import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from app.services.local_workstation_store import DATABASE_NAME, default_data_dir, new_id
from app.services.swarmlite import (
    DEFAULT_CONTROLLER_TIMEOUT_MS,
    MAX_CONTROLLER_TIMEOUT_MS,
    MIN_CONTROLLER_TIMEOUT_MS,
    LocalControllerHook,
    SwarmliteError,
    env_controller_enabled,
    env_controller_timeout_ms,
    env_controller_url,
    env_default_ttl_seconds,
    env_max_agents,
    list_activity_events,
    normalize_allowed_tools,
    record_activity_event,
    validate_local_controller_url,
    validate_tool_limit_mode,
)

LEASE_SECONDS = 600
MAX_ATTEMPTS = 2
CONTEXT_MESSAGES = 30
CONTEXT_MESSAGE_CHARS = 4000
MAX_MESSAGE_CHARS = 8000
ONLINE_SECONDS = 60
DEFAULT_JOBS_PER_HOUR = 12
SEAT_KEY_PREFIX = "rts_"
MENTION = re.compile(r"(?<![\w@])@([a-z0-9][a-z0-9-]{1,30})(?![\w-])")
SLUG = re.compile(r"^[a-z0-9][a-z0-9-]{1,30}$")
RESERVED_SLUGS = {"all", "owner", "system", "everyone", "here"}
_UNCHANGED = object()


class RoundtableError(ValueError):
    pass


class RoundtableNotFound(LookupError):
    pass


class RoundtableConflict(ValueError):
    pass


class RoundtableForbidden(PermissionError):
    pass


class RoundtableLocked(RuntimeError):
    pass


class RoundtableUnavailable(RuntimeError):
    pass


class JobConflict(Exception):
    """The claim is stale, or the job was cancelled or already finished."""

    def __init__(self, message: str, job_status: str) -> None:
        super().__init__(message)
        self.job_status = job_status


def _now() -> datetime:
    return datetime.now(UTC).replace(microsecond=0)


def _iso(value: datetime) -> str:
    return value.isoformat().replace("+00:00", "Z")


def _parse(value: str) -> datetime:
    parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=UTC)
    return parsed.astimezone(UTC)


def _hash(secret: str) -> str:
    return hashlib.sha256(secret.encode("utf-8")).hexdigest()


def jobs_per_hour() -> int:
    raw = os.environ.get("SPARKBOT_ROUNDTABLE_JOBS_PER_HOUR", "").strip()
    try:
        value = int(raw) if raw else DEFAULT_JOBS_PER_HOUR
    except ValueError:
        return DEFAULT_JOBS_PER_HOUR
    return max(1, min(value, 120))


def _text(value: str, field: str, limit: int) -> str:
    cleaned = (value or "").strip()
    if not cleaned:
        raise RoundtableError(f"{field} is required")
    if len(cleaned) > limit:
        raise RoundtableError(f"{field} is longer than {limit} characters")
    return cleaned


def _parse_allowed_tools(raw: str | None) -> list[str]:
    if not raw:
        return []
    try:
        parsed = json.loads(raw)
    except ValueError:
        return []
    if not isinstance(parsed, list):
        return []
    return normalize_allowed_tools([str(item) for item in parsed])


def _resolve_expiry(
    *,
    now: datetime,
    expires_at: str | None = None,
    ttl_seconds: int | None = None,
    default_ttl_seconds: int | None = None,
) -> str | None:
    if expires_at is not None and ttl_seconds is not None:
        raise RoundtableError("Provide either expires_at or ttl_seconds, not both")
    if ttl_seconds is not None:
        if ttl_seconds < 1:
            raise RoundtableError("ttl_seconds must be a positive integer")
        return _iso(now + timedelta(seconds=ttl_seconds))
    if expires_at is not None:
        cleaned = expires_at.strip()
        if not cleaned:
            return None
        try:
            parsed = _parse(cleaned)
        except ValueError as error:
            raise RoundtableError("expires_at must be a valid ISO-8601 timestamp") from error
        if parsed <= now:
            raise RoundtableError("expires_at must be in the future")
        return _iso(parsed)
    if default_ttl_seconds is not None:
        return _iso(now + timedelta(seconds=default_ttl_seconds))
    return None


class RoundtableStore:
    def __init__(self, data_dir: Path | None = None) -> None:
        self.data_dir = data_dir or default_data_dir()
        self.database_path = self.data_dir / DATABASE_NAME
        self.initialize()

    # -- plumbing -----------------------------------------------------------

    def _connect(self) -> sqlite3.Connection:
        self.data_dir.mkdir(parents=True, exist_ok=True)
        connection = sqlite3.connect(self.database_path, timeout=10, isolation_level=None)
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA foreign_keys = ON")
        return connection

    @contextmanager
    def _tx(self) -> Iterator[sqlite3.Connection]:
        """One write transaction. BEGIN IMMEDIATE takes the write lock up front,
        so read-then-update steps (claim, complete) cannot interleave."""
        connection = self._connect()
        try:
            connection.execute("BEGIN IMMEDIATE")
            yield connection
            connection.execute("COMMIT")
        except BaseException:
            connection.execute("ROLLBACK")
            raise
        finally:
            connection.close()

    @contextmanager
    def _read(self) -> Iterator[sqlite3.Connection]:
        connection = self._connect()
        try:
            yield connection
        finally:
            connection.close()

    def initialize(self) -> None:
        with self._read() as connection:
            connection.executescript(
                """
                CREATE TABLE IF NOT EXISTS roundtable_rooms (
                    id TEXT PRIMARY KEY,
                    name TEXT NOT NULL,
                    paused INTEGER NOT NULL DEFAULT 0,
                    paused_by_stop_all INTEGER NOT NULL DEFAULT 0,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS roundtable_seats (
                    id TEXT PRIMARY KEY,
                    room_id TEXT NOT NULL,
                    slug TEXT NOT NULL,
                    display_name TEXT NOT NULL,
                    key_hash TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    last_seen_at TEXT,
                    role TEXT NOT NULL DEFAULT 'agent',
                    enabled INTEGER NOT NULL DEFAULT 1,
                    expires_at TEXT,
                    expiry_logged_at TEXT,
                    tool_limit_mode TEXT NOT NULL DEFAULT 'off',
                    allowed_tools TEXT NOT NULL DEFAULT '[]',
                    revoked_at TEXT,
                    FOREIGN KEY (room_id) REFERENCES roundtable_rooms(id) ON DELETE CASCADE,
                    UNIQUE (room_id, slug)
                );

                CREATE TABLE IF NOT EXISTS roundtable_messages (
                    seq INTEGER PRIMARY KEY AUTOINCREMENT,
                    id TEXT NOT NULL UNIQUE,
                    room_id TEXT NOT NULL,
                    sender_kind TEXT NOT NULL,
                    seat_id TEXT,
                    sender_name TEXT NOT NULL,
                    content TEXT NOT NULL,
                    reply_to_id TEXT,
                    created_at TEXT NOT NULL,
                    FOREIGN KEY (room_id) REFERENCES roundtable_rooms(id) ON DELETE CASCADE
                );

                CREATE INDEX IF NOT EXISTS roundtable_messages_room
                    ON roundtable_messages (room_id, seq);

                CREATE TABLE IF NOT EXISTS roundtable_jobs (
                    id TEXT PRIMARY KEY,
                    room_id TEXT NOT NULL,
                    seat_id TEXT NOT NULL,
                    trigger_message_id TEXT NOT NULL,
                    status TEXT NOT NULL,
                    reason TEXT,
                    attempts INTEGER NOT NULL DEFAULT 0,
                    claim_hash TEXT,
                    lease_expires_at TEXT,
                    note TEXT,
                    reply_message_id TEXT,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    FOREIGN KEY (room_id) REFERENCES roundtable_rooms(id) ON DELETE CASCADE,
                    FOREIGN KEY (seat_id) REFERENCES roundtable_seats(id) ON DELETE CASCADE,
                    UNIQUE (seat_id, trigger_message_id)
                );

                CREATE TABLE IF NOT EXISTS swarmlite_state (
                    id INTEGER PRIMARY KEY CHECK (id = 1),
                    max_agents_set INTEGER NOT NULL DEFAULT 0,
                    max_agents INTEGER,
                    default_ttl_set INTEGER NOT NULL DEFAULT 0,
                    default_ttl_seconds INTEGER,
                    stopped_all INTEGER NOT NULL DEFAULT 0,
                    stopped_reason TEXT,
                    stopped_at TEXT,
                    controller_enabled_set INTEGER NOT NULL DEFAULT 0,
                    controller_enabled INTEGER NOT NULL DEFAULT 0,
                    controller_url_set INTEGER NOT NULL DEFAULT 0,
                    controller_url TEXT,
                    controller_timeout_ms INTEGER,
                    updated_at TEXT NOT NULL
                );
                """
            )
            self._ensure_columns(
                connection,
                "roundtable_rooms",
                {
                    "paused_by_stop_all": "INTEGER NOT NULL DEFAULT 0",
                },
            )
            self._ensure_columns(
                connection,
                "roundtable_seats",
                {
                    "role": "TEXT NOT NULL DEFAULT 'agent'",
                    "enabled": "INTEGER NOT NULL DEFAULT 1",
                    "expires_at": "TEXT",
                    "expiry_logged_at": "TEXT",
                    "tool_limit_mode": "TEXT NOT NULL DEFAULT 'off'",
                    "allowed_tools": "TEXT NOT NULL DEFAULT '[]'",
                    "revoked_at": "TEXT",
                },
            )

    @staticmethod
    def _ensure_columns(connection: sqlite3.Connection, table: str, expected: dict[str, str]) -> None:
        existing = {row["name"] for row in connection.execute(f"PRAGMA table_info({table})").fetchall()}
        for name, ddl in expected.items():
            if name not in existing:
                connection.execute(f"ALTER TABLE {table} ADD COLUMN {name} {ddl}")

    def _log_event(
        self,
        *,
        action_name: str,
        decision_code: str,
        message: str,
        allowed: bool = True,
        payload: dict[str, Any] | None = None,
    ) -> None:
        record_activity_event(
            self.data_dir,
            action_name=action_name,
            decision_code=decision_code,
            message=message,
            allowed=allowed,
            payload=payload,
        )

    def _read_swarmlite_state(self, connection: sqlite3.Connection) -> dict[str, Any]:
        row = connection.execute("SELECT * FROM swarmlite_state WHERE id = 1").fetchone()
        if row is None:
            return {
                "max_agents": env_max_agents(),
                "default_ttl_seconds": env_default_ttl_seconds(),
                "stopped_all": False,
                "stopped_reason": None,
                "stopped_at": None,
                "controller_enabled": env_controller_enabled(),
                "controller_url": env_controller_url(),
                "controller_timeout_ms": env_controller_timeout_ms(),
            }
        return {
            "max_agents": row["max_agents"] if row["max_agents_set"] else env_max_agents(),
            "default_ttl_seconds": row["default_ttl_seconds"] if row["default_ttl_set"] else env_default_ttl_seconds(),
            "stopped_all": bool(row["stopped_all"]),
            "stopped_reason": row["stopped_reason"],
            "stopped_at": row["stopped_at"],
            "controller_enabled": bool(row["controller_enabled"]) if row["controller_enabled_set"] else env_controller_enabled(),
            "controller_url": row["controller_url"] if row["controller_url_set"] else env_controller_url(),
            "controller_timeout_ms": row["controller_timeout_ms"] or env_controller_timeout_ms(),
        }

    def _ensure_state_row(self, connection: sqlite3.Connection, now: str) -> None:
        connection.execute(
            "INSERT OR IGNORE INTO swarmlite_state (id, updated_at) VALUES (1, ?)",
            (now,),
        )

    def _is_seat_expired(self, seat_row: sqlite3.Row | dict[str, Any], now: datetime) -> bool:
        expires_at = seat_row["expires_at"]
        return bool(expires_at) and _parse(expires_at) <= now

    def _sweep_expired_seats(self, connection: sqlite3.Connection, now: datetime) -> list[dict[str, Any]]:
        """Mark expired seats' open jobs expired and return newly expired seats to log."""
        now_iso = _iso(now)
        rows = connection.execute(
            """
            SELECT id, room_id, slug, display_name, role, expires_at, expiry_logged_at
            FROM roundtable_seats
            WHERE expires_at IS NOT NULL AND revoked_at IS NULL
            """
        ).fetchall()
        newly_expired: list[dict[str, Any]] = []
        for row in rows:
            if not self._is_seat_expired(row, now):
                continue
            cancelled = connection.execute(
                """
                UPDATE roundtable_jobs
                SET status = 'expired', reason = 'seat expired', claim_hash = NULL, note = NULL, updated_at = ?
                WHERE seat_id = ? AND status IN ('pending', 'claimed')
                """,
                (now_iso, row["id"]),
            ).rowcount
            if row["expiry_logged_at"] is None:
                connection.execute(
                    "UPDATE roundtable_seats SET expiry_logged_at = ? WHERE id = ?",
                    (now_iso, row["id"]),
                )
                newly_expired.append({**dict(row), "cancelled_jobs": cancelled})
        return newly_expired

    def _notify_controller_agent_stop(
        self,
        *,
        state: dict[str, Any],
        room_id: str,
        seat_id: str,
        slug: str,
        role: str,
        reason: str,
        cancelled_jobs: int = 0,
    ) -> bool | None:
        if not state.get("controller_enabled") or not state.get("controller_url"):
            return None
        try:
            hook = LocalControllerHook(state["controller_url"], state["controller_timeout_ms"])
        except SwarmliteError as error:
            self._log_event(
                action_name="swarmlite.controller",
                decision_code="controller-stop-notify-failed",
                message=f"Invalid controller URL for agent stop @{slug}: {error}",
                allowed=False,
                payload={"room_id": room_id, "seat_id": seat_id, "slug": slug, "reason": reason},
            )
            return False
        notify = hook.notify_stop(
            {
                "event": "agent_stop",
                "scope": "agent",
                "reason": reason,
                "room_id": room_id,
                "seat_id": seat_id,
                "slug": slug,
                "role": role or "agent",
                "cancelled_jobs": cancelled_jobs,
                "stopped_at": _iso(_now()),
            }
        )
        notified = bool(notify.get("notified"))
        self._log_event(
            action_name="swarmlite.controller",
            decision_code="controller-agent-stop-notified" if notified else "controller-stop-notify-failed",
            message=(
                f"Notified local controller of agent stop @{slug} ({reason})"
                if notified
                else f"Failed to notify local controller of agent stop @{slug}: {notify.get('reason', 'unreachable')}"
            ),
            allowed=notified,
            payload={
                "room_id": room_id,
                "seat_id": seat_id,
                "slug": slug,
                "reason": reason,
                "controller_notified": notified,
            },
        )
        return notified

    def _log_expired_seats(self, expired: list[dict[str, Any]]) -> None:
        if not expired:
            return
        with self._read() as connection:
            state = self._read_swarmlite_state(connection)
        for seat in expired:
            self._log_event(
                action_name="swarmlite.expiry",
                decision_code="agent-expired",
                message=f"Agent @{seat['slug']} ({seat['display_name']}) expired at {seat['expires_at']}",
                allowed=False,
                payload={
                    "room_id": seat["room_id"],
                    "seat_id": seat["id"],
                    "slug": seat["slug"],
                    "expires_at": seat["expires_at"],
                },
            )
            self._notify_controller_agent_stop(
                state=state,
                room_id=seat["room_id"],
                seat_id=seat["id"],
                slug=seat["slug"],
                role=seat.get("role") or "agent",
                reason="expired",
                cancelled_jobs=int(seat.get("cancelled_jobs") or 0),
            )

    def _active_seat_count(self, connection: sqlite3.Connection, now: datetime) -> int:
        rows = connection.execute(
            "SELECT id, expires_at, revoked_at FROM roundtable_seats WHERE revoked_at IS NULL"
        ).fetchall()
        return sum(1 for row in rows if not self._is_seat_expired(row, now))

    # -- swarmlite settings, stop-all & activity ----------------------------

    def get_swarmlite_status(self) -> dict[str, Any]:
        now = _now()
        with self._tx() as connection:
            expired = self._sweep_expired_seats(connection, now)
            state = self._read_swarmlite_state(connection)
            active_agents = self._active_seat_count(connection, now)
        self._log_expired_seats(expired)
        return {
            **state,
            "active_agents": active_agents,
        }

    def update_swarmlite_settings(
        self,
        *,
        max_agents: int | None | object = _UNCHANGED,
        default_ttl_seconds: int | None | object = _UNCHANGED,
        controller_enabled: bool | object = _UNCHANGED,
        controller_url: str | None | object = _UNCHANGED,
        controller_timeout_ms: int | object = _UNCHANGED,
    ) -> dict[str, Any]:
        now = _iso(_now())
        with self._tx() as connection:
            self._ensure_state_row(connection, now)
            current = self._read_swarmlite_state(connection)

            if max_agents is not _UNCHANGED:
                if max_agents is not None and (not isinstance(max_agents, int) or max_agents < 1):
                    raise RoundtableError("max_agents must be a positive integer or null")
                connection.execute(
                    "UPDATE swarmlite_state SET max_agents_set = 1, max_agents = ?, updated_at = ? WHERE id = 1",
                    (max_agents, now),
                )

            if default_ttl_seconds is not _UNCHANGED:
                if default_ttl_seconds is not None and (not isinstance(default_ttl_seconds, int) or default_ttl_seconds < 1):
                    raise RoundtableError("default_ttl_seconds must be a positive integer or null")
                connection.execute(
                    "UPDATE swarmlite_state SET default_ttl_set = 1, default_ttl_seconds = ?, updated_at = ? WHERE id = 1",
                    (default_ttl_seconds, now),
                )

            next_url = current["controller_url"]
            if controller_url is not _UNCHANGED:
                if controller_url is None or not str(controller_url).strip():
                    next_url = None
                else:
                    try:
                        next_url = validate_local_controller_url(str(controller_url))
                    except SwarmliteError as error:
                        raise RoundtableError(str(error)) from error
                connection.execute(
                    "UPDATE swarmlite_state SET controller_url_set = 1, controller_url = ?, updated_at = ? WHERE id = 1",
                    (next_url, now),
                )

            if controller_enabled is not _UNCHANGED:
                enabled_bool = bool(controller_enabled)
                if enabled_bool and not next_url:
                    raise RoundtableError("A local loopback controller_url is required to enable the controller hook")
                connection.execute(
                    "UPDATE swarmlite_state SET controller_enabled_set = 1, controller_enabled = ?, updated_at = ? WHERE id = 1",
                    (int(enabled_bool), now),
                )

            if controller_timeout_ms is not _UNCHANGED:
                if not isinstance(controller_timeout_ms, int) or not (
                    MIN_CONTROLLER_TIMEOUT_MS <= controller_timeout_ms <= MAX_CONTROLLER_TIMEOUT_MS
                ):
                    raise RoundtableError(
                        f"controller_timeout_ms must be between {MIN_CONTROLLER_TIMEOUT_MS} and {MAX_CONTROLLER_TIMEOUT_MS}"
                    )
                connection.execute(
                    "UPDATE swarmlite_state SET controller_timeout_ms = ?, updated_at = ? WHERE id = 1",
                    (controller_timeout_ms, now),
                )

        return self.get_swarmlite_status()

    def stop_all(self, reason: str | None = None, *, source: str = "owner", requester: str | None = None) -> dict[str, Any]:
        now = _iso(_now())
        cleaned_source = "controller" if (source or "").strip().lower() == "controller" else "owner"
        cleaned_requester = (requester or "").strip()[:60] or cleaned_source
        default_reason = "Controller activated Stop All" if cleaned_source == "controller" else "Operator activated Stop All"
        cleaned_reason = (reason or "").strip()[:200] or default_reason
        with self._tx() as connection:
            self._ensure_state_row(connection, now)
            state = self._read_swarmlite_state(connection)
            connection.execute(
                """
                UPDATE swarmlite_state
                SET stopped_all = 1, stopped_reason = ?, stopped_at = ?, updated_at = ?
                WHERE id = 1
                """,
                (cleaned_reason, now, now),
            )
            rooms = connection.execute("SELECT id, paused FROM roundtable_rooms").fetchall()
            stopped_rooms = 0
            for room in rooms:
                if not room["paused"]:
                    connection.execute(
                        "UPDATE roundtable_rooms SET paused = 1, paused_by_stop_all = 1, updated_at = ? WHERE id = ?",
                        (now, room["id"]),
                    )
                    stopped_rooms += 1
                self._insert_message(
                    connection,
                    room["id"],
                    "system",
                    None,
                    "Roundtable",
                    f"Stop All activated ({cleaned_reason}). All agents and active meetings are stopped until Resume All.",
                    None,
                )
            cancelled_jobs = connection.execute(
                """
                UPDATE roundtable_jobs
                SET status = 'cancelled', reason = 'stop_all', claim_hash = NULL, note = NULL, updated_at = ?
                WHERE status IN ('pending', 'claimed')
                """,
                (now,),
            ).rowcount

        self._log_event(
            action_name="swarmlite.stop_all",
            decision_code="stop-all-activated",
            message=f"Stop All activated by {cleaned_requester}: {cleaned_reason} ({stopped_rooms} room(s) stopped, {cancelled_jobs} job(s) cancelled)",
            allowed=True,
            payload={
                "source": cleaned_source,
                "requester": cleaned_requester,
                "reason": cleaned_reason,
                "stopped_rooms": stopped_rooms,
                "cancelled_jobs": cancelled_jobs,
            },
        )

        controller_notified: bool | None = None
        if cleaned_source != "controller" and state["controller_enabled"] and state["controller_url"]:
            try:
                hook = LocalControllerHook(state["controller_url"], state["controller_timeout_ms"])
                notify = hook.notify_stop(
                    {
                        "event": "stop_all",
                        "scope": "all",
                        "source": cleaned_source,
                        "requester": cleaned_requester,
                        "reason": cleaned_reason,
                        "stopped_at": now,
                        "stopped_rooms": stopped_rooms,
                        "cancelled_jobs": cancelled_jobs,
                    }
                )
            except SwarmliteError as error:
                notify = {"notified": False, "reason": str(error)}
            controller_notified = bool(notify.get("notified"))
            self._log_event(
                action_name="swarmlite.controller",
                decision_code="controller-stop-notified" if controller_notified else "controller-stop-notify-failed",
                message=(
                    "Notified local controller of Stop All"
                    if controller_notified
                    else f"Failed to notify local controller of Stop All: {notify.get('reason', 'unreachable')}"
                ),
                allowed=controller_notified,
                payload={"controller_notified": controller_notified},
            )

        return {
            **self.get_swarmlite_status(),
            "source": cleaned_source,
            "requester": cleaned_requester,
            "stopped_rooms": stopped_rooms,
            "cancelled_jobs": cancelled_jobs,
            "controller_notified": controller_notified,
        }

    def resume_all(self) -> dict[str, Any]:
        now = _iso(_now())
        with self._tx() as connection:
            self._ensure_state_row(connection, now)
            connection.execute(
                """
                UPDATE swarmlite_state
                SET stopped_all = 0, stopped_reason = NULL, stopped_at = NULL, updated_at = ?
                WHERE id = 1
                """,
                (now,),
            )
            rooms = connection.execute(
                "SELECT id FROM roundtable_rooms WHERE paused_by_stop_all = 1"
            ).fetchall()
            resumed_rooms = 0
            for room in rooms:
                connection.execute(
                    "UPDATE roundtable_rooms SET paused = 0, paused_by_stop_all = 0, updated_at = ? WHERE id = ?",
                    (now, room["id"]),
                )
                resumed_rooms += 1
                self._insert_message(
                    connection,
                    room["id"],
                    "system",
                    None,
                    "Roundtable",
                    "Stop All cleared. Normal operation resumed.",
                    None,
                )

        self._log_event(
            action_name="swarmlite.resume_all",
            decision_code="stop-all-resumed",
            message=f"Stop All cleared; resumed {resumed_rooms} room(s)",
            allowed=True,
            payload={"resumed_rooms": resumed_rooms},
        )
        return {
            **self.get_swarmlite_status(),
            "resumed_rooms": resumed_rooms,
        }

    def list_activity(self, limit: int = 100) -> list[dict[str, Any]]:
        now = _now()
        with self._tx() as connection:
            expired = self._sweep_expired_seats(connection, now)
        self._log_expired_seats(expired)
        return list_activity_events(self.data_dir, limit=limit)

    def revoke_seat(
        self,
        *,
        seat_id: str | None = None,
        room_id: str | None = None,
        slug: str | None = None,
        reason: str | None = None,
    ) -> dict[str, Any]:
        now = _iso(_now())
        cleaned_reason = (reason or "").strip()[:200] or "Revoked by controller"
        with self._tx() as connection:
            if seat_id:
                row = connection.execute("SELECT * FROM roundtable_seats WHERE id = ?", (seat_id,)).fetchone()
            elif room_id and slug:
                row = connection.execute(
                    "SELECT * FROM roundtable_seats WHERE room_id = ? AND slug = ?",
                    (room_id, slug.strip().lower()),
                ).fetchone()
            elif slug:
                row = connection.execute(
                    "SELECT * FROM roundtable_seats WHERE slug = ? ORDER BY created_at DESC LIMIT 1",
                    (slug.strip().lower(),),
                ).fetchone()
            else:
                raise RoundtableError("seat_id or slug is required to revoke an agent")

            if row is None:
                raise RoundtableNotFound("Seat not found")

            # Rotate key hash to an unrecoverable random value and mark revoked + disabled.
            connection.execute(
                """
                UPDATE roundtable_seats
                SET enabled = 0, revoked_at = ?, key_hash = ?
                WHERE id = ?
                """,
                (now, _hash(secrets.token_urlsafe(32)), row["id"]),
            )
            cancelled = connection.execute(
                """
                UPDATE roundtable_jobs
                SET status = 'cancelled', reason = 'revoked', claim_hash = NULL, note = NULL, updated_at = ?
                WHERE seat_id = ? AND status IN ('pending', 'claimed')
                """,
                (now, row["id"]),
            ).rowcount
            self._insert_message(
                connection,
                row["room_id"],
                "system",
                None,
                "Roundtable",
                f"@{row['slug']} was revoked ({cleaned_reason}). Cancelled {cancelled} open job(s).",
                None,
            )

        self._log_event(
            action_name="swarmlite.revoke",
            decision_code="agent-revoked",
            message=f"Revoked agent @{row['slug']} ({cleaned_reason})",
            allowed=False,
            payload={
                "room_id": row["room_id"],
                "seat_id": row["id"],
                "slug": row["slug"],
                "reason": cleaned_reason,
                "cancelled_jobs": cancelled,
            },
        )
        return {
            "seat": self.get_seat(row["room_id"], row["id"]),
            "revoked": True,
            "reason": cleaned_reason,
            "cancelled_jobs": cancelled,
        }

    # -- rooms --------------------------------------------------------------

    def recent_jobs(self, room_id: str) -> list[dict[str, Any]]:
        self.get_room(room_id)
        with self._read() as connection:
            rows = connection.execute(
                """SELECT j.id, j.trigger_message_id, j.status, j.reason, s.display_name
                   FROM roundtable_jobs j JOIN roundtable_seats s ON s.id = j.seat_id
                   WHERE j.room_id = ? ORDER BY j.created_at DESC, j.id DESC LIMIT 20""",
                (room_id,),
            ).fetchall()
        jobs = []
        for row in rows:
            item = dict(row)
            reason = item.pop("reason") or ""
            # Never expose arbitrary stored failure payloads or credentials.
            if item["status"] == "failed":
                if "CLI not found" in reason:
                    item["reason"] = "Agent CLI not found. Install it, sign in, restart the runner, and send a new mention."
                elif "signed out" in reason or "signed in" in reason:
                    item["reason"] = "Check the agent CLI sign-in, restart the runner, and send a new mention."
                elif "timeout" in reason.lower():
                    item["reason"] = "Agent timed out. Check the agent and send a new mention."
                else:
                    item["reason"] = "Agent could not answer. Check its runner console and CLI setup, then send a new mention."
            jobs.append(item)
        return jobs

    def list_rooms(self) -> list[dict[str, Any]]:
        with self._read() as connection:
            rows = connection.execute(
                """
                SELECT r.*, (SELECT COUNT(*) FROM roundtable_seats s WHERE s.room_id = r.id) AS seat_count
                FROM roundtable_rooms r ORDER BY r.updated_at DESC, r.created_at DESC
                """
            ).fetchall()
        return [self._room_dict(row) for row in rows]

    def create_room(self, name: str) -> dict[str, Any]:
        name = _text(name, "name", 120)
        now = _iso(_now())
        room_id = new_id()
        with self._tx() as connection:
            state = self._read_swarmlite_state(connection)
            paused = int(state["stopped_all"])
            connection.execute(
                """
                INSERT INTO roundtable_rooms (id, name, paused, paused_by_stop_all, created_at, updated_at)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (room_id, name, paused, paused, now, now),
            )
        return self.get_room(room_id)

    def get_room(self, room_id: str) -> dict[str, Any]:
        with self._read() as connection:
            row = connection.execute(
                """
                SELECT r.*, (SELECT COUNT(*) FROM roundtable_seats s WHERE s.room_id = r.id) AS seat_count
                FROM roundtable_rooms r WHERE r.id = ?
                """,
                (room_id,),
            ).fetchone()
        if row is None:
            raise RoundtableNotFound("Room not found")
        return self._room_dict(row)

    def delete_room(self, room_id: str) -> None:
        with self._tx() as connection:
            if connection.execute("DELETE FROM roundtable_rooms WHERE id = ?", (room_id,)).rowcount == 0:
                raise RoundtableNotFound("Room not found")

    @staticmethod
    def _room_dict(row: sqlite3.Row) -> dict[str, Any]:
        room = dict(row)
        room["paused"] = bool(room["paused"])
        room.pop("paused_by_stop_all", None)
        return room

    # -- seats --------------------------------------------------------------

    def create_seat(
        self,
        room_id: str,
        display_name: str,
        slug: str,
        *,
        role: str = "agent",
        requester: str = "owner",
        expires_at: str | None = None,
        ttl_seconds: int | None = None,
        tool_limit_mode: str = "off",
        allowed_tools: list[str] | None = None,
    ) -> dict[str, Any]:
        display_name = _text(display_name, "display_name", 60)
        cleaned_role = _text(role or "agent", "role", 60)
        cleaned_requester = _text(requester or "owner", "requester", 60)
        slug = (slug or "").strip().lower()
        if not SLUG.match(slug) or slug in RESERVED_SLUGS:
            raise RoundtableError("slug must be 2-31 lowercase letters, digits or '-', and not a reserved word")
        try:
            mode = validate_tool_limit_mode(tool_limit_mode)
        except SwarmliteError as error:
            raise RoundtableError(str(error)) from error
        tools = normalize_allowed_tools(allowed_tools)
        self.get_room(room_id)

        now = _now()
        with self._tx() as connection:
            expired = self._sweep_expired_seats(connection, now)
            state = self._read_swarmlite_state(connection)
            active_count = self._active_seat_count(connection, now)
        self._log_expired_seats(expired)

        if state["stopped_all"]:
            self._log_event(
                action_name="swarmlite.spawn",
                decision_code="spawn-refused",
                message=f"Refused spawning @{slug}: Stop All is active",
                allowed=False,
                payload={"room_id": room_id, "slug": slug, "reason": "stop_all"},
            )
            raise RoundtableLocked("Stop All is active. Resume All before adding agents.")

        resolved_expires_at = _resolve_expiry(
            now=now,
            expires_at=expires_at,
            ttl_seconds=ttl_seconds,
            default_ttl_seconds=state["default_ttl_seconds"],
        )

        max_agents = state["max_agents"]
        if max_agents is not None and active_count >= max_agents:
            message = f"Agent cap reached ({active_count}/{max_agents}). Remove or expire an agent, or raise max_agents."
            self._log_event(
                action_name="swarmlite.spawn",
                decision_code="spawn-refused",
                message=f"Refused spawning @{slug}: {message}",
                allowed=False,
                payload={
                    "room_id": room_id,
                    "slug": slug,
                    "reason": "agent_cap_reached",
                    "active_agents": active_count,
                    "max_agents": max_agents,
                },
            )
            raise RoundtableConflict(message)

        authorized_controller_url: str | None = None
        if state["controller_enabled"]:
            if not state["controller_url"]:
                self._log_event(
                    action_name="swarmlite.controller",
                    decision_code="controller-unreachable",
                    message=f"Refused spawning @{slug}: local controller URL is not configured",
                    allowed=False,
                    payload={"room_id": room_id, "slug": slug, "event": "seat_start"},
                )
                raise RoundtableUnavailable("Local controller is enabled without a valid loopback URL")
            try:
                hook = LocalControllerHook(state["controller_url"], state["controller_timeout_ms"])
            except SwarmliteError as error:
                self._log_event(
                    action_name="swarmlite.controller",
                    decision_code="controller-unreachable",
                    message=f"Refused spawning @{slug}: {error}",
                    allowed=False,
                    payload={"room_id": room_id, "slug": slug, "event": "seat_start"},
                )
                raise RoundtableUnavailable(str(error)) from error
            decision = hook.authorize_start(
                {
                    "event": "seat_start",
                    "room_id": room_id,
                    "slug": slug,
                    "display_name": display_name,
                    "role": cleaned_role,
                    "requester": cleaned_requester,
                    "expires_at": resolved_expires_at,
                    "tool_limit_mode": mode,
                }
            )
            if not decision["allowed"]:
                if decision.get("stop_all"):
                    self.stop_all(reason=decision["reason"], source="controller", requester="controller")
                    raise RoundtableLocked(f"Controller activated Stop All: {decision['reason']}")
                if not decision["reachable"]:
                    self._log_event(
                        action_name="swarmlite.controller",
                        decision_code="controller-unreachable",
                        message=f"Refused spawning @{slug}: {decision['reason']}",
                        allowed=False,
                        payload={"room_id": room_id, "slug": slug, "event": "seat_start"},
                    )
                    raise RoundtableUnavailable("Local controller did not respond; refusing new agent start")
                self._log_event(
                    action_name="swarmlite.controller",
                    decision_code="controller-denied",
                    message=f"Controller denied spawning @{slug}: {decision['reason']}",
                    allowed=False,
                    payload={"room_id": room_id, "slug": slug, "event": "seat_start", "reason": decision["reason"]},
                )
                raise RoundtableForbidden(f"Controller denied agent start: {decision['reason']}")
            authorized_controller_url = state["controller_url"]

        seat_id = new_id()
        secret = secrets.token_urlsafe(32)
        now_iso = _iso(_now())
        try:
            with self._tx() as connection:
                # Re-check stop_all, controller configuration, and cap atomically.
                now_tx = _now()
                expired_tx = self._sweep_expired_seats(connection, now_tx)
                state_tx = self._read_swarmlite_state(connection)
                if state_tx["stopped_all"]:
                    raise RoundtableLocked("Stop All is active. Resume All before adding agents.")
                if state_tx["controller_enabled"] and state_tx["controller_url"] != authorized_controller_url:
                    raise RoundtableConflict("Controller settings changed during authorization; retry adding the agent")
                if state_tx["max_agents"] is not None:
                    live = self._active_seat_count(connection, now_tx)
                    if live >= state_tx["max_agents"]:
                        raise RoundtableConflict(
                            f"Agent cap reached ({live}/{state_tx['max_agents']}). Remove or expire an agent, or raise max_agents."
                        )
                connection.execute(
                    """
                    INSERT INTO roundtable_seats (
                        id, room_id, slug, display_name, key_hash, created_at,
                        role, enabled, expires_at, tool_limit_mode, allowed_tools
                    )
                    VALUES (?, ?, ?, ?, ?, ?, ?, 1, ?, ?, ?)
                    """,
                    (
                        seat_id,
                        room_id,
                        slug,
                        display_name,
                        _hash(secret),
                        now_iso,
                        cleaned_role,
                        resolved_expires_at,
                        mode,
                        json.dumps(tools),
                    ),
                )
                self._touch_room(connection, room_id, now_iso)
        except sqlite3.IntegrityError as error:
            raise RoundtableError(f"@{slug} is already in this room") from error
        self._log_expired_seats(expired_tx)

        self._log_event(
            action_name="swarmlite.spawn",
            decision_code="spawn-allowed",
            message=f"Spawned agent @{slug} ({display_name}) in room {room_id}",
            allowed=True,
            payload={
                "room_id": room_id,
                "seat_id": seat_id,
                "slug": slug,
                "display_name": display_name,
                "role": cleaned_role,
                "requester": cleaned_requester,
                "expires_at": resolved_expires_at,
                "tool_limit_mode": mode,
            },
        )
        seat = self.get_seat(room_id, seat_id)
        return {**seat, "key": f"{SEAT_KEY_PREFIX}{seat_id}_{secret}"}

    def update_seat(
        self,
        room_id: str,
        seat_id: str,
        *,
        enabled: bool | object = _UNCHANGED,
        expires_at: str | None | object = _UNCHANGED,
        ttl_seconds: int | None | object = _UNCHANGED,
        tool_limit_mode: str | object = _UNCHANGED,
        allowed_tools: list[str] | None | object = _UNCHANGED,
    ) -> dict[str, Any]:
        now = _now()
        now_iso = _iso(now)
        switched_off = False
        switched_on = False
        slug = ""
        display_name = ""
        seat_role = "agent"
        cancelled_jobs = 0
        cap_refusal: dict[str, Any] | None = None
        state_after: dict[str, Any] = {}

        if expires_at is not _UNCHANGED and ttl_seconds is not _UNCHANGED:
            raise RoundtableError("Provide either expires_at or ttl_seconds, not both")

        with self._tx() as connection:
            expired_sweep = self._sweep_expired_seats(connection, now)
            state_after = self._read_swarmlite_state(connection)
            row = connection.execute(
                "SELECT * FROM roundtable_seats WHERE id = ? AND room_id = ?",
                (seat_id, room_id),
            ).fetchone()
            if row is None:
                raise RoundtableNotFound("Seat not found")
            if row["revoked_at"] is not None:
                raise RoundtableConflict("Revoked agent seat cannot be modified; create a new seat")

            slug = row["slug"]
            display_name = row["display_name"]
            seat_role = row["role"] or "agent"
            was_expired = self._is_seat_expired(row, now)
            next_expires_at = row["expires_at"]
            reset_expiry_log = False
            if ttl_seconds is not _UNCHANGED:
                next_expires_at = (
                    None if ttl_seconds is None else _resolve_expiry(now=now, ttl_seconds=int(ttl_seconds))
                )
                reset_expiry_log = True
            elif expires_at is not _UNCHANGED:
                next_expires_at = (
                    None if expires_at is None else _resolve_expiry(now=now, expires_at=str(expires_at))
                )
                reset_expiry_log = True

            next_expired = bool(next_expires_at) and _parse(next_expires_at) <= now

            # Enforce Stop All and agent cap atomically whenever renewing an expired seat
            # increases the active agent count.
            if was_expired and not next_expired:
                if state_after["stopped_all"]:
                    raise RoundtableLocked("Stop All is active. Resume All before renewing agents.")
                max_agents = state_after["max_agents"]
                if max_agents is not None:
                    live = self._active_seat_count(connection, now)
                    if live >= max_agents:
                        cap_refusal = {
                            "active_agents": live,
                            "max_agents": max_agents,
                            "message": (
                                f"Agent cap reached ({live}/{max_agents}). "
                                f"Cannot renew expired agent @{slug} without freeing capacity."
                            ),
                        }
                        # Exit transaction cleanly before logging and raising 409.
                        next_enabled = bool(row["enabled"])
                    else:
                        next_enabled = bool(row["enabled"])
                else:
                    next_enabled = bool(row["enabled"])
            else:
                next_enabled = bool(row["enabled"])

            if cap_refusal is None:
                if enabled is not _UNCHANGED:
                    wanted_enabled = bool(enabled)
                    if wanted_enabled and next_expired:
                        raise RoundtableConflict("Agent seat has expired; extend or clear expiry before switching it on")
                    if next_enabled and not wanted_enabled:
                        switched_off = True
                    elif not next_enabled and wanted_enabled:
                        switched_on = True
                    next_enabled = wanted_enabled

                next_mode = row["tool_limit_mode"] or "off"
                if tool_limit_mode is not _UNCHANGED:
                    try:
                        next_mode = validate_tool_limit_mode(str(tool_limit_mode))
                    except SwarmliteError as error:
                        raise RoundtableError(str(error)) from error

                next_tools = _parse_allowed_tools(row["allowed_tools"])
                if allowed_tools is not _UNCHANGED:
                    next_tools = normalize_allowed_tools(allowed_tools if isinstance(allowed_tools, list) else [])

                connection.execute(
                    """
                    UPDATE roundtable_seats
                    SET enabled = ?,
                        expires_at = ?,
                        expiry_logged_at = CASE WHEN ? THEN NULL ELSE expiry_logged_at END,
                        tool_limit_mode = ?,
                        allowed_tools = ?
                    WHERE id = ? AND room_id = ?
                    """,
                    (
                        int(next_enabled),
                        next_expires_at,
                        int(reset_expiry_log),
                        next_mode,
                        json.dumps(next_tools),
                        seat_id,
                        room_id,
                    ),
                )
                if switched_off:
                    cancelled_jobs = connection.execute(
                        """
                        UPDATE roundtable_jobs
                        SET status = 'cancelled', reason = 'agent switched off', claim_hash = NULL, note = NULL, updated_at = ?
                        WHERE seat_id = ? AND status IN ('pending', 'claimed')
                        """,
                        (now_iso, seat_id),
                    ).rowcount
                    self._insert_message(
                        connection,
                        room_id,
                        "system",
                        None,
                        "Roundtable",
                        f"@{slug} was switched off. Cancelled {cancelled_jobs} open job(s).",
                        None,
                    )
                elif switched_on:
                    self._insert_message(
                        connection,
                        room_id,
                        "system",
                        None,
                        "Roundtable",
                        f"@{slug} was switched back on.",
                        None,
                    )

        self._log_expired_seats(expired_sweep)
        if cap_refusal is not None:
            self._log_event(
                action_name="swarmlite.spawn",
                decision_code="spawn-refused",
                message=f"Refused renewing @{slug}: {cap_refusal['message']}",
                allowed=False,
                payload={
                    "room_id": room_id,
                    "seat_id": seat_id,
                    "slug": slug,
                    "reason": "agent_cap_reached",
                    "operation": "renew",
                    "active_agents": cap_refusal["active_agents"],
                    "max_agents": cap_refusal["max_agents"],
                },
            )
            raise RoundtableConflict(cap_refusal["message"])
        if switched_off:
            self._log_event(
                action_name="swarmlite.switch_off",
                decision_code="agent-switched-off",
                message=f"Switched off agent @{slug} ({display_name}); cancelled {cancelled_jobs} open job(s)",
                allowed=True,
                payload={
                    "room_id": room_id,
                    "seat_id": seat_id,
                    "slug": slug,
                    "cancelled_jobs": cancelled_jobs,
                },
            )
            self._notify_controller_agent_stop(
                state=state_after,
                room_id=room_id,
                seat_id=seat_id,
                slug=slug,
                role=seat_role,
                reason="switched_off",
                cancelled_jobs=cancelled_jobs,
            )
        elif switched_on:
            self._log_event(
                action_name="swarmlite.switch_on",
                decision_code="agent-switched-on",
                message=f"Switched on agent @{slug} ({display_name})",
                allowed=True,
                payload={"room_id": room_id, "seat_id": seat_id, "slug": slug},
            )
        return self.get_seat(room_id, seat_id)

    def rotate_seat_key(self, room_id: str, seat_id: str) -> dict[str, Any]:
        secret = secrets.token_urlsafe(32)
        now = _now()
        with self._tx() as connection:
            expired = self._sweep_expired_seats(connection, now)
            row = connection.execute(
                "SELECT * FROM roundtable_seats WHERE id = ? AND room_id = ?",
                (seat_id, room_id),
            ).fetchone()
            if row is None:
                raise RoundtableNotFound("Seat not found")
            if row["revoked_at"] is not None:
                raise RoundtableConflict("Revoked agent seat cannot rotate its key")
            if self._is_seat_expired(row, now):
                self._log_expired_seats(expired)
                raise RoundtableConflict("Agent seat has expired; extend expiry before rotating its key")
            connection.execute(
                "UPDATE roundtable_seats SET key_hash = ? WHERE id = ? AND room_id = ?",
                (_hash(secret), seat_id, room_id),
            )
        self._log_expired_seats(expired)
        return {**self.get_seat(room_id, seat_id), "key": f"{SEAT_KEY_PREFIX}{seat_id}_{secret}"}

    def delete_seat(self, room_id: str, seat_id: str) -> None:
        with self._tx() as connection:
            state = self._read_swarmlite_state(connection)
            row = connection.execute(
                "SELECT id, room_id, slug, role FROM roundtable_seats WHERE id = ? AND room_id = ?",
                (seat_id, room_id),
            ).fetchone()
            if row is None:
                raise RoundtableNotFound("Seat not found")
            open_jobs = connection.execute(
                "SELECT COUNT(*) FROM roundtable_jobs WHERE seat_id = ? AND status IN ('pending', 'claimed')",
                (seat_id,),
            ).fetchone()[0]
            connection.execute("DELETE FROM roundtable_seats WHERE id = ? AND room_id = ?", (seat_id, room_id))
        self._notify_controller_agent_stop(
            state=state,
            room_id=row["room_id"],
            seat_id=row["id"],
            slug=row["slug"],
            role=row["role"] or "agent",
            reason="removed",
            cancelled_jobs=int(open_jobs),
        )

    def get_seat(self, room_id: str, seat_id: str) -> dict[str, Any]:
        seats = [seat for seat in self.list_seats(room_id) if seat["id"] == seat_id]
        if not seats:
            raise RoundtableNotFound("Seat not found")
        return seats[0]

    def list_seats(self, room_id: str) -> list[dict[str, Any]]:
        self.get_room(room_id)
        now = _now()
        with self._tx() as connection:
            expired_sweep = self._sweep_expired_seats(connection, now)
            rows = connection.execute(
                """
                SELECT s.id, s.room_id, s.slug, s.display_name, s.created_at, s.last_seen_at,
                    s.role, s.enabled, s.expires_at, s.tool_limit_mode, s.allowed_tools, s.revoked_at,
                    (SELECT COUNT(*) FROM roundtable_jobs j WHERE j.seat_id = s.id AND j.status = 'pending') AS pending_jobs,
                    (SELECT j.note FROM roundtable_jobs j WHERE j.seat_id = s.id AND j.status = 'claimed'
                        ORDER BY j.updated_at DESC LIMIT 1) AS working_note,
                    (SELECT COUNT(*) FROM roundtable_jobs j WHERE j.seat_id = s.id AND j.status = 'claimed') AS claimed_jobs
                FROM roundtable_seats s WHERE s.room_id = ? ORDER BY s.created_at ASC, s.rowid ASC
                """,
                (room_id,),
            ).fetchall()
        self._log_expired_seats(expired_sweep)

        seats = []
        for row in rows:
            seat = dict(row)
            claimed = seat.pop("claimed_jobs")
            seat["enabled"] = bool(seat["enabled"])
            seat["expired"] = self._is_seat_expired(seat, now)
            seat["revoked"] = seat["revoked_at"] is not None
            seat["tool_limit_mode"] = seat["tool_limit_mode"] or "off"
            seat["allowed_tools"] = _parse_allowed_tools(seat["allowed_tools"])
            seen = seat["last_seen_at"]
            online = bool(seen) and (now - _parse(seen)).total_seconds() <= ONLINE_SECONDS
            if seat["revoked"] or seat["expired"] or not seat["enabled"]:
                seat["presence"] = "offline"
            else:
                seat["presence"] = "working" if claimed else ("online" if online else "offline")
            seats.append(seat)
        return seats

    def authenticate_seat(self, key: str, *, allow_inactive: bool = False) -> dict[str, Any] | None:
        """Return the seat for a key, or None. Constant-time compare on the hash."""
        if not key or not key.startswith(SEAT_KEY_PREFIX):
            return None
        seat_id, _, secret = key[len(SEAT_KEY_PREFIX):].partition("_")
        if not seat_id or not secret:
            return None
        now = _now()
        with self._tx() as connection:
            expired_sweep = self._sweep_expired_seats(connection, now)
            state = self._read_swarmlite_state(connection)
            row = connection.execute(
                """
                SELECT s.*, r.name AS room_name FROM roundtable_seats s
                JOIN roundtable_rooms r ON r.id = s.room_id WHERE s.id = ?
                """,
                (seat_id,),
            ).fetchone()
            if row is None or not hmac.compare_digest(row["key_hash"], _hash(secret)):
                self._log_expired_seats(expired_sweep)
                return None
            seat = dict(row)
            seat.pop("key_hash")
            seat["enabled"] = bool(seat["enabled"])
            seat["expired"] = self._is_seat_expired(seat, now)
            seat["revoked"] = seat["revoked_at"] is not None
            seat["tool_limit_mode"] = seat["tool_limit_mode"] or "off"
            seat["allowed_tools"] = _parse_allowed_tools(seat["allowed_tools"])

            if not allow_inactive:
                if state["stopped_all"]:
                    self._log_expired_seats(expired_sweep)
                    raise RoundtableLocked("Stop All is active. Agents are stopped until Resume All.")
                if seat["revoked"]:
                    self._log_expired_seats(expired_sweep)
                    raise RoundtableForbidden("Agent seat has been revoked")
                if seat["expired"]:
                    self._log_expired_seats(expired_sweep)
                    raise RoundtableForbidden("Agent seat has expired")
                if not seat["enabled"]:
                    self._log_expired_seats(expired_sweep)
                    raise RoundtableForbidden("Agent seat is switched off")
                connection.execute(
                    "UPDATE roundtable_seats SET last_seen_at = ? WHERE id = ?",
                    (_iso(now), seat_id),
                )
        self._log_expired_seats(expired_sweep)
        return seat

    def check_seat_tool(
        self,
        seat: dict[str, Any],
        tool_name: str,
        arguments_summary: str | None = None,
    ) -> dict[str, Any]:
        """Evaluate per-agent tool limits (enforce / observe / off) and lifecycle guards."""
        tool_name = _text(tool_name, "tool_name", 120)
        now = _now()
        with self._tx() as connection:
            expired_sweep = self._sweep_expired_seats(connection, now)
            state = self._read_swarmlite_state(connection)
            row = connection.execute(
                "SELECT * FROM roundtable_seats WHERE id = ?",
                (seat["id"],),
            ).fetchone()
        self._log_expired_seats(expired_sweep)

        if row is None:
            raise RoundtableNotFound("Seat not found")

        slug = row["slug"]
        base_payload = {
            "room_id": row["room_id"],
            "seat_id": row["id"],
            "slug": slug,
            "tool_name": tool_name,
        }
        if arguments_summary:
            base_payload["arguments_summary"] = str(arguments_summary)[:200]

        if state["stopped_all"]:
            self._log_event(
                action_name="swarmlite.tool_check",
                decision_code="tool-blocked",
                message=f"Blocked tool '{tool_name}' for @{slug}: Stop All is active",
                allowed=False,
                payload={**base_payload, "reason": "stop_all"},
            )
            raise RoundtableLocked("Stop All is active. Tool use is blocked until Resume All.")

        if row["revoked_at"] is not None:
            self._log_event(
                action_name="swarmlite.tool_check",
                decision_code="tool-blocked",
                message=f"Blocked tool '{tool_name}' for @{slug}: seat is revoked",
                allowed=False,
                payload={**base_payload, "reason": "revoked"},
            )
            raise RoundtableForbidden("Agent seat has been revoked")

        if self._is_seat_expired(row, now):
            self._log_event(
                action_name="swarmlite.tool_check",
                decision_code="tool-blocked",
                message=f"Blocked tool '{tool_name}' for @{slug}: seat has expired",
                allowed=False,
                payload={**base_payload, "reason": "expired"},
            )
            raise RoundtableForbidden("Agent seat has expired")

        if not bool(row["enabled"]):
            self._log_event(
                action_name="swarmlite.tool_check",
                decision_code="tool-blocked",
                message=f"Blocked tool '{tool_name}' for @{slug}: seat is switched off",
                allowed=False,
                payload={**base_payload, "reason": "switched_off"},
            )
            raise RoundtableForbidden("Agent seat is switched off")

        mode = row["tool_limit_mode"] or "off"
        allowed_tools = _parse_allowed_tools(row["allowed_tools"])

        if mode == "off":
            return {
                "allowed": True,
                "mode": "off",
                "decision": "skipped",
                "logged": False,
                "tool_name": tool_name,
            }

        is_permitted = "*" in allowed_tools or tool_name in allowed_tools
        if is_permitted:
            return {
                "allowed": True,
                "mode": mode,
                "decision": "allowed",
                "logged": False,
                "tool_name": tool_name,
            }

        if mode == "observe":
            self._log_event(
                action_name="swarmlite.tool_check",
                decision_code="tool-observed",
                message=f"Observed disallowed tool '{tool_name}' for @{slug} (observe mode; allowed to run)",
                allowed=True,
                payload={**base_payload, "mode": "observe", "allowed_tools": allowed_tools},
            )
            return {
                "allowed": True,
                "mode": "observe",
                "decision": "observed",
                "logged": True,
                "tool_name": tool_name,
                "reason": f"Tool '{tool_name}' is outside allowed_tools for @{slug} (observe mode)",
            }

        # mode == "enforce"
        self._log_event(
            action_name="swarmlite.tool_check",
            decision_code="tool-blocked",
            message=f"Blocked tool '{tool_name}' for @{slug} (enforce mode)",
            allowed=False,
            payload={**base_payload, "mode": "enforce", "allowed_tools": allowed_tools},
        )
        raise RoundtableForbidden(f"Tool '{tool_name}' is blocked by per-agent tool limit for @{slug}")

    # -- messages -----------------------------------------------------------

    def list_messages(self, room_id: str, after: int = 0, limit: int = 200) -> list[dict[str, Any]]:
        self.get_room(room_id)
        limit = max(1, min(limit, 500))
        with self._read() as connection:
            if after > 0:
                rows = connection.execute(
                    "SELECT * FROM roundtable_messages WHERE room_id = ? AND seq > ? ORDER BY seq ASC LIMIT ?",
                    (room_id, after, limit),
                ).fetchall()
            else:
                rows = connection.execute(
                    """
                    SELECT * FROM (
                        SELECT * FROM roundtable_messages WHERE room_id = ? ORDER BY seq DESC LIMIT ?
                    ) ORDER BY seq ASC
                    """,
                    (room_id, limit),
                ).fetchall()
        return [dict(row) for row in rows]

    def post_owner_message(self, room_id: str, content: str, sender_name: str = "Owner") -> dict[str, Any]:
        """A human message from the room owner. Handles /pause, /resume and @mentions."""
        content = _text(content, "content", MAX_MESSAGE_CHARS)
        command = content.lower()
        now = _now()
        expired_sweep: list[dict[str, Any]] = []
        with self._tx() as connection:
            expired_sweep = self._sweep_expired_seats(connection, now)
            state = self._read_swarmlite_state(connection)
            room = connection.execute("SELECT * FROM roundtable_rooms WHERE id = ?", (room_id,)).fetchone()
            if room is None:
                raise RoundtableNotFound("Room not found")
            message = self._insert_message(connection, room_id, "owner", None, sender_name[:60], content, None)
            notices: list[str] = []
            if command == "/pause":
                cancelled = self._set_paused(connection, room_id, True)
                notices.append(f"Room paused. Agents get no new work. Cancelled {cancelled} open job(s). Post /resume to continue.")
            elif command == "/resume":
                if state["stopped_all"]:
                    notices.append("Stop All is active. Use Resume All to restore operation.")
                else:
                    self._set_paused(connection, room_id, False)
                    notices.append("Room resumed. @mentions wake agents again.")
            elif state["stopped_all"]:
                if MENTION.search(content):
                    notices.append("Stop All is active, so no agent was woken. Use Resume All first.")
            elif room["paused"]:
                if MENTION.search(content):
                    notices.append("Room is paused, so no agent was woken. Post /resume first.")
            else:
                notices.extend(self._create_jobs(connection, room_id, message, now))
            for notice in notices:
                self._insert_message(connection, room_id, "system", None, "Roundtable", notice, message["id"])
        self._log_expired_seats(expired_sweep)
        return message

    def post_seat_message(self, seat: dict[str, Any], content: str, reply_to_id: str | None) -> dict[str, Any]:
        """An agent's own post (for example from MCP). Agent posts never wake agents."""
        content = _text(content, "content", MAX_MESSAGE_CHARS)
        with self._tx() as connection:
            if reply_to_id:
                self._require_message(connection, seat["room_id"], reply_to_id)
            return self._insert_message(
                connection, seat["room_id"], "agent", seat["id"], seat["display_name"], content, reply_to_id
            )

    def _require_message(self, connection: sqlite3.Connection, room_id: str, message_id: str) -> None:
        row = connection.execute(
            "SELECT 1 FROM roundtable_messages WHERE id = ? AND room_id = ?", (message_id, room_id)
        ).fetchone()
        if row is None:
            raise RoundtableError("reply_to_id is not a message in this room")

    def _insert_message(
        self,
        connection: sqlite3.Connection,
        room_id: str,
        sender_kind: str,
        seat_id: str | None,
        sender_name: str,
        content: str,
        reply_to_id: str | None,
    ) -> dict[str, Any]:
        now = _iso(_now())
        message_id = new_id()
        cursor = connection.execute(
            """
            INSERT INTO roundtable_messages (id, room_id, sender_kind, seat_id, sender_name, content, reply_to_id, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (message_id, room_id, sender_kind, seat_id, sender_name, content, reply_to_id, now),
        )
        self._touch_room(connection, room_id, now)
        return {
            "seq": cursor.lastrowid,
            "id": message_id,
            "room_id": room_id,
            "sender_kind": sender_kind,
            "seat_id": seat_id,
            "sender_name": sender_name,
            "content": content,
            "reply_to_id": reply_to_id,
            "created_at": now,
        }

    @staticmethod
    def _touch_room(connection: sqlite3.Connection, room_id: str, now: str) -> None:
        connection.execute("UPDATE roundtable_rooms SET updated_at = ? WHERE id = ?", (now, room_id))

    # -- pause --------------------------------------------------------------

    def set_paused(self, room_id: str, paused: bool) -> dict[str, Any]:
        with self._tx() as connection:
            if connection.execute("SELECT 1 FROM roundtable_rooms WHERE id = ?", (room_id,)).fetchone() is None:
                raise RoundtableNotFound("Room not found")
            if not paused:
                state = self._read_swarmlite_state(connection)
                if state["stopped_all"]:
                    raise RoundtableLocked("Stop All is active. Use Resume All to restore operation.")
            self._set_paused(connection, room_id, paused)
        return self.get_room(room_id)

    def _set_paused(self, connection: sqlite3.Connection, room_id: str, paused: bool) -> int:
        now = _iso(_now())
        connection.execute(
            "UPDATE roundtable_rooms SET paused = ?, paused_by_stop_all = 0, updated_at = ? WHERE id = ?",
            (int(paused), now, room_id),
        )
        if not paused:
            return 0
        return connection.execute(
            """
            UPDATE roundtable_jobs SET status = 'cancelled', reason = 'paused', updated_at = ?
            WHERE room_id = ? AND status IN ('pending', 'claimed')
            """,
            (now, room_id),
        ).rowcount

    # -- jobs ---------------------------------------------------------------

    def _create_jobs(
        self,
        connection: sqlite3.Connection,
        room_id: str,
        message: dict[str, Any],
        now: datetime,
    ) -> list[str]:
        slugs = set(MENTION.findall(message["content"].lower()))
        if not slugs:
            return []
        seats = connection.execute(
            """
            SELECT id, slug, display_name, enabled, expires_at, revoked_at
            FROM roundtable_seats
            WHERE room_id = ?
            ORDER BY created_at, rowid
            """,
            (room_id,),
        ).fetchall()
        targets = seats if "all" in slugs else [seat for seat in seats if seat["slug"] in slugs]
        hour_ago = _iso(now - timedelta(hours=1))
        cap = jobs_per_hour()
        notices = []
        for seat in targets:
            if seat["revoked_at"] is not None:
                notices.append(f"@{seat['slug']} was revoked and was not woken.")
                continue
            if self._is_seat_expired(seat, now):
                notices.append(f"@{seat['slug']} has expired and was not woken.")
                continue
            if not bool(seat["enabled"]):
                notices.append(f"@{seat['slug']} is switched off and was not woken.")
                continue
            recent = connection.execute(
                "SELECT COUNT(*) FROM roundtable_jobs WHERE seat_id = ? AND created_at > ? AND status != 'skipped'",
                (seat["id"], hour_ago),
            ).fetchone()[0]
            job_status, reason = ("pending", None) if recent < cap else ("skipped", "hourly cap")
            connection.execute(
                """
                INSERT OR IGNORE INTO roundtable_jobs
                    (id, room_id, seat_id, trigger_message_id, status, reason, created_at, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (new_id(), room_id, seat["id"], message["id"], job_status, reason, _iso(now), _iso(now)),
            )
            if job_status == "skipped":
                notices.append(f"@{seat['slug']} reached its limit of {cap} answers per hour, so it was not woken.")
        return notices

    def _expire_leases(self, connection: sqlite3.Connection, seat_id: str) -> None:
        now = _iso(_now())
        connection.execute(
            """
            UPDATE roundtable_jobs
            SET status = CASE WHEN attempts >= ? THEN 'expired' ELSE 'pending' END,
                claim_hash = NULL, note = NULL, updated_at = ?
            WHERE seat_id = ? AND status = 'claimed' AND lease_expires_at < ?
            """,
            (MAX_ATTEMPTS, now, seat_id, now),
        )

    def claim_next(self, seat: dict[str, Any]) -> dict[str, Any] | None:
        token = secrets.token_urlsafe(24)
        now = _now()
        with self._tx() as connection:
            expired_sweep = self._sweep_expired_seats(connection, now)
            state = self._read_swarmlite_state(connection)
            if state["stopped_all"]:
                self._log_expired_seats(expired_sweep)
                raise RoundtableLocked("Stop All is active. Agents are stopped until Resume All.")
            seat_row = connection.execute(
                "SELECT * FROM roundtable_seats WHERE id = ?",
                (seat["id"],),
            ).fetchone()
            if seat_row is None:
                self._log_expired_seats(expired_sweep)
                return None
            if seat_row["revoked_at"] is not None:
                self._log_expired_seats(expired_sweep)
                raise RoundtableForbidden("Agent seat has been revoked")
            if self._is_seat_expired(seat_row, now):
                self._log_expired_seats(expired_sweep)
                raise RoundtableForbidden("Agent seat has expired")
            if not bool(seat_row["enabled"]):
                self._log_expired_seats(expired_sweep)
                raise RoundtableForbidden("Agent seat is switched off")

            self._expire_leases(connection, seat["id"])
            room = connection.execute(
                "SELECT * FROM roundtable_rooms WHERE id = ?", (seat["room_id"],)
            ).fetchone()
            if room is None or room["paused"]:
                self._log_expired_seats(expired_sweep)
                return None
            row = connection.execute(
                """
                SELECT * FROM roundtable_jobs WHERE seat_id = ? AND status = 'pending'
                ORDER BY created_at ASC, rowid ASC LIMIT 1
                """,
                (seat["id"],),
            ).fetchone()
            if row is None:
                self._log_expired_seats(expired_sweep)
                return None
            pending_job_id = row["id"]
            trigger_id = row["trigger_message_id"]
            trigger_row = connection.execute(
                "SELECT sender_name, sender_kind FROM roundtable_messages WHERE id = ?",
                (trigger_id,),
            ).fetchone()
            seat_role = seat_row["role"] or "agent"
            requester_name = (trigger_row["sender_name"] if trigger_row else "owner") or "owner"
            requester_kind = (trigger_row["sender_kind"] if trigger_row else "owner") or "owner"
        self._log_expired_seats(expired_sweep)

        # Optional local-only controller check before starting an agent job.
        authorized_controller_url: str | None = None
        if state["controller_enabled"]:
            if not state["controller_url"]:
                self._cancel_pending_job(
                    pending_job_id,
                    seat["room_id"],
                    trigger_id,
                    reason="controller unreachable",
                    notice=f"Local controller is not configured; @{seat['slug']} was not started.",
                )
                self._log_event(
                    action_name="swarmlite.controller",
                    decision_code="controller-unreachable",
                    message=f"Refused job start for @{seat['slug']}: controller URL not configured",
                    allowed=False,
                    payload={"room_id": seat["room_id"], "seat_id": seat["id"], "job_id": pending_job_id},
                )
                return None
            try:
                hook = LocalControllerHook(state["controller_url"], state["controller_timeout_ms"])
                decision = hook.authorize_start(
                    {
                        "event": "job_start",
                        "room_id": seat["room_id"],
                        "seat_id": seat["id"],
                        "slug": seat["slug"],
                        "display_name": seat["display_name"],
                        "role": seat_role,
                        "requester": requester_name,
                        "requester_kind": requester_kind,
                        "job_id": pending_job_id,
                    }
                )
            except SwarmliteError as error:
                decision = {"allowed": False, "reachable": False, "revoke": False, "stop_all": False, "reason": str(error)}
            if not decision["allowed"]:
                if decision.get("stop_all"):
                    self.stop_all(reason=decision["reason"], source="controller", requester="controller")
                    raise RoundtableLocked(f"Controller activated Stop All: {decision['reason']}")
                if decision.get("revoke"):
                    self.revoke_seat(seat_id=seat["id"], reason=decision["reason"])
                    raise RoundtableForbidden(f"Agent seat revoked by controller: {decision['reason']}")
                code = "controller-denied" if decision["reachable"] else "controller-unreachable"
                self._cancel_pending_job(
                    pending_job_id,
                    seat["room_id"],
                    trigger_id,
                    reason=code,
                    notice=f"Local controller refused starting @{seat['slug']} ({decision['reason']}).",
                )
                self._log_event(
                    action_name="swarmlite.controller",
                    decision_code=code,
                    message=f"Controller refused job start for @{seat['slug']}: {decision['reason']}",
                    allowed=False,
                    payload={
                        "room_id": seat["room_id"],
                        "seat_id": seat["id"],
                        "slug": seat["slug"],
                        "job_id": pending_job_id,
                        "role": seat_role,
                        "requester": requester_name,
                        "reason": decision["reason"],
                    },
                )
                return None
            authorized_controller_url = state["controller_url"]

        now = _now()
        lease = _iso(now + timedelta(seconds=LEASE_SECONDS))
        expired_tx: list[dict[str, Any]] = []
        claim_error: Exception | None = None
        claimed_payload: dict[str, Any] | None = None
        with self._tx() as connection:
            expired_tx = self._sweep_expired_seats(connection, now)
            self._expire_leases(connection, seat["id"])
            state_tx = self._read_swarmlite_state(connection)
            seat_tx = connection.execute(
                "SELECT * FROM roundtable_seats WHERE id = ?",
                (seat["id"],),
            ).fetchone()
            room = connection.execute(
                "SELECT * FROM roundtable_rooms WHERE id = ?", (seat["room_id"],)
            ).fetchone()
            if state_tx["stopped_all"]:
                claim_error = RoundtableLocked("Stop All is active. Agents are stopped until Resume All.")
            elif seat_tx is None:
                claim_error = None
            elif seat_tx["revoked_at"] is not None:
                claim_error = RoundtableForbidden("Agent seat has been revoked")
            elif self._is_seat_expired(seat_tx, now):
                claim_error = RoundtableForbidden("Agent seat has expired")
            elif not bool(seat_tx["enabled"]):
                claim_error = RoundtableForbidden("Agent seat is switched off")
            elif state_tx["controller_enabled"] and state_tx["controller_url"] != authorized_controller_url:
                # Controller settings changed while authorization was pending; do not claim without fresh approval.
                claim_error = None
            elif room is None or room["paused"]:
                claim_error = None
            else:
                row = connection.execute(
                    """
                    SELECT * FROM roundtable_jobs WHERE id = ? AND seat_id = ? AND status = 'pending'
                    """,
                    (pending_job_id, seat["id"]),
                ).fetchone()
                if row is not None:
                    connection.execute(
                        """
                        UPDATE roundtable_jobs SET status = 'claimed', attempts = attempts + 1, claim_hash = ?,
                            lease_expires_at = ?, note = NULL, updated_at = ?
                        WHERE id = ?
                        """,
                        (_hash(token), lease, _iso(now), row["id"]),
                    )
                    trigger = connection.execute(
                        "SELECT * FROM roundtable_messages WHERE id = ?", (row["trigger_message_id"],)
                    ).fetchone()
                    context = connection.execute(
                        """
                        SELECT * FROM (
                            SELECT * FROM roundtable_messages WHERE room_id = ? AND seq <= ? ORDER BY seq DESC LIMIT ?
                        ) ORDER BY seq ASC
                        """,
                        (seat["room_id"], trigger["seq"], CONTEXT_MESSAGES),
                    ).fetchall()
                    claimed_payload = {
                        "id": row["id"],
                        "claim_token": token,
                        "room": {"id": room["id"], "name": room["name"]},
                        "trigger": self._public_message(trigger),
                        "context": [self._public_message(item) for item in context],
                        "lease_expires_at": lease,
                        "attempt": row["attempts"] + 1,
                        "limits": {
                            "max_reply_chars": MAX_MESSAGE_CHARS,
                            "lease_seconds": LEASE_SECONDS,
                            "context_messages": CONTEXT_MESSAGES,
                            "context_message_chars": CONTEXT_MESSAGE_CHARS,
                        },
                    }
        self._log_expired_seats(expired_tx)
        if claim_error is not None:
            raise claim_error
        return claimed_payload

    def _cancel_pending_job(
        self,
        job_id: str,
        room_id: str,
        trigger_id: str,
        *,
        reason: str,
        notice: str,
    ) -> None:
        now_iso = _iso(_now())
        with self._tx() as connection:
            updated = connection.execute(
                """
                UPDATE roundtable_jobs
                SET status = 'cancelled', reason = ?, claim_hash = NULL, note = NULL, updated_at = ?
                WHERE id = ? AND status = 'pending'
                """,
                (reason[:120], now_iso, job_id),
            ).rowcount
            if updated:
                self._insert_message(connection, room_id, "system", None, "Roundtable", notice, trigger_id)

    @staticmethod
    def _public_message(row: sqlite3.Row) -> dict[str, Any]:
        return {
            "id": row["id"],
            "sender_name": row["sender_name"],
            "sender_type": "HUMAN" if row["sender_kind"] == "owner" else ("BOT" if row["sender_kind"] == "agent" else "SYSTEM"),
            "content": row["content"][:CONTEXT_MESSAGE_CHARS],
            "created_at": row["created_at"],
        }

    def _claimed_job(self, connection: sqlite3.Connection, seat: dict[str, Any], job_id: str, token: str) -> sqlite3.Row:
        self._expire_leases(connection, seat["id"])
        row = connection.execute(
            "SELECT * FROM roundtable_jobs WHERE id = ? AND seat_id = ?", (job_id, seat["id"])
        ).fetchone()
        if row is None:
            raise RoundtableNotFound("Job not found")
        if row["status"] != "claimed" or not row["claim_hash"] or not hmac.compare_digest(row["claim_hash"], _hash(token or "")):
            raise JobConflict("This claim is no longer valid", row["status"])
        return row

    def heartbeat(self, seat: dict[str, Any], job_id: str, token: str, note: str | None) -> dict[str, Any]:
        now = _now()
        with self._tx() as connection:
            self._claimed_job(connection, seat, job_id, token)
            lease = _iso(now + timedelta(seconds=LEASE_SECONDS))
            connection.execute(
                "UPDATE roundtable_jobs SET lease_expires_at = ?, note = ?, updated_at = ? WHERE id = ?",
                (lease, (note or "working")[:120], _iso(now), job_id),
            )
        return {"id": job_id, "status": "claimed", "lease_expires_at": lease}

    def complete(self, seat: dict[str, Any], job_id: str, token: str, content: str) -> dict[str, Any]:
        """Post exactly one reply and mark the job done, in one transaction.
        Repeating the call with the same claim returns the same reply."""
        content = _text(content, "content", MAX_MESSAGE_CHARS)
        with self._tx() as connection:
            row = connection.execute(
                "SELECT * FROM roundtable_jobs WHERE id = ? AND seat_id = ?", (job_id, seat["id"])
            ).fetchone()
            if (
                row is not None
                and row["status"] == "done"
                and row["claim_hash"]
                and hmac.compare_digest(row["claim_hash"], _hash(token or ""))
            ):
                reply = connection.execute(
                    "SELECT * FROM roundtable_messages WHERE id = ?", (row["reply_message_id"],)
                ).fetchone()
                return {"job": {"id": job_id, "status": "done"}, "message": dict(reply)}
            row = self._claimed_job(connection, seat, job_id, token)
            message = self._insert_message(
                connection, row["room_id"], "agent", seat["id"], seat["display_name"], content, row["trigger_message_id"]
            )
            connection.execute(
                "UPDATE roundtable_jobs SET status = 'done', reply_message_id = ?, note = NULL, updated_at = ? WHERE id = ?",
                (message["id"], _iso(_now()), job_id),
            )
        return {"job": {"id": job_id, "status": "done"}, "message": message}

    def fail(self, seat: dict[str, Any], job_id: str, token: str, error: str, retry: bool) -> dict[str, Any]:
        with self._tx() as connection:
            row = self._claimed_job(connection, seat, job_id, token)
            again = retry and row["attempts"] < MAX_ATTEMPTS
            new_status = "pending" if again else "failed"
            connection.execute(
                """
                UPDATE roundtable_jobs SET status = ?, reason = ?, claim_hash = NULL, note = NULL, updated_at = ?
                WHERE id = ?
                """,
                (new_status, (error or "failed")[:200], _iso(_now()), job_id),
            )
            if not again:
                self._insert_message(
                    connection,
                    row["room_id"],
                    "system",
                    None,
                    "Roundtable",
                    f"{seat['display_name']} could not answer ({(error or 'failed')[:120]}).",
                    row["trigger_message_id"],
                )
        return {"id": job_id, "status": new_status}
