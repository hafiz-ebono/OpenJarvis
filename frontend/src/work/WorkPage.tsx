import { useCallback, useEffect, useRef, useState, type ReactNode } from 'react';
import { Briefcase } from 'lucide-react';
import { toast } from 'sonner';
import { fetchPendingApprovals } from '../lib/api';
import {
  addTask,
  fetchSourceHealth,
  fetchWorkState,
  fetchWorkTasks,
  runBrief,
  setBriefTime,
  setTaskStatus,
  WorkSettingError,
  workEnabled,
  type SourceHealth,
  type WorkApproval,
  type WorkState,
  type WorkTask,
} from './api';
import { ApprovalCard } from './ApprovalCard';
import { useAskAssistant } from './ask';
import { BriefPanel } from './BriefPanel';
import { byStatus, COLUMNS, dueFollowups, hhmm, pollEveryMs, projectProgress, tabVisible, workItems } from './logic';

const TITLES: Record<WorkTask['status'], string> = {
  pending: 'To do',
  active: 'In progress',
  waiting: 'Waiting',
  completed: 'Done',
};
const MOVES: { label: string; to: WorkTask['status'] }[] = [
  { label: 'Start', to: 'active' },
  { label: 'Waiting', to: 'waiting' },
  { label: 'Done', to: 'completed' },
];

const card = { border: '1px solid var(--color-border)', background: 'var(--color-bg-secondary)' };
const muted = { color: 'var(--color-text-tertiary)' };
const btn = {
  background: 'var(--color-bg-secondary)',
  color: 'var(--color-text-secondary)',
  border: '1px solid var(--color-border)',
};

function Section({ title, children }: { title: string; children: ReactNode }) {
  return (
    <section className="mb-6">
      <h2 className="text-sm font-semibold mb-2" style={{ color: 'var(--color-text)' }}>
        {title}
      </h2>
      {children}
    </section>
  );
}

function AddForm({ onAdd }: { onAdd: (d: string, project: string, due?: string) => void }) {
  return (
    <form
      className="flex flex-wrap gap-2 mb-3"
      onSubmit={(e) => {
        e.preventDefault();
        const f = new FormData(e.currentTarget);
        const description = String(f.get('description') ?? '').trim();
        if (!description) return;
        onAdd(description, String(f.get('project') ?? '').trim(), String(f.get('due') ?? '') || undefined);
        e.currentTarget.reset();
      }}
    >
      <input aria-label="Task description" name="description" placeholder="Description" className="px-2 py-1 text-sm rounded-lg flex-1" style={card} />
      <input aria-label="Task project" name="project" placeholder="Project" className="px-2 py-1 text-sm rounded-lg" style={card} />
      <input aria-label="Task due date" name="due" type="date" className="px-2 py-1 text-sm rounded-lg" style={card} />
      <button type="submit" className="px-3 py-1 rounded-lg text-xs font-medium cursor-pointer" style={btn}>
        Add task
      </button>
    </form>
  );
}

export function WorkView(props: {
  state: WorkState;
  tasks: WorkTask[];
  approvals: WorkApproval[];
  sources: SourceHealth[] | null;
  sourcesError?: string;
  onAdd: (description: string, project: string, due?: string) => void;
  onStatus: (id: string, status: WorkTask['status']) => void;
  onDecided: (id: string) => void;
  taskActions?: (task: WorkTask) => ReactNode;
  children?: ReactNode;
}) {
  const { state, tasks, sources } = props;
  const waiting = new Map(state.waiting.map((w) => [w.id, w.until]));
  const items = workItems(props.approvals);
  const cols = byStatus(tasks);
  return (
    <div className="flex-1 overflow-y-auto px-6 py-10">
      <div className="max-w-4xl mx-auto w-full">
        <h1 className="text-lg font-semibold mb-6" style={{ color: 'var(--color-text)' }}>
          Work
        </h1>
        {props.children}
        <Section title="Waiting approvals">
          {items.length === 0 ? (
            <p className="text-sm" style={muted}>Nothing is waiting for you.</p>
          ) : (
            <div className="flex flex-col gap-2">
              {items.map((a) => (
                <ApprovalCard key={a.id} item={a} until={waiting.has(a.id) ? hhmm(waiting.get(a.id) as string) : undefined} onDecided={props.onDecided} />
              ))}
            </div>
          )}
        </Section>
        <Section title="Projects">
          {projectProgress(tasks).map((p) => (
            <div key={p.project} className="text-sm flex justify-between" style={{ color: 'var(--color-text-secondary)' }}>
              <span>{p.project}</span>
              <span>{p.done} / {p.total}</span>
            </div>
          ))}
        </Section>
        <Section title="Tasks">
          {state.agent_id === null ? (
            <p className="text-sm" style={muted}>
              Turn on the agent manager to keep tasks here (see Agents).
            </p>
          ) : (
            <AddForm onAdd={props.onAdd} />
          )}
          <div className="grid grid-cols-4 gap-2">
            {COLUMNS.map((c) => (
              <div key={c} className="flex flex-col gap-2">
                <div className="text-xs font-medium" style={muted}>{TITLES[c]}</div>
                {cols[c].map((t) => (
                  <div key={t.id} className="rounded-lg p-2 text-sm flex flex-col gap-1" style={card}>
                    <div style={{ color: 'var(--color-text)' }}>{t.description}</div>
                    {t.progress.due && <div className="text-xs" style={muted}>Due {t.progress.due}</div>}
                    <div className="flex flex-wrap gap-1">
                      {MOVES.filter((m) => m.to !== c).map((m) => (
                        <button
                          key={m.to}
                          aria-label={`${m.label}: ${t.description}`}
                          onClick={() => props.onStatus(t.id, m.to)}
                          className="px-2 py-0.5 rounded text-xs cursor-pointer"
                          style={btn}
                        >
                          {m.label}
                        </button>
                      ))}
                    </div>
                    {props.taskActions?.(t)}
                  </div>
                ))}
              </div>
            ))}
          </div>
        </Section>
        <Section title="Activity">
          {state.activity.length === 0 ? (
            <p className="text-sm" style={muted}>No activity yet.</p>
          ) : (
            <ul className="text-sm flex flex-col gap-1" style={{ color: 'var(--color-text-secondary)' }}>
              {state.activity.map((a) => (
                <li key={a.id}>
                  <span style={muted}>{a.at}</span> {a.who}: {a.text}
                </li>
              ))}
            </ul>
          )}
        </Section>
        <Section title="Sources">
          {props.sourcesError ? (
            <p className="text-sm" style={muted}>{props.sourcesError}</p>
          ) : !sources || sources.length === 0 ? (
            <p className="text-sm" style={muted}>No source health to show</p>
          ) : (
            <ul className="text-sm flex flex-col gap-1" style={{ color: 'var(--color-text-secondary)' }}>
              {sources.map((s) => (
                <li key={s.name}>
                  {s.name}: {s.state}
                  {s.detail ? ` (${s.detail})` : ''}
                </li>
              ))}
            </ul>
          )}
        </Section>
      </div>
    </div>
  );
}

export const askAction = (ask: (t: WorkTask) => void) => (t: WorkTask) => (
  <button
    aria-label={`Ask: ${t.description}`}
    onClick={() => ask(t)}
    className="px-2 py-0.5 rounded text-xs cursor-pointer self-start"
    style={btn}
  >
    Ask
  </button>
);

const NAV = { path: '/work', icon: Briefcase, label: 'Work' } as const;
const POLL_MS = 5000;

export function workNotice(enabled: boolean | 'unreadable' | null): string | null {
  if (enabled === 'unreadable') return 'Work mode setting is unreadable (run `uv run jarvis work doctor`)';
  return enabled === false ? 'Work mode is off.' : null;
}

export async function workNavItem() {
  return (await workEnabled()) === true ? NAV : null;
}

const localToday = () => {
  const d = new Date();
  return `${d.getFullYear()}-${String(d.getMonth() + 1).padStart(2, '0')}-${String(d.getDate()).padStart(2, '0')}`;
};
const errText = (e: unknown) => (e instanceof Error ? e.message : 'Something went wrong');

export function WorkPage() {
  const [enabled, setEnabled] = useState<boolean | 'unreadable' | null>(null);
  const [state, setState] = useState<WorkState | null>(null);
  const [tasks, setTasks] = useState<WorkTask[]>([]);
  const [approvals, setApprovals] = useState<WorkApproval[]>([]);
  const [sources, setSources] = useState<SourceHealth[] | null>(null);
  const [sourcesError, setSourcesError] = useState<string>();

  const [briefMsg, setBriefMsg] = useState<string>();
  const [timeKey, setTimeKey] = useState(0);
  const [pending, setPending] = useState(false);
  const ask = useAskAssistant();
  const [visible, setVisible] = useState(tabVisible);
  const busy = useRef(false);

  useEffect(() => {
    const on = () => setVisible(tabVisible());
    document.addEventListener('visibilitychange', on);
    return () => document.removeEventListener('visibilitychange', on);
  }, []);

  const refresh = useCallback(async () => {
    if (busy.current) return;
    busy.current = true;
    try {
      const s = await fetchWorkState();
      if (!s) return setEnabled(false);
      setEnabled(true);
      setState(s);
      const [t, a, h] = await Promise.all([
        s.agent_id ? fetchWorkTasks(s.agent_id) : Promise.resolve([]),
        fetchPendingApprovals(),
        fetchSourceHealth().then(
          (r) => ({ r, err: undefined as string | undefined }),
          (e) => ({ r: null, err: e instanceof WorkSettingError ? e.message : 'Source health unavailable' }),
        ),
      ]);
      setTasks(t);
      setApprovals(a);
      setSources(h.r);
      setSourcesError(h.err);
    } catch (e) {
      if (e instanceof WorkSettingError) setEnabled('unreadable');
      // Otherwise transient: keep what is shown; the next poll retries.
    } finally {
      busy.current = false;
    }
  }, []);

  useEffect(() => {
    workEnabled().then(setEnabled);
  }, []);
  useEffect(() => {
    const ms = pollEveryMs({ enabled: enabled === true, active: visible, ms: POLL_MS });
    if (ms === null) return;
    refresh();
    const t = setInterval(refresh, ms);
    return () => clearInterval(t);
  }, [enabled, visible, refresh]);

  const notice = workNotice(enabled);
  if (notice) return <p className="p-6 text-sm">{notice}</p>;
  if (!state) return <p className="p-6 text-sm">Loading...</p>;
  const agent = state.agent_id;
  return (
    <WorkView
      state={state}
      tasks={tasks}
      approvals={approvals}
      sources={sources}
      sourcesError={sourcesError}
      onAdd={async (d, p, due) => {
        if (agent) await addTask(agent, d, p, due).catch((e) => toast.error(errText(e)));
        refresh();
      }}
      onStatus={async (id, s) => {
        if (agent) await setTaskStatus(agent, id, s).catch((e) => toast.error(errText(e)));
        refresh();
      }}
      onDecided={refresh}
      taskActions={askAction(ask)}
    >
      <BriefPanel
        brief={pending ? { ...state.brief, running: true } : state.brief}
        followups={dueFollowups(tasks, localToday())}
        message={briefMsg}
        resetKey={timeKey}
        onAsk={ask}
        onRun={async () => {
          setPending(true);
          setBriefMsg(undefined);
          try {
            const r = await runBrief();
            if ('busy' in r) setBriefMsg('A brief is already running');
          } catch (e) {
            setBriefMsg(errText(e));
          } finally {
            setPending(false);
            refresh();
          }
        }}
        onSetTime={async (v) => {
          setBriefMsg(undefined);
          await setBriefTime(v).catch((e) => setBriefMsg(errText(e)));
          await refresh();
          setTimeKey((k) => k + 1);
        }}
      />
    </WorkView>
  );
}

// Sidebar entry: null (hidden) unless work mode is confirmed on.
export function useWorkNav() {
  const [nav, setNav] = useState<typeof NAV | null>(null);
  useEffect(() => {
    workNavItem().then(setNav);
  }, []);
  return nav;
}
