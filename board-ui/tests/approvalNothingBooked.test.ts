import { describe, expect, it } from 'vitest';
import { ApiError } from '../src/api/client';
import { errMessage } from '../src/board/ApprovalActions';

describe('an approval that booked nothing', () => {
  it('shows the reason of the engine', () => {
    const text = 'Nothing was booked: 0.00 left. The card is back in the inbox.';
    expect(errMessage(new ApiError(409, text))).toBe(text);
  });

  it('keeps the short text for other failures', () => {
    expect(errMessage(new ApiError(500, 'x'))).toBe('Request failed (500)');
  });
});
