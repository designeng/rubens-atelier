<script setup lang="ts">
import { computed, nextTick, ref, watch } from "vue";
import type { EmployeeOut, ProcessOut } from "../api/types";
import { useBoardStore } from "../composables/useBoard";
import { draftKey, drafts } from "../drafts";
import { assignee, processText, processValue } from "../employees";
import { DEFAULT_URGENCY, URGENCY_LEVELS } from "../urgency";
import { budgetValue } from "../format";
import { useFormErrors } from "../formErrors";
import ProcessDiagram from "./ProcessDiagram.vue";
import AppDialog from "./ui/AppDialog.vue";
import Field from "./ui/Field.vue";

const emit = defineEmits<{ created: []; "add-employee": [] }>();
const b = useBoardStore();
const dlg = ref<InstanceType<typeof AppDialog>>();
const title = ref("");
const body = ref("");
const budget = ref<string | number>("");
const urgency = ref(DEFAULT_URGENCY);
const model = ref("");
const employees = ref<EmployeeOut[]>([]);
const processes = ref<ProcessOut[]>([]);
const employee = ref(""); // slug, or a process (see assignee); "" = the coding agents
const process = computed(() => processes.value.find((p) => processValue(p.name) === employee.value));
const hasRepo = computed(() => !!b.projects.value.find((p) => p.slug === b.slug.value)?.repo);
const { err, fields, reset, onEdit, show, fail } = useFormErrors({ title: "iTitle", budget_usd: "iBudget" });
const asked = ref(false); // the employees have arrived
// No repository and no employee: there is nobody to do a story, which is said before anything is typed.
const nobody = computed(() => asked.value && !hasRepo.value && !employees.value.length);
function addEmployee() {
  dlg.value?.close();
  emit("add-employee");
}
const busy = ref(false);
const busyStart = ref(true);

// What is typed stays in the browser until the story is created or the draft discarded.
interface Draft {
  title: string;
  body: string;
  budget: string | number;
  urgency: number;
  model: string;
  employee: string;
}
let key = "";
const typed = computed(() => !!(title.value.trim() || body.value.trim()));
watch([title, body, budget, urgency, model, employee], () => {
  if (!key) return;
  const draft: Draft = {
    title: title.value,
    body: body.value,
    budget: budget.value,
    urgency: urgency.value,
    model: model.value,
    employee: employee.value,
  };
  drafts.set(key, typed.value ? draft : null);
});
function discard() {
  drafts.clear(key);
  key = "";
  dlg.value?.close();
}

function open(initialTitle = "", initialEmployee = "") {
  key = draftKey.newItem(b.slug.value);
  const draft = drafts.get<Draft>(key);
  const wanted = initialEmployee || draft?.employee;
  title.value = draft?.title || initialTitle;
  body.value = draft?.body ?? "";
  budget.value = draft?.budget ?? "";
  urgency.value = draft?.urgency ?? DEFAULT_URGENCY;
  model.value = draft?.model ?? "";
  reset();
  employee.value = "";
  employees.value = processes.value = [];
  asked.value = false;
  const slug = b.slug.value;
  Promise.all([b.api.listEmployees(slug), b.api.listProcesses(slug)])
    .then(([list, found]) => {
      if (b.slug.value !== slug) return;
      processes.value = found;
      employees.value = list.filter((e) => e.active);
      asked.value = true;
      const known = [...employees.value.map((e) => e.slug), ...found.filter((p) => !p.problem).map((p) => processValue(p.name))];
      if (known.some((v) => v === wanted)) employee.value = wanted!;
      else if (!hasRepo.value) employee.value = employees.value[0]?.slug ?? "";
    })
    .catch(b.fail);
  dlg.value?.showModal();
  nextTick(() => document.getElementById("iTitle")?.focus());
}

async function create(start: boolean) {
  reset();
  const t = title.value.trim();
  if (!t) return show({ title: "Title: fill this in." });
  if (!hasRepo.value && !employee.value) {
    err.value = "This project has no repository: add a virtual employee first";
    return;
  }
  busy.value = true;
  busyStart.value = start;
  try {
    await b.createItem({
      title: t,
      body: body.value,
      budget_usd: budgetValue(budget.value),
      priority: urgency.value,
      model: model.value || null,
      ...(employee.value && assignee(employee.value)),
      start,
    });
    discard();
    emit("created");
  } catch (e) {
    fail(e);
  } finally {
    busy.value = false;
  }
}

defineExpose({ open });
</script>

<template>
  <AppDialog ref="dlg" :title="`New story in ${b.slug.value}`" size="md">
    <div v-if="nobody" class="note" role="status">
      This project has no repository, so a virtual employee has to do the work, and it has none yet.
      <button type="button" class="btn sm" @click="addEmployee">Add an employee</button>
    </div>
    <form id="newItemForm" novalidate @submit.prevent="create(true)" @input="onEdit" @change="onEdit">
      <Field label="Title" for="iTitle" :error="fields.title">
        <input id="iTitle" v-model="title" maxlength="300" required :aria-invalid="!!fields.title" />
      </Field>
      <Field label="Description" for="iBody" hint="What to build and how to tell it is done (acceptance criteria).">
        <textarea id="iBody" v-model="body" rows="8" aria-describedby="iBody-hint"></textarea>
      </Field>
      <Field v-if="employees.length" label="Who does it" for="iEmployee">
        <select id="iEmployee" v-model="employee">
          <option v-if="hasRepo" value="">Coding agents</option>
          <option v-for="e in employees" :key="e.id" :value="e.slug">{{ e.name }} ({{ e.role }})</option>
          <optgroup v-if="processes.length" label="Several, in turn">
            <option v-for="p in processes" :key="p.name" :value="processValue(p.name)" :disabled="!!p.problem" :title="p.description">
              {{ processText(p, employees) }}
            </option>
          </optgroup>
        </select>
      </Field>
      <ProcessDiagram v-if="process" :key="process.name" class="process" :diagram="process.diagram" :employees="employees" />
      <div class="field-row">
        <Field label="Urgency" for="iUrgency" hint="More urgent work is picked up first.">
          <select id="iUrgency" v-model.number="urgency" aria-describedby="iUrgency-hint">
            <option v-for="l in URGENCY_LEVELS" :key="l.value" :value="l.value">{{ l.label }}</option>
          </select>
        </Field>
        <Field label="Budget, $" for="iBudget" hint="Empty: no limit." :error="fields.budget_usd">
          <input id="iBudget" v-model="budget" type="number" min="0.01" step="any" placeholder="No limit" aria-describedby="iBudget-hint" />
        </Field>
      </div>
      <Field label="Model" for="iModel" hint="Empty: the default. Can be changed later.">
        <select id="iModel" v-model="model" aria-describedby="iModel-hint">
          <option value="">Default<template v-if="b.models.value"> ({{ b.models.value.default }})</template></option>
          <option v-for="m in b.models.value?.models ?? []" :key="m" :value="m">{{ m }}</option>
        </select>
      </Field>
    </form>
    <template #footer>
      <span class="err" role="alert">{{ err }}</span>
      <button type="button" class="btn" @click="discard()">{{ typed ? "Discard" : "Cancel" }}</button>
      <button type="button" class="btn" :disabled="busy || nobody" title="Add to the backlog without starting" @click="create(false)">
        <span v-if="busy && !busyStart" class="spin"></span>Create
      </button>
      <button type="submit" form="newItemForm" class="btn primary" :disabled="busy || nobody">
        <span v-if="busy && busyStart" class="spin"></span>Create &amp; start
      </button>
    </template>
  </AppDialog>
</template>

<style scoped>
.process {
  margin-bottom: var(--s4);
}
</style>
