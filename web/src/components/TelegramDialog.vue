<script setup lang="ts">
import { ref } from "vue";
import type { TelegramToken } from "../api/types";
import { useBoardStore } from "../composables/useBoard";
import { toasts } from "../toasts";
import AppDialog from "./ui/AppDialog.vue";
import Field from "./ui/Field.vue";

const b = useBoardStore();
const dlg = ref<InstanceType<typeof AppDialog>>();
const state = ref<TelegramToken | null>(null);
const value = ref("");
const err = ref("");
const busy = ref(false);

async function open() {
  state.value = null;
  value.value = "";
  err.value = "";
  try {
    state.value = await b.api.telegramToken();
  } catch (e) {
    b.fail(e);
    return;
  }
  dlg.value?.showModal();
}

async function run(action: () => Promise<void>) {
  busy.value = true;
  err.value = "";
  try {
    await action();
  } catch (e) {
    err.value = e instanceof Error ? e.message : String(e);
  } finally {
    busy.value = false;
  }
}

const save = () =>
  run(async () => {
    const saved = await b.api.saveTelegramToken(value.value.trim());
    state.value = saved;
    value.value = "";
    toasts.push(`Token of @${saved.bot} saved`, "success");
  });

const remove = () =>
  run(async () => {
    await b.api.deleteTelegramToken();
    state.value = await b.api.telegramToken();
  });

defineExpose({ open });
</script>

<template>
  <AppDialog ref="dlg" title="Telegram bot">
    <template v-if="state">
      <p v-if="state.source === 'env'" class="muted">The token comes from <code>HARNESS_TELEGRAM_TOKEN</code> on the server.</p>
      <p v-else-if="state.source === 'saved'" class="muted">A token ending in <code>{{ state.hint }}</code> is saved.</p>
      <p v-else-if="state.source === 'unreadable'" class="err">
        The saved token can't be read with the server's <code>HARNESS_SECRETS_KEY</code>. Save it again.
      </p>
      <p v-else class="muted">No token yet. Create a bot with @BotFather.</p>
      <p v-if="state.blocked && state.source !== 'env'" class="muted">{{ state.blocked }}</p>
      <form v-if="!state.blocked" id="telegramForm" @submit.prevent="save">
        <Field label="Bot token" for="tgToken" hint="Stored encrypted and never shown again. The chat process picks it up within seconds.">
          <input id="tgToken" v-model="value" type="password" autocomplete="off" required aria-describedby="tgToken-hint" />
        </Field>
      </form>
      <p v-if="err" class="err" role="alert">{{ err }}</p>
    </template>
    <template #footer>
      <button
        v-if="state?.source === 'saved' || state?.source === 'unreadable'"
        type="button"
        class="btn"
        :disabled="busy"
        @click="remove"
      >
        Remove saved token
      </button>
      <button type="button" class="btn" @click="dlg?.close()">Close</button>
      <button v-if="state && !state.blocked" type="submit" form="telegramForm" class="btn primary" :disabled="busy">Save</button>
    </template>
  </AppDialog>
</template>

<style scoped>
.err {
  color: var(--danger);
}
</style>
