<script setup lang="ts">
import { computed, nextTick, ref } from "vue";
import type { ChatChannel, EmployeeOptions, EmployeeOut, MailRules } from "../../api/types";
import { useBoardStore } from "../../composables/useBoard";
import { mayPropose, slugOf, toolHelp, toolLabel } from "../../employees";
import AppDialog from "../ui/AppDialog.vue";
import Field from "../ui/Field.vue";
import MailRulesFields from "./MailRulesFields.vue";

// Adds an employee, or edits the one it was opened with.
const props = defineProps<{ options: EmployeeOptions }>();
const b = useBoardStore();
const dlg = ref<InstanceType<typeof AppDialog>>();
const busy = ref(false);
const err = ref("");
const editing = ref<EmployeeOut | null>(null);
const name = ref("");
const slug = ref("");
const role = ref("");
const instructions = ref("");
const connectors = ref<string[]>([]);
const allowed = ref<string[]>([]); // writing tools it may propose
const model = ref("");
const channels = ref<ChatChannel[]>([]);
// Asked again on every opening: a token may have been saved since the screen was opened.
const bots = ref<EmployeeOptions["chat_channels"]>([]);
const CHANNEL_NAMES: Record<ChatChannel, string> = { telegram: "Telegram" };
const noRules = (): MailRules => ({ allowed: [], blocked: [], skip_automated: true, daily_limit: null, signature: "" });
const mail = ref<MailRules>(noRules());

const hasMail = computed(() => connectors.value.includes("mail") && props.options.connectors.some((c) => c.name === "mail" && c.configurable));

const writes = computed(() => props.options.connectors.filter((c) => connectors.value.includes(c.name)).flatMap((c) => c.writes));
// For a person; a connector from a plugin only has what it tells the agent.
const toolRef = (tool: string) => {
  const [connector, name] = tool.split(".");
  return { connector, tool: name };
};
const toolHint = (tool: string) => {
  const { connector, tool: name } = toolRef(tool);
  return toolHelp(toolRef(tool)) ?? props.options.connectors.find((c) => c.name === connector)?.tools[name] ?? "";
};

function open(e: EmployeeOut | null) {
  err.value = "";
  editing.value = e;
  name.value = e?.name ?? "";
  slug.value = e?.slug ?? "";
  role.value = e?.role ?? "";
  instructions.value = e?.instructions ?? "";
  connectors.value = [...(e?.connectors ?? [])];
  allowed.value = e ? mayPropose(e) : [];
  model.value = e?.model ?? "";
  channels.value = [...(e?.chat_channels ?? [])];
  bots.value = props.options.chat_channels;
  b.api.employeeOptions().then((o) => (bots.value = o.chat_channels)).catch(b.fail);
  mail.value = { ...noRules(), ...e?.settings?.mail };
  dlg.value?.showModal();
  nextTick(() => document.getElementById("eName")?.focus());
}

function onName() {
  if (!editing.value) slug.value = slugOf(name.value);
}

async function save() {
  busy.value = true;
  err.value = "";
  try {
    const fields = {
      name: name.value.trim(),
      role: role.value,
      instructions: instructions.value,
      connectors: connectors.value,
      permissions: Object.fromEntries(writes.value.map((t) => [t, allowed.value.includes(t) ? "approve" : "deny"] as const)),
      model: model.value || null,
      chat_channels: channels.value,
      // Left out when there is no mailbox to set up: rules saved earlier stay.
      ...(hasMail.value && { settings: { mail: mail.value } }),
    };
    if (editing.value) await b.api.updateEmployee(editing.value.id, fields);
    else await b.api.createEmployee(b.slug.value, { slug: slug.value.trim(), ...fields });
    dlg.value?.close();
    b.refresh().catch(b.fail);
  } catch (e) {
    err.value = e instanceof Error ? e.message : String(e);
  } finally {
    busy.value = false;
  }
}

defineExpose({ open });
</script>

<template>
  <AppDialog ref="dlg" :title="editing ? `Settings of ${editing.name}` : 'New employee'" size="md">
    <form id="employeeForm" @submit.prevent="save">
      <div class="field-row">
        <Field label="Name" for="eName" hint="How it introduces itself.">
          <input id="eName" v-model="name" maxlength="100" required aria-describedby="eName-hint" @input="onName" />
        </Field>
        <Field label="Short name" for="eSlug" hint="Used in links. Lowercase latin letters, digits and dashes. Can't be changed later.">
          <input id="eSlug" v-model="slug" required pattern="[a-z0-9][a-z0-9\-]*" maxlength="64" :disabled="!!editing" aria-describedby="eSlug-hint" />
        </Field>
      </div>
      <div class="field-row">
        <Field label="Role" for="eRole">
          <select id="eRole" v-model="role" required>
            <option value="" disabled>Choose a role</option>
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
        <legend>Can ask to do (you approve)</legend>
        <p class="hint">These change something outside. A person approves every single use.</p>
        <label v-for="t in writes" :key="t" class="check">
          <input v-model="allowed" type="checkbox" :value="t" />
          <span>{{ toolLabel(toolRef(t)) }} <span class="hint">{{ toolHint(t) }}</span></span>
        </label>
      </fieldset>
      <fieldset>
        <legend>Chat</legend>
        <p class="hint">
          Where invited colleagues can write to it. Through the chat they can use its connectors, and they approve what it
          proposes there.
        </p>
        <template v-for="c in bots" :key="c.name">
          <label class="check">
            <input v-model="channels" type="checkbox" :value="c.name" />
            <span>{{ CHANNEL_NAMES[c.name] }}</span>
          </label>
          <p v-if="!c.configured" class="warning" role="status">
            The bot isn't set up: there is no token. Save one in More → Telegram bot… or set
            <code>HARNESS_TELEGRAM_TOKEN</code> on the server, then run <code>make chat</code>.
          </p>
          <p v-else-if="!c.running" class="warning" role="status">
            The bot has a token, but the chat process isn't running (<code>make chat</code>): nobody gets answers.
          </p>
        </template>
      </fieldset>
      <MailRulesFields v-if="hasMail" :key="editing?.id ?? ''" :rules="mail" />
    </form>
    <template #footer>
      <span class="err" role="alert">{{ err }}</span>
      <button type="button" class="btn" @click="dlg?.close()">Cancel</button>
      <button type="submit" form="employeeForm" class="btn primary" :disabled="busy">{{ editing ? "Save" : "Add" }}</button>
    </template>
  </AppDialog>
</template>

<style scoped>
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
.warning {
  color: var(--warn);
  font-size: var(--fs-sm);
}
fieldset .check {
  display: flex;
  margin-top: var(--s2);
}
</style>
