# Swarmlite Controls for Public Sparkbot

Swarmlite adds optional, local-first agent limits and operational controls to Sparkbot Roundtable. All settings default to off or unlimited so existing behavior remains unchanged when nothing is configured.

Licensed under the repository [MIT License](../LICENSE).

## Controls and Defaults

| Control | Default | Persistence | How to configure |
| --- | --- | --- | --- |
| Agent cap (`max_agents`) | Unlimited (`null`) | SQLite (`swarmlite_state`) | `SPARKBOT_SWARMLITE_MAX_AGENTS` or `PATCH /roundtable/swarmlite/settings` (enforced atomically on spawn and expiry renewal) |
| Seat expiry (`expires_at` / `ttl_seconds`) | None | SQLite (`roundtable_seats`) | Per-seat on `POST /seats` / `PATCH /seats/{id}`, or `SPARKBOT_SWARMLITE_DEFAULT_TTL_SECONDS` |
| Per-agent off switch (`enabled`) | `true` (on) | SQLite (`roundtable_seats`) | `PATCH /roundtable/rooms/{room_id}/seats/{seat_id}` (`{"enabled": false}`) |
| Stop All / Resume All | Inactive (`false`) | SQLite (`swarmlite_state`) | `POST /roundtable/stop-all` (or controller `POST /roundtable/swarmlite/stop-all`) and `POST /roundtable/resume-all` |
| Per-agent tool limits (`tool_limit_mode`, `allowed_tools`) | `off` (`[]`) | SQLite (`roundtable_seats`) | Enforced at backend seat operations (`GET/POST /roundtable/seat/messages`, `POST /roundtable/seat/tools/check`): `enforce` (blocks + logs), `observe` (logs only), `off` (skips limit) |
| Activity log | Enabled (persisted) | `SPARKBOT_DATA_DIR/command_center_audit.jsonl` | Reuses `CommandCenterSafetyEngine` hash-chained JSONL audit log via a single coordinated writer (`GET /roundtable/activity`) |
| Local controller hook | Off (`false`) | SQLite (`swarmlite_state`) | Loopback-only (`127.0.0.1`, `localhost`, `::1`), no redirects, DNS-resolved IP verified loopback |

## API Endpoints

Owner routes require a loopback `Host` header and `X-Sparkbot-Local: 1`:

| Method | Path | Purpose |
| --- | --- | --- |
| `GET` | `/roundtable/swarmlite/status` | Current swarmlite settings, active agent count, and Stop All state |
| `PATCH` | `/roundtable/swarmlite/settings` | Update `max_agents`, `default_ttl_seconds`, `controller_enabled`, `controller_url`, `controller_timeout_ms` |
| `POST` | `/roundtable/stop-all` | Stop all agents and active meetings, cancel open jobs, log, and notify controller if enabled |
| `POST` | `/roundtable/swarmlite/stop-all` | Controller-initiated Stop All (attributes `source="controller"`, stops all rooms/agents) |
| `POST` | `/roundtable/resume-all` | Clear Stop All and resume meetings paused by Stop All; dormant runners automatically resume |
| `GET` | `/roundtable/activity` | List persisted swarmlite events from the `CommandCenterSafetyEngine` audit log |
| `PATCH` | `/roundtable/rooms/{room_id}/seats/{seat_id}` | Toggle `enabled`, update `expires_at` / `ttl_seconds`, or configure `tool_limit_mode` and `allowed_tools` |
| `POST` | `/roundtable/swarmlite/revoke` | Immediately revoke a seat, invalidate its key, and cancel open jobs |

Seat routes (Bearer seat key):

| Method | Path | Purpose |
| --- | --- | --- |
| `GET` | `/roundtable/seat/messages` | Read room messages (enforces `roundtable_read` per-agent tool limit) |
| `POST` | `/roundtable/seat/messages` | Post room message (enforces `roundtable_post` per-agent tool limit) |
| `POST` | `/roundtable/seat/tools/check` | Evaluate per-agent tool limits (`enforce`, `observe`, `off`) and seat lifecycle guards for any tool |

## Local Controller Hook Contract

The optional controller hook is off by default, never follows HTTP redirects, never uses system proxies, and verifies that the target hostname and every resolved IP address remain strictly on loopback (`127.0.0.1`, `localhost`, `::1`). Invalid or unreachable destinations fail closed.

- **Start check (Sparkbot -> Controller):** `POST <controller_url>/authorize` with JSON including `event` (`seat_start` or `job_start`), `seat_id`, `room_id`, `slug`, `display_name`, `role`, and `requester`.
  - On `seat_start`, `seat_id` is the immutable ID allocated for the seat *before* authorization; if the start is allowed and creation completes, the new seat has exactly this ID. Controllers can bind their decision to it.
  - Return HTTP `200` with `{"allow": true}` to permit the start.
  - Denial (`{"allow": false, "reason": "..."}` or non-200), redirect (`3xx`), or no response/timeout refuses the start without affecting normal local chat.
  - Returning `{"allow": false, "revoke": true, "reason": "..."}` on `job_start` immediately revokes that seat; returning `{"allow": false, "stop_all": true, "reason": "..."}` activates global Stop All.
- **Stop notifications (Sparkbot -> Controller):** `POST <controller_url>/stop`:
  - Global Stop All sends `{"event": "stop_all", "scope": "all", ...}`.
  - Per-agent stops (switch-off, removal, or expiry) send `{"event": "agent_stop", "scope": "agent", "reason": "switched_off" | "removed" | "expired", "room_id": ..., "seat_id": ..., "slug": ..., "role": ..., "cancelled_jobs": ...}`.
- **Controller-initiated controls (Controller -> Sparkbot):**
  - Revoke a seat: `POST /roundtable/swarmlite/revoke`
    - With `{"seat_id": "..."}` for a seat that exists, the seat is revoked (`"seat_exists": true`).
    - With a `seat_id` that does not exist yet (for example, a `seat_start` still in progress), Sparkbot durably records the ID and returns `200` with `"revoked": true, "seat_exists": false`. A seat with that ID can then never be created: the record is checked in the same database transaction as seat creation. Repeating the revoke is safe.
  - Activate Stop All: `POST /roundtable/swarmlite/stop-all` (or `POST /roundtable/stop-all` with `{"source": "controller", "reason": "..."}`)
