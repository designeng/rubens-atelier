// @vitest-environment happy-dom
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { type Component, createApp, defineComponent, h, nextTick, ref } from "vue";
import type { EmployeeOut, ItemDetail } from "../api/types";
import { type BoardStore, provideBoard } from "../composables/useBoard";
import { ApiError } from "../api/client";
import { draftKey, drafts } from "../drafts";
import NewItemDialog from "../components/NewItemDialog.vue";
import NewProjectDialog from "../components/NewProjectDialog.vue";
import SettingsDialog from "../components/SettingsDialog.vue";
import SchedulesTab from "../components/employees/SchedulesTab.vue";
import ItemEditForm from "../components/item/ItemEditForm.vue";

const settle = async () => {
  for (let i = 0; i < 5; i++) await nextTick();
};
const $ = <T extends HTMLElement>(css: string) => document.querySelector<T>(css)!;
const box = (label: string) =>
  [...document.querySelectorAll("label")].find((l) => l.textContent!.trim().startsWith(label))!.querySelector("input")!;

/** A person's click. The browser fires `input`, then `change`, and runs microtasks in between, so whatever
 *  `input` made Vue render is on the page before `change` is heard. A scripted click() skips that pause. */
async function pick(el: HTMLInputElement | HTMLSelectElement, value?: string) {
  if (el instanceof HTMLSelectElement) el.value = value!;
  else el.checked = el.type === "radio" || !el.checked;
  el.dispatchEvent(new Event("input", { bubbles: true }));
  await settle();
  el.dispatchEvent(new Event("change", { bubbles: true }));
  await settle();
}
async function type(el: HTMLInputElement, value: string) {
  el.value = value;
  el.dispatchEvent(new Event("input", { bubbles: true }));
  await settle();
}
async function submit() {
  $("form").dispatchEvent(new Event("submit", { bubbles: true, cancelable: true }));
  await settle();
}

const anna = { id: "e1", slug: "anna", name: "Anna", role: "sales", active: true, connectors: [], chat_channels: [] };
const boris = { ...anna, id: "e2", slug: "boris", name: "Boris" };
const deals = {
  name: "daily_deals", description: "", problem: null,
  steps: [{ state: "a", employee: "anna", task: "" }, { state: "b", employee: "boris", task: "" }],
  diagram: { nodes: [], edges: [] },
};
const broken = { ...deals, name: "weekly", problem: "process 'weekly' can't start: inactive: igor" };
const project = { slug: "demo", repo: "a/b", auto_merge: false, merge_without_ci: false, scope_check: true, budget_usd: null };
let unmount = () => {};

async function show(component: Component, props: object, store: object, api: object = {}) {
  const inner = ref<{ open?: () => unknown }>();
  const board = {
    slug: ref("demo"), view: ref("board"), projects: ref([project]), models: ref(null), board: ref({}),
    github: ref({ installations: [], configured: false, install_url: null }), refreshGithub: async () => {}, fail: vi.fn(),
    api: { listSchedules: async () => [], listEmployees: async () => [anna, boris], listProcesses: async () => [deals, broken], ...api },
    ...store,
  };
  const app = createApp(
    defineComponent(() => {
      provideBoard(board as unknown as BoardStore);
      return () => h(component, { ref: inner, ...props });
    }),
  );
  app.mount(document.body.appendChild(document.createElement("div")));
  unmount = () => app.unmount();
  await inner.value?.open?.();
  await settle();
}

beforeEach(() => {
  for (const key of [draftKey.schedule("demo"), draftKey.newItem("demo"), draftKey.editItem("demo", "i1")]) drafts.clear(key);
});
afterEach(() => {
  unmount();
  document.body.innerHTML = "";
});

describe("a form that clears its errors on input", () => {
  const schedules = async (api: object = {}) => {
    await show(SchedulesTab, { employees: [anna, boris] as unknown as EmployeeOut[], conversations: [] }, {}, api);
    $("button.primary").click();
    await settle();
  };

  it("schedule: weekdays, kind and employee can be picked", async () => {
    const createSchedule = vi.fn(async () => ({}));
    await schedules({ createSchedule });
    await pick(box("Sat"));
    expect(box("Sat").checked).toBe(true);
    await pick(box("Mon"));
    expect(box("Mon").checked).toBe(false);
    await pick($<HTMLSelectElement>("#schEmployee"), "boris");
    await pick(box("Once"));
    expect($("#schAt")).not.toBeNull();
    await pick(box("Regularly"));
    await type($("#schTitle"), "Digest");
    await submit();
    expect(createSchedule).toHaveBeenCalledWith("demo", expect.objectContaining({ employee: "boris", weekdays: [1, 2, 3, 4, 5] }));
  });

  it("schedule: a day can be picked while errors are shown, and clears them", async () => {
    await schedules();
    await submit();
    expect($("#schTitle-err")).not.toBeNull();
    await pick(box("Sat"));
    expect(box("Sat").checked).toBe(true);
    expect($("#schTitle-err")).toBeNull();
  });

  it("schedule: typing clears the errors at once", async () => {
    await schedules();
    await submit();
    await type($("#schTitle"), "D");
    expect($("#schTitle-err")).toBeNull();
  });

  it("project settings: every tick stays, also after an error", async () => {
    const updateProject = vi.fn().mockRejectedValueOnce(new ApiError("no", 422, { budget_usd: "Budget: no." }));
    await show(SettingsDialog, {}, { updateProject });
    await submit();
    expect($("#sBudget-err")).not.toBeNull();
    for (const label of ["Automerge", "Automerge without CI", "Compare the change"]) await pick(box(label));
    await submit();
    expect(updateProject).toHaveBeenLastCalledWith(
      expect.objectContaining({ auto_merge: true, scope_check: false }),
    );
  });

  it("new project: `no repository` stays, also after an error", async () => {
    await show(NewProjectDialog, {}, {});
    await submit();
    expect($("#pRepo-err")).not.toBeNull();
    await pick(box("No repository"));
    expect(box("No repository").checked).toBe(true);
    expect($("#pRepo")).toBeNull();
  });

  it("new story: the employee stays, also after an error", async () => {
    await show(NewItemDialog, {}, {});
    await submit();
    expect($("#iTitle-err")).not.toBeNull();
    await pick($<HTMLSelectElement>("#iEmployee"), "boris");
    expect($<HTMLSelectElement>("#iEmployee").value).toBe("boris");
  });

  it("new story: a process goes out as the workflow, one that can't start is not offered", async () => {
    const createItem = vi.fn(async () => {});
    await show(NewItemDialog, {}, { createItem });
    const who = $<HTMLSelectElement>("#iEmployee");
    const texts = [...who.options].filter((o) => o.value.startsWith("process:")).map((o) => [o.textContent!.trim(), o.disabled]);
    expect(texts).toEqual([["daily_deals: Anna → Boris", false], ["weekly: can't start: inactive: igor", true]]);
    await pick(who, "process:daily_deals");
    await type($("#iTitle"), "Deals");
    await submit();
    const sent = (createItem.mock.calls as unknown[][])[0][0];
    expect(sent).toMatchObject({ workflow: "daily_deals", start: true });
    expect(sent).not.toHaveProperty("employee");
  });

  it("schedule: a process is made with the days picked, and has no chat or mail", async () => {
    const createSchedule = vi.fn(async () => ({}));
    await schedules({ createSchedule });
    await pick($<HTMLSelectElement>("#schEmployee"), "process:daily_deals");
    expect($<HTMLSelectElement>("#schTarget").options.length).toBe(1);
    await pick(box("Sat"));
    await type($("#schTitle"), "Deals");
    await submit();
    expect(createSchedule).toHaveBeenCalledWith("demo", expect.objectContaining({ workflow: "daily_deals", weekdays: [0, 1, 2, 3, 4, 5] }));
    expect((createSchedule.mock.calls as unknown[][])[0][1]).not.toHaveProperty("employee");
  });

  it("story: blockers and urgency stay, also after an error beside them", async () => {
    const updateItem = vi.fn().mockRejectedValueOnce(new ApiError("no", 422, { priority: "Urgency: no." }));
    const item = { id: "i1", title: "T", body: "", priority: 0, blocked_by: [] } as unknown as ItemDetail;
    const other = { id: "i2", title: "Other", state: null };
    await show(ItemEditForm, { item }, { board: ref({ backlog: [other] }), updateItem });
    await submit();
    expect($("#eUrgency-err")).not.toBeNull();
    const urgency = $<HTMLSelectElement>("#eUrgency");
    const wanted = [...urgency.options].find((o) => !o.selected)!.value;
    await pick(urgency, wanted);
    expect(urgency.value).toBe(wanted);
    await pick(box("Other"));
    await submit();
    expect(updateItem).toHaveBeenLastCalledWith("i1", expect.objectContaining({ priority: Number(wanted), blocked_by: ["i2"] }));
  });
});
