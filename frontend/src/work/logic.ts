import type { WorkApproval, WorkState, WorkTask } from './api';

export const COLUMNS: WorkTask['status'][] = ['pending', 'active', 'waiting', 'completed'];

export function byStatus(tasks: WorkTask[]): Record<WorkTask['status'], WorkTask[]> {
  const out = { pending: [], active: [], waiting: [], completed: [] } as Record<
    WorkTask['status'],
    WorkTask[]
  >;
  for (const t of tasks) out[t.status]?.push(t);
  return out;
}

export function projectProgress(tasks: WorkTask[]) {
  const m = new Map<string, { project: string; done: number; total: number }>();
  for (const t of tasks) {
    const project = t.progress.project || 'No project';
    const p = m.get(project) ?? { project, done: 0, total: 0 };
    p.total++;
    if (t.status === 'completed') p.done++;
    m.set(project, p);
  }
  return [...m.values()].sort((a, b) => a.project.localeCompare(b.project));
}

export const workItems = (pending: WorkApproval[]) =>
  pending
    .filter((a) => a.id.startsWith('w-'))
    .sort((a, b) => Date.parse(b.created_at) - Date.parse(a.created_at));

export function chatCards(pending: WorkApproval[], waiting: WorkState['waiting']) {
  const until = new Map(waiting.map((w) => [w.id, w.until]));
  return workItems(pending)
    .filter((a) => until.has(a.id))
    .map((item) => ({ item, until: until.get(item.id) as string }));
}

export const pollEveryMs = (o: { enabled: boolean; active: boolean; ms: number }) =>
  o.enabled && o.active ? o.ms : null;

export const tabVisible = () => typeof document === 'undefined' || document.visibilityState !== 'hidden';

export const hhmm = (iso: string) =>
  new Date(iso).toLocaleTimeString([], { hour: '2-digit', minute: '2-digit', hour12: false });

// Tasks not done whose due date (first 10 chars, YYYY-MM-DD) is on or before
// today (local), oldest first. Anything else is skipped.
export function dueFollowups(tasks: WorkTask[], today: string) {
  return tasks
    .flatMap((task) => {
      const due = typeof task.progress?.due === 'string' ? task.progress.due.slice(0, 10) : '';
      const ok = /^\d{4}-\d{2}-\d{2}$/.test(due) && !Number.isNaN(Date.parse(due)) && due <= today && task.status !== 'completed';
      return ok ? [{ task, due, overdue: due < today }] : [];
    })
    .sort((a, b) => (a.due < b.due ? -1 : a.due > b.due ? 1 : 0));
}
