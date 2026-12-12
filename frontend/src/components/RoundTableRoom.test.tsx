import { fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";

import { agentCommands, suggestSlug } from "../roundtable/roundtableApi";
import RoundTableRoom from "./RoundTableRoom";

type Call = { url: string; method: string; body: unknown; headers: Record<string, string> };

function fakeBackend(jobs: Record<string, unknown>[] = []) {
  const calls: Call[] = [];
  const room = { id: "r1", name: "Planning", paused: false, seat_count: 0, created_at: "", updated_at: "" };
  const seats: Record<string, unknown>[] = [];
  const messages: Record<string, unknown>[] = [];
  const json = (data: unknown, status = 200) =>
    new Response(JSON.stringify(data), { status, headers: { "Content-Type": "application/json" } });

  const fetchMock = vi.fn(async (input: string, init: RequestInit = {}) => {
    const url = new URL(String(input));
    const method = init.method ?? "GET";
    const body = init.body ? JSON.parse(String(init.body)) : undefined;
    calls.push({ url: url.pathname + url.search, method, body, headers: (init.headers ?? {}) as Record<string, string> });
    const path = url.pathname;
    if (path === "/roundtable/rooms" && method === "GET") return json({ rooms: [room] });
    if (path === "/roundtable/rooms/r1" && method === "GET") return json({ ...room, seats, jobs });
    if (path === "/roundtable/rooms/r1/messages" && method === "GET") {
      const after = Number(url.searchParams.get("after") ?? 0);
      return json({ messages: messages.filter((m) => Number(m.seq) > after) });
    }
    if (path === "/roundtable/rooms/r1/messages" && method === "POST") {
      const message = {
        seq: messages.length + 1,
        id: `m${messages.length + 1}`,
        room_id: "r1",
        sender_kind: "owner",
        seat_id: null,
        sender_name: "You",
        content: (body as { content: string }).content,
        reply_to_id: null,
        created_at: "2026-11-09T15:04:00Z"
      };
      messages.push(message);
      return json(message, 201);
    }
    if (path === "/roundtable/rooms/r1/seats" && method === "POST") {
      const { display_name, slug } = body as { display_name: string; slug: string };
      const seat = { id: "s1", room_id: "r1", slug, display_name, created_at: "", last_seen_at: null, pending_jobs: 0, working_note: null, presence: "offline" };
      seats.push(seat);
      return json({ ...seat, key: "rts_s1_onetimekey" }, 201);
    }
    return json({ detail: "not found" }, 404);
  });
  vi.stubGlobal("fetch", fetchMock);
  return { calls, messages };
}

describe("RoundTableRoom", () => {
  afterEach(() => {
    vi.unstubAllGlobals();
  });

  it("sends owner messages with the local owner header", async () => {
    const backend = fakeBackend();
    render(<RoundTableRoom />);

    const composer = (await screen.findByLabelText("Message the room")) as HTMLTextAreaElement;
    fireEvent.change(composer, { target: { value: "@claude what's next?" } });
    fireEvent.click(screen.getByRole("button", { name: "Send" }));

    expect(await screen.findByText("@claude what's next?")).toBeDefined();
    const post = backend.calls.find((c) => c.method === "POST" && c.url.endsWith("/messages"));
    expect(post?.body).toEqual({ content: "@claude what's next?", sender_name: "You" });
    expect(backend.calls.every((c) => c.headers["X-Sparkbot-Local"] === "1")).toBe(true);
  });

  it("adds an agent and shows its one-time key with copy-paste commands", async () => {
    fakeBackend();
    render(<RoundTableRoom />);

    fireEvent.change(await screen.findByLabelText("Name in the room"), { target: { value: "Claude" } });
    fireEvent.click(screen.getByRole("button", { name: "Add agent" }));

    expect(await screen.findByText("rts_s1_onetimekey")).toBeDefined();
    expect(screen.getByText("python tools/sparkbot-roundtable.py login --profile claude")).toBeDefined();
    expect(screen.getByText("python tools/sparkbot-roundtable.py run --profile claude --agent claude")).toBeDefined();
    await waitFor(() => expect(screen.getByRole("button", { name: "Remove Claude" })).toBeDefined());

    fireEvent.click(screen.getByRole("button", { name: "Done, hide the key" }));
    expect(screen.queryByText("rts_s1_onetimekey")).toBeNull();
  });

  it("keeps the invite options and the one-time key in the Invite Wing, left of the conversation", async () => {
    fakeBackend();
    render(<RoundTableRoom />);

    const wing = await screen.findByRole("complementary", { name: "Invite wing" });
    const people = screen.getByRole("complementary", { name: "People in this room" });
    const conversation = screen.getByLabelText("Room messages");

    expect(within(wing).getByLabelText("Agent")).toBeDefined();
    expect(within(wing).getByLabelText("Name in the room")).toBeDefined();
    expect(within(people).queryByRole("button", { name: "Add agent" })).toBeNull();
    expect(wing.compareDocumentPosition(conversation) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy();

    fireEvent.click(within(wing).getByRole("button", { name: "Add agent" }));
    expect(await within(wing).findByText("rts_s1_onetimekey")).toBeDefined();
    expect(within(people).queryByText("rts_s1_onetimekey")).toBeNull();
    await waitFor(() => expect(within(people).getByRole("button", { name: /^Remove / })).toBeDefined());
  });

  it("explains what to do when the backend is not running", async () => {
    vi.stubGlobal("fetch", vi.fn().mockRejectedValue(new Error("offline")));
    render(<RoundTableRoom />);
    expect(await screen.findByText(/Round Table needs the local backend/i)).toBeDefined();
  });
});

describe("roundtable helpers", () => {
  it("makes valid handles and commands", () => {
    expect(suggestSlug("Claude Code")).toBe("claude-code");
    expect(suggestSlug("!")).toBe("agent");
    expect(agentCommands("codex", "codex")[1]).toBe("python tools/sparkbot-roundtable.py run --profile codex --agent codex");
    expect(agentCommands("helper", "other")[1]).toBe("python tools/sparkbot-roundtable.py mcp --profile helper");
  });
});

it("shows failed job status and recovery instructions independently of messages", async () => {
  fakeBackend([{id: "j1", trigger_message_id: "m1", status: "failed", display_name: "Claude", reason: "Agent CLI not found. Install it and restart the runner."}]);
  render(<RoundTableRoom />);
  await screen.findByText("Claude: failed");
  expect(screen.getByText(/Agent CLI not found/)).toBeTruthy();
});

describe("RoundTableRoom swarmlite controls", () => {
  afterEach(() => {
    vi.unstubAllGlobals();
  });

  it("activates Stop All banner, resumes operation, toggles agent off, updates tool mode, and displays activity log", async () => {
    let stoppedAll = false;
    let maxAgents: number | null = null;
    const room = { id: "r1", name: "Planning", paused: false, seat_count: 1, created_at: "", updated_at: "" };
    const seats = [
      {
        id: "s1",
        room_id: "r1",
        slug: "claude",
        display_name: "Claude",
        created_at: "",
        last_seen_at: null,
        pending_jobs: 0,
        working_note: null,
        presence: "offline",
        enabled: true,
        expires_at: null,
        expired: false,
        revoked: false,
        tool_limit_mode: "off",
        allowed_tools: []
      }
    ];
    const events: Record<string, unknown>[] = [
      {
        sequence: 1,
        timestamp: "2026-12-12T00:00:00Z",
        action_name: "swarmlite.spawn",
        decision_code: "spawn-allowed",
        message: "Spawned agent @claude (Claude) in room r1"
      }
    ];
    const json = (data: unknown, status = 200) =>
      new Response(JSON.stringify(data), { status, headers: { "Content-Type": "application/json" } });

    const swarmlitePayload = () => ({
      max_agents: maxAgents,
      default_ttl_seconds: null,
      stopped_all: stoppedAll,
      stopped_reason: stoppedAll ? "Stopped from Round Table" : null,
      stopped_at: stoppedAll ? "2026-12-12T00:01:00Z" : null,
      controller_enabled: false,
      controller_url: null,
      controller_timeout_ms: 2000,
      active_agents: seats.length
    });

    vi.stubGlobal(
      "fetch",
      vi.fn(async (input: string, init: RequestInit = {}) => {
        const url = new URL(String(input));
        const method = init.method ?? "GET";
        const body = init.body ? JSON.parse(String(init.body)) : undefined;
        const path = url.pathname;
        if (path === "/roundtable/rooms" && method === "GET") return json({ rooms: [room] });
        if (path === "/roundtable/rooms/r1" && method === "GET") return json({ ...room, paused: stoppedAll, seats, jobs: [] });
        if (path === "/roundtable/rooms/r1/messages" && method === "GET") return json({ messages: [] });
        if (path === "/roundtable/swarmlite/status" && method === "GET") return json(swarmlitePayload());
        if (path === "/roundtable/activity" && method === "GET") return json({ events, count: events.length });
        if (path === "/roundtable/stop-all" && method === "POST") {
          stoppedAll = true;
          events.push({
            sequence: events.length + 1,
            timestamp: "2026-12-12T00:01:00Z",
            action_name: "swarmlite.stop_all",
            decision_code: "stop-all-activated",
            message: "Stop All activated"
          });
          return json(swarmlitePayload());
        }
        if (path === "/roundtable/resume-all" && method === "POST") {
          stoppedAll = false;
          return json(swarmlitePayload());
        }
        if (path === "/roundtable/swarmlite/settings" && method === "PATCH") {
          maxAgents = (body as { max_agents: number | null }).max_agents;
          return json(swarmlitePayload());
        }
        if (path === "/roundtable/rooms/r1/seats/s1" && method === "PATCH") {
          const patch = body as { enabled?: boolean; tool_limit_mode?: string };
          if (typeof patch.enabled === "boolean") seats[0].enabled = patch.enabled;
          if (typeof patch.tool_limit_mode === "string") seats[0].tool_limit_mode = patch.tool_limit_mode;
          return json(seats[0]);
        }
        return json({ detail: "not found" }, 404);
      })
    );

    render(<RoundTableRoom />);

    expect(await screen.findByText(/spawn-allowed/i)).toBeDefined();

    fireEvent.click(screen.getByRole("button", { name: "Stop All" }));
    const banner = await screen.findByRole("alert");
    expect(within(banner).getByText(/Stop All is active/i)).toBeDefined();
    expect(await screen.findByText(/stop-all-activated/i)).toBeDefined();

    fireEvent.click(within(banner).getByRole("button", { name: "Resume All" }));
    await waitFor(() => expect(screen.queryByRole("alert")).toBeNull());

    fireEvent.click(screen.getByRole("button", { name: "Turn off Claude" }));
    expect(await screen.findByText(/Switched off/i)).toBeDefined();

    fireEvent.change(screen.getByLabelText("Tool limit mode for Claude"), { target: { value: "enforce" } });
    await waitFor(() => expect((screen.getByLabelText("Tool limit mode for Claude") as HTMLSelectElement).value).toBe("enforce"));
  });
});
