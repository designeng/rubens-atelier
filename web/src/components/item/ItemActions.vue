<script setup lang="ts">
import { computed, ref, watch } from "vue";
import type { ItemDetail } from "../../api/types";
import { useActionCards } from "../../composables/useActionCards";
import { useBoardStore } from "../../composables/useBoard";
import { needsDecision } from "../../employees";
import ActionCard from "../employees/ActionCard.vue";
import Field from "../ui/Field.vue";

// What the employee proposed in this task, decided right where its result is read. Keyed by the item.
const props = defineProps<{ item: ItemDetail; accepting: boolean }>();

const b = useBoardStore();
const error = ref("");
const { cards, comments, busy, by, noName, show, approve, reject, resolve } = useActionCards(
  "dBy",
  (text) => (error.value = text),
  () => load(),
);
const waiting = computed(() => cards.value.some(needsDecision));

async function load(): Promise<void> {
  const all = await b.api.listActions(b.slug.value, { item_id: props.item.id, limit: 500 });
  show(all.filter(needsDecision), all);
}
// The open task is replaced on every poll; the cards follow it. The board reports an API that is down.
watch(
  () => props.item,
  () => load().catch(() => {}),
  { immediate: true },
);
</script>

<template>
  <div v-if="cards.length" class="actions">
    <p v-if="accepting && waiting" class="unsettled" role="alert">
      <b>Accepting doesn't approve the employee's actions.</b> Decide on each of them here.
    </p>
    <div class="section-title">The employee's actions</div>
    <Field label="Your name" for="dBy" hint="For the journal of actions. It isn't verified.">
      <input id="dBy" v-model="by" maxlength="100" autocomplete="name" :aria-invalid="noName" aria-describedby="dBy-hint dBy-err" />
      <span id="dBy-err" class="err" role="alert">{{ noName ? "Write your name first: the journal records who decided." : "" }}</span>
    </Field>
    <ul>
      <ActionCard
        v-for="a in cards"
        :key="a.id"
        v-model:comment="comments[a.id]"
        :action="a"
        :who="b.employees.value.find((e) => e.slug === a.employee)?.name ?? a.employee"
        ids="d"
        :busy="!!busy"
        @approve="approve(a)"
        @reject="reject(a)"
        @resolve="resolve(a, $event)"
      />
    </ul>
    <p v-if="error" class="err" role="alert">{{ error }}</p>
  </div>
</template>

<style scoped>
.unsettled {
  margin: 0 0 var(--s3);
  padding: var(--s3);
  background: var(--danger-subtle);
  border: 1px solid color-mix(in srgb, var(--danger) 30%, transparent);
  border-radius: var(--r-md);
}
ul {
  list-style: none;
  margin: 0;
  padding: 0;
}
ul > :deep(.action + .action) {
  margin-top: var(--s3);
}
</style>
