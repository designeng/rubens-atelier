import type { ActionOut, ActionStatus, ScheduleOut } from "./api/types";

// What the Virtual employees dialog shows, worked out apart from its components.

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

/** Whether a person has to do something about the action. */
export const needsDecision = (a: Pick<ActionOut, "status">): boolean => a.status === "pending" || a.status === "unknown";

export const WEEKDAYS = ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"];

export function daysText(days: number[]): string {
  const sorted = [...days].sort((a, b) => a - b).join("");
  if (sorted === "0123456") return "every day";
  if (sorted === "01234") return "on weekdays";
  return [...days].sort((a, b) => a - b).map((d) => WEEKDAYS[d]).join(", ");
}

export function whenText(s: Pick<ScheduleOut, "time" | "weekdays" | "at" | "timezone">): string {
  return s.at ? `once, ${dateTime(s.at)}` : `${s.time} ${daysText(s.weekdays)} (${s.timezone})`;
}

export const dateTime = (iso: string | null): string =>
  iso ? new Date(iso).toLocaleString([], { dateStyle: "medium", timeStyle: "short" }) : "";

/** "Anna K." -> "anna-k"; a name without latin letters gives "" and the person types a slug. */
export const slugOf = (name: string): string =>
  name.toLowerCase().normalize("NFKD").replace(/[^a-z0-9]+/g, "-").replace(/^-+|-+$/g, "").slice(0, 64);
