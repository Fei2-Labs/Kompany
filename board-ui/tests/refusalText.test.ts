import { afterEach, describe, expect, it, vi } from 'vitest';
import { deleteCredential, setCredential } from '../src/api/client';

function answer(status: number, statusText: string, body: unknown): Response {
  return new Response(typeof body === 'string' ? body : JSON.stringify(body), {
    status,
    statusText,
    headers: { 'content-type': 'application/json' },
  });
}

afterEach(() => {
  vi.unstubAllGlobals();
});

describe('a refused settings change', () => {
  const refusal = 'refused: the first dashboard login is set up in the terminal or in config.yaml. (example)';

  it('shows the engine text when a value is saved', async () => {
    vi.stubGlobal('fetch', vi.fn(async () => answer(403, 'Forbidden', { detail: refusal })));
    await expect(setCredential('web_dashboard_token', 'example-value')).rejects.toThrow(refusal);
  });

  it('shows the engine text when a value is deleted', async () => {
    vi.stubGlobal('fetch', vi.fn(async () => answer(403, 'Forbidden', { detail: refusal })));
    await expect(deleteCredential('telegram_chat_id')).rejects.toThrow(refusal);
  });

  it('keeps the status line for other failures', async () => {
    vi.stubGlobal('fetch', vi.fn(async () => answer(403, 'Forbidden', { detail: 'cross-origin request refused' })));
    await expect(setCredential('custom_base_url', 'x')).rejects.toThrow('/credentials → 403 Forbidden');
    vi.stubGlobal('fetch', vi.fn(async () => answer(500, 'Internal Server Error', 'not json')));
    await expect(setCredential('custom_base_url', 'x')).rejects.toThrow('/credentials → 500 Internal Server Error');
  });
});
