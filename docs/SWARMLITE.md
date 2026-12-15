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
| `GET` | `/roundtable/swarmlite/status` | Current swarmlite settings, active agent count, Stop All state, and controller-held stop metadata (`controller_stop_held`, `controller_stop_id`, `controller_stop_url`, `stop_seq`) |
| `PATCH` | `/roundtable/swarmlite/settings` | Update `max_agents`, `default_ttl_seconds`, `controller_enabled`, `controller_url`, `controller_timeout_ms` |
| `POST` | `/roundtable/stop-all` | Owner-initiated Stop All: stop all agents and active meetings, cancel open jobs, log, and notify controller if enabled (reversible via Resume All; does not downgrade an already-held controller stop) |
| `POST` | `/roundtable/swarmlite/stop-all` | Controller-initiated Stop All: persists a controller-held stop bound to the originating controller and `stop_id`, and optionally commits exact-ID revocations (`revoke_seat_ids`) in the same transaction |
| `POST` | `/roundtable/resume-all` | Clear Stop All and resume meetings paused by Stop All; for a controller-held stop, requires authorization from the originating local controller before clearing |
| `GET` | `/roundtable/activity` | List persisted swarmlite events from the `CommandCenterSafetyEngine` audit log |
| `PATCH` | `/roundtable/rooms/{room_id}/seats/{seat_id}` | Toggle `enabled`, update `expires_at` / `ttl_seconds`, or configure `tool_limit_mode` and `allowed_tools` |
| `POST` | `/roundtable/swarmlite/revoke` | Immediately revoke a seat, invalidate its key, and cancel open jobs (or durably record a pre-create tombstone for a `seat_id` not yet created) |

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
  - Returning `{"allow": false, "revoke": true, "reason": "..."}` on `job_start` immediately revokes that seat.
  - Returning `{"allow": false, "stop_all": true, "reason": "..."}` activates global Stop All. Include an optional `stop_id` string to correlate a controller-held stop; an uncorrelated inline decision (omitting `stop_id`) activates Stop All without replacing an already-active controller hold or inventing an uncorrelated hold ID.
- **Resume check for controller-held stops (Sparkbot -> Controller):** `POST <controller_url>/authorize` with `{"event": "resume_all", "stop_id": "...", "stop_seq": N, "stopped_at": "...", "reason": "..."}`.
  - Triggered by `POST /roundtable/resume-all` only when a controller-held stop is active (`controller_stop_held: true`). Ordinary owner Stop All (`POST /roundtable/stop-all`) remains reversible without consulting the controller.
  - Bound to the originating controller URL persisted with the hold (`controller_stop_url`). Changing or disabling `controller_url` while a hold is active does not allow a different controller to release the hold (`423 Locked`).
  - Denial returns `423 Locked`; an unreachable controller returns `503 Service Unavailable`. On approval (`{"allow": true}`), Sparkbot rechecks `controller_stop_held`, `controller_stop_id`, `controller_stop_url`, `stop_seq`, and `controller_url` inside the clearing transaction so a delayed approval can never clear a newer Stop All.
- **Stop notifications (Sparkbot -> Controller):** `POST <controller_url>/stop`:
  - Global Stop All sends `{"event": "stop_all", "scope": "all", ...}`.
  - Per-agent stops (switch-off, removal, or expiry) send `{"event": "agent_stop", "scope": "agent", "reason": "switched_off" | "removed" | "expired", "room_id": ..., "seat_id": ..., "slug": ..., "role": ..., "cancelled_jobs": ...}`.
- **Controller-initiated controls (Controller -> Sparkbot):**
  - Revoke a seat: `POST /roundtable/swarmlite/revoke`
    - With `{"seat_id": "..."}` for a seat that exists, the seat is revoked (`"seat_exists": true`).
    - With a `seat_id` that does not exist yet (for example, a `seat_start` still in progress), Sparkbot durably records the ID and returns `200` with `"revoked": true, "seat_exists": false`. A seat with that ID can then never be created: the record is checked in the same database transaction as seat creation. Repeating the revoke is safe.
  - Activate controller-held Stop All: `POST /roundtable/swarmlite/stop-all` with optional `{"reason": "...", "requester": "...", "stop_id": "...", "stop_generation": N, "controller_id": "...", "revoke_seat_ids": ["..."]}`:
    - Persists `stopped_all: true`, `controller_stop_held: true`, `controller_stop_id`, `controller_stop_url`, `controller_stop_instance_id`, `controller_stop_generation`, and increments `stop_seq`.
    - When `controller_id` is supplied, Sparkbot tracks the enrolled controller instance (`controller_enrolled_url`, `controller_enrolled_instance_id`, and monotonic `controller_enrollment_seq`) and scopes `stop_generation` replay history per `(controller_url, controller_id)` instance. An unresolved hold is strictly bound to its originating `controller_stop_instance_id` and cannot be displaced by a different or fresh controller instance even with a higher `stop_generation` (`"applied": false, "stale": true, "lineage_conflict": true`). Once a prior hold is properly resolved, a replacement controller establishes its stop authority atomically by returning `controller_id` on its `allow: true` authorization response (`seat_start` / `job_start`), starting from its own per-instance generation history while preserving replay protection for previously seen instances. `controller_enrollment_seq` advances on every committed enrollment change and every effective change to `controller_enabled` or `controller_url` (without clearing an unresolved hold). Seat creation, job claims, inline controller actions, and controller-held `Resume All` all capture `controller_enrollment_seq` and `stop_seq` before contacting the controller and verify them in the commit transaction so delayed responses from before a handoff or disable/re-enable cycle cannot admit work, mutate state, roll back enrollment, or clear a hold. `event: "resume_all"` includes `controller_id` so the controller can verify lineage continuity.
    - When `stop_generation` (a positive monotonic integer scoped to the enrolled controller instance) is provided, Sparkbot rejects stale requests from an older generation, already-cleared generation, or a conflicting `stop_id` at the same generation (`"applied": false, "stale": true`) in the same transaction without replacing an active hold, and handles repeated delivery of the currently applied stop idempotently (`"applied": true, "already_applied": true`).
    - When `revoke_seat_ids` is supplied, Sparkbot commits exact-ID revocations for both existing seats and in-flight seat IDs (via durable pre-create tombstones) in the **same SQLite transaction** as the stop, returning the acknowledged `stop_id`, `stop_generation`, `stop_seq`, and `revoked_seat_ids`.
- **Compatibility with existing controllers:**
  - `stop_id` and `revoke_seat_ids` on `/roundtable/swarmlite/stop-all` are optional; existing controllers omitting them continue to work (Sparkbot generates a `stop_id` and returns `revoked_seat_ids: []`).
  - Existing controllers that return `{"allow": true}` from `/authorize` on `event: "resume_all"` can release holds they placed, while older Sparkbot servers that do not return `revoked_seat_ids` allow controllers to detect the absence of atomic acknowledgment and fall back to per-seat `/roundtable/swarmlite/revoke` retries.
