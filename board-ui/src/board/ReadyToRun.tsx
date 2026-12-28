// Approved packets waiting to start and approved deliveries waiting for
// release. Each runs once: the button sends one request and the list is read
// again; a second click on the same card is refused by the engine.

import { useCallback, useEffect, useState } from 'react';
import { ApiError, listReadyToRun, releaseDelivery, startPacket, type ReadyToRun } from '../api/client';

export function ReadyToRunList({
  rows,
  busy,
  error,
  onRun,
}: {
  rows: ReadyToRun[];
  busy?: string | null;
  error?: string | null;
  onRun: (row: ReadyToRun) => void;
}) {
  if (rows.length === 0 && !error) return null;
  return (
    <section className="ny-group" data-testid="ready-to-run">
      <header className="studio__head">
        Approved, waiting for you to start <b>{rows.length}</b>
      </header>
      <p className="rail__hint">Each one runs once. Starting a packet begins its work and spends its budget.</p>
      {error ? <div className="approve__error">{error}</div> : null}
      {rows.map((r) => (
        <div className="approve" key={r.id}>
          <div>
            <b>{r.summary}</b>
            {r.resolved_by_label ? <> — approved by {r.resolved_by_label}</> : null}
          </div>
          <div className="approve__buttons">
            <button type="button" className="btn btn--primary" disabled={busy === r.id} onClick={() => onRun(r)}>
              {r.run === 'start' ? 'Start packet' : 'Release delivery'}
            </button>
          </div>
        </div>
      ))}
    </section>
  );
}

export function ReadyToRunPanel() {
  const [rows, setRows] = useState<ReadyToRun[]>([]);
  const [busy, setBusy] = useState<string | null>(null);
  const [error, setError] = useState<string | null>(null);
  const load = useCallback((signal?: AbortSignal) => {
    listReadyToRun(signal)
      .then(setRows)
      .catch(() => {
        /* a read failure only hides the list */
      });
  }, []);
  useEffect(() => {
    const ctl = new AbortController();
    load(ctl.signal);
    return () => ctl.abort();
  }, [load]);
  const run = (r: ReadyToRun) => {
    setBusy(r.id);
    setError(null);
    (r.run === 'start' ? startPacket(r.id) : releaseDelivery(r.id))
      .catch((err: unknown) => {
        setError(
          err instanceof ApiError && err.status === 403
            ? 'Refused: starting and releasing need the dashboard login.'
            : 'The request failed. Do not start it again; check the card and the project first.',
        );
      })
      .finally(() => {
        setBusy(null);
        load();
      });
  };
  return <ReadyToRunList rows={rows} busy={busy} error={error} onRun={run} />;
}
