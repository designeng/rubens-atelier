<script setup lang="ts">
import { computed, nextTick, ref, watch } from "vue";
import { storage } from "../../api/client";
import type { ActionOut } from "../../api/types";
import { itemHash, useBoardStore } from "../../composables/useBoard";
import { ACTION_LABEL, dateTime, fieldLabel, keepPlaces, needsDecision, receiptText, toolLabel } from "../../employees";
import Field from "../ui/Field.vue";
import Icon from "../ui/Icon.vue";

// What employees want to change outside the harness. Everything the action will do is on its card, and
// approving sends the digest of exactly that card.
defineProps<{ names: Record<string, string> }>();
const emit = defineEmits<{ error: [text: string] }>();

const PAGE = 30;
const b = useBoardStore();
const cards = ref<ActionOut[]>([]); // what waited when this tab was opened or since, in the order first shown
const journal = ref<ActionOut[]>([]);
const older = ref<ActionOut[]>([]);
const more = ref(false);
const loaded = ref(false);
const busy = ref("");
const comments = ref<Record<string, string>>({});
const by = ref(storage.get("name"));
const noName = ref(false);
watch(by, () => (noName.value = false));

const waiting = computed(() => cards.value.filter(needsDecision).length);
const past = computed(() => {
  const above = new Set(cards.value.map((a) => a.id));
  return [...journal.value, ...older.value].filter((a) => !needsDecision(a) && !above.has(a.id));
});
const message = (e: unknown) => (e instanceof Error ? e.message : String(e));

function decidedText(a: ActionOut): string {
  const who = a.resolved_by ?? a.decided_by;
  const then = a.status === "approved" || a.status === "executing" ? " It is being done." : "";
  return `${ACTION_LABEL[a.status].label.replace(/^./, (c) => c.toUpperCase())}${who ? ` · ${who}` : ""}.${then}`;
}

async function load() {
  const slug = b.slug.value;
  const [pending, unknown, latest] = await Promise.all([
    b.api.listActions(slug, { status: "pending", limit: 500 }),
    b.api.listActions(slug, { status: "unknown", limit: 500 }),
    b.api.listActions(slug, { limit: PAGE }),
  ]);
  if (b.slug.value !== slug) return;
  const open = [...unknown, ...pending];
  // A decided card older than the journal's first page is asked for by itself, or its status would stay.
  const listed = new Set([...open, ...latest].map((a) => a.id));
  const unsettled = ["approved", "executing"];
  const rest = await Promise.all(
    cards.value
      .filter((a) => !listed.has(a.id) && (needsDecision(a) || unsettled.includes(a.status)))
      .map((a) => b.api.getAction(a.id)),
  );
  if (b.slug.value !== slug) return;
  cards.value = keepPlaces(cards.value, open, [...latest, ...rest]);
  if (!older.value.length) {
    journal.value = latest;
    more.value = latest.length === PAGE;
  }
  loaded.value = true;
}

async function showOlder() {
  const last = older.value.at(-1) ?? journal.value.at(-1);
  if (!last) return;
  try {
    const page = await b.api.listActions(b.slug.value, { before: last.created_at, limit: PAGE });
    older.value.push(...page);
    more.value = page.length === PAGE;
  } catch (e) {
    emit("error", message(e));
  }
}

async function decide(a: ActionOut, work: (by: string, comment: string) => Promise<ActionOut>) {
  const name = by.value.trim();
  if (!name) {
    noName.value = true;
    await nextTick();
    document.getElementById("aBy")?.focus();
    return;
  }
  busy.value = a.id;
  emit("error", "");
  storage.set("name", name);
  try {
    const decided = await work(name, (comments.value[a.id] ?? "").trim());
    cards.value = cards.value.map((c) => (c.id === decided.id ? decided : c));
    delete comments.value[a.id];
  } catch (e) {
    emit("error", message(e)); // e.g. decided by somebody else meanwhile: the list below shows it
  }
  older.value = [];
  await Promise.all([load(), b.refresh()]).catch((e) => emit("error", message(e)));
  busy.value = "";
}

const approve = (a: ActionOut) => decide(a, (name) => b.api.approveAction(a.id, a.digest, name));
const reject = (a: ActionOut) => decide(a, (name, comment) => b.api.rejectAction(a.id, comment, name));
const resolve = (a: ActionOut, outcome: "done" | "failed") =>
  decide(a, (name, comment) => b.api.resolveAction(a.id, outcome, comment, name));

watch(b.slug, () => {
  cards.value = [];
  older.value = [];
  loaded.value = false;
});

// The board polls while the tab is visible; the list follows it.
watch(b.board, () => load().catch((e) => emit("error", message(e))), { immediate: true });
</script>

<template>
  <section>
    <h3 class="section-title">Waiting for a decision · {{ waiting }}</h3>
    <Field v-if="cards.length" label="Your name" for="aBy" hint="For the journal. Everybody shares one API token, so it isn't verified.">
      <input id="aBy" v-model="by" maxlength="100" autocomplete="name" :aria-invalid="noName" aria-describedby="aBy-hint aBy-err" />
      <span id="aBy-err" class="err" role="alert">{{ noName ? "Write your name first: the journal records who decided." : "" }}</span>
    </Field>
    <ul class="actions">
      <li v-for="a in cards" :key="a.id" class="action" :class="a.status">
        <div class="row">
          <b>{{ toolLabel(a) }}</b>
          <span class="chip" :class="ACTION_LABEL[a.status].tone">{{ ACTION_LABEL[a.status].label }}</span>
          <span class="muted small">{{ names[a.employee] ?? a.employee }}, {{ dateTime(a.created_at) }}</span>
          <a v-if="a.item_id" class="small item-link" :href="itemHash(a.item_id, 'overview', b.slug.value, b.view.value)">open the task</a>
          <span v-else-if="a.conversation_id" class="muted small">from a chat</span>
        </div>
        <dl class="args">
          <template v-for="[k, v] in a.shown" :key="k">
            <dt>{{ fieldLabel(a, k) }}</dt>
            <dd>{{ v }}</dd>
          </template>
        </dl>
        <p v-if="a.status === 'unknown'" class="note">
          Nobody knows whether this was done: the connection broke or the process died. Look in {{ a.connector }} and record
          what you find. Nothing is repeated.
        </p>
        <div v-if="needsDecision(a)" class="decide">
          <label :for="`c-${a.id}`" class="sr-only">Comment</label>
          <input
            :id="`c-${a.id}`"
            v-model="comments[a.id]"
            maxlength="2000"
            :placeholder="a.status === 'pending' ? 'Why not? Read by the employee if you reject' : 'Comment (optional)'"
          />
          <div class="row">
            <template v-if="a.status === 'pending'">
              <button type="button" class="btn sm primary" :disabled="!!busy" @click="approve(a)">
                <Icon name="check" :size="14" /> Approve and do it
              </button>
              <button type="button" class="btn sm danger" :disabled="!!busy" @click="reject(a)"><Icon name="x" :size="14" /> Reject</button>
              <span class="muted small">until {{ dateTime(a.expires_at) }}</span>
            </template>
            <template v-else>
              <button type="button" class="btn sm" :disabled="!!busy" @click="resolve(a, 'done')">It was done</button>
              <button type="button" class="btn sm" :disabled="!!busy" @click="resolve(a, 'failed')">It was not done</button>
            </template>
          </div>
        </div>
        <!-- As tall as the controls it replaces, so that nothing below moves up. -->
        <p v-else class="decide decided" role="status">{{ decidedText(a) }}</p>
      </li>
      <li v-if="loaded && !cards.length" class="subtle none">Nothing waits for you.</li>
    </ul>
  </section>

  <section v-if="past.length">
    <h3 class="section-title">Journal</h3>
    <ul class="journal">
      <li v-for="a in past" :key="a.id">
        <details>
          <summary>
            <span class="chip" :class="ACTION_LABEL[a.status].tone">{{ ACTION_LABEL[a.status].label }}</span>
            <span>{{ toolLabel(a) }}</span>
            <span class="muted small">{{ names[a.employee] ?? a.employee }}, {{ dateTime(a.created_at) }}</span>
          </summary>
          <dl class="args">
            <template v-for="[k, v] in a.shown" :key="k">
              <dt>{{ fieldLabel(a, k) }}</dt>
              <dd>{{ v }}</dd>
            </template>
          </dl>
          <p v-if="a.decided_by" class="small muted">Decided by {{ a.decided_by }}, {{ dateTime(a.decided_at) }}</p>
          <p v-if="a.resolved_by" class="small muted">Outcome recorded by {{ a.resolved_by }}</p>
          <p v-if="a.comment" class="small">Comment: {{ a.comment }}</p>
          <p v-if="a.result" class="small result">{{ a.result }}</p>
          <p v-for="r in a.receipts" :key="r.source" class="small muted result">
            Receipt: {{ receiptText(r) }}, {{ dateTime(r.observed_at) }}
          </p>
        </details>
      </li>
    </ul>
    <button v-if="more" type="button" class="btn sm" @click="showOlder">Show older</button>
  </section>
</template>

<style scoped>
section + section {
  margin-top: var(--s5);
}
.actions,
.journal {
  list-style: none;
  margin: var(--s3) 0;
  padding: 0;
}
.action {
  display: flex;
  flex-direction: column;
  gap: var(--s3);
  padding: var(--s3);
  border: 1px solid var(--border);
  border-radius: var(--r-md);
}
.action + .action {
  margin-top: var(--s3);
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
.small {
  font-size: var(--fs-sm);
}
.note {
  margin: 0;
}
.none {
  padding: var(--s4);
  text-align: center;
}
.journal li {
  border-bottom: 1px solid var(--border);
}
.journal summary {
  padding: var(--s2) 0;
  cursor: pointer;
}
.journal summary > span {
  margin-right: var(--s2);
}
.journal .args,
.journal p {
  margin: 0 0 var(--s2);
}
.result {
  white-space: pre-wrap;
  overflow-wrap: anywhere;
}
@media (max-width: 599px) {
  .args {
    grid-template-columns: minmax(0, 1fr);
  }
}
</style>
