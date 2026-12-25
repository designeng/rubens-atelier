import { nextTick, ref, watch } from "vue";
import { storage } from "../api/client";
import type { ActionOut } from "../api/types";
import { keepPlaces } from "../employees";
import { useBoardStore } from "./useBoard";

/** Cards of actions somebody decides on: in the Actions tab and in a task's decision box. `nameId` is
 *  the name field's element id; `after` reloads the list once a decision was sent. */
export function useActionCards(nameId: string, onError: (text: string) => void, after: () => Promise<unknown>) {
  const b = useBoardStore();
  const cards = ref<ActionOut[]>([]); // what waited when the cards were first shown or since, in that order
  const comments = ref<Record<string, string>>({});
  const busy = ref("");
  const by = ref(storage.get("name"));
  const noName = ref(false);
  watch(by, () => (noName.value = false));
  const message = (e: unknown) => (e instanceof Error ? e.message : String(e));

  const show = (open: ActionOut[], latest: ActionOut[]) => (cards.value = keepPlaces(cards.value, open, latest));

  async function decide(a: ActionOut, work: (name: string, comment: string) => Promise<ActionOut>) {
    const name = by.value.trim();
    if (!name) {
      noName.value = true;
      await nextTick();
      document.getElementById(nameId)?.focus();
      return;
    }
    busy.value = a.id;
    onError("");
    storage.set("name", name);
    try {
      const decided = await work(name, (comments.value[a.id] ?? "").trim());
      cards.value = cards.value.map((c) => (c.id === decided.id ? decided : c));
      delete comments.value[a.id];
    } catch (e) {
      onError(message(e)); // e.g. decided by somebody else meanwhile: the list shows it
    }
    await Promise.all([after(), b.refresh()]).catch((e) => onError(message(e)));
    busy.value = "";
  }

  const approve = (a: ActionOut) => decide(a, (name) => b.api.approveAction(a.id, a.digest, name));
  const reject = (a: ActionOut) => decide(a, (name, comment) => b.api.rejectAction(a.id, comment, name));
  const resolve = (a: ActionOut, outcome: "done" | "failed") =>
    decide(a, (name, comment) => b.api.resolveAction(a.id, outcome, comment, name));

  return { cards, comments, busy, by, noName, show, approve, reject, resolve };
}
