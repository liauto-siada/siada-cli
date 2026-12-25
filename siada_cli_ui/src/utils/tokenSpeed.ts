/** Provider output totals include reasoning; this is observed, not hardware, TPS. */
export interface TokenSpeed {
  session_id: string;
  /** Absent on older backends that publish session aggregates. */
  scope?: 'turn' | 'response';
  samples: number;
  output_tokens: number;
  /** Sum of measured generation intervals, excluding time before the first generated output of each response. */
  decode_seconds: number;
  tokens_per_second: number | null;
  ttft_samples?: number;
  ttft_p90_seconds?: number | null;
  restored?: boolean;
}

export function parseTokenSpeed(value: unknown): TokenSpeed | null {
  if (!value || typeof value !== 'object') return null;
  const data = value as TokenSpeed;
  if (typeof data.session_id !== 'string' || !data.session_id ||
      !Number.isSafeInteger(data.samples) || data.samples < 0 ||
      !Number.isSafeInteger(data.output_tokens) || data.output_tokens < 0 ||
      !Number.isFinite(data.decode_seconds) || data.decode_seconds < 0) return null;
  if (data.scope !== undefined && data.scope !== 'turn' && data.scope !== 'response') return null;
  if (data.scope === 'response' && data.samples > 1) return null;
  if (data.samples === 0) {
    if (data.output_tokens !== 0 || data.decode_seconds !== 0 || data.tokens_per_second !== null) return null;
  } else {
    if (data.output_tokens <= 0 || data.decode_seconds <= 0 ||
        typeof data.tokens_per_second !== 'number' || !Number.isFinite(data.tokens_per_second) ||
        data.tokens_per_second <= 0 ||
        Math.abs(data.tokens_per_second - data.output_tokens / data.decode_seconds) >
          Math.max(1e-9, data.tokens_per_second * 1e-12)) return null;
  }
  if (data.ttft_samples !== undefined || data.ttft_p90_seconds !== undefined) {
    if (typeof data.ttft_samples !== 'number' || !Number.isSafeInteger(data.ttft_samples) ||
        data.ttft_samples < 0 || (data.scope === undefined && data.ttft_samples > data.samples)) return null;
    if (data.ttft_samples === 0) {
      if (data.ttft_p90_seconds !== null) return null;
    } else if (typeof data.ttft_p90_seconds !== 'number' ||
               !Number.isFinite(data.ttft_p90_seconds) || data.ttft_p90_seconds < 0) return null;
  }
  return data;
}

export function formatTokenSpeed(value: TokenSpeed | null | undefined): string {
  const speed = value?.tokens_per_second;
  if ((value?.scope !== 'turn' && value?.scope !== 'response') ||
      typeof speed !== 'number' || !Number.isFinite(speed) || speed <= 0) return '— tok/s';
  const formatted = speed >= 10 ? Math.round(speed) : Math.round(speed * 10) / 10;
  return `${formatted} tok/s`;
}

export function formatTtftP90(value: TokenSpeed | null | undefined): string {
  const seconds = value?.ttft_p90_seconds;
  if (!value?.ttft_samples || typeof seconds !== 'number' || !Number.isFinite(seconds) || seconds < 0) return 'ttft(p90):—';
  return `ttft(p90):${seconds < 1 ? `${Math.round(seconds * 1000)}ms` : `${seconds.toFixed(1)}s`}`;
}