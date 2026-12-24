import { reactive } from "vue";

// Text typed into a form and not sent yet. It is kept in this browser until it is sent or discarded, so
// closing a panel, opening another card or reloading the page loses nothing.
const PREFIX = "draft:";
export const DRAFT_TTL_MS = 30 * 24 * 3600 * 1000; // a draft of something long gone doesn't stay forever

export const draftKey = {
  newItem: (project: string) => `new-item:${project}`,
  editItem: (project: string, item: string) => `edit-item:${project}:${item}`,
  // By request: an answer to one question must not turn up under the next one.
  decision: (project: string, item: string, request: string) => `decision:${project}:${item}:${request}`,
  comment: (project: string, item: string) => `comment:${project}:${item}`,
  schedule: (project: string) => `schedule:${project}`,
  note: (project: string, note = "new") => `note:${project}:${note}`,
};

type Store = Pick<Storage, "getItem" | "setItem" | "removeItem" | "key" | "length">;

export function createDrafts(store: Store | null, now: () => number = Date.now) {
  // The reactive copy is what the forms read; it also keeps drafts for the page's life if storage is off or full.
  const kept = reactive(new Map<string, unknown>());

  // A stored entry as another tab or an earlier visit left it.
  function load(key: string, raw: string | null): void {
    let entry: { at?: unknown; value?: unknown } | null = null;
    try {
      entry = raw === null ? null : JSON.parse(raw);
    } catch {
      /* not a draft */
    }
    if (typeof entry?.at === "number" && now() - entry.at < DRAFT_TTL_MS && entry.value != null) kept.set(key, entry.value);
    else kept.delete(key);
  }

  function set(key: string, value: unknown): void {
    if (value == null || value === "") kept.delete(key);
    else kept.set(key, value);
    try {
      if (kept.has(key)) store?.setItem(PREFIX + key, JSON.stringify({ at: now(), value }));
      else store?.removeItem(PREFIX + key);
    } catch {
      /* storage unavailable or full */
    }
  }

  try {
    const names = Array.from({ length: store?.length ?? 0 }, (_, i) => store!.key(i)).filter((k) => k?.startsWith(PREFIX));
    for (const name of names as string[]) {
      const key = name.slice(PREFIX.length);
      load(key, store!.getItem(name));
      if (!kept.has(key)) store!.removeItem(name);
    }
  } catch {
    /* storage unavailable */
  }

  return {
    get: <T>(key: string): T | null => (kept.get(key) as T | undefined) ?? null,
    text: (key: string): string => (typeof kept.get(key) === "string" ? (kept.get(key) as string) : ""),
    has: (key: string): boolean => kept.has(key),
    set,
    clear: (key: string): void => set(key, null),
    /** Another tab changed a draft: what it sent must not be offered here again. */
    sync(name: string | null, raw: string | null): void {
      if (name?.startsWith(PREFIX)) load(name.slice(PREFIX.length), raw);
    },
  };
}

function browserStorage(): Storage | null {
  try {
    return localStorage;
  } catch {
    return null;
  }
}

export const drafts = createDrafts(browserStorage());
if (typeof window !== "undefined") window.addEventListener("storage", (e) => drafts.sync(e.key, e.newValue));

/** The fields of a form that differ from what it started with; null when none does. */
export function changedFields<T extends object>(form: T, base: T): Partial<T> | null {
  const changed = (Object.keys(form) as (keyof T)[]).filter((k) => JSON.stringify(form[k]) !== JSON.stringify(base[k]));
  return changed.length ? (Object.fromEntries(changed.map((k) => [k, form[k]])) as Partial<T>) : null;
}
