// Tool policies loosened for the founder by a named role (command line
// `--as` form): what is loosened, who claimed to act for the founder, and a
// one-click undo. The claim is a record, not a signature.

import { useCallback, useEffect, useState } from 'react';
import { listLoosenedPolicies, undoPolicyLoosening, type LoosenedPolicy } from '../api/client';

function state(v: LoosenedPolicy['before']): string {
  if (!v) return 'no policy';
  if (!v.allowed) return 'denied';
  return v.requires_approval ? 'allowed with approval' : 'allowed without approval';
}

export function LoosenedPolicyList({
  rows,
  busy,
  onUndo,
}: {
  rows: LoosenedPolicy[];
  busy?: string | null;
  onUndo: (row: LoosenedPolicy) => void;
}) {
  if (rows.length === 0) return null;
  return (
    <section className="ny-group" data-testid="loosened-policies">
      <header className="studio__head">
        Tool policies loosened for you <b>{rows.length}</b>
      </header>
      <p className="rail__hint">Someone named a role acting for you. Unsigned: undo anything you did not ask for.</p>
      {rows.map((r) => {
        const key = `${r.agent_role}/${r.tool_name}`;
        return (
          <div className="approve" key={key}>
            <div>
              <b>{r.agent_role}</b> / <b>{r.tool_name}</b>: {state(r.before)} → {state(r.after)}, by{' '}
              {r.by ?? 'unknown'} for you (verbal, unsigned){r.at ? `, ${r.at.slice(0, 16)}` : ''}.
            </div>
            {r.owner_words ? <div className="rail__hint">Your words, as given: “{r.owner_words}”</div> : null}
            <div className="approve__buttons">
              <button type="button" className="btn" disabled={busy === key} onClick={() => onUndo(r)}>
                Undo
              </button>
            </div>
          </div>
        );
      })}
    </section>
  );
}

export function LoosenedPolicies() {
  const [rows, setRows] = useState<LoosenedPolicy[]>([]);
  const [busy, setBusy] = useState<string | null>(null);
  const load = useCallback((signal?: AbortSignal) => {
    listLoosenedPolicies(signal)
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
  const undo = (r: LoosenedPolicy) => {
    const key = `${r.agent_role}/${r.tool_name}`;
    setBusy(key);
    undoPolicyLoosening(r.agent_role, r.tool_name)
      .catch(() => undefined)
      .finally(() => {
        setBusy(null);
        load();
      });
  };
  return <LoosenedPolicyList rows={rows} busy={busy} onUndo={undo} />;
}
