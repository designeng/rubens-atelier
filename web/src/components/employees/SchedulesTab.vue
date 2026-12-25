<script setup lang="ts">
import { computed, onMounted, ref, watch } from "vue";
import type { ConversationOut, EmployeeOut, ProcessOut, ScheduleOut } from "../../api/types";
import { itemHash, useBoardStore } from "../../composables/useBoard";
import { changedFields, draftKey, drafts } from "../../drafts";
import { assignee, dateTime, processText, processValue, WEEKDAYS, whenText } from "../../employees";
import { useFormErrors } from "../../formErrors";
import ProcessDiagram from "../ProcessDiagram.vue";
import Field from "../ui/Field.vue";
import Icon from "../ui/Icon.vue";

const props = defineProps<{ employees: EmployeeOut[]; conversations: ConversationOut[] }>();
const emit = defineEmits<{ error: [text: string] }>();
const b = useBoardStore();
const schedules = ref<ScheduleOut[]>([]);
const processes = ref<ProcessOut[]>([]);
const loaded = ref(false);
const busy = ref(false);
const formOpen = ref(false);
const { err, fields: wrong, reset, onEdit, show, fail } = useFormErrors({ title: "schTitle", time: "schTime", at: "schAt", budget_usd: "schBudget" });

const employee = ref(""); // slug, or a process (see assignee)
const process = computed(() => processes.value.find((p) => processValue(p.name) === employee.value));
const title = ref("");
const body = ref("");
const kind = ref<"repeat" | "once" | "mail">("repeat");
const time = ref("09:00");
const days = ref([0, 1, 2, 3, 4]);
const at = ref("");
const target = ref(""); // conversation id, "" = a task on the board
const budget = ref(1);
const here = Intl.DateTimeFormat().resolvedOptions().timeZone || "UTC";
const zone = ref(here); // an edited schedule keeps its own
const editing = ref(""); // id of the schedule in the form, "" = a new one
const edited = computed(() => schedules.value.find((s) => s.id === editing.value));

const active = computed(() => props.employees.filter((e) => e.active));
const chats = computed(() => {
  const channels: string[] = props.employees.find((e) => e.slug === employee.value)?.chat_channels ?? [];
  return props.conversations.filter((c) => c.active && c.employee === employee.value && channels.includes(c.channel));
});
const nameOf = (id: string) => props.employees.find((e) => e.id === id)?.name ?? "";
const chatOf = (id: string) => props.conversations.find((c) => c.id === id)?.contact ?? "a colleague";
const message = (e: unknown) => (e instanceof Error ? e.message : String(e));
const hasMail = computed(() => !!active.value.find((e) => e.slug === employee.value)?.connectors.includes("mail"));
// Picked by hand, not restored from a draft: the chat and the mailbox belong to the previous employee.
function onEmployee() {
  target.value = "";
  if (kind.value === "mail" && !hasMail.value) kind.value = "repeat";
}

// The open form is kept in the browser until the schedule is added or discarded: another tab unmounts it.
const fields = { editing, zone, employee, title, body, kind, time, days, at, target, budget };
type Form = { [K in keyof typeof fields]: (typeof fields)[K]["value"] };
const form = computed(() => Object.fromEntries(Object.entries(fields).map(([k, f]) => [k, f.value])) as Form);
const base = ref<Form>({ ...form.value });
const key = draftKey.schedule(b.slug.value);
const dirty = computed(() => formOpen.value && !!changedFields(form.value, base.value));
watch(form, (now) => {
  // An edit is compared with what it started from, so that goes along.
  if (formOpen.value) drafts.set(key, dirty.value ? { ...now, ...(now.editing && { base: base.value }) } : null);
});
function fill(values: Form) {
  for (const k of Object.keys(fields) as (keyof Form)[]) (fields[k] as { value: unknown }).value = values[k];
}
const kept = drafts.get<Form & { base?: Form }>(key);
if (kept) {
  const { base: started, ...values } = kept;
  fill({ ...form.value, ...values });
  if (started) base.value = started;
  formOpen.value = true;
}
function closeForm() {
  drafts.clear(key);
  formOpen.value = false;
}

async function guarded(work: () => Promise<unknown>) {
  busy.value = true;
  emit("error", "");
  try {
    await work();
    schedules.value = await b.api.listSchedules(b.slug.value);
    loaded.value = true;
  } catch (e) {
    emit("error", message(e));
  } finally {
    busy.value = false;
  }
}
onMounted(() => guarded(async () => void (processes.value = await b.api.listProcesses(b.slug.value))));

function add() {
  reset();
  if (dirty.value && !confirm("Discard the changes in the open form?")) return;
  drafts.clear(key);
  editing.value = "";
  zone.value = here;
  employee.value = active.value[0]?.slug ?? "";
  title.value = body.value = at.value = "";
  kind.value = "repeat";
  time.value = "09:00";
  days.value = [0, 1, 2, 3, 4];
  target.value = "";
  budget.value = 1;
  onEmployee();
  base.value = { ...form.value };
  formOpen.value = true;
}

// "2030-01-05T09:30", the browser's own time, as a datetime-local input wants it.
function localTime(iso: string): string {
  const d = new Date(iso);
  return new Date(d.getTime() - d.getTimezoneOffset() * 60_000).toISOString().slice(0, 16);
}

function edit(s: ScheduleOut) {
  if (dirty.value && !confirm("Discard the changes in the open form?")) return;
  drafts.clear(key);
  reset();
  formOpen.value = false; // no draft of a half-filled form
  editing.value = s.id;
  zone.value = s.timezone;
  employee.value = s.workflow ? processValue(s.workflow) : (props.employees.find((e) => e.id === s.employee_id)?.slug ?? "");
  title.value = s.title;
  body.value = s.body;
  kind.value = s.on_mail ? "mail" : s.at ? "once" : "repeat";
  time.value = s.time ?? "09:00";
  days.value = [...s.weekdays];
  at.value = s.at ? localTime(s.at) : "";
  target.value = s.conversation_id ?? "";
  budget.value = s.budget_usd;
  base.value = { ...form.value };
  formOpen.value = true;
}

// Only what changed is sent: a new time plans the next run afresh, which a new title must not do.
function changes() {
  const changed = changedFields(form.value, base.value) ?? {};
  const when = ["kind", "time", "days", "at"].some((k) => k in changed);
  return {
    ...("title" in changed && { title: title.value.trim() }),
    ...("body" in changed && { body: body.value }),
    ...("budget" in changed && { budget_usd: budget.value }),
    ...(when && kind.value === "repeat" && { time: time.value, weekdays: days.value, timezone: zone.value }),
    ...(when && kind.value === "once" && { at: new Date(at.value).toISOString() }),
    // A single run that is over comes back with its new moment.
    ...(when && kind.value === "once" && edited.value && !edited.value.active && edited.value.last_run_at && { active: true }),
  };
}

async function save() {
  reset();
  if (!title.value.trim()) return show({ title: "Title: fill this in." });
  if (kind.value === "repeat" && !days.value.length) return (err.value = "Pick at least one day.");
  if (kind.value === "once" && !at.value) return show({ at: "When: fill this in." });
  busy.value = true;
  try {
    if (editing.value) await b.api.updateSchedule(editing.value, changes());
    else
      await b.api.createSchedule(b.slug.value, {
        ...assignee(employee.value),
        title: title.value.trim(),
        body: body.value,
        timezone: zone.value,
        conversation_id: target.value || null,
        budget_usd: budget.value,
        ...(kind.value === "mail"
          ? { on_mail: true }
          : kind.value === "repeat"
            ? { time: time.value, weekdays: days.value }
            : { at: new Date(at.value).toISOString() }),
      });
  } catch (e) {
    busy.value = false;
    return fail(e);
  }
  closeForm();
  await guarded(async () => {});
}

const setActive = (s: ScheduleOut, on: boolean) => guarded(() => b.api.setScheduleActive(s.id, on));
function remove(s: ScheduleOut) {
  if (confirm(`Delete the schedule "${s.title}"? Tasks it has made stay.`)) return guarded(() => b.api.deleteSchedule(s.id));
}
</script>

<template>
  <ul class="schedules">
    <li v-for="s in schedules" :key="s.id">
      <div class="row">
        <b>{{ s.title }}</b>
        <span v-if="!s.active" class="chip">{{ s.at && s.last_run_at ? "over" : "paused" }}</span>
        <span class="spacer"></span>
        <button v-if="s.active || !s.at" type="button" class="btn sm" :disabled="busy" @click="setActive(s, !s.active)">
          <Icon :name="s.active ? 'pause' : 'play'" :size="14" /> {{ s.active ? "Pause" : "Resume" }}
        </button>
        <button type="button" class="icon-btn ghost sm" :disabled="busy" aria-label="Edit" title="Edit" @click="edit(s)">
          <Icon name="pencil" :size="14" />
        </button>
        <button type="button" class="icon-btn ghost sm" :disabled="busy" aria-label="Delete" title="Delete" @click="remove(s)">
          <Icon name="trash" :size="14" />
        </button>
      </div>
      <div class="muted small">
        {{ s.workflow ?? nameOf(s.employee_id) }}: {{ whenText(s) }},
        {{ s.conversation_id ? `answers ${chatOf(s.conversation_id)} in the chat` : "a task on the board" }}, up to ${{ s.budget_usd }} a run
      </div>
      <div class="small">
        <span v-if="s.next_run_at">Next: {{ dateTime(s.next_run_at) }}. </span>
        <span v-if="s.last_run_at">
          Last: {{ dateTime(s.last_run_at) }}<template v-if="s.last_item_id">
            (<a class="item-link" :href="itemHash(s.last_item_id, 'overview', b.slug.value, b.view.value)">task</a>)</template
          >.
        </span>
        <span v-if="s.last_note" class="skipped">Skipped: {{ s.last_note }}.</span>
      </div>
    </li>
    <li v-if="loaded && !schedules.length" class="subtle none">No schedules. For example: a digest of new requests every morning.</li>
  </ul>

  <button v-if="!formOpen" type="button" class="btn primary" :disabled="!active.length" @click="add"><Icon name="plus" /> New schedule</button>
  <form v-else novalidate @submit.prevent="save" @input="onEdit" @change="onEdit">
    <h3 class="section-title">{{ editing ? "Edit schedule" : "New schedule" }}</h3>
    <Field label="Title" for="schTitle" :error="wrong.title">
      <input id="schTitle" v-model="title" maxlength="280" required :aria-invalid="!!wrong.title" />
    </Field>
    <Field label="What to do" for="schBody" hint="As in a task: what to look at and what to write.">
      <textarea id="schBody" v-model="body" rows="4" maxlength="20000" aria-describedby="schBody-hint"></textarea>
    </Field>
    <div class="field-row">
      <Field label="Employee" for="schEmployee">
        <select id="schEmployee" v-model="employee" required :disabled="!!editing" @change="onEmployee">
          <option v-for="e in active" :key="e.id" :value="e.slug">{{ e.name }}</option>
          <optgroup v-if="processes.length" label="Several, in turn">
            <option v-for="p in processes" :key="p.name" :value="processValue(p.name)" :disabled="!!p.problem" :title="p.description">
              {{ processText(p, employees) }}
            </option>
          </optgroup>
        </select>
      </Field>
      <Field label="Result goes to" for="schTarget">
        <select id="schTarget" v-model="target" :disabled="!!editing">
          <option value="">A task on the board</option>
          <option v-for="c in chats" :key="c.id" :value="c.id">The chat with {{ c.contact }}</option>
        </select>
      </Field>
    </div>
    <ProcessDiagram v-if="process" :key="process.name" class="process" :diagram="process.diagram" :employees="employees" />
    <div class="row when" role="radiogroup" aria-label="When to run">
      <label class="check"><input v-model="kind" type="radio" value="repeat" /> Regularly</label>
      <label class="check"><input v-model="kind" type="radio" value="once" /> Once</label>
      <label v-if="hasMail && (!editing || edited?.on_mail)" class="check"><input v-model="kind" type="radio" value="mail" /> On new mail</label>
    </div>
    <p v-if="kind === 'mail'" class="muted small">
      The mailbox is checked without a model. A run starts only for letters the employee's mailbox rules let in.
    </p>
    <template v-else-if="kind === 'repeat'">
      <div class="row days">
        <label v-for="(d, i) in WEEKDAYS" :key="d" class="check"><input v-model="days" type="checkbox" :value="i" /> {{ d }}</label>
      </div>
      <Field label="Time" for="schTime" :hint="`In ${zone}.`" :error="wrong.time">
        <input id="schTime" v-model="time" type="time" required aria-describedby="schTime-hint" />
      </Field>
    </template>
    <Field v-else label="When" for="schAt" :hint="`In ${here}.`" :error="wrong.at">
      <input id="schAt" v-model="at" type="datetime-local" required aria-describedby="schAt-hint" />
    </Field>
    <Field label="Budget of one run, $" for="schBudget" :error="wrong.budget_usd">
      <input id="schBudget" v-model.number="budget" type="number" min="0.01" step="any" required />
    </Field>
    <div class="row">
      <span class="err" role="alert">{{ err }}</span>
      <span class="spacer"></span>
      <button type="button" class="btn" @click="closeForm">{{ dirty ? "Discard" : "Cancel" }}</button>
      <button type="submit" class="btn primary" :disabled="busy">{{ editing ? "Save" : "Add" }}</button>
    </div>
  </form>
</template>

<style scoped>
.process {
  margin-bottom: var(--s4);
}
.schedules {
  list-style: none;
  margin: 0 0 var(--s4);
  padding: 0;
}
.schedules li {
  padding: var(--s3) 0;
  border-bottom: 1px solid var(--border);
}
.small {
  font-size: var(--fs-sm);
}
.skipped {
  color: var(--warn);
}
.none {
  padding: var(--s4);
  text-align: center;
}
.when,
.days {
  margin-bottom: var(--s3);
  gap: var(--s3);
}
</style>
