// /needs-you — the founder's inbox, grouped by the three jobs: money,
// connect accounts, decisions. Same cards as the Studio right rail.
// `?approval=<id>` deep-links one approval: the card opens, scrolls into view
// and is highlighted; an approval that is no longer pending shows its final
// status (and its replacement after "request revision") instead of nothing.

import { useEffect, useState } from 'react';
import { Link, useSearchParams } from 'react-router-dom';
import { ApiError, getApproval } from '../api/client';
import type { ApprovalDetail } from '../api/types';
import type { UseChannel } from '../channel/useChannel';
import { approvalHref, looksLikeIdPrefix, normalizeIdQuery, replacementOf, shortId } from '../studio/approvalFind';
import { NeedsYouCard } from '../studio/NeedsYouCard';
import { countByKind, KIND_ORDER, type NeedsKind } from '../studio/needsYou';
import { useNeedsYou } from '../studio/useNeedsYou';
import { PaneShell } from './PaneShell';
import { LoosenedPolicies } from '../board/LoosenedPolicies';
import { ReadyToRunPanel } from '../board/ReadyToRun';

const HEADINGS: Record<NeedsKind, { title: string; hint: string }> = {
  money: { title: 'Money', hint: 'Spend the team cannot authorise alone.' },
  account: { title: 'Connect accounts', hint: 'Work is blocked until an integration is connected.' },
  decision: { title: 'Decisions', hint: 'Gates, escalations and choices only you can make.' },
};

type Lookup =
  | { state: 'loading' }
  | { state: 'found'; approval: ApprovalDetail }
  | { state: 'missing' }
  | { state: 'error'; message: string };

const STATUS_TEXT: Record<string, string> = {
  approved: 'was approved',
  rejected: 'was rejected',
  revision_requested: 'was sent back for revision',
  cancelled: 'was cancelled',
  pending: 'is pending',
  snoozed: 'is snoozed',
};

/** Shown when the deep-linked approval is not one of the open cards. */
function ApprovalLookup({ id }: { id: string }) {
  const [lookup, setLookup] = useState<Lookup>({ state: 'loading' });
  useEffect(() => {
    const ctl = new AbortController();
    setLookup({ state: 'loading' });
    getApproval(id, ctl.signal)
      .then((approval) => setLookup({ state: 'found', approval }))
      .catch((err: unknown) => {
        if (ctl.signal.aborted) return;
        if (err instanceof ApiError && err.status === 404) setLookup({ state: 'missing' });
        else setLookup({ state: 'error', message: err instanceof Error ? err.message : 'lookup failed' });
      });
    return () => ctl.abort();
  }, [id]);

  let body;
  if (lookup.state === 'loading') body = <>Looking up approval <b>{shortId(id)}</b>…</>;
  else if (lookup.state === 'missing') body = <>No approval has the ID <b>{id}</b>.</>;
  else if (lookup.state === 'error') body = <>Could not look up approval <b>{shortId(id)}</b>: {lookup.message}</>;
  else {
    const a = lookup.approval;
    const next = replacementOf(a.id, a.thread ?? []);
    const when = a.resolved_at ? ` on ${a.resolved_at.slice(0, 16).replace('T', ' ')}` : '';
    const who = a.resolved_by_label ?? a.resolved_by;
    const by = who ? ` by ${who}` : '';
    body = (
      <>
        Approval <b>{shortId(a.id)}</b> — “{a.summary}” — {STATUS_TEXT[a.status] ?? a.status}{by}{when}.
        {a.resolution_reason ? <> Reason: {a.resolution_reason}.</> : null}
        {a.execution_state ? <> Execution: {a.execution_state}.</> : null}
        {a.release_state ? <> Release: {a.release_state}.</> : null}
        {next ? <> It was replaced by <Link to={approvalHref(next.id)}>{shortId(next.id)}</Link>.</> : null}
      </>
    );
  }
  return (
    <div className="ny-lookup" role="status" data-testid="approval-lookup">
      {body}
    </div>
  );
}

export function NeedsYou({ channel }: { channel: UseChannel }) {
  const ny = useNeedsYou();
  const [params] = useSearchParams();
  const wanted = normalizeIdQuery(params.get('approval') ?? '') || null;
  // Full ID or a short one copied from a card (`#a1c6513b`).
  const isWanted = (id: string | undefined) => !!wanted && !!id && looksLikeIdPrefix(wanted) && id.startsWith(wanted);
  const counts = countByKind(ny.items);
  const hit = ny.items.some((i) => isWanted(i.approval?.id));
  const showLookup = !!wanted && ny.state === 'ready' && !hit;
  return (
    <PaneShell
      title="Needs You"
      subtitle="Money, accounts, decisions. Everything else the team does itself."
      state={ny.state}
      error={ny.error}
      empty={ny.items.length === 0 && !showLookup}
      emptyText="Nothing needs you. The team is working."
    >
      {showLookup && <ApprovalLookup id={wanted} />}
      <ReadyToRunPanel />
      <LoosenedPolicies />
      <div className="ny-groups">
        {KIND_ORDER.filter((k) => counts[k] > 0).map((k) => (
          <section className="ny-group" key={k}>
            <header className="studio__head">
              {HEADINGS[k].title} <b>{counts[k]}</b>
            </header>
            <p className="rail__hint">{HEADINGS[k].hint}</p>
            {ny.items
              .filter((i) => i.kind === k)
              .map((i) => (
                <NeedsYouCard
                  key={i.id}
                  item={i}
                  channel={channel}
                  onResolved={ny.resolved}
                  focused={isWanted(i.approval?.id)}
                />
              ))}
          </section>
        ))}
      </div>
    </PaneShell>
  );
}
