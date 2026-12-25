<script setup lang="ts">
import { computed, nextTick, ref, watch } from "vue";
import { ApiError } from "../api/client";
import type { Repository } from "../api/types";
import { useBoardStore } from "../composables/useBoard";
import { slugOf } from "../employees";
import { repoFromInput } from "../format";
import { useFormErrors } from "../formErrors";
import AppDialog from "./ui/AppDialog.vue";
import Field from "./ui/Field.vue";
import Icon from "./ui/Icon.vue";

const b = useBoardStore();
const dlg = ref<InstanceType<typeof AppDialog>>();
const slug = ref("");
const installation = ref(""); // installation id, "" for the server token
const noRepo = ref(false); // only virtual employees work here
const repo = ref("");
const verify = ref("");
const repos = ref<Repository[]>([]);
const { err, fields, reset, onEdit, show, fail } = useFormErrors({ slug: "pSlug", repo: "pRepo", verify_command: "pVerify" });
// The short name follows the repository until somebody writes their own.
let suggested = "";
watch(repo, (value) => {
  const name = repoFromInput(value).split("/")[1];
  if (name && slug.value === suggested) slug.value = suggested = slugOf(name);
});
const busy = ref(false);

const gh = computed(() => b.github.value);
const live = computed(() => gh.value.installations.filter((i) => !i.suspended));

async function loadInstallations() {
  await b.refreshGithub();
  if (!live.value.some((i) => String(i.id) === installation.value)) {
    installation.value = live.value.length ? String(live.value[0].id) : "";
  }
}

async function loadRepos() {
  repos.value = [];
  const id = installation.value;
  if (!id) return;
  const list = await b.api.installationRepositories(Number(id));
  if (installation.value !== id) return;
  repos.value = list;
  if (list.length === 1) repo.value = list[0].full_name;
}

async function open() {
  reset();
  await loadInstallations();
  await loadRepos().catch(b.fail);
  dlg.value?.showModal();
  await nextTick();
  document.getElementById(noRepo.value ? "pSlug" : "pRepo")?.focus();
}

function reload() {
  loadInstallations().then(loadRepos).catch(b.fail);
}

async function create() {
  reset();
  const s = slug.value.trim();
  const r = (repo.value = repoFromInput(repo.value));
  if (!noRepo.value && !r) return show({ repo: "Repository: fill this in." });
  if (!s) return show({ slug: "Short name: fill this in." });
  busy.value = true;
  try {
    await b.createProject(
      noRepo.value
        ? { slug: s }
        : {
            slug: s,
            repo: r,
            verify_command: verify.value.trim() || null,
            installation_id: Number(installation.value) || null,
          },
    );
    dlg.value?.close();
    slug.value = repo.value = verify.value = suggested = "";
  } catch (e) {
    // The server's own refusals name no field: a taken name, or a repository it can't use.
    const code = e instanceof ApiError && !Object.keys(e.fields).length ? e.status : 0;
    if (code === 409) show({ slug: "Short name: another project already has it." });
    else if (code === 422) show({ repo: (e as ApiError).message });
    else fail(e);
  } finally {
    busy.value = false;
  }
}

defineExpose({ open });
</script>

<template>
  <AppDialog ref="dlg" title="New project">
    <form id="newProjectForm" novalidate @submit.prevent="create" @input="onEdit" @change="onEdit">
      <label class="check">
        <input v-model="noRepo" type="checkbox" />
        <span>No repository: only virtual employees work here</span>
      </label>
      <template v-if="!noRepo">
      <Field label="GitHub access" for="pInst">
        <select id="pInst" v-model="installation" @change="loadRepos().catch(b.fail)">
          <option v-for="i in live" :key="i.id" :value="String(i.id)">
            {{ i.account }} · {{ i.repository_selection === "all" ? "all repos" : "selected repos" }}
          </option>
          <option value="">Server token (HARNESS_GITHUB_TOKEN)</option>
        </select>
        <div class="hint">
          <template v-if="gh.install_url">
            <a :href="gh.install_url" target="_blank" rel="noopener">Install the app or change repositories <Icon name="external" :size="11" /></a>
            ·
            <button type="button" class="btn link" @click="reload">Refresh</button>
          </template>
          <template v-else-if="!gh.configured">The GitHub App is not configured on the server.</template>
        </div>
      </Field>
      <Field label="Repository" for="pRepo" hint="owner/name, or paste its GitHub address." :error="fields.repo">
        <input
          id="pRepo"
          v-model="repo"
          list="pRepos"
          autocomplete="off"
          :aria-invalid="!!fields.repo"
          aria-describedby="pRepo-hint"
          @change="repo = repoFromInput(repo)"
        />
        <datalist id="pRepos">
          <option v-for="r in repos" :key="r.full_name" :value="r.full_name"></option>
        </datalist>
      </Field>
      </template>
      <Field label="Short name" for="pSlug" hint="Used in links. Lowercase letters, digits and dashes." :error="fields.slug">
        <input id="pSlug" v-model="slug" pattern="[a-z0-9-]+" autocomplete="off" :aria-invalid="!!fields.slug" aria-describedby="pSlug-hint" />
      </Field>
      <template v-if="!noRepo">
      <Field label="Test command" for="pVerify" hint="Optional, e.g. make test. It runs before review." :error="fields.verify_command">
        <input id="pVerify" v-model="verify" class="mono" aria-describedby="pVerify-hint" />
      </Field>
      </template>
    </form>
    <template #footer>
      <span class="err" role="alert">{{ err }}</span>
      <button type="button" class="btn" @click="dlg?.close()">Cancel</button>
      <button type="submit" form="newProjectForm" class="btn primary" :disabled="busy">Create project</button>
    </template>
  </AppDialog>
</template>
