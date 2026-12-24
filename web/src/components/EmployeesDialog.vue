<script setup lang="ts">
import { computed, ref, watch } from "vue";
import type { ConversationOut, EmployeeOptions, EmployeeOut } from "../api/types";
import { useBoardStore } from "../composables/useBoard";
import ActionsTab from "./employees/ActionsTab.vue";
import ChatsTab from "./employees/ChatsTab.vue";
import PeopleTab from "./employees/PeopleTab.vue";
import SchedulesTab from "./employees/SchedulesTab.vue";
import AppDialog from "./ui/AppDialog.vue";

// Virtual employees of the project: what they want to do, who they are, whom they talk to and when they work.
const TABS = [
  { key: "actions", label: "Actions" },
  { key: "people", label: "Employees" },
  { key: "chats", label: "Chats" },
  { key: "schedules", label: "Schedules" },
] as const;
type Tab = (typeof TABS)[number]["key"];

const b = useBoardStore();
const dlg = ref<InstanceType<typeof AppDialog>>();
const shown = ref(false);
const tab = ref<Tab>("actions");
const employees = ref<EmployeeOut[]>([]);
const conversations = ref<ConversationOut[]>([]);
const options = ref<EmployeeOptions>({ roles: [], connectors: [] });
const err = ref("");

const names = computed(() => Object.fromEntries(employees.value.map((e) => [e.slug, e.name])));

async function load() {
  const slug = b.slug.value;
  const [people, chats, opts] = await Promise.all([
    b.api.listEmployees(slug),
    b.api.listConversations(slug),
    b.api.employeeOptions(),
  ]);
  if (b.slug.value !== slug) return;
  employees.value = people;
  conversations.value = chats;
  options.value = opts;
}

const fail = (e: unknown) => (err.value = e instanceof Error ? e.message : String(e));

function open() {
  err.value = "";
  employees.value = [];
  conversations.value = [];
  shown.value = true;
  dlg.value?.showModal();
  load()
    .then(() => (tab.value = employees.value.length ? "actions" : "people"))
    .catch(fail);
}

function onTabKey(e: KeyboardEvent) {
  const step = e.key === "ArrowRight" ? 1 : e.key === "ArrowLeft" ? -1 : 0;
  if (!step) return;
  const i = TABS.findIndex((t) => t.key === tab.value);
  tab.value = TABS[(i + step + TABS.length) % TABS.length].key;
  document.getElementById(`emp-tab-${tab.value}`)?.focus();
}

// Another tab, another matter: its error doesn't belong here.
watch(tab, () => (err.value = ""));

defineExpose({ open });
</script>

<template>
  <AppDialog ref="dlg" :title="`Virtual employees of ${b.slug.value}`" size="lg" @close="shown = false">
    <div class="tabs" role="tablist" aria-label="Virtual employees" @keydown="onTabKey">
      <button
        v-for="t in TABS"
        :id="`emp-tab-${t.key}`"
        :key="t.key"
        type="button"
        class="tab"
        role="tab"
        :aria-selected="tab === t.key"
        :tabindex="tab === t.key ? 0 : -1"
        @click="tab = t.key"
      >
        {{ t.label }}
        <span v-if="t.key === 'actions' && b.pendingActions.value" class="chip warn">{{ b.pendingActions.value }}</span>
      </button>
    </div>
    <div v-if="shown" class="panel" role="tabpanel" :aria-labelledby="`emp-tab-${tab}`">
      <ActionsTab v-if="tab === 'actions'" :names="names" @error="err = $event" @leave="dlg?.close()" />
      <PeopleTab v-else-if="tab === 'people'" :employees="employees" :options="options" :reload="load" @error="err = $event" />
      <ChatsTab v-else-if="tab === 'chats'" :conversations="conversations" :names="names" :reload="load" @error="err = $event" />
      <SchedulesTab v-else :employees="employees" :conversations="conversations" @error="err = $event" @leave="dlg?.close()" />
    </div>
    <template #footer>
      <span class="err" role="alert">{{ err }}</span>
      <button type="button" class="btn" @click="dlg?.close()">Close</button>
    </template>
  </AppDialog>
</template>

<style scoped>
.panel {
  padding-top: var(--s4);
  min-height: 320px;
}
</style>
