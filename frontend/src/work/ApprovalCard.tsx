import { useState } from 'react';
import { decideWork, type WorkApproval } from './api';

const border = { border: '1px solid var(--color-border)', background: 'var(--color-bg-secondary)' };
const btn = {
  background: 'var(--color-bg-secondary)',
  color: 'var(--color-text-secondary)',
  border: '1px solid var(--color-border)',
};

const LABEL: Record<string, string> = {
  approved: 'Approved',
  rejected: 'Rejected',
  gone: 'No longer waiting',
  busy: 'Busy, try again',
};

export function ApprovalCard({
  item,
  until,
  onDecided,
}: {
  item: WorkApproval;
  until?: string;
  onDecided: (id: string) => void;
}) {
  const [sending, setSending] = useState(false);
  const [result, setResult] = useState<string | null>(null);

  const decide = async (approve: boolean) => {
    setSending(true);
    try {
      const r = await decideWork(item.id, approve);
      setResult(LABEL[r.status] ?? `Already ${r.status}`);
      if (r.status !== 'busy') onDecided(item.id);
    } catch {
      setResult('Busy, try again');
    } finally {
      setSending(false);
    }
  };

  return (
    <div className="rounded-lg p-3 flex flex-col gap-2" style={border}>
      <div className="text-sm font-medium" style={{ color: 'var(--color-text)' }}>
        {item.action_type}
      </div>
      <pre
        className="text-xs whitespace-pre-wrap overflow-y-auto max-h-64"
        style={{ color: 'var(--color-text-secondary)' }}
      >
        {item.description}
      </pre>
      {until && (
        <div className="text-xs" style={{ color: 'var(--color-text-tertiary)' }}>
          Waiting for your answer until {until}
        </div>
      )}
      <div className="flex items-center gap-2">
        <button
          disabled={sending || result !== null}
          onClick={() => decide(true)}
          className="px-3 py-1.5 rounded-lg text-xs font-medium cursor-pointer"
          style={btn}
        >
          Approve
        </button>
        <button
          disabled={sending || result !== null}
          onClick={() => decide(false)}
          className="px-3 py-1.5 rounded-lg text-xs font-medium cursor-pointer"
          style={btn}
        >
          Reject
        </button>
        {result && (
          <span className="text-xs" style={{ color: 'var(--color-text-tertiary)' }}>
            {result}
          </span>
        )}
      </div>
    </div>
  );
}
