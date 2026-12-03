import { useEffect, useRef, useState } from 'react';
import { fetchPendingApprovals } from '../lib/api';
import { useAppStore } from '../lib/store';
import { fetchWorkState, workEnabled, WorkSettingError, type WorkApproval } from './api';
import { ApprovalCard } from './ApprovalCard';
import { chatCards, pollEveryMs } from './logic';
import { tabVisible } from './WorkPage';

type Card = { item: WorkApproval; until: string };

// One poll. null = leave the cards as they are (a transient error, or the poll
// was outlived: streaming stopped while it was in flight). An unreadable work
// setting clears them (fail closed).
export async function loadCards(live: () => boolean): Promise<Card[] | null> {
  try {
    const [s, pending] = await Promise.all([fetchWorkState(), fetchPendingApprovals()]);
    if (!live()) return null;
    return s ? chatCards(pending, s.waiting) : [];
  } catch (e) {
    if (!live()) return null;
    return e instanceof WorkSettingError ? [] : null;
  }
}

// Fresh cards, plus decided cards kept so their result stays readable until
// streaming ends.
export const keepDecided = (prev: Card[], fresh: Card[], results: Record<string, string>) => [
  ...fresh,
  ...prev.filter((c) => results[c.item.id] && !fresh.some((f) => f.item.id === c.item.id)),
];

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
  const [visible, setVisible] = useState(tabVisible);
  const [cards, setCards] = useState<Card[]>([]);
  const [results, setResults] = useState<Record<string, string>>({});
  const resultsRef = useRef(results);
  resultsRef.current = results;
  const busy = useRef(false);

  useEffect(() => {
    workEnabled().then((v) => setEnabled(v === true));
    const on = () => setVisible(tabVisible());
    document.addEventListener('visibilitychange', on);
    return () => document.removeEventListener('visibilitychange', on);
  }, []);

  const [tick, setTick] = useState(0);
  useEffect(() => {
    const ms = pollEveryMs({ enabled, active: streaming && visible, ms: 2000 });
    if (ms === null) {
      if (!streaming) {
        setCards([]);
        setResults({});
      }
      return;
    }
    let live = true;
    const poll = async () => {
      if (busy.current) return;
      busy.current = true;
      const fresh = await loadCards(() => live);
      busy.current = false;
      if (fresh) setCards((prev) => keepDecided(prev, fresh, resultsRef.current));
    };
    poll();
    const t = setInterval(poll, ms);
    return () => {
      live = false;
      clearInterval(t);
    };
  }, [enabled, streaming, visible, tick]);

  return (
    <ChatCardsView
      cards={cards}
      results={results}
      onDecided={(id, r) => {
        setResults((m) => ({ ...m, [id]: r }));
        setTick((n) => n + 1);
      }}
    />
  );
}
