<script setup lang="ts">
import { computed, nextTick, ref, watch } from "vue";
import type { Column, ItemOut } from "../api/types";
import { canShowMoreDone, useBoardStore } from "../composables/useBoard";
import { AGENTS, filterBoard, isFiltering, NO_FILTER, reasons, type Filter } from "../filters";
import { NARROW, useMedia } from "../media";
import { toasts } from "../toasts";
import { URGENCY_LEVELS } from "../urgency";
import CardMenu from "./CardMenu.vue";
import ItemCard from "./ItemCard.vue";
import Icon from "./ui/Icon.vue";

const emit = defineEmits<{ "new-project": []; "new-item": []; token: [] }>();

// The server sends a refused sign-in back to the board with the reason in the address.
const LOGIN_ERRORS: Record<string, string> = {
  denied: "This GitHub account has no access to the board. Ask its owner to add your login.",
  failed: "GitHub sign-in didn't work. Try again.",
};
const loginError = LOGIN_ERRORS[new URLSearchParams(globalThis.location?.search).get("login_error") ?? ""];

const COLS: { col: Column; name: string; empty: string }[] = [
  { col: "backlog", name: "Backlog", empty: "Nothing waiting. New stories and imported issues land here." },
  { col: "working", name: "In progress", empty: "No agent is working right now." },
  { col: "needs_human", name: "Needs you", empty: "Nothing needs your decision." },
  { col: "done", name: "Done", empty: "Finished stories show up here." },
  { col: "failed", name: "Failed / cancelled", empty: "No failed or cancelled stories." },
];
const b = useBoardStore();
const narrow = useMedia(NARROW);

const filter = ref<Filter>({ ...NO_FILTER });
watch(b.slug, () => (filter.value = { ...NO_FILTER }));
const filtering = computed(() => isFiltering(filter.value));
const shown = computed(() => (b.board.value ? filterBoard(b.board.value, filter.value) : null));
const reasonChoices = computed(() => (b.board.value ? reasons(b.board.value) : []));
const moreFilters = ref(false); // phones show the selects on demand
// Done holds only the newest; a search can't find what isn't loaded.
const doneUnsearched = computed(() => filtering.value && !!b.board.value && b.doneTotal.value > b.board.value.done.length);

const total = (col: Column) => (col === "done" ? b.doneTotal.value : (b.board.value?.[col].length ?? 0));
const count = (col: Column) => (filtering.value ? `${shown.value?.[col].length ?? 0}/${total(col)}` : total(col));

// Phones show one column at a time. The first pick goes where attention is needed; then it is remembered for the tab session.
const STORE_KEY = "board-column";
const readStored = (): Column | null => {
  try {
    return sessionStorage.getItem(STORE_KEY) as Column | null;
  } catch {
    return null;
  }
};
const active = ref<Column | null>(readStored());
watch(
  () => b.board.value,
  (board) => {
    if (active.value || !board) return;
    active.value = board.needs_human.length ? "needs_human" : board.working.length ? "working" : "backlog";
  },
  { immediate: true },
);
function pick(col: Column): void {
  active.value = col;
  try {
    sessionStorage.setItem(STORE_KEY, col);
  } catch {
    /* storage unavailable */
  }
}
function onTabKey(e: KeyboardEvent): void {
  if (e.key !== "ArrowRight" && e.key !== "ArrowLeft") return;
  const i = COLS.findIndex((c) => c.col === active.value);
  const next = COLS[(i + (e.key === "ArrowRight" ? 1 : -1) + COLS.length) % COLS.length];
  pick(next.col);
  (document.getElementById(`tab-${next.col}`) as HTMLElement | null)?.focus();
}
const visible = computed(() => (narrow.value ? COLS.filter((c) => c.col === active.value) : COLS));

// Dragging a card to a column is a shortcut for the matching button; other moves belong to the workflow.
const DROPS: Record<string, (id: string) => Promise<void>> = {
  "failed>backlog": (id) => b.reopenItem(id),
  "backlog>working": (id) => b.startItem(id),
  "backlog>failed": (id) => b.cancelItem(id),
  "working>failed": (id) => b.cancelItem(id),
  "needs_human>failed": (id) => b.cancelItem(id),
};
// Why a column doesn't take the card dropped on it.
function refusal(from: Column, to: Column): string {
  if (to === "needs_human" || to === "done") return "Stories get there by the workflow itself, not by moving them.";
  if (from === "done") return "A finished story stays done.";
  if (from === "needs_human") return "Open the story and answer it to send it on.";
  if (from === "failed") return "Put it back in the backlog first.";
  return "Cancel the story first, then put it back in the backlog.";
}
const dragged = ref<{ id: string; from: Column } | null>(null);
const over = ref<Column | null>(null);
const canDrop = (to: Column) => !!dragged.value && !!DROPS[`${dragged.value.from}>${to}`];

function dragStart(e: DragEvent, id: string, from: Column): void {
  dragged.value = { id, from };
  if (e.dataTransfer) {
    e.dataTransfer.effectAllowed = "move";
    e.dataTransfer.setData("text/plain", id);
  }
}
function dragEnd(): void {
  dragged.value = null;
  over.value = null;
}
function dragOver(e: DragEvent, to: Column): void {
  if (!dragged.value || dragged.value.from === to) return;
  e.preventDefault(); // every other column takes the drop, if only to say why not
  over.value = canDrop(to) ? to : null;
}
function drop(e: DragEvent, to: Column): void {
  if (!dragged.value || dragged.value.from === to) return;
  e.preventDefault();
  const { id, from } = dragged.value;
  dragEnd();
  const move = DROPS[`${from}>${to}`];
  if (move) move(id);
  else toasts.push(refusal(from, to));
}
// For the skip links: show the column and move the focus into it.
async function focusColumn(col: Column): Promise<void> {
  if (narrow.value) pick(col);
  await nextTick();
  const lane = document.querySelector<HTMLElement>(`#board .col[data-col="${col}"]`);
  (lane?.querySelector<HTMLElement>(".card .open") ?? lane)?.focus();
  lane?.scrollIntoView({ block: "nearest", inline: "nearest" });
}
defineExpose({ focusColumn });
const open = (id: string) => b.openItem(id).catch(b.fail);

// Right click (or the Menu key) on a card: the story's actions without opening it.
const menu = ref<{ item: ItemOut; col: Column; x: number; y: number } | null>(null);
function openMenu(e: MouseEvent, item: ItemOut, col: Column): void {
  if ((e.target as Element).closest("a")) return; // the PR link keeps the browser's own menu
  e.preventDefault();
  // From the keyboard there is no pointer position: use the card's corner.
  const r = (e.currentTarget as Element).getBoundingClientRect();
  const keyboard = !e.clientX && !e.clientY;
  menu.value = { item, col, x: keyboard ? r.left : e.clientX, y: keyboard ? r.top : e.clientY };
}
</script>

<template>
  <main id="board" :class="{ narrow }">
    <div v-if="b.unauthorized.value" class="empty">
      <Icon name="key" :size="28" />
      <h2>Sign in to the board</h2>
      <template v-if="b.me.value.login_url">
        <p v-if="loginError" class="err" role="alert">{{ loginError }}</p>
        <p v-else>Sign in with the GitHub account that was given access to this board.</p>
        <a class="btn primary" :href="b.me.value.login_url">Sign in with GitHub</a>
        <button type="button" class="btn ghost" @click="emit('token')">Use an API token</button>
      </template>
      <template v-else>
        <p>The API needs a token. Enter the server's <code>HARNESS_API_TOKEN</code>; it stays in this browser.</p>
        <button type="button" class="btn primary" @click="emit('token')">Enter API token</button>
      </template>
    </div>
    <div v-else-if="b.loaded.value && !b.slug.value" class="empty">
      <Icon name="folder" :size="28" />
      <h2>No project yet</h2>
      <p>A project ties the board to a GitHub repository, where agents work on issues and open PRs. Without a repository it is for virtual employees.</p>
      <button type="button" class="btn primary" @click="emit('new-project')"><Icon name="plus" /> New project</button>
    </div>
    <template v-else>
      <div v-if="b.board.value" class="filters" role="search">
        <input v-model="filter.text" type="search" class="search" placeholder="Search titles or #issue" aria-label="Search titles or issue numbers" />
        <button v-if="narrow" type="button" class="btn sm" :aria-expanded="moreFilters" @click="moreFilters = !moreFilters">Filters</button>
        <template v-if="!narrow || moreFilters">
          <select v-model="filter.reason" aria-label="Why it needs you">
            <option value="">Any reason</option>
            <option v-for="r in reasonChoices" :key="r" :value="r">{{ r }}</option>
          </select>
          <select v-if="b.employees.value.length" v-model="filter.who" aria-label="Who does it">
            <option value="">Anyone</option>
            <option :value="AGENTS">Coding agents</option>
            <option v-for="e in b.employees.value" :key="e.id" :value="e.id">{{ e.name }}</option>
          </select>
          <select v-model="filter.urgency" aria-label="Urgency">
            <option value="">Any urgency</option>
            <option v-for="l in URGENCY_LEVELS" :key="l.value" :value="String(l.value)">{{ l.label }}</option>
          </select>
        </template>
        <button v-if="filtering" type="button" class="btn sm ghost" @click="filter = { ...NO_FILTER }">Clear</button>
        <span v-if="doneUnsearched" class="subtle">Done: only the newest {{ b.board.value.done.length }} are searched.</span>
      </div>
      <div v-if="narrow" class="col-tabs tabs" role="tablist" aria-label="Board columns" @keydown="onTabKey">
        <button
          v-for="c in COLS"
          :id="`tab-${c.col}`"
          :key="c.col"
          type="button"
          class="tab"
          role="tab"
          :data-col="c.col"
          :aria-selected="active === c.col"
          :tabindex="active === c.col ? 0 : -1"
          @click="pick(c.col)"
        >
          {{ c.col === "failed" ? "Failed" : c.name }}
          <span class="count">{{ count(c.col) }}</span>
        </button>
      </div>
      <div class="cols">
        <section
          v-for="c in visible"
          :key="c.col"
          class="col"
          :class="{ drop: over === c.col, droppable: dragged && canDrop(c.col) }"
          :data-col="c.col"
          :aria-labelledby="`col-${c.col}`"
          :role="narrow ? 'tabpanel' : undefined"
          tabindex="-1"
          @dragover="dragOver($event, c.col)"
          @dragleave="over === c.col && (over = null)"
          @drop="drop($event, c.col)"
        >
          <h2 :id="`col-${c.col}`" class="col-head" :class="{ 'sr-only': narrow }">
            <span class="col-dot"></span>{{ c.name }}
            <span class="col-count">{{ count(c.col) }}</span>
            <button
              v-if="c.col === 'backlog' && b.board.value"
              type="button"
              class="icon-btn ghost sm col-add"
              aria-label="New story"
              title="New story (N)"
              @click="emit('new-item')"
            >
              <Icon name="plus" :size="14" />
            </button>
          </h2>
          <div class="col-body">
            <template v-if="shown">
              <ItemCard
                v-for="i in shown[c.col]"
                :key="i.id"
                :item="i"
                :draggable="!narrow"
                :class="{ dragging: dragged?.id === i.id, current: b.openItemId.value === i.id }"
                @open="open(i.id)"
                @dragstart="dragStart($event, i.id, c.col)"
                @dragend="dragEnd"
                @contextmenu="openMenu($event, i, c.col)"
              />
              <p v-if="!shown[c.col].length" class="col-empty">{{ filtering ? "Nothing matches." : c.empty }}</p>
              <button
                v-if="c.col === 'done' && canShowMoreDone(b.doneTotal.value, b.board.value!.done.length, b.doneLimit.value)"
                type="button"
                class="btn ghost more"
                @click="b.showMoreDone()"
              >
                Show more · {{ b.doneTotal.value - b.board.value!.done.length }} left
              </button>
            </template>
            <template v-else>
              <div v-for="n in 3" :key="n" class="skeleton card-skel" :style="{ height: `${64 + ((n * 23) % 40)}px` }"></div>
            </template>
          </div>
        </section>
      </div>
    </template>
    <CardMenu v-if="menu" :key="`${menu.item.id}:${menu.x}:${menu.y}`" v-bind="menu" @close="menu = null" />
  </main>
</template>

<style scoped>
#board {
  flex: 1;
  min-height: 0;
  display: flex;
  flex-direction: column;
}
.filters {
  flex: none;
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: var(--s2);
  padding: var(--s3) var(--s4) 0;
  font-size: var(--fs-md);
}
.search {
  width: 260px;
}
#board.narrow .filters {
  padding: var(--s2) var(--s3);
}
#board.narrow .search {
  flex: 1;
  width: auto;
  min-width: 0;
}
#board.narrow .filters select {
  flex: 1 1 100%;
}
.cols {
  flex: 1;
  min-height: 0;
  display: grid;
  grid-template-columns: repeat(5, minmax(240px, 1fr));
  gap: var(--s3);
  padding: var(--s4);
  overflow-x: auto;
  scroll-snap-type: x proximity;
  scroll-padding: var(--s4);
}
/* Below 1280 px the lanes keep their width and scroll sideways; the next lane peeks in as a hint. */
@media (max-width: 1279px) {
  .cols {
    grid-template-columns: repeat(5, 264px);
  }
}
.col {
  display: flex;
  flex-direction: column;
  min-height: 0;
  background: var(--lane);
  border: 1px solid transparent;
  border-radius: var(--r-lg);
  scroll-snap-align: start;
  transition: border-color 0.12s, background 0.12s;
}
.col.droppable {
  border-style: dashed;
  border-color: var(--border-strong);
}
.col.drop {
  border-color: var(--accent);
  background: var(--accent-subtle);
}
.col-head {
  display: flex;
  align-items: center;
  gap: var(--s2);
  min-height: 44px;
  padding: var(--s2) var(--s2) var(--s2) var(--s3);
  font-size: var(--fs-sm);
  font-weight: 600;
  letter-spacing: 0.05em;
  text-transform: uppercase;
  color: var(--text-muted);
}
.col-dot {
  width: 8px;
  height: 8px;
  border-radius: 50%;
  background: var(--text-subtle);
}
[data-col="working"] .col-dot {
  background: var(--accent);
}
[data-col="needs_human"] .col-dot {
  background: var(--warn);
}
[data-col="done"] .col-dot {
  background: var(--ok);
}
[data-col="failed"] .col-dot {
  background: var(--danger);
}
[data-col="needs_human"] .col-head {
  color: var(--warn);
}
.col-count {
  font-variant-numeric: tabular-nums;
  color: var(--text-subtle);
  font-weight: 500;
}
.col-add {
  margin-left: auto;
}
.col-body {
  flex: 1;
  min-height: 0;
  overflow-y: auto;
  padding: 0 var(--s2) var(--s2);
  display: flex;
  flex-direction: column;
  gap: var(--s2);
  overscroll-behavior: contain;
}
.col-empty {
  margin: 0;
  padding: var(--s4) var(--s3);
  border: 1px dashed var(--border);
  border-radius: var(--r-md);
  color: var(--text-subtle);
  font-size: var(--fs-md);
  text-align: center;
}
.card-skel {
  flex: none;
}
.more {
  width: 100%;
  color: var(--text-muted);
}
.empty {
  margin: auto;
}
.empty code {
  font-size: var(--fs-sm);
}
/* One column at a time on phones; tabs switch between them. */
.col-tabs {
  flex: none;
  gap: 0;
  padding: 0 var(--s1);
  background: var(--bg);
}
.col-tabs {
  display: grid;
  grid-template-columns: repeat(5, 1fr);
}
.col-tabs .tab {
  flex-direction: column;
  justify-content: center;
  gap: 2px;
  min-height: 52px;
  padding: var(--s1) 2px;
  font-size: var(--fs-sm);
  white-space: normal;
  line-height: 1.2;
  text-align: center;
}
.col-tabs .tab[data-col="needs_human"] .count {
  background: var(--warn-subtle);
  color: var(--warn);
}
#board.narrow .cols {
  display: block;
  padding: var(--s3);
  overflow: auto;
}
#board.narrow .col {
  background: none;
  border: none;
  min-height: auto;
}
#board.narrow .col-body {
  padding: 0;
  overflow: visible;
}
</style>
