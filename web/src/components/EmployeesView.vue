<script setup lang="ts">
import { computed, onMounted, ref, watch } from "vue";
import type { ConversationOut, EmployeeOptions } from "../api/types";
import { useBoardStore, type EmployeesView } from "../composables/useBoard";
import ActionsTab from "./employees/ActionsTab.vue";
import ChatsTab from "./employees/ChatsTab.vue";
import SchedulesTab from "./employees/SchedulesTab.vue";
import TeamTab from "./employees/TeamTab.vue";

// The Employees screen: who works in the project and on what, what they want to do, whom they talk to and when they work.
const TABS: { key: EmployeesView; label: string }[] = [
  { key: "employees", label: "Team" },
  { key: "actions", label: "Actions" },
  { key: "chats", label: "Chats" },
  { key: "schedules", label: "Schedules" },
];

const emit = defineEmits<{ "new-item": [employee: string]; telegram: [] }>();
const b = useBoardStore();
const conversations = ref<ConversationOut[]>([]);
const options = ref<EmployeeOptions>({ roles: [], connectors: [], chat_channels: [] });
const err = ref("");
const names = computed(() => Object.fromEntries(b.employees.value.map((e) => [e.slug, e.name])));
const fail = (e: unknown) => (err.value = e instanceof Error ? e.message : String(e));

async function loadChats() {
  conversations.value = await b.api.listConversations(b.slug.value);
}

const loadOptions = () => b.api.employeeOptions().then((o) => (options.value = o));
onMounted(() => loadOptions().catch(fail));
// The board polls while the page is visible; the chats follow it, and so does a bot set up meanwhile.
watch(b.board, () => loadChats().then(loadOptions).catch(fail), { immediate: true });
// The server answers again: what failed while it didn't is history.
watch(b.offline, (offline) => !offline && (err.value = ""));
// Another tab, another matter: its error doesn't belong here.
watch(b.view, () => (err.value = ""));

function onTabKey(e: KeyboardEvent) {
  const step = e.key === "ArrowRight" ? 1 : e.key === "ArrowLeft" ? -1 : 0;
  if (!step) return;
  const i = TABS.findIndex((t) => t.key === b.view.value);
  const next = TABS[(i + step + TABS.length) % TABS.length].key;
  b.setView(next);
  document.getElementById(`emp-tab-${next}`)?.focus();
}
</script>

<template>
  <main class="screen">
    <h2 class="sr-only">Virtual employees of {{ b.slug.value }}</h2>
    <div class="tabs" role="tablist" aria-label="Virtual employees" @keydown="onTabKey">
      <button
        v-for="t in TABS"
        :id="`emp-tab-${t.key}`"
        :key="t.key"
        type="button"
        class="tab"
        role="tab"
        :aria-selected="b.view.value === t.key"
        :tabindex="b.view.value === t.key ? 0 : -1"
        @click="b.setView(t.key)"
      >
        {{ t.label }}
        <span v-if="t.key === 'actions' && b.pendingActions.value" class="chip warn">{{ b.pendingActions.value }}</span>
      </button>
    </div>
    <div class="body">
      <p v-if="err" class="err" role="alert">{{ err }}</p>
      <div role="tabpanel" :aria-labelledby="`emp-tab-${b.view.value}`" :class="{ sheet: b.view.value !== 'employees' }">
        <TeamTab
          v-if="b.view.value === 'employees'"
          :options="options"
          :conversations="conversations"
          @error="err = $event"
          @new-item="emit('new-item', $event)"
          @telegram="emit('telegram')"
        />
        <ActionsTab v-else-if="b.view.value === 'actions'" :names="names" @error="err = $event" />
        <ChatsTab v-else-if="b.view.value === 'chats'" :conversations="conversations" :names="names" :reload="loadChats" @error="err = $event" />
        <SchedulesTab v-else :employees="b.employees.value" :conversations="conversations" @error="err = $event" />
      </div>
    </div>
  </main>
</template>

<style scoped>
.screen {
  flex: 1;
  min-height: 0;
  display: flex;
  flex-direction: column;
}
.tabs {
  flex: none;
  padding: 0 var(--s4);
}
.body {
  flex: 1;
  min-height: 0;
  overflow-y: auto;
  padding: var(--s4);
}
/* Lists and forms keep a readable width; the team uses the whole screen. */
.sheet {
  max-width: 920px;
  padding: var(--s4) var(--s5);
  background: var(--surface);
  border: 1px solid var(--border);
  border-radius: var(--r-lg);
}
@media (max-width: 767px) {
  .tabs {
    padding: 0 var(--s1);
  }
  .body {
    padding: var(--s3);
  }
  .sheet {
    padding: var(--s3);
  }
}
</style>
