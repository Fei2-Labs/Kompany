import { afterEach, describe, expect, it, vi } from 'vitest';
import { ApiError, approveApproval } from '../src/api/client';
import { errMessage } from '../src/board/ApprovalActions';

afterEach(() => {
  vi.unstubAllGlobals();
});

function answer(status: number, statusText: string, body: unknown): Response {
  return new Response(JSON.stringify(body), {
    status,
    statusText,
    headers: { 'content-type': 'application/json' },
  });
}

describe('an approval that booked nothing', () => {
  const text = 'Nothing was booked: 0.00 left. The card is back in the inbox.';

  it('shows the reason of the engine', () => {
    expect(errMessage(new ApiError(409, text))).toBe(text);
  });

  it('keeps the short text for other failures', () => {
    expect(errMessage(new ApiError(500, 'x'))).toBe('Request failed (500)');
  });

  it('reads the engine detail from a 409 approve response', async () => {
    vi.stubGlobal('fetch', vi.fn(async () => answer(409, 'Conflict', { detail: text })));
    const err = await approveApproval('card-1').catch((e: unknown) => e);
    expect(err).toBeInstanceOf(ApiError);
    expect((err as ApiError).status).toBe(409);
    expect(errMessage(err)).toBe(text);
  });

  it('shows why an approval booked nothing', async () => {
    const why = 'Nothing was booked: (example). The card is back in the inbox.';
    vi.stubGlobal('fetch', vi.fn(async () => answer(409, 'Conflict', { detail: why })));
    await expect(approveApproval('a1', {})).rejects.toThrow(why);
  });

  it('falls back to the status line when a 409 has no detail', async () => {
    vi.stubGlobal('fetch', vi.fn(async () => answer(409, 'Conflict', {})));
    await expect(approveApproval('card-1')).rejects.toThrow(
      '/approvals/card-1/approve → 409 Conflict',
    );
  });
});
