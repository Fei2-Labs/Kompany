// One NEEDS YOU card. Money/decision approvals expand into the existing
// ApprovalActions footer (same endpoints + payloads as the board). Account
// cards are one click to Settings → Integrations. Blocked-task escalations
// hand the question to the CEO through the shared channel.

import { useEffect, useRef, useState } from 'react';
import { useNavigate } from 'react-router-dom';
import { retryTask } from '../api/client';
import { ApprovalActions } from '../board/ApprovalActions';
import type { UseChannel } from '../channel/useChannel';
import { shortId } from './approvalFind';
import { ApprovalSummary } from './PayloadSummary';
import { KIND_LABEL, type NeedsItem } from './needsYou';

interface NeedsYouCardProps {
  item: NeedsItem;
  channel?: UseChannel;
  onResolved: (id: string) => void;
  /** Compact rail rendering (Studio right column) vs full pane. */
  compact?: boolean;
  /** Deep-linked card (`?approval=<id>`): open, scrolled into view, highlighted. */
  focused?: boolean;
}

/** `#a1c6513b` chip; click copies the full approval ID. */
export function ApprovalIdChip({ id }: { id: string }) {
  const [copied, setCopied] = useState(false);
  const copy = async (e: React.MouseEvent) => {
    e.stopPropagation();
    try {
      await navigator.clipboard.writeText(id);
      setCopied(true);
      window.setTimeout(() => setCopied(false), 1500);
    } catch {
      // Clipboard blocked (insecure origin): the full ID stays in the title.
    }
  };
  return (
    <button
      type="button"
      className="ny-card__id"
      title={`Approval ${id} — click to copy`}
      aria-label={`Copy approval ID ${id}`}
      onClick={(e) => void copy(e)}
    >
      {copied ? 'copied' : shortId(id)}
    </button>
  );
}

export function NeedsYouCard({ item, channel, onResolved, compact, focused }: NeedsYouCardProps) {
  const [open, setOpen] = useState(!compact || !!focused);
  const ref = useRef<HTMLElement | null>(null);
  useEffect(() => {
    if (!focused) return;
    setOpen(true);
    ref.current?.scrollIntoView?.({ block: 'center', behavior: 'smooth' });
  }, [focused]);
  const navigate = useNavigate();
  const [hidden, setHidden] = useState(false);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  if (hidden) return null;

  const retry = async () => {
    if (!item.taskId) return;
    setBusy(true);
    setError(null);
    try {
      await retryTask(item.taskId, 'retried from Needs You');
      setHidden(true);
      onResolved(item.id);
    } catch (err) {
      setError(err instanceof Error ? err.message : 'retry failed');
    } finally {
      setBusy(false);
    }
  };

  const meta = [item.agent, item.projectName, item.severity !== 'medium' ? item.severity : null]
    .filter(Boolean)
    .join(' · ');

  return (
    <article
      ref={ref}
      className={`ny-card ny-card--${item.kind}${focused ? ' ny-card--focused' : ''}`}
      data-testid="needs-you-card"
      data-approval-id={item.approval?.id}
    >
      <header className="ny-card__head" onClick={() => compact && setOpen((o) => !o)}>
        <span className={`rail__tag rail__tag--${item.kind}`}>{item.stuck ? 'team stuck' : KIND_LABEL[item.kind]}</span>
        <span className="ny-card__title">{item.title}</span>
      </header>
      {(meta || item.approval) && (
        <div className="ny-card__meta">
          {item.approval && <ApprovalIdChip id={item.approval.id} />}
          {meta && <span className="ny-card__meta-text">{meta}</span>}
        </div>
      )}
      {open && item.reason && !item.summary && <div className="ny-card__reason">{item.reason}</div>}
      {open && item.summary && (
        <div className="ny-card__reason">
          {item.summary}
          <details className="ny-card__detail">
            <summary>Engine detail</summary>
            <code>{item.reason}</code>
          </details>
        </div>
      )}
      {error && <div className="approve__error">{error}</div>}
      {open && item.approval && (
        <>
          {!compact && <ApprovalSummary approval={item.approval} />}
          <ApprovalActions
            approval={item.approval}
            onResolved={() => {
              setHidden(true);
              onResolved(item.id);
            }}
            onCommented={() => onResolved(item.id)}
          />
        </>
      )}
      {open && item.integration && (
        <div className="ny-card__actions">
          <button
            type="button"
            className="btn btn--primary btn--sm"
            onClick={() => navigate(`/settings#integration-${item.integration!.integration_id}`)}
          >
            Connect {item.integration.display_name}
          </button>
        </div>
      )}
      {open && item.escalation && (
        <div className="ny-card__actions">
          {item.taskId && (
            <button type="button" className="btn btn--sm" disabled={busy} onClick={() => void retry()}>
              {busy ? 'Retrying…' : 'Retry'}
            </button>
          )}
          <button
            type="button"
            className="btn btn--primary btn--sm"
            disabled={!channel || channel.busy}
            onClick={() => {
              if (!channel) return;
              void channel.send(item.escalation!);
              navigate('/talk');
            }}
          >
            Ask the CEO
          </button>
        </div>
      )}
    </article>
  );
}
