import { formatNumber } from '../../../utils/formatter.js';
import type { TokenUsage } from '../types.js';

export function updateContextWindow(previous: TokenUsage | null, contextMax: unknown): TokenUsage | null {
  if (typeof contextMax !== 'number' || !Number.isSafeInteger(contextMax) || contextMax <= 0) {
    return previous;
  }
  if (previous?.contextMax === contextMax) return previous;

  const contextSize = previous?.contextSize ?? 0;
  return {
    contextSize,
    contextMax,
    message: `${formatNumber(contextSize)} / ${formatNumber(contextMax)} tokens`,
  };
}