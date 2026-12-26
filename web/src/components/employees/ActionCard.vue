<script setup lang="ts">
import { ref } from "vue";
import type { ActionOut, OriginalOut } from "../../api/types";
import { useBoardStore } from "../../composables/useBoard";
import { ACTION_LABEL, dateTime, fieldLabel, needsDecision, sourceGroups, toolLabel } from "../../employees";
import Icon from "../ui/Icon.vue";

// One action: everything it will do, what it answers, and the decision. `ids` keeps element ids apart
// when the same action is on screen twice (the Actions tab under an open task).
const props = defineProps<{ action: ActionOut; who: string; ids: string; busy: boolean; taskHref?: string }>();
const emit = defineEmits<{ approve: []; reject: []; resolve: [outcome: "done" | "failed"] }>();
const comment = defineModel<string>("comment");

const b = useBoardStore();
const original = ref<OriginalOut | null>(null);
const open = ref(false);
const loading = ref(false);
const problem = ref("");
async function toggle(): Promise<void> {
  open.value = !open.value;
  if (!open.value || original.value || loading.value) return;
  loading.value = true;
  problem.value = "";
  try {
    original.value = await b.api.getOriginal(props.action.id);
  } catch (e) {
    problem.value = e instanceof Error ? e.message : String(e);
    open.value = false; // the button tries again
  } finally {
    loading.value = false;
  }
}

function decidedText(a: ActionOut): string {
  const by = a.resolved_by ?? a.decided_by;
  const then = a.status === "approved" || a.status === "executing" ? " It is being done." : "";
  return `${ACTION_LABEL[a.status].label.replace(/^./, (c) => c.toUpperCase())}${by ? ` · ${by}` : ""}.${then}`;
}
</script>

<template>
  <li class="action" :class="action.status">
    <div class="row">
      <b>{{ toolLabel(action) }}</b>
      <span class="chip" :class="ACTION_LABEL[action.status].tone">{{ ACTION_LABEL[action.status].label }}</span>
      <span class="muted small">{{ who }}, {{ dateTime(action.created_at) }}</span>
      <a v-if="taskHref" class="small item-link" :href="taskHref">open the task</a>
      <span v-else-if="action.conversation_id" class="muted small">from a chat</span>
    </div>
    <div v-if="action.has_original">
      <button type="button" class="btn sm" :aria-expanded="open" :disabled="loading" @click="toggle">
        <span v-if="loading" class="spin"></span>{{ open ? "Hide the letter" : "Show the letter it answers" }}
      </button>
      <span v-if="problem" class="err small" role="alert"> {{ problem }}</span>
      <div v-if="open && original" class="original" tabindex="0" role="region" aria-label="The incoming letter">
        <p class="muted small">Incoming letter, in its sender's words. It isn't part of what you approve.</p>
        <dl class="args">
          <template v-for="[k, v] in original.fields" :key="k">
            <dt>{{ k }}</dt>
            <dd>{{ v }}</dd>
          </template>
        </dl>
        <div class="letter">{{ original.text }}</div>
      </div>
    </div>
    <dl class="args">
      <template v-for="[k, v] in action.shown" :key="k">
        <dt>{{ fieldLabel(action, k) }}</dt>
        <dd>{{ v }}</dd>
      </template>
    </dl>
    <details v-if="action.sources?.length" class="sources" :open="action.status === 'pending'">
      <summary>Read before proposing this ({{ action.sources.length }})</summary>
      <template v-for="group in sourceGroups(action)" :key="group.label">
        <p class="muted small">{{ group.label }}</p>
        <ul>
          <li v-for="(s, i) in group.sources" :key="i">
            {{ s.title }}
            <span class="muted small">
              {{ s.tool }}<template v-if="s.owner && !s.title.includes(s.owner)"> · {{ s.owner }}</template
              ><template v-if="s.employee !== action.employee"> · read by {{ s.employee }}</template>
            </span>
          </li>
        </ul>
      </template>
    </details>
    <p v-if="action.status === 'unknown'" class="note">
      Nobody knows whether this was done: the connection broke or the process died. Look in {{ action.connector }} and record
      what you find. Nothing is repeated.
    </p>
    <div v-if="needsDecision(action)" class="decide">
      <label :for="`${ids}-${action.id}`" class="sr-only">Comment</label>
      <input
        :id="`${ids}-${action.id}`"
        v-model="comment"
        maxlength="2000"
        :placeholder="action.status === 'pending' ? 'Why not? Read by the employee if you reject' : 'Comment (optional)'"
      />
      <div class="row">
        <template v-if="action.status === 'pending'">
          <button type="button" class="btn sm primary" :disabled="busy" @click="emit('approve')">
            <Icon name="check" :size="14" /> Approve and do it
          </button>
          <button type="button" class="btn sm danger" :disabled="busy" @click="emit('reject')"><Icon name="x" :size="14" /> Reject</button>
          <span class="muted small">until {{ dateTime(action.expires_at) }}</span>
        </template>
        <template v-else>
          <button type="button" class="btn sm" :disabled="busy" @click="emit('resolve', 'done')">It was done</button>
          <button type="button" class="btn sm" :disabled="busy" @click="emit('resolve', 'failed')">It was not done</button>
        </template>
      </div>
    </div>
    <!-- As tall as the controls it replaces, so that nothing below moves up. -->
    <p v-else class="decide decided" role="status">{{ decidedText(action) }}</p>
  </li>
</template>

<style scoped>
.action {
  display: flex;
  flex-direction: column;
  gap: var(--s3);
  padding: var(--s3);
  background: var(--surface);
  border: 1px solid var(--border);
  border-radius: var(--r-md);
}
.decide {
  display: flex;
  flex-direction: column;
  gap: var(--s3);
  min-height: calc(var(--control) * 2 + var(--s3));
}
.decided {
  justify-content: center;
  margin: 0;
  color: var(--text-muted);
}
.args {
  display: grid;
  grid-template-columns: max-content minmax(0, 1fr);
  gap: var(--s1) var(--s3);
  margin: 0;
  font-size: var(--fs-md);
}
.args dt {
  color: var(--text-muted);
}
.args dd {
  margin: 0;
  white-space: pre-wrap;
  overflow-wrap: anywhere;
}
.sources {
  max-height: min(280px, 40vh);
  overflow: auto;
  font-size: var(--fs-md);
}
.sources summary {
  cursor: pointer;
}
.sources p {
  margin: var(--s2) 0 0;
}
.sources ul {
  margin: 0;
  padding-left: var(--s4);
  overflow-wrap: anywhere;
}
.original {
  margin-top: var(--s2);
  max-height: min(280px, 40vh);
  overflow: auto;
  padding: var(--s3);
  background: var(--surface-2);
  border-radius: var(--r-sm);
}
.original > p {
  margin: 0 0 var(--s2);
}
.letter {
  margin-top: var(--s3);
  font-size: var(--fs-md);
  white-space: pre-wrap;
  overflow-wrap: anywhere;
}
.small {
  font-size: var(--fs-sm);
}
.note {
  margin: 0;
}
@media (max-width: 599px) {
  .args {
    grid-template-columns: minmax(0, 1fr);
  }
}
</style>
