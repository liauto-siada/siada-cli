import React from 'react';
import { PassThrough } from 'node:stream';
import { render } from '@jrichman/ink';
import { afterEach, describe, expect, it, vi } from 'vitest';
import stringWidth from 'string-width';

vi.mock('os', async original => ({
  ...await original<typeof import('os')>(), homedir: () => '/synthetic/cache-hit-home',
}));
vi.mock('fs', async original => ({
  ...await original<typeof import('fs')>(),
  existsSync: () => false, readFileSync: () => '', mkdirSync: vi.fn(), writeFileSync: vi.fn(),
}));
vi.mock('child_process', async original => ({
  ...await original<typeof import('child_process')>(),
  execSync: () => 'worktree/synthetic-long-feature-branch',
}));
vi.mock('../src/hooks/useKeypress.js', () => ({ useKeypress: () => {} }));
vi.mock('../src/utils/logger.js', () => ({
  logger: { info: vi.fn(), debug: vi.fn(), warn: vi.fn(), error: vi.fn() },
}));

import { InputPromptWithWrapUseKPC } from '../src/components/Input/InputPromptWithWrapUseKPC.js';
import { InputStatusBar, fitStatusSegments, type StatusSegment } from '../src/components/Input/InputStatusBar.js';
import { AppProvider } from '../src/store/context.js';
import { configManager } from '../src/utils/config.js';
import type { CacheStatusData } from '../src/hooks/useAcp/types.js';

const model = 'provider-deepseek-v4.1-flash-1017';
const workingDir = '/synthetic/cache-hit-home/Documents/Worktrees/project-long-worktree';
const contextMessage = '600,000 / 1,000,000 tokens';
const visibleItems = ['model', 'balance', 'total_cost', 'token_speed', 'ttft_p90',
  'hit_rate', 'cost_time', 'git_branch', 'workspace', 'token_usage'];
const cacheStatus: CacheStatusData = {
  model, input: 2200, output: 100, cache_read: 7800, cache_write: 0, prompt_total: 10000,
  hit_rate: 78, accumulated_hit_rate: 78, reason: 'synthetic', idle_seconds: 0,
  input_cost: 1.23, output_cost: 0.56, cache_write_cost: 0, cache_read_cost: 0.78,
  total_cost: 2.57, accumulated_input_cost: 1.23, accumulated_output_cost: 0.56,
  accumulated_cache_write_cost: 0, accumulated_cache_read_cost: 0.78, accumulated_total_cost: 2.57,
  cost_time_seconds: 8, accumulated_input: 2200, accumulated_output: 100,
  accumulated_cache_write: 0, accumulated_cache_read: 7800,
};
const segments: StatusSegment[] = [
  { key: 'model', text: `${model}(max)`, group: 1 },
  { key: 'balance', text: 'Balance: 90.00%', group: 1 },
  { key: 'total_cost', text: 'cost:¥2.6', group: 2 },
  { key: 'token_speed', text: '190 tok/s', group: 3 },
  { key: 'ttft_p90', text: 'ttft(p90):8.0s', group: 3 },
  { key: 'hit_rate', text: 'hit:78.00%', group: 4 },
  { key: 'cost_time', text: '8.0s', group: 4 },
  { key: 'git_branch', text: '⎇ worktree/synthetic-long-feature-branch', group: 5 },
  { key: 'workspace', text: '~/Documents/Worktrees/project-long-worktree', group: 5 },
];

afterEach(() => {
  configManager.set('statusbarItems', undefined);
  vi.restoreAllMocks();
});

describe('cache-hit status priority', () => {
  it('drops total cost before cache hit rate when only one metric fits', () => {
    const text = fitStatusSegments([
      { key: 'model', text: 'model', group: 1 },
      { key: 'total_cost', text: 'cost:¥2.6', group: 2 },
      { key: 'hit_rate', text: 'hit:78.00%', group: 4 },
    ], 22);
    expect(text).toContain('model');
    expect(text).toContain('hit:78.00%');
    expect(text).not.toContain('cost:');
    expect(stringWidth(text)).toBeLessThanOrEqual(22);
  });

  it.each([
    { columns: 40, cacheVisible: true, metadataVisible: true },
    { columns: 30, cacheVisible: false, metadataVisible: true },
    { columns: 22, cacheVisible: false, metadataVisible: false },
  ])('drops cost, then cache, then metadata at $columns columns', ({ columns, cacheVisible, metadataVisible }) => {
    const parts: StatusSegment[] = [
      { key: 'model', text: 'model', group: 1 },
      { key: 'total_cost', text: 'cost:¥2.6', group: 2 },
      { key: 'hit_rate', text: 'hit:78.00%', group: 4 },
      { key: 'git_branch', text: '⎇ topic', group: 5 },
      { key: 'workspace', text: '~/repo', group: 5 },
    ];
    const original = structuredClone(parts);
    const text = fitStatusSegments(parts, columns);
    expect(text).toContain('model');
    expect(text).not.toContain('cost:');
    expect(text.includes('hit:78.00%')).toBe(cacheVisible);
    expect(text.includes('⎇ topic')).toBe(metadataVisible);
    expect(text.includes('~/repo')).toBe(metadataVisible);
    expect(stringWidth(text)).toBeLessThanOrEqual(columns);
    expect(parts).toEqual(original);
  });

  it('keeps long branch and workspace metadata after discarding cost and cache', () => {
    const original = structuredClone(segments);
    const text = fitStatusSegments(segments, 186);
    expect(text).not.toContain('hit:78.00%');
    expect(text).toContain(`${model}(max)`);
    expect(text).toContain('Balance: 90.00%');
    expect(text).not.toContain('cost:¥2.6');
    expect(text).toContain('190 tok/s');
    expect(text).toContain('ttft(p90):8.0s');
    expect(text).toContain('synthetic-long-feature-branch');
    expect(text).toContain('~/Documents/Worktrees/project-long-worktree');
    expect(stringWidth(text)).toBeLessThanOrEqual(186);
    expect(segments).toEqual(original);
  });

  it('keeps all selected segments when they fit and bounds very narrow layouts', () => {
    const original = structuredClone(segments);
    const wide = fitStatusSegments(segments, 300);
    for (const segment of segments) expect(wide).toContain(segment.text);
    for (const columns of [0, 1, 20, 40, 80]) {
      expect(stringWidth(fitStatusSegments(segments, columns))).toBeLessThanOrEqual(columns);
      expect(segments).toEqual(original);
    }
  });

  it('reserves a context counter while preserving cache hit rate across resize', async () => {
    let frame = '';
    const view = (width: number) => <InputStatusBar width={width} segments={segments} right={contextMessage} />;
    const app = render(view(300), {
      stdout: Object.assign(new PassThrough(), { rows: 24, columns: 300 }), stdin: new PassThrough(),
      patchConsole: false, exitOnCtrlC: false, maxFps: 0,
      onRender: ({ output }) => { frame = output.replace(/\x1b\[[0-9;]*m/g, ''); },
    });
    try {
      await vi.waitFor(() => expect(frame).toContain('hit:78.00%'));
      expect(frame).toContain(contextMessage);
      expect(frame.split('\n')).toHaveLength(1);
      expect(stringWidth(frame)).toBeLessThanOrEqual(300);
      app.rerender(view(210));
      await vi.waitFor(() => expect(frame).not.toContain('hit:78.00%'));
      expect(frame).not.toContain('cost:');
      expect(frame).toContain(contextMessage);
      expect(frame.split('\n')).toHaveLength(1);
      expect(stringWidth(frame)).toBeLessThanOrEqual(210);
      app.rerender(view(40));
      await vi.waitFor(() => expect(stringWidth(frame)).toBeLessThanOrEqual(40));
      expect(frame.split('\n')).toHaveLength(1);
      app.rerender(view(300));
      await vi.waitFor(() => expect(frame).toContain('hit:78.00%'));
      expect(frame).toContain(contextMessage);
    } finally { app.unmount(); app.cleanup(); }
  });

  it.each([0, 0.5, 78, 100])('renders a backend percentage of %s without changing its units', async rate => {
    let frame = '';
    configManager.set('statusbarItems', visibleItems);
    const app = render(<AppProvider>
      <InputPromptWithWrapUseKPC onSubmit={() => {}} width={300} focus={false}
        model={model} reasoningEffort="max" workingDir={workingDir} quotaUsage="90.00%"
        sessionId="synthetic-session" cacheStatus={{ ...cacheStatus, accumulated_hit_rate: rate }}
        tokenUsage={{ contextSize: 600000, contextMax: 1000000, message: contextMessage }}
        tokenSpeed={{ session_id: 'synthetic-session', scope: 'response', samples: 1, output_tokens: 190,
          decode_seconds: 1, tokens_per_second: 190, ttft_samples: 2, ttft_p90_seconds: 8 }} />
    </AppProvider>, {
      stdout: Object.assign(new PassThrough(), { rows: 24, columns: 300 }), stdin: new PassThrough(),
      patchConsole: false, exitOnCtrlC: false, maxFps: 0,
      onRender: ({ output }) => { frame = output.replace(/\x1b\[[0-9;]*m/g, ''); },
    });
    try {
      await vi.waitFor(() => expect(frame).toContain(`hit:${rate.toFixed(2)}%`));
      const row = frame.split('\n').find(line => line.includes('hit:'))!;
      expect(row).toContain('cost:¥2.6');
      expect(row).toContain('190 tok/s');
      expect(row).toContain('ttft(p90):8.0s');
      expect(row).toContain(contextMessage);
      expect(row).toContain('synthetic-long-feature-branch');
      expect(row).toContain('~/Documents/Worktrees/project-long-worktree');
      expect(stringWidth(row)).toBeLessThanOrEqual(300);
    } finally { app.unmount(); app.cleanup(); }
  });

  it.each([true, false])('does not invent a cache hit display when disabled or absent (data: %s)', async hasData => {
    let frame = '';
    configManager.set('statusbarItems', hasData ? ['model', 'total_cost'] : ['model', 'hit_rate']);
    const app = render(<AppProvider>
      <InputPromptWithWrapUseKPC onSubmit={() => {}} width={210} focus={false} model={model}
        cacheStatus={hasData ? cacheStatus : null} />
    </AppProvider>, {
      stdout: Object.assign(new PassThrough(), { rows: 24, columns: 210 }), stdin: new PassThrough(),
      patchConsole: false, exitOnCtrlC: false, maxFps: 0,
      onRender: ({ output }) => { frame = output.replace(/\x1b\[[0-9;]*m/g, ''); },
    });
    try {
      await vi.waitFor(() => expect(frame).toContain(model));
      expect(frame).not.toContain('hit:');
    } finally { app.unmount(); app.cleanup(); }
  });

  it('shows an agent’s hit without cost data and does not fall back to costs for an empty session', async () => {
    let frame = '';
    configManager.set('statusbarItems', ['model', 'hit_rate', 'total_cost']);
    const view = (rate: number | null, status: CacheStatusData | null) => <AppProvider>
      <InputPromptWithWrapUseKPC onSubmit={() => {}} width={210} focus={false} model={model}
        cacheStatus={status} cacheHitRate={rate} />
    </AppProvider>;
    const app = render(view(21, null), {
      stdout: Object.assign(new PassThrough(), { rows: 24, columns: 210 }), stdin: new PassThrough(),
      patchConsole: false, exitOnCtrlC: false, maxFps: 0,
      onRender: ({ output }) => { frame = output.replace(/\x1b\[[0-9;]*m/g, ''); },
    });
    try {
      await vi.waitFor(() => expect(frame).toContain('hit:21.00%'));
      expect(frame).not.toContain('cost:');
      app.rerender(view(null, cacheStatus));
      await vi.waitFor(() => expect(frame).toContain('cost:'));
      expect(frame).not.toContain('hit:');
    } finally { app.unmount(); app.cleanup(); }
  });
});