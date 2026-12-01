<script setup lang="ts">
import { computed, nextTick, onBeforeUnmount, onMounted, ref } from "vue";
import type { Column, ItemOut } from "../api/types";
import { useBoardStore } from "../composables/useBoard";
import { canCancel, canDelete } from "../format";
import Icon from "./ui/Icon.vue";

// The context menu of a board card, at the pointer. The column is the one the card was in when it opened.
const props = defineProps<{ item: ItemOut; col: Column; x: number; y: number }>();
const emit = defineEmits<{ close: [] }>();
const b = useBoardStore();
const startable = computed(() => props.col === "backlog");

const panel = ref<HTMLElement>();
const pos = ref({ left: props.x, top: props.y });
let returnFocus: HTMLElement | null = null;
const items = () => [...(panel.value?.querySelectorAll<HTMLElement>("[role=menuitem]:not(:disabled)") ?? [])];

function close(refocus = true): void {
  if (refocus && returnFocus?.isConnected) returnFocus.focus();
  emit("close");
}
function choose(action: () => unknown): void {
  close();
  void action();
}
function onKey(e: KeyboardEvent): void {
  // The open story drawer also closes on Esc: this Esc belongs to the menu.
  if (e.key === "Escape") {
    e.stopPropagation();
    close();
    return;
  }
  if (e.key === "Tab") return close(false);
  if (!["ArrowDown", "ArrowUp", "Home", "End"].includes(e.key)) return;
  e.preventDefault();
  const list = items();
  const i = list.indexOf(document.activeElement as HTMLElement);
  const next =
    e.key === "Home" ? 0 : e.key === "End" ? list.length - 1 : (i + (e.key === "ArrowDown" ? 1 : -1) + list.length) % list.length;
  list[next]?.focus();
}
function onOutside(e: Event): void {
  if (!panel.value?.contains(e.target as Node)) close(false);
}
const dismiss = () => close(false);

onMounted(async () => {
  returnFocus = document.activeElement as HTMLElement | null;
  document.addEventListener("pointerdown", onOutside, true);
  addEventListener("resize", dismiss);
  addEventListener("scroll", dismiss, true);
  await nextTick();
  // Keep the whole menu inside the viewport.
  const r = panel.value!.getBoundingClientRect();
  const gap = 8;
  pos.value = {
    left: Math.max(gap, Math.min(props.x, innerWidth - r.width - gap)),
    top: Math.max(gap, Math.min(props.y, innerHeight - r.height - gap)),
  };
  items()[0]?.focus({ preventScroll: true });
});
onBeforeUnmount(() => {
  document.removeEventListener("pointerdown", onOutside, true);
  removeEventListener("resize", dismiss);
  removeEventListener("scroll", dismiss, true);
});
</script>

<template>
  <div
    ref="panel"
    class="pop-panel card-menu"
    role="menu"
    :aria-label="`Actions for ${item.title}`"
    :style="{ left: `${pos.left}px`, top: `${pos.top}px` }"
    @keydown="onKey"
    @contextmenu.prevent
  >
    <button type="button" class="menu-item" role="menuitem" @click="choose(() => b.openItem(item.id).catch(b.fail))">
      <Icon name="external" /> Open
    </button>
    <button
      v-if="startable"
      type="button"
      class="menu-item"
      role="menuitem"
      :disabled="item.blocked.length > 0"
      :title="item.blocked.length ? `Blocked by ${item.blocked.join(', ')}` : undefined"
      @click="choose(() => b.startItem(item.id))"
    >
      <Icon name="play" /> Start
    </button>
    <button v-if="col === 'failed'" type="button" class="menu-item" role="menuitem" @click="choose(() => b.reopenItem(item.id))">
      <Icon name="undo" /> Back to backlog
    </button>
    <template v-if="canCancel(col) || canDelete(col)">
      <div class="menu-sep" role="separator"></div>
      <button v-if="canCancel(col)" type="button" class="menu-item danger" role="menuitem" @click="choose(() => b.cancelItem(item.id))">
        <Icon name="stop" /> Cancel story
      </button>
      <button
        v-if="canDelete(col)"
        type="button"
        class="menu-item danger"
        role="menuitem"
        @click="choose(() => b.deleteItem(item.id, item.title))"
      >
        <Icon name="trash" /> Delete…
      </button>
    </template>
  </div>
</template>

<style scoped>
.card-menu {
  position: fixed;
  top: 0;
}
.menu-item:disabled {
  opacity: 0.5;
}
</style>
