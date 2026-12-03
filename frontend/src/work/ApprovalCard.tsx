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

// Busy is retryable, so only the other results lock the buttons.
export function decisionResult(status: string): { label: string; final: boolean } {
  return { label: LABEL[status] ?? `Already ${status}`, final: status !== 'busy' };
}

// The words a card shows after a click; a network error reads as busy.
export async function decideLabel(id: string, approve: boolean): Promise<string> {
  try {
    const r = await decideWork(id, approve);
    // A 409 means someone already decided it: say so, never look like this click worked.
    return r.ok || r.status === 'gone' || r.status === 'busy' ? LABEL[r.status] : `Already ${r.status}`;
  } catch {
    return LABEL.busy;
  }
}

export function ApprovalCard({
  item,
  until,
  result: shown,
  onDecided,
}: {
  item: WorkApproval;
  until?: string;
  result?: string;
  onDecided: (id: string, result: string) => void;
}) {
  const [sending, setSending] = useState(false);
  const [own, setOwn] = useState<string | null>(null);
  const result = shown ?? own;

  const decide = async (approve: boolean) => {
    setSending(true);
    const label = await decideLabel(item.id, approve);
    setOwn(label);
    setSending(false);
    if (label !== LABEL.busy) onDecided(item.id, label);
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
          disabled={sending || (result !== null && result !== LABEL.busy)}
          aria-label={`Approve ${item.action_type}`}
          onClick={() => decide(true)}
          className="px-3 py-1.5 rounded-lg text-xs font-medium cursor-pointer"
          style={btn}
        >
          Approve
        </button>
        <button
          disabled={sending || (result !== null && result !== LABEL.busy)}
          aria-label={`Reject ${item.action_type}`}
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
