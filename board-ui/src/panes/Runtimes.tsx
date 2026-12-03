// Runtimes pane — the full engine-control surface. Mirrors the compact header
// strip but explains the persisted state in plain words. Suspend/resume/
// heartbeat over the verified /runtime + /heartbeat routes. No native dialogs.

import { useEffect, useState } from 'react';
import { Link } from 'react-router-dom';
import { describeRuntime, formatSince } from '../runtime/describe';
import { useRuntime } from '../runtime/useRuntime';

export function Runtimes() {
  const rt = useRuntime();
  const [reason, setReason] = useState('');
  const [confirmed, setConfirmed] = useState(false);
  const [resumedHere, setResumedHere] = useState(false);
  const summary = describeRuntime(rt.runtime);
  const suspended = rt.runtime?.state === 'suspended';
  const since = formatSince(rt.runtime?.since);

  // A new suspension must be confirmed again; never carry a stale tick over.
  useEffect(() => {
    if (suspended) {
      setConfirmed(false);
      setResumedHere(false);
    }
  }, [suspended, rt.runtime?.since]);

  const resume = async () => {
    await rt.resume();
    setResumedHere(true);
  };

  return (
    <section className="pane">
      <header className="pane__header">
        <h1 className="pane__title">Runtimes</h1>
        <p className="pane__subtitle">
          Pause or resume all company work. Pausing stops new work from
          starting; resuming lets the team continue.
        </p>
      </header>

      {rt.state === 'loading' ? (
        <div className="pane__empty">Loading…</div>
      ) : rt.state === 'error' && !rt.runtime ? (
        <div className="pane__empty pane__empty--error" role="alert">{rt.error}</div>
      ) : (
        <div className="runtimepane">
          <div className={`runtimepane__state runtimepane__state--${summary.kind}`}>
            <span
              className={`runtimebar__dot runtimebar__dot--${suspended ? 'suspended' : summary.kind === 'running' ? 'running' : 'unknown'}`}
              aria-hidden
            />
            <div className="runtimepane__summary" role="status">
              <h2 className="runtimepane__statelabel">{summary.title}</h2>
              <p className="runtimepane__detail">{summary.detail}</p>
              {summary.reason && (
                <p className="runtimepane__reason">Reason: {summary.reason}</p>
              )}
              {since && <p className="runtimepane__since">Since {since}</p>}
            </div>
          </div>

          {rt.error && (
            <p className="runtimepane__error" role="alert">
              {rt.error}. Nothing changed. Try again.
            </p>
          )}

          {suspended && summary.needsConfirm && (
            <label className="runtimepane__confirm">
              <input
                type="checkbox"
                checked={confirmed}
                onChange={(e) => setConfirmed(e.target.checked)}
              />
              <span>No other copy of this company is running.</span>
            </label>
          )}

          <div className="runtimepane__controls">
            {suspended ? (
              <button
                type="button"
                className="btn btn--primary"
                disabled={rt.busy || (summary.needsConfirm && !confirmed)}
                onClick={() => void resume()}
              >
                Resume engine
              </button>
            ) : (
              <span className="runtimepane__suspend">
                <label className="runtimepane__field">
                  <span>Reason (optional)</span>
                  <input
                    className="runtimebar__reasoninput"
                    placeholder="For example: waiting for tax review"
                    value={reason}
                    onChange={(e) => setReason(e.target.value)}
                  />
                </label>
                <button
                  type="button"
                  className="btn btn--danger"
                  disabled={rt.busy}
                  onClick={() => void rt.suspend(reason).then(() => setReason(''))}
                >
                  Suspend engine
                </button>
              </span>
            )}
            <button
              type="button"
              className="btn btn--ghost"
              disabled={rt.busy}
              onClick={() => void rt.heartbeat()}
            >
              Run heartbeat
            </button>
          </div>

          {resumedHere && !suspended && !rt.error && (
            <p className="runtimepane__note" role="status">
              Work resumed. Messages sent while paused did not run.{' '}
              <Link to="/talk">Back to CEO chat</Link>
            </p>
          )}
          {rt.note && <p className="runtimepane__note">{rt.note}</p>}
        </div>
      )}
    </section>
  );
}
