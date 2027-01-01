import { useCallback } from 'react';
import { Link } from 'react-router-dom';
import { describeRuntime } from '../runtime/describe';
import { getAgents, getRuntime, getStatus, resumeRuntime, suspendRuntime } from '../api/client';
import type { AgentStatus, CompanyStatus, RuntimeState } from '../api/types';
import { useAsync } from '../panes/useAsync';

interface Props {
  selected: string | null;
  onSelect: (role: string | null) => void;
}

const agentsLoader = (signal?: AbortSignal) => getAgents(signal);
const statusLoader = (signal?: AbortSignal) => getStatus(signal);
const runtimeLoader = (signal?: AbortSignal) => getRuntime(signal);

function money(n: number): string {
  const s = `$${Math.abs(n).toFixed(2)}`;
  return n < 0 ? `−${s}` : s;
}

export function TeamRail({ selected, onSelect }: Props) {
  const agents = useAsync<AgentStatus[]>(agentsLoader, ['projects', 'runtime']);
  const status = useAsync<CompanyStatus>(statusLoader, ['spend', 'runtime', 'inbox']);
  const runtime = useAsync<RuntimeState>(runtimeLoader, ['runtime']);
  const rtState = runtime.data?.state ?? 'running';
  const working = (agents.data ?? []).filter((a) => a.status !== 'idle').length;
  // Cash on hand is explicit (#213); ledger balance is bookkeeping only.
  const cashKnown = status.data?.cash_balance != null;
  const cashBasis = status.data?.cash_basis ?? 'unknown';
  const ledgerBalance = status.data?.ledger_balance ?? status.data?.balance ?? 0;

  const toggleRuntime = useCallback(async () => {
    try {
      if (rtState === 'suspended') await resumeRuntime(); else await suspendRuntime('paused from Studio');
    } finally { runtime.reload(); status.reload(); }
  }, [rtState, runtime, status]);

  return (
    <section className="studio__col studio__team" aria-label="Team">
      <header className="studio__head">team <b>{working} working</b></header>
      <div className="studio__scroll">
        <button type="button" className={`team__row ${selected === null ? 'team__row--sel' : ''}`} onClick={() => onSelect(null)}>
          <span className="team__dot team__dot--on" /><span className="team__role">company</span><span className="team__st">all</span>
        </button>
        {(agents.data ?? []).map((a) => {
          const role = a.role.toLowerCase();
          const busy = a.status !== 'idle';
          return (
            <button key={role} type="button" className={`team__row ${selected === role ? 'team__row--sel' : ''}`} onClick={() => onSelect(role)}>
              <span className={`team__dot ${busy ? 'team__dot--on' : ''}`} />
              <span>
                <span className="team__role">{role}</span>
                {a.last_action && busy ? <span className="team__task">{a.last_action}</span> : null}
              </span>
              <span className="team__st">{a.status}</span>
            </button>
          );
        })}
        {agents.state === 'error' && <div className="rail__hint">{agents.error}</div>}
      </div>
      <div className="company">
        {status.data ? (
          <>
            <div className="row" title={`cash on hand (basis: ${cashBasis})`}>
              <span>cash</span>
              <b className={cashKnown && Number(status.data.cash_balance) < 0 ? 'neg' : ''}>
                {cashKnown ? money(Number(status.data.cash_balance)) : 'unknown'}
              </b>
            </div>
            <div className="row" title="ledger bookkeeping balance (not bank cash)">
              <span>ledger</span>
              <b className={ledgerBalance < 0 ? 'neg' : ''}>{money(ledgerBalance)}</b>
            </div>
            <div className="row"><span>runway</span><b>{status.data.virtual_days_remaining} / {status.data.virtual_days_budget} vd</b></div>
            <div className="row"><span>ai cost</span><b>{money(status.data.total_ai_costs)}</b></div>
            <div className="row"><span>engine</span><b>{rtState}</b></div>
            <div className="company__actions">
              {describeRuntime(runtime.data).kind === 'handoff' ? (
                <Link className="btn btn--sm" to="/runtimes">Review handoff</Link>
              ) : (
                <button className="btn btn--sm" type="button" onClick={() => void toggleRuntime()}>
                  {rtState === 'suspended' ? 'Resume' : 'Suspend'}
                </button>
              )}
            </div>
          </>
        ) : <span>{status.state === 'error' ? status.error : 'loading…'}</span>}
      </div>
    </section>
  );
}
