// API shapes. These mirror the EXACT JSON returned by the Kompany engine
// REST routes — see research/project-state-and-endpoints.md. Do not add
// fields the backend does not emit; the board derives everything else.

/** ProjectStatus enum (state/models.py:44). `paused`/`failed` have no
 *  project-level writer in practice — kept for completeness only. */
export type ProjectStatus =
  | 'draft'
  | 'active'
  | 'paused'
  | 'completed'
  | 'failed'
  | 'cancelled';

/** ProjectType enum (state/models.py). */
export type ProjectType = 'revenue' | 'operational' | 'strategic';

/** TaskStatus enum (state/models.py:81). `delivered`/`blocked` are the
 *  founder-action triggers surfaced in Needs-You. */
export type TaskStatus =
  | 'pending'
  | 'active'
  | 'completed'
  | 'delivered'
  | 'blocked'
  | 'failed'
  | 'cancelled';

/** ApprovalStatus enum (state/models.py:96). `snoozed` is NOT terminal. */
export type ApprovalStatus =
  | 'pending'
  | 'approved'
  | 'rejected'
  | 'revision_requested'
  | 'snoozed'
  | 'cancelled';

export type Severity = 'info' | 'low' | 'medium' | 'high' | 'critical';

/** Explicit source rules for a project revenue definition. */
export interface ProjectRevenueSourceRule {
  /** Ledger source values to include; `null` means all sources. */
  include: string[] | null;
  /** Ledger source values to exclude; `[]` excludes none. */
  exclude: string[];
}

/** Revenue definition of a per-project target (`kind` is always explicit). */
export interface ProjectRevenueScope {
  kind: 'net_income';
  sources: ProjectRevenueSourceRule;
}

/** One per-project revenue target evaluated on its OWN scope and period. */
export interface ProjectTargetProgress {
  project_id: string;
  project_name: string;
  name: string;
  owner: string;
  amount: number;
  currency: string;
  current_revenue: number;
  revenue_gross: number;
  revenue_refunded: number;
  progress_pct: number;
  starts_at: string;
  deadline: string;
  period_state: 'upcoming' | 'active' | 'ended';
  revenue_scope: ProjectRevenueScope;
}

export type RevenueTargetState = 'configured' | 'no_project_target';

/** `GET /projects` row (and the shared first six fields of `/projects/{id}`).
 *  With `?include_draft=1`, `type`/`status` are raw strings, not enum-coerced. */
export interface ProjectListItem {
  id: string;
  name: string;
  type: string;
  status: string;
  target_amount: number | null;
  funded_amount: number;
  /** Revenue target is separate from the funding envelope (`target_amount`).
   *  `null` + `no_project_target` when the project has no revenue target. */
  revenue_target?: ProjectTargetProgress | null;
  revenue_target_state?: RevenueTargetState;
}

/** A task row inside `GET /projects/{id}`. */
export interface ProjectTask {
  id: string;
  title: string;
  agent: string;
  status: string;
  /** Runner outcome (`founder_action` names the connection to make). */
  result?: { founder_action?: string; outcome?: string } | null;
  /** Why the task is blocked (watchdog `retry_exhausted`, …). */
  block_reason?: string | null;
  /** Times the runtime requeued it before giving up. */
  retry_count?: number;
}

/** `GET /projects/{id}` — the six list fields plus the detail block. */
export interface ProjectDetail extends ProjectListItem {
  plan: Record<string, unknown>;
  assigned_agents: string[];
  tasks: ProjectTask[];
}

/** Approval card — `GET /inbox` rows (ApprovalRequest.model_dump + comment_count). */
export interface ApprovalRequest {
  id: string;
  status: ApprovalStatus;
  action_type: string;
  summary: string;
  payload: Record<string, unknown>;
  directive_id: string | null;
  project_id: string | null;
  requested_by: string | null;
  resolved_by: string | null;
  /** How the engine names who resolved the card (e.g. a delegate for the founder). */
  resolved_by_label?: string | null;
  /** Why this card cannot be approved here without a dashboard login, and how to set one up. */
  approval_blocked?: string | null;
  /** Plain words for the one allowed run of an approved packet (claimed, finished, failed, unknown). */
  execution_state?: string | null;
  /** Plain words for the one allowed release of a delivery. */
  release_state?: string | null;
  resolution_reason: string | null;
  created_at: string;
  resolved_at: string | null;
  severity: Severity;
  predecessor_id: string | null;
  snoozed_until: string | null;
  snoozed_by: string | null;
  /** Present on `/inbox` rows only. */
  comment_count?: number;
}

/** `GET /approvals/{id}` — one approval (any status) + its revision thread. */
export interface ApprovalDetail extends ApprovalRequest {
  /** Predecessors and successors across "request revision", oldest first. */
  thread: ApprovalRequest[];
}

/** `GET /episodes` list row (payload_json stripped in list view). */
export interface EpisodeRow {
  project_id: string;
  summary: string;
  retention_tier: 'full' | 'summary';
  run_id: string | null;
  created_at: string;
  updated_at: string;
}

/** Ticker block inside `GET /status`. */
export interface TickerBlock {
  running: boolean;
  last_tick_at: string | null;
  tick_count: number;
  interval_seconds: number;
}

/**
 * Flattened `DirectiveResult` returned by `/channel/send`, `/directive`,
 * `/channel/sessions/{id}/go` and `/abandon` (channel.py `DirectiveResult.to_dict()`).
 *
 * `status` drives the CEO-channel state machine:
 *   - `clarify`              → CEO asks back; reply on the SAME session_id.
 *   - `gated` | `proposed`   → awaiting founder GO; hit `/go` or `/abandon`.
 *   - `dispatched` | `answered` | `failed` → terminal.
 * On `failed`, `error_code` is a classified, founder-safe code (never a raw 500).
 */
export interface DirectiveResult {
  status: string;
  message: string;
  project_id: string | null;
  approval_id: string | null;
  total_ai_cost: number;
  agents_used: string[];
  run_id: string | null;
  session_id: string | null;
  active_agent_id: string;
  previous_agent_id: string | null;
  handoff_id: string | null;
  conversation_continues: boolean;
  delegation_id: string | null;
  delegation_status: string | null;
  error_code?: string;
}

/** Classified LLM failure codes (channel.py `_classify_ping_error`). */
export type DirectiveErrorCode =
  | 'rate_limited'
  | 'unauthorized'
  | 'network'
  | 'provider_error';

/** A single CEO-channel turn (`_turn_to_dict`, channel.py). */
export interface ChannelTurn {
  turn_index: number;
  role: 'founder' | 'ceo';
  agent_id: string | null;
  content: string;
  kind: 'message' | 'clarify_question' | 'preview' | 'final' | 'progress_summary';
  cost: number;
  run_id: string | null;
  directive_id: string | null;
  created_at: string | null;
}

/** A CEO-channel session row (`_session_to_dict`, channel.py). */
export interface ChannelSession {
  session_id: string;
  state: string;
  route: string | null;
  clarify_turns: number;
  created_at: string | null;
  closed_at: string | null;
  run_id: string | null;
  directive_id: string | null;
  company_id: string;
  project_id: string | null;
  channel: string | null;
  account_id: string | null;
  chat_id: string | null;
  thread_id: string | null;
  sender_id: string | null;
  active_agent_id: string;
  previous_agent_id: string | null;
  handoff_id: string | null;
  handoff_reason: string | null;
  handoff_confidence: number | null;
  session_epoch: number;
  approval_id: string | null;
}

/** `GET /channel/runs/{run_id}/cost` — reconcile source after reload. */
export interface RunCost {
  run_id: string;
  total_cost: number;
}

/** A daemon tick row inside `/observability.recent_ticks` (core/ticker.py). */
export interface TickRow {
  outcome?: string;
  actions?: string[];
  duration_ms?: number;
  activity_kind?: string;
  created_at?: string;
  [k: string]: unknown;
}

/** Subset of `GET /observability` the Autopilot pane reads (observe.py). */
export interface ObservabilitySnapshot {
  status: string;
  runtime: RuntimeState;
  recent_ticks: TickRow[];
  [k: string]: unknown;
}

/** `GET /runtime` — persisted engine runtime state (state/runtime.py). */
export interface RuntimeState {
  /** True when a handoff export prevents this copy from running. */
  handoff?: boolean;
  /** `"running" | "suspended"`. */
  state: string;
  reason: string | null;
  /** ISO timestamp of the last transition, or null. */
  since: string | null;
}

/** `GET /agents/status` row — always 11 canonical C-suite roles, in order. */
export interface AgentStatus {
  /** Upper-cased role label (e.g. `"CEO"`). */
  role: string;
  /** `"idle" | "busy" | …` (free string). */
  status: string;
  last_action: string | null;
  latency_ms: number | null;
  activity_kind: string;
  project_id: string | null;
  project_type: string | null;
}

/** `GET /llm/spend/summary` — cumulative AI cost chip source. */
export interface LlmSpendSummary {
  total_usd: number;
  row_count: number;
}

/** `GET /status` — the LLM-free metrics-strip source (core/status_ops.py). */
export interface CompanyStatus {
  /** A backup was restored in the running engine: restart before anything else. */
  restart_required?: boolean;
  company: string;
  goal: string;
  time_horizon: string;
  exclusions: string;
  stage: string;
  balance: number;
  total_income: number;
  total_expenses: number;
  total_ai_costs: number;
  active_projects: number;
  /** Per-project revenue targets (additive, core/status_ops.py). Each row
   *  counts only its own project's in-period, source-scoped revenue. */
  project_targets?: ProjectTargetProgress[];
  project_targets_state?: RevenueTargetState;
  virtual_days_elapsed: number;
  virtual_days_budget: number;
  virtual_days_remaining: number;
  ticker: TickerBlock;
}

// ---- Founder reports (`/reports*`, core/founder_report.py) ----------------

export type ReportPeriod = 'daily' | 'weekly' | 'manual';

/** One delivery attempt row inside `FounderReport.delivery`. */
export interface ReportDelivery {
  adapter: string;
  status: string;
  error?: string;
}

/** Per-lane flip-rate block (core/artifact_evolution/flip_stats.py). */
export interface FlipLane {
  rate: number;
  rubber_stamp: boolean;
  [k: string]: unknown;
}

export interface FlipRates {
  window_days: number;
  min_sample: number;
  code_lane: FlipLane;
  artifact_lane: FlipLane;
  rubber_stamp: boolean;
}

/** The `data` snapshot the narrative was generated from. Every key is
 *  best-effort on the engine side, so all are optional here. */
export interface ReportData {
  tasks?: Record<string, number>;
  active_projects?: Array<{ id?: string; name: string; status: string }>;
  balance?: number | null;
  ai_spend_window?: number | null;
  health_events_open?: number;
  pending_approvals?: Array<{ id: string; summary?: string | null }>;
  evolution_proposals?: Record<string, number>;
  debates?: number;
  distillations?: number;
  flip_rates?: FlipRates | null;
  [k: string]: unknown;
}

/** `GET /reports` row (state/founder_reports.py). */
export interface FounderReport {
  id: string;
  period: ReportPeriod | string;
  period_start: string;
  period_end: string;
  narrative: string;
  data: ReportData;
  delivery: ReportDelivery[];
  cost: number;
  generated_at: string;
}

/** `GET /health/events` row (state/health_events.py `_row_to_dict`). */
export interface HealthEvent {
  id: string;
  kind: string;
  status: string;
  task_id: string | null;
  project_id: string | null;
  run_id?: string | null;
  /** Parsed `detail_json` — the engine returns it already decoded. */
  detail: Record<string, unknown>;
  resolved_by?: string | null;
  resolved_at?: string | null;
  snoozed_until?: string | null;
  created_at: string;
}

/** `GET /evolution/proposals` row (state/artifact_proposals.py). */
export interface EvolutionProposal {
  id: string;
  kind: string;
  target: string;
  status: string;
  summary?: string | null;
  doctor_status?: string | null;
  created_at: string;
  [k: string]: unknown;
}
