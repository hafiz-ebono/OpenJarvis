import { useCallback, useEffect, useState } from 'react';
import { fetchPendingApprovals } from '../lib/api';
import { useAppStore } from '../lib/store';
import { fetchWorkState, workEnabled, type WorkApproval } from './api';
import { ApprovalCard } from './ApprovalCard';
import { chatCards, pollEveryMs } from './logic';

type Card = { item: WorkApproval; until: string };

const hhmm = (iso: string) =>
  new Date(iso).toLocaleTimeString([], { hour: '2-digit', minute: '2-digit', hour12: false });

export function ChatCardsView({
  cards,
  results,
  onDecided,
}: {
  cards: Card[];
  results: Record<string, string>;
  onDecided: (id: string, result: string) => void;
}) {
  if (!cards.length) return null;
  return (
    <div className="flex flex-col gap-2 mb-4">
      {cards.map(({ item, until }) => (
        <div key={item.id} className="flex flex-col gap-1">
          <ApprovalCard item={item} result={results[item.id]} onDecided={onDecided} />
          <div className="text-xs" style={{ color: 'var(--color-text-tertiary)' }}>
            The assistant waits until {hhmm(until)}. After that it stays in the bell and still runs
            when you approve.
          </div>
        </div>
      ))}
    </div>
  );
}

// Shown under the current chat while it streams: only the items the gate is
// waiting on for a live call. Renders nothing (and never polls) with work mode off.
export function ChatApprovalCards() {
  const activeId = useAppStore((s) => s.activeId);
  const streamState = useAppStore((s) => s.streamState);
  const streaming = streamState.isStreaming && streamState.conversationId === activeId;
  const [enabled, setEnabled] = useState(false);
  const [cards, setCards] = useState<Card[]>([]);
  const [results, setResults] = useState<Record<string, string>>({});

  useEffect(() => {
    workEnabled().then((v) => setEnabled(v === true));
  }, []);

  const refresh = useCallback(async () => {
    try {
      const [s, pending] = await Promise.all([fetchWorkState(), fetchPendingApprovals()]);
      setCards(s ? chatCards(pending, s.waiting) : []);
    } catch {
      // Transient failure: keep the cards shown; the next poll retries.
    }
  }, []);

  useEffect(() => {
    const ms = pollEveryMs({ enabled, active: streaming, ms: 2000 });
    if (ms === null) {
      setCards([]);
      return;
    }
    refresh();
    const t = setInterval(refresh, ms);
    return () => clearInterval(t);
  }, [enabled, streaming, refresh]);

  return (
    <ChatCardsView
      cards={cards}
      results={results}
      onDecided={(id, r) => {
        setResults((m) => ({ ...m, [id]: r }));
        refresh();
      }}
    />
  );
}
