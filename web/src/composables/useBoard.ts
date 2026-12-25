import { inject, onMounted, onUnmounted, provide, ref, type InjectionKey } from "vue";
import { ApiError, createClient, storage } from "../api/client";
import { stopWarning } from "../format";
import { toasts } from "../toasts";
import type {
  Board,
  Me,
  EmployeeOut,
  GithubApp,
  ImportResult,
  ItemDetail,
  ItemIn,
  ItemOut,
  ItemPatch,
  Models,
  ProjectIn,
  ProjectOut,
  ProjectPatch,
  RequestOut,
  SchedulerLimits,
  SchedulerStatus,
} from "../api/types";

export const POLL_MS = 5000;
export const MAX_DONE = 500; // the server maximum
export const DONE_PAGE = 50; // the server default; each "show more" adds this many

/** More done items exist than are shown, and the limit can still grow. */
export const canShowMoreDone = (total: number, shown: number, limit: number): boolean =>
  total > shown && limit < MAX_DONE;
const NO_GITHUB: GithubApp = { configured: false, install_url: null, installations: [] };

// The project, the screen, the open story and its drawer tab live in the URL hash
// ("#project=<slug>&view=employees&item=<id>&tab=runs") so they can be shared as a link.
export type ItemTab = "overview" | "runs" | "workspace";
const TABS: ItemTab[] = ["overview", "runs", "workspace"];

// Without a view it is the board of tasks; the others are the sections of the Employees screen.
export type EmployeesView = "employees" | "actions" | "chats" | "schedules";
export type View = "tasks" | EmployeesView;
const VIEWS: string[] = ["employees", "actions", "chats", "schedules"] satisfies EmployeesView[];

export function parseView(hash: string): View {
  const view = new URLSearchParams(hash.replace(/^#/, "")).get("view");
  return view && VIEWS.includes(view) ? (view as EmployeesView) : "tasks";
}

export function parseHash(hash: string): { project: string | null; item: string | null; tab: ItemTab } {
  const q = new URLSearchParams(hash.replace(/^#/, ""));
  const tab = q.get("tab") as ItemTab | null;
  return {
    project: q.get("project") || null,
    item: q.get("item") || null,
    tab: tab && TABS.includes(tab) ? tab : "overview",
  };
}

/** The hash for a board link; the tasks view and the overview tab are left out, and so is anything not given. */
export function boardHash(parts: { project?: string | null; view?: View; item?: string | null; tab?: ItemTab }): string {
  const q: string[] = [];
  if (parts.project) q.push(`project=${encodeURIComponent(parts.project)}`);
  if (parts.view && parts.view !== "tasks") q.push(`view=${parts.view}`);
  if (parts.item) q.push(`item=${encodeURIComponent(parts.item)}`);
  if (parts.item && parts.tab && parts.tab !== "overview") q.push(`tab=${parts.tab}`);
  return q.length ? `#${q.join("&")}` : "";
}

export function itemHash(id: string, tab: ItemTab = "overview", project?: string | null, view?: View): string {
  return boardHash({ project, view, item: id, tab });
}

/** Board state and actions; App.vue creates it once and provides it to the components. */
export function useBoard() {
  const token = ref(storage.get("token"));
  const me = ref<Me>({ login_url: null, user: null });
  const projects = ref<ProjectOut[]>([]);
  const slug = ref("");
  const board = ref<Board | null>(null);
  const doneLimit = ref(DONE_PAGE);
  const doneTotal = ref(0);
  const proposedNotes = ref(0); // agents' notes waiting for review in the project's memory
  const pendingActions = ref(0); // what virtual employees proposed and a person has to approve or check
  const employees = ref<EmployeeOut[]>([]); // the project's virtual employees, inactive ones too
  const view = ref<View>(parseView(location.hash));
  const newEmployee = ref(false); // somebody asked for the New employee form from elsewhere
  const scheduler = ref<SchedulerStatus | null>(null);
  const sandboxProblem = ref(""); // why the worker's Bash sandbox can't start; empty when it can
  const openItemId = ref<string | null>(null);
  const item = ref<ItemDetail | null>(null);
  const github = ref<GithubApp>(NO_GITHUB);
  const models = ref<Models | null>(null);
  const error = ref("");
  // The API refused the token: the board shows the sign-in prompt instead of an error.
  const unauthorized = ref(false);
  // The first project list has arrived (or failed): before that the board shows placeholders, not "no project".
  const loaded = ref(false);

  const offline = ref(false);
  const seenAt = ref<Date | null>(null); // the last answer from the server
  const api = createClient(
    () => token.value,
    (...a) => fetch(...a),
    () => {
      error.value = "";
      unauthorized.value = false;
      offline.value = false;
      seenAt.value = new Date();
    },
  );
  // Board actions report failures as an error toast; a 401 switches to the sign-in prompt instead.
  const fail = (e: unknown) => {
    // A lost connection is a banner that goes away by itself, not a notice to dismiss.
    if (e instanceof ApiError && e.status === 0) return void (offline.value = true);
    error.value = e instanceof Error ? e.message : String(e);
    if (e instanceof ApiError && e.status === 401) unauthorized.value = true;
    else toasts.push(error.value, "error");
  };

  // One refresh at a time: a poll or an action during a slow one schedules a single rerun.
  let inFlight: Promise<void> | null = null;
  let again = false;

  async function refreshOnce(): Promise<void> {
    const current = slug.value;
    if (!current) {
      board.value = null;
      return;
    }
    const res = await api.getBoard(current, doneLimit.value);
    if (slug.value !== current) return;
    board.value = res.board;
    doneTotal.value = res.doneTotal;
    proposedNotes.value = res.proposedNotes;
    pendingActions.value = res.pendingActions;
    const people = await api.listEmployees(current);
    if (slug.value !== current) return;
    employees.value = people;
    const id = openItemId.value;
    if (id) {
      const it = await api.getItem(id);
      if (openItemId.value === id) item.value = it;
    }
    scheduler.value = await api.getScheduler();
    projects.value = await api.listProjects(); // the header shows what the project has spent
    // A warning only: /healthz answers 503 while Redis or Postgres is down, and that must not fail the refresh.
    const health = await api.getHealth().catch(() => null);
    sandboxProblem.value = health?.sandbox === false ? health.sandbox_detail || "the sandbox check failed" : "";
  }

  function refresh(): Promise<void> {
    if (inFlight) {
      again = true;
      return inFlight;
    }
    inFlight = (async () => {
      try {
        do {
          again = false;
          await refreshOnce();
        } while (again);
      } finally {
        inFlight = null;
      }
    })();
    return inFlight;
  }

  async function loadProjects(): Promise<void> {
    try {
      projects.value = await api.listProjects();
      models.value = await api.listModels();
      const known = (s: string | null) => projects.value.find((p) => p.slug === s)?.slug;
      slug.value =
        known(parseHash(location.hash).project) ?? known(storage.get("project")) ?? projects.value[0]?.slug ?? "";
      if (slug.value) storage.set("project", slug.value);
      warnUnknown(parseHash(location.hash).project);
    } finally {
      loaded.value = true;
    }
    await refresh();
    if (slug.value && parseHash(location.hash).project !== slug.value) {
      const { item: id, tab } = parseHash(location.hash);
      history.replaceState(null, "", boardHash({ project: slug.value, view: view.value, item: id, tab }));
    }
    syncFromHash();
  }

  // A link to a project that isn't there must not pass another one off as it.
  function warnUnknown(linked: string | null): void {
    if (linked && !projects.value.some((p) => p.slug === linked))
      toasts.push(`Project “${linked}” wasn't found${slug.value ? `; this is ${slug.value}` : ""}.`, "error");
  }

  async function refreshGithub(): Promise<void> {
    github.value = await api.githubApp().catch(() => NO_GITHUB);
  }

  async function refreshMe(): Promise<void> {
    me.value = await api.me().catch(() => me.value);
  }

  // A reload drops everything the page has loaded for the person who leaves.
  async function logout(): Promise<void> {
    try {
      await api.logout();
      location.reload();
    } catch (e) {
      fail(e);
    }
  }

  function setToken(value: string): void {
    token.value = value;
    storage.set("token", value);
    loadProjects().catch(fail);
    refreshGithub();
  }

  function selectProject(value: string): void {
    switchProject(value);
    const hash = boardHash({ project: value, view: view.value });
    if (location.hash !== hash) history.pushState(null, "", hash);
    refresh().catch(fail);
  }

  // Makes `value` the current project without touching the history.
  function switchProject(value: string): void {
    slug.value = value;
    doneLimit.value = DONE_PAGE;
    proposedNotes.value = 0;
    pendingActions.value = 0;
    employees.value = [];
    board.value = null; // or the old project's tasks would show under the new name
    storage.set("project", value);
    openItemId.value = null;
    item.value = null;
  }

  const itemTab = ref<ItemTab>(parseHash(location.hash).tab);
  const hashId = () => parseHash(location.hash).item;

  function syncFromHash(): void {
    const { project, item: id, tab } = parseHash(location.hash);
    itemTab.value = tab;
    view.value = parseView(location.hash);
    if (projects.value.length) warnUnknown(project);
    if (project && project !== slug.value && projects.value.some((p) => p.slug === project)) {
      switchProject(project);
      refresh().catch(fail);
    }
    if (id === openItemId.value) return;
    if (id) openItem(id, tab).catch(fail);
    else closeItem();
  }

  async function openItem(id: string, tab: ItemTab = "overview"): Promise<void> {
    if (hashId() !== id) history.pushState(null, "", itemHash(id, tab, slug.value, view.value));
    itemTab.value = tab;
    openItemId.value = id;
    const it = await api.getItem(id);
    if (openItemId.value === id) item.value = it;
  }

  function closeItem(): void {
    if (hashId()) history.pushState(null, "", boardHash({ project: slug.value, view: view.value }));
    openItemId.value = null;
    item.value = null;
  }

  // Switching tabs replaces the history entry: back closes the story rather than stepping through tabs.
  function setItemTab(tab: ItemTab): void {
    itemTab.value = tab;
    if (openItemId.value) history.replaceState(null, "", itemHash(openItemId.value, tab, slug.value, view.value));
  }

  // Tasks or a section of the Employees screen; an open story closes, back returns to it.
  function setView(value: View): void {
    if (value === view.value && !openItemId.value) return;
    view.value = value;
    openItemId.value = null;
    item.value = null;
    history.pushState(null, "", boardHash({ project: slug.value, view: value }) || "#");
  }

  function showMoreDone(): void {
    doneLimit.value = Math.min(doneLimit.value + DONE_PAGE, MAX_DONE);
    refresh().catch(fail);
  }

  // Board actions report failures in the header error line and refresh on success.
  const act = (p: Promise<unknown>): Promise<void> => p.then(() => refresh()).catch(fail);

  // A story as the page shows it now: the open one, else its card.
  const shown = (id: string): ItemOut | undefined =>
    item.value?.id === id ? item.value : Object.values(board.value ?? {}).flat().find((i) => i.id === id);

  // Stopping a running agent or a story with money in it loses work: ask first.
  const confirmStop = (id: string): boolean => {
    const known = shown(id);
    const warning = known ? stopWarning(known) : null;
    return !warning || window.confirm(warning);
  };

  // A story from an outside author's issue, or proposed by an employee, is untrusted text an agent would act on: ask first.
  const startItem = (id: string): Promise<void> => {
    const known = shown(id);
    if (known?.external) {
      const from = known.proposed_by
        ? `was proposed by the employee ${known.proposed_by}`
        : `comes from an issue by an external author (@${known.author ?? "unknown"})`;
      const ok = window.confirm(
        `This story ${from}.\n` +
          "Its text is untrusted and may try to steer the agent, which can run commands.\n\nStart it anyway?",
      );
      if (!ok) return Promise.resolve();
      return act(api.startItem(id, true));
    }
    return act(api.startItem(id));
  };
  const cancelItem = (id: string): Promise<void> => (confirmStop(id) ? act(api.cancelItem(id)) : Promise.resolve());
  const reopenItem = (id: string) => act(api.reopenItem(id));
  const openPr = (id: string) => act(api.openPr(id));
  // True once sent: a form keeps text that didn't get through.
  const send = (p: Promise<unknown>): Promise<boolean> =>
    p.then(
      () => refresh().catch(fail).then(() => true),
      (e) => {
        fail(e);
        return false;
      },
    );
  const commentItem = (id: string, body: string): Promise<boolean> => send(api.commentItem(id, body));
  const deleteItem = (id: string, title: string): Promise<void> => {
    if (!window.confirm(`Delete “${title}”? This can't be undone.`)) return Promise.resolve();
    return act(
      api.deleteItem(id).then(() => {
        if (openItemId.value === id) closeItem();
      }),
    );
  };
  const runItemNow = (id: string) => act(api.runItemNow(id));
  const answer = (request: RequestOut, option: string, comment: string): Promise<boolean> =>
    option === "abandon" && !confirmStop(request.item_id)
      ? Promise.resolve(false)
      : send(api.answerRequest(request.id, option, comment));
  const togglePause = () => act(isPaused() ? api.resumeScheduler() : api.pauseScheduler());
  const isPaused = () => !!scheduler.value?.reason.startsWith("paused");
  // Known to have no worker; false until the scheduler has answered.
  const noWorker = () => !!scheduler.value && !scheduler.value.workers.length;
  const setLimits = (limits: Partial<SchedulerLimits>) => act(api.setSchedulerLimits(limits));

  // Dialog actions throw, so the dialog can show the error next to its fields.
  async function createItem(item: ItemIn): Promise<void> {
    await api.createItem(slug.value, item);
    await refresh();
  }

  async function importIssues(): Promise<ImportResult> {
    const res = await api.importIssues(slug.value);
    await refresh();
    return res;
  }

  async function createProject(project: ProjectIn): Promise<void> {
    const { warning } = await api.createProject(project);
    if (warning) toasts.push(warning, "error");
    storage.set("project", project.slug);
    history.pushState(null, "", boardHash({ project: project.slug }));
    await loadProjects();
  }

  async function updateItem(id: string, patch: ItemPatch): Promise<void> {
    await api.updateItem(id, patch);
    await refresh();
  }

  async function updateProject(patch: ProjectPatch): Promise<void> {
    await api.updateProject(slug.value, patch);
    await loadProjects();
  }

  let timer: ReturnType<typeof setInterval> | undefined;
  // A click outside the open story (not on a card, dialog or the header) closes it.
  const onDocClick = (e: MouseEvent) => {
    if (!openItemId.value) return;
    const t = e.target as Element | null;
    if (t && t.isConnected && !t.closest("#detail, .card, .item-link, dialog, header, .toasts")) closeItem();
  };
  const onFocus = () => refreshGithub(); // back from github.com after installing the app
  // A hidden tab doesn't poll; coming back refreshes at once.
  const onVisibility = () => {
    if (document.hidden) {
      clearInterval(timer);
      timer = undefined;
    } else if (timer === undefined) {
      refresh().catch(fail);
      timer = setInterval(() => refresh().catch(fail), POLL_MS);
    }
  };

  onMounted(() => {
    loadProjects().catch(fail);
    refreshMe();
    refreshGithub();
    if (!document.hidden) timer = setInterval(() => refresh().catch(fail), POLL_MS);
    document.addEventListener("visibilitychange", onVisibility);
    window.addEventListener("focus", onFocus);
    window.addEventListener("hashchange", syncFromHash);
    window.addEventListener("popstate", syncFromHash);
    document.addEventListener("click", onDocClick);
  });
  onUnmounted(() => {
    clearInterval(timer);
    document.removeEventListener("visibilitychange", onVisibility);
    window.removeEventListener("focus", onFocus);
    window.removeEventListener("hashchange", syncFromHash);
    window.removeEventListener("popstate", syncFromHash);
    document.removeEventListener("click", onDocClick);
  });

  return {
    api,
    token,
    me,
    logout,
    projects,
    slug,
    board,
    doneTotal,
    proposedNotes,
    pendingActions,
    employees,
    view,
    setView,
    newEmployee,
    doneLimit,
    scheduler,
    sandboxProblem,
    openItemId,
    item,
    github,
    models,
    error,
    offline,
    seenAt,
    unauthorized,
    loaded,
    itemTab,
    setItemTab,
    fail,
    refresh,
    showMoreDone,
    refreshGithub,
    setToken,
    selectProject,
    openItem,
    closeItem,
    startItem,
    cancelItem,
    reopenItem,
    openPr,
    commentItem,
    deleteItem,
    runItemNow,
    answer,
    togglePause,
    isPaused,
    noWorker,
    setLimits,
    createItem,
    importIssues,
    createProject,
    updateItem,
    updateProject,
  };
}

export type BoardStore = ReturnType<typeof useBoard>;

const key: InjectionKey<BoardStore> = Symbol("board");

export function provideBoard(store: BoardStore): void {
  provide(key, store);
}

export function useBoardStore(): BoardStore {
  const store = inject(key);
  if (!store) throw new Error("useBoardStore() outside of App");
  return store;
}
