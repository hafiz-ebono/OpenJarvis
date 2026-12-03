import sidebarSrc from '../components/Sidebar/Sidebar.tsx?raw';
import appSrc from '../App.tsx?raw';
import { renderToStaticMarkup } from 'react-dom/server';
import { describe, expect, it, vi } from 'vitest';

vi.mock('../lib/store', () => ({ useAppStore: { getState: () => ({}) } }));
const { enabled } = vi.hoisted(() => ({ enabled: vi.fn() }));
vi.mock('./api', async (orig) => ({
  ...(await orig<typeof import('./api')>()),
  decideWork: vi.fn(),
  workEnabled: enabled,
}));
vi.mock('sonner', () => ({ toast: { error: vi.fn() } }));

import type { WorkApproval, WorkState, WorkTask } from './api';
import { ApprovalCard, decisionResult } from './ApprovalCard';
import { pollEveryMs, tabVisible } from './logic';
import workPageSrc from './WorkPage.tsx?raw';
import { askAction, WorkView, workNavItem, workNotice } from './WorkPage';

const state: WorkState = {
  brief: { daily_at: null, running: false, last: null },
  agent_id: 'a1',
  wait_seconds: 300,
  activity: [{ id: 1, at: '2026-12-02T10:00', who: 'assistant', kind: 'task', text: 'drafted reply' }],
  waiting: [{ id: 'w-1', until: '10:05' }],
};
const task = (id: string, status: WorkTask['status']): WorkTask => ({
  id, agent_id: 'a1', description: `task ${id}`, status, progress: { project: 'Alpha' }, created_at: 1,
});
const approval = (description: string): WorkApproval => ({
  id: 'w-1', action_type: 'send_email', description, payload: {}, permission_key: 'k',
  tier: 'high', status: 'pending', created_at: '2026-12-02T10:00:00Z', expires_at: '',
});
const base = {
  state,
  tasks: [task('1', 'completed'), task('2', 'pending'), task('3', 'active')],
  approvals: [approval('hi')],
  sources: null,
  onAdd: () => {},
  onStatus: () => {},
  onDecided: () => {},
};
const html = (p: Partial<Parameters<typeof WorkView>[0]> = {}) =>
  renderToStaticMarkup(<WorkView {...base} {...p} />);

describe('WorkView', () => {
  it('renders each section with sample data', () => {
    const out = html({
      sources: [{ name: 'mail', mode: 'x', state: 'failed', detail: 'login failed', checked_at: null }],
    });
    expect(out).toContain('1 / 3');
    for (const t of ['To do', 'In progress', 'Waiting', 'Done']) expect(out).toContain(t);
    expect(out).toContain('assistant: drafted reply');
    expect(out).toContain('failed');
    expect(out).toContain('login failed');
    expect(out).toContain('type="date"');
  });
  it('card escapes markup and shows full description', () => {
    const big = '<script>x</script>' + 'a'.repeat(10000);
    const out = renderToStaticMarkup(<ApprovalCard item={approval(big)} until="10:05" onDecided={() => {}} />);
    expect(out).toContain('&lt;script&gt;');
    expect(out).not.toContain('<script>');
    expect(out).toContain('a'.repeat(10000));
    expect(out).toMatch(/<pre[^>]*>&lt;script/);
    expect(out).toContain('10:05');
  });
  it('no agent shows the agent manager hint', () => {
    expect(html({ state: { ...state, agent_id: null } })).toContain('agent manager');
  });
  it('empty approvals say nothing is waiting', () => {
    expect(html({ approvals: [] })).toContain('Nothing is waiting');
  });
  it('missing source health shows neutral text', () => {
    expect(html()).toContain('No source health to show');
    expect(html({ sources: [] })).toContain('No source health to show');
  });
  it('source error text is shown', () => {
    expect(html({ sourcesError: 'config broken' })).toContain('config broken');
  });
  it('taskActions slot renders per task', () => {
    const out = html({ taskActions: (t) => <i>slot-{t.id}</i> });
    for (const id of ['1', '2', '3']) expect(out).toContain(`slot-${id}`);
  });
});

describe('Ask on every card', () => {
  it('renders one Ask button per task and WorkPage uses it', () => {
    const out = html({ taskActions: askAction(() => {}) });
    expect(out.match(/aria-label="Ask: task \d"/g)).toHaveLength(3);
    expect(workPageSrc).toContain('taskActions={askAction(ask)}');
  });
});

describe('hooks', () => {
  it('hooks present', () => {
    expect(sidebarSrc).toContain('useWorkNav()');
    expect(sidebarSrc).toContain('...(workNav ? [workNav] : [])');
    expect(appSrc).toContain('<Route path="work" element={<WorkPage />} />');
  });
});

describe('work off and retry', () => {
  it('work off shows the notice and hides the nav entry', async () => {
    expect(workNotice(false)).toBe('Work mode is off.');
    expect(workNotice('unreadable')).toContain('unreadable');
    enabled.mockResolvedValue(false);
    expect(await workNavItem()).toBeNull();
    enabled.mockResolvedValue('unreadable');
    expect(await workNavItem()).toBeNull();
    enabled.mockResolvedValue(true);
    expect((await workNavItem())?.path).toBe('/work');
  });
  it('busy leaves the buttons usable, final results lock them', () => {
    expect(decisionResult('busy')).toEqual({ label: 'Busy, try again', final: false });
    expect(decisionResult('approved').final).toBe(true);
    expect(decisionResult('expired')).toEqual({ label: 'Already expired', final: true });
  });
  it('polling stops while the tab is hidden', () => {
    vi.stubGlobal('document', { visibilityState: 'hidden' });
    expect(tabVisible()).toBe(false);
    expect(pollEveryMs({ enabled: true, active: tabVisible(), ms: 5000 })).toBeNull();
    vi.stubGlobal('document', { visibilityState: 'visible' });
    expect(pollEveryMs({ enabled: true, active: tabVisible(), ms: 5000 })).toBe(5000);
    vi.unstubAllGlobals();
  });
});
