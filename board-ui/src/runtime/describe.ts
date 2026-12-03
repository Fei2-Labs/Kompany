// Plain-language reading of the persisted runtime state for the founder.
// The engine stores a free-text reason; a handoff export stores
// "exported (handoff) to <archive path>". The path is an operator detail and
// a second running copy is the real risk, so that case gets its own guidance.

import type { RuntimeState } from '../api/types';

export type RuntimeKind = 'running' | 'handoff' | 'paused' | 'unknown';

export interface RuntimeSummary {
  kind: RuntimeKind;
  title: string;
  detail: string;
  /** Founder-entered reason worth showing as-is, or null. */
  reason: string | null;
  /** Resuming needs an explicit "no other copy is running" confirmation. */
  needsConfirm: boolean;
}

const HANDOFF_PREFIX = 'exported (handoff) to ';

export function describeRuntime(rt: RuntimeState | null): RuntimeSummary {
  const reason = (rt?.reason ?? '').trim();
  if (rt?.state === 'running') {
    return {
      kind: 'running',
      title: 'Work is running',
      detail: 'The team can start new work and the CEO answers your messages.',
      reason: null,
      needsConfirm: false,
    };
  }
  if (rt?.state !== 'suspended') {
    return {
      kind: 'unknown',
      title: 'Status unknown',
      detail: 'The engine did not report a state. Reload to check again.',
      reason: null,
      needsConfirm: false,
    };
  }
  if (reason.startsWith(HANDOFF_PREFIX)) {
    return {
      kind: 'handoff',
      title: 'Paused for handoff',
      detail:
        'This company was exported to move to another device. Continue there after importing it. Resume here only if the handoff was cancelled — two running copies can both spend money and act twice.',
      reason: null,
      needsConfirm: true,
    };
  }
  return {
    kind: 'paused',
    title: 'Work is paused',
    detail:
      'No new work starts and messages to the CEO do not run until you resume.',
    reason: reason && reason !== 'manual' ? reason : null,
    needsConfirm: false,
  };
}

/** "3 Dec 2026, 14:05" in the viewer's locale; the raw value when unparseable. */
export function formatSince(since: string | null | undefined, locale?: string): string | null {
  if (!since) return null;
  const date = new Date(since);
  if (Number.isNaN(date.getTime())) return since;
  return date.toLocaleString(locale, { dateStyle: 'medium', timeStyle: 'short' });
}
