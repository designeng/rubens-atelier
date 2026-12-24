<script setup lang="ts">
import { computed, nextTick, onMounted, ref, watch } from "vue";
import type { ItemDetail } from "../../api/types";
import { useBoardStore } from "../../composables/useBoard";
import { changedFields, draftKey, drafts } from "../../drafts";
import { useFormErrors } from "../../formErrors";
import { URGENCY_LEVELS, urgencyLabel } from "../../urgency";
import Field from "../ui/Field.vue";

// Edit the story in place. A step waiting for a slot picks the changes up when it starts,
// a running one from the next agent step; a new priority reorders the queue right away.
const props = defineProps<{ item: ItemDetail }>();
const emit = defineEmits<{ close: [] }>();

const b = useBoardStore();
const base = {
  title: props.item.title,
  body: props.item.body,
  priority: props.item.priority,
  blocked_by: [...props.item.blocked_by],
};
// Only the changed fields are kept, so a draft picked up later doesn't undo what changed elsewhere meanwhile.
const key = draftKey.editItem(b.slug.value, props.item.id);
const draft = ref({ ...base, ...drafts.get<Partial<typeof base>>(key) });
const dirty = computed(() => changedFields(draft.value, base));
watch(dirty, (changed) => drafts.set(key, changed));
function cancel(): void {
  drafts.clear(key);
  emit("close");
}
// Items of the project that can be picked as blockers (the server rejects cycles).
const blockerChoices = computed(() => Object.values(b.board.value ?? {}).flat().filter((x) => x.id !== props.item.id));
const { err, fields, reset, show, fail } = useFormErrors({ title: "eTitle", priority: "eUrgency" });
// A priority set through the API may be none of the four words: it stays unless another is picked.
const custom = URGENCY_LEVELS.every((l) => l.value !== draft.value.priority) ? draft.value.priority : null;
const editBusy = ref(false);

onMounted(() => nextTick(() => document.getElementById("eTitle")?.focus()));

async function saveEdit(): Promise<void> {
  const d = draft.value;
  reset();
  if (!d.title.trim()) return show({ title: "Title: fill this in." });
  editBusy.value = true;
  try {
    await b.updateItem(props.item.id, {
      title: d.title.trim(),
      body: d.body,
      priority: d.priority,
      blocked_by: d.blocked_by,
    });
    drafts.clear(key);
    emit("close");
  } catch (e) {
    fail(e);
  } finally {
    editBusy.value = false;
  }
}
</script>

<template>
  <form class="section edit" novalidate @submit.prevent="saveEdit()" @input="reset">
    <p v-if="item.progress?.queued" class="note">Waiting for a slot: the agent starts with these changes.</p>
    <p v-else-if="item.progress?.task_id" class="note">An agent is running: changes apply from the next agent step.</p>
    <Field label="Title" for="eTitle" :error="fields.title">
      <input id="eTitle" v-model="draft.title" maxlength="300" required :aria-invalid="!!fields.title" />
    </Field>
    <Field label="Description" for="eBody"><textarea id="eBody" v-model="draft.body" rows="8"></textarea></Field>
    <Field label="Urgency" for="eUrgency" hint="More urgent work is picked up first." :error="fields.priority">
      <select id="eUrgency" v-model.number="draft.priority" aria-describedby="eUrgency-hint">
        <option v-if="custom !== null" :value="custom">{{ urgencyLabel(custom) }}</option>
        <option v-for="l in URGENCY_LEVELS" :key="l.value" :value="l.value">{{ l.label }}</option>
      </select>
    </Field>
    <Field label="Blocked by" for="eBlockedBy" hint="These must succeed before this story can start. Ctrl/⌘-click to pick several.">
      <select id="eBlockedBy" v-model="draft.blocked_by" multiple size="5" aria-describedby="eBlockedBy-hint">
        <option v-for="x in blockerChoices" :key="x.id" :value="x.id">{{ x.title }} · {{ x.state || "backlog" }}</option>
      </select>
    </Field>
    <div class="row">
      <span class="err" role="alert">{{ err }}</span>
      <span class="spacer"></span>
      <button type="button" class="btn" @click="cancel()">{{ dirty ? "Discard changes" : "Cancel" }}</button>
      <button type="submit" class="btn primary" :disabled="editBusy">Save changes</button>
    </div>
  </form>
</template>

<style scoped>
.edit .row {
  margin-top: var(--s2);
}
</style>
