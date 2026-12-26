import { createElement } from 'react';
import { renderToStaticMarkup } from 'react-dom/server';
import { describe, expect, it } from 'vitest';
import type { LoosenedPolicy } from '../src/api/client';
import { LoosenedPolicyList } from '../src/board/LoosenedPolicies';

const row: LoosenedPolicy = {
  agent_role: 'cmo',
  tool_name: 'email.send',
  by: 'coo',
  on_behalf_of: 'master',
  signed: false,
  owner_words: 'Let the CMO send example mails. (made-up text)',
  before: { allowed: true, requires_approval: true },
  after: { allowed: true, requires_approval: false },
  at: '2026-12-26T10:00:00Z',
};

describe('policies loosened for the founder', () => {
  it('shows role, tool, before and after, who claimed it and an undo button', () => {
    const html = renderToStaticMarkup(createElement(LoosenedPolicyList, { rows: [row], onUndo: () => {} }));
    expect(html).toContain('cmo');
    expect(html).toContain('email.send');
    expect(html).toContain('allowed with approval → allowed without approval');
    expect(html).toContain('coo for you (verbal, unsigned)');
    expect(html).toContain('Undo');
  });

  it('renders nothing when no loosening is open', () => {
    expect(renderToStaticMarkup(createElement(LoosenedPolicyList, { rows: [], onUndo: () => {} }))).toBe('');
  });
});
