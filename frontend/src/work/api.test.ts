import { beforeEach, describe, expect, it, vi } from 'vitest';

const fetchMock = vi.fn<typeof fetch>();
class MemoryStorage {
  private s = new Map<string, string>();
  getItem(k: string) { return this.s.has(k) ? (this.s.get(k) as string) : null; }
  setItem(k: string, v: string) { this.s.set(k, String(v)); }
  removeItem(k: string) { this.s.delete(k); }
  clear() { this.s.clear(); }
}
const json = (status: number, body: unknown = {}) =>
  new Response(JSON.stringify(body), { status, headers: { 'Content-Type': 'application/json' } });

beforeEach(() => {
  vi.resetModules();
  fetchMock.mockReset();
  globalThis.fetch = fetchMock;
  (globalThis as unknown as { localStorage: MemoryStorage }).localStorage = new MemoryStorage();
  localStorage.setItem('openjarvis-settings', JSON.stringify({ apiKey: 'sk-local-123' }));
});

const load = () => import('./api');

describe('work api', () => {
  it('fetchWorkState returns null on 404', async () => {
    fetchMock.mockResolvedValue(json(404));
    expect(await (await load()).fetchWorkState()).toBeNull();
  });
  it('an HTML 200 (SPA catch-all) means work is off', async () => {
    const html = () => new Response('<html></html>', { status: 200, headers: { 'Content-Type': 'text/html' } });
    fetchMock.mockImplementation(async () => html());
    const m = await load();
    expect(await m.fetchWorkState()).toBeNull();
    expect(await m.fetchSourceHealth()).toBeNull();
    expect(await m.workEnabled()).toBe(false);
  });
  it('fetchWorkState throws WorkSettingError on 500', async () => {
    fetchMock.mockResolvedValue(json(500));
    const m = await load();
    await expect(m.fetchWorkState()).rejects.toBeInstanceOf(m.WorkSettingError);
  });
  it('workEnabled shares one request between simultaneous callers', async () => {
    fetchMock.mockResolvedValue(json(404));
    const m = await load();
    expect(await Promise.all([m.workEnabled(), m.workEnabled()])).toEqual([false, false]);
    expect(fetchMock).toHaveBeenCalledTimes(1);
  });
  it('workEnabled does not cache a network error', async () => {
    const m = await load();
    fetchMock.mockRejectedValueOnce(new Error('net'));
    expect(await m.workEnabled()).toBe('unreadable');
    fetchMock.mockResolvedValueOnce(json(200, { agent_id: null, wait_seconds: 1, activity: [], waiting: [] }));
    expect(await m.workEnabled()).toBe(true);
    expect(await m.workEnabled()).toBe(true); // cached: no third fetch
    expect(fetchMock).toHaveBeenCalledTimes(2);
  });
  it('sends the access key', async () => {
    fetchMock.mockResolvedValue(json(404));
    await (await load()).fetchWorkState();
    const init = fetchMock.mock.calls[0][1] as RequestInit;
    expect((init.headers as Record<string, string>).Authorization).toBe('Bearer sk-local-123');
  });
  it('decideWork maps 200, 404, 409 and 503', async () => {
    const m = await load();
    fetchMock.mockResolvedValueOnce(json(200, { status: 'approved' }));
    expect(await m.decideWork('w-1', true)).toEqual({ ok: true, status: 'approved' });
    fetchMock.mockResolvedValueOnce(json(200, { status: 'denied' }));
    expect(await m.decideWork('w-1', false)).toEqual({ ok: true, status: 'rejected' });
    fetchMock.mockResolvedValueOnce(json(404));
    expect(await m.decideWork('w-1', true)).toEqual({ ok: false, status: 'gone' });
    fetchMock.mockResolvedValueOnce(json(409, { detail: { id: 'w-1', status: 'expired' } }));
    expect(await m.decideWork('w-1', true)).toEqual({ ok: false, status: 'expired' });
    fetchMock.mockResolvedValueOnce(json(503));
    expect(await m.decideWork('w-1', true)).toEqual({ ok: false, status: 'busy' });
    fetchMock.mockResolvedValueOnce(json(500));
    await expect(m.decideWork('w-1', true)).rejects.toThrow();
  });
  it('addTask patches progress only when given', async () => {
    const m = await load();
    const task = { id: 't1', agent_id: 'a', description: 'd', status: 'pending', progress: {}, created_at: 1 };
    fetchMock.mockResolvedValueOnce(json(200, task));
    await m.addTask('a', 'd', '');
    expect(fetchMock).toHaveBeenCalledTimes(1);
    fetchMock.mockResolvedValueOnce(json(200, task)).mockResolvedValueOnce(json(200, task));
    await m.addTask('a', 'd', 'P', '2026-01-01');
    expect(fetchMock).toHaveBeenCalledTimes(3);
    const patch = fetchMock.mock.calls[2][1] as RequestInit;
    expect(patch.method).toBe('PATCH');
    expect(JSON.parse(patch.body as string)).toEqual({ progress: { project: 'P', due: '2026-01-01' } });
  });
  it('fetchSourceHealth reads data.sources', async () => {
    fetchMock.mockResolvedValue(json(200, { sources: [{ name: 'a' }] }));
    expect(await (await load()).fetchSourceHealth()).toEqual([{ name: 'a' }]);
  });
  it('500 detail becomes the WorkSettingError message', async () => {
    fetchMock.mockResolvedValue(json(500, { detail: 'bad setting' }));
    await expect((await load()).fetchWorkState()).rejects.toThrow('bad setting');
  });
  it('decideWork maps 409 denied to rejected', async () => {
    fetchMock.mockResolvedValue(json(409, { detail: { id: 'w-1', status: 'denied' } }));
    expect(await (await load()).decideWork('w-1', true)).toEqual({ ok: false, status: 'rejected' });
  });
  it('addTask explains a failed progress patch', async () => {
    const m = await load();
    fetchMock.mockResolvedValueOnce(json(200, { id: 't1' })).mockResolvedValueOnce(json(500));
    await expect(m.addTask('a', 'd', 'P')).rejects.toThrow('not saved');
  });
  it('fetchSourceHealth 500 detail becomes the WorkSettingError message', async () => {
    fetchMock.mockResolvedValue(json(500, { detail: 'work-sources.toml is not valid' }));
    const m = await load();
    const err = await m.fetchSourceHealth().catch((e: unknown) => e);
    expect(err).toBeInstanceOf(m.WorkSettingError);
    expect((err as Error).message).toBe('work-sources.toml is not valid');
  });
  it('fetchSourceHealth returns null on 404', async () => {
    fetchMock.mockResolvedValue(json(404));
    expect(await (await load()).fetchSourceHealth()).toBeNull();
  });
});
