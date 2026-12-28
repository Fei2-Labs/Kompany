import { createElement } from 'react';
import { renderToStaticMarkup } from 'react-dom/server';
import { describe, expect, it } from 'vitest';
import type { ApprovalRequest } from '../src/api/types';
import { ApprovalActions } from '../src/board/ApprovalActions';

function approval(over: Partial<ApprovalRequest>): ApprovalRequest {
  return {
    id: 'a1c6513b', status: 'approved', action_type: 'decision_chain_execution', summary: 'Example packet', payload: {},
    directive_id: null, project_id: null, requested_by: 'ceo', resolved_by: 'dashboard', resolution_reason: null,
    created_at: '2026-12-01T00:00:00Z', resolved_at: null, severity: 'medium', predecessor_id: null,
    snoozed_until: null, snoozed_by: null, ...over,
  };
}

describe('run state in the approval drawer', () => {
  it('shows the execution and release state in plain words', () => {
    const html = renderToStaticMarkup(createElement(ApprovalActions, {
      approval: approval({
        execution_state: 'started and has no result yet: still running, or stopped before it finished.',
        release_state: 'released: the delivery was released once',
      }),
      onResolved: () => {},
    }));
    expect(html).toContain('Execution: started and has no result yet');
    expect(html).toContain('Release: released');
  });
});
