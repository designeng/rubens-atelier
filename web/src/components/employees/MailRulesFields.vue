<script setup lang="ts">
import type { MailRules } from "../../api/types";
import { senderList } from "../../employees";
import Field from "../ui/Field.vue";

// Whose letters the employee sees and whom it writes to. The lists are edited as text, the rules keep them as lists.
const props = defineProps<{ rules: MailRules }>();
const rules = props.rules; // the form's own reactive copy, edited in place
const lines = (list: string[]) => list.join("\n");
const typed = (e: Event) => senderList((e.target as HTMLTextAreaElement).value);
const limit = (e: Event) => (rules.daily_limit = Number((e.target as HTMLInputElement).value) || null);
</script>

<template>
  <fieldset class="rules">
    <legend>Mailbox rules</legend>
    <p class="hint">
      Letters from senders these rules keep out don't exist for the employee. A sender's address can be forged, so keep checking
      what you approve.
    </p>
    <div class="field-row">
      <Field label="Write only to" for="eAllowed" hint="Whose letters it sees, too. Addresses and domains, one per line. Empty: anybody.">
        <textarea id="eAllowed" :value="lines(rules.allowed)" rows="3" placeholder="bob@example.com&#10;example.org" aria-describedby="eAllowed-hint" @change="rules.allowed = typed($event)"></textarea>
      </Field>
      <Field label="Never" for="eBlocked" hint="Wins over the list on the left.">
        <textarea id="eBlocked" :value="lines(rules.blocked)" rows="3" aria-describedby="eBlocked-hint" @change="rules.blocked = typed($event)"></textarea>
      </Field>
    </div>
    <label class="check">
      <input v-model="rules.skip_automated" type="checkbox" />
      <span>Don't answer programs <span class="hint">mailing lists, auto-replies, bounces, no-reply addresses</span></span>
    </label>
    <Field label="Letters a day, at most" for="eLimit" hint="Replies and new letters in any 24 hours. Empty: no limit.">
      <input id="eLimit" type="number" min="1" max="1000" :value="rules.daily_limit ?? ''" aria-describedby="eLimit-hint" @change="limit" />
    </Field>
    <Field label="Signature" for="eSignature" hint="Added to every letter before you approve it.">
      <textarea id="eSignature" v-model="rules.signature" rows="3" maxlength="1000" aria-describedby="eSignature-hint"></textarea>
    </Field>
  </fieldset>
</template>

<style scoped>
.rules {
  margin: 0 0 var(--s3);
  padding: 0;
  border: none;
}
legend {
  padding: 0;
  font-weight: 500;
}
p {
  margin: var(--s1) 0 var(--s2);
}
.check {
  margin-bottom: var(--s3);
}
</style>
