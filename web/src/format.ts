import type { Attention, Column, EventOut, ItemOut, Progress, RunOut, Todo } from "./api/types";

export function elapsed(iso: string | null | undefined, now = Date.now()): string {
  if (!iso) return "";
  const s = Math.max(0, Math.floor((now - new Date(iso).getTime()) / 1000));
  if (s < 60) return `${s}s`;
  if (s < 3600) return `${Math.floor(s / 60)}m ${s % 60}s`;
  return `${Math.floor(s / 3600)}h ${Math.floor((s % 3600) / 60)}m`;
}

// 17312 -> "17.3k tokens"; the size of an agent's context.
export function formatTokens(n: number): string {
  return n < 1000 ? `${n} tokens` : `${(n / 1000).toFixed(1)}k tokens`;
}

// 5_520_000 -> "5.5M", 84_000 -> "84k": a compact token count.
export function compactTokens(n: number): string {
  if (n >= 1e6) return `${(n / 1e6).toFixed(1)}M`;
  if (n >= 1e3) return `${Math.round(n / 1e3)}k`;
  return `${n}`;
}

// A run's token usage in one line, e.g. "context 84k · read 2.1M · write 120k · out 30k · 5 failed tool calls";
// null for a run that recorded none (still running, or from before usage was kept).
export function runUsage(r: RunOut): string | null {
  const parts: string[] = [];
  if (r.context_tokens != null) parts.push(`context ${compactTokens(r.context_tokens)}`);
  if (r.cache_read_tokens != null) parts.push(`read ${compactTokens(r.cache_read_tokens)}`);
  if (r.cache_write_tokens) parts.push(`write ${compactTokens(r.cache_write_tokens)}`);
  if (r.input_tokens) parts.push(`in ${compactTokens(r.input_tokens)}`);
  if (r.output_tokens != null) parts.push(`out ${compactTokens(r.output_tokens)}`);
  if (r.failed_tools) parts.push(`${r.failed_tools} failed tool call${r.failed_tools === 1 ? "" : "s"}`);
  return parts.length ? parts.join(" · ") : null;
}

// State and action names are the API's; the shipped workflows' ones are shown in words, a custom
// workflow's own as they are.
const STATE_LABELS: Record<string, string> = {
  plan: "Planning",
  clarify: "Has questions",
  implement: "Implementing",
  sync_base: "Updating from base",
  resolve_conflicts: "Resolving conflicts",
  review: "In review",
  publish: "Opening the PR",
  open_pr: "Opening the PR",
  ci: "CI checks",
  merge: "Merging",
  awaiting_merge: "PR ready to merge",
  reflect: "Wrapping up",
  lessons: "Saving lessons",
  work: "Working",
  accept: "To accept",
  analyze: "Analysing",
  assess: "Assessing the risk",
  propose: "Proposing changes",
  analyze_help: "Analysis needs you",
  assess_help: "Assessment needs you",
  propose_help: "Proposals need you",
  needs_human: "Stuck",
  done: "Done",
  failed: "Failed",
  cancelled: "Cancelled",
};
export const stateLabel = (state: string): string => (Object.hasOwn(STATE_LABELS, state) ? STATE_LABELS[state] : state);
export const verdictLabel = (verdict: string): string => verdict.replace(/_/g, " ");

// p: the item's `progress` from the API (only set while the item is in the working column);
// paused: the scheduler's queue is paused, so a queued step waits for the operator, not a slot.
export function progressSummary(p: Progress, now = Date.now(), paused = false): string {
  if (p.kind === "check") return `waiting for ${stateLabel(p.step)}`;
  if (p.kind === "action") return stateLabel(p.step) === p.step ? `running ${p.step}` : stateLabel(p.step);
  if (!p.task_id) {
    if (p.dispatched) return `${p.step} · waiting to start`;
    if (!p.queued) return `${p.step} · starting`;
    return paused ? `${p.step} · queued, the queue is paused` : `${p.step} · waiting for a free agent slot`;
  }
  if (p.status === "queued") return `${p.step} · waiting to start`;
  const todos = p.todos ? `todos ${p.todos.filter((t) => t.status === "completed").length}/${p.todos.length}` : null;
  const context = p.context_tokens != null ? `context ${formatTokens(p.context_tokens)}` : null;
  return [p.step, p.turn != null ? `turn ${p.turn}/${p.max_turns}` : null, context, todos, elapsed(p.started_at, now)]
    .filter(Boolean)
    .join(" · ");
}

// Whether the step is doing work right now (the card's spinner), not waiting for a slot, worker or CI.
export function isRunning(p: Progress): boolean {
  return p.kind === "action" || (p.kind === "agent" && p.status === "running");
}

// An agent step in the scheduler's queue: the operator may start it now (POST /items/{id}/run-now).
export const canRunNow = (p: Progress): boolean => p.kind === "agent" && !!p.queued && !p.task_id;

/** "owner/name" out of whatever was pasted from GitHub; anything else as typed. */
export function repoFromInput(text: string): string {
  const url = /^(?:(?:https?:\/\/)?(?:www\.)?github\.com\/|(?:ssh:\/\/)?git@github\.com[:/])([\w.-]+)\/([\w.-]+?)(?:\.git)?(?:[/?#].*)?$/i;
  const found = url.exec(text.trim());
  return found ? `${found[1]}/${found[2]}` : text.trim();
}

/** The API names an unfinished blocker "Title (id)", or by the id alone if it is gone. */
export function blockerRef(text: string): { id: string | null; title: string } {
  const found = /^(.*) \(([0-9a-f]{32})\)$/s.exec(text);
  return found ? { id: found[2], title: found[1] } : { id: null, title: text };
}
export const blockerTitles = (blocked: string[]): string => blocked.map((b) => blockerRef(b).title).join(", ");

// What a person may do with a story, by the column it is in; the server enforces the same.
export const canCancel = (col: Column): boolean => col === "backlog" || col === "working" || col === "needs_human";
export const canDelete = (col: Column): boolean => col === "backlog" || col === "failed";

// What stopping a story throws away, as a question to ask first; null when nothing is lost: no agent runs, no money spent.
export function stopWarning(item: Pick<ItemOut, "title" | "progress" | "spent_usd">): string | null {
  const running = !!item.progress && (!!item.progress.task_id || isRunning(item.progress));
  if (!running && !(item.spent_usd > 0)) return null;
  const lost = [
    running && "The step running now is stopped and its result is lost.",
    item.spent_usd > 0 && `${formatUsd(item.spent_usd)} is already spent on it.`,
    "You can put it back in the backlog, but it starts again from the first step.",
  ];
  return `Stop “${item.title}”?\n\n${lost.filter(Boolean).join("\n")}`;
}

// 1536 -> "1.5 KB"; the size of a workspace on disk.
export function formatBytes(n: number): string {
  const units = ["B", "KB", "MB", "GB", "TB"];
  let i = 0;
  while (n >= 1024 && i < units.length - 1) {
    n /= 1024;
    i++;
  }
  return `${i === 0 || n >= 10 ? Math.round(n) : n.toFixed(1)} ${units[i]}`;
}

// 1.5 -> "$1.50"
/** A budget field's value for the API; empty means no limit. Vue makes a number of what is typed into type="number". */
export const budgetValue = (field: string | number): number | null => (String(field).trim() === "" ? null : Number(field));

export const formatUsd = (n: number): string => `$${n.toFixed(2)}`;

// "$1.25 / $5.00" with a limit, "$1.25" without; null when nothing is spent and nothing is limited.
export function spendText(spent: number, budget: number | null | undefined): string | null {
  if (budget == null) return spent > 0 ? formatUsd(spent) : null;
  return `${formatUsd(spent)} / ${formatUsd(budget)}`;
}

// The limit is used up: no new agent run starts until it is raised.
export const overBudget = (spent: number, budget: number | null | undefined): boolean =>
  budget != null && spent >= budget;

export type Tone = "ok" | "bad" | "warn" | "info" | "muted";

const BADGES: Record<string, [string, Tone]> = {
  pr: ["PR", "ok"],
  done: ["RESULT READY", "ok"], // an employee's task, waiting to be accepted
  error: ["ERROR", "bad"],
  questions: ["QUESTION", "info"],
  needs_clarification: ["QUESTION", "info"],
  needs_human: ["ESCALATED", "warn"],
  too_big: ["TOO BIG", "warn"],
  timeout: ["TIMEOUT", "warn"],
  exhausted: ["LOOP LIMIT", "bad"],
};

// The label on a needs_human card; an unknown verdict from a custom workflow is shown as is.
export function attentionBadge(a: Attention): { label: string; tone: Tone } {
  const [label, tone] = BADGES[a.kind] ?? [a.kind.replace(/_/g, " ").toUpperCase(), "muted"];
  return { label, tone };
}

// Share of the turn budget used, for the bar under the progress line; null before the first turn.
export function turnPercent(p: Progress): number | null {
  if (p.turn == null || !p.max_turns) return null;
  return Math.min(100, Math.round((100 * p.turn) / p.max_turns));
}

export function todoMark(status: Todo["status"]): string {
  return status === "completed" ? "☑" : status === "in_progress" ? "▸" : "☐";
}

// Why a step ran again: for every run after the first of its step, the transition that sent the
// story back into it ("sync_base: conflict", "review: changes_requested"), keyed by run id.
export function rerunReasons(runs: RunOut[], events: EventOut[]): Map<string, string> {
  const reasons = new Map<string, string>();
  const seen = new Set<string>();
  for (const r of runs) {
    if (seen.has(r.state)) {
      const started = Date.parse(r.created_at);
      const entered = events.filter((e) => e.to_state === r.state && Date.parse(e.at) <= started).at(-1);
      if (entered?.from_state) reasons.set(r.id, [stateLabel(entered.from_state), entered.verdict && verdictLabel(entered.verdict)].filter(Boolean).join(": "));
    }
    seen.add(r.state);
  }
  return reasons;
}
