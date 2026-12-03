import { useNavigate } from 'react-router';
import type { WorkTask } from './api';

export const askDraft = (t: WorkTask): string => {
  const due = typeof t.progress.due === 'string' ? t.progress.due.slice(0, 10) : '';
  return due
    ? `Check this follow-up: ${t.description} (task ${t.id}, due ${due})`
    : `Check this task: ${t.description} (task ${t.id})`;
};

// Opens chat with the draft filled in; the user still presses Send.
export function useAskAssistant(): (task: WorkTask) => void {
  const navigate = useNavigate();
  return (task) => navigate('/', { state: { workDraft: askDraft(task) } });
}
