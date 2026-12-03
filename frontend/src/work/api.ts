import {
  apiFetch,
  fetchAgentTasks,
  type PendingApproval,
} from '../lib/api';

export type WorkTask = {
  id: string;
  agent_id: string;
  description: string;
  status: 'pending' | 'active' | 'waiting' | 'completed';
  progress: { project?: string; due?: string; [k: string]: unknown };
  created_at: number;
};
export type WorkApproval = Omit<PendingApproval, 'tier'> & { tier: string };
export type Brief = {
  text: string;
  answered: string[];
  failed: string[];
  off: string[];
  trigger: 'click' | 'schedule';
  started_at: string;
  finished_at: string;
  error: string;
};
export type WorkState = {
  brief: { daily_at: string | null; running: boolean; last: Brief | null; error?: string };
  agent_id: string | null;
  wait_seconds: number;
  activity: { id: number; at: string; who: 'user' | 'assistant' | 'system'; kind: string; text: string }[];
  waiting: { id: string; until: string }[];
};
export type SourceHealth = {
  name: string;
  mode: string;
  state: 'off' | 'ok' | 'failed' | 'not set up';
  detail: string;
  checked_at: string | null;
};

export class WorkSettingError extends Error {}

// Work mode off: the router is unmounted, so the SPA catch-all may answer 200 HTML.
const notWork = (res: Response) =>
  res.status === 404 ||
  (res.ok && !(res.headers.get('content-type') ?? '').includes('application/json'));

const JSON_H = { 'Content-Type': 'application/json' };

export async function fetchWorkState(): Promise<WorkState | null> {
  const res = await apiFetch('/v1/work/state');
  if (notWork(res)) return null;
  if (!res.ok) {
    const body = await res.json().catch(() => ({}));
    throw new WorkSettingError(
      typeof body?.detail === 'string' ? body.detail : `Work state unreadable: ${res.status}`,
    );
  }
  return res.json();
}

let inflight: Promise<boolean | 'unreadable'> | undefined;
// Callers share one request. Only a clear 200 or 404 stays cached; anything
// else fails closed as 'unreadable' and is retried by the next call.
export function workEnabled(): Promise<boolean | 'unreadable'> {
  inflight ??= fetchWorkState().then(
    (s) => s !== null,
    () => {
      inflight = undefined;
      return 'unreadable' as const;
    },
  );
  return inflight;
}

export async function fetchSourceHealth(): Promise<SourceHealth[] | null> {
  const res = await apiFetch('/v1/work/sources');
  if (notWork(res)) return null;
  if (!res.ok) {
    const body = await res.json().catch(() => ({}));
    throw new WorkSettingError(
      typeof body?.detail === 'string' ? body.detail : `Sources unreadable: ${res.status}`,
    );
  }
  const data = await res.json();
  return data.sources ?? [];
}

export async function decideWork(
  id: string,
  approve: boolean,
): Promise<{ ok: boolean; status: string }> {
  const res = await apiFetch(`/v1/approvals/${encodeURIComponent(id)}/${approve ? 'approve' : 'deny'}`, {
    method: 'POST',
  });
  if (res.ok) return { ok: true, status: approve ? 'approved' : 'rejected' };
  if (res.status === 404) return { ok: false, status: 'gone' };
  if (res.status === 503) return { ok: false, status: 'busy' };
  if (res.status === 409) {
    const body = await res.json().catch(() => ({}));
    const st = body?.detail?.status ?? 'gone';
    return { ok: false, status: st === 'denied' ? 'rejected' : st };
  }
  throw new Error(`Failed: ${res.status}`);
}

export const fetchWorkTasks = (agentId: string) =>
  fetchAgentTasks(agentId) as unknown as Promise<WorkTask[]>;

async function send(path: string, method: string, body: unknown): Promise<WorkTask> {
  const res = await apiFetch(path, { method, headers: JSON_H, body: JSON.stringify(body) });
  if (!res.ok) throw new Error(`Failed: ${res.status}`);
  return res.json();
}

export async function addTask(
  agentId: string,
  description: string,
  project: string,
  due?: string,
): Promise<WorkTask> {
  const base = `/v1/managed-agents/${encodeURIComponent(agentId)}/tasks`;
  const task = await send(base, 'POST', { description });
  const progress: Record<string, string> = {};
  if (project) progress.project = project;
  if (due) progress.due = due;
  if (!Object.keys(progress).length) return task;
  try {
    return await send(`${base}/${encodeURIComponent(task.id)}`, 'PATCH', { progress });
  } catch {
    throw new Error('Task added, but project/due not saved');
  }
}

export const setTaskStatus = (agentId: string, taskId: string, status: WorkTask['status']) =>
  send(`/v1/managed-agents/${encodeURIComponent(agentId)}/tasks/${encodeURIComponent(taskId)}`, 'PATCH', { status });

async function serverMessage(res: Response): Promise<string> {
  const body = await res.json().catch(() => ({}));
  const m = body?.error?.message ?? body?.detail;
  return typeof m === 'string' ? m : `Failed: ${res.status}`;
}

export async function runBrief(): Promise<Brief | { busy: true }> {
  const res = await apiFetch('/v1/work/brief', { method: 'POST' });
  if (res.status === 409) return { busy: true };
  if (!res.ok) throw new Error(await serverMessage(res));
  return res.json();
}

export async function setBriefTime(dailyAt: string | null): Promise<string | null> {
  const res = await apiFetch('/v1/work/brief/schedule', {
    method: 'PUT',
    headers: JSON_H,
    body: JSON.stringify({ daily_at: dailyAt }),
  });
  if (!res.ok) throw new Error(await serverMessage(res));
  return (await res.json()).daily_at ?? null;
}
