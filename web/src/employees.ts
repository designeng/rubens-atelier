import type { ActionOut, ActionStatus, Board, EmployeeOut, ItemOut, ProcessOut, ReceiptOut, ScheduleOut, SourceOut } from "./api/types";
import { isRunning } from "./format";

// What the Employees screen shows, worked out apart from its components.

export const ACTION_LABEL: Record<ActionStatus, { label: string; tone: "" | "ok" | "warn" | "bad" | "info" }> = {
  pending: { label: "waits for you", tone: "warn" },
  approved: { label: "approved", tone: "info" },
  executing: { label: "in progress", tone: "info" },
  done: { label: "done", tone: "ok" },
  failed: { label: "not done", tone: "bad" },
  unknown: { label: "check it", tone: "warn" },
  rejected: { label: "rejected", tone: "" },
  expired: { label: "expired", tone: "" },
  withdrawn: { label: "withdrawn", tone: "" },
};

// Words for the writing tools of the built-in connectors and their fields. Anything else keeps its own name:
// approval covers exactly what is shown, so nothing is renamed by guesswork.
const TOOLS: Record<string, { label: string; help: string; fields: Record<string, string> }> = {
  "mail.reply": { label: "Reply to a letter", help: "Answers a letter from the mailbox.", fields: { id: "Letter id", to: "To", subject: "Subject", body: "Text" } },
  "mail.send": { label: "Send a new letter", help: "Writes to an address it chooses.", fields: { to: "To", subject: "Subject", body: "Text" } },
  "board.propose_task": {
    label: "New coding task",
    help: "Puts a task into the backlog; starting it is a separate decision.",
    fields: { title: "Title", body: "Task", reason: "Why" },
  },
  "espocrm.update_deal": {
    label: "Change a deal in the CRM",
    help: "Changes a deal's stage, amount or close date.",
    fields: { id: "Record id", name: "Deal", version: "Record version", stage: "Stage", amount: "Amount", close_date: "Close date" },
  },
  "espocrm.add_note": {
    label: "Add a note in the CRM",
    help: "Adds a note to a record.",
    fields: { type: "Record type", id: "Record id", name: "Record", text: "Note" },
  },
};
type ToolRef = Pick<ActionOut, "connector" | "tool">;

export const toolLabel = (a: ToolRef): string => TOOLS[`${a.connector}.${a.tool}`]?.label ?? `${a.connector}.${a.tool}`;

// What an action could be based on, outsiders' words first.
export const sourceGroups = (a: Pick<ActionOut, "sources">): { label: string; sources: SourceOut[] }[] =>
  [
    { label: "May repeat outsiders' words", sources: (a.sources ?? []).filter((s) => s.outside) },
    { label: "The team's own", sources: (a.sources ?? []).filter((s) => !s.outside) },
  ].filter((g) => g.sources.length);

export const toolHelp = (a: ToolRef): string | undefined => TOOLS[`${a.connector}.${a.tool}`]?.help;

export const fieldLabel = (a: ToolRef, field: string): string => {
  const fields = TOOLS[`${a.connector}.${a.tool}`]?.fields;
  return fields && Object.hasOwn(fields, field) ? fields[field] : field;
};

/** The cards of the Actions tab after a reload. A card already on screen keeps its place, decided or not, so
 *  that the next one's button never lands under the pointer; new ones go to the end. */
export function keepPlaces(shown: ActionOut[], open: ActionOut[], latest: ActionOut[]): ActionOut[] {
  const fresh = new Map([...latest, ...open].map((a) => [a.id, a]));
  const kept = shown.map((a) => fresh.get(a.id) ?? a);
  const ids = new Set(shown.map((a) => a.id));
  return [...kept, ...open.filter((a) => !ids.has(a.id))];
}

/** Whether a person has to do something about the action. */
export const needsDecision = (a: Pick<ActionOut, "status">): boolean => a.status === "pending" || a.status === "unknown";

/** What a receipt proves and how, on one line. */
export function receiptText(r: Pick<ReceiptOut, "source" | "by" | "ref" | "version" | "exact">): string {
  const how = { response: "confirmed by the system's answer", lookup: "found by a later check", person: `recorded by ${r.by ?? "a person"}` };
  const what = [r.ref, r.version && `version ${r.version}`].filter(Boolean).join(", ");
  return `${how[r.source]}${what && `: ${what}`}${r.exact ? "" : " (fits, but may be somebody else's change)"}`;
}

// One list offers employees and processes: a process is told from a slug, which has no colon, by its prefix.
const PROCESS = "process:";
export const processValue = (name: string): string => PROCESS + name;
export const assignee = (value: string): { employee: string } | { workflow: string } =>
  value.startsWith(PROCESS) ? { workflow: value.slice(PROCESS.length) } : { employee: value };

/** A process in a list: who does it in what order, or why it can't start. */
export function processText(p: ProcessOut, people: Pick<EmployeeOut, "slug" | "name">[]): string {
  const name = (slug: string) => people.find((e) => e.slug === slug)?.name ?? slug;
  return `${p.name}: ${p.problem ? p.problem.replace(/^process '.*?' /, "") : p.steps.map((s) => name(s.employee)).join(" → ")}`;
}

export const WEEKDAYS = ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"];

export function daysText(days: number[]): string {
  const sorted = [...days].sort((a, b) => a - b).join("");
  if (sorted === "0123456") return "every day";
  if (sorted === "01234") return "on weekdays";
  return [...days].sort((a, b) => a - b).map((d) => WEEKDAYS[d]).join(", ");
}

export function whenText(s: Pick<ScheduleOut, "time" | "weekdays" | "at" | "timezone" | "on_mail">): string {
  if (s.on_mail) return "on new mail";
  return s.at ? `once, ${dateTime(s.at)}` : `${s.time} ${daysText(s.weekdays)} (${s.timezone})`;
}

export const dateTime = (iso: string | null): string =>
  iso ? new Date(iso).toLocaleString([], { dateStyle: "medium", timeStyle: "short" }) : "";

/** "Anna K." -> "anna-k"; a name without latin letters gives "" and the person types a slug. */
export const slugOf = (name: string): string =>
  name.toLowerCase().normalize("NFKD").replace(/[^a-z0-9]+/g, "-").replace(/^-+|-+$/g, "").slice(0, 64);

/** Addresses and domains typed one per line, or separated by commas. */
export const senderList = (text: string) => text.split(/[\s,;]+/).filter(Boolean);

/** The writing tools the employee may propose to use; a person approves every use. */
export const mayPropose = (e: Pick<EmployeeOut, "permissions">): string[] =>
  Object.entries(e.permissions).filter(([, v]) => v === "approve").map(([tool]) => tool);

export interface Workload {
  working: ItemOut[]; // started and not waiting for a person; those running right now first
  waiting: ItemOut[]; // wait for a person's answer
  backlog: number;
  status: { label: string; tone: "" | "accent" | "info" };
}

/** What an employee is busy with, from the board. Chat replies aren't tasks and aren't seen here, so
 *  nobody is called idle: only "no tasks in progress". */
export function workload(e: Pick<EmployeeOut, "id" | "active">, board: Board): Workload {
  const mine = (items: ItemOut[]) => items.filter((i) => i.employee_id === e.id);
  const running = (i: ItemOut) => !!i.progress && isRunning(i.progress);
  const working = mine(board.working).sort((a, b) => Number(running(b)) - Number(running(a)));
  const status: Workload["status"] = working.some(running)
    ? { label: "working", tone: "accent" }
    : working.length
      ? { label: "queued", tone: "info" }
      : { label: e.active ? "no tasks in progress" : "inactive", tone: "" };
  return { working, waiting: mine(board.needs_human), backlog: mine(board.backlog).length, status };
}

/** The employee's next scheduled run. */
export const nextRun = (e: Pick<EmployeeOut, "id">, schedules: ScheduleOut[]): ScheduleOut | null =>
  schedules
    .filter((s) => s.employee_id === e.id && s.active && s.next_run_at)
    .sort((a, b) => Date.parse(a.next_run_at!) - Date.parse(b.next_run_at!))[0] ?? null;
