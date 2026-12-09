// Finding one approval by the ID the founder saw somewhere else (a
// notification, a log line, the CLI). Pure functions — no fetch, no React —
// so the matching rules are unit-tested in tests/approvalFind.test.ts.

import type { ApprovalRequest } from '../api/types';

/** Shortest ID prefix accepted as an ID search (shorter is too ambiguous). */
export const MIN_ID_PREFIX = 6;
/** Shortest free-text query matched against approval summaries. */
export const MIN_TEXT_QUERY = 3;

/** Display form of an approval ID: `#` + the first 8 characters. */
export function shortId(id: string): string {
  return `#${id.slice(0, 8)}`;
}

/** Hash route that opens the Needs You pane on one approval. */
export function approvalHref(id: string): string {
  return `/needs-you?approval=${encodeURIComponent(id)}`;
}

/** Strip a leading `#` and whitespace from a typed ID. */
export function normalizeIdQuery(query: string): string {
  return query.trim().replace(/^#/, '').toLowerCase();
}

/** True when the query could be an approval ID prefix. */
export function looksLikeIdPrefix(query: string): boolean {
  const q = normalizeIdQuery(query);
  return q.length >= MIN_ID_PREFIX && /^[0-9a-f-]+$/.test(q);
}

/**
 * Approvals the palette should offer for `query`: every ID-prefix match
 * (prefix collisions return all of them), then summary/action matches.
 * Each approval appears once.
 */
export function matchApprovals(query: string, approvals: readonly ApprovalRequest[]): ApprovalRequest[] {
  const q = normalizeIdQuery(query);
  if (!q) return [];
  const byId = looksLikeIdPrefix(q) ? approvals.filter((a) => a.id.toLowerCase().startsWith(q)) : [];
  const text = query.trim().toLowerCase();
  const byText = text.length >= MIN_TEXT_QUERY
    ? approvals.filter((a) => !byId.includes(a)
      && (a.summary.toLowerCase().includes(text) || a.action_type.toLowerCase().includes(text)))
    : [];
  return [...byId, ...byText];
}

/** Newer row that replaced `id` after "request revision", from a thread. */
export function replacementOf(id: string, thread: readonly ApprovalRequest[]): ApprovalRequest | undefined {
  return thread.find((r) => r.predecessor_id === id);
}

/**
 * Approval IDs carried by a `notification.emitted` audit detail
 * (`{"kind":"pending_approvals","payload":{"approval_ids":[...]}}`).
 * Returns null when the detail is not that shape.
 */
export function approvalIdsFromDetail(detail: string | undefined): string[] | null {
  if (!detail || detail[0] !== '{') return null;
  let obj: unknown;
  try {
    obj = JSON.parse(detail);
  } catch {
    // Live SSE details are cut at a size cap ("…[truncated]"): keep every
    // complete quoted ID that made it through.
    const list = /"approval_ids":\s*\[([^\]]*)/.exec(detail)?.[1];
    if (list === undefined) return null;
    return [...list.matchAll(/"([^"]+)"/g)].map((m) => m[1]!);
  }
  const payload = (obj as { payload?: unknown } | null)?.payload;
  const ids = (payload as { approval_ids?: unknown } | null | undefined)?.approval_ids;
  if (!Array.isArray(ids)) return null;
  return ids.filter((x): x is string => typeof x === 'string' && x.length > 0);
}

/** One ⌘K palette entry. */
export interface PaletteCommand {
  id: string;
  label: string;
  hint?: string;
  run: () => void;
}

/**
 * Palette entries for approvals matching `query` (ID prefix or summary text),
 * plus a direct "open by ID" entry when an ID-shaped query matches no open
 * approval — it may be resolved, and the deep link shows its final status.
 */
export function approvalCommands(
  query: string,
  approvals: readonly ApprovalRequest[],
  open: (id: string) => void,
): PaletteCommand[] {
  const hits = matchApprovals(query, approvals);
  const cmds: PaletteCommand[] = hits.map((a) => ({
    id: `approval:${a.id}`,
    label: `Approval ${shortId(a.id)} — ${a.summary}`,
    hint: a.status,
    run: () => open(a.id),
  }));
  const q = normalizeIdQuery(query);
  if (looksLikeIdPrefix(q) && !hits.some((a) => a.id.toLowerCase().startsWith(q))) {
    cmds.push({ id: `approval-open:${q}`, label: `Open approval #${q}`, hint: 'look up by ID', run: () => open(q) });
  }
  return cmds;
}
