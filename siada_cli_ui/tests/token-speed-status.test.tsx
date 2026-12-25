import React from 'react';
import { PassThrough } from 'node:stream';
import { render } from '@jrichman/ink';
import { afterEach, describe, expect, it, vi } from 'vitest';
import stringWidth from 'string-width';

const storage = vi.hoisted(() => ({ files: new Map<string, string>() }));
vi.mock('os', async original => ({ ...await original<typeof import('os')>(), homedir: () => '/synthetic/token-speed-home' }));
vi.mock('fs', async original => ({
  ...await original<typeof import('fs')>(),
  existsSync: (path: string) => storage.files.has(String(path)),
  readFileSync: (path: string) => storage.files.get(String(path)) ?? '',
  mkdirSync: vi.fn(),
  writeFileSync: (path: string, value: string) => storage.files.set(String(path), value),
}));
vi.mock('../src/hooks/useKeypress.js', () => ({ useKeypress: () => {} }));
vi.mock('../src/utils/logger.js', () => ({
  logger: { info: vi.fn(), debug: vi.fn(), warn: vi.fn(), error: vi.fn() },
}));

import { ConfigManager, configManager } from '../src/utils/config.js';
import { formatTokenSpeed, formatTtftP90, parseTokenSpeed, type TokenSpeed } from '../src/utils/tokenSpeed.js';
import { InputPromptWithWrapUseKPC } from '../src/components/Input/InputPromptWithWrapUseKPC.js';
import { AppProvider } from '../src/store/context.js';
import type { CacheStatusData } from '../src/hooks/useAcp/types.js';

const sample: TokenSpeed = { session_id: 'test-session', scope: 'response', samples: 1,
  output_tokens: 240, decode_seconds: 6, tokens_per_second: 40, ttft_samples: 2, ttft_p90_seconds: 1.2 };
const configPath = '/synthetic/token-speed-home/.siada-cli/ui-config.json';
const cacheStatus: CacheStatusData = {
  model: 'test', input: 1000, output: 100, cache_read: 300, cache_write: 20,
  prompt_total: 1300, hit_rate: 300 / 1300 * 100, accumulated_hit_rate: 300 / 1300 * 100,
  reason: 'synthetic', idle_seconds: 0,
  input_cost: 8.1234, output_cost: 6.2345, cache_write_cost: 1, cache_read_cost: 2.1299,
  total_cost: 17.4878, accumulated_input_cost: 8.1234, accumulated_output_cost: 6.2345,
  accumulated_cache_write_cost: 1, accumulated_cache_read_cost: 2.1299,
  accumulated_total_cost: 17.4878, cost_time_seconds: 1,
  accumulated_input: 1000, accumulated_output: 100, accumulated_cache_write: 20, accumulated_cache_read: 300,
};

afterEach(() => {
  storage.files.clear();
  configManager.set('statusbarItems', undefined);
  vi.restoreAllMocks();
});

describe('session speed status', () => {
  it('defaults to compact cost, speed and TTFT while preserving explicit and empty selections', () => {
    const defaults = new ConfigManager().getStatusbarItems();
    expect(defaults).toContain('token_speed');
    expect(defaults).toContain('ttft_p90');
    expect(defaults).toContain('total_cost');
    storage.files.set(configPath, JSON.stringify({ statusbarItems: ['model', 'total_cost'], theme: 'light' }));
    const explicit = new ConfigManager();
    expect(explicit.getStatusbarItems()).toEqual(['model', 'total_cost']);
    explicit.setStatusbarItems(['token_speed', 'ttft_p90', 'total_cost']);
    expect(new ConfigManager().getStatusbarItems()).toEqual(['token_speed', 'ttft_p90', 'total_cost']);
    expect(new ConfigManager().get('theme')).toBe('light');
    explicit.setStatusbarItems(['token_speed', 'ttft_p90']);
    expect(new ConfigManager().getStatusbarItems()).toEqual(['token_speed', 'ttft_p90']);
    explicit.setStatusbarItems([]);
    expect(new ConfigManager().getStatusbarItems()).toEqual([]);
  });

  it('validates single-response speed and does not cap high speeds', () => {
    expect(parseTokenSpeed(sample)).toEqual(sample);
    expect(parseTokenSpeed({ ...sample, tokens_per_second: 35 })).toBeNull();
    expect(parseTokenSpeed({ ...sample, decode_seconds: 0 })).toBeNull();
    expect(parseTokenSpeed({ ...sample, output_tokens: NaN })).toBeNull();
    expect(parseTokenSpeed({ ...sample, samples: 2 })).toBeNull();
    expect(parseTokenSpeed({ ...sample, scope: 'session' })).toBeNull();
    const empty = { ...sample, samples: 0, output_tokens: 0, decode_seconds: 0, tokens_per_second: null,
      ttft_samples: 0, ttft_p90_seconds: null };
    expect(parseTokenSpeed(empty)).toEqual(empty);
    expect(formatTokenSpeed(empty)).toBe('— tok/s');
    expect(formatTokenSpeed(null)).toBe('— tok/s');
    expect(formatTokenSpeed(sample)).toBe('40 tok/s');
    expect(formatTokenSpeed({ ...sample, tokens_per_second: 4.25 })).toBe('4.3 tok/s');
    expect(formatTokenSpeed({ ...sample, tokens_per_second: 100000 })).toBe('100000 tok/s');
  });

  it('accepts and displays a duration-weighted turn with independent TTFT samples', () => {
    const turn = { ...sample, scope: 'turn', samples: 2, output_tokens: 300, decode_seconds: 5,
      tokens_per_second: 60, ttft_samples: 3 };
    expect(parseTokenSpeed(turn)).toEqual(turn);
    expect(formatTokenSpeed(parseTokenSpeed(turn))).toBe('60 tok/s');
    expect(parseTokenSpeed({ ...turn, tokens_per_second: 75 })).toBeNull();
  });

  it('accepts and displays speed measured over a sub-second generation window', () => {
    const fast = { ...sample, scope: 'turn', output_tokens: 80, decode_seconds: 0.4, tokens_per_second: 200 };
    expect(parseTokenSpeed(fast)).toEqual(fast);
    expect(formatTokenSpeed(parseTokenSpeed(fast))).toBe('200 tok/s');
  });

  it('validates TTFT independently and does not mistake older aggregates for response speed', () => {
    const { scope, ...legacy } = { ...sample, samples: 2 };
    expect(parseTokenSpeed(legacy)).toEqual(legacy);
    expect(formatTtftP90(legacy)).toBe('ttft(p90):1.2s');
    expect(formatTokenSpeed(legacy)).toBe('— tok/s');
    const ttftOnly = { ...sample, samples: 0, output_tokens: 0, decode_seconds: 0, tokens_per_second: null };
    expect(parseTokenSpeed(ttftOnly)).toEqual(ttftOnly);
    expect(formatTokenSpeed(ttftOnly)).toBe('— tok/s');
    expect(formatTtftP90(ttftOnly)).toBe('ttft(p90):1.2s');
    expect(parseTokenSpeed({ ...sample, ttft_samples: 0, ttft_p90_seconds: null })).not.toBeNull();
    for (const invalid of [NaN, Infinity, -1, '1.2', null]) {
      expect(parseTokenSpeed({ ...sample, ttft_p90_seconds: invalid })).toBeNull();
    }
    for (const invalid of [NaN, -1, 0.5, undefined]) {
      expect(parseTokenSpeed({ ...sample, ttft_samples: invalid })).toBeNull();
    }
    expect(parseTokenSpeed({ ...sample, ttft_samples: 0 })).toBeNull();
    expect(parseTokenSpeed({ ...sample, ttft_p90_seconds: undefined })).toBeNull();
    expect(parseTokenSpeed({ ...sample, ttft_p90_seconds: 0 })).not.toBeNull();
    expect(formatTtftP90(sample)).toBe('ttft(p90):1.2s');
    expect(formatTtftP90({ ...sample, ttft_p90_seconds: 0.042 })).toBe('ttft(p90):42ms');
    expect(formatTtftP90({ ...sample, ttft_p90_seconds: 0 })).toBe('ttft(p90):0ms');
    expect(formatTtftP90(null)).toBe('ttft(p90):—');
  });

  it.each([[17.4878, '17.5'], [17.44, '17.4'], [9.99, '10.0'], [0.04, '0.0'], [0, '0.0']])(
    'renders compact total cost %s as ¥%s without token counts', async (cost, expected) => {
      let frame = '';
      configManager.set('statusbarItems', ['input_cost', 'total_cost']);
      const app = render(<AppProvider>
        <InputPromptWithWrapUseKPC onSubmit={() => {}} width={80} focus={false}
          cacheStatus={{ ...cacheStatus, accumulated_total_cost: Number(cost) }} />
      </AppProvider>, {
        stdout: Object.assign(new PassThrough(), { rows: 24, columns: 80 }), stdin: new PassThrough(),
        patchConsole: false, exitOnCtrlC: false, maxFps: 0,
        onRender: ({ output }) => { frame = output.replace(/\x1b\[[0-9;]*m/g, ''); },
      });
      try {
        await vi.waitFor(() => expect(frame).toContain(`cost:¥${expected}`));
        const row = frame.split('\n').find(line => line.includes('cost:'))!;
        expect(row.trimEnd()).toMatch(new RegExp(`cost:¥${String(expected).replace('.', '\\.')}\\s*$`));
        expect(row).not.toContain('(1,420)');
        expect(row).toContain('in:¥8.1234(1,000)');
      } finally { app.unmount(); app.cleanup(); }
    },
  );

  it.each([
    { columns: 48, withCost: false, withDetails: false }, { columns: 80, withCost: false, withDetails: false },
    { columns: 51, withCost: true, withDetails: false },
    { columns: 60, withCost: true, withDetails: false }, { columns: 80, withCost: true, withDetails: false },
    { columns: 140, withCost: true, withDetails: true },
  ])('renders selected cost and response metrics on one status row at $columns columns (cost: $withCost)', async ({ columns, withCost, withDetails }) => {
    let frame = '';
    configManager.set('statusbarItems', ['model', 'balance', 'input_cost', 'total_cost', 'token_speed', 'ttft_p90', 'hit_rate', 'cost_time']);
    const props = { onSubmit: () => {}, width: columns, model: 'test', sessionId: sample.session_id,
      focus: false, cacheStatus: withCost ? cacheStatus : undefined, quotaUsage: withDetails ? '25%' : undefined };
    const view = (tokenSpeed: TokenSpeed | null) => <AppProvider>
      <InputPromptWithWrapUseKPC {...props} tokenSpeed={tokenSpeed} />
    </AppProvider>;
    const app = render(view(null), {
      stdout: Object.assign(new PassThrough(), { rows: 24, columns }), stdin: new PassThrough(),
      patchConsole: false, exitOnCtrlC: false, maxFps: 0,
      onRender: ({ output }) => { frame = output.replace(/\x1b\[[0-9;]*m/g, ''); },
    });
    try {
      await vi.waitFor(() => expect(frame).toContain('— tok/s'));
      expect(frame).toContain('ttft(p90):—');
      const pendingCostFits = withCost && columns >= 80;
      if (pendingCostFits) expect(frame).toContain('cost:¥17.5');
      else expect(frame).not.toContain('cost:¥17.5');
      app.rerender(view(sample));
      await vi.waitFor(() => expect(frame).toContain('40 tok/s'));
      expect(frame).toContain('ttft(p90):1.2s');
      const row = frame.split('\n').find(line => line.includes('40 tok/s'))!;
      const costFits = withCost && columns >= 80;
      if (withDetails) {
        expect(row).toContain('test  Balance: 25%  │  in:¥8.1234(1,000)  cost:¥17.5');
        expect(row).toContain('ttft(p90):1.2s  │  hit:23.08%  1.0s');
      } else {
        expect(row).toContain(costFits ? 'test  │  cost:¥17.5' : 'test  │  40 tok/s');
      }
      expect(row).not.toContain('avg:');
      expect(row).toContain('40 tok/s  ttft(p90):1.2s');
      if (costFits) expect(row).toContain('cost:¥17.5  │  40 tok/s');
      else expect(row).not.toContain('cost:¥17.5');
      if (withCost && !withDetails && columns >= 60) expect(row).toContain('hit:23.08%');
      expect(row).not.toContain('17.4878');
      expect(row).not.toContain('(1,420)');
      expect(stringWidth(row)).toBeLessThanOrEqual(columns);
      app.rerender(view({ ...sample, session_id: 'other-session' }));
      await vi.waitFor(() => expect(frame).toContain('— tok/s'));
      expect(frame).not.toContain('40 tok/s');
      expect(frame).toContain('ttft(p90):—');
      expect(frame).not.toContain('ttft(p90):1.2s');
    } finally { app.unmount(); app.cleanup(); }
  });
});