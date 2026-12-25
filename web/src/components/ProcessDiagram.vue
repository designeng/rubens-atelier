<script setup lang="ts">
import { computed, ref } from "vue";
import type { Diagram, DiagramNode, EmployeeOut, ItemDetail } from "../api/types";
import { formatUsd, stateLabel, verdictLabel } from "../format";
import { layout, stepStates, type Lane, type StepStatus } from "../process";
import Icon from "./ui/Icon.vue";

// A process as a flowchart: who does each step and where the task can go back to. With `item`, also where that task is.
const props = defineProps<{ diagram: Diagram; employees: Pick<EmployeeOut, "slug" | "name" | "active">[]; item?: ItemDetail }>();

const ROW = 52;
const GAP = 28;
const LANE = 78;
const ways = computed(() => layout(props.diagram));
const states = computed(() => (props.item ? stepStates(props.diagram, props.item) : null));
const height = computed(() => props.diagram.nodes.length * (ROW + GAP) - GAP);
const gutter = computed(() => ways.value.width * LANE);

const STATUS: Record<StepStatus, { label: string; tone: string }> = {
  "": { label: "", tone: "" },
  done: { label: "done", tone: "ok" },
  now: { label: "now", tone: "accent" },
  you: { label: "needs you", tone: "warn" },
  stopped: { label: "stopped here", tone: "bad" },
};

const person = (slug: string) => props.employees.find((e) => e.slug === slug);
function who(n: DiagramNode): string {
  if (n.employee) return person(n.employee)?.name ?? n.employee;
  return n.kind === "human" ? "You" : "";
}
/** Why the step has nobody to do it. A started task goes on with an employee who was made inactive. */
function absent(n: DiagramNode): string {
  if (!n.employee || props.item?.state) return "";
  const found = person(n.employee);
  return !found ? "not in the project" : found.active ? "" : "inactive";
}
const spent = (i: number): string => {
  const s = states.value?.[i];
  if (!s?.runs) return "";
  return [s.runs > 1 && `${s.runs} runs`, s.cost > 0 && formatUsd(s.cost)].filter(Boolean).join(" · ");
};
const words = (verdicts: string[]) => verdicts.map(verdictLabel).join(", ");

// Lanes that meet at a step leave and enter it at different heights, the outer one farther from the middle.
function line(l: Lane) {
  const shift = Math.min(6 + l.lane * 8, ROW / 2 - 6) * (l.to < l.from ? 1 : -1);
  const y1 = l.from * (ROW + GAP) + ROW / 2 + shift;
  const y2 = l.to * (ROW + GAP) + ROW / 2 - shift;
  const x = l.lane * LANE + 16;
  const r = l.to < l.from ? -6 : 6;
  return {
    path: `M0 ${y1}H${x - 6}Q${x} ${y1} ${x} ${y1 + r}V${y2 - r}Q${x} ${y2} ${x - 6} ${y2}H3`,
    head: `M7 ${y2 - 4}L2 ${y2}L7 ${y2 + 4}`,
    label: { left: `${x + 5}px`, top: `${(y1 + y2) / 2 - 8}px`, maxWidth: `${LANE - 8}px` },
  };
}

const open = ref("");
const chosen = computed(() => props.diagram.nodes.find((n) => n.state === open.value));
const exits = computed(() => props.diagram.edges.filter((e) => e.source === open.value));
</script>

<template>
  <div class="process-diagram">
    <div class="chart" :style="{ height: `${height}px`, paddingRight: `${gutter}px` }">
      <ol>
        <li v-for="(n, i) in diagram.nodes" :key="n.state" :style="{ height: `${ROW}px`, marginBottom: `${GAP}px` }">
          <button
            type="button"
            class="node"
            :class="[n.kind, STATUS[states?.[i].status ?? ''].tone, { absent: absent(n) }]"
            :aria-expanded="open === n.state"
            :aria-current="states && ['now', 'you'].includes(states[i].status) ? 'step' : undefined"
            @click="open = open === n.state ? '' : n.state"
          >
            <span class="text">
              <span class="name">{{ stateLabel(n.state) }}</span>
              <span class="who">{{ [who(n), spent(i)].filter(Boolean).join(" · ") }}</span>
            </span>
            <span v-if="n.help.length" class="asks" title="May stop to ask you, then goes on">
              <Icon name="message" :size="13" /><span class="sr-only">May stop to ask you</span>
            </span>
            <span v-if="absent(n)" class="chip bad">{{ absent(n) }}</span>
            <span v-else-if="states?.[i].status" class="chip" :class="STATUS[states[i].status].tone">{{ STATUS[states[i].status].label }}</span>
          </button>
          <span v-if="ways.down[i]" class="down" aria-hidden="true">
            <svg width="10" :height="GAP"><path :d="`M5 0V${GAP - 2}M1 ${GAP - 7}L5 ${GAP - 2}L9 ${GAP - 7}`" /></svg>
            <span v-if="words(ways.down[i]!.verdicts) !== 'done'">{{ words(ways.down[i]!.verdicts) }}</span>
          </span>
        </li>
      </ol>
      <div v-if="gutter" class="lanes" :style="{ width: `${gutter}px` }" aria-hidden="true">
        <svg :width="gutter" :height="height">
          <g v-for="l in ways.lanes" :key="`${l.source} ${l.target}`">
            <path :d="line(l).path" />
            <path :d="line(l).head" />
          </g>
        </svg>
        <span v-for="l in ways.lanes" :key="`${l.source} ${l.target}`" class="label" :style="line(l).label" :title="words(l.verdicts)">{{
          words(l.verdicts)
        }}</span>
      </div>
    </div>
    <div v-if="chosen" class="about" aria-live="polite">
      <strong>{{ stateLabel(chosen.state) }}</strong>
      <p v-if="chosen.text">{{ chosen.text }}</p>
      <p v-for="h in chosen.help" :key="h.state" class="muted"><Icon name="message" :size="13" /> If it needs you: {{ h.question }}</p>
      <ul v-if="exits.length" class="muted">
        <li v-for="e in exits" :key="e.target">{{ words(e.verdicts) }} → {{ stateLabel(e.target) }}</li>
      </ul>
    </div>
    <p class="hint">Click a step for its task. Retries and stopping aren't drawn.</p>
  </div>
</template>

<style scoped>
.process-diagram {
  container-type: inline-size;
}
.chart {
  position: relative;
  max-width: 560px;
}
ol {
  list-style: none;
  margin: 0;
  padding: 0;
}
ol li {
  position: relative;
}
.node {
  display: flex;
  align-items: center;
  gap: var(--s2);
  width: 100%;
  height: 100%;
  padding: 0 var(--s3);
  text-align: left;
  background: var(--surface);
  border: 1px solid var(--border-strong);
  border-radius: var(--r-md);
}
.node:hover,
.node[aria-expanded="true"] {
  background: var(--surface-hover);
}
.node.human {
  border-style: dashed;
}
.node.terminal {
  border-radius: var(--r-pill);
}
.node.ok {
  border-color: var(--ok);
}
.node.accent {
  border-color: var(--accent);
  box-shadow: 0 0 0 2px var(--accent-subtle);
}
.node.warn {
  border-color: var(--warn);
  box-shadow: 0 0 0 2px var(--warn-subtle);
}
.node.bad,
.node.absent {
  border-color: var(--danger);
}
.text {
  flex: 1;
  min-width: 0;
  display: flex;
  flex-direction: column;
}
.name,
.who {
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}
.name {
  font-weight: 500;
}
.who {
  font-size: var(--fs-sm);
  color: var(--text-muted);
}
.who:empty {
  display: none;
}
.asks {
  display: inline-flex;
  color: var(--text-subtle);
}
.chip {
  flex: none;
}
svg path {
  fill: none;
  stroke: var(--border-strong);
  stroke-width: 1.5;
}
.down {
  position: absolute;
  top: 100%;
  left: 18px;
  display: flex;
  align-items: center;
  gap: var(--s1);
  font-size: var(--fs-xs);
  color: var(--text-muted);
}
.lanes {
  position: absolute;
  top: 0;
  right: 0;
}
.label {
  position: absolute;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
  font-size: var(--fs-xs);
  line-height: 16px;
  color: var(--text-muted);
}
.about {
  margin-top: var(--s3);
  padding: var(--s3);
  font-size: var(--fs-md);
  background: var(--surface-2);
  border-radius: var(--r-md);
}
.about p,
.about ul {
  margin: var(--s1) 0 0;
}
.about ul {
  padding-left: var(--s4);
}
.hint {
  margin: var(--s2) 0 0;
  font-size: var(--fs-sm);
  color: var(--text-subtle);
}
/* A phone: the name of the step matters more than the mark, which its details repeat. */
@container (max-width: 400px) {
  .asks {
    display: none;
  }
  .node {
    padding: 0 var(--s2);
    gap: var(--s1);
  }
}
</style>
