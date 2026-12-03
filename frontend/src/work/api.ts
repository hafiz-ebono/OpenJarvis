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
export type WorkState = {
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

const JSON_H = { 'Content-Type': 'application/json' };

export async function fetchWorkState(): Promise<WorkState | null> {
  const res = await apiFetch('/v1/work/state');
  if (res.status === 404) return null;
  if (!res.ok) throw new WorkSettingError(`Work state unreadable: ${res.status}`);
  return res.json();
}

let cached: boolean | undefined;
// Only a clear 200 or 404 is cached; anything else fails closed as 'unreadable'.
export async function workEnabled(): Promise<boolean | 'unreadable'> {
  if (cached !== undefined) return cached;
  try {
    cached = (await fetchWorkState()) !== null;
    return cached;
  } catch {
    return 'unreadable';
  }
}

export async function fetchSourceHealth(): Promise<SourceHealth[] | null> {
  const res = await apiFetch('/v1/work/sources');
  if (res.status === 404) return null;
  if (!res.ok) throw new Error(`Failed: ${res.status}`);
  const data = await res.json();
  return Array.isArray(data) ? data : (data.sources ?? []);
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
    return { ok: false, status: body?.detail?.status ?? 'gone' };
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
  const base = `/v1/managed-agents/${agentId}/tasks`;
  const task = await send(base, 'POST', { description });
  const progress: Record<string, string> = {};
  if (project) progress.project = project;
  if (due) progress.due = due;
  if (!Object.keys(progress).length) return task;
  return send(`${base}/${task.id}`, 'PATCH', { progress });
}

export const setTaskStatus = (agentId: string, taskId: string, status: WorkTask['status']) =>
  send(`/v1/managed-agents/${agentId}/tasks/${taskId}`, 'PATCH', { status });
