import './helpers/chineseLocale.js';
import React from 'react';
import chalk from 'chalk';
import { PassThrough } from 'node:stream';
import { render } from '@jrichman/ink';
import { describe, expect, it, vi } from 'vitest';
import { MainLayout } from '../src/components/layouts/MainLayout.js';
import { AppProvider } from '../src/store/context.js';
import type { Key } from '../src/hooks/useKeypress.js';
import type { GoalState, Message, TodoItem } from '../src/hooks/useAcp/types.js';
import { TerminalScreen } from './helpers/terminalScreen.js';

const dimensions = { rows: 24, columns: 80 };
vi.mock('../src/hooks/useTerminalSize.js', () => ({ useTerminalSize: () => dimensions }));
vi.mock('../src/hooks/useKeypress.js', async () => {
  const React = await import('react');
  return {
    useKeypress: (handler: (key: Key) => void, options: { isActive?: boolean } = {}) => {
      React.useEffect(() => {
        if (options.isActive === false) return;
        return () => {};
      }, [handler, options.isActive]);
    },
  };
});

const wait = (ms = 100) => new Promise(resolve => setTimeout(resolve, ms));
const todos: TodoItem[] = [
  { content: 'Inspect the Goal animation', status: 'completed' },
  { content: 'Restore the activity indicator', status: 'in_progress' },
  { content: 'Verify normal and Goal modes', status: 'pending' },
];
const goal: GoalState = {
  goal: {
    objective: 'Keep Goal mode activity visible',
    status: 'active',
    createdAt: '2026-01-01T00:00:00Z',
    elapsedSeconds: 62,
    elapsedUpdatedAt: '2026-01-01T00:01:02Z',
    turns: 0,
  },
  verifying: false,
};
const messages: Message[] = [
  { id: 'question', type: 'user', author: 'You', timestamp: '', content: 'Continue the task' },
  { id: 'answer', type: 'agent', author: 'Synthetic', timestamp: '', content: 'Working on it', metadata: { subtype: 'answer' } },
];

async function mount(goalState: GoalState | null, rows: number, columns: number) {
  dimensions.rows = rows;
  dimensions.columns = columns;
  const screen = new TerminalScreen(rows, columns);
  const stdout = Object.assign(new PassThrough(), { rows, columns });
  stdout.on('data', chunk => screen.feed(chunk.toString()));
  let frame = '', raw = '';
  const app = render(
    <AppProvider>
      <MainLayout
        demoPresentation
        fullStatusBar
        workingDir="."
        model="test-model(max)"
        reasoningEffort="high"
        thinkingEnabled
        tokenUsage={{ contextSize: 12000, contextMax: 128000, message: 'Offline' }}
        onSendMessage={() => {}}
        messages={messages}
        todoItems={todos}
        goalState={goalState}
        loading
        activeStep="reasoning"
      />
    </AppProvider>,
    {
      stdout,
      stdin: new PassThrough(),
      patchConsole: false,
      exitOnCtrlC: false,
      maxFps: 0,
      onRender: ({ output }) => {
        raw = output;
        frame = output.replace(/\x1b\[[0-9;]*m/g, '');
      },
    },
  );
  await wait();
  return { app, screen: () => screen.display(), frame: () => frame, raw: () => raw };
}

describe('Goal mode activity indicator', () => {
  it.each([[24, 80], [67, 254]] as const)(
    'shows the same Thinking activity row in normal and Goal modes at %ix%i',
    async (rows, columns) => {
      const clock = vi.spyOn(Date, 'now').mockReturnValue(Date.parse('2026-01-01T00:01:02Z'));
      const normal = await mount(null, rows, columns);
      const goalView = await mount(goal, rows, columns);
      try {
        const normalLine = normal.screen().split('\n').find(line => line.includes('正在思考…')) ?? '';
        const goalLine = goalView.screen().split('\n').find(line => line.includes('正在思考…')) ?? '';
        expect(normalLine).toMatch(/^◉ 正在思考…/);
        expect(goalLine).toMatch(/^◉ 正在思考…/);
        const goalScreen = goalView.screen();
        expect(goalScreen).toContain('› Goal');
        expect(goalScreen).toContain('In progress (active · 1m 2s · 0 turns)');
        expect(goalScreen).toContain('› Todo 1/3');
        expect(goalScreen).toContain('◉ 正在思考…');
        const lines = goalScreen.split('\n');
        const goalRow = lines.findIndex(line => line.includes('› Goal'));
        const todoRow = lines.findIndex(line => line.includes('› Todo'));
        const thinkingRow = lines.findIndex(line => line.includes('◉ 正在思考…'));
        expect(goalRow).toBeGreaterThanOrEqual(0);
        expect(todoRow).toBeGreaterThan(goalRow);
        expect(thinkingRow).toBeGreaterThan(todoRow);
        expect(lines[thinkingRow].indexOf('◉')).toBe(lines[todoRow].indexOf('›'));
        expect(goalView.frame().split('\n').length).toBeLessThanOrEqual(rows);
      } finally {
        normal.app.unmount(); normal.app.cleanup();
        goalView.app.unmount(); goalView.app.cleanup();
        clock.mockRestore();
      }
    },
  );

  it.each(['normal', 'goal'] as const)('animates the Thinking row in %s mode', async mode => {
    const originalChalkLevel = chalk.level;
    chalk.level = 3;
    let now = Date.parse('2026-01-01T00:01:02Z');
    const clock = vi.spyOn(Date, 'now').mockImplementation(() => now);
    const view = await mount(mode === 'goal' ? goal : null, 24, 80);
    try {
      const rawThinkingRow = () => view.raw().split('\n')
        .find(line => line.replace(/\x1b\[[0-9;]*m/g, '').includes('正在思考…')) ?? '';
      const first = rawThinkingRow();
      now += 800;
      await wait(160);
      expect(rawThinkingRow()).not.toBe(first);
      expect(view.screen()).toContain('◉ 正在思考…');
    } finally {
      view.app.unmount(); view.app.cleanup();
      clock.mockRestore();
      chalk.level = originalChalkLevel;
    }
  });
});
