<script setup lang="ts">
import { computed, ref } from "vue";
import type { EmployeeOptions, EmployeeOut, InviteOut, MailRules } from "../../api/types";
import { useBoardStore } from "../../composables/useBoard";
import { dateTime, slugOf } from "../../employees";
import { toasts } from "../../toasts";
import Field from "../ui/Field.vue";
import Icon from "../ui/Icon.vue";
import MailRulesFields from "./MailRulesFields.vue";

const props = defineProps<{ employees: EmployeeOut[]; options: EmployeeOptions; reload: () => Promise<void> }>();
const emit = defineEmits<{ error: [text: string] }>();
const b = useBoardStore();
const busy = ref(false);
const invite = ref<{ id: string; data: InviteOut } | null>(null);

// One form adds an employee or edits the one picked with Edit.
const formOpen = ref(false);
const editing = ref<EmployeeOut | null>(null);
const name = ref("");
const slug = ref("");
const role = ref("");
const instructions = ref("");
const connectors = ref<string[]>([]);
const allowed = ref<string[]>([]); // writing tools it may propose
const model = ref("");
const noRules = (): MailRules => ({ allowed: [], blocked: [], skip_automated: true, daily_limit: null, signature: "" });
const mail = ref<MailRules>(noRules());

const hasMail = computed(() => connectors.value.includes("mail") && props.options.connectors.some((c) => c.name === "mail" && c.configurable));

const writes = computed(() => props.options.connectors.filter((c) => connectors.value.includes(c.name)).flatMap((c) => c.writes));
const toolHint = (tool: string) => {
  const [connector, name] = tool.split(".");
  return props.options.connectors.find((c) => c.name === connector)?.tools[name] ?? "";
};
const message = (e: unknown) => (e instanceof Error ? e.message : String(e));

function edit(e: EmployeeOut | null) {
  editing.value = e;
  name.value = e?.name ?? "";
  slug.value = e?.slug ?? "";
  role.value = e?.role ?? props.options.roles[0] ?? "";
  instructions.value = e?.instructions ?? "";
  connectors.value = [...(e?.connectors ?? [])];
  allowed.value = Object.entries(e?.permissions ?? {}).filter(([, v]) => v === "approve").map(([k]) => k);
  model.value = e?.model ?? "";
  mail.value = { ...noRules(), ...e?.settings?.mail };
  formOpen.value = true;
}

function onName() {
  if (!editing.value) slug.value = slugOf(name.value);
}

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

const save = () =>
  guarded(async () => {
    const fields = {
      name: name.value.trim(),
      role: role.value,
      instructions: instructions.value,
      connectors: connectors.value,
      permissions: Object.fromEntries(writes.value.map((t) => [t, allowed.value.includes(t) ? "approve" : "deny"] as const)),
      model: model.value || null,
      // Left out when there is no mailbox to set up: rules saved earlier stay.
      ...(hasMail.value && { settings: { mail: mail.value } }),
    };
    if (editing.value) await b.api.updateEmployee(editing.value.id, fields);
    else await b.api.createEmployee(b.slug.value, { slug: slug.value.trim(), ...fields });
    formOpen.value = false;
    await props.reload();
  });

const setActive = (e: EmployeeOut, active: boolean) =>
  guarded(async () => {
    await b.api.updateEmployee(e.id, { active });
    await props.reload();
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
  <ul class="people">
    <li v-for="e in employees" :key="e.id" :class="{ off: !e.active }">
      <div class="row">
        <b>{{ e.name }}</b>
        <span class="chip">{{ e.role }}</span>
        <span v-if="!e.active" class="chip warn">inactive</span>
        <span class="muted small">{{ e.slug }} · {{ e.connectors.join(", ") || "no connectors" }}</span>
        <span class="spacer"></span>
        <button type="button" class="btn sm" :disabled="busy || !e.active" title="A one-time link to talk to the employee in Telegram" @click="createInvite(e)">
          <Icon name="message" :size="14" /> Invite a colleague
        </button>
        <button type="button" class="btn sm" :disabled="busy" @click="edit(e)"><Icon name="pencil" :size="14" /> Edit</button>
        <button
          type="button"
          class="btn sm"
          :disabled="busy"
          :title="e.active ? 'New tasks will not start; tasks in progress go on' : 'Takes tasks again'"
          @click="setActive(e, !e.active)"
        >
          {{ e.active ? "Deactivate" : "Activate" }}
        </button>
      </div>
      <div v-if="invite?.id === e.id" class="invite">
        <div class="row">
          <code>{{ invite.data.url ?? invite.data.command }}</code>
          <button type="button" class="btn sm" @click="copy(invite.data.url ?? invite.data.command)">Copy</button>
        </div>
        <p class="hint">
          Send it to one colleague personally: whoever opens it first gets in. Works once, until {{ dateTime(invite.data.expires_at) }}.
          <template v-if="!invite.data.url">This is a message for the bot. The link appears once the bot has run (<code>make chat</code>).</template>
        </p>
      </div>
    </li>
    <li v-if="!employees.length" class="subtle none">
      No employees yet. An employee answers questions and prepares documents with its connectors. It changes nothing without your
      approval.
    </li>
  </ul>

  <button v-if="!formOpen" type="button" class="btn primary" @click="edit(null)"><Icon name="plus" /> New employee</button>
  <form v-else class="form" @submit.prevent="save">
    <h3 class="section-title">{{ editing ? `Edit ${editing.name}` : "New employee" }}</h3>
    <div class="field-row">
      <Field label="Name" for="eName" hint="How it introduces itself.">
        <input id="eName" v-model="name" maxlength="100" required aria-describedby="eName-hint" @input="onName" />
      </Field>
      <Field label="Slug" for="eSlug" hint="Lowercase latin letters, digits and dashes. Can't be changed later.">
        <input id="eSlug" v-model="slug" required pattern="[a-z0-9][a-z0-9\-]*" maxlength="64" :disabled="!!editing" aria-describedby="eSlug-hint" />
      </Field>
    </div>
    <div class="field-row">
      <Field label="Role" for="eRole">
        <select id="eRole" v-model="role" required>
          <option v-for="r in options.roles" :key="r" :value="r">{{ r }}</option>
        </select>
      </Field>
      <Field label="Model" for="eModel">
        <select id="eModel" v-model="model">
          <option value="">Default<template v-if="b.models.value"> ({{ b.models.value.default }})</template></option>
          <option v-for="m in b.models.value?.models ?? []" :key="m" :value="m">{{ m }}</option>
        </select>
      </Field>
    </div>
    <Field label="Instructions" for="eInstructions" hint="What your team asks of this employee: tone, rules, exceptions.">
      <textarea id="eInstructions" v-model="instructions" rows="4" maxlength="20000" aria-describedby="eInstructions-hint"></textarea>
    </Field>
    <fieldset>
      <legend>Connectors</legend>
      <p class="hint">Its only tools: it has no shell, files or internet.</p>
      <label v-for="c in options.connectors" :key="c.name" class="check">
        <input v-model="connectors" type="checkbox" :value="c.name" />
        <span>{{ c.name }} <span class="hint">{{ Object.keys(c.tools).join(", ") }}</span></span>
      </label>
      <p v-if="!options.connectors.length" class="subtle">None are loaded on the server (HARNESS_CONNECTORS).</p>
    </fieldset>
    <fieldset v-if="writes.length">
      <legend>May propose</legend>
      <p class="hint">These change something outside. A person approves every single use.</p>
      <label v-for="t in writes" :key="t" class="check">
        <input v-model="allowed" type="checkbox" :value="t" />
        <span>{{ t }} <span class="hint">{{ toolHint(t) }}</span></span>
      </label>
    </fieldset>
    <MailRulesFields v-if="hasMail" :key="editing?.id ?? ''" :rules="mail" />
    <div class="row">
      <span class="spacer"></span>
      <button type="button" class="btn" @click="formOpen = false">Cancel</button>
      <button type="submit" class="btn primary" :disabled="busy">{{ editing ? "Save" : "Add" }}</button>
    </div>
  </form>
</template>

<style scoped>
.people {
  list-style: none;
  margin: 0 0 var(--s4);
  padding: 0;
}
.people li {
  padding: var(--s3) 0;
  border-bottom: 1px solid var(--border);
}
.off b {
  color: var(--text-muted);
}
.small {
  font-size: var(--fs-sm);
}
.none {
  padding: var(--s4);
  text-align: center;
}
.invite {
  margin-top: var(--s2);
  padding: var(--s3);
  border-radius: var(--r-md);
  background: var(--surface-2);
}
.invite code {
  overflow-wrap: anywhere;
}
.invite p,
fieldset p {
  margin: var(--s1) 0 0;
}
fieldset {
  margin: 0 0 var(--s3);
  padding: 0;
  border: none;
}
legend {
  padding: 0;
  font-weight: 500;
}
fieldset .check .hint {
  display: block;
  color: var(--text-muted);
  font-size: var(--fs-sm);
}
fieldset .check {
  margin-top: var(--s2);
}
</style>
