import { createElement } from 'react';
import { renderToStaticMarkup } from 'react-dom/server';
import { MemoryRouter } from 'react-router-dom';
import { describe, expect, it } from 'vitest';
import type { ApprovalRequest } from '../src/api/types';
import { lineForEvent } from '../src/studio/activity';
import {
  approvalCommands,
  approvalHref,
  approvalIdsFromDetail,
  matchApprovals,
  replacementOf,
  shortId,
} from '../src/studio/approvalFind';
import { NeedsYouCard } from '../src/studio/NeedsYouCard';
import type { NeedsItem } from '../src/studio/needsYou';

function approval(over: Partial<ApprovalRequest>): ApprovalRequest {
  return {
    id: 'a1c6513b', status: 'pending', action_type: 'channel_post', summary: 'Post the launch thread on X', payload: {},
    directive_id: null, project_id: null, requested_by: 'cmo', resolved_by: null, resolution_reason: null,
    created_at: '2026-12-01T00:00:00Z', resolved_at: null, severity: 'medium', predecessor_id: null,
    snoozed_until: null, snoozed_by: null, ...over,
  };
}

const inbox = [
  approval({}),
  approval({ id: 'a1c65199', summary: 'Top up the CFO envelope', action_type: 'envelope_topup' }),
  approval({ id: '0f00ba11', summary: 'Approve the pricing page copy', action_type: 'delivery_approval' }),
];

describe('approval ID search (⌘K)', () => {
  it('matches an ID prefix of 6+ characters, with or without #, and returns every collision', () => {
    expect(matchApprovals('a1c651', inbox).map((a) => a.id)).toEqual(['a1c6513b', 'a1c65199']);
    expect(matchApprovals('#a1c6513b', inbox).map((a) => a.id)).toEqual(['a1c6513b']);
    expect(matchApprovals('A1C6513B', inbox).map((a) => a.id)).toEqual(['a1c6513b']);
  });

  it('ignores ID prefixes shorter than 6 characters', () => {
    expect(matchApprovals('a1c6', inbox)).toEqual([]);
  });

  it('matches summary and action text, case-insensitive', () => {
    expect(matchApprovals('pricing', inbox).map((a) => a.id)).toEqual(['0f00ba11']);
    expect(matchApprovals('ENVELOPE', inbox).map((a) => a.id)).toEqual(['a1c65199']);
    expect(matchApprovals('', inbox)).toEqual([]);
  });

  it('palette commands open the deep link; an unknown ID offers a direct lookup', () => {
    const opened: string[] = [];
    const cmds = approvalCommands('a1c6513b', inbox, (id) => opened.push(id));
    expect(cmds.map((c) => c.label)).toEqual(['Approval #a1c6513b — Post the launch thread on X']);
    cmds[0]!.run();
    expect(opened).toEqual(['a1c6513b']);

    const unknown = approvalCommands('#deadbeef', inbox, (id) => opened.push(id));
    expect(unknown.map((c) => c.label)).toEqual(['Open approval #deadbeef']);
    unknown[0]!.run();
    expect(opened.at(-1)).toBe('deadbeef');
    expect(approvalHref('a1c6513b')).toBe('/needs-you?approval=a1c6513b');
  });

  it('finds the replacement row of a revised approval', () => {
    const thread = [approval({ status: 'revision_requested' }), approval({ id: 'b2', predecessor_id: 'a1c6513b' })];
    expect(replacementOf('a1c6513b', thread)?.id).toBe('b2');
    expect(replacementOf('b2', thread)).toBeUndefined();
  });
});

describe('approval card shows its ID', () => {
  const item: NeedsItem = {
    id: 'a1c6513b', kind: 'decision', title: 'Post the launch thread on X', severity: 'medium', agent: 'cmo',
    approval: approval({}),
  };
  for (const compact of [true, false]) {
    it(`${compact ? 'compact' : 'full'} card renders the short ID in its meta line`, () => {
      const html = renderToStaticMarkup(
        createElement(MemoryRouter, null, createElement(NeedsYouCard, { item, onResolved: () => undefined, compact })),
      );
      expect(html).toContain('data-approval-id="a1c6513b"');
      expect(html).toMatch(/class="ny-card__meta"><button[^>]*class="ny-card__id"[^>]*>#a1c6513b<\/button>/);
      expect(html).toContain(shortId('a1c6513b'));
    });
  }
});

describe('pending_approvals notification in the session feed', () => {
  const detail = JSON.stringify({
    kind: 'pending_approvals', severity: 'action_required', summary: '2 approval request(s) awaiting user decision.',
    payload: { approval_ids: ['a1c6513b', '0f00ba11'] },
  });

  it('becomes a readable approval line with linked IDs, not raw JSON', () => {
    const line = lineForEvent({
      type: 'audit.notification.emitted',
      data: { action: '2 approval request(s) awaiting user decision.', detail },
    });
    expect(line).toMatchObject({ kind: 'approval', text: '2 approval request(s) awaiting user decision.' });
    expect(line?.detail).toBeUndefined();
    expect(line?.approvalIds).toEqual(['a1c6513b', '0f00ba11']);
  });

  it('keeps complete IDs from a size-capped (truncated) detail', () => {
    expect(approvalIdsFromDetail(`${detail.slice(0, detail.indexOf('0f00') + 2)}...[truncated]`)).toEqual(['a1c6513b']);
    expect(approvalIdsFromDetail('not json')).toBeNull();
  });
});
