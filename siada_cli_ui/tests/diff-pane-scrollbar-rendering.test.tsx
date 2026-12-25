import './helpers/chineseLocale.js';
import React from 'react';
import { PassThrough } from 'node:stream';
import { stripVTControlCharacters } from 'node:util';
import { render } from '@jrichman/ink';
import { afterEach, describe, expect, it, vi } from 'vitest';
import { MainLayout } from '../src/components/layouts/MainLayout.js';
import { GitDiffView } from '../src/components/diff/GitDiffView.js';
import { DIFF_PANE_DEFAULT_WIDTH, DIFF_RAIL_WIDTH, clampDiffPaneWidth } from '../src/components/diff/DiffRail.js';
import { AppProvider } from '../src/store/context.js';
import type { Key } from '../src/hooks/useKeypress.js';
import type { DiffViewState } from '../src/hooks/useAcp/types.js';
import type { Message } from '../src/types/index.js';
import { sliceByWidth } from '../src/utils/gitDiff.js';
import { TerminalScreen } from './helpers/terminalScreen.js';

const dimensions = { columns: 120, rows: 30 };
const handlers = new Set<(key: Key) => void>();
vi.mock('../src/hooks/useTerminalSize.js', () => ({ useTerminalSize: () => dimensions }));
const clipboard = vi.hoisted(() => ({ copy: vi.fn().mockResolvedValue('native') }));
vi.mock('../src/utils/clipboard.js', async importOriginal => ({
  ...await importOriginal<typeof import('../src/utils/clipboard.js')>(),
  copySelectionToClipboard: clipboard.copy,
}));
vi.mock('../src/hooks/useKeypress.js', async () => {
  const React = await import('react');
  return { useKeypress: (handler: (key: Key) => void, options: { isActive?: boolean } = {}) => {
    React.useEffect(() => {
      if (options.isActive === false) return;
      handlers.add(handler);
      return () => { handlers.delete(handler); };
    }, [handler, options.isActive]);
  } };
});

let app: ReturnType<typeof render> | undefined;
afterEach(() => {
  app?.unmount(); app?.cleanup(); app = undefined;
  handlers.clear(); clipboard.copy.mockClear();
  dimensions.rows = 30;
});

function mouse(name: string, x: number, y: number) {
  const button = name === 'mousemove' ? 32 : 0;
  const key: Key = { name, ctrl: false, cmd: false, alt: false, shift: false,
    insertable: false, sequence: `\x1b[<${button};${x};${y}${name === 'mouserelease' ? 'm' : 'M'}` };
  [...handlers].forEach(handler => handler(key));
}

const messages: Message[] = [{
  id: 'question', type: 'user', author: 'Synthetic', timestamp: '', content: 'Synthetic scroll check',
}, ...Array.from({ length: 50 }, (_, index): Message => ({
  id: `answer-${index}`, type: 'agent', author: 'Synthetic', timestamp: '',
  content: `SCROLL_ROW_${index} 中文内容 **bold** \`value\`\n` +
    '中'.repeat(60) + '\nx' + '中'.repeat(60),
  metadata: { subtype: 'answer' },
}))];

const view: DiffViewState = {
  requestId: 'synthetic-diff', workingDir: '/synthetic/project', content: null,
  files: [], patches: {}, expanded: [], error: false, scope: 'working', commitFiles: {},
  commits: Array.from({ length: 100 }, (_, index) => ({
    hash: `commit-${index}`, shortHash: `c${String(index).padStart(6, '0')}`,
    parents: index === 0 ? ['commit-1', 'commit-3']
      : index === 2 ? ['commit-4'] : index === 99 ? [] : [`commit-${index + 1}`],
    author: 'Synthetic', authorTime: 1_700_000_000,
    subject: `Commit ${index} 中文提交内容 with a long synthetic summary`, refs: index === 3 ? 'origin/synthetic' : '',
  })),
};

const tableMessages: Message[] = [
  { id: 'table-question', type: 'user', author: 'Synthetic', timestamp: '', content: 'Synthetic table check' },
  {
    id: 'table-answer', type: 'agent', author: 'Synthetic', timestamp: '', metadata: { subtype: 'answer' },
    content: [
      '| 章节 | 内容 |',
      '| --- | --- |',
      '| 0. 术语与背景 | dsh / ACP / 渠道 / gap 标记定义，以及「为什么两件事绑在一起」 |',
      '| 1. 目标与范围 | 三阶段目标 + 4 条非目标 |',
    ].join('\n'),
  },
];

describe('docked diff rendering during conversation scrollbar movement', () => {
  it('keeps a markdown table inside the narrowed conversation column', async () => {
    dimensions.columns = 120;
    dimensions.rows = 45;
    const width = clampDiffPaneWidth(DIFF_PANE_DEFAULT_WIDTH, dimensions.columns);
    const leftWidth = dimensions.columns - width - DIFF_RAIL_WIDTH;
    const stdout = Object.assign(new PassThrough(), dimensions);
    const screen = new TerminalScreen(dimensions.rows, dimensions.columns);
    stdout.on('data', chunk => screen.feed(chunk.toString()));
    app = render(<AppProvider><MainLayout messages={tableMessages}
      workingDir="/synthetic/project" onSendMessage={() => {}} model="synthetic"
      bannerInHistory
      diffPaneWidth={width} diffPane={({ width, height }) => <GitDiffView
        view={view} width={width} height={height} docked focused={false}
        onClose={() => {}} onToggleFile={() => {}} onToggleAll={() => {}}
        onSelectCommit={() => {}} onShowWorkingTree={() => {}} />} />
    </AppProvider>, {
      stdout, stdin: new PassThrough(), patchConsole: false, exitOnCtrlC: false, maxFps: 0,
      alternateBuffer: true, incrementalRendering: false,
      onRender: () => {},
    });
    await vi.waitFor(() => expect(screen.display()).toContain('dsh / ACP'));
    const left = (line: string) => sliceByWidth(line, 0, leftWidth);
    const rows = screen.display().split('\n').map(left);
    const top = rows.find(line => line.includes('┌'));
    expect(top, screen.display()).toBeDefined();
    expect(top!.trimEnd().endsWith('┐'), screen.display()).toBe(true);
    const tableRows = rows.filter(line => line.trimStart().startsWith('│'));
    expect(tableRows.length, screen.display()).toBeGreaterThan(0);
    for (const row of tableRows) {
      expect(row.match(/│/g), screen.display()).toHaveLength(3);
    }
  });

  it.each([80, 120, 160].flatMap(columns => [false, true].flatMap(incremental =>
    [false, true].map(presentation => ({ columns, incremental, presentation })),
  )))('keeps separator and history cells intact at $columns columns (incremental=$incremental, presentation=$presentation)', async ({ columns, incremental, presentation }) => {
    dimensions.columns = columns;
    const width = clampDiffPaneWidth(DIFF_PANE_DEFAULT_WIDTH, columns);
    const leftWidth = columns - width - DIFF_RAIL_WIDTH;
    const stdout = Object.assign(new PassThrough(), dimensions);
    const screen = new TerminalScreen(dimensions.rows, columns);
    let frame = '';
    stdout.on('data', chunk => screen.feed(chunk.toString()));
    app = render(<AppProvider><MainLayout messages={messages}
      workingDir="/synthetic/project" onSendMessage={() => {}} model="synthetic"
      demoPresentation={presentation} bannerInHistory
      diffPaneWidth={width} diffPane={({ width, height }) => <GitDiffView
        view={view} width={width} height={height} docked focused={false}
        onClose={() => {}} onToggleFile={() => {}} onToggleAll={() => {}}
        onSelectCommit={() => {}} onShowWorkingTree={() => {}} />} />
    </AppProvider>, {
      stdout, stdin: new PassThrough(), patchConsole: false, exitOnCtrlC: false, maxFps: 0,
      alternateBuffer: true, incrementalRendering: incremental,
      onRender: ({ output }) => { frame = stripVTControlCharacters(output); },
    });
    const right = (text: string) => text.split('\n').slice(0, dimensions.rows - 1)
      .map(line => sliceByWidth(line, leftWidth, width + DIFF_RAIL_WIDTH));
    await vi.waitFor(() => expect(frame).toContain('SCROLL_ROW_0'));
    const expected = right(frame);
    expect(expected.every(line => line.startsWith('│'))).toBe(true);
    const thumb = frame.split('\n').findIndex(line => sliceByWidth(line, leftWidth - 1, 1) === '│');
    expect(thumb, frame).toBeGreaterThanOrEqual(0);
    const assertRight = () => {
      expect(right(frame)).toEqual(expected);
      expect(right(screen.display())).toEqual(expected);
    };
    assertRight();
    mouse('mouseclick', leftWidth, thumb + 1);
    for (const y of [20, 10, 3, 15, 1, 29]) {
      const previous = frame;
      mouse('mousemove', leftWidth, y);
      await vi.waitFor(() => expect(frame).not.toBe(previous));
      assertRight();
    }
    mouse('mouserelease', leftWidth, 29);
    expect(clipboard.copy).not.toHaveBeenCalled();
  });
});