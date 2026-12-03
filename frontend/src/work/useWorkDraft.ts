import { useEffect } from 'react';
import { useLocation, useNavigate } from 'react-router';

// Chat hook: fills the input from a draft the Work page passed in navigation
// state. Does nothing without a string `workDraft`.
export function useWorkDraft(setInput: (s: string) => void): void {
  const location = useLocation();
  const navigate = useNavigate();
  const draft = (location.state as { workDraft?: unknown } | null)?.workDraft;
  useEffect(() => {
    if (typeof draft !== 'string') return;
    setInput(draft);
    navigate(location.pathname, { replace: true, state: null });
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [draft]);
}
