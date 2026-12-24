import { describe, expect, it, vi } from "vitest";
import { ApiError, createClient, parseSse } from "../api/client";

type Call = { url: string; init: RequestInit };

function fakeFetch(respond: () => Response) {
  const calls: Call[] = [];
  const impl = (async (url: string, init: RequestInit) => {
    calls.push({ url, init });
    return respond();
  }) as unknown as typeof fetch;
  return { calls, impl };
}

const json = (data: unknown, status = 200, statusText = "OK") =>
  new Response(JSON.stringify(data), { status, statusText, headers: { "content-type": "application/json" } });

describe("createClient", () => {
  it("sends the current token as a bearer header", async () => {
    let token = "first";
    const f = fakeFetch(() => json([]));
    const api = createClient(() => token, f.impl);
    await api.listProjects();
    token = "second";
    await api.getScheduler();
    const auth = f.calls.map((c) => (c.init.headers as Record<string, string>).authorization);
    expect(auth).toEqual(["Bearer first", "Bearer second"]);
    expect(f.calls[0].init.method).toBe("GET");
    expect(f.calls[0].init.body).toBeUndefined();
  });

  it("asks for the git report, with the diff on request", async () => {
    const f = fakeFetch(() => json({}));
    const api = createClient(() => "t", f.impl);
    await api.getItemGit("a/b");
    await api.getItemGit("a/b", true);
    expect(f.calls.map((c) => c.url)).toEqual(["/items/a%2Fb/git", "/items/a%2Fb/git?diff=true"]);
  });

  it("posts a comment on a story", async () => {
    const f = fakeFetch(() => json({}));
    await createClient(() => "t", f.impl).commentItem("a/b", "Also run the tests");
    expect(f.calls[0].url).toBe("/items/a%2Fb/comments");
    expect(f.calls[0].init.method).toBe("POST");
    expect(f.calls[0].init.body).toBe(JSON.stringify({ body: "Also run the tests" }));
  });

  it("starts a story, confirming an external author only on request", async () => {
    const f = fakeFetch(() => json({}));
    const api = createClient(() => "t", f.impl);
    await api.startItem("a/b");
    await api.startItem("a/b", true);
    expect(f.calls.map((c) => c.url)).toEqual(["/items/a%2Fb/start", "/items/a%2Fb/start?confirm_external=true"]);
    expect(f.calls.every((c) => c.init.method === "POST")).toBe(true);
  });

  it("lists workspaces with only the filters that are set", async () => {
    const f = fakeFetch(() => json({ root: "/w", count: 0, size_bytes: null, workspaces: [] }));
    const api = createClient(() => "t", f.impl);
    await api.listWorkspaces();
    await api.listWorkspaces({ size: false, phase: "failed", project: "my app" });
    await api.listWorkspaces({ size: true, phase: "", project: "" });
    expect(f.calls.map((c) => c.url)).toEqual(["/workspaces", "/workspaces?size=false&phase=failed&project=my+app", "/workspaces"]);
  });

  it("deletes and prunes workspaces", async () => {
    const f = fakeFetch(() => json({ dry_run: true, queued: [], would_remove: [], size_bytes: 0 }));
    const api = createClient(() => "t", f.impl);
    await api.deleteWorkspace("a/b");
    const body = { older_than_hours: 24, include_failed: false, dry_run: true };
    await api.pruneWorkspaces(body);
    expect(f.calls.map((c) => [c.init.method, c.url])).toEqual([
      ["DELETE", "/workspaces/a%2Fb"],
      ["POST", "/workspaces/prune"],
    ]);
    expect(JSON.parse(f.calls[1].init.body as string)).toEqual(body);
  });

  it("patches an item", async () => {
    const f = fakeFetch(() => json({}));
    const api = createClient(() => "t", f.impl);
    await api.updateItem("a/b", { priority: 3, model: null, blocked_by: ["x"] });
    expect([f.calls[0].url, f.calls[0].init.method, JSON.parse(f.calls[0].init.body as string)]).toEqual([
      "/items/a%2Fb",
      "PATCH",
      { priority: 3, model: null, blocked_by: ["x"] },
    ]);
  });

  it("patches scheduler limits", async () => {
    const f = fakeFetch(() => json({}));
    const api = createClient(() => "t", f.impl);
    await api.setSchedulerLimits({ max_agents: 2 });
    expect([f.calls[0].url, f.calls[0].init.method, JSON.parse(f.calls[0].init.body as string)]).toEqual([
      "/scheduler/limits",
      "PATCH",
      { max_agents: 2 },
    ]);
  });

  it("reopens a story with a POST", async () => {
    const f = fakeFetch(() => json({}));
    await createClient(() => "t", f.impl).reopenItem("i1");
    expect([f.calls[0].url, f.calls[0].init.method]).toEqual(["/items/i1/reopen", "POST"]);
  });

  it("opens a PR with a POST", async () => {
    const f = fakeFetch(() => json({}));
    await createClient(() => "t", f.impl).openPr("i/1");
    expect([f.calls[0].url, f.calls[0].init.method]).toEqual(["/items/i%2F1/open-pr", "POST"]);
  });

  it("starts a terminal command with its text and polls the result", async () => {
    const answers = [{ id: "e1" }, { id: "e1", status: "running" }];
    const f = fakeFetch(() => json(answers.shift()));
    const api = createClient(() => "t", f.impl);
    await expect(api.execCommand("i1", "ls -la")).resolves.toEqual({ id: "e1" });
    await api.getExec("i1", "e1");
    expect([f.calls[0].url, f.calls[0].init.method, JSON.parse(f.calls[0].init.body as string)]).toEqual([
      "/items/i1/exec",
      "POST",
      { command: "ls -la" },
    ]);
    expect([f.calls[1].url, f.calls[1].init.method]).toEqual(["/items/i1/exec/e1", "GET"]);
  });

  it("deletes a story with a DELETE and accepts the empty 204 answer", async () => {
    const f = fakeFetch(() => new Response(null, { status: 204 }));
    await expect(createClient(() => "t", f.impl).deleteItem("i/1")).resolves.toBeUndefined();
    expect([f.calls[0].url, f.calls[0].init.method]).toEqual(["/items/i%2F1", "DELETE"]);
    expect((f.calls[0].init.headers as Record<string, string>).authorization).toBe("Bearer t");
  });

  it("posts JSON bodies", async () => {
    const f = fakeFetch(() => json({ advanced: true }));
    const api = createClient(() => "t", f.impl);
    await expect(api.answerRequest("r1", "approve", "looks good")).resolves.toEqual({ advanced: true });
    await api.createItem("app", { title: "x", body: "y", priority: 50, start: true });
    expect(f.calls.map((c) => [c.url, c.init.method, JSON.parse(c.init.body as string)])).toEqual([
      ["/requests/r1/answer", "POST", { option: "approve", comment: "looks good" }],
      ["/projects/app/items", "POST", { title: "x", body: "y", priority: 50, start: true }],
    ]);
    expect((f.calls[0].init.headers as Record<string, string>)["content-type"]).toBe("application/json");
  });

  it("creates a story without starting it when start is false", async () => {
    const f = fakeFetch(() => json({}));
    await createClient(() => "t", f.impl).createItem("app", { title: "x", body: "", priority: 50, start: false });
    expect(JSON.parse(f.calls[0].init.body as string).start).toBe(false);
  });

  it("reads the size of the done column from the board response", async () => {
    const empty = { backlog: [], working: [], needs_human: [], done: [], failed: [] };
    const f = fakeFetch(
      () =>
        new Response(JSON.stringify(empty), {
          status: 200,
          headers: { "x-done-total": "123", "x-proposed-notes": "2", "x-pending-actions": "3" },
        }),
    );
    const api = createClient(() => "t", f.impl);
    expect(await api.getBoard("app", 50)).toEqual({ board: empty, doneTotal: 123, proposedNotes: 2, pendingActions: 3 });
    expect(f.calls[0].url).toBe("/projects/app/board?done_limit=50");
  });

  it("downloads an export as a file and posts one back", async () => {
    const f = fakeFetch(() => new Response("# Project memory: app", { status: 200 }));
    const api = createClient(() => "t", f.impl);
    expect(await (await api.exportNotes("a/b", "markdown")).text()).toBe("# Project memory: app");
    expect(f.calls[0].url).toBe("/projects/a%2Fb/notes/export?format=markdown");
    expect((f.calls[0].init.headers as Record<string, string>).authorization).toBe("Bearer t");

    const g = fakeFetch(() => json({ copied: [], skipped: 1 }));
    const file = { format: "rubens-notes/1" as const, project: "app", exported_at: null, notes: [] };
    expect(await createClient(() => "t", g.impl).importNotes("app", file)).toEqual({ copied: [], skipped: 1 });
    expect([g.calls[0].url, g.calls[0].init.method, g.calls[0].init.body]).toEqual([
      "/projects/app/notes/import",
      "POST",
      JSON.stringify(file),
    ]);
  });

  it("encodes path segments", async () => {
    const f = fakeFetch(() => json({}));
    const api = createClient(() => "t", f.impl);
    await api.getBoard("a/b?c", 100);
    await api.getItem("../x");
    await api.installationRepositories(42);
    await api.updateProject("my proj", { verify_command: null });
    await api.importIssues("a/b");
    expect(f.calls.map((c) => c.url)).toEqual([
      "/projects/a%2Fb%3Fc/board?done_limit=100",
      "/items/..%2Fx",
      "/github/installations/42/repositories",
      "/projects/my%20proj",
      "/projects/a%2Fb/import-issues",
    ]);
    expect(f.calls[3].init.method).toBe("PATCH");
    expect(JSON.parse(f.calls[3].init.body as string)).toEqual({ verify_command: null });
    expect([f.calls[4].init.method, f.calls[4].init.body]).toEqual(["POST", undefined]);
  });

  it("raises ApiError with the server's detail", async () => {
    const api = (r: () => Response) => createClient(() => "t", fakeFetch(r).impl);
    const err = await api(() => json({ detail: "invalid or missing bearer token" }, 401))
      .listProjects()
      .catch((e: unknown) => e);
    expect(err).toBeInstanceOf(ApiError);
    expect(err).toMatchObject({ message: "invalid or missing bearer token", status: 401 });

    const detail = [{ loc: ["body", "slug"], msg: "bad" }];
    await expect(api(() => json({ detail }, 422)).listProjects()).rejects.toThrow(JSON.stringify(detail));

    const notJson = () => new Response("<html>oops</html>", { status: 502, statusText: "Bad Gateway" });
    await expect(api(notJson).listProjects()).rejects.toThrow("Bad Gateway");
  });

  it("calls onOk only after a successful response", async () => {
    const onOk = vi.fn();
    let ok = false;
    const f = fakeFetch(() => (ok ? json([]) : json({ detail: "no" }, 500)));
    const api = createClient(() => "t", f.impl, onOk);
    await api.listProjects().catch(() => {});
    expect(onOk).not.toHaveBeenCalled();
    ok = true;
    await api.listProjects();
    expect(onOk).toHaveBeenCalledOnce();
  });
});

describe("parseSse", () => {
  it("splits complete messages and keeps the tail", () => {
    const { messages, rest } = parseSse('id: 1-0\r\nevent: text\r\ndata: {"a":1}\r\n\r\n: ping\r\n\r\nid: 2-0\r\nda');
    expect(messages).toEqual([{ id: "1-0", event: "text", data: '{"a":1}' }]);
    expect(rest).toBe("id: 2-0\nda");
  });

  it("does not end a message on a CRLF split across chunks", () => {
    const first = parseSse("event: text\r\ndata: x\r");
    expect(first.messages).toEqual([]);
    const second = parseSse(first.rest + "\n\r\n");
    expect(second.messages).toEqual([{ id: "", event: "text", data: "x" }]);
  });
});

describe("streamTask", () => {
  it("streams events from the cursor with the token", async () => {
    const chunks = ['id: 1-0\r\nevent: status\r\ndata: {"status": "run', 'ning"}\r\n\r\n', ": ping\r\n\r\n"];
    const body = new ReadableStream({
      start(c) {
        for (const ch of chunks) c.enqueue(new TextEncoder().encode(ch));
        c.close();
      },
    });
    const f = fakeFetch(() => new Response(body, { headers: { "content-type": "text/event-stream" } }));
    const api = createClient(() => "t", f.impl);
    const got: unknown[] = [];
    await api.streamTask("a/b", "5-0", (e) => got.push(e));
    expect(f.calls[0].url).toBe("/tasks/a%2Fb/stream?after=5-0");
    expect((f.calls[0].init.headers as Record<string, string>).authorization).toBe("Bearer t");
    expect(got).toEqual([{ id: "1-0", type: "status", data: { status: "running" } }]);
  });

  it("throws ApiError for a missing task", async () => {
    const f = fakeFetch(() => json({ detail: "task not found" }, 404, "Not Found"));
    const api = createClient(() => "t", f.impl);
    await expect(api.streamTask("x", "0", () => {})).rejects.toMatchObject({ status: 404, message: "task not found" });
  });
});
