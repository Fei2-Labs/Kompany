// Read-only timing routes (GET /timing/...). Kept in this module so the
// shared client.ts / types.ts stay untouched while 0.1.41 lands.

export interface TimingGroup {
  task_type: string;
  size_class: string | null;
  suggested_minutes: number | null;
  n_rows: number;
  n_under_1_min: number;
  earliest_date: string | null;
  group_used: string;
  window_text: string;
  basis_text: string;
  low_data: boolean;
  no_data: boolean;
}

export interface TimingSummary {
  as_of: string;
  window: string;
  groups: TimingGroup[];
  states: Record<string, number>;
  unmatched_approvals: number;
}

export interface TaskTimingActual {
  work_minutes: number | null;
  wait_minutes: number;
  started_at: string | null;
  ended_at: string | null;
  end_state: string | null;
  span_count: number;
  retries: number;
  wait_unclear: boolean;
}

export interface TaskTiming {
  task_id: string;
  project_id: string | null;
  task_type: string;
  size_class: string | null;
  status: string | null;
  estimate: TimingGroup;
  actual: TaskTimingActual;
}

export interface ProjectTiming {
  project_id: string;
  tasks: TaskTiming[];
}

async function getJson<T>(path: string, signal?: AbortSignal): Promise<T> {
  const res = await fetch(path, { signal, headers: { accept: 'application/json' } });
  if (!res.ok) throw new Error(`${path} → ${res.status}`);
  return (await res.json()) as T;
}

export function getTimingSummary(signal?: AbortSignal): Promise<TimingSummary> {
  return getJson<TimingSummary>('/timing/summary', signal);
}

export function getProjectTiming(projectId: string, signal?: AbortSignal): Promise<ProjectTiming> {
  return getJson<ProjectTiming>(`/timing/projects/${encodeURIComponent(projectId)}`, signal);
}

export function getTaskTiming(taskId: string, signal?: AbortSignal): Promise<TaskTiming> {
  return getJson<TaskTiming>(`/timing/tasks/${encodeURIComponent(taskId)}`, signal);
}

/** One-line estimate / actual label for the inspect drawer. */
export function taskTimingText(t: TaskTiming): string {
  const est = t.estimate;
  const estText =
    est.no_data || est.suggested_minutes === null
      ? 'no measurement yet'
      : `${est.suggested_minutes.toFixed(1)} min (n=${est.n_rows}${est.low_data ? ', low data' : ''})`;
  const a = t.actual;
  const actualText =
    a.work_minutes === null
      ? a.end_state === 'open'
        ? 'running'
        : 'no actual yet'
      : `${a.work_minutes.toFixed(1)} min work, ${a.wait_minutes.toFixed(1)} min wait${
          a.retries ? `, ${a.retries} retr${a.retries === 1 ? 'y' : 'ies'}` : ''
        }`;
  return `estimate ${estText} · actual ${actualText}`;
}
