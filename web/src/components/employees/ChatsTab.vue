<script setup lang="ts">
import { ref } from "vue";
import type { ConversationOut, MessageOut } from "../../api/types";
import { useBoardStore } from "../../composables/useBoard";
import { dateTime } from "../../employees";

const props = defineProps<{ conversations: ConversationOut[]; names: Record<string, string>; reload: () => Promise<void> }>();
const emit = defineEmits<{ error: [text: string] }>();
const PAGE = 100; // the server default
const b = useBoardStore();
const current = ref<ConversationOut | null>(null);
const messages = ref<MessageOut[]>([]);
const more = ref(false);
const message = (e: unknown) => (e instanceof Error ? e.message : String(e));

async function show(c: ConversationOut) {
  current.value = c;
  messages.value = [];
  await older();
}

async function older() {
  const c = current.value;
  if (!c) return;
  emit("error", "");
  try {
    const page = await b.api.listMessages(c.id, messages.value[0]?.id);
    if (current.value?.id !== c.id) return;
    messages.value = [...page, ...messages.value];
    more.value = page.length === PAGE;
  } catch (e) {
    emit("error", message(e));
  }
}

async function close(c: ConversationOut) {
  const text = `Take ${c.contact}'s access to ${props.names[c.employee] ?? c.employee} away? Undecided actions of this chat are withdrawn. A new invite lets them back in.`;
  if (!confirm(text)) return;
  try {
    await b.api.closeConversation(c.id);
    current.value = null;
    await props.reload();
  } catch (e) {
    emit("error", message(e));
  }
}
</script>

<template>
  <template v-if="current">
    <div class="row">
      <button type="button" class="btn sm" @click="current = null">Back</button>
      <b>{{ current.contact }} and {{ names[current.employee] ?? current.employee }}</b>
      <span class="spacer"></span>
      <button v-if="current.active" type="button" class="btn sm danger" @click="close(current)">Close access</button>
    </div>
    <button v-if="more" type="button" class="btn sm older" @click="older">Show older</button>
    <ol class="messages">
      <li v-for="m in messages" :key="m.id" :class="m.direction">
        <div class="muted small">
          {{ m.direction === "in" ? current.contact : (names[current.employee] ?? current.employee) }}, {{ dateTime(m.created_at) }}
          <span v-if="m.error" class="chip bad" :title="m.error">not delivered</span>
        </div>
        <div class="text">{{ m.text }}</div>
      </li>
    </ol>
  </template>
  <template v-else>
    <p class="muted intro">Everybody with the API token can read these conversations.</p>
    <table v-if="conversations.length" class="table">
      <thead>
        <tr><th>Colleague</th><th>Employee</th><th>Last message</th><th></th></tr>
      </thead>
      <tbody>
        <tr v-for="c in conversations" :key="c.id">
          <td>{{ c.contact }} <span v-if="!c.active" class="chip">closed</span></td>
          <td>{{ names[c.employee] ?? c.employee }}</td>
          <td>{{ dateTime(c.last_message_at) || "none" }}</td>
          <td class="num"><button type="button" class="btn sm" @click="show(c)">Read</button></td>
        </tr>
      </tbody>
    </table>
    <p v-else class="subtle none">No chats yet. Invite a colleague on the Employees tab.</p>
  </template>
</template>

<style scoped>
.intro {
  margin: 0 0 var(--s3);
}
.small {
  font-size: var(--fs-sm);
}
.older {
  margin-top: var(--s3);
}
.messages {
  list-style: none;
  margin: var(--s3) 0 0;
  padding: 0;
}
.messages li {
  max-width: 85%;
  margin-bottom: var(--s3);
  padding: var(--s2) var(--s3);
  border-radius: var(--r-md);
  background: var(--surface-2);
}
.messages li.out {
  margin-left: auto;
  background: var(--accent-subtle);
}
.text {
  white-space: pre-wrap;
  overflow-wrap: anywhere;
}
.none {
  padding: var(--s4);
  text-align: center;
}
</style>
