import { useCallback, useEffect, useState, type ReactNode } from 'react';
import { Briefcase } from 'lucide-react';
import { fetchPendingApprovals } from '../lib/api';
import {
  addTask,
  fetchSourceHealth,
  fetchWorkState,
  fetchWorkTasks,
  setTaskStatus,
  WorkSettingError,
  workEnabled,
  type SourceHealth,
  type WorkApproval,
  type WorkState,
  type WorkTask,
} from './api';
import { ApprovalCard } from './ApprovalCard';
import { byStatus, COLUMNS, pollEveryMs, projectProgress, workItems } from './logic';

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
      <input name="description" placeholder="Description" className="px-2 py-1 text-sm rounded-lg flex-1" style={card} />
      <input name="project" placeholder="Project" className="px-2 py-1 text-sm rounded-lg" style={card} />
      <input name="due" type="date" className="px-2 py-1 text-sm rounded-lg" style={card} />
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
                <ApprovalCard key={a.id} item={a} until={waiting.get(a.id)} onDecided={props.onDecided} />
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
            <p className="text-sm" style={muted}>Source health comes with sources setup</p>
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

const POLL_MS = 5000;

export function WorkPage() {
  const [enabled, setEnabled] = useState<boolean | 'unreadable' | null>(null);
  const [state, setState] = useState<WorkState | null>(null);
  const [tasks, setTasks] = useState<WorkTask[]>([]);
  const [approvals, setApprovals] = useState<WorkApproval[]>([]);
  const [sources, setSources] = useState<SourceHealth[] | null>(null);
  const [sourcesError, setSourcesError] = useState<string>();

  const refresh = useCallback(async () => {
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
    } catch {
      // Transient failure: keep what is shown; the next poll retries.
    }
  }, []);

  useEffect(() => {
    workEnabled().then(setEnabled);
  }, []);
  useEffect(() => {
    const ms = pollEveryMs({ enabled: enabled === true, active: true, ms: POLL_MS });
    if (ms === null) return;
    refresh();
    const t = setInterval(refresh, ms);
    return () => clearInterval(t);
  }, [enabled, refresh]);

  if (enabled === 'unreadable')
    return <p className="p-6 text-sm">Work mode setting is unreadable (run `uv run jarvis work doctor`)</p>;
  if (enabled === false) return <p className="p-6 text-sm">Work mode is off.</p>;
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
        if (agent) await addTask(agent, d, p, due).catch(() => {});
        refresh();
      }}
      onStatus={async (id, s) => {
        if (agent) await setTaskStatus(agent, id, s).catch(() => {});
        refresh();
      }}
      onDecided={refresh}
    />
  );
}

// Sidebar entry: null (hidden) unless work mode is confirmed on.
export function useWorkNav() {
  const [on, setOn] = useState(false);
  useEffect(() => {
    workEnabled().then((v) => setOn(v === true));
  }, []);
  return on ? ({ path: '/work', icon: Briefcase, label: 'Work' } as const) : null;
}
