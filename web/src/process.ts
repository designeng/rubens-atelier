import type { Diagram, DiagramEdge, ItemDetail } from "./api/types";

// How a process is drawn: one step per row, a way to the next row straight down, any other way along a lane on
// the right. Worked out apart from ProcessDiagram.vue, which only puts it on the page.

export interface Lane extends DiagramEdge {
  from: number; // rows
  to: number;
  lane: number; // 0 is the nearest to the steps
}

export interface Ways {
  down: (DiagramEdge | null)[]; // by row: the way to the next one
  lanes: Lane[];
  width: number; // lanes needed
}

/** Short ways take the inner lanes, so that longer ones go around them; ways that don't overlap share a lane. */
export function layout(d: Diagram): Ways {
  const row = new Map(d.nodes.map((n, i) => [n.state, i]));
  const down: Ways["down"] = d.nodes.map(() => null);
  const rest: Omit<Lane, "lane">[] = [];
  for (const e of d.edges) {
    const [from, to] = [row.get(e.source), row.get(e.target)];
    if (from === undefined || to === undefined) continue;
    if (to === from + 1) down[from] = e;
    else rest.push({ ...e, from, to });
  }
  const span = (l: { from: number; to: number }) => [Math.min(l.from, l.to), Math.max(l.from, l.to)];
  const length = (l: { from: number; to: number }) => Math.abs(l.from - l.to);
  const lanes: Lane[] = [];
  for (const l of rest.sort((a, b) => length(a) - length(b) || a.from - b.from)) {
    const [top, bottom] = span(l);
    const taken = lanes.filter((o) => span(o)[0] <= bottom && span(o)[1] >= top).map((o) => o.lane);
    lanes.push({ ...l, lane: Math.max(-1, ...taken) + 1 });
  }
  return { down, lanes, width: Math.max(-1, ...lanes.map((l) => l.lane)) + 1 };
}

/** done: its result stands; now: at work or in the queue; you: waits for a person; stopped: the task ended here. */
export type StepStatus = "" | "done" | "now" | "you" | "stopped";
export interface StepState {
  status: StepStatus;
  runs: number;
  cost: number;
}

/** Where a task is in its process, by row. A step the task went back past is to be done again, so it isn't done. */
export function stepStates(d: Diagram, item: Pick<ItemDetail, "state" | "column" | "events" | "runs">): StepState[] {
  const row = new Map<string, number>();
  d.nodes.forEach((n, i) => [n.state, ...n.help.map((h) => h.state)].forEach((s) => row.set(s, i)));
  const rowOf = (state: string | null) => (state === null ? undefined : row.get(state));

  const done = new Set<number>();
  let stopped: number | undefined;
  for (const e of item.events) {
    const [from, to] = [rowOf(e.from_state), rowOf(e.to_state)];
    stopped = undefined;
    if (e.from_state === null || e.to_state === "backlog") done.clear();
    else if (from === undefined) continue;
    else if (to === undefined) stopped = from;
    else if (to > from) done.add(from);
    else d.nodes.forEach((_, i) => i >= to && done.delete(i));
  }

  const here = rowOf(item.state);
  return d.nodes.map((n, i) => {
    const runs = item.runs.filter((r) => r.state === n.state);
    let status: StepStatus = done.has(i) ? "done" : "";
    if (i === here) status = n.kind === "terminal" ? "done" : item.column === "needs_human" ? "you" : "now";
    else if (i === stopped) status = "stopped";
    return { status, runs: runs.length, cost: runs.reduce((sum, r) => sum + (r.cost_usd ?? 0), 0) };
  });
}
