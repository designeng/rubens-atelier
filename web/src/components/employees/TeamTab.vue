<script setup lang="ts">
import { computed, onMounted, ref, watch } from "vue";
import type { ActionOut, Board, ConversationOut, EmployeeOptions, EmployeeOut, InviteOut, ItemOut, ProcessOut, ScheduleOut } from "../../api/types";
import { boardHash, itemHash, useBoardStore } from "../../composables/useBoard";
import { dateTime, mayPropose, nextRun, processText, toolLabel, workload } from "../../employees";
import { attentionBadge, progressSummary } from "../../format";
import { toasts } from "../../toasts";
import ProcessDiagram from "../ProcessDiagram.vue";
import Icon from "../ui/Icon.vue";
import EmployeeForm from "./EmployeeForm.vue";

// One card per employee, always in the same order of parts: what it does now, what it needs from you,
// what comes next, how it is set up.
const props = defineProps<{ options: EmployeeOptions; conversations: ConversationOut[] }>();
const emit = defineEmits<{ error: [text: string]; "new-item": [employee: string]; telegram: [] }>();
const EMPTY: Board = { backlog: [], working: [], needs_human: [], done: [], failed: [] };
const b = useBoardStore();
const form = ref<InstanceType<typeof EmployeeForm>>();
const schedules = ref<ScheduleOut[]>([]);
const actions = ref<ActionOut[]>([]); // those a person has to approve or check
const processes = ref<ProcessOut[]>([]);
const busy = ref(false);
const invite = ref<{ id: string; data: InviteOut } | null>(null);
const message = (e: unknown) => (e instanceof Error ? e.message : String(e));

async function load() {
  const slug = b.slug.value;
  const [plans, pending, unknown, several] = await Promise.all([
    b.api.listSchedules(slug),
    b.api.listActions(slug, { status: "pending", limit: 500 }),
    b.api.listActions(slug, { status: "unknown", limit: 500 }),
    b.api.listProcesses(slug),
  ]);
  schedules.value = plans;
  processes.value = several;
  actions.value = [...unknown, ...pending];
}
// The board polls while the page is visible; the cards follow it.
watch(b.board, () => load().catch((e) => emit("error", message(e))), { immediate: true });

// Without a bot an invite leads nowhere.
const noBot = computed(() => props.options.chat_channels.some((c) => c.name === "telegram" && !c.configured));
const cards = computed(() =>
  [...b.employees.value]
    .sort((x, y) => Number(y.active) - Number(x.active))
    .map((e) => {
      const chats = props.conversations.filter((c) => c.employee === e.slug && c.active);
      return {
        e,
        ...workload(e, b.board.value ?? EMPTY),
        toDecide: actions.value.filter((a) => a.employee === e.slug).length,
        next: nextRun(e, schedules.value),
        chats: chats.length,
        lastChat: chats.map((c) => c.last_message_at ?? "").sort().at(-1) || null,
        proposes: mayPropose(e),
      };
    }),
);

// "Add an employee" elsewhere on the board leads here.
function openAsked() {
  if (!b.newEmployee.value) return;
  b.newEmployee.value = false;
  form.value?.open(null);
}
onMounted(openAsked);
watch(b.newEmployee, openAsked, { flush: "post" });

const toolName = (tool: string) => {
  const [connector, name] = tool.split(".");
  return toolLabel({ connector, tool: name });
};
const href = (i: ItemOut) => itemHash(i.id, "overview", b.slug.value, "employees");
// The human states of the shipped workflows, in words. A step's `_help` says by itself what is wrong.
const STATE_TEXT: Record<string, string> = { accept: "the result is ready to accept", clarify: "has questions" };
const why = (i: ItemOut) => STATE_TEXT[i.state ?? ""] ?? (i.attention ? attentionBadge(i.attention).label : "waits for your answer");

async function guarded(work: () => Promise<unknown>) {
  busy.value = true;
  emit("error", "");
  try {
    await work();
  } catch (e) {
    emit("error", message(e));
  } finally {
    busy.value = false;
  }
}
const setActive = (e: EmployeeOut, active: boolean) =>
  guarded(async () => {
    await b.api.updateEmployee(e.id, { active });
    await b.refresh();
  });
const createInvite = (e: EmployeeOut) =>
  guarded(async () => (invite.value = { id: e.id, data: await b.api.invite(e.id) }));

async function copy(text: string) {
  try {
    await navigator.clipboard.writeText(text);
    toasts.push("Copied", "success");
  } catch {
    emit("error", "The browser didn't allow copying: select the text by hand");
  }
}
</script>

<template>
  <div v-if="!b.board.value" class="team">
    <div v-for="n in 2" :key="n" class="skeleton" style="height: 280px"></div>
  </div>
  <div v-else-if="!cards.length" class="empty">
    <Icon name="users" :size="28" />
    <h2>No employees yet</h2>
    <p>An employee answers questions and prepares documents with its connectors. It changes nothing without your approval.</p>
    <button type="button" class="btn primary" @click="form?.open(null)"><Icon name="plus" /> New employee</button>
  </div>
  <template v-else>
    <div class="row head">
      <span class="muted">{{ cards.length }} {{ cards.length === 1 ? "employee" : "employees" }}</span>
      <span class="spacer"></span>
      <button type="button" class="btn" @click="form?.open(null)"><Icon name="plus" /> New employee</button>
    </div>
    <ul class="team">
      <li v-for="c in cards" :key="c.e.id" class="person" :class="{ off: !c.e.active }">
        <div class="row">
          <h3>{{ c.e.name }}</h3>
          <span class="muted">{{ c.e.role }}</span>
          <span class="spacer"></span>
          <span v-if="!c.e.active && c.working.length" class="chip">inactive</span>
          <span v-if="c.working.length || !c.e.active" class="chip" :class="c.status.tone">{{ c.status.label }}</span>
        </div>

        <section>
          <h4>Now</h4>
          <ul v-if="c.working.length" class="tasks">
            <li v-for="i in c.working" :key="i.id">
              <a class="item-link" :href="href(i)">{{ i.title }}</a>
              <div v-if="i.progress" class="small muted">{{ progressSummary(i.progress, Date.now(), b.isPaused()) }}</div>
            </li>
          </ul>
          <p v-else class="subtle">No tasks in progress.</p>
          <p v-if="c.backlog" class="small muted">{{ c.backlog }} more in the backlog</p>
        </section>

        <section v-if="c.waiting.length || c.toDecide" class="needs">
          <h4>Needs you</h4>
          <ul class="tasks">
            <li v-if="c.toDecide">
              <a :href="boardHash({ project: b.slug.value, view: 'actions' })">{{ c.toDecide }} {{ c.toDecide === 1 ? "action" : "actions" }} to decide</a>
            </li>
            <li v-for="i in c.waiting" :key="i.id">
              <a class="item-link" :href="href(i)">{{ i.title }}</a>
              <div class="small muted">{{ why(i) }}</div>
            </li>
          </ul>
        </section>

        <section v-if="c.next">
          <h4>Next by schedule</h4>
          <p>
            <a :href="boardHash({ project: b.slug.value, view: 'schedules' })">{{ c.next.title }}</a>
            <span class="small muted">, {{ dateTime(c.next.next_run_at) }}</span>
          </p>
        </section>

        <section class="setup">
          <h4>Settings</h4>
          <dl>
            <dt>Model</dt>
            <dd>{{ c.e.model ?? `default${b.models.value ? ` (${b.models.value.default})` : ""}` }}</dd>
            <dt>Connectors</dt>
            <dd>{{ c.e.connectors.join(", ") || "none" }}</dd>
            <dt>Can ask to do</dt>
            <dd>{{ c.proposes.map(toolName).join(", ") || "nothing, it only reads" }}</dd>
            <dt>Chat channels</dt>
            <dd>{{ c.e.chat_channels.join(", ") || "off" }}</dd>
            <dt>Chats</dt>
            <dd>
              {{ c.chats || "none" }}<template v-if="c.lastChat">, last message {{ dateTime(c.lastChat) }}</template>
            </dd>
          </dl>
          <details v-if="c.e.instructions.trim()">
            <summary>Instructions</summary>
            <p class="instructions">{{ c.e.instructions }}</p>
          </details>
        </section>

        <div v-if="invite?.id === c.e.id && c.e.chat_channels.length" class="invite">
          <div class="row">
            <code>{{ invite.data.url ?? invite.data.command }}</code>
            <button type="button" class="btn sm" @click="copy(invite.data.url ?? invite.data.command)">Copy</button>
          </div>
          <p class="small muted">
            Send it to one colleague personally: whoever opens it first gets in. Works once, until {{ dateTime(invite.data.expires_at) }}.
            <template v-if="!invite.data.url">This is a message for the bot. The link appears once the bot has run (<code>make chat</code>).</template>
          </p>
        </div>

        <p v-if="noBot && c.e.chat_channels.length" class="small muted">
          Invites need the Telegram bot. <button type="button" class="btn link" @click="emit('telegram')">Set up the bot</button>
        </p>

        <div class="row foot">
          <button type="button" class="btn sm" :disabled="!c.e.active" @click="emit('new-item', c.e.slug)"><Icon name="plus" :size="14" /> Give a task</button>
          <button type="button" class="btn sm" @click="form?.open(c.e)"><Icon name="pencil" :size="14" /> Edit</button>
          <button
            type="button"
            class="btn sm"
            :disabled="busy || !c.e.active || !c.e.chat_channels.length || noBot"
            :title="
              noBot
                ? 'The Telegram bot isn\'t set up yet'
                : c.e.chat_channels.length
                  ? 'A one-time link to talk to the employee in Telegram'
                  : 'Turn on a chat channel in Edit first'
            "
            @click="createInvite(c.e)"
          >
            <Icon name="message" :size="14" /> Invite
          </button>
          <button
            type="button"
            class="btn sm ghost"
            :disabled="busy"
            :title="c.e.active ? 'New tasks will not start; tasks in progress go on' : 'Takes tasks again'"
            @click="setActive(c.e, !c.e.active)"
          >
            {{ c.e.active ? "Deactivate" : "Activate" }}
          </button>
        </div>
      </li>
    </ul>
    <section v-if="processes.length" class="processes">
      <h3>Processes</h3>
      <p class="small muted">Tasks several employees do in turn.</p>
      <details v-for="p in processes" :key="p.name">
        <summary>{{ processText(p, b.employees.value) }}</summary>
        <p class="small muted">{{ p.description }}</p>
        <ProcessDiagram :diagram="p.diagram" :employees="b.employees.value" />
      </details>
    </section>
  </template>
  <EmployeeForm ref="form" :options="options" />
</template>

<style scoped>
.head {
  margin-bottom: var(--s3);
}
.team {
  list-style: none;
  margin: 0;
  padding: 0;
  display: grid;
  grid-template-columns: repeat(auto-fill, minmax(min(100%, 400px), 1fr));
  gap: var(--s4);
}
.person {
  display: flex;
  flex-direction: column;
  gap: var(--s4);
  padding: var(--s4);
  background: var(--surface);
  border: 1px solid var(--border);
  border-radius: var(--r-lg);
  box-shadow: var(--e1);
}
.person h3 {
  font-size: var(--fs-lg);
}
.off h3 {
  color: var(--text-muted);
}
h4 {
  margin-bottom: var(--s1);
  font-size: var(--fs-sm);
  font-weight: 600;
  color: var(--text-muted);
}
.person p {
  margin: 0;
}
.tasks {
  list-style: none;
  margin: 0;
  padding: 0;
  display: flex;
  flex-direction: column;
  gap: var(--s2);
}
.tasks a {
  overflow-wrap: anywhere;
}
.needs {
  padding: var(--s3);
  border-radius: var(--r-md);
  background: var(--warn-subtle);
}
.needs h4 {
  color: var(--warn);
}
.small {
  font-size: var(--fs-sm);
}
dl {
  display: grid;
  grid-template-columns: max-content minmax(0, 1fr);
  gap: var(--s1) var(--s3);
  margin: 0;
  font-size: var(--fs-md);
}
dt {
  color: var(--text-muted);
}
dd {
  margin: 0;
  overflow-wrap: anywhere;
}
details {
  margin-top: var(--s2);
  font-size: var(--fs-md);
}
summary {
  cursor: pointer;
  color: var(--text-muted);
}
.person .instructions {
  margin-top: var(--s1);
  max-height: 200px;
  overflow-y: auto;
  white-space: pre-wrap;
  overflow-wrap: anywhere;
}
.invite {
  padding: var(--s3);
  border-radius: var(--r-md);
  background: var(--surface-2);
}
.invite code {
  overflow-wrap: anywhere;
}
.processes {
  max-width: 640px;
  margin-top: var(--s5);
  padding: var(--s4);
  background: var(--surface);
  border: 1px solid var(--border);
  border-radius: var(--r-lg);
}
.processes p {
  margin: var(--s1) 0 var(--s3);
}
/* Cards of one row are equally tall: their buttons line up at the bottom. */
.foot {
  margin-top: auto;
}
</style>
