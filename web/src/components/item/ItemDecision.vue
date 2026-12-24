<script setup lang="ts">
import { computed, ref, watch } from "vue";
import type { ActionOut, ArtifactOut, Attention, RequestOut } from "../../api/types";
import { commentPrompt, decisionContext, missingText, optionClass, optionLabel } from "../../decisions";
import { drafts } from "../../drafts";
import { ACTION_LABEL, toolLabel } from "../../employees";
import Icon from "../ui/Icon.vue";

// What needs a person right now: the open request with its options, else the latest error.
const props = defineProps<{
  request: RequestOut | null;
  draftKey: string; // where the comment is kept until it is sent
  prUrl: string | null;
  latestError?: ArtifactOut;
  attention: Attention | null;
  artifacts: ArtifactOut[];
  busy: boolean;
  unsettled: ActionOut[]; // the task's actions that still wait for a person
  actionsHref: string;
}>();
const emit = defineEmits<{ answer: [request: RequestOut, option: string, comment: string] }>();

const comment = computed({ get: () => drafts.text(props.draftKey), set: (text) => drafts.set(props.draftKey, text) });
const box = ref<HTMLTextAreaElement>();
const problem = ref("");
watch([() => props.request?.id, comment], () => (problem.value = ""));

function choose(request: RequestOut, option: string): void {
  problem.value = missingText(option, comment.value);
  if (problem.value) box.value?.focus();
  else emit("answer", request, option, comment.value);
}
const context = computed(() => props.request && decisionContext(props.request, props.artifacts, props.attention));
// The merge itself happens on GitHub, so that is the main thing to do.
const mergeOnGithub = computed(() => (props.request?.options.includes("merged") ? props.prUrl : null));
</script>

<template>
  <section v-if="request" class="section decision" aria-labelledby="dDecision">
    <h3 id="dDecision" class="decision-title"><Icon name="alert" /> Decision needed</h3>
    <p class="decision-q">{{ request.question }}</p>
    <pre v-if="latestError" class="error">{{ latestError.content }}</pre>
    <div v-if="context">
      <div id="dContext" class="section-title">{{ context.title }}</div>
      <!-- Long output scrolls in place, so the buttons stay in reach. -->
      <div class="context" tabindex="0" role="region" aria-labelledby="dContext">{{ context.text }}</div>
    </div>
    <div v-if="unsettled.length" class="unsettled" role="alert">
      <p><b>Accepting doesn't approve the employee's actions.</b> Nothing below is done by it:</p>
      <ul>
        <li v-for="a in unsettled" :key="a.id">
          {{ toolLabel(a) }} · {{ ACTION_LABEL[a.status].label }}
        </li>
      </ul>
      <a :href="actionsHref">Open Actions</a>
    </div>
    <label for="dComment" class="sr-only">{{ commentPrompt(request.options) }}</label>
    <textarea
      id="dComment"
      ref="box"
      v-model="comment"
      rows="3"
      :placeholder="commentPrompt(request.options)"
      :aria-invalid="!!problem"
      aria-describedby="dComment-err"
    ></textarea>
    <span id="dComment-err" class="err" role="alert">{{ problem }}</span>
    <div class="row">
      <a v-if="mergeOnGithub" class="btn primary" :href="mergeOnGithub" target="_blank" rel="noopener">
        Open PR on GitHub <Icon name="external" :size="14" />
      </a>
      <button
        v-for="(o, n) in request.options"
        :key="o"
        type="button"
        class="btn"
        :class="optionClass(o, n)"
        :disabled="busy"
        @click="choose(request, o)"
      >
        {{ optionLabel(o) }}
      </button>
    </div>
  </section>
  <section v-else-if="latestError" class="section">
    <div class="section-title">Latest error</div>
    <pre class="error">{{ latestError.content }}</pre>
  </section>
  <section v-else-if="attention?.text" class="section">
    <p class="note">{{ attention.text }}</p>
  </section>
</template>

<style scoped>
.decision {
  padding: var(--s4);
  background: var(--warn-subtle);
  border: 1px solid color-mix(in srgb, var(--warn) 30%, transparent);
  border-radius: var(--r-md);
  display: flex;
  flex-direction: column;
  gap: var(--s3);
}
.decision-title {
  display: flex;
  align-items: center;
  gap: var(--s2);
  font-size: var(--fs-base);
  font-weight: 600;
  color: var(--warn);
}
.decision-q {
  margin: 0;
}
.unsettled {
  padding: var(--s3);
  background: var(--danger-subtle);
  border: 1px solid color-mix(in srgb, var(--danger) 30%, transparent);
  border-radius: var(--r-md);
}
.unsettled p,
.unsettled ul {
  margin: 0 0 var(--s2);
}
.context {
  max-height: min(260px, 35vh);
  overflow: auto;
  padding: var(--s3);
  background: var(--surface);
  border: 1px solid var(--border);
  border-radius: var(--r-sm);
  font-size: var(--fs-md);
  white-space: pre-wrap;
  overflow-wrap: anywhere;
}
.decision textarea {
  width: 100%;
}
.decision pre.error {
  max-height: 180px;
}
</style>
