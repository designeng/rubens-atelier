// @vitest-environment happy-dom
import { afterEach, describe, expect, it } from "vitest";
import { createApp, nextTick } from "vue";
import type { Diagram, EventOut, ItemDetail, RunOut } from "../api/types";
import ProcessDiagram from "../components/ProcessDiagram.vue";
import { layout, stepStates } from "../process";

const node = (state: string, employee: string | null, kind = "agent", help: string[] = []) => ({
  state, kind, employee, text: `Task of ${state}`, help: help.map((h) => ({ state: h, question: "Answer it" })),
});
const edge = (source: string, target: string, ...verdicts: string[]) => ({ source, target, verdicts });
// workflows/daily_deals.yaml, as app/diagram.py gives it
const deals = {
  nodes: [
    node("analyze", "anna", "agent", ["analyze_help"]),
    node("assess", "igor", "agent", ["assess_help"]),
    node("propose", "anna", "agent", ["propose_help"]),
    node("accept", null, "human"),
    node("done", null, "terminal"),
  ],
  edges: [
    edge("analyze", "assess", "done"), edge("assess", "propose", "done"), edge("propose", "accept", "done"),
    edge("accept", "analyze", "reanalyze"), edge("accept", "propose", "rework"), edge("accept", "done", "accept"),
  ],
} as Diagram;

const item = (state: string | null, column: string, path: string[], runs: Partial<RunOut>[] = []) =>
  ({
    state, column, runs,
    events: path.map((to, i): EventOut => ({ from_state: i ? path[i - 1] : null, to_state: to, verdict: null, actor: "", at: "" })),
  }) as unknown as ItemDetail;
const statuses = (...args: Parameters<typeof item>) => stepStates(deals, item(...args)).map((s) => s.status);

describe("layout", () => {
  it("puts the longer way back around the shorter one", () => {
    const { down, lanes, width } = layout(deals);
    expect(down.map((e) => e?.target ?? null)).toEqual(["assess", "propose", "accept", "done", null]);
    expect(lanes.map((l) => [l.target, l.lane])).toEqual([["propose", 0], ["analyze", 1]]);
    expect(width).toBe(2);
  });

  it("lets ways that don't overlap share a lane, and needs none for a straight line", () => {
    const nodes = ["a", "b", "c", "d"].map((s) => node(s, "x")) as Diagram["nodes"];
    expect(layout({ nodes, edges: [edge("b", "a", "back"), edge("d", "c", "back")] }).width).toBe(1);
    expect(layout({ nodes, edges: [edge("a", "b", "done")] }).width).toBe(0);
  });
});

describe("stepStates", () => {
  it("follows the task", () => {
    expect(statuses(null, "backlog", [])).toEqual(["", "", "", "", ""]);
    expect(statuses("assess", "working", ["analyze", "assess"])).toEqual(["done", "now", "", "", ""]);
    expect(statuses("done", "done", ["analyze", "assess", "propose", "accept", "done"])).toEqual(Array(5).fill("done"));
  });

  it("shows a step's question on the step", () => {
    expect(statuses("assess_help", "needs_human", ["analyze", "assess", "assess_help"])).toEqual(["done", "you", "", "", ""]);
    // its limit of visits is used up: the question comes straight from the step before
    expect(statuses("assess_help", "needs_human", ["analyze", "assess_help"])).toEqual(["done", "you", "", "", ""]);
  });

  it("forgets what is to be done again", () => {
    const path = ["analyze", "assess", "propose", "accept"];
    expect(statuses("propose", "working", [...path, "propose"])).toEqual(["done", "done", "now", "", ""]);
    expect(statuses("analyze", "working", [...path, "analyze"])).toEqual(["now", "", "", "", ""]);
  });

  it("shows where the task ended, until it is started again", () => {
    const path = ["analyze", "assess", "assess_help", "cancelled"];
    expect(statuses("cancelled", "failed", path)).toEqual(["done", "stopped", "", "", ""]);
    expect(statuses(null, "backlog", [...path, "backlog"])).toEqual(["", "", "", "", ""]);
  });

  it("adds up the runs of a step", () => {
    const runs = [{ state: "analyze", cost_usd: 0.1 }, { state: "analyze", cost_usd: 0.2 }, { state: "assess", cost_usd: null }];
    const [analyze, assess] = stepStates(deals, item("assess", "working", ["analyze", "assess"], runs));
    expect([analyze.runs, analyze.cost.toFixed(2), assess.runs, assess.cost]).toEqual([2, "0.30", 1, 0]);
  });
});

describe("ProcessDiagram", () => {
  let unmount = () => {};
  afterEach(() => {
    unmount();
    document.body.innerHTML = "";
  });
  const show = (props: object) => {
    const app = createApp(ProcessDiagram, { diagram: deals, ...props });
    app.mount(document.body.appendChild(document.createElement("div")));
    unmount = () => app.unmount();
    return [...document.querySelectorAll<HTMLButtonElement>(".node")];
  };
  const anna = { slug: "anna", name: "Anna", active: true };

  it("says who is missing or inactive before the start", () => {
    expect(show({ employees: [anna] })[1].textContent).toContain("not in the project");
    unmount();
    document.body.innerHTML = "";
    const nodes = show({ employees: [anna, { slug: "igor", name: "Igor", active: false }] });
    expect(nodes[1].textContent).toContain("inactive");
    expect(nodes[0].textContent).toContain("Anna");
    expect(nodes[3].textContent).toContain("You");
  });

  it("marks the current step and shows a step's task on a click", async () => {
    const nodes = show({ employees: [anna], item: item("assess", "working", ["analyze", "assess"]) });
    expect(nodes.map((n) => n.getAttribute("aria-current"))).toEqual([null, "step", null, null, null]);
    nodes[3].click();
    await nextTick();
    const about = document.querySelector(".about")!.textContent!;
    expect(about).toContain("Task of accept");
    expect(about).toContain("rework → Proposing changes");
    nodes[3].click();
    await nextTick();
    expect(document.querySelector(".about")).toBeNull();
  });
});
