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
SEAT_ID = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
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


class RoundtableUnauthorized(PermissionError):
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
                    controller_stop_held INTEGER NOT NULL DEFAULT 0,
                    controller_stop_id TEXT,
                    controller_stop_url TEXT,
                    controller_stop_instance_id TEXT,
                    controller_stop_generation INTEGER,
                    controller_enrolled_url TEXT,
                    controller_enrolled_instance_id TEXT,
                    controller_enrollment_seq INTEGER NOT NULL DEFAULT 0,
                    controller_last_stop_url TEXT,
                    controller_last_stop_generation INTEGER,
                    stop_seq INTEGER NOT NULL DEFAULT 0,
                    controller_enabled_set INTEGER NOT NULL DEFAULT 0,
                    controller_enabled INTEGER NOT NULL DEFAULT 0,
                    controller_url_set INTEGER NOT NULL DEFAULT 0,
                    controller_url TEXT,
                    controller_timeout_ms INTEGER,
                    updated_at TEXT NOT NULL
                );

                -- Per-instance high-water stop generation history so replay protection
                -- stays scoped to each controller instance across resolved handoffs.
                CREATE TABLE IF NOT EXISTS swarmlite_controller_generations (
                    controller_url TEXT NOT NULL,
                    controller_instance_id TEXT NOT NULL,
                    last_stop_generation INTEGER NOT NULL,
                    updated_at TEXT NOT NULL,
                    PRIMARY KEY (controller_url, controller_instance_id)
                );

                -- Seat IDs revoked before their seat was created. A seat with one of
                -- these IDs can never be created (checked inside the create transaction).
                CREATE TABLE IF NOT EXISTS swarmlite_revoked_seat_ids (
                    seat_id TEXT PRIMARY KEY,
                    reason TEXT,
                    revoked_at TEXT NOT NULL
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
            self._ensure_columns(
                connection,
                "swarmlite_state",
                {
                    "controller_stop_held": "INTEGER NOT NULL DEFAULT 0",
                    "controller_stop_id": "TEXT",
                    "controller_stop_url": "TEXT",
                    "controller_stop_instance_id": "TEXT",
                    "controller_stop_generation": "INTEGER",
                    "controller_enrolled_url": "TEXT",
                    "controller_enrolled_instance_id": "TEXT",
                    "controller_enrollment_seq": "INTEGER NOT NULL DEFAULT 0",
                    "controller_last_stop_url": "TEXT",
                    "controller_last_stop_generation": "INTEGER",
                    "stop_seq": "INTEGER NOT NULL DEFAULT 0",
                },
            )
            self._backfill_controller_generations(connection)

    @staticmethod
    def _ensure_columns(connection: sqlite3.Connection, table: str, expected: dict[str, str]) -> None:
        existing = {row["name"] for row in connection.execute(f"PRAGMA table_info({table})").fetchall()}
        for name, ddl in expected.items():
            if name not in existing:
                connection.execute(f"ALTER TABLE {table} ADD COLUMN {name} {ddl}")

    @staticmethod
    def _backfill_controller_generations(connection: sqlite3.Connection) -> None:
        """Backfill enrolled controller lineage and per-instance stop generations on upgrade."""
        row = connection.execute("SELECT * FROM swarmlite_state WHERE id = 1").fetchone()
        if row is None:
            return
        now = _iso(_now())
        enrolled_url = row["controller_enrolled_url"]
        enrolled_inst = row["controller_enrolled_instance_id"]
        if enrolled_inst is None and row["controller_stop_held"] and row["controller_stop_instance_id"]:
            enrolled_url = row["controller_stop_url"]
            enrolled_inst = row["controller_stop_instance_id"]
            connection.execute(
                """
                UPDATE swarmlite_state
                SET controller_enrolled_url = ?,
                    controller_enrolled_instance_id = ?,
                    controller_enrollment_seq = CASE WHEN controller_enrollment_seq < 1 THEN 1 ELSE controller_enrollment_seq END
                WHERE id = 1
                """,
                (enrolled_url, enrolled_inst),
            )
        elif enrolled_inst is not None and int(row["controller_enrollment_seq"] or 0) == 0:
            connection.execute(
                "UPDATE swarmlite_state SET controller_enrollment_seq = 1 WHERE id = 1"
            )
        if row["controller_last_stop_generation"] is not None:
            url_key = row["controller_last_stop_url"] or ""
            inst_key = enrolled_inst or row["controller_stop_instance_id"] or ""
            connection.execute(
                """
                INSERT OR IGNORE INTO swarmlite_controller_generations (
                    controller_url, controller_instance_id, last_stop_generation, updated_at
                ) VALUES (?, ?, ?, ?)
                """,
                (url_key, inst_key, int(row["controller_last_stop_generation"]), now),
            )
        connection.commit()

    @staticmethod
    def _get_controller_generation(
        connection: sqlite3.Connection,
        controller_url: str | None,
        controller_instance_id: str | None,
    ) -> int | None:
        row = connection.execute(
            """
            SELECT last_stop_generation
            FROM swarmlite_controller_generations
            WHERE controller_url = ? AND controller_instance_id = ?
            """,
            (controller_url or "", controller_instance_id or ""),
        ).fetchone()
        return int(row["last_stop_generation"]) if row is not None else None

    @staticmethod
    def _record_controller_generation(
        connection: sqlite3.Connection,
        controller_url: str | None,
        controller_instance_id: str | None,
        generation: int,
        now_iso: str,
    ) -> None:
        connection.execute(
            """
            INSERT INTO swarmlite_controller_generations (
                controller_url, controller_instance_id, last_stop_generation, updated_at
            ) VALUES (?, ?, ?, ?)
            ON CONFLICT(controller_url, controller_instance_id) DO UPDATE SET
                last_stop_generation = MAX(last_stop_generation, excluded.last_stop_generation),
                updated_at = excluded.updated_at
            """,
            (controller_url or "", controller_instance_id or "", int(generation), now_iso),
        )

    def _enroll_controller_in_tx(
        self,
        connection: sqlite3.Connection,
        state: dict[str, Any],
        controller_url: str,
        controller_instance_id: str,
        now_iso: str,
    ) -> dict[str, Any] | None:
        """Atomically enroll a controller instance inside an admission transaction once no hold is active."""
        prev_url = state.get("controller_enrolled_url")
        prev_inst = state.get("controller_enrolled_instance_id")
        if prev_url == controller_url and prev_inst == controller_instance_id:
            return None
        self._ensure_state_row(connection, now_iso)
        inst_gen = self._get_controller_generation(connection, controller_url, controller_instance_id)
        next_enrollment_seq = int(state.get("controller_enrollment_seq") or 0) + 1
        connection.execute(
            """
            UPDATE swarmlite_state
            SET controller_enrolled_url = ?,
                controller_enrolled_instance_id = ?,
                controller_enrollment_seq = ?,
                controller_last_stop_url = ?,
                controller_last_stop_generation = ?,
                updated_at = ?
            WHERE id = 1
            """,
            (
                controller_url,
                controller_instance_id,
                next_enrollment_seq,
                controller_url if inst_gen is not None else None,
                inst_gen,
                now_iso,
            ),
        )
        return {
            "action_name": "swarmlite.controller",
            "decision_code": "controller-enrolled",
            "message": f"Enrolled local controller instance {controller_instance_id}",
            "allowed": True,
            "payload": {
                "controller_url": controller_url,
                "controller_id": controller_instance_id,
                "previous_controller_id": prev_inst,
                "enrollment_seq": next_enrollment_seq,
                "last_stop_generation": inst_gen,
            },
        }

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
                "controller_stop_held": False,
                "controller_stop_id": None,
                "controller_stop_url": None,
                "controller_stop_instance_id": None,
                "controller_stop_generation": None,
                "controller_enrolled_url": None,
                "controller_enrolled_instance_id": None,
                "controller_enrollment_seq": 0,
                "controller_last_stop_url": None,
                "controller_last_stop_generation": None,
                "stop_seq": 0,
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
            "controller_stop_held": bool(row["controller_stop_held"]),
            "controller_stop_id": row["controller_stop_id"],
            "controller_stop_url": row["controller_stop_url"],
            "controller_stop_instance_id": row["controller_stop_instance_id"],
            "controller_stop_generation": row["controller_stop_generation"],
            "controller_enrolled_url": row["controller_enrolled_url"],
            "controller_enrolled_instance_id": row["controller_enrolled_instance_id"],
            "controller_enrollment_seq": int(row["controller_enrollment_seq"] or 0),
            "controller_last_stop_url": row["controller_last_stop_url"],
            "controller_last_stop_generation": row["controller_last_stop_generation"],
            "stop_seq": int(row["stop_seq"] or 0),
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

            prev_url = current["controller_url"]
            prev_enabled = bool(current["controller_enabled"])
            next_url = prev_url
            if controller_url is not _UNCHANGED:
                if controller_url is None or not str(controller_url).strip():
                    next_url = None
                else:
                    try:
                        next_url = validate_local_controller_url(str(controller_url))
                    except SwarmliteError as error:
                        raise RoundtableError(str(error)) from error

            next_enabled = prev_enabled
            if controller_enabled is not _UNCHANGED:
                next_enabled = bool(controller_enabled)
                if next_enabled and not next_url:
                    raise RoundtableError("A local loopback controller_url is required to enable the controller hook")

            if controller_url is not _UNCHANGED:
                connection.execute(
                    "UPDATE swarmlite_state SET controller_url_set = 1, controller_url = ?, updated_at = ? WHERE id = 1",
                    (next_url, now),
                )

            if controller_enabled is not _UNCHANGED:
                connection.execute(
                    "UPDATE swarmlite_state SET controller_enabled_set = 1, controller_enabled = ?, updated_at = ? WHERE id = 1",
                    (int(next_enabled), now),
                )

            url_changed = next_url != prev_url
            enabled_changed = next_enabled != prev_enabled
            if url_changed and not current["controller_stop_held"]:
                connection.execute(
                    """
                    UPDATE swarmlite_state
                    SET controller_enrolled_url = NULL,
                        controller_enrolled_instance_id = NULL,
                        controller_last_stop_url = NULL,
                        controller_last_stop_generation = NULL,
                        updated_at = ?
                    WHERE id = 1
                    """,
                    (now,),
                )
            if url_changed or enabled_changed:
                connection.execute(
                    """
                    UPDATE swarmlite_state
                    SET controller_enrollment_seq = controller_enrollment_seq + 1,
                        updated_at = ?
                    WHERE id = 1
                    """,
                    (now,),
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

    def stop_all(
        self,
        reason: str | None = None,
        *,
        source: str = "owner",
        requester: str | None = None,
        stop_id: str | None = None,
        stop_generation: int | None = None,
        controller_id: str | None = None,
        revoke_seat_ids: list[str] | None = None,
        inline: bool = False,
        expected_controller_url: str | None = None,
        expected_enrollment_seq: int | None = None,
        expected_seat_id: str | None = None,
        expected_seat_key_hash: str | None = None,
    ) -> dict[str, Any]:
        now = _iso(_now())
        cleaned_source = "controller" if (source or "").strip().lower() == "controller" else "owner"
        cleaned_requester = (requester or "").strip()[:60] or cleaned_source
        default_reason = "Controller activated Stop All" if cleaned_source == "controller" else "Operator activated Stop All"
        cleaned_reason = (reason or "").strip()[:200] or default_reason
        cleaned_stop_id: str | None = None
        if stop_id is not None:
            if not isinstance(stop_id, str):
                raise RoundtableError("stop_id must be a string")
            cleaned_stop_id = stop_id.strip()[:128] or None
        cleaned_stop_generation: int | None = None
        if stop_generation is not None:
            if isinstance(stop_generation, bool) or not isinstance(stop_generation, int) or stop_generation < 1:
                raise RoundtableError("stop_generation must be a positive integer")
            cleaned_stop_generation = int(stop_generation)
        cleaned_controller_id: str | None = None
        if controller_id is not None:
            if not isinstance(controller_id, str):
                raise RoundtableError("controller_id must be a string")
            cleaned_controller_id = controller_id.strip()[:128] or None
        cleaned_revoke_seat_ids: list[str] = []
        if revoke_seat_ids is not None:
            if not isinstance(revoke_seat_ids, list):
                raise RoundtableError("revoke_seat_ids must be a list of seat IDs")
            seen_sids: set[str] = set()
            for raw_sid in revoke_seat_ids:
                if not isinstance(raw_sid, str):
                    raise RoundtableError("Each seat_id in revoke_seat_ids must be a string")
                sid = raw_sid.strip()
                if not sid:
                    continue
                if not SEAT_ID.match(sid):
                    raise RoundtableError("seat_id must be 1-64 letters, digits, '_' or '-'")
                if sid not in seen_sids:
                    seen_sids.add(sid)
                    cleaned_revoke_seat_ids.append(sid)
        ignored_stale_controller = False
        ignored_stale_generation = False
        lineage_conflict = False
        idempotent_repeat = False
        seat_auth_error: Exception | None = None
        stopped_rooms = 0
        cancelled_jobs = 0
        next_stop_seq = 0
        next_held = False
        next_stop_id: str | None = None
        next_stop_url: str | None = None
        next_stop_instance_id: str | None = None
        next_stop_gen: int | None = None
        next_enrolled_url: str | None = None
        next_enrolled_instance_id: str | None = None
        next_last_url: str | None = None
        next_last_gen: int | None = None
        revoked_seat_ids: list[str] = []
        revoked_existing_logs: list[dict[str, Any]] = []
        revoked_precreate_logs: list[str] = []
        with self._tx() as connection:
            self._ensure_state_row(connection, now)
            state = self._read_swarmlite_state(connection)
            if expected_seat_id is not None and expected_seat_key_hash is not None:
                seat_row = connection.execute(
                    "SELECT key_hash FROM roundtable_seats WHERE id = ?",
                    (expected_seat_id,),
                ).fetchone()
                seat_auth_error = self._verify_seat_key_in_tx(seat_row, expected_seat_key_hash)
            if seat_auth_error is None and expected_controller_url is not None and (
                not state["controller_enabled"] or state["controller_url"] != expected_controller_url
            ):
                ignored_stale_controller = True
            if seat_auth_error is None and not ignored_stale_controller and expected_enrollment_seq is not None and (
                int(state.get("controller_enrollment_seq") or 0) != expected_enrollment_seq
            ):
                ignored_stale_controller = True
            if seat_auth_error is None and not ignored_stale_controller:
                existing_hold = bool(state["stopped_all"] and state["controller_stop_held"])
                origin_url = expected_controller_url or (
                    state["controller_url"] if state["controller_enabled"] else None
                )
                last_ctrl_url = state.get("controller_last_stop_url")
                last_ctrl_gen = state.get("controller_last_stop_generation")
                active_ctrl_gen = state.get("controller_stop_generation")
                active_ctrl_instance = state.get("controller_stop_instance_id")
                enrolled_url = state.get("controller_enrolled_url")
                enrolled_instance = state.get("controller_enrolled_instance_id")
                same_enrolled_url = (origin_url is not None and enrolled_url == origin_url) or (
                    origin_url is None and enrolled_url is None
                )

                # 1. Controller-state continuity check: an unresolved hold placed by a controller
                #    instance can NEVER be displaced by a different or fresh controller instance,
                #    even if the newcomer sends a higher stop_generation counter.
                if (
                    cleaned_source == "controller"
                    and existing_hold
                    and (
                        (active_ctrl_instance is not None and cleaned_controller_id != active_ctrl_instance)
                        or (active_ctrl_instance is None and cleaned_controller_id is not None)
                    )
                ):
                    ignored_stale_generation = True
                    lineage_conflict = True

                # 2. Enrolled controller instance check: once a lineage-tracked controller is enrolled
                #    at this URL, only that enrolled instance may place a controller-held Stop All
                #    until a replacement instance is legitimately enrolled after any hold is resolved.
                if (
                    not ignored_stale_generation
                    and cleaned_source == "controller"
                    and not existing_hold
                    and same_enrolled_url
                    and enrolled_instance is not None
                    and cleaned_controller_id != enrolled_instance
                ):
                    ignored_stale_generation = True
                    lineage_conflict = True

                # 3. Per-instance monotonic stop generation check inside the same transaction.
                if not ignored_stale_generation and cleaned_source == "controller" and cleaned_stop_generation is not None:
                    inst_last_gen = self._get_controller_generation(connection, origin_url, cleaned_controller_id)
                    same_active_ctrl = (origin_url is not None and state.get("controller_stop_url") == origin_url) or (
                        origin_url is None and state.get("controller_stop_url") is None
                    )
                    if inst_last_gen is not None and cleaned_stop_generation < inst_last_gen:
                        ignored_stale_generation = True
                    elif inst_last_gen is not None and cleaned_stop_generation == inst_last_gen:
                        if (
                            existing_hold
                            and same_active_ctrl
                            and active_ctrl_instance == cleaned_controller_id
                            and active_ctrl_gen is not None
                            and cleaned_stop_generation == int(active_ctrl_gen)
                            and (cleaned_stop_id is None or cleaned_stop_id == state["controller_stop_id"])
                        ):
                            # Repeated delivery for the already-applied controller stop: idempotent.
                            idempotent_repeat = True
                            next_stop_seq = int(state.get("stop_seq") or 0)
                            next_held = True
                            next_stop_id = state["controller_stop_id"]
                            next_stop_url = state["controller_stop_url"]
                            next_stop_instance_id = active_ctrl_instance
                            next_stop_gen = active_ctrl_gen
                            next_enrolled_url = enrolled_url
                            next_enrolled_instance_id = enrolled_instance
                            next_last_url = last_ctrl_url
                            next_last_gen = last_ctrl_gen
                        else:
                            # Either this generation was already cleared, or a conflicting stop_id
                            # attempted to displace an unresolved hold at the same generation.
                            ignored_stale_generation = True

                if not ignored_stale_generation and not idempotent_repeat:
                    next_stop_seq = int(state.get("stop_seq") or 0) + 1
                    next_enrolled_url = enrolled_url
                    next_enrolled_instance_id = enrolled_instance
                    next_last_url = last_ctrl_url
                    next_last_gen = last_ctrl_gen
                    if cleaned_source == "controller" and inline:
                        if existing_hold:
                            # A delayed inline denial must never overwrite an existing correlated hold.
                            next_held = True
                            next_stop_id = state["controller_stop_id"]
                            next_stop_url = state["controller_stop_url"]
                            next_stop_instance_id = active_ctrl_instance
                            next_stop_gen = active_ctrl_gen
                        elif cleaned_stop_id is not None:
                            next_held = True
                            next_stop_id = cleaned_stop_id
                            next_stop_url = origin_url
                            next_stop_instance_id = cleaned_controller_id
                            next_stop_gen = cleaned_stop_generation
                            if cleaned_controller_id is not None:
                                next_enrolled_url = origin_url
                                next_enrolled_instance_id = cleaned_controller_id
                            if cleaned_stop_generation is not None:
                                next_last_url = origin_url
                                next_last_gen = cleaned_stop_generation
                                self._record_controller_generation(
                                    connection, origin_url, cleaned_controller_id, cleaned_stop_generation, now
                                )
                        else:
                            # Uncorrelated inline stop activates Stop All without establishing a hold
                            # under a synthetic stop_id that the controller never recorded.
                            next_held = False
                            next_stop_id = None
                            next_stop_url = None
                            next_stop_instance_id = None
                            next_stop_gen = None
                    elif cleaned_source == "controller":
                        next_held = True
                        next_stop_id = cleaned_stop_id or f"stop_{secrets.token_hex(12)}"
                        next_stop_url = origin_url
                        next_stop_instance_id = cleaned_controller_id
                        next_stop_gen = cleaned_stop_generation
                        if cleaned_controller_id is not None:
                            next_enrolled_url = origin_url
                            next_enrolled_instance_id = cleaned_controller_id
                        if cleaned_stop_generation is not None:
                            next_last_url = origin_url
                            next_last_gen = cleaned_stop_generation
                            self._record_controller_generation(
                                connection, origin_url, cleaned_controller_id, cleaned_stop_generation, now
                            )
                    elif existing_hold:
                        # Ordinary owner Stop All must never downgrade an active controller-held stop.
                        next_held = True
                        next_stop_id = state["controller_stop_id"]
                        next_stop_url = state["controller_stop_url"]
                        next_stop_instance_id = active_ctrl_instance
                        next_stop_gen = active_ctrl_gen
                    else:
                        next_held = False
                        next_stop_id = None
                        next_stop_url = None
                        next_stop_instance_id = None
                        next_stop_gen = None
                    next_enrollment_seq = int(state.get("controller_enrollment_seq") or 0)
                    if next_enrolled_url != enrolled_url or next_enrolled_instance_id != enrolled_instance:
                        next_enrollment_seq += 1
                    connection.execute(
                        """
                        UPDATE swarmlite_state
                        SET stopped_all = 1,
                            stopped_reason = ?,
                            stopped_at = ?,
                            controller_stop_held = ?,
                            controller_stop_id = ?,
                            controller_stop_url = ?,
                            controller_stop_instance_id = ?,
                            controller_stop_generation = ?,
                            controller_enrolled_url = ?,
                            controller_enrolled_instance_id = ?,
                            controller_enrollment_seq = ?,
                            controller_last_stop_url = ?,
                            controller_last_stop_generation = ?,
                            stop_seq = ?,
                            updated_at = ?
                        WHERE id = 1
                        """,
                        (
                            cleaned_reason,
                            now,
                            int(next_held),
                            next_stop_id,
                            next_stop_url,
                            next_stop_instance_id,
                            next_stop_gen,
                            next_enrolled_url,
                            next_enrolled_instance_id,
                            next_enrollment_seq,
                            next_last_url,
                            next_last_gen,
                            next_stop_seq,
                            now,
                        ),
                    )
                    rooms = connection.execute("SELECT id, paused FROM roundtable_rooms").fetchall()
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

                # Commit exact-ID revocations atomically with the stop (and idempotently on repeat),
                # including tombstones for seat IDs whose creation is still in flight.
                if not ignored_stale_generation:
                    for sid in cleaned_revoke_seat_ids:
                        seat_row = connection.execute(
                            "SELECT * FROM roundtable_seats WHERE id = ?",
                            (sid,),
                        ).fetchone()
                        if seat_row is None:
                            inserted = connection.execute(
                                "INSERT OR IGNORE INTO swarmlite_revoked_seat_ids (seat_id, reason, revoked_at) VALUES (?, ?, ?)",
                                (sid, cleaned_reason, now),
                            ).rowcount
                            if inserted > 0:
                                revoked_precreate_logs.append(sid)
                        else:
                            already_revoked = seat_row["revoked_at"] is not None
                            connection.execute(
                                "INSERT OR IGNORE INTO swarmlite_revoked_seat_ids (seat_id, reason, revoked_at) VALUES (?, ?, ?)",
                                (seat_row["id"], cleaned_reason, seat_row["revoked_at"] or now),
                            )
                            if not already_revoked:
                                connection.execute(
                                    """
                                    UPDATE roundtable_seats
                                    SET enabled = 0, revoked_at = ?, key_hash = ?
                                    WHERE id = ?
                                    """,
                                    (now, _hash(secrets.token_urlsafe(32)), seat_row["id"]),
                                )
                            seat_cancelled = connection.execute(
                                """
                                UPDATE roundtable_jobs
                                SET status = 'cancelled', reason = 'revoked', claim_hash = NULL, note = NULL, updated_at = ?
                                WHERE seat_id = ? AND status IN ('pending', 'claimed')
                                """,
                                (now, seat_row["id"]),
                            ).rowcount
                            if not already_revoked:
                                self._insert_message(
                                    connection,
                                    seat_row["room_id"],
                                    "system",
                                    None,
                                    "Roundtable",
                                    f"@{seat_row['slug']} was revoked ({cleaned_reason}). Cancelled {seat_cancelled} open job(s).",
                                    None,
                                )
                                revoked_existing_logs.append(
                                    {
                                        "room_id": seat_row["room_id"],
                                        "seat_id": seat_row["id"],
                                        "slug": seat_row["slug"],
                                        "cancelled_jobs": seat_cancelled,
                                    }
                                )
                        revoked_seat_ids.append(sid)

        if seat_auth_error is not None:
            raise seat_auth_error

        if ignored_stale_controller:
            self._log_event(
                action_name="swarmlite.controller",
                decision_code="controller-command-ignored",
                message="Ignored Stop All command from stale or disabled controller",
                allowed=False,
                payload={"command": "stop_all", "expected_controller_url": expected_controller_url},
            )
            return {
                **self.get_swarmlite_status(),
                "applied": False,
                "stale": True,
                "source": cleaned_source,
                "requester": cleaned_requester,
                "stop_id": None,
                "stop_seq": int(state.get("stop_seq") or 0),
                "revoked_seat_ids": [],
                "stopped_rooms": 0,
                "cancelled_jobs": 0,
                "controller_notified": None,
            }

        if ignored_stale_generation:
            current_status = self.get_swarmlite_status()
            self._log_event(
                action_name="swarmlite.controller",
                decision_code="controller-stop-lineage-conflict" if lineage_conflict else "controller-stop-stale-ignored",
                message=(
                    "Ignored controller Stop All from a different or unenrolled controller instance"
                    if lineage_conflict
                    else f"Ignored stale controller Stop All (generation {cleaned_stop_generation})"
                ),
                allowed=False,
                payload={
                    "command": "stop_all",
                    "stale_stop_id": cleaned_stop_id,
                    "stale_generation": cleaned_stop_generation,
                    "lineage_conflict": lineage_conflict,
                    "current_stop_id": current_status.get("controller_stop_id"),
                    "current_generation": current_status.get("controller_last_stop_generation"),
                },
            )
            return {
                **current_status,
                "applied": False,
                "stale": True,
                "lineage_conflict": lineage_conflict,
                "source": cleaned_source,
                "requester": cleaned_requester,
                "stop_id": current_status.get("controller_stop_id"),
                "stop_seq": int(current_status.get("stop_seq") or 0),
                "revoked_seat_ids": [],
                "stopped_rooms": 0,
                "cancelled_jobs": 0,
                "controller_notified": None,
            }

        self._log_event(
            action_name="swarmlite.stop_all",
            decision_code="stop-all-activated",
            message=f"Stop All activated by {cleaned_requester}: {cleaned_reason} ({stopped_rooms} room(s) stopped, {cancelled_jobs} job(s) cancelled)",
            allowed=True,
            payload={
                "source": cleaned_source,
                "requester": cleaned_requester,
                "reason": cleaned_reason,
                "controller_stop_held": next_held,
                "stop_id": next_stop_id,
                "stop_seq": next_stop_seq,
                "revoked_seat_ids": revoked_seat_ids,
                "stopped_rooms": stopped_rooms,
                "cancelled_jobs": cancelled_jobs,
            },
        )
        for sid in revoked_precreate_logs:
            self._log_event(
                action_name="swarmlite.revoke",
                decision_code="agent-revoked-before-create",
                message=f"Revoked seat ID {sid} before creation ({cleaned_reason}); it can no longer be created",
                allowed=False,
                payload={"seat_id": sid, "reason": cleaned_reason, "stop_id": next_stop_id},
            )
        for item in revoked_existing_logs:
            self._log_event(
                action_name="swarmlite.revoke",
                decision_code="agent-revoked",
                message=f"Revoked agent @{item['slug']} ({cleaned_reason})",
                allowed=False,
                payload={
                    "room_id": item["room_id"],
                    "seat_id": item["seat_id"],
                    "slug": item["slug"],
                    "reason": cleaned_reason,
                    "stop_id": next_stop_id,
                    "cancelled_jobs": item["cancelled_jobs"],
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
            "applied": True,
            "already_applied": idempotent_repeat,
            "source": cleaned_source,
            "requester": cleaned_requester,
            "stop_id": next_stop_id,
            "stop_generation": next_stop_gen,
            "stop_seq": next_stop_seq,
            "revoked_seat_ids": revoked_seat_ids,
            "stopped_rooms": stopped_rooms,
            "cancelled_jobs": cancelled_jobs,
            "controller_notified": controller_notified,
        }

    def resume_all(self) -> dict[str, Any]:
        with self._read() as connection:
            initial_state = self._read_swarmlite_state(connection)

        controller_authorized = False
        expected_stop_id: str | None = None
        expected_stop_seq: int | None = None
        expected_enrollment_seq: int | None = None
        expected_controller_url: str | None = None
        expected_stop_url: str | None = None
        expected_stop_instance: str | None = None
        if initial_state["stopped_all"] and initial_state["controller_stop_held"]:
            expected_stop_id = initial_state["controller_stop_id"]
            expected_stop_seq = int(initial_state.get("stop_seq") or 0)
            expected_enrollment_seq = int(initial_state.get("controller_enrollment_seq") or 0)
            expected_stop_url = initial_state.get("controller_stop_url")
            expected_stop_instance = initial_state.get("controller_stop_instance_id")
            consulted_url = initial_state["controller_url"]
            if expected_stop_url and (not initial_state["controller_enabled"] or consulted_url != expected_stop_url):
                self._log_event(
                    action_name="swarmlite.controller",
                    decision_code="controller-resume-wrong-controller",
                    message="Refused Resume All: controller-held Stop All is bound to the originating controller",
                    allowed=False,
                    payload={
                        "event": "resume_all",
                        "stop_id": expected_stop_id,
                        "stop_seq": expected_stop_seq,
                        "origin_controller_url": expected_stop_url,
                        "current_controller_url": consulted_url,
                    },
                )
                raise RoundtableLocked(
                    "Controller-held Stop All is bound to the originating controller; restore that controller to authorize Resume All"
                )
            if not initial_state["controller_enabled"] or not consulted_url:
                self._log_event(
                    action_name="swarmlite.controller",
                    decision_code="controller-resume-unreachable",
                    message="Refused Resume All: controller-held Stop All requires an enabled local controller",
                    allowed=False,
                    payload={"event": "resume_all", "stop_id": expected_stop_id, "stop_seq": expected_stop_seq},
                )
                raise RoundtableUnavailable("Controller-held Stop All requires an enabled local controller to authorize Resume All")
            try:
                hook = LocalControllerHook(consulted_url, initial_state["controller_timeout_ms"])
            except SwarmliteError as error:
                self._log_event(
                    action_name="swarmlite.controller",
                    decision_code="controller-resume-unreachable",
                    message=f"Refused Resume All: {error}",
                    allowed=False,
                    payload={"event": "resume_all", "stop_id": expected_stop_id, "stop_seq": expected_stop_seq},
                )
                raise RoundtableUnavailable(str(error)) from error
            resume_payload: dict[str, Any] = {
                "event": "resume_all",
                "stop_id": expected_stop_id,
                "stop_seq": expected_stop_seq,
                "stopped_at": initial_state["stopped_at"],
                "reason": initial_state["stopped_reason"],
            }
            if expected_stop_instance:
                resume_payload["controller_id"] = expected_stop_instance
            decision = hook.authorize_start(resume_payload)
            if decision["allowed"] and expected_stop_instance and decision.get("controller_id") != expected_stop_instance:
                self._log_event(
                    action_name="swarmlite.controller",
                    decision_code="controller-resume-wrong-controller",
                    message="Refused Resume All: controller response lineage did not match originating hold",
                    allowed=False,
                    payload={
                        "event": "resume_all",
                        "stop_id": expected_stop_id,
                        "expected_controller_id": expected_stop_instance,
                        "response_controller_id": decision.get("controller_id"),
                    },
                )
                raise RoundtableLocked("Controller-held Stop All is bound to the originating controller instance")
            if not decision["allowed"]:
                if not decision["reachable"]:
                    self._log_event(
                        action_name="swarmlite.controller",
                        decision_code="controller-resume-unreachable",
                        message=f"Refused Resume All: {decision['reason']}",
                        allowed=False,
                        payload={"event": "resume_all", "stop_id": expected_stop_id, "stop_seq": expected_stop_seq},
                    )
                    raise RoundtableUnavailable("Local controller did not respond; keeping Stop All active")
                self._log_event(
                    action_name="swarmlite.controller",
                    decision_code="controller-resume-denied",
                    message=f"Controller kept Stop All active: {decision['reason']}",
                    allowed=False,
                    payload={
                        "event": "resume_all",
                        "stop_id": expected_stop_id,
                        "stop_seq": expected_stop_seq,
                        "reason": decision["reason"],
                    },
                )
                raise RoundtableLocked(f"Controller kept Stop All active: {decision['reason']}")
            controller_authorized = True
            expected_controller_url = consulted_url

        now = _iso(_now())
        tx_error: Exception | None = None
        stale_event: dict[str, Any] | None = None
        resumed_rooms = 0
        with self._tx() as connection:
            self._ensure_state_row(connection, now)
            current = self._read_swarmlite_state(connection)
            if controller_authorized:
                if (
                    current["stopped_all"]
                    and (
                        not current["controller_stop_held"]
                        or current["controller_stop_id"] != expected_stop_id
                        or current.get("controller_stop_url") != expected_stop_url
                        or current.get("controller_stop_instance_id") != expected_stop_instance
                        or int(current.get("stop_seq") or 0) != expected_stop_seq
                        or int(current.get("controller_enrollment_seq") or 0) != expected_enrollment_seq
                        or not current["controller_enabled"]
                        or current["controller_url"] != expected_controller_url
                    )
                ):
                    tx_error = RoundtableLocked("A newer Stop All or controller change occurred during Resume All; Stop All remains active.")
                    stale_event = {
                        "action_name": "swarmlite.controller",
                        "decision_code": "controller-resume-stale",
                        "message": "Ignored Resume All approval because Stop All or controller state changed during authorization",
                        "allowed": False,
                        "payload": {
                            "event": "resume_all",
                            "expected_stop_id": expected_stop_id,
                            "current_stop_id": current["controller_stop_id"],
                            "expected_stop_seq": expected_stop_seq,
                            "current_stop_seq": int(current.get("stop_seq") or 0),
                            "expected_enrollment_seq": expected_enrollment_seq,
                            "current_enrollment_seq": int(current.get("controller_enrollment_seq") or 0),
                        },
                    }
            elif current["stopped_all"] and current["controller_stop_held"]:
                tx_error = RoundtableLocked("A controller-held Stop All is active; retry Resume All.")
                stale_event = {
                    "action_name": "swarmlite.controller",
                    "decision_code": "controller-resume-stale",
                    "message": "Refused Resume All because a controller-held Stop All became active before clear",
                    "allowed": False,
                    "payload": {
                        "event": "resume_all",
                        "current_stop_id": current["controller_stop_id"],
                        "current_stop_seq": int(current.get("stop_seq") or 0),
                    },
                }

            if tx_error is None:
                connection.execute(
                    """
                    UPDATE swarmlite_state
                    SET stopped_all = 0,
                        stopped_reason = NULL,
                        stopped_at = NULL,
                        controller_stop_held = 0,
                        controller_stop_id = NULL,
                        controller_stop_url = NULL,
                        controller_stop_instance_id = NULL,
                        controller_stop_generation = NULL,
                        updated_at = ?
                    WHERE id = 1
                    """,
                    (now,),
                )
                rooms = connection.execute(
                    "SELECT id FROM roundtable_rooms WHERE paused_by_stop_all = 1"
                ).fetchall()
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

        if stale_event is not None:
            self._log_event(**stale_event)
        if tx_error is not None:
            raise tx_error

        self._log_event(
            action_name="swarmlite.resume_all",
            decision_code="stop-all-resumed",
            message=f"Stop All cleared; resumed {resumed_rooms} room(s)",
            allowed=True,
            payload={
                "resumed_rooms": resumed_rooms,
                "controller_authorized": controller_authorized,
                "cleared_stop_id": expected_stop_id,
            },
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
        expected_controller_url: str | None = None,
        expected_enrollment_seq: int | None = None,
        expected_seat_key_hash: str | None = None,
    ) -> dict[str, Any]:
        now = _iso(_now())
        cleaned_reason = (reason or "").strip()[:200] or "Revoked by controller"
        ignored_stale_controller = False
        seat_auth_error: Exception | None = None
        row = None
        cancelled = 0
        revoked_before_create = False
        already_revoked = False
        if seat_id is not None:
            seat_id = seat_id.strip()
            if seat_id and not SEAT_ID.match(seat_id):
                raise RoundtableError("seat_id must be 1-64 letters, digits, '_' or '-'")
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

            if expected_seat_key_hash is not None:
                seat_auth_error = self._verify_seat_key_in_tx(row, expected_seat_key_hash)
            if seat_auth_error is None and (expected_controller_url is not None or expected_enrollment_seq is not None):
                state = self._read_swarmlite_state(connection)
                if expected_controller_url is not None and (
                    not state["controller_enabled"] or state["controller_url"] != expected_controller_url
                ):
                    ignored_stale_controller = True
                elif expected_enrollment_seq is not None and (
                    int(state.get("controller_enrollment_seq") or 0) != expected_enrollment_seq
                ):
                    ignored_stale_controller = True
            if (
                seat_auth_error is None
                and not ignored_stale_controller
                and row is None
                and seat_id
                and expected_seat_key_hash is None
            ):
                # Authorized revoke of a seat ID that does not exist (yet): durably record it so
                # a pending creation with this ID is refused inside its own transaction.
                inserted = connection.execute(
                    "INSERT OR IGNORE INTO swarmlite_revoked_seat_ids (seat_id, reason, revoked_at) VALUES (?, ?, ?)",
                    (seat_id, cleaned_reason, now),
                ).rowcount
                revoked_before_create = True
                already_revoked = inserted == 0
            elif seat_auth_error is None and not ignored_stale_controller:
                if row is None:
                    raise RoundtableNotFound("Seat not found")

                already_revoked = row["revoked_at"] is not None
                connection.execute(
                    "INSERT OR IGNORE INTO swarmlite_revoked_seat_ids (seat_id, reason, revoked_at) VALUES (?, ?, ?)",
                    (row["id"], cleaned_reason, row["revoked_at"] or now),
                )
                if not already_revoked:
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
                if not already_revoked:
                    self._insert_message(
                        connection,
                        row["room_id"],
                        "system",
                        None,
                        "Roundtable",
                        f"@{row['slug']} was revoked ({cleaned_reason}). Cancelled {cancelled} open job(s).",
                        None,
                    )

        if seat_auth_error is not None:
            raise seat_auth_error

        if ignored_stale_controller:
            self._log_event(
                action_name="swarmlite.controller",
                decision_code="controller-command-ignored",
                message="Ignored revoke command from stale or disabled controller",
                allowed=False,
                payload={"command": "revoke", "seat_id": seat_id, "expected_controller_url": expected_controller_url},
            )
            return {
                "applied": False,
                "revoked": False,
                "reason": cleaned_reason,
                "cancelled_jobs": 0,
            }

        if revoked_before_create:
            if not already_revoked:
                self._log_event(
                    action_name="swarmlite.revoke",
                    decision_code="agent-revoked-before-create",
                    message=f"Revoked seat ID {seat_id} before creation ({cleaned_reason}); it can no longer be created",
                    allowed=False,
                    payload={"seat_id": seat_id, "reason": cleaned_reason},
                )
            return {
                "seat": None,
                "seat_id": seat_id,
                "applied": True,
                "revoked": True,
                "already_revoked": already_revoked,
                "seat_exists": False,
                "reason": cleaned_reason,
                "cancelled_jobs": 0,
            }

        if not already_revoked:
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
            "seat_id": row["id"],
            "applied": True,
            "revoked": True,
            "already_revoked": already_revoked,
            "seat_exists": True,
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

        if expires_at is not None and ttl_seconds is not None:
            raise RoundtableError("Provide either expires_at or ttl_seconds, not both")

        effective_ttl: int | None = None
        absolute_expires_at: str | None = None
        if ttl_seconds is not None:
            if ttl_seconds < 1:
                raise RoundtableError("ttl_seconds must be a positive integer")
            effective_ttl = int(ttl_seconds)
            preview_expires_at: str | None = _iso(now + timedelta(seconds=effective_ttl))
        elif expires_at is not None:
            absolute_expires_at = _resolve_expiry(now=now, expires_at=expires_at)
            preview_expires_at = absolute_expires_at
        elif state["default_ttl_seconds"] is not None:
            effective_ttl = int(state["default_ttl_seconds"])
            preview_expires_at = _iso(now + timedelta(seconds=effective_ttl))
        else:
            preview_expires_at = None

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

        # Allocate the immutable seat ID before authorization so the controller can bind its
        # decision to this exact seat and revoke it even before creation completes.
        seat_id = new_id()
        authorized_controller_url: str | None = None
        authorized_controller_id: str | None = None
        expected_enrollment_seq = int(state.get("controller_enrollment_seq") or 0)
        expected_stop_seq = int(state.get("stop_seq") or 0)
        if state["controller_enabled"]:
            consulted_url = state["controller_url"]
            if not consulted_url:
                self._log_event(
                    action_name="swarmlite.controller",
                    decision_code="controller-unreachable",
                    message=f"Refused spawning @{slug}: local controller URL is not configured",
                    allowed=False,
                    payload={"room_id": room_id, "slug": slug, "event": "seat_start"},
                )
                raise RoundtableUnavailable("Local controller is enabled without a valid loopback URL")
            try:
                hook = LocalControllerHook(consulted_url, state["controller_timeout_ms"])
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
                    "seat_id": seat_id,
                    "room_id": room_id,
                    "slug": slug,
                    "display_name": display_name,
                    "role": cleaned_role,
                    "requester": cleaned_requester,
                    "expires_at": preview_expires_at,
                    "ttl_seconds": effective_ttl,
                    "tool_limit_mode": mode,
                }
            )
            if not decision["allowed"]:
                if decision.get("stop_all") is True:
                    stop_res = self.stop_all(
                        reason=decision["reason"],
                        source="controller",
                        requester="controller",
                        stop_id=decision.get("stop_id"),
                        stop_generation=decision.get("stop_generation"),
                        controller_id=decision.get("controller_id"),
                        inline=True,
                        expected_controller_url=consulted_url,
                        expected_enrollment_seq=expected_enrollment_seq,
                    )
                    if stop_res.get("applied", True):
                        raise RoundtableLocked(f"Controller activated Stop All: {decision['reason']}")
                    raise RoundtableConflict("Controller settings changed during authorization; retry adding the agent")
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
            authorized_controller_url = consulted_url
            authorized_controller_id = decision.get("controller_id")

        secret = secrets.token_urlsafe(32)
        expired_tx: list[dict[str, Any]] = []
        tx_error: Exception | None = None
        refusal_event: dict[str, Any] | None = None
        enroll_event: dict[str, Any] | None = None
        final_expires_at: str | None = None
        try:
            with self._tx() as connection:
                # Re-check stop_all, controller configuration, expiry, and cap atomically.
                now_tx = _now()
                now_iso = _iso(now_tx)
                expired_tx = self._sweep_expired_seats(connection, now_tx)
                state_tx = self._read_swarmlite_state(connection)
                if state_tx["stopped_all"] or state_tx["controller_stop_held"]:
                    tx_error = RoundtableLocked("Stop All is active. Resume All before adding agents.")
                    refusal_event = {
                        "action_name": "swarmlite.spawn",
                        "decision_code": "spawn-refused",
                        "message": f"Refused spawning @{slug}: Stop All is active",
                        "allowed": False,
                        "payload": {"room_id": room_id, "slug": slug, "reason": "stop_all"},
                    }
                elif connection.execute(
                    "SELECT 1 FROM swarmlite_revoked_seat_ids WHERE seat_id = ?", (seat_id,)
                ).fetchone() is not None:
                    tx_error = RoundtableForbidden("Agent start was revoked by the controller before creation completed")
                    refusal_event = {
                        "action_name": "swarmlite.spawn",
                        "decision_code": "spawn-refused",
                        "message": f"Refused spawning @{slug}: seat ID was revoked before creation completed",
                        "allowed": False,
                        "payload": {"room_id": room_id, "slug": slug, "seat_id": seat_id, "reason": "revoked_before_create"},
                    }
                elif state_tx["controller_enabled"] and state_tx["controller_url"] != authorized_controller_url:
                    tx_error = RoundtableConflict("Controller settings changed during authorization; retry adding the agent")
                elif authorized_controller_url is not None and (
                    not state_tx["controller_enabled"]
                    or int(state_tx.get("controller_enrollment_seq") or 0) != expected_enrollment_seq
                    or int(state_tx.get("stop_seq") or 0) != expected_stop_seq
                ):
                    tx_error = RoundtableConflict(
                        "Controller enrollment or stop state changed during authorization; retry adding the agent"
                    )
                    refusal_event = {
                        "action_name": "swarmlite.controller",
                        "decision_code": "controller-enrollment-stale",
                        "message": f"Refused spawning @{slug}: authorization predated a committed enrollment or stop change",
                        "allowed": False,
                        "payload": {
                            "room_id": room_id,
                            "slug": slug,
                            "controller_url": authorized_controller_url,
                            "expected_enrollment_seq": expected_enrollment_seq,
                            "current_enrollment_seq": int(state_tx.get("controller_enrollment_seq") or 0),
                            "expected_stop_seq": expected_stop_seq,
                            "current_stop_seq": int(state_tx.get("stop_seq") or 0),
                        },
                    }
                elif (
                    state_tx["controller_enabled"]
                    and authorized_controller_url is not None
                    and state_tx.get("controller_enrolled_url") == authorized_controller_url
                    and state_tx.get("controller_enrolled_instance_id") is not None
                    and authorized_controller_id is None
                ):
                    tx_error = RoundtableConflict("Controller response omitted controller_id required to verify stop authority")
                    refusal_event = {
                        "action_name": "swarmlite.controller",
                        "decision_code": "controller-lineage-missing",
                        "message": f"Refused spawning @{slug}: controller approval omitted controller_id",
                        "allowed": False,
                        "payload": {"room_id": room_id, "slug": slug, "controller_url": authorized_controller_url},
                    }
                elif absolute_expires_at is not None and _parse(absolute_expires_at) <= now_tx:
                    tx_error = RoundtableError("expires_at elapsed before seat creation completed")
                    refusal_event = {
                        "action_name": "swarmlite.spawn",
                        "decision_code": "spawn-refused",
                        "message": f"Refused spawning @{slug}: expires_at elapsed before seat creation completed",
                        "allowed": False,
                        "payload": {"room_id": room_id, "slug": slug, "reason": "expiry_elapsed"},
                    }
                else:
                    # Relative TTL starts when the seat is created so returned seats are immediately usable.
                    if absolute_expires_at is not None:
                        final_expires_at = absolute_expires_at
                    elif effective_ttl is not None:
                        final_expires_at = _iso(now_tx + timedelta(seconds=effective_ttl))
                    else:
                        final_expires_at = None

                    if state_tx["max_agents"] is not None:
                        live = self._active_seat_count(connection, now_tx)
                        if live >= state_tx["max_agents"]:
                            cap_msg = (
                                f"Agent cap reached ({live}/{state_tx['max_agents']}). "
                                "Remove or expire an agent, or raise max_agents."
                            )
                            tx_error = RoundtableConflict(cap_msg)
                            refusal_event = {
                                "action_name": "swarmlite.spawn",
                                "decision_code": "spawn-refused",
                                "message": f"Refused spawning @{slug}: {cap_msg}",
                                "allowed": False,
                                "payload": {
                                    "room_id": room_id,
                                    "slug": slug,
                                    "reason": "agent_cap_reached",
                                    "active_agents": live,
                                    "max_agents": state_tx["max_agents"],
                                },
                            }

                if tx_error is None:
                    if (
                        state_tx["controller_enabled"]
                        and authorized_controller_url is not None
                        and authorized_controller_id is not None
                    ):
                        enroll_event = self._enroll_controller_in_tx(
                            connection, state_tx, authorized_controller_url, authorized_controller_id, now_iso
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
                            final_expires_at,
                            mode,
                            json.dumps(tools),
                        ),
                    )
                    self._touch_room(connection, room_id, now_iso)
        except sqlite3.IntegrityError as error:
            raise RoundtableError(f"@{slug} is already in this room") from error
        self._log_expired_seats(expired_tx)
        if enroll_event is not None:
            self._log_event(**enroll_event)
        if tx_error is not None:
            if refusal_event is not None:
                self._log_event(**refusal_event)
            raise tx_error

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
                "expires_at": final_expires_at,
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

        validated_mode: str | object = _UNCHANGED
        if tool_limit_mode is not _UNCHANGED:
            try:
                validated_mode = validate_tool_limit_mode(str(tool_limit_mode))
            except SwarmliteError as error:
                raise RoundtableError(str(error)) from error

        validated_expires_at: str | None | object = _UNCHANGED
        if ttl_seconds is not _UNCHANGED:
            validated_expires_at = None if ttl_seconds is None else _resolve_expiry(now=now, ttl_seconds=int(ttl_seconds))
        elif expires_at is not _UNCHANGED:
            validated_expires_at = None if expires_at is None else _resolve_expiry(now=now, expires_at=str(expires_at))

        tx_error: Exception | None = None
        with self._tx() as connection:
            expired_sweep = self._sweep_expired_seats(connection, now)
            state_after = self._read_swarmlite_state(connection)
            row = connection.execute(
                "SELECT * FROM roundtable_seats WHERE id = ? AND room_id = ?",
                (seat_id, room_id),
            ).fetchone()
            if row is None:
                tx_error = RoundtableNotFound("Seat not found")
            elif row["revoked_at"] is not None:
                tx_error = RoundtableConflict("Revoked agent seat cannot be modified; create a new seat")
            else:
                slug = row["slug"]
                display_name = row["display_name"]
                seat_role = row["role"] or "agent"
                was_expired = self._is_seat_expired(row, now)
                next_expires_at = row["expires_at"] if validated_expires_at is _UNCHANGED else validated_expires_at
                reset_expiry_log = validated_expires_at is not _UNCHANGED
                next_expired = bool(next_expires_at) and _parse(next_expires_at) <= now

                # Enforce Stop All and agent cap atomically whenever renewing an expired seat
                # increases the active agent count.
                if was_expired and not next_expired:
                    if state_after["stopped_all"]:
                        tx_error = RoundtableLocked("Stop All is active. Resume All before renewing agents.")
                    elif state_after["max_agents"] is not None:
                        live = self._active_seat_count(connection, now)
                        if live >= state_after["max_agents"]:
                            cap_refusal = {
                                "active_agents": live,
                                "max_agents": state_after["max_agents"],
                                "message": (
                                    f"Agent cap reached ({live}/{state_after['max_agents']}). "
                                    f"Cannot renew expired agent @{slug} without freeing capacity."
                                ),
                            }

                next_enabled = bool(row["enabled"])
                if tx_error is None and cap_refusal is None:
                    if enabled is not _UNCHANGED:
                        wanted_enabled = bool(enabled)
                        if wanted_enabled and next_expired:
                            tx_error = RoundtableConflict(
                                "Agent seat has expired; extend or clear expiry before switching it on"
                            )
                        else:
                            if next_enabled and not wanted_enabled:
                                switched_off = True
                            elif not next_enabled and wanted_enabled:
                                switched_on = True
                            next_enabled = wanted_enabled

                if tx_error is None and cap_refusal is None:
                    next_mode = row["tool_limit_mode"] or "off" if validated_mode is _UNCHANGED else str(validated_mode)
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
        if tx_error is not None:
            raise tx_error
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
        rotate_error: Exception | None = None
        with self._tx() as connection:
            expired = self._sweep_expired_seats(connection, now)
            row = connection.execute(
                "SELECT * FROM roundtable_seats WHERE id = ? AND room_id = ?",
                (seat_id, room_id),
            ).fetchone()
            if row is None:
                rotate_error = RoundtableNotFound("Seat not found")
            elif row["revoked_at"] is not None:
                rotate_error = RoundtableConflict("Revoked agent seat cannot rotate its key")
            elif self._is_seat_expired(row, now):
                rotate_error = RoundtableConflict("Agent seat has expired; extend expiry before rotating its key")
            else:
                connection.execute(
                    "UPDATE roundtable_seats SET key_hash = ? WHERE id = ? AND room_id = ?",
                    (_hash(secret), seat_id, room_id),
                )
        self._log_expired_seats(expired)
        if rotate_error is not None:
            raise rotate_error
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
        expected_hash = _hash(secret)
        if allow_inactive:
            with self._read() as connection:
                row = connection.execute(
                    """
                    SELECT s.*, r.name AS room_name FROM roundtable_seats s
                    JOIN roundtable_rooms r ON r.id = s.room_id WHERE s.id = ?
                    """,
                    (seat_id,),
                ).fetchone()
            if row is None or not hmac.compare_digest(row["key_hash"], expected_hash):
                return None
            seat = dict(row)
            seat.pop("key_hash")
            seat["_key_hash"] = expected_hash
            seat["enabled"] = bool(seat["enabled"])
            seat["expired"] = self._is_seat_expired(seat, now)
            seat["revoked"] = seat["revoked_at"] is not None
            seat["tool_limit_mode"] = seat["tool_limit_mode"] or "off"
            seat["allowed_tools"] = _parse_allowed_tools(seat["allowed_tools"])
            return seat

        expired_sweep: list[dict[str, Any]] = []
        auth_error: Exception | None = None
        seat_result: dict[str, Any] | None = None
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
            if row is not None and hmac.compare_digest(row["key_hash"], _hash(secret)):
                seat = dict(row)
                seat.pop("key_hash")
                seat["enabled"] = bool(seat["enabled"])
                seat["expired"] = self._is_seat_expired(seat, now)
                seat["revoked"] = seat["revoked_at"] is not None
                seat["tool_limit_mode"] = seat["tool_limit_mode"] or "off"
                seat["allowed_tools"] = _parse_allowed_tools(seat["allowed_tools"])

                if state["stopped_all"]:
                    auth_error = RoundtableLocked("Stop All is active. Agents are stopped until Resume All.")
                elif seat["revoked"]:
                    auth_error = RoundtableForbidden("Agent seat has been revoked")
                elif seat["expired"]:
                    auth_error = RoundtableForbidden("Agent seat has expired")
                elif not seat["enabled"]:
                    auth_error = RoundtableForbidden("Agent seat is switched off")
                else:
                    connection.execute(
                        "UPDATE roundtable_seats SET last_seen_at = ? WHERE id = ?",
                        (_iso(now), seat_id),
                    )
                    seat_result = seat
        # Always commit expiry updates and release the SQLite write lock before logging/notifying.
        self._log_expired_seats(expired_sweep)
        if auth_error is not None:
            raise auth_error
        return seat_result

    def _evaluate_seat_tool_in_tx(
        self,
        *,
        state: dict[str, Any],
        row: sqlite3.Row | None,
        now: datetime,
        tool_name: str,
        arguments_summary: str | None = None,
    ) -> tuple[dict[str, Any] | None, dict[str, Any] | None, Exception | None]:
        """Evaluate lifecycle guards and tool policy inside an active transaction."""
        if row is None:
            return None, None, RoundtableNotFound("Seat not found")

        slug = row["slug"]
        base_payload: dict[str, Any] = {
            "room_id": row["room_id"],
            "seat_id": row["id"],
            "slug": slug,
            "tool_name": tool_name,
        }
        if arguments_summary:
            base_payload["arguments_summary"] = str(arguments_summary)[:200]

        if state["stopped_all"]:
            return (
                None,
                {
                    "action_name": "swarmlite.tool_check",
                    "decision_code": "tool-blocked",
                    "message": f"Blocked tool '{tool_name}' for @{slug}: Stop All is active",
                    "allowed": False,
                    "payload": {**base_payload, "reason": "stop_all"},
                },
                RoundtableLocked("Stop All is active. Tool use is blocked until Resume All."),
            )

        if row["revoked_at"] is not None:
            return (
                None,
                {
                    "action_name": "swarmlite.tool_check",
                    "decision_code": "tool-blocked",
                    "message": f"Blocked tool '{tool_name}' for @{slug}: seat is revoked",
                    "allowed": False,
                    "payload": {**base_payload, "reason": "revoked"},
                },
                RoundtableForbidden("Agent seat has been revoked"),
            )

        if self._is_seat_expired(row, now):
            return (
                None,
                {
                    "action_name": "swarmlite.tool_check",
                    "decision_code": "tool-blocked",
                    "message": f"Blocked tool '{tool_name}' for @{slug}: seat has expired",
                    "allowed": False,
                    "payload": {**base_payload, "reason": "expired"},
                },
                RoundtableForbidden("Agent seat has expired"),
            )

        if not bool(row["enabled"]):
            return (
                None,
                {
                    "action_name": "swarmlite.tool_check",
                    "decision_code": "tool-blocked",
                    "message": f"Blocked tool '{tool_name}' for @{slug}: seat is switched off",
                    "allowed": False,
                    "payload": {**base_payload, "reason": "switched_off"},
                },
                RoundtableForbidden("Agent seat is switched off"),
            )

        mode = row["tool_limit_mode"] or "off"
        allowed_tools = _parse_allowed_tools(row["allowed_tools"])

        if mode == "off":
            return (
                {
                    "allowed": True,
                    "mode": "off",
                    "decision": "skipped",
                    "logged": False,
                    "tool_name": tool_name,
                },
                None,
                None,
            )

        is_permitted = "*" in allowed_tools or tool_name in allowed_tools
        if is_permitted:
            return (
                {
                    "allowed": True,
                    "mode": mode,
                    "decision": "allowed",
                    "logged": False,
                    "tool_name": tool_name,
                },
                None,
                None,
            )

        if mode == "observe":
            return (
                {
                    "allowed": True,
                    "mode": "observe",
                    "decision": "observed",
                    "logged": True,
                    "tool_name": tool_name,
                    "reason": f"Tool '{tool_name}' is outside allowed_tools for @{slug} (observe mode)",
                },
                {
                    "action_name": "swarmlite.tool_check",
                    "decision_code": "tool-observed",
                    "message": f"Observed disallowed tool '{tool_name}' for @{slug} (observe mode; allowed to run)",
                    "allowed": True,
                    "payload": {**base_payload, "mode": "observe", "allowed_tools": allowed_tools},
                },
                None,
            )

        return (
            None,
            {
                "action_name": "swarmlite.tool_check",
                "decision_code": "tool-blocked",
                "message": f"Blocked tool '{tool_name}' for @{slug} (enforce mode)",
                "allowed": False,
                "payload": {**base_payload, "mode": "enforce", "allowed_tools": allowed_tools},
            },
            RoundtableForbidden(f"Tool '{tool_name}' is blocked by per-agent tool limit for @{slug}"),
        )

    @staticmethod
    def _verify_seat_key_in_tx(row: sqlite3.Row | None, expected_key_hash: str | None) -> Exception | None:
        if expected_key_hash is None:
            return None
        if row is None or not hmac.compare_digest(row["key_hash"], expected_key_hash):
            return RoundtableUnauthorized("Invalid or rotated seat key")
        return None

    def check_seat_tool(
        self,
        seat: dict[str, Any],
        tool_name: str,
        arguments_summary: str | None = None,
        *,
        expected_key_hash: str | None = None,
    ) -> dict[str, Any]:
        """Evaluate per-agent tool limits (enforce / observe / off) and lifecycle guards."""
        tool_name = _text(tool_name, "tool_name", 120)
        key_hash = expected_key_hash if expected_key_hash is not None else seat.get("_key_hash")
        now = _now()
        result: dict[str, Any] | None = None
        audit_event: dict[str, Any] | None = None
        error: Exception | None = None
        with self._tx() as connection:
            expired_sweep = self._sweep_expired_seats(connection, now)
            state = self._read_swarmlite_state(connection)
            row = connection.execute(
                "SELECT * FROM roundtable_seats WHERE id = ?",
                (seat["id"],),
            ).fetchone()
            error = self._verify_seat_key_in_tx(row, key_hash)
            if error is None:
                result, audit_event, error = self._evaluate_seat_tool_in_tx(
                    state=state,
                    row=row,
                    now=now,
                    tool_name=tool_name,
                    arguments_summary=arguments_summary,
                )
        self._log_expired_seats(expired_sweep)
        if audit_event is not None:
            self._log_event(**audit_event)
        if error is not None:
            raise error
        assert result is not None
        return result

    def seat_list_messages(
        self,
        seat_id: str,
        after: int = 0,
        limit: int = 50,
        *,
        expected_key_hash: str | None = None,
    ) -> list[dict[str, Any]]:
        """Atomically verify seat credential + lifecycle + roundtable_read policy and read messages."""
        limit = max(1, min(limit, 200))
        now = _now()
        messages: list[dict[str, Any]] = []
        audit_event: dict[str, Any] | None = None
        error: Exception | None = None
        with self._tx() as connection:
            expired_sweep = self._sweep_expired_seats(connection, now)
            state = self._read_swarmlite_state(connection)
            row = connection.execute("SELECT * FROM roundtable_seats WHERE id = ?", (seat_id,)).fetchone()
            error = self._verify_seat_key_in_tx(row, expected_key_hash)
            if error is None:
                _, audit_event, error = self._evaluate_seat_tool_in_tx(
                    state=state,
                    row=row,
                    now=now,
                    tool_name="roundtable_read",
                )
            if error is None and row is not None:
                connection.execute(
                    "UPDATE roundtable_seats SET last_seen_at = ? WHERE id = ?",
                    (_iso(now), seat_id),
                )
                if after > 0:
                    msg_rows = connection.execute(
                        "SELECT * FROM roundtable_messages WHERE room_id = ? AND seq > ? ORDER BY seq ASC LIMIT ?",
                        (row["room_id"], after, limit),
                    ).fetchall()
                else:
                    msg_rows = connection.execute(
                        """
                        SELECT * FROM (
                            SELECT * FROM roundtable_messages WHERE room_id = ? ORDER BY seq DESC LIMIT ?
                        ) ORDER BY seq ASC
                        """,
                        (row["room_id"], limit),
                    ).fetchall()
                messages = [dict(item) for item in msg_rows]
        self._log_expired_seats(expired_sweep)
        if audit_event is not None:
            self._log_event(**audit_event)
        if error is not None:
            raise error
        return messages

    def seat_post_message(
        self,
        seat_id: str,
        content: str,
        reply_to_id: str | None,
        *,
        expected_key_hash: str | None = None,
    ) -> dict[str, Any]:
        """Atomically verify seat credential + lifecycle + roundtable_post policy and post a message."""
        content = _text(content, "content", MAX_MESSAGE_CHARS)
        now = _now()
        created: dict[str, Any] | None = None
        audit_event: dict[str, Any] | None = None
        error: Exception | None = None
        with self._tx() as connection:
            expired_sweep = self._sweep_expired_seats(connection, now)
            state = self._read_swarmlite_state(connection)
            row = connection.execute("SELECT * FROM roundtable_seats WHERE id = ?", (seat_id,)).fetchone()
            error = self._verify_seat_key_in_tx(row, expected_key_hash)
            if error is None:
                _, audit_event, error = self._evaluate_seat_tool_in_tx(
                    state=state,
                    row=row,
                    now=now,
                    tool_name="roundtable_post",
                )
            if error is None and row is not None:
                if reply_to_id:
                    reply_row = connection.execute(
                        "SELECT 1 FROM roundtable_messages WHERE id = ? AND room_id = ?",
                        (reply_to_id, row["room_id"]),
                    ).fetchone()
                    if reply_row is None:
                        error = RoundtableError("reply_to_id is not a message in this room")
                if error is None:
                    connection.execute(
                        "UPDATE roundtable_seats SET last_seen_at = ? WHERE id = ?",
                        (_iso(now), seat_id),
                    )
                    created = self._insert_message(
                        connection,
                        row["room_id"],
                        "agent",
                        row["id"],
                        row["display_name"],
                        content,
                        reply_to_id,
                    )
        self._log_expired_seats(expired_sweep)
        if audit_event is not None:
            self._log_event(**audit_event)
        if error is not None:
            raise error
        assert created is not None
        return created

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
        tx_error: Exception | None = None
        message: dict[str, Any] | None = None
        with self._tx() as connection:
            expired_sweep = self._sweep_expired_seats(connection, now)
            state = self._read_swarmlite_state(connection)
            room = connection.execute("SELECT * FROM roundtable_rooms WHERE id = ?", (room_id,)).fetchone()
            if room is None:
                tx_error = RoundtableNotFound("Room not found")
            else:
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
        if tx_error is not None:
            raise tx_error
        assert message is not None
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

    def claim_next(self, seat: dict[str, Any], *, expected_key_hash: str | None = None) -> dict[str, Any] | None:
        token = secrets.token_urlsafe(24)
        key_hash = expected_key_hash if expected_key_hash is not None else seat.get("_key_hash")
        now = _now()
        expired_sweep: list[dict[str, Any]] = []
        pre_error: Exception | None = None
        pending_job_id: str | None = None
        trigger_id: str | None = None
        seat_role = "agent"
        requester_name = "owner"
        requester_kind = "owner"
        state: dict[str, Any] = {}
        with self._tx() as connection:
            expired_sweep = self._sweep_expired_seats(connection, now)
            state = self._read_swarmlite_state(connection)
            seat_row = connection.execute(
                "SELECT * FROM roundtable_seats WHERE id = ?",
                (seat["id"],),
            ).fetchone()
            key_err = self._verify_seat_key_in_tx(seat_row, key_hash)
            if key_err is not None:
                pre_error = key_err
            elif state["stopped_all"]:
                pre_error = RoundtableLocked("Stop All is active. Agents are stopped until Resume All.")
            elif seat_row is None:
                pre_error = None
            elif seat_row["revoked_at"] is not None:
                pre_error = RoundtableForbidden("Agent seat has been revoked")
            elif self._is_seat_expired(seat_row, now):
                pre_error = RoundtableForbidden("Agent seat has expired")
            elif not bool(seat_row["enabled"]):
                pre_error = RoundtableForbidden("Agent seat is switched off")
            else:
                connection.execute(
                    "UPDATE roundtable_seats SET last_seen_at = ? WHERE id = ?",
                    (_iso(now), seat["id"]),
                )
                self._expire_leases(connection, seat["id"])
                room = connection.execute(
                    "SELECT * FROM roundtable_rooms WHERE id = ?", (seat["room_id"],)
                ).fetchone()
                if room is not None and not room["paused"]:
                    row = connection.execute(
                        """
                        SELECT * FROM roundtable_jobs WHERE seat_id = ? AND status = 'pending'
                        ORDER BY created_at ASC, rowid ASC LIMIT 1
                        """,
                        (seat["id"],),
                    ).fetchone()
                    if row is not None:
                        pending_job_id = row["id"]
                        trigger_id = row["trigger_message_id"]
                        trigger_row = connection.execute(
                            "SELECT sender_name, sender_kind FROM roundtable_messages WHERE id = ?",
                            (trigger_id,),
                        ).fetchone()
                        seat_role = seat_row["role"] or "agent"
                        requester_name = (trigger_row["sender_name"] if trigger_row else "owner") or "owner"
                        requester_kind = (trigger_row["sender_kind"] if trigger_row else "owner") or "owner"
        # Commit expiry sweep and release SQLite write lock before logging/notifying or raising.
        self._log_expired_seats(expired_sweep)
        if pre_error is not None:
            raise pre_error
        if pending_job_id is None or trigger_id is None:
            return None

        # Optional local-only controller check before starting an agent job.
        authorized_controller_url: str | None = None
        authorized_controller_id: str | None = None
        expected_enrollment_seq = int(state.get("controller_enrollment_seq") or 0)
        expected_stop_seq = int(state.get("stop_seq") or 0)
        if state["controller_enabled"]:
            consulted_url = state["controller_url"]
            if not consulted_url:
                cancelled = self._cancel_pending_job(
                    pending_job_id,
                    seat["room_id"],
                    trigger_id,
                    reason="controller unreachable",
                    notice=f"Local controller is not configured; @{seat['slug']} was not started.",
                    expected_controller_url=None,
                    require_controller_unconfigured=True,
                    expected_seat_id=seat["id"],
                    expected_seat_key_hash=key_hash,
                )
                if cancelled:
                    self._log_event(
                        action_name="swarmlite.controller",
                        decision_code="controller-unreachable",
                        message=f"Refused job start for @{seat['slug']}: controller URL not configured",
                        allowed=False,
                        payload={"room_id": seat["room_id"], "seat_id": seat["id"], "job_id": pending_job_id},
                    )
                return None
            try:
                hook = LocalControllerHook(consulted_url, state["controller_timeout_ms"])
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
                if decision.get("stop_all") is True:
                    stop_res = self.stop_all(
                        reason=decision["reason"],
                        source="controller",
                        requester="controller",
                        stop_id=decision.get("stop_id"),
                        stop_generation=decision.get("stop_generation"),
                        controller_id=decision.get("controller_id"),
                        inline=True,
                        expected_controller_url=consulted_url,
                        expected_enrollment_seq=expected_enrollment_seq,
                        expected_seat_id=seat["id"],
                        expected_seat_key_hash=key_hash,
                    )
                    if stop_res.get("applied", True):
                        raise RoundtableLocked(f"Controller activated Stop All: {decision['reason']}")
                    return None
                if decision.get("revoke") is True:
                    revoke_res = self.revoke_seat(
                        seat_id=seat["id"],
                        reason=decision["reason"],
                        expected_controller_url=consulted_url,
                        expected_enrollment_seq=expected_enrollment_seq,
                        expected_seat_key_hash=key_hash,
                    )
                    if revoke_res.get("applied", True):
                        raise RoundtableForbidden(f"Agent seat revoked by controller: {decision['reason']}")
                    return None
                code = "controller-denied" if decision["reachable"] else "controller-unreachable"
                cancelled = self._cancel_pending_job(
                    pending_job_id,
                    seat["room_id"],
                    trigger_id,
                    reason=code,
                    notice=f"Local controller refused starting @{seat['slug']} ({decision['reason']}).",
                    expected_controller_url=consulted_url,
                    expected_enrollment_seq=expected_enrollment_seq,
                    expected_seat_id=seat["id"],
                    expected_seat_key_hash=key_hash,
                )
                if not cancelled:
                    self._log_event(
                        action_name="swarmlite.controller",
                        decision_code="controller-command-ignored",
                        message=f"Ignored stale controller denial for @{seat['slug']} after controller change",
                        allowed=False,
                        payload={
                            "command": "deny_job",
                            "room_id": seat["room_id"],
                            "seat_id": seat["id"],
                            "job_id": pending_job_id,
                            "expected_controller_url": consulted_url,
                        },
                    )
                    return None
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
            authorized_controller_url = consulted_url
            authorized_controller_id = decision.get("controller_id")

        now = _now()
        now_iso = _iso(now)
        lease = _iso(now + timedelta(seconds=LEASE_SECONDS))
        expired_tx: list[dict[str, Any]] = []
        claim_error: Exception | None = None
        enroll_event: dict[str, Any] | None = None
        lineage_missing_event: dict[str, Any] | None = None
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
            key_err_tx = self._verify_seat_key_in_tx(seat_tx, key_hash)
            if key_err_tx is not None:
                claim_error = key_err_tx
            elif state_tx["stopped_all"] or state_tx["controller_stop_held"]:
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
            elif authorized_controller_url is not None and (
                not state_tx["controller_enabled"]
                or int(state_tx.get("controller_enrollment_seq") or 0) != expected_enrollment_seq
                or int(state_tx.get("stop_seq") or 0) != expected_stop_seq
            ):
                # Enrollment or Stop All state changed while authorization was pending; leave job pending.
                claim_error = None
                lineage_missing_event = {
                    "action_name": "swarmlite.controller",
                    "decision_code": "controller-enrollment-stale",
                    "message": f"Ignored stale job-start approval for @{seat['slug']} after enrollment or stop change",
                    "allowed": False,
                    "payload": {
                        "room_id": seat["room_id"],
                        "seat_id": seat["id"],
                        "job_id": pending_job_id,
                        "controller_url": authorized_controller_url,
                        "expected_enrollment_seq": expected_enrollment_seq,
                        "current_enrollment_seq": int(state_tx.get("controller_enrollment_seq") or 0),
                        "expected_stop_seq": expected_stop_seq,
                        "current_stop_seq": int(state_tx.get("stop_seq") or 0),
                    },
                }
            elif (
                state_tx["controller_enabled"]
                and authorized_controller_url is not None
                and state_tx.get("controller_enrolled_url") == authorized_controller_url
                and state_tx.get("controller_enrolled_instance_id") is not None
                and authorized_controller_id is None
            ):
                claim_error = None
                lineage_missing_event = {
                    "action_name": "swarmlite.controller",
                    "decision_code": "controller-lineage-missing",
                    "message": f"Refused job start for @{seat['slug']}: controller approval omitted controller_id",
                    "allowed": False,
                    "payload": {
                        "room_id": seat["room_id"],
                        "seat_id": seat["id"],
                        "job_id": pending_job_id,
                        "controller_url": authorized_controller_url,
                    },
                }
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
                    if (
                        state_tx["controller_enabled"]
                        and authorized_controller_url is not None
                        and authorized_controller_id is not None
                    ):
                        enroll_event = self._enroll_controller_in_tx(
                            connection, state_tx, authorized_controller_url, authorized_controller_id, now_iso
                        )
                    connection.execute(
                        """
                        UPDATE roundtable_jobs SET status = 'claimed', attempts = attempts + 1, claim_hash = ?,
                            lease_expires_at = ?, note = NULL, updated_at = ?
                        WHERE id = ?
                        """,
                        (_hash(token), lease, now_iso, row["id"]),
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
        if enroll_event is not None:
            self._log_event(**enroll_event)
        if lineage_missing_event is not None:
            self._log_event(**lineage_missing_event)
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
        expected_controller_url: str | None = None,
        expected_enrollment_seq: int | None = None,
        require_controller_unconfigured: bool = False,
        expected_seat_id: str | None = None,
        expected_seat_key_hash: str | None = None,
    ) -> bool:
        now_iso = _iso(_now())
        seat_auth_error: Exception | None = None
        cancelled = False
        with self._tx() as connection:
            if expected_seat_id is not None and expected_seat_key_hash is not None:
                seat_row = connection.execute(
                    "SELECT key_hash FROM roundtable_seats WHERE id = ?",
                    (expected_seat_id,),
                ).fetchone()
                seat_auth_error = self._verify_seat_key_in_tx(seat_row, expected_seat_key_hash)
            if seat_auth_error is None:
                if expected_controller_url is not None or expected_enrollment_seq is not None or require_controller_unconfigured:
                    state = self._read_swarmlite_state(connection)
                    if not state["controller_enabled"]:
                        return False
                    if require_controller_unconfigured and state["controller_url"] is not None:
                        return False
                    if expected_controller_url is not None and state["controller_url"] != expected_controller_url:
                        return False
                    if expected_enrollment_seq is not None and (
                        int(state.get("controller_enrollment_seq") or 0) != expected_enrollment_seq
                    ):
                        return False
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
                cancelled = bool(updated)
        if seat_auth_error is not None:
            raise seat_auth_error
        return cancelled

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

    def _check_seat_active_in_tx(
        self,
        connection: sqlite3.Connection,
        seat_id: str,
        now: datetime,
        *,
        expected_key_hash: str | None = None,
    ) -> Exception | None:
        row = connection.execute("SELECT * FROM roundtable_seats WHERE id = ?", (seat_id,)).fetchone()
        key_err = self._verify_seat_key_in_tx(row, expected_key_hash)
        if key_err is not None:
            return key_err
        state = self._read_swarmlite_state(connection)
        if state["stopped_all"]:
            return RoundtableLocked("Stop All is active. Agents are stopped until Resume All.")
        if row is None:
            return RoundtableNotFound("Seat not found")
        if row["revoked_at"] is not None:
            return RoundtableForbidden("Agent seat has been revoked")
        if self._is_seat_expired(row, now):
            return RoundtableForbidden("Agent seat has expired")
        if not bool(row["enabled"]):
            return RoundtableForbidden("Agent seat is switched off")
        return None

    def heartbeat(
        self,
        seat: dict[str, Any],
        job_id: str,
        token: str,
        note: str | None,
        *,
        expected_key_hash: str | None = None,
    ) -> dict[str, Any]:
        now = _now()
        lease = _iso(now + timedelta(seconds=LEASE_SECONDS))
        key_hash = expected_key_hash if expected_key_hash is not None else seat.get("_key_hash")
        op_error: Exception | None = None
        with self._tx() as connection:
            expired_sweep = self._sweep_expired_seats(connection, now)
            op_error = self._check_seat_active_in_tx(connection, seat["id"], now, expected_key_hash=key_hash)
            if op_error is None:
                try:
                    self._claimed_job(connection, seat, job_id, token)
                except (RoundtableNotFound, JobConflict) as error:
                    op_error = error
                else:
                    connection.execute(
                        "UPDATE roundtable_jobs SET lease_expires_at = ?, note = ?, updated_at = ? WHERE id = ?",
                        (lease, (note or "working")[:120], _iso(now), job_id),
                    )
        self._log_expired_seats(expired_sweep)
        if op_error is not None:
            raise op_error
        return {"id": job_id, "status": "claimed", "lease_expires_at": lease}

    def complete(
        self,
        seat: dict[str, Any],
        job_id: str,
        token: str,
        content: str,
        *,
        expected_key_hash: str | None = None,
    ) -> dict[str, Any]:
        """Post exactly one reply and mark the job done, in one transaction.
        Repeating the call with the same claim returns the same reply."""
        content = _text(content, "content", MAX_MESSAGE_CHARS)
        now = _now()
        key_hash = expected_key_hash if expected_key_hash is not None else seat.get("_key_hash")
        op_error: Exception | None = None
        result: dict[str, Any] | None = None
        with self._tx() as connection:
            expired_sweep = self._sweep_expired_seats(connection, now)
            op_error = self._check_seat_active_in_tx(connection, seat["id"], now, expected_key_hash=key_hash)
            if op_error is None:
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
                    result = {"job": {"id": job_id, "status": "done"}, "message": dict(reply)}
                else:
                    try:
                        row = self._claimed_job(connection, seat, job_id, token)
                    except (RoundtableNotFound, JobConflict) as error:
                        op_error = error
                    else:
                        message = self._insert_message(
                            connection, row["room_id"], "agent", seat["id"], seat["display_name"], content, row["trigger_message_id"]
                        )
                        connection.execute(
                            "UPDATE roundtable_jobs SET status = 'done', reply_message_id = ?, note = NULL, updated_at = ? WHERE id = ?",
                            (message["id"], _iso(_now()), job_id),
                        )
                        result = {"job": {"id": job_id, "status": "done"}, "message": message}
        self._log_expired_seats(expired_sweep)
        if op_error is not None:
            raise op_error
        assert result is not None
        return result

    def fail(
        self,
        seat: dict[str, Any],
        job_id: str,
        token: str,
        error: str,
        retry: bool,
        *,
        expected_key_hash: str | None = None,
    ) -> dict[str, Any]:
        now = _now()
        key_hash = expected_key_hash if expected_key_hash is not None else seat.get("_key_hash")
        op_error: Exception | None = None
        new_status = "failed"
        with self._tx() as connection:
            expired_sweep = self._sweep_expired_seats(connection, now)
            op_error = self._check_seat_active_in_tx(connection, seat["id"], now, expected_key_hash=key_hash)
            if op_error is None:
                try:
                    row = self._claimed_job(connection, seat, job_id, token)
                except (RoundtableNotFound, JobConflict) as err:
                    op_error = err
                else:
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
        self._log_expired_seats(expired_sweep)
        if op_error is not None:
            raise op_error
        return {"id": job_id, "status": new_status}
