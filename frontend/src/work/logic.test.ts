import { describe, expect, it } from 'vitest';
import { byStatus, chatCards, dueFollowups, pollEveryMs, projectProgress, workItems } from './logic';
import type { WorkApproval, WorkTask } from './api';

const t = (status: WorkTask['status'], project?: string): WorkTask => ({
  id: Math.random().toString(),
  agent_id: 'a',
  description: 'd',
  status,
  progress: project === undefined ? {} : { project },
  created_at: 1,
});
const ap = (id: string, created_at: string): WorkApproval => ({
  id,
  action_type: 'x',
  description: 'd',
  payload: {},
  permission_key: 'k',
  tier: 'high',
  status: 'pending',
  created_at,
  expires_at: '2099-01-01T00:00:00Z',
});

describe('logic', () => {
  it('projectProgress counts done over all per project', () => {
    const out = projectProgress([t('completed', 'B'), t('pending', 'B'), t('active'), t('completed', 'A')]);
    expect(out).toEqual([
      { project: 'A', done: 1, total: 1 },
      { project: 'B', done: 1, total: 2 },
      { project: 'No project', done: 0, total: 1 },
    ]);
  });
  it('byStatus puts waiting in its own column', () => {
    const g = byStatus([t('waiting'), t('pending'), t('completed')]);
    expect(g.waiting).toHaveLength(1);
    expect(g.pending).toHaveLength(1);
    expect(g.active).toHaveLength(0);
  });
  it('workItems ignores upstream ids', () => {
    const out = workItems([ap('w-1', '2026-01-01'), ap('u-2', '2026-01-03'), ap('w-3', '2026-01-02')]);
    expect(out.map((a) => a.id)).toEqual(['w-3', 'w-1']);
  });
  it('chatCards keeps only ids the gate waits on', () => {
    const out = chatCards(
      [ap('w-new', '2026-01-02'), ap('w-old', '2026-01-01')],
      [{ id: 'w-old', until: 'U' }],
    );
    expect(out.map((c) => [c.item.id, c.until])).toEqual([['w-old', 'U']]);
  });
  it('pollEveryMs is null when off', () => {
    expect(pollEveryMs({ enabled: false, active: true, ms: 5 })).toBeNull();
  });
  it('pollEveryMs null when not active', () => {
    expect(pollEveryMs({ enabled: true, active: false, ms: 5 })).toBeNull();
  });
  it('pollEveryMs is ms otherwise', () => {
    expect(pollEveryMs({ enabled: true, active: true, ms: 5 })).toBe(5);
  });
});

describe('dueFollowups', () => {
  const t = (id: string, status: WorkTask['status'], due?: string): WorkTask => ({
    id, agent_id: 'a', description: id, status, progress: due === undefined ? {} : { due }, created_at: 1,
  });
  it('lists due and overdue, oldest first, skipping the rest', () => {
    const out = dueFollowups(
      [
        t('today', 'active', '2026-12-02'),
        t('y1', 'pending', '2026-12-01'),
        t('tomorrow', 'pending', '2026-12-03'),
        t('done', 'completed', '2026-12-01'),
        t('soon', 'pending', 'soon'),
        t('none', 'pending'),
        t('bad', 'pending', '2026-13-99'),
        t('y2', 'pending', '2026-12-01T09:00'),
      ],
      '2026-12-02',
    );
    expect(out.map((f) => f.task.id)).toEqual(['y1', 'y2', 'today']);
    expect(out.map((f) => f.overdue)).toEqual([true, true, false]);
    expect(out[1].due).toBe('2026-12-01');
  });
});
