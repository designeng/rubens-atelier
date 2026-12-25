<script setup lang="ts">
import { computed, ref } from "vue";
import type { ItemOut } from "../../api/types";
import { stateLabel } from "../../format";

// Picks the stories that must succeed first: a search over the titles, a tick for each.
const props = defineProps<{ choices: ItemOut[] }>();
const picked = defineModel<string[]>({ required: true });

const LIMIT = 30;
const search = ref("");
const found = computed(() => {
  const text = search.value.trim().toLowerCase();
  const matching = props.choices.filter((x) => !text || x.title.toLowerCase().includes(text) || `#${x.issue}` === text);
  // The picked ones first, so that they can be seen and unticked.
  const chosen = props.choices.filter((x) => picked.value.includes(x.id));
  const rest = matching.filter((x) => !picked.value.includes(x.id));
  return { list: [...chosen, ...rest.slice(0, LIMIT)], hidden: Math.max(0, rest.length - LIMIT) };
});
</script>

<template>
  <input
    id="eBlockedBy"
    v-model="search"
    type="search"
    placeholder="Search stories"
    autocomplete="off"
    aria-describedby="eBlockedBy-hint"
    @keydown.enter.prevent
  />
  <ul class="blockers">
    <li v-for="x in found.list" :key="x.id">
      <label class="check">
        <input v-model="picked" type="checkbox" :value="x.id" />
        <span>{{ x.title }} <span class="subtle">· {{ x.state ? stateLabel(x.state) : "backlog" }}</span></span>
      </label>
    </li>
    <li v-if="!found.list.length" class="subtle">Nothing matches.</li>
    <li v-if="found.hidden" class="subtle">{{ found.hidden }} more: search to narrow the list.</li>
  </ul>
</template>

<style scoped>
.blockers {
  list-style: none;
  margin: 0;
  padding: var(--s2);
  max-height: 180px;
  overflow: auto;
  border: 1px solid var(--border);
  border-radius: var(--r-sm);
  font-size: var(--fs-md);
}
.blockers li + li {
  margin-top: var(--s1);
}
</style>
