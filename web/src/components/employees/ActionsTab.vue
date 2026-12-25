<script setup lang="ts">
import { computed, ref, watch } from "vue";
import type { ActionOut } from "../../api/types";
import { useActionCards } from "../../composables/useActionCards";
import { itemHash, useBoardStore } from "../../composables/useBoard";
import { ACTION_LABEL, dateTime, fieldLabel, needsDecision, receiptText, toolLabel } from "../../employees";
import Field from "../ui/Field.vue";
import ActionCard from "./ActionCard.vue";

// What employees want to change outside the harness. Everything the action will do is on its card, and
// approving sends the digest of exactly that card.
defineProps<{ names: Record<string, string> }>();
const emit = defineEmits<{ error: [text: string] }>();

const PAGE = 30;
const b = useBoardStore();
const journal = ref<ActionOut[]>([]);
const older = ref<ActionOut[]>([]);
const more = ref(false);
const loaded = ref(false);
const message = (e: unknown) => (e instanceof Error ? e.message : String(e));
const { cards, comments, busy, by, noName, show, approve, reject, resolve } = useActionCards(
  "aBy",
  (text) => emit("error", text),
  () => {
    older.value = []; // the journal is read again from its first page
    return load();
  },
);

const waiting = computed(() => cards.value.filter(needsDecision).length);
const past = computed(() => {
  const above = new Set(cards.value.map((a) => a.id));
  return [...journal.value, ...older.value].filter((a) => !needsDecision(a) && !above.has(a.id));
});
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
  show(open, [...latest, ...rest]);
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
      <ActionCard
        v-for="a in cards"
        :key="a.id"
        v-model:comment="comments[a.id]"
        :action="a"
        :who="names[a.employee] ?? a.employee"
        ids="c"
        :busy="!!busy"
        :task-href="a.item_id ? itemHash(a.item_id, 'overview', b.slug.value, b.view.value) : undefined"
        @approve="approve(a)"
        @reject="reject(a)"
        @resolve="resolve(a, $event)"
      />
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
.actions > :deep(.action + .action) {
  margin-top: var(--s3);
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
