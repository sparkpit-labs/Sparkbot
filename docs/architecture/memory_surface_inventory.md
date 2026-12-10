# Memory surface inventory (shared memory stabilization, PR 1)

Status: read-only inventory. No runtime behavior changes.
Base: `sparkpit-labs/Sparkbot` `main` at `1d23b5cfa54a3b145b8e27e2d2301ac65454e8df` (Nov 18, 2026).
Source inventory: revision 5 at `73bd294`, reviewed against `9f34958` in the source checkout.

File paths and line numbers below refer to the public `main` commit on the Base line. The retained implementation
plan describes dependencies and acceptance criteria for a future runtime change.

## 1. Summary

Public `main` has no Guardian Memory runtime, chat message stream, or autonomous Roundtable. Its FastAPI application
mounts health, capabilities, and Command Center only (`backend/app/main.py:3–11`). The source inventory's shared
prompt reads, three broken stream writes, and automatic meeting rollups therefore have no corresponding call sites
on this base. PR 1b requires the reviewed chat and memory runtime before its hotfix can be applied and tested here.

The closest code on this base is a local SQLite store and local chat, note, and Ollama router definitions. Those
routers are unmounted. The Ollama handler only includes notes the request explicitly selects.

## 2. Current memory flow and storage

```text
Public app -> health, capabilities, Command Center
Workstation UI -> chat, Round Table, provider and Guardian previews

Local code present in the tree
  Local chat router -> SQLite chat sessions and messages
  Local notes router -> SQLite memory notes
  Local Ollama handler -> selected note IDs -> bounded prompt context
                       -> optional assistant reply in the chat session
```

The Workstation renders the previews in `frontend/src/components/WorkstationShell.tsx:54–59`. The local store
uses `sparkbot_public.sqlite3` and resolves its directory from `SPARKBOT_DATA_DIR` or the user's home data directory
(`backend/app/services/local_workstation_store.py:11`, `:34–55`). Chat sessions, messages, and memory notes have
separate tables in that database (`:62–85`). Guardian ledger files, prompt snapshots, and shared-work sessions
from the source inventory are absent.

## 3. File and surface reconciliation

The source references were checked against the public `main` tree. The runtime paths below are absent or have a
different public counterpart. The public references identify the closest code without implying that it implements
the source behavior.

| Source surface or finding | Public `main` counterpart and disposition |
|---|---|
| Room stream, plain message routes, chat WebSocket, and their DM and room pages | The room/message stream and WebSocket handlers are absent. `backend/app/api/local_workstation.py:86–131` defines local session storage. The chat status definition is a preview at `backend/app/api/chat_status.py:59`. |
| Roundtable agent turns, seats, heartbeat, manual notes, artifact writeback, and End Meeting | The meeting runtime and its pages are absent. The status definition reports a preview with meeting engine, orchestration, and turn persistence unimplemented (`backend/app/api/round_table_status.py:64–75`). There are no automatic rollups, launch placeholders, or meeting artifacts to trace on this base. |
| Workstation meeting launch and project kickoff | Workstation renders previews (`frontend/src/components/WorkstationShell.tsx:54–59`). The source launch helpers and meeting message/artifact requests have no equivalent here. |
| Guardian Memory, ledger and indexes, fact lifecycle, snapshots, maintenance, and SQL user facts | No corresponding modules or models. The Guardian status definition is a preview (`backend/app/api/guardian_status.py:73–85`). Local note CRUD lives at `backend/app/api/local_workstation.py:134–168` and `backend/app/services/local_workstation_store.py:189–222`. It is a different feature from Guardian facts, recall, and rollups. |
| Tool events, approvals, scheduled tasks, bridge ingestion, and voice prompt facts | The source writers and readers are absent. Command Center has its own mounted audit surface (`backend/app/main.py:5–11`, `backend/app/api/command_center.py:82`). This is separate from Guardian Memory. |
| Persisted model/provider configuration | The source model-selection and Controls handlers are absent. The provider status definition declares credential storage, provider calls, and routing unimplemented (`backend/app/api/provider_config.py:63–73`). Local model selection is read from environment settings in `backend/app/services/local_model_adapter.py:29`, `:48`, and `:59`. |
| Data directories, desktop sidecar, server volume, and SQL bootstrap | The source desktop, installer, Compose, Dockerfile, and database bootstrap paths are absent. The public `.env.example:1–8` has application and Command Center settings. The source server-volume finding has no current equivalent. |

## 4. What reads and writes memory here

| Local code in the tree | Reads | Writes |
|---|---|---|
| Local chat sessions (`backend/app/api/local_workstation.py:86–131`) | Stored session history | Explicitly submitted messages |
| Local notes (`backend/app/api/local_workstation.py:134–168`) | List or get notes | Operator note creation, correction, and deletion |
| Local Ollama prompt (`backend/app/api/local_models.py:28–48`, `:57–92`) | Explicit selected note IDs, with a bounded prompt | Optional `assistant-local` message in the selected chat session |
| Local export (`backend/app/api/local_workstation.py:81–83`) | Local workstation data | No writes |

The application entry point mounts none of these local routers. The local definitions provide no automatic memory
retrieval or Roundtable writeback. The request contract supports at most eight selected notes and caps note context
at 4,000 characters (`backend/app/api/local_models.py:12–20`).

## 5. Roundtable outcome writeback

The source design calls for one outcome identity per meeting run and memory owner. The chair summary, End Meeting,
and manual notes should resolve the same run. A retry should update the same outcome without duplicating it, and
manual notes should only read messages within the run. Reconcile stale updates and corrections explicitly, retain
source lineage, and keep launch placeholders out of outcome memory. These rules apply after the meeting runtime is
available on the target branch.

## 6. Risks

- Keep the public local-notes behavior and any future Guardian Memory integration distinct at the API boundary.
- Keep outside participants' posts and replies influenced by those posts in room memory. Promote only curated,
  authorized outcomes into shared work memory.
- Preserve user and room boundaries in every retrieval, write, and approval. Report partial persistence failures.
- Verify packaging and data persistence against the release code and supported deployment configuration before making
  parity claims.

## 7. Proposed adapter (PR 2)

Carry forward the small adapter for message, tool-event, outcome, retrieval, and recent-context operations. It should
wrap the available Guardian Memory backend once that backend is present and keep the flag-off behavior compatible.
Return a result per destination. Distinguish ledger failure, required-index failure after a ledger write,
policy-unindexed writes, and optional embedding degradation. Verify membership and role on each seat operation and
apply visibility and deletion rules before returning context. The public local-notes store is not a substitute for
the missing Guardian runtime.

## 8. PR sequence and PR 1b applicability

| PR | Scope on this base |
|---|---|
| 1 | Reconcile the reviewed memory inventory with public `main`. Documentation only. |
| 1b | Blocked. Public `main` has no source stream route, `remember_chat_message` implementation, or corresponding test fixtures. |
| 2 | Reassess the adapter after an approved runtime baseline is selected. |
| 3 | Reassess meeting runs, curated outcomes, and seat authorization against that baseline. |
| 4 | Reassess client wiring and main-chat continuity. |
| 5 | Verify data locations and persistence in the supported deployments. |

The reviewed PR 1b retention behavior is preserved as a test plan for the applicable runtime:

| Reply | Retention |
|---|---|
| Runtime state or provider-readiness response | Skip the assistant reply. |
| Fixed privileged-action prompt | Skip the assistant reply. |
| Eligible autonomous meeting agent reply | Write once to the authenticated stream caller's room partition without a shared-work mirror. |

Test each reply with unified mirroring enabled and disabled. Count assistant reply events independently of the
human turn. Cover both room-owner and non-owner callers, and verify that existing eligible callers still mirror
under the enabled flag. These tests require the stream route and Guardian ledger. The public status and store
tests do not exercise this behavior.

## 8a. Carry to PR 3

1. Separate lineage-only changes from projected content versions, and make projection retries idempotent.
2. Make corrections and memory clears update authoritative outcomes so recovery respects deletions.
3. Bind seat authorization to the specific room on each operation. Complete the approval flow before an approved
   seat-influenced fact can be promoted.

## 9. Acceptance and verification

- Once the runtime is available, verify main chat writes and recalls memory, Roundtable reads relevant chat memory,
  and later main chat retrieves one authorized meeting outcome per run.
- Verify room-only seat writes, cross-room and viewer restrictions, separate meeting-run transcripts, owner-scoped
  writeback, concurrent outcome updates, recovery after partial writes, and flag-off compatibility.
- On the pinned public base, the existing backend suite reports 32 passed and 52 failed. The failures include 404s
  for unmounted chat, local-model, notes, and preview routes. The suite was run before any inventory changes.
- PR 1b regression tests are blocked by the missing target code. This inventory changes no backend files.
