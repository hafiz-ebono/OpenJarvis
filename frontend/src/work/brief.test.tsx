import { renderToStaticMarkup } from 'react-dom/server';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import inputAreaSrc from '../components/Chat/InputArea.tsx?raw';

const nav = vi.hoisted(() => ({ state: undefined as unknown, navigate: vi.fn() }));
vi.mock('react-router', () => ({
  useLocation: () => ({ pathname: '/', state: nav.state }),
  useNavigate: () => nav.navigate,
}));
vi.mock('react', async (orig) => ({
  ...(await orig<typeof import('react')>()),
  useEffect: (f: () => void) => f(),
}));

import type { WorkTask } from './api';
import { askDraft } from './ask';
import { BriefPanel } from './BriefPanel';
import { useWorkDraft } from './useWorkDraft';

const task = (due?: string): WorkTask => ({
  id: 't1', agent_id: 'a', description: 'Send plan', status: 'pending',
  progress: due ? { due } : {}, created_at: 1,
});
const last = (over = {}) => ({
  text: 'hello', answered: ['calendar'], failed: ['mail: broke'], off: ['chat'],
  trigger: 'click' as const, started_at: '', finished_at: '', error: '', ...over,
});
const panel = (brief: object, followups: object[] = []) =>
  renderToStaticMarkup(
    <BriefPanel
      brief={{ daily_at: '08:30', running: false, last: null, ...brief } as never}
      followups={followups as never}
      onRun={() => {}} onSetTime={() => {}} onAsk={() => {}}
    />,
  );

describe('BriefPanel', () => {
  it('escapes brief text', () => {
    const out = panel({ last: last({ text: '<script>x</script>' }) });
    expect(out).toContain('&lt;script&gt;');
    expect(out).not.toContain('<script>');
  });
  it('shows error in place of text, and the file error', () => {
    const out = panel({ last: last({ error: 'The model did not answer' }), error: 'brief file unreadable' });
    expect(out).toContain('The model did not answer');
    expect(out).not.toContain('hello');
    expect(out).toContain('brief file unreadable');
  });
  it('lists answered, failed and off', () => {
    const out = panel({ last: last() });
    expect(out).toContain('Sources answered: calendar');
    expect(out).toContain('mail: broke');
    expect(out).toContain('Off: chat');
  });
  it('disables Run while running', () => {
    expect(panel({ running: true })).toMatch(/<button[^>]*disabled[^>]*>Run brief/);
  });
  it('shows overdue label and Ask', () => {
    const out = panel({}, [{ task: task('2026-12-01'), due: '2026-12-01', overdue: true }]);
    expect(out).toContain('overdue');
    expect(out).toContain('Ask');
    expect(out).toContain('Follow-ups due');
  });
});

describe('schedule input', () => {
  it('shows the saved time, saves via Save, Off is labelled', () => {
    const out = panel({ daily_at: '08:30' });
    expect(out).toContain('value="08:30"');
    expect(out).toMatch(/<button[^>]*disabled[^>]*>Save/);
    expect(out).toContain('aria-label="Turn daily brief off"');
    expect(panel({ daily_at: null })).toContain('value=""');
    expect(out).not.toMatch(/<input[^>]*onChange/);
  });
});

describe('Ask', () => {
  it('builds the draft', () => {
    expect(askDraft(task('2026-12-01'))).toBe('Check this follow-up: Send plan (task t1, due 2026-12-01)');
    expect(askDraft(task())).toBe('Check this task: Send plan (task t1)');
  });
  it('InputArea calls useWorkDraft', () => {
    expect(inputAreaSrc).toContain('useWorkDraft(setInput)');
  });
});

describe('useWorkDraft', () => {
  beforeEach(() => nav.navigate.mockReset());
  it('fills the input once and clears state', () => {
    nav.state = { workDraft: 'x' };
    const set = vi.fn();
    useWorkDraft(set);
    expect(set).toHaveBeenCalledOnce();
    expect(set).toHaveBeenCalledWith('x');
    expect(nav.navigate).toHaveBeenCalledWith('/', { replace: true, state: null });
  });
  it.each([undefined, { workDraft: 5 }, null])('ignores %j', (s) => {
    nav.state = s;
    const set = vi.fn();
    useWorkDraft(set);
    expect(set).not.toHaveBeenCalled();
    expect(nav.navigate).not.toHaveBeenCalled();
  });
});

describe('brief api', () => {
  const fetchMock = vi.fn<typeof fetch>();
  const json = (status: number, body: unknown = {}) =>
    new Response(JSON.stringify(body), { status, headers: { 'Content-Type': 'application/json' } });
  beforeEach(() => {
    vi.resetModules();
    fetchMock.mockReset();
    vi.stubGlobal('fetch', fetchMock);
    const s = new Map<string, string>();
    vi.stubGlobal('localStorage', {
      getItem: (k: string) => s.get(k) ?? null,
      setItem: (k: string, v: string) => void s.set(k, v),
      removeItem: (k: string) => void s.delete(k),
    });
    localStorage.setItem('openjarvis-settings', JSON.stringify({ apiKey: 'sk-local-123' }));
  });
  afterEach(() => vi.unstubAllGlobals());
  const load = () => import('./api');
  it('runBrief posts with the bearer header', async () => {
    fetchMock.mockResolvedValue(json(200, last()));
    const out = await (await load()).runBrief();
    expect(out).toMatchObject({ text: 'hello' });
    const [url, init] = fetchMock.mock.calls[0];
    expect(String(url)).toContain('/v1/work/brief');
    expect(init?.method).toBe('POST');
    expect(JSON.stringify(init?.headers)).toContain('Bearer sk-local-123');
  });
  it('409 is busy', async () => {
    fetchMock.mockResolvedValue(json(409, { detail: 'A brief is already running' }));
    expect(await (await load()).runBrief()).toEqual({ busy: true });
  });
  it('400 throws the server message', async () => {
    fetchMock.mockResolvedValue(json(400, { error: { message: 'Claude key missing' } }));
    await expect((await load()).runBrief()).rejects.toThrow('Claude key missing');
  });
  it('setBriefTime(null) sends null', async () => {
    fetchMock.mockResolvedValue(json(200, { daily_at: null }));
    expect(await (await load()).setBriefTime(null)).toBeNull();
    const [, init] = fetchMock.mock.calls[0];
    expect(init?.method).toBe('PUT');
    expect(init?.body).toBe('{"daily_at":null}');
  });
  it('setBriefTime throws a 422 detail', async () => {
    fetchMock.mockResolvedValue(json(422, { detail: 'bad time' }));
    await expect((await load()).setBriefTime('xx')).rejects.toThrow('bad time');
  });
});
