import { describe, expect, it } from "vitest";
import { createClient } from "../api/client";
import { daysText, needsDecision, receiptText, senderList, slugOf, whenText } from "../employees";

describe("virtual employees", () => {
  it("names days and times", () => {
    expect(daysText([6, 5, 4, 3, 2, 1, 0])).toBe("every day");
    expect(daysText([0, 1, 2, 3, 4])).toBe("on weekdays");
    expect(daysText([4, 0])).toBe("Mon, Fri");
    const s = { time: "09:00", weekdays: [0], at: null, timezone: "Europe/Berlin" };
    expect(whenText(s)).toBe("09:00 Mon (Europe/Berlin)");
    expect(whenText({ ...s, at: "2027-01-01T09:00:00Z" })).toContain("once");
  });

  it("reads a list of senders however it was typed", () => {
    expect(senderList(" bob@example.com,\nexample.org;  eve@x.com\n\n")).toEqual(["bob@example.com", "example.org", "eve@x.com"]);
    expect(senderList("  ")).toEqual([]);
  });

  it("asks a person about pending and unknown actions only", () => {
    expect((["pending", "unknown", "approved", "done"] as const).filter((status) => needsDecision({ status }))).toEqual(["pending", "unknown"]);
  });

  it("says what a receipt proves, and when it proves less", () => {
    const r = { source: "response", by: null, ref: "Opportunity/d1", version: "2", exact: true } as const;
    expect(receiptText(r)).toBe("confirmed by the system's answer: Opportunity/d1, version 2");
    expect(receiptText({ ...r, source: "lookup", exact: false })).toContain("may be somebody else's change");
    expect(receiptText({ ...r, source: "person", by: "api: Ann", ref: null, version: null })).toBe("recorded by api: Ann");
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
