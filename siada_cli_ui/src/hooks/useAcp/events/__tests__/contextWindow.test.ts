import { describe, expect, it } from 'vitest';
import { updateContextWindow } from '../contextWindow.js';

describe('context window on model switch', () => {
  const usage = {
    contextSize: 123_456,
    contextMax: 600_000,
    message: '123,456 / 600,000 tokens',
  };

  it('updates the limit in both directions without waiting for new usage', () => {
    const larger = updateContextWindow(usage, 1_000_000);
    expect(larger).toEqual({
      contextSize: 123_456,
      contextMax: 1_000_000,
      message: '123,456 / 1,000,000 tokens',
    });
    expect(updateContextWindow(larger, 600_000)).toEqual(usage);
  });

  it('preserves the last count even when it exceeds the new limit', () => {
    const previous = { contextSize: 720_000, contextMax: 1_000_000, message: '720,000 / 1,000,000 tokens' };
    expect(updateContextWindow(previous, 600_000)?.message).toBe('720,000 / 600,000 tokens');
  });

  it('shows the limit before the first response', () => {
    expect(updateContextWindow(null, 600_000)).toEqual({
      contextSize: 0,
      contextMax: 600_000,
      message: '0 / 600,000 tokens',
    });
  });

  it.each([undefined, null, '1000000', 0, -1, 1.5])('ignores a missing or invalid limit: %j', value => {
    expect(updateContextWindow(usage, value)).toBe(usage);
    expect(updateContextWindow(null, value)).toBeNull();
  });
});