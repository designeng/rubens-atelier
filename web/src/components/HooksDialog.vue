<script setup lang="ts">
import { computed, ref } from "vue";
import type { Hook, HookEvent } from "../api/types";
import { useBoardStore } from "../composables/useBoard";
import AppDialog from "./ui/AppDialog.vue";
import Field from "./ui/Field.vue";
import Icon from "./ui/Icon.vue";

const EVENTS: { value: HookEvent; name: string }[] = [
  { value: "PreToolUse", name: "Before a tool runs" },
  { value: "PostToolUse", name: "After a tool runs" },
  { value: "Stop", name: "When the agent finishes" },
  { value: "SessionStart", name: "When a session starts" },
];
const usesTools = (e: HookEvent) => e === "PreToolUse" || e === "PostToolUse";

const b = useBoardStore();
const dlg = ref<InstanceType<typeof AppDialog>>();
// `key` keeps a row's inputs with it when one above is removed.
const rows = ref<(Hook & { key: number })[]>([]);
const saved = ref("[]");
const loaded = ref(false);
const err = ref("");
const note = ref("");
const busy = ref(false);
let keys = 0;

const body = computed(() => rows.value.map(({ key: _, ...h }) => h));
const dirty = computed(() => JSON.stringify(body.value) !== saved.value);
const message = (e: unknown) => (e instanceof Error ? e.message : String(e));

function show(hooks: Hook[]) {
  rows.value = hooks.map((h) => ({ ...h, key: ++keys }));
  saved.value = JSON.stringify(body.value);
  loaded.value = true;
}

async function open() {
  err.value = note.value = "";
  loaded.value = false;
  rows.value = [];
  dlg.value?.showModal();
  try {
    show((await b.api.getHooks()).hooks);
  } catch (e) {
    err.value = message(e);
  }
}

function add() {
  rows.value.push({ key: ++keys, event: "PostToolUse", matcher: "Edit|Write", command: "", timeout: 60, enabled: true });
}

async function save() {
  busy.value = true;
  err.value = note.value = "";
  try {
    show((await b.api.saveHooks(body.value)).hooks);
    note.value = "Saved. Agents started from now on use these.";
  } catch (e) {
    err.value = message(e);
  } finally {
    busy.value = false;
  }
}

defineExpose({ open });
</script>

<template>
  <AppDialog ref="dlg" title="Agent hooks" size="lg">
    <p class="muted intro">
      Commands run by Claude Code for coding agents of <b>every project</b>. A command gets the event as JSON on stdin; exit code 2
      blocks the action and shows the agent what was written to stderr. It runs in the same sandbox as the test command. Codex
      stories and virtual employees don't run hooks.
    </p>

    <form id="hooksForm" @submit.prevent="save">
      <ul class="hooks">
        <li v-for="(h, i) in rows" :key="h.key" class="hook" :class="{ off: !h.enabled }">
          <div class="row">
            <Field label="Event" :for="`hEvent${h.key}`">
              <select :id="`hEvent${h.key}`" v-model="h.event">
                <option v-for="e in EVENTS" :key="e.value" :value="e.value">{{ e.name }}</option>
              </select>
            </Field>
            <Field v-if="usesTools(h.event)" label="Tools" :for="`hMatcher${h.key}`">
              <input :id="`hMatcher${h.key}`" v-model="h.matcher" maxlength="200" placeholder="all tools" />
            </Field>
            <Field label="Timeout, s" :for="`hTimeout${h.key}`">
              <input :id="`hTimeout${h.key}`" v-model.number="h.timeout" type="number" min="1" max="600" required />
            </Field>
          </div>
          <Field label="Command" :for="`hCommand${h.key}`">
            <textarea :id="`hCommand${h.key}`" v-model="h.command" rows="2" maxlength="4000" required placeholder="make lint >&2 || exit 2"></textarea>
          </Field>
          <div class="row">
            <label class="check"><input v-model="h.enabled" type="checkbox" /> Enabled</label>
            <span class="spacer"></span>
            <button type="button" class="btn sm" @click="rows.splice(i, 1)"><Icon name="trash" :size="14" /> Remove</button>
          </div>
        </li>
        <li v-if="loaded && !rows.length" class="subtle none">No hooks yet.</li>
      </ul>
      <button type="button" class="btn sm" :disabled="!loaded || rows.length >= 50" @click="add">
        <Icon name="plus" :size="14" /> Add hook
      </button>
    </form>

    <template #footer>
      <span class="err" role="alert">{{ err }}</span>
      <span class="muted">{{ dirty ? "Not saved yet." : note }}</span>
      <button type="button" class="btn" @click="dlg?.close()">Close</button>
      <button type="submit" form="hooksForm" class="btn primary" :disabled="busy || !loaded || !dirty">Save</button>
    </template>
  </AppDialog>
</template>

<style scoped>
.intro {
  margin: 0 0 var(--s4);
  font-size: var(--fs-md);
}
.hooks {
  list-style: none;
  margin: 0 0 var(--s3);
  padding: 0;
}
.hook {
  padding: var(--s3);
  border: 1px solid var(--border);
  border-radius: var(--r-md);
}
.hook + .hook {
  margin-top: var(--s2);
}
.hook.off {
  opacity: 0.6;
}
.hook .row > .spacer ~ * {
  flex: none;
}
.none {
  padding: var(--s4);
  text-align: center;
}
</style>
