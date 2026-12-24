import { describe, expect, it } from "vitest";
import { createClient } from "../api/client";
import type { ActionOut, ActionStatus, Board, ItemOut, ScheduleOut } from "../api/types";
import { daysText, mayPropose, needsDecision, nextRun, receiptText, senderList, slugOf, unsettledActions, whenText, workload } from "../employees";

describe("virtual employees", () => {
  it("names days and times", () => {
    expect(daysText([6, 5, 4, 3, 2, 1, 0])).toBe("every day");
    expect(daysText([0, 1, 2, 3, 4])).toBe("on weekdays");
    expect(daysText([4, 0])).toBe("Mon, Fri");
    const s = { time: "09:00", weekdays: [0], at: null, on_mail: false, timezone: "Europe/Berlin" };
    expect(whenText(s)).toBe("09:00 Mon (Europe/Berlin)");
    expect(whenText({ ...s, at: "2027-01-01T09:00:00Z" })).toContain("once");
    expect(whenText({ ...s, on_mail: true })).toBe("on new mail");
  });

  it("reads a list of senders however it was typed", () => {
    expect(senderList(" bob@example.com,\nexample.org;  eve@x.com\n\n")).toEqual(["bob@example.com", "example.org", "eve@x.com"]);
    expect(senderList("  ")).toEqual([]);
  });

  it("asks a person about pending and unknown actions only", () => {
    expect((["pending", "unknown", "approved", "done"] as const).filter((status) => needsDecision({ status }))).toEqual(["pending", "unknown"]);
  });

  it("finds the actions of a task that accepting it would leave undecided", () => {
    const a = (id: string, item_id: string | null, status: ActionStatus) => ({ id, item_id, status }) as ActionOut;
    const all = [a("1", "t", "pending"), a("2", "t", "done"), a("3", "other", "pending"), a("4", "t", "unknown"), a("5", null, "pending")];
    expect(unsettledActions("t", all).map((x) => x.id)).toEqual(["1", "4"]);
  });

  it("says what a receipt proves, and when it proves less", () => {
    const r = { source: "response", by: null, ref: "Opportunity/d1", version: "2", exact: true } as const;
    expect(receiptText(r)).toBe("confirmed by the system's answer: Opportunity/d1, version 2");
    expect(receiptText({ ...r, source: "lookup", exact: false })).toContain("may be somebody else's change");
    expect(receiptText({ ...r, source: "person", by: "api: Ann", ref: null, version: null })).toBe("recorded by api: Ann");
  });

  it("tells what an employee is busy with", () => {
    const task = (id: string, employee_id: string | null, status?: string) =>
      ({ id, employee_id, progress: status ? { kind: "agent", step: "work", status, task_id: "t" } : null }) as unknown as ItemOut;
    const board = {
      backlog: [task("b", "e1")],
      working: [task("q", "e1", "queued"), task("r", "e1", "running"), task("other", "e2", "queued"), task("code", null, "running")],
      needs_human: [task("n", "e1")],
      done: [],
      failed: [],
    } as Board;
    const busy = workload({ id: "e1", active: true }, board);
    expect(busy.working.map((i) => i.id)).toEqual(["r", "q"]);
    expect(busy.waiting.map((i) => i.id)).toEqual(["n"]);
    expect([busy.backlog, busy.status.label]).toEqual([1, "working"]);
    expect(workload({ id: "e2", active: true }, board).status.label).toBe("queued");
    expect(workload({ id: "e3", active: true }, board).status.label).toBe("no tasks in progress");
    expect(workload({ id: "e3", active: false }, board).status.label).toBe("inactive");
  });

  it("finds the next scheduled run and what may be proposed", () => {
    const plan = (id: string, next_run_at: string | null, active = true) => ({ id, employee_id: "e1", active, next_run_at }) as ScheduleOut;
    const plans = [plan("late", "2027-01-02T00:00:00Z"), plan("soon", "2027-01-01T00:00:00Z"), plan("off", "2026-01-01T00:00:00Z", false), plan("over", null)];
    expect(nextRun({ id: "e1" }, plans)?.id).toBe("soon");
    expect(nextRun({ id: "e2" }, plans)).toBeNull();
    expect(mayPropose({ permissions: { "mail.reply": "approve", "crm.update": "deny" } })).toEqual(["mail.reply"]);
  });

  it("suggests a slug the API accepts, or none", () => {
    expect(slugOf("Anna K.")).toBe("anna-k");
    expect(slugOf("Анна")).toBe("");
  });

  it("approves with the digest of the card that was shown", async () => {
    const calls: { url: string; body: unknown }[] = [];
    const impl = (async (url: string, init: RequestInit) => {
      calls.push({ url, body: init.body && JSON.parse(String(init.body)) });
      return new Response("{}", { headers: { "content-type": "application/json", "x-pending-actions": "2" } });
    }) as unknown as typeof fetch;
    const api = createClient(() => "t", impl);
    await api.approveAction("a/1", "d1g", "Ann");
    await api.listActions("office", { status: "pending", limit: 5 });
    expect(calls).toEqual([
      { url: "/actions/a%2F1/approve", body: { digest: "d1g", by: "Ann" } },
      { url: "/projects/office/actions?status=pending&limit=5", body: undefined },
    ]);
    expect((await api.getBoard("office", 5)).pendingActions).toBe(2);
  });
});
