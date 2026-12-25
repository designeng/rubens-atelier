import type {
  ActionOut,
  ActionStatus,
  Board,
  ConversationOut,
  CopyNotesResult,
  EmployeeIn,
  EmployeeOptions,
  EmployeeOut,
  EmployeePatch,
  ExecResult,
  ExecStart,
  GithubApp,
  GitSnapshot,
  Health,
  Hook,
  ImportResult,
  InviteOut,
  ItemDetail,
  ItemIn,
  ItemOut,
  ProjectIn,
  ProcessOut,
  ProjectOut,
  ItemPatch,
  Me,
  MessageOut,
  OriginalOut,
  Models,
  NoteIn,
  NoteOut,
  NoteStatus,
  NotesFile,
  ProjectPatch,
  PruneIn,
  PruneResult,
  Repository,
  ScheduleIn,
  ScheduleOut,
  SchedulerLimits,
  SchedulerStatus,
  TaskEvent,
  TaskInfo,
  TelegramToken,
  WorkspaceList,
  WorkspacePhase,
  WorkspaceQueued,
} from "./types";

export class ApiError extends Error {
  constructor(
    message: string,
    readonly status: number,
    /** For a request that didn't validate: one sentence per field, by the field's API name. */
    readonly fields: Record<string, string> = {},
  ) {
    super(message);
    this.name = "ApiError";
  }
}

const seg = (s: string | number) => encodeURIComponent(String(s));

const FIELD_NAMES: Record<string, string> = {
  slug: "Short name",
  repo: "Repository",
  base_branch: "Base branch",
  verify_command: "Test command",
  title: "Title",
  body: "Description",
  name: "Name",
  role: "Role",
  instructions: "Instructions",
  budget_usd: "Budget",
  priority: "Urgency",
  time: "Time",
  at: "When",
  weekdays: "Days",
  content: "Note",
};

interface Invalid {
  loc: (string | number)[];
  type: string;
  msg: string;
  ctx?: Record<string, unknown>;
}

function problem(field: string, e: Invalid): string {
  const limit = (key: string) => String(e.ctx?.[key] ?? "");
  switch (e.type) {
    case "string_pattern_mismatch":
      if (field === "slug") return "use lowercase letters, digits and dashes, like my-shop";
      if (field === "repo") return "write it as owner/name, like acme/shop";
      return "this format isn't accepted";
    case "missing":
    case "string_too_short":
      return "fill this in";
    case "string_too_long":
      return `at most ${limit("max_length")} characters`;
    case "greater_than":
      return `must be more than ${limit("gt")}`;
    case "greater_than_equal":
      return `must be at least ${limit("ge")}`;
    case "less_than_equal":
      return `must be at most ${limit("le")}`;
    default:
      return e.msg.replace(/^Value error, /, "");
  }
}

/** FastAPI's list of validation errors in words. */
export function fieldErrors(detail: Invalid[]): Record<string, string> {
  return Object.fromEntries(
    detail.map((e) => {
      const field = String(e.loc.filter((part) => typeof part === "string" && part !== "body" && part !== "query").at(-1) ?? "");
      const label = FIELD_NAMES[field] ?? field;
      return [field, `${label}${label && ": "}${problem(field, e)}.`];
    }),
  );
}

async function apiError(res: Response): Promise<ApiError> {
  const detail: unknown = ((await res.json().catch(() => ({}))) as { detail?: unknown }).detail;
  if (Array.isArray(detail) && detail.every((e) => Array.isArray((e as Invalid).loc))) {
    const fields = fieldErrors(detail as Invalid[]);
    return new ApiError(Object.values(fields).join(" "), res.status, fields);
  }
  const msg = detail || res.statusText;
  return new ApiError(typeof msg === "string" ? msg : JSON.stringify(msg), res.status);
}

export interface SseMessage {
  id: string;
  event: string;
  data: string;
}

// Splits a server-sent events buffer into complete messages; `rest` is the unfinished tail.
// Comments (the server's pings) and messages without data are dropped.
export function parseSse(buffer: string): { messages: SseMessage[]; rest: string } {
  // A "\r" at the very end may be the first half of "\r\n": keep it for the next chunk.
  const cut = buffer.endsWith("\r") ? buffer.length - 1 : buffer.length;
  const blocks = buffer.slice(0, cut).replace(/\r\n?/g, "\n").split("\n\n");
  const rest = blocks.pop()! + buffer.slice(cut);
  const messages: SseMessage[] = [];
  for (const block of blocks) {
    const m: SseMessage = { id: "", event: "message", data: "" };
    const data: string[] = [];
    for (const line of block.split("\n")) {
      if (!line || line.startsWith(":")) continue;
      const i = line.indexOf(":");
      const field = i < 0 ? line : line.slice(0, i);
      const value = i < 0 ? "" : line.slice(i + 1).replace(/^ /, "");
      if (field === "data") data.push(value);
      else if (field === "id" || field === "event") m[field] = value;
    }
    if (data.length) messages.push({ ...m, data: data.join("\n") });
  }
  return { messages, rest };
}

// onOk runs after every successful call: the board clears its error line there, as before.
export function createClient(
  getToken: () => string,
  fetchImpl: typeof fetch = (...a) => fetch(...a),
  onOk: () => void = () => {},
) {
  async function api<T>(path: string, method = "GET", body?: unknown, onHeaders?: (h: Headers) => void): Promise<T> {
    let res: Response;
    try {
      res = await fetchImpl(path, {
        method,
        headers: { "content-type": "application/json", authorization: `Bearer ${getToken()}` },
        body: body === undefined ? undefined : JSON.stringify(body),
      });
    } catch (e) {
      if (!(e instanceof TypeError)) throw e;
      throw new ApiError("Can't reach the server.", 0); // status 0: no answer at all
    }
    if (!res.ok) throw await apiError(res);
    const data = (res.status === 204 ? undefined : await res.json()) as T;
    onHeaders?.(res.headers);
    onOk();
    return data;
  }

  // GET /tasks/{id}/stream: the agent's events after `after`, then live ones until the task
  // finishes (the promise resolves then). fetch rather than EventSource, which can't send the token.
  async function streamTask(
    id: string,
    after: string,
    onEvent: (e: TaskEvent) => void,
    signal?: AbortSignal,
  ): Promise<void> {
    const res = await fetchImpl(`/tasks/${seg(id)}/stream?after=${encodeURIComponent(after)}`, {
      headers: { accept: "text/event-stream", authorization: `Bearer ${getToken()}` },
      signal,
    });
    if (!res.ok) throw await apiError(res);
    onOk();
    if (!res.body) return;
    const reader = res.body.pipeThrough(new TextDecoderStream()).getReader();
    let buffer = "";
    for (;;) {
      const { done, value } = await reader.read();
      if (done) return;
      const { messages, rest } = parseSse(buffer + value);
      buffer = rest;
      for (const m of messages) onEvent({ id: m.id, type: m.event, data: JSON.parse(m.data) });
    }
  }

  return {
    me: () => api<Me>("/auth/me"),
    logout: () => api<void>("/auth/logout", "POST"),
    listModels: () => api<Models>("/models"),
    listProjects: () => api<ProjectOut[]>("/projects"),
    createProject: (p: ProjectIn) => api<ProjectOut>("/projects", "POST", p),
    updateProject: (slug: string, patch: ProjectPatch) => api<ProjectOut>(`/projects/${seg(slug)}`, "PATCH", patch),
    // The done column holds the `doneLimit` newest items; `doneTotal` is how many there are in all.
    // `proposedNotes`: notes agents proposed for the project's memory that wait for a person.
    // `pendingActions`: what virtual employees proposed to do that a person has to approve or check.
    getBoard: async (
      slug: string,
      doneLimit: number,
    ): Promise<{ board: Board; doneTotal: number; proposedNotes: number; pendingActions: number }> => {
      let doneTotal = 0;
      let proposedNotes = 0;
      let pendingActions = 0;
      const board = await api<Board>(`/projects/${seg(slug)}/board?done_limit=${doneLimit}`, "GET", undefined, (h) => {
        doneTotal = Number(h.get("x-done-total") ?? 0);
        proposedNotes = Number(h.get("x-proposed-notes") ?? 0);
        pendingActions = Number(h.get("x-pending-actions") ?? 0);
      });
      return { board, doneTotal, proposedNotes, pendingActions };
    },
    createItem: (slug: string, item: ItemIn) => api<ItemOut>(`/projects/${seg(slug)}/items`, "POST", item),
    importIssues: (slug: string) => api<ImportResult>(`/projects/${seg(slug)}/import-issues`, "POST"),
    listNotes: (slug: string) => api<NoteOut[]>(`/projects/${seg(slug)}/notes`),
    createNote: (slug: string, note: NoteIn) => api<NoteOut>(`/projects/${seg(slug)}/notes`, "POST", note),
    updateNote: (id: string, patch: Partial<NoteIn> & { status?: NoteStatus }) =>
      api<NoteOut>(`/notes/${seg(id)}`, "PATCH", patch),
    getHooks: () => api<{ hooks: Hook[] }>("/hooks"),
    saveHooks: (hooks: Hook[]) => api<{ hooks: Hook[] }>("/hooks", "PUT", { hooks }),
    deleteNote: (id: string) => api<void>(`/notes/${seg(id)}`, "DELETE"),
    copyNotes: (slug: string, body: { from_project: string; note_ids: string[]; tags: string[] }) =>
      api<CopyNotesResult>(`/projects/${seg(slug)}/notes/copy`, "POST", body),
    // All active notes as a file to save: JSON imports back, Markdown is for reading.
    exportNotes: async (slug: string, format: "json" | "markdown"): Promise<Blob> => {
      const res = await fetchImpl(`/projects/${seg(slug)}/notes/export?format=${format}`, {
        headers: { authorization: `Bearer ${getToken()}` },
      });
      if (!res.ok) throw await apiError(res);
      onOk();
      return res.blob();
    },
    importNotes: (slug: string, file: NotesFile) =>
      api<CopyNotesResult>(`/projects/${seg(slug)}/notes/import`, "POST", file),
    employeeOptions: () => api<EmployeeOptions>("/employees/options"),
    listEmployees: (slug: string) => api<EmployeeOut[]>(`/projects/${seg(slug)}/employees`),
    listProcesses: (slug: string) => api<ProcessOut[]>(`/projects/${seg(slug)}/processes`),
    createEmployee: (slug: string, e: EmployeeIn) => api<EmployeeOut>(`/projects/${seg(slug)}/employees`, "POST", e),
    updateEmployee: (id: string, patch: EmployeePatch) => api<EmployeeOut>(`/employees/${seg(id)}`, "PATCH", patch),
    invite: (employeeId: string) => api<InviteOut>(`/employees/${seg(employeeId)}/invites`, "POST"),
    // The journal of employees' actions, newest first; `before` pages back.
    listActions: (slug: string, f: { status?: ActionStatus; item_id?: string; before?: string; limit?: number } = {}) => {
      const q = new URLSearchParams();
      for (const [k, v] of Object.entries(f)) if (v !== undefined) q.set(k, String(v));
      return api<ActionOut[]>(`/projects/${seg(slug)}/actions${q.size ? `?${q}` : ""}`);
    },
    getOriginal: (id: string) => api<OriginalOut>(`/actions/${seg(id)}/original`),
    getAction: (id: string) => api<ActionOut>(`/actions/${seg(id)}`),
    approveAction: (id: string, digest: string, by: string) =>
      api<ActionOut>(`/actions/${seg(id)}/approve`, "POST", { digest, by }),
    rejectAction: (id: string, comment: string, by: string) =>
      api<ActionOut>(`/actions/${seg(id)}/reject`, "POST", { comment, by }),
    resolveAction: (id: string, outcome: "done" | "failed", comment: string, by: string) =>
      api<ActionOut>(`/actions/${seg(id)}/resolve`, "POST", { outcome, comment, by }),
    listConversations: (slug: string) => api<ConversationOut[]>(`/projects/${seg(slug)}/conversations`),
    listMessages: (id: string, before?: number) =>
      api<MessageOut[]>(`/conversations/${seg(id)}/messages${before === undefined ? "" : `?before=${before}`}`),
    closeConversation: (id: string) => api<void>(`/conversations/${seg(id)}/close`, "POST"),
    listSchedules: (slug: string) => api<ScheduleOut[]>(`/projects/${seg(slug)}/schedules`),
    createSchedule: (slug: string, s: ScheduleIn) => api<ScheduleOut>(`/projects/${seg(slug)}/schedules`, "POST", s),
    updateSchedule: (id: string, patch: Partial<ScheduleIn> & { active?: boolean }) =>
      api<ScheduleOut>(`/schedules/${seg(id)}`, "PATCH", patch),
    setScheduleActive: (id: string, active: boolean) => api<ScheduleOut>(`/schedules/${seg(id)}`, "PATCH", { active }),
    deleteSchedule: (id: string) => api<void>(`/schedules/${seg(id)}`, "DELETE"),
    getItem: (id: string) => api<ItemDetail>(`/items/${seg(id)}`),
    updateItem: (id: string, patch: ItemPatch) => api<ItemOut>(`/items/${seg(id)}`, "PATCH", patch),
    getItemGit: (id: string, diff = false) => api<GitSnapshot>(`/items/${seg(id)}/git${diff ? "?diff=true" : ""}`),
    startItem: (id: string, confirmExternal = false) =>
      api<ItemOut>(`/items/${seg(id)}/start${confirmExternal ? "?confirm_external=true" : ""}`, "POST"),
    reopenItem: (id: string) => api<ItemOut>(`/items/${seg(id)}/reopen`, "POST"),
    cancelItem: (id: string) => api<ItemOut>(`/items/${seg(id)}/cancel`, "POST"),
    openPr: (id: string) => api<ItemOut>(`/items/${seg(id)}/open-pr`, "POST"),
    execCommand: (id: string, command: string) => api<ExecStart>(`/items/${seg(id)}/exec`, "POST", { command }),
    getExec: (id: string, execId: string) => api<ExecResult>(`/items/${seg(id)}/exec/${seg(execId)}`),
    deleteItem: (id: string) => api<void>(`/items/${seg(id)}`, "DELETE"),
    runItemNow: (id: string) => api<ItemOut>(`/items/${seg(id)}/run-now`, "POST"),
    commentItem: (id: string, body: string) => api<ItemOut>(`/items/${seg(id)}/comments`, "POST", { body }),
    answerRequest: (id: string, option: string, comment: string) =>
      api<{ advanced: boolean }>(`/requests/${seg(id)}/answer`, "POST", { option, comment }),
    getTask: (id: string) => api<TaskInfo>(`/tasks/${seg(id)}`),
    streamTask,
    getHealth: () => api<Health>("/healthz"),
    getScheduler: () => api<SchedulerStatus>("/scheduler"),
    pauseScheduler: (reason = "") => api<SchedulerStatus>("/scheduler/pause", "POST", { reason }),
    resumeScheduler: () => api<SchedulerStatus>("/scheduler/resume", "POST", {}),
    setSchedulerLimits: (limits: Partial<SchedulerLimits>) =>
      api<SchedulerStatus>("/scheduler/limits", "PATCH", limits),
    // size=false skips measuring the copies on disk; empty filters are left out of the query.
    listWorkspaces: (f: { size?: boolean; phase?: WorkspacePhase | ""; project?: string } = {}) => {
      const q = new URLSearchParams();
      if (f.size === false) q.set("size", "false");
      if (f.phase) q.set("phase", f.phase);
      if (f.project) q.set("project", f.project);
      return api<WorkspaceList>(`/workspaces${q.size ? `?${q}` : ""}`);
    },
    deleteWorkspace: (id: string) => api<WorkspaceQueued>(`/workspaces/${seg(id)}`, "DELETE"),
    pruneWorkspaces: (body: PruneIn) => api<PruneResult>("/workspaces/prune", "POST", body),
    githubApp: () => api<GithubApp>("/github/app"),
    telegramToken: () => api<TelegramToken>("/settings/telegram"),
    saveTelegramToken: (token: string) =>
      api<TelegramToken & { bot: string }>("/settings/telegram", "PUT", { token }),
    deleteTelegramToken: () => api<void>("/settings/telegram", "DELETE"),
    installationRepositories: (id: number) => api<Repository[]>(`/github/installations/${seg(id)}/repositories`),
  };
}

export type Client = ReturnType<typeof createClient>;

// localStorage can throw (private mode, disabled storage): the board then just forgets.
type StorageKey = "token" | "project" | "theme" | "name";
export const storage = {
  get: (key: StorageKey): string => {
    try {
      return localStorage.getItem(key) || "";
    } catch {
      return "";
    }
  },
  set: (key: StorageKey, value: string): void => {
    try {
      localStorage.setItem(key, value);
    } catch {
      /* storage unavailable */
    }
  },
};
