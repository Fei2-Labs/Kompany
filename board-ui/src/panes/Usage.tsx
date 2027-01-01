// Usage pane — read-only cost view. Cumulative AI spend from
// GET /llm/spend/summary, joined with the finance figures on GET /status.
// Live-bumps the AI cost on every `llm.spend` SSE, reconciles on refetch.

import { useCallback, useEffect, useState } from 'react';
import { getSpendSummary, getStatus } from '../api/client';
import { getTimingSummary, type TimingSummary } from '../api/timing';
import type { CompanyStatus, LlmSpendSummary } from '../api/types';
import { events, type LlmSpendData } from '../api/events';
import { useAsync } from './useAsync';
import { PaneShell } from './PaneShell';
import { money, moneyCents } from '../board/format';

const spendLoader = (signal?: AbortSignal) => getSpendSummary(signal);
const statusLoader = (signal?: AbortSignal) => getStatus(signal);
const timingLoader = (signal?: AbortSignal) => getTimingSummary(signal);

export function Usage() {
  const spend = useAsync<LlmSpendSummary>(spendLoader, ['spend']);
  const status = useAsync<CompanyStatus>(statusLoader, ['spend', 'projects']);
  const timing = useAsync<TimingSummary>(timingLoader, ['spend', 'projects']);
  const [delta, setDelta] = useState(0);

  // Live increment between refetches; the 'spend' refetch above zeroes it by
  // re-deriving the authoritative total, so reset whenever a fresh load lands.
  const onSpend = useCallback((ev: { data: Record<string, unknown> }) => {
    const cost = (ev.data as LlmSpendData).cost_usd;
    if (typeof cost === 'number') setDelta((d) => d + cost);
  }, []);
  useEffect(() => events.subscribe('spend', onSpend), [onSpend]);
  useEffect(() => {
    if (spend.state === 'ready') setDelta(0);
  }, [spend.data, spend.state]);

  const ready = spend.state === 'ready' || status.state === 'ready';
  const aiCost = (spend.data?.total_usd ?? 0) + delta;

  return (
    <PaneShell
      title="Usage"
      subtitle="LLM spend & finance — read-only."
      state={ready ? 'ready' : spend.state === 'error' && status.state === 'error' ? 'error' : 'loading'}
      error={spend.error ?? status.error}
    >
      <div className="usage">
        <div className="usage__card">
          <span className="usage__label">AI cost (cumulative)</span>
          <span className="usage__value">{moneyCents(aiCost)}</span>
          <span className="usage__sub">
            {spend.data?.row_count ?? 0} ledger rows
            {delta > 0 ? ` · +${moneyCents(delta)} live` : ''}
          </span>
        </div>
        <div className="usage__card">
          <span className="usage__label">Cash on hand</span>
          <span className="usage__value">
            {status.data && status.data.cash_balance != null
              ? money(status.data.cash_balance)
              : 'unknown'}
          </span>
          <span className="usage__sub">
            basis {status.data?.cash_basis ?? 'unknown'} · ledger{' '}
            {money(status.data?.ledger_balance ?? status.data?.balance ?? 0)}
          </span>
        </div>
        <div className="usage__card">
          <span className="usage__label">Total expenses</span>
          <span className="usage__value">{money(status.data?.total_expenses ?? 0)}</span>
        </div>
        <div className="usage__card">
          <span className="usage__label">Total income</span>
          <span className="usage__value">{money(status.data?.total_income ?? 0)}</span>
        </div>
      </div>
      <div style={{ marginTop: 20 }}>
        <h3 className="usage__label" style={{ marginBottom: 8 }}>
          Measured task time
        </h3>
        {timing.state === 'error' && (
          <span className="usage__sub">Timing is unavailable right now.</span>
        )}
        {timing.state === 'ready' && timing.data && (
          <>
            <div className="usage">
              {timing.data.groups
                .filter((g) => !g.no_data)
                .map((g) => (
                  <div className="usage__card" key={`${g.task_type}:${g.size_class ?? 'any'}`}>
                    <span className="usage__label">
                      {g.task_type}
                      {g.size_class ? ` · ${g.size_class}` : ''}
                    </span>
                    <span className="usage__value">
                      {g.suggested_minutes === null ? '—' : `${g.suggested_minutes.toFixed(1)} min`}
                    </span>
                    <span className="usage__sub">{g.basis_text}</span>
                    <span className="usage__sub">
                      {g.window_text}
                      {g.earliest_date ? ` · earliest ${g.earliest_date}` : ''}
                    </span>
                  </div>
                ))}
              {timing.data.groups.every((g) => g.no_data) && (
                <div className="usage__card">
                  <span className="usage__label">Task timing</span>
                  <span className="usage__value">no measurement yet</span>
                  <span className="usage__sub">measured rows will appear here</span>
                </div>
              )}
            </div>
            <span className="usage__sub" style={{ display: 'block', marginTop: 6 }}>
              window: {timing.data.window}
              {timing.data.unmatched_approvals > 0
                ? ` · ${timing.data.unmatched_approvals} unmatched approval wait(s)`
                : ''}
            </span>
          </>
        )}
        {timing.state === 'loading' && <span className="usage__sub">Loading timing…</span>}
      </div>
    </PaneShell>
  );
}
