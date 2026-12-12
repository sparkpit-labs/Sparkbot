# Swarmlite Controls for Public Sparkbot

Swarmlite adds optional, local-first agent limits and operational controls to Sparkbot Roundtable. All settings default to off or unlimited so existing behavior remains unchanged when nothing is configured.

Licensed under the repository [MIT License](../LICENSE).

## Controls and Defaults

| Control | Default | Persistence | How to configure |
| --- | --- | --- | --- |
| Agent cap (`max_agents`) | Unlimited (`null`) | SQLite (`swarmlite_state`) | `SPARKBOT_SWARMLITE_MAX_AGENTS` or `PATCH /roundtable/swarmlite/settings` |
| Seat expiry (`expires_at` / `ttl_seconds`) | None | SQLite (`roundtable_seats`) | Per-seat on `POST /seats` / `PATCH /seats/{id}`, or `SPARKBOT_SWARMLITE_DEFAULT_TTL_SECONDS` |
| Per-agent off switch (`enabled`) | `true` (on) | SQLite (`roundtable_seats`) | `PATCH /roundtable/rooms/{room_id}/seats/{seat_id}` (`{"enabled": false}`) |
| Stop All / Resume All | Inactive (`false`) | SQLite (`swarmlite_state`) | `POST /roundtable/stop-all` and `POST /roundtable/resume-all` |
| Per-agent tool limits (`tool_limit_mode`, `allowed_tools`) | `off` (`[]`) | SQLite (`roundtable_seats`) | `enforce` (blocks + logs), `observe` (logs only), `off` (skips limit) |
| Activity log | Enabled (persisted) | `SPARKBOT_DATA_DIR/command_center_audit.jsonl` | Reuses `CommandCenterSafetyEngine` hash-chained JSONL audit log (`GET /roundtable/activity`) |
| Local controller hook | Off (`false`) | SQLite (`swarmlite_state`) | Loopback-only (`127.0.0.1`, `localhost`, `::1`); `SPARKBOT_SWARMLITE_CONTROLLER_ENABLED` + `SPARKBOT_SWARMLITE_CONTROLLER_URL` or `PATCH /roundtable/swarmlite/settings` |

## API Endpoints

Owner routes require a loopback `Host` header and `X-Sparkbot-Local: 1`:

| Method | Path | Purpose |
| --- | --- | --- |
| `GET` | `/roundtable/swarmlite/status` | Current swarmlite settings, active agent count, and Stop All state |
| `PATCH` | `/roundtable/swarmlite/settings` | Update `max_agents`, `default_ttl_seconds`, `controller_enabled`, `controller_url`, `controller_timeout_ms` |
| `POST` | `/roundtable/stop-all` | Stop all agents and active meetings, cancel open jobs, log, and notify controller if enabled |
| `POST` | `/roundtable/resume-all` | Clear Stop All and resume meetings paused by Stop All |
| `GET` | `/roundtable/activity` | List persisted swarmlite events from the `CommandCenterSafetyEngine` audit log |
| `PATCH` | `/roundtable/rooms/{room_id}/seats/{seat_id}` | Toggle `enabled`, update `expires_at` / `ttl_seconds`, or configure `tool_limit_mode` and `allowed_tools` |
| `POST` | `/roundtable/swarmlite/revoke` | Immediately revoke a seat, invalidate its key, and cancel open jobs |

Seat route (Bearer seat key):

| Method | Path | Purpose |
| --- | --- | --- |
| `POST` | `/roundtable/seat/tools/check` | Evaluate per-agent tool limits (`enforce`, `observe`, `off`) and seat lifecycle guards |

## Local Controller Hook Contract

The optional controller hook is off by default and strictly rejects non-loopback URLs or URLs containing credentials.

- **Start check:** `POST <controller_url>/authorize` with JSON describing `seat_start` or `job_start`.
  - Return HTTP `200` with `{"allow": true}` to permit the start.
  - Denial (`{"allow": false, "reason": "..."}` or non-200) or no response/timeout refuses the start without affecting normal local chat.
  - Returning `{"allow": false, "revoke": true, "reason": "..."}` on a job start immediately revokes that seat.
- **Stop notification:** `POST <controller_url>/stop` when Stop All is activated.
- **Revocation:** The controller may call `POST /roundtable/swarmlite/revoke` on the local Sparkbot backend to revoke any seat immediately.
