import { describe, expect, it } from 'vitest';
import { describeRuntime, formatSince } from '../src/runtime/describe';

describe('describeRuntime', () => {
  it('hides the archive path and directs the founder to import after a handoff export', () => {
    const s = describeRuntime({
      state: 'suspended',
      reason: 'exported (handoff) to /private/company.kmp',
      since: null,
    });
    expect(s.kind).toBe('handoff');
    expect(s.detail).toContain('kompany import');
    expect(describeRuntime({ state: 'suspended', reason: 'handoff', handoff: true, since: null })).toEqual(s);
    expect(s.reason).toBeNull();
    expect(`${s.title} ${s.detail}`).not.toContain('/private/');
  });

  it('shows a founder-entered reason and resumes without confirmation', () => {
    const s = describeRuntime({ state: 'suspended', reason: 'tax review', since: null });
    expect(s.kind).toBe('paused');
    expect(s.reason).toBe('tax review');
    expect(s.detail).not.toContain('import');
  });

  it('does not show the default "manual" reason', () => {
    expect(describeRuntime({ state: 'suspended', reason: 'manual', since: null }).reason).toBeNull();
  });

  it('reads running and missing state', () => {
    expect(describeRuntime({ state: 'running', reason: null, since: null }).kind).toBe('running');
    expect(describeRuntime(null).kind).toBe('unknown');
  });
});

describe('formatSince', () => {
  it('formats an ISO timestamp and keeps an unparseable value', () => {
    expect(formatSince('2026-12-03T14:05:00Z', 'en-GB')).toMatch(/3 Dec 2026/);
    expect(formatSince('yesterday')).toBe('yesterday');
    expect(formatSince(null)).toBeNull();
  });
});
