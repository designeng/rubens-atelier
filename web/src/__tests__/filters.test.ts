import { describe, expect, it } from "vitest";
import type { Board, ItemOut } from "../api/types";
import { AGENTS, filterBoard, matches, NO_FILTER } from "../filters";

const item = (title: string, more: Partial<ItemOut> = {}) =>
  ({ title, issue: null, priority: 0, employee_id: null, attention: null, ...more }) as ItemOut;

describe("board filter", () => {
  it("finds by part of a title or by issue number", () => {
    const i = item("Fix invoice export", { issue: 77 });
    expect(["INVOICE", "#77", "77"].map((text) => matches(i, { ...NO_FILTER, text }))).toEqual([true, true, true]);
    expect(matches(i, { ...NO_FILTER, text: "7" })).toBe(false);
  });
  it("narrows by reason, by who does it and by urgency", () => {
    const asked = item("a", { attention: { kind: "questions", text: "?" }, priority: 10 });
    const annas = item("b", { employee_id: "e1" });
    expect(matches(asked, { ...NO_FILTER, reason: "QUESTION", urgency: "10", who: AGENTS })).toBe(true);
    expect(matches(annas, { ...NO_FILTER, who: AGENTS })).toBe(false);
    expect(matches(annas, { ...NO_FILTER, who: "e1" })).toBe(true);
    expect(matches(annas, { ...NO_FILTER, reason: "QUESTION" })).toBe(false);
  });
  it("leaves the board itself when nothing is set", () => {
    const board = { backlog: [item("a")], working: [], needs_human: [], done: [], failed: [] } as Board;
    expect(filterBoard(board, NO_FILTER)).toBe(board);
    expect(filterBoard(board, { ...NO_FILTER, text: "zzz" }).backlog).toEqual([]);
  });
});
