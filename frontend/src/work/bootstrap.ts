import { useAppStore } from '../lib/store';

// `jarvis work start` opens /#ojw=<one-time token>. Trade it once for the
// access key. Without the hash (work mode off, or any other visit) a no-op.
const HASH = /^#ojw=([A-Za-z0-9_-]{20,})$/;

export async function consumeBootstrapToken(): Promise<void> {
  try {
    const match = HASH.exec(location.hash);
    if (!match) return;
    // Drop the token from the address bar and history before any request.
    history.replaceState(null, '', location.pathname + location.search);
    // Relative on purpose: getBase() may point at a remote server.
    const res = await fetch('/work-auth/exchange', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ token: match[1] }),
      cache: 'no-store',
    });
    if (!res.ok) throw new Error();
    const { api_key: apiKey } = (await res.json()) as { api_key?: unknown };
    if (typeof apiKey !== 'string' || !apiKey) throw new Error();
    useAppStore.getState().updateSettings({ apiKey });
  } catch {
    console.warn('access key handoff failed; paste the key in Settings');
  }
}
