import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

const { updateSettings } = vi.hoisted(() => ({ updateSettings: vi.fn() }));
vi.mock('../lib/store', () => ({
  useAppStore: { getState: () => ({ updateSettings }) },
}));

import { consumeBootstrapToken } from './bootstrap';

const TOKEN = 'abcdefghijklmnopqrstuvwxyz0123456789_-AB';
const order: string[] = [];
const replaceState = vi.fn(() => {
  order.push('replaceState');
});
const fetchMock = vi.fn<typeof fetch>();

function setHash(hash: string) {
  vi.stubGlobal('location', { hash, pathname: '/chat', search: '?a=1' });
}

beforeEach(() => {
  order.length = 0;
  updateSettings.mockReset();
  replaceState.mockClear();
  fetchMock.mockReset();
  fetchMock.mockImplementation(async () => {
    order.push('fetch');
    return new Response(JSON.stringify({ api_key: 'k-SENTINEL' }), {
      status: 200,
    });
  });
  vi.stubGlobal('history', { replaceState });
  vi.stubGlobal('fetch', fetchMock);
  vi.spyOn(console, 'warn').mockImplementation(() => {});
});

afterEach(() => {
  vi.unstubAllGlobals();
  vi.restoreAllMocks();
});

describe('consumeBootstrapToken', () => {
  it('clears the hash before fetching, then stores the key', async () => {
    setHash(`#ojw=${TOKEN}`);
    await consumeBootstrapToken();
    expect(order).toEqual(['replaceState', 'fetch']);
    expect(replaceState).toHaveBeenCalledWith(null, '', '/chat?a=1');
    const [url, init] = fetchMock.mock.calls[0];
    expect(url).toBe('/work-auth/exchange');
    expect(init?.method).toBe('POST');
    expect(JSON.parse(String(init?.body))).toEqual({ token: TOKEN });
    expect(updateSettings).toHaveBeenCalledWith({ apiKey: 'k-SENTINEL' });
    expect(console.warn).not.toHaveBeenCalled();
  });

  it('does nothing without the hash', async () => {
    for (const hash of ['', '#other', '#ojw=short', `#ojw=${TOKEN}&x=1`]) {
      setHash(hash);
      await consumeBootstrapToken();
    }
    expect(fetchMock).not.toHaveBeenCalled();
    expect(replaceState).not.toHaveBeenCalled();
    expect(updateSettings).not.toHaveBeenCalled();
  });

  it('keeps the key unchanged on 403 and never throws or logs secrets', async () => {
    setHash(`#ojw=${TOKEN}`);
    fetchMock.mockResolvedValue(
      new Response(JSON.stringify({ error: 'invalid or used' }), { status: 403 }),
    );
    await expect(consumeBootstrapToken()).resolves.toBeUndefined();
    expect(updateSettings).not.toHaveBeenCalled();
    expect(console.warn).toHaveBeenCalledWith(
      'access key handoff failed; paste the key in Settings',
    );
    expect(JSON.stringify(vi.mocked(console.warn).mock.calls)).not.toContain(TOKEN);
  });

  it('swallows a network error', async () => {
    setHash(`#ojw=${TOKEN}`);
    fetchMock.mockRejectedValue(new TypeError('network'));
    await expect(consumeBootstrapToken()).resolves.toBeUndefined();
    expect(updateSettings).not.toHaveBeenCalled();
  });
});
