import { describe, expect, it } from "vitest";
import type { ArtifactOut } from "../api/types";
import { decisionContext } from "../decisions";
import { fieldLabel, keepPlaces, toolLabel } from "../employees";

const art = (name: string, content = name) => ({ id: name, run_id: null, name, content, created_at: "" }) as ArtifactOut;

describe("decisionContext", () => {
  it("shows the questions of a request that waits for an answer", () => {
    const got = decisionContext({ options: ["answered", "abandon"] }, [art("planner")], { kind: "questions", text: "- Which?" });
    expect(got).toEqual({ title: "Questions", text: "- Which?" });
  });
  it("shows the latest output, skipping comments and the harness's notes", () => {
    const list = [art("planner", "Too big: split it"), art("harness_issues"), art("human:comment:1")];
    expect(decisionContext({ options: ["retry"] }, list, { kind: "too_big", text: "" })).toEqual({
      title: "From the planner",
      text: "Too big: split it",
    });
  });
  it("names an employee's work the result, even with open questions in it", () => {
    const got = decisionContext({ options: ["accept", "rework"] }, [art("employee", "Drafted.")], { kind: "questions", text: "?" });
    expect(got).toEqual({ title: "Result", text: "Drafted." });
  });
  it("shows nothing when the latest thing is an error, which has its own place", () => {
    expect(decisionContext({ options: ["retry"] }, [art("planner"), art("error")], null)).toBeNull();
  });
});

describe("action words", () => {
  it("names known tools and fields, and leaves the others as they are", () => {
    const reply = { connector: "mail", tool: "reply" };
    expect([toolLabel(reply), fieldLabel(reply, "to"), fieldLabel(reply, "bcc")]).toEqual(["Reply to a letter", "To", "bcc"]);
    expect(toolLabel({ connector: "acme", tool: "ship" })).toBe("acme.ship");
    expect(fieldLabel({ connector: "acme", tool: "ship" }, "to")).toBe("to");
    expect(fieldLabel(reply, "constructor")).toBe("constructor");
  });
});

describe("keepPlaces", () => {
  const a = (id: string, status = "pending") => ({ id, status }) as never;
  it("keeps a decided card where it was, with its new status, and adds new ones at the end", () => {
    const got = keepPlaces([a("1"), a("2")], [a("3"), a("2")], [a("1", "done")]);
    expect(got).toEqual([a("1", "done"), a("2"), a("3")]);
  });
});
