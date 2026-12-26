// Mirrors the response models of app/board_api/schemas.py.

export type Column = "backlog" | "working" | "needs_human" | "done" | "failed";
export type Kind = "epic" | "story" | "task";

export type HookEvent = "PreToolUse" | "PostToolUse" | "Stop" | "SessionStart";

/** A command Claude Code runs on its own events, for every coding agent of the factory. */
export interface Hook {
  event: HookEvent;
  matcher: string;
  command: string;
  timeout: number;
  enabled: boolean;
}

export interface ProjectIn {
  slug: string;
  repo?: string | null; // null: no repository, only virtual employees work here
  base_branch?: string | null;
  verify_command?: string | null;
  installation_id?: number | null;
  auto_merge?: boolean;
  merge_without_ci?: boolean;
  scope_check?: boolean;
  budget_usd?: number | null;
}

// PATCH /projects/{slug}: fields left out stay as they are, null clears them.
export interface ProjectPatch {
  base_branch?: string | null;
  verify_command?: string | null;
  auto_merge?: boolean;
  merge_without_ci?: boolean;
  scope_check?: boolean;
  budget_usd?: number | null;
}

export interface ProjectOut {
  waiting?: number;
  warning?: string | null;
  id: string;
  slug: string;
  repo: string | null; // null: no repository, only virtual employees work here
  base_branch: string | null;
  verify_command: string | null;
  installation_id: number | null;
  auto_merge: boolean;
  merge_without_ci: boolean;
  scope_check: boolean;
  budget_usd: number | null;
  spent_usd: number; // what all the project's runs have cost
}

export interface ItemIn {
  title: string;
  body?: string;
  kind?: Kind;
  workflow?: string;
  parent_id?: string | null;
  issue?: number | null;
  priority?: number;
  model?: string | null;
  budget_usd?: number | null;
  blocked_by?: string[];
  start?: boolean;
  employee?: string | null; // slug of the virtual employee to do it; a process in `workflow` names its own
}

// PATCH /items/{id}: fields left out stay as they are; model null goes back to the default.
export interface ItemPatch {
  title?: string;
  body?: string;
  priority?: number;
  model?: string | null;
  lean_context?: boolean | null; // null goes back to the harness default
  budget_usd?: number | null; // null removes the limit
  blocked_by?: string[];
}

export interface Todo {
  content: string;
  status: "pending" | "in_progress" | "completed" | string;
  activeForm?: string;
}

// `_progress` in board_api/helpers.py plus `TaskStore.progress` in store.py for a live agent run.
export interface Progress {
  step: string;
  kind: "agent" | "action" | "check" | string;
  queued?: boolean; // waits in the scheduler's queue for a slot
  dispatched?: boolean; // holds a slot, but no worker has started the agent yet
  task_id?: string;
  status?: string;
  started_at?: string | null;
  turn?: number | null;
  max_turns?: number;
  context_tokens?: number | null; // what the model read on its latest request
  activity?: string | null;
  todos?: Todo[] | null;
}

export interface ItemOut {
  id: string;
  project_id: string;
  parent_id: string | null;
  kind: string;
  title: string;
  workflow: string;
  employee_id?: string | null; // the virtual employee who does it; null: coding agents
  state: string | null;
  version: number;
  branch: string | null;
  pr_url: string | null;
  pr_conflicts?: boolean | null;
  priority: number;
  model: string | null;
  lean_context: boolean | null;
  budget_usd: number | null;
  spent_usd: number; // the item's runs and those of its descendants
  blocked_by: string[];
  updated_at: string;
  column: Column;
  issue: number | null;
  // Login of the issue's author when the story was imported from an issue.
  author: string | null;
  // Imported from an outside author's issue and not yet confirmed: starting needs an explicit confirmation.
  external: boolean;
  // Slug of the employee that proposed the story; its text is untrusted as an outsider's is.
  proposed_by?: string | null;
  progress: Progress | null;
  attention?: Attention | null;
  // Backlog items only: the blockers that have not succeeded yet ("title (id)").
  blocked: string[];
  // Backlog items only: had blockers and all of them succeeded, so it can be started.
  ready: boolean;
  // Other unfinished items whose plans name some of the same files.
  overlaps?: { id: string; title: string; files: string[] }[];
  // Ids of the backlog items waiting for this one.
  blocking: string[];
}

// `_attention` in board_api/helpers.py: why an item in the needs_human column waits. `kind` is pr, error,
// questions, exhausted, or the verdict that led there (timeout, too_big, needs_clarification, ...).
export interface Attention {
  kind: string;
  text: string;
  from?: string;
}

export type NoteStatus = "proposed" | "active" | "archived";

export interface NoteOut {
  id: string;
  project_id: string;
  title: string;
  content: string;
  tags: string[];
  status: NoteStatus;
  created_by: string;
  source_item_id: string | null;
  origin_note_id: string | null;
  created_at: string;
  updated_at: string;
}

export interface NoteIn {
  title: string;
  content: string;
  tags: string[];
}

// An export file of active notes: import it back here or on another factory.
export interface NotesFile {
  format: "rubens-notes/1";
  project: string;
  exported_at: string | null;
  notes: { id: string; title: string; content: string; tags: string[] }[];
}

export interface CopyNotesResult {
  copied: NoteOut[];
  skipped: number;
}

export interface ImportResult {
  imported: ItemOut[];
  skipped: number;
}

export interface RunOut {
  id: string;
  version: number;
  state: string;
  role: string;
  employee_id?: string | null; // the virtual employee it ran as
  task_id: string;
  status: string;
  verdict: string | null;
  cost_usd: number | null;
  model?: string | null;
  // Tokens over the run's API requests; null before the run ends or for runs from before they were kept.
  input_tokens?: number | null;
  cache_read_tokens?: number | null;
  cache_write_tokens?: number | null;
  output_tokens?: number | null;
  context_tokens?: number | null; // what the run's last request read
  failed_tools?: number | null; // tool calls that failed: refused commands, errors
  created_at: string;
  error: string | null; // the `error` artifact of a run that ended in the error verdict
}

export interface ArtifactOut {
  id: string;
  run_id: string | null; // for a comment: the run it was delivered to
  name: string;
  content: string;
  created_at: string;
}

export interface EventOut {
  from_state: string | null;
  to_state: string;
  verdict: string | null;
  actor: string;
  at: string;
}

export interface RequestOut {
  id: string;
  item_id: string;
  state: string;
  question: string;
  options: string[];
  answer: string | null;
  created_at: string;
}

export interface ItemDetail extends ItemOut {
  body: string;
  runs: RunOut[];
  artifacts: ArtifactOut[];
  events: EventOut[];
  open_request: RequestOut | null;
  diagram?: Diagram | null; // of a process; null for other workflows
}

export interface Models {
  default: string;
  models: string[];
  lean_context: boolean; // the harness default for stories that don't set it
  terminal?: boolean; // whether commands can be run in a story's workspace
}

export interface GitSnapshot {
  branch: string;
  head: string;
  merge_in_progress: boolean;
  status: string;
  commits: string;
  stat: string;
  diff?: string;
}

// POST /items/{id}/exec answers with the id to poll; GET .../exec/{id} reports the command.
export interface ExecStart {
  id: string;
}

export interface ExecResult {
  id: string;
  command: string;
  status: "running" | "done" | "timeout";
  exit_code: number | null;
  output: string | null;
}

export type Board = Record<Column, ItemOut[]>;

export interface SchedulerLimits {
  max_agents: number;
  max_agents_per_project: number;
  // Keep max_agents while a subscription window throttles to one agent.
  force: boolean;
}

export interface Health {
  // null: no worker has reported yet.
  sandbox: boolean | null;
  sandbox_detail?: string;
}

export interface SchedulerStatus {
  capacity: number;
  reason: string;
  limits: SchedulerLimits;
  active: string[];
  ready: string[];
  quota: Record<string, unknown>;
  // Celery workers that reported in within the last 30 seconds.
  workers: { id: string; concurrency: number | null; started_at: number }[];
}

export interface Installation {
  id: number;
  account: string;
  repository_selection: "all" | "selected" | string;
  manage_url: string | null;
  suspended: boolean;
}

export interface GithubApp {
  configured: boolean;
  install_url: string | null;
  installations: Installation[];
}

export interface Repository {
  full_name: string;
  default_branch: string;
  private: boolean;
}

// The harness task behind an agent run (app/models.py TaskInfo), as far as the board uses it.
export type TaskStatus = "queued" | "running" | "succeeded" | "failed" | "cancelled";

export interface TaskInfo {
  id: string;
  status: TaskStatus;
  prompt: string;
  created_at: string;
  started_at: string | null;
  finished_at: string | null;
  session_id: string | null;
  error: string | null;
  cost_usd: number | null;
  num_turns: number | null;
}

// One entry of a task's event log (app/runner.py, app/execution.py, app/store.py).
export interface TaskEvent {
  id: string;
  type: string;
  data: Record<string, unknown>;
}

// GET /workspaces (app/workspaces.py): a working copy on the volume and what it belongs to.
export type WorkspacePhase = "orphan" | "finished" | "failed" | "idle" | "busy";

export interface WorkspaceOut {
  id: string;
  kind: "item" | "task" | string;
  path: string;
  size_bytes: number | null;
  modified_at: string;
  item: {
    id: string;
    project: string;
    kind: string;
    title: string;
    state: string | null;
    column: string;
    branch: string | null;
    pr_url: string | null;
    updated_at: string;
  } | null;
  task: { id: string; status: TaskStatus; prompt: string; finished_at: string | null } | null;
  phase: WorkspacePhase;
  reason: string;
  removable: boolean;
}

export interface WorkspaceList {
  root: string;
  count: number;
  size_bytes: number | null;
  workspaces: WorkspaceOut[];
}

export interface PruneIn {
  older_than_hours: number;
  include_failed: boolean;
  dry_run: boolean;
}

// The worker deletes, so a real prune only reports what it queued.
export interface PruneResult {
  dry_run: boolean;
  queued: string[];
  would_remove: string[] | null;
  size_bytes: number;
}

export interface WorkspaceQueued {
  queued: string[];
  phase: WorkspacePhase;
}

// Virtual employees: app/employees.py, app/approvals_api.py, app/chat/api.py, app/schedules.py.

export type Permissions = Record<string, "approve" | "deny">;

// Whom an employee's mailbox may answer and how; see MailRules in app/connectors/mail.py.
export interface MailRules {
  allowed: string[];
  blocked: string[];
  skip_automated: boolean;
  daily_limit: number | null;
  signature: string;
}

export type ChatChannel = "telegram";

export interface EmployeeIn {
  slug: string;
  name: string;
  role: string;
  instructions: string;
  connectors: string[];
  permissions: Permissions;
  // By connector. In a PATCH it replaces those of the connectors named, the others stay.
  settings?: { mail?: MailRules };
  chat_channels: ChatChannel[]; // messengers colleagues may talk to it through
  model: string | null;
}

// PATCH /employees/{id}: fields left out stay as they are.
export type EmployeePatch = Partial<Omit<EmployeeIn, "slug">> & { active?: boolean };

export interface EmployeeOut extends EmployeeIn {
  id: string;
  project_id: string;
  active: boolean;
  created_at: string;
}

export interface EmployeeOptions {
  roles: string[];
  // `writes`: the tools that change things, as `permissions` name them.
  connectors: { name: string; tools: Record<string, string>; writes: string[]; configurable: boolean }[];
  // `configured`: the bot has credentials; `running`: the chat process is up.
  chat_channels: { name: ChatChannel; configured: boolean; running: boolean }[];
}

export type ActionStatus =
  | "pending"
  | "approved"
  | "executing"
  | "done"
  | "failed"
  | "unknown"
  | "rejected"
  | "expired"
  | "withdrawn";

export interface ReceiptOut {
  source: "response" | "lookup" | "person"; // how it is known that the action took effect
  by: string | null;
  ref: string | null; // what was created or changed, as the outside system names it
  version: string | null;
  exact: boolean; // false: it fits the action, but may be somebody else's change
  text: string;
  observed_at: string;
}

export interface SourceOut {
  employee: string;
  tool: string; // "<connector>.<tool>"
  title: string;
  outside: boolean; // may repeat the words of people outside the team
  ref: string;
  owner: string;
}

export interface ActionOut {
  has_original?: boolean;
  id: string;
  employee: string;
  item_id: string | null;
  conversation_id: string | null;
  connector: string;
  tool: string;
  shown: [string, string][]; // the arguments as text, hidden characters spelled out
  digest: string; // approving takes it as proof of which arguments were seen
  status: ActionStatus;
  created_at: string;
  expires_at: string;
  decided_by: string | null;
  decided_at: string | null;
  comment: string | null;
  finished_at: string | null;
  result: string | null;
  resolved_by: string | null;
  receipts: ReceiptOut[];
  sources: SourceOut[] | null; // what had been read before it was proposed; null: not known
}

export interface InviteOut {
  command: string;
  url: string | null; // null until the bot has run
  expires_at: string;
}

export interface ConversationOut {
  id: string;
  employee: string;
  contact: string;
  channel: string;
  active: boolean;
  created_at: string;
  last_message_at: string | null;
}

export interface MessageOut {
  id: number;
  direction: "in" | "out";
  text: string;
  action_id: string | null;
  cost_usd: number | null;
  error: string | null;
  created_at: string;
  handled_at: string | null;
}

/** A workflow to draw (app/diagram.py). `nodes` are in reading order: an edge to an earlier one is a way back. */
export interface Diagram {
  nodes: DiagramNode[];
  edges: DiagramEdge[];
}
export interface DiagramNode {
  state: string;
  kind: "agent" | "action" | "check" | "human" | "terminal";
  employee: string | null; // slug
  text: string; // the step's task, or the question a person answers
  help: { state: string; question: string }[]; // where the step waits for a person and then goes on
}
export interface DiagramEdge {
  source: string;
  target: string;
  verdicts: string[];
}

/** A task several employees do in turn (workflows/*.yaml). */
export interface ProcessOut {
  name: string;
  description: string;
  steps: { state: string; employee: string; task: string }[];
  diagram: Diagram;
  problem: string | null; // why it can't start in this project
}

export interface ScheduleIn {
  employee?: string; // or a process:
  workflow?: string;
  title: string;
  body: string;
  time?: string; // HH:MM, recurring
  weekdays?: number[]; // 0 is Monday
  at?: string; // or once, ISO 8601
  on_mail?: boolean; // or whenever new letters arrive
  timezone: string;
  conversation_id: string | null;
  budget_usd: number;
}

export interface ScheduleOut {
  id: string;
  employee_id: string; // of a process: who does its first step
  workflow?: string | null; // the process it starts
  conversation_id: string | null;
  title: string;
  body: string;
  time: string | null;
  weekdays: number[];
  at: string | null;
  on_mail: boolean;
  timezone: string;
  budget_usd: number;
  active: boolean;
  next_run_at: string | null;
  last_run_at: string | null;
  last_item_id: string | null;
  last_note: string | null;
}

export interface TelegramToken {
  source: "env" | "saved" | "unreadable" | "none";
  hint: string | null;
  updated_at: string | null;
  blocked: string | null; // why a token can't be saved here
}

/** What an action answers, e.g. the letter of a reply: somebody else's words. */
export interface OriginalOut {
  fields: [string, string][];
  text: string;
}

/** GitHub sign-in: `login_url` is null when the server has none, `user` is who is signed in. */
export interface Me {
  login_url: string | null;
  user: string | null;
}
