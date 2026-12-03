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
}

export const handoffGuidance = 'On the destination device, run kompany import <bundle> with the exported company file. Open CEO chat there and send your message again. If the move was cancelled, keep other copies stopped and import into a fresh workspace on this device instead.';

export function describeRuntime(rt: RuntimeState | null): RuntimeSummary {
  const reason = (rt?.reason ?? '').trim();
  if (rt?.state === 'running') {
    return {
      kind: 'running',
      title: 'Work is running',
      detail: 'The team can start new work and the CEO answers your messages.',
      reason: null,
    };
  }
  if (rt?.state !== 'suspended') {
    return {
      kind: 'unknown',
      title: 'Status unknown',
      detail: 'The engine did not report a state. Reload to check again.',
      reason: null,
    };
  }
  if (rt.handoff || reason.startsWith('exported (handoff) to ')) {
    return {
      kind: 'handoff',
      title: 'Paused for handoff',
      detail: handoffGuidance,
      reason: null,
    };
  }
  return {
    kind: 'paused',
    title: 'Work is paused',
    detail:
      'No new work starts and messages to the CEO do not run until you resume.',
    reason: reason && reason !== 'manual' ? reason : null,
  };
}

/** "3 Dec 2026, 14:05" in the viewer's locale; the raw value when unparseable. */
export function formatSince(since: string | null | undefined, locale?: string): string | null {
  if (!since) return null;
  const date = new Date(since);
  if (Number.isNaN(date.getTime())) return since;
  return date.toLocaleString(locale, { dateStyle: 'medium', timeStyle: 'short' });
}
