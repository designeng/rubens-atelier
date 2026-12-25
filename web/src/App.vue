<script setup lang="ts">
import { onMounted, onUnmounted, ref, watchEffect } from "vue";
import AppHeader from "./components/AppHeader.vue";
import BoardColumns from "./components/BoardColumns.vue";
import EmployeesView from "./components/EmployeesView.vue";
import GithubDialog from "./components/GithubDialog.vue";
import HooksDialog from "./components/HooksDialog.vue";
import ItemDetail from "./components/ItemDetail.vue";
import MemoryDialog from "./components/MemoryDialog.vue";
import NewItemDialog from "./components/NewItemDialog.vue";
import NewProjectDialog from "./components/NewProjectDialog.vue";
import SettingsDialog from "./components/SettingsDialog.vue";
import TelegramDialog from "./components/TelegramDialog.vue";
import TokenDialog from "./components/TokenDialog.vue";
import Toasts from "./components/ui/Toasts.vue";
import WorkspacesDialog from "./components/WorkspacesDialog.vue";
import { provideBoard, useBoard } from "./composables/useBoard";

const b = useBoard();
provideBoard(b);

const settingsDialog = ref<InstanceType<typeof SettingsDialog>>();
const memoryDialog = ref<InstanceType<typeof MemoryDialog>>();
const workspacesDialog = ref<InstanceType<typeof WorkspacesDialog>>();
const githubDialog = ref<InstanceType<typeof GithubDialog>>();
const telegramDialog = ref<InstanceType<typeof TelegramDialog>>();
const hooksDialog = ref<InstanceType<typeof HooksDialog>>();
const projectDialog = ref<InstanceType<typeof NewProjectDialog>>();
const itemDialog = ref<InstanceType<typeof NewItemDialog>>();
const tokenDialog = ref<InstanceType<typeof TokenDialog>>();
const boardColumns = ref<InstanceType<typeof BoardColumns>>();
// First in the tab order: a long backlog otherwise stands between the keyboard and what needs you.
const SKIPS = [
  { col: "needs_human", name: "Needs you" },
  { col: "working", name: "In progress" },
  { col: "backlog", name: "Backlog" },
] as const;

// The tab names the open story, so browser history and tabs are told apart.
watchEffect(() => {
  document.title = b.item.value ? `${b.item.value.title} · Rubens Atelier` : b.view.value === "tasks" ? "Rubens Atelier" : "Employees · Rubens Atelier";
});

// N opens the New story dialog from anywhere on the board, except while typing or in a dialog.
function onKey(e: KeyboardEvent): void {
  if (e.key !== "n" || e.metaKey || e.ctrlKey || e.altKey || !b.slug.value) return;
  const t = e.target as HTMLElement;
  if (t.closest("input, textarea, select, [contenteditable]") || document.querySelector("dialog[open]")) return;
  e.preventDefault();
  itemDialog.value?.open();
}
onMounted(() => document.addEventListener("keydown", onKey));
onUnmounted(() => document.removeEventListener("keydown", onKey));
</script>

<template>
  <nav v-if="b.view.value === 'tasks' && b.board.value" class="skips" aria-label="Skip to a column">
    <button v-for="s in SKIPS" :key="s.col" type="button" class="btn sm skip" @click="boardColumns?.focusColumn(s.col)">
      Skip to {{ s.name }}
    </button>
  </nav>
  <AppHeader
    @settings="settingsDialog?.open()"
    @memory="memoryDialog?.open()"
    @workspaces="workspacesDialog?.open()"
    @github="githubDialog?.open()"
    @telegram="telegramDialog?.open()"
    @hooks="hooksDialog?.open()"
    @new-project="projectDialog?.open()"
    @new-item="itemDialog?.open()"
    @token="tokenDialog?.open()"
  />
  <div v-if="b.offline.value" class="banner bad" role="status">
    <strong>Connection lost.</strong>
    <span v-if="b.seenAt.value">Showing data from {{ b.seenAt.value.toLocaleTimeString([], { hour: "2-digit", minute: "2-digit" }) }}.</span>
  </div>
  <div v-if="b.noWorker() && !b.unauthorized.value" class="banner bad" role="status">
    <strong>No worker is running, so nothing will start.</strong>
    <span>Started stories wait until one is up. On the server: <code>make worker</code>, or <code>docker compose up -d worker</code>.</span>
  </div>
  <div v-if="b.isPaused() && !b.unauthorized.value" class="banner warn" role="status">
    <strong>Queue paused.</strong>
    <span>Running agents finish; no new agent step starts.</span>
    <button type="button" class="btn sm" @click="b.togglePause()">Resume queue</button>
  </div>
  <EmployeesView v-if="b.view.value !== 'tasks' && b.slug.value && !b.unauthorized.value" :key="b.slug.value" @new-item="itemDialog?.open('', $event)" @telegram="telegramDialog?.open()" />
  <BoardColumns v-else ref="boardColumns" @new-project="projectDialog?.open()" @new-item="itemDialog?.open()" @token="tokenDialog?.open()" />
  <ItemDetail />
  <SettingsDialog ref="settingsDialog" />
  <MemoryDialog ref="memoryDialog" />
  <WorkspacesDialog ref="workspacesDialog" />
  <GithubDialog ref="githubDialog" />
  <TelegramDialog ref="telegramDialog" />
  <HooksDialog ref="hooksDialog" />
  <NewProjectDialog ref="projectDialog" />
  <NewItemDialog ref="itemDialog" @add-employee="((b.newEmployee.value = true), b.setView('employees'))" />
  <TokenDialog ref="tokenDialog" />
  <Toasts />
</template>

<style scoped>
/* Out of sight until the keyboard reaches them. */
.skip {
  position: fixed;
  top: var(--s2);
  left: var(--s2);
  z-index: 60;
  translate: 0 -200%;
}
.skip:focus-visible {
  translate: 0;
}
.banner {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: var(--s2) var(--s3);
  padding: var(--s2) var(--s4);
  font-size: var(--fs-md);
  border-bottom: 1px solid var(--border);
}
.banner.warn {
  background: var(--warn-subtle);
  color: var(--warn);
}
.banner.bad {
  background: var(--danger-subtle);
  color: var(--danger);
}
.banner .btn {
  margin-left: auto;
}
</style>
