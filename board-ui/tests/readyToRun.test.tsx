import { createElement } from 'react';
import { renderToStaticMarkup } from 'react-dom/server';
import { describe, expect, it } from 'vitest';
import type { ReadyToRun } from '../src/api/client';
import { ReadyToRunList } from '../src/board/ReadyToRun';

const rows: ReadyToRun[] = [
  { id: 'a1', action_type: 'decision_chain_execution', summary: 'Example packet', resolved_at: null,
    resolved_by_label: 'dashboard login', run: 'start' },
  { id: 'a2', action_type: 'delivery_approval', summary: 'Example delivery', resolved_at: null,
    resolved_by_label: null, run: 'release' },
];

describe('approved cards waiting to start or release', () => {
  it('shows a start button for a packet and a release button for a delivery', () => {
    const html = renderToStaticMarkup(createElement(ReadyToRunList, { rows, onRun: () => {} }));
    expect(html).toContain('Start packet');
    expect(html).toContain('Release delivery');
    expect(html).toContain('Each one runs once');
  });

  it('renders nothing when nothing waits', () => {
    expect(renderToStaticMarkup(createElement(ReadyToRunList, { rows: [], onRun: () => {} }))).toBe('');
  });
});
