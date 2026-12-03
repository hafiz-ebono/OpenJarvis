import chatAreaSrc from '../components/Chat/ChatArea.tsx?raw';
import { renderToStaticMarkup } from 'react-dom/server';
import { describe, expect, it, vi } from 'vitest';

vi.mock('../lib/store', () => ({
  useAppStore: (sel: (s: unknown) => unknown) =>
    sel({ activeId: 'c1', streamState: { isStreaming: true, conversationId: 'c1' } }),
}));
vi.mock('./api', async (orig) => ({
  ...(await orig<typeof import('./api')>()),
  decideWork: vi.fn(),
  fetchWorkState: vi.fn(),
}));
vi.mock('../lib/api', async (orig) => ({
  ...(await orig<typeof import('../lib/api')>()),
  fetchPendingApprovals: vi.fn(),
}));

import { fetchPendingApprovals } from '../lib/api';
import { decideWork, fetchWorkState, WorkSettingError, type WorkApproval } from './api';
import { decideLabel } from './ApprovalCard';
import { ChatApprovalCards, ChatCardsView, keepDecided, loadCards } from './ChatApprovalCards';

const until = '2026-12-02T12:05:00.000000+00:00';
const item: WorkApproval = {
  id: 'w-1', action_type: 'send_email', description: 'Send "hello" to the team', payload: {},
  permission_key: 'k', tier: 'work', status: 'pending', created_at: '2026-12-02T12:00:00Z', expires_at: '',
};
const view = (results: Record<string, string> = {}) =>
  renderToStaticMarkup(<ChatCardsView cards={[{ item, until }]} results={results} onDecided={() => {}} />);

describe('ChatApprovalCards', () => {
  it('shows a card per waited item with its deadline', () => {
    const out = view();
    const hhmm = new Date(until).toLocaleTimeString([], { hour: '2-digit', minute: '2-digit', hour12: false });
    expect(out).toContain('Send &quot;hello&quot; to the team');
    expect(out).toContain(`The assistant waits until ${hhmm}.`);
    expect(out).toContain('still runs when you approve');
    expect(out.match(/<button/g)?.length).toBe(2);
  });
  it('card shows the state after a 409', async () => {
    vi.mocked(decideWork).mockResolvedValue({ ok: false, status: 'approved' });
    const label = await decideLabel('w-1', true);
    expect(view({ 'w-1': label })).toContain('Already approved');
  });
  it('chat cards render nothing when work is off', () => {
    expect(renderToStaticMarkup(<ChatApprovalCards />)).toBe('');
    expect(renderToStaticMarkup(<ChatCardsView cards={[]} results={{}} onDecided={() => {}} />)).toBe('');
  });
  it('a poll that outlives streaming never brings cards back', async () => {
    vi.mocked(fetchWorkState).mockResolvedValue({ agent_id: null, brief: { daily_at: null, running: false, last: null }, wait_seconds: 300, activity: [], waiting: [{ id: 'w-1', until }] });
    vi.mocked(fetchPendingApprovals).mockResolvedValue([item as never]);
    expect(await loadCards(() => true)).toEqual([{ item, until }]);
    expect(await loadCards(() => false)).toBeNull();
  });
  it('an unreadable work setting clears the cards', async () => {
    vi.mocked(fetchWorkState).mockRejectedValue(new WorkSettingError('broken'));
    expect(await loadCards(() => true)).toEqual([]);
    vi.mocked(fetchWorkState).mockRejectedValue(new Error('network'));
    expect(await loadCards(() => true)).toBeNull();
  });
  it('decided cards stay visible with their result', () => {
    const other = { item: { ...item, id: 'w-2' }, until };
    const prev = [{ item, until }, other];
    expect(keepDecided(prev, [], { 'w-1': 'No longer waiting' })).toEqual([{ item, until }]);
    expect(keepDecided(prev, [other], {})).toEqual([other]);
  });
  it('ChatArea hook present', () => {
    expect(chatAreaSrc).toContain('<ChatApprovalCards />');
  });
});
