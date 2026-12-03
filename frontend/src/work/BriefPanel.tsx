import type { WorkState, WorkTask } from './api';
import type { dueFollowups } from './logic';

const muted = { color: 'var(--color-text-tertiary)' };
const btn = {
  background: 'var(--color-bg-secondary)',
  color: 'var(--color-text-secondary)',
  border: '1px solid var(--color-border)',
};

export function BriefPanel(props: {
  brief: WorkState['brief'];
  followups: ReturnType<typeof dueFollowups>;
  onRun: () => void;
  onSetTime: (v: string | null) => void;
  onAsk: (t: WorkTask) => void;
  message?: string;
}) {
  const { brief, followups } = props;
  const last = brief.last;
  return (
    <section className="mb-6">
      <h2 className="text-sm font-semibold mb-2" style={{ color: 'var(--color-text)' }}>
        Brief
      </h2>
      <div className="flex flex-wrap items-center gap-2 mb-2 text-sm" style={muted}>
        <button
          disabled={brief.running}
          onClick={props.onRun}
          className="px-3 py-1 rounded-lg text-xs font-medium cursor-pointer"
          style={btn}
        >
          {brief.running ? 'Run brief (running...)' : 'Run brief'}
        </button>
        <label>
          Daily at{' '}
          <input
            type="time"
            aria-label="Daily brief time"
            defaultValue={brief.daily_at ?? ''}
            onChange={(e) => e.target.value && props.onSetTime(e.target.value)}
            className="px-2 py-1 text-sm rounded-lg"
            style={btn}
          />
        </label>
        <button onClick={() => props.onSetTime(null)} className="px-2 py-1 rounded-lg text-xs cursor-pointer" style={btn}>
          Off
        </button>
      </div>
      {props.message && <p className="text-sm mb-2" style={muted}>{props.message}</p>}
      {brief.error && <p className="text-sm mb-2" style={muted}>{brief.error}</p>}
      {last ? (
        <div className="text-sm flex flex-col gap-1" style={{ color: 'var(--color-text-secondary)' }}>
          <pre className="whitespace-pre-wrap" style={{ color: 'var(--color-text)' }}>
            {last.error || last.text}
          </pre>
          <div>Sources answered: {last.answered.join(', ') || 'none'}</div>
          {last.failed.map((f) => (
            <div key={f}>{f}</div>
          ))}
          {last.off.length > 0 && <div>Off: {last.off.join(', ')}</div>}
        </div>
      ) : (
        <p className="text-sm" style={muted}>No brief yet.</p>
      )}
      <h3 className="text-xs font-medium mt-3 mb-1" style={muted}>Follow-ups due</h3>
      {followups.length === 0 ? (
        <p className="text-sm" style={muted}>Nothing due.</p>
      ) : (
        <ul className="text-sm flex flex-col gap-1" style={{ color: 'var(--color-text-secondary)' }}>
          {followups.map((f) => (
            <li key={f.task.id} className="flex items-center gap-2">
              <span>
                {f.task.description} (due {f.due}){f.overdue ? ' overdue' : ''}
              </span>
              <button
                aria-label={`Ask: ${f.task.description}`}
                onClick={() => props.onAsk(f.task)}
                className="px-2 py-0.5 rounded text-xs cursor-pointer"
                style={btn}
              >
                Ask
              </button>
            </li>
          ))}
        </ul>
      )}
    </section>
  );
}
