import React from 'react';
import { PassThrough } from 'node:stream';
import { stripVTControlCharacters } from 'node:util';
import { render } from '@jrichman/ink';
import { afterEach, describe, expect, it, vi } from 'vitest';
import type { Key } from '../src/hooks/useKeypress.js';
import type { DiffCommit, DiffViewState } from '../src/hooks/useAcp/types.js';

const handlers = new Set<(key: Key) => void>();
vi.mock('../src/hooks/useKeypress.js', async () => {
  const React = await import('react');
  return { useKeypress: (handler: (key: Key) => void) => {
    React.useEffect(() => {
      handlers.add(handler);
      return () => { handlers.delete(handler); };
    }, [handler]);
  } };
});

import { GitDiffView } from '../src/components/diff/GitDiffView.js';
import stringWidth from '../src/utils/terminalWidth.js';
import { resolveDiffRefreshResult } from '../src/hooks/useAcp/events/commandResult.js';

let app: ReturnType<typeof render> | undefined;
afterEach(() => {
  app?.unmount();
  app?.cleanup();
  app = undefined;
  handlers.clear();
});

function key(name: string, extra: Partial<Key> = {}) {
  const event = { name, ctrl: false, cmd: false, alt: false, shift: false,
    sequence: '', insertable: false, ...extra };
  [...handlers].forEach(handler => handler(event));
}

function tick() {
  return new Promise(resolve => setTimeout(resolve, 10));
}

const files = [
  { path: 'src/a.ts', status: 'M' as const, additions: 2, deletions: 1, binary: false },
  { path: 'src/new.ts', status: 'A' as const, additions: 5, deletions: 0, binary: false },
  { path: 'old/gone.ts', status: 'D' as const, additions: 0, deletions: 3, binary: false },
  { path: 'assets/logo.png', status: 'M' as const, additions: 0, deletions: 0, binary: true },
];

const commits: DiffCommit[] = [
  {
    hash: 'aaa1111', shortHash: 'aaa1111', parents: [], author: 'Ada',
    authorTime: 1_700_000_000, subject: 'Add parser', refs: 'HEAD -> main',
  },
  {
    hash: 'bbb2222', shortHash: 'bbb2222', parents: ['aaa1111'], author: 'Lin',
    authorTime: 1_690_000_000, subject: 'Initial import', refs: '',
  },
];

const mergeCommits: DiffCommit[] = [
  {
    hash: 'm111111', shortHash: 'm111111', parents: ['a111111', 'b111111'],
    author: 'Ada', authorTime: 1_700_000_000, subject: 'Merge branch', refs: 'HEAD -> main',
  },
  {
    hash: 'b111111', shortHash: 'b111111', parents: ['c111111'],
    author: 'Lin', authorTime: 1_690_000_000, subject: 'Fix B', refs: '',
  },
  {
    hash: 'a111111', shortHash: 'a111111', parents: ['c111111'],
    author: 'Ada', authorTime: 1_680_000_000, subject: 'Fix A', refs: '',
  },
  {
    hash: 'c111111', shortHash: 'c111111', parents: [],
    author: 'Lin', authorTime: 1_670_000_000, subject: 'Base', refs: '',
  },
];

function makeView(overrides: Partial<DiffViewState> = {}): DiffViewState {
  return {
    requestId: 'query', workingDir: '/synthetic/project', content: null,
    files, patches: {}, expanded: [], error: false,
    commits: null, scope: 'working', commitFiles: {}, ...overrides,
  };
}

async function mount(view: DiffViewState, options: {
  docked?: boolean; focused?: boolean; onClose?: () => void;
  onFocus?: () => void;
  onBlur?: () => void; onToggleFile?: (path: string) => void;
  onToggleAll?: (expand: boolean) => void;
  onSelectCommit?: (commit: string) => void;
  onShowWorkingTree?: () => void;
  width?: number; height?: number;
} = {}) {
  const onClose = options.onClose ?? vi.fn();
  const onFocus = options.onFocus ?? vi.fn();
  const onBlur = options.onBlur ?? vi.fn();
  const onToggleFile = options.onToggleFile ?? vi.fn();
  const onToggleAll = options.onToggleAll ?? vi.fn();
  const onSelectCommit = options.onSelectCommit ?? vi.fn();
  const onShowWorkingTree = options.onShowWorkingTree ?? vi.fn();
  const width = options.width ?? 64;
  const height = options.height ?? 9;
  let frame = '';
  const component = (next: DiffViewState = view) =>
    <GitDiffView view={next} width={width} height={height} onClose={onClose}
      onToggleFile={onToggleFile} onToggleAll={onToggleAll}
      onSelectCommit={onSelectCommit} onShowWorkingTree={onShowWorkingTree}
      docked={options.docked} focused={options.focused} onFocus={onFocus} onBlur={onBlur} />;
  app = render(component(), {
    stdout: Object.assign(new PassThrough(), { columns: width, rows: height + 3 }),
    stdin: new PassThrough(), patchConsole: false, exitOnCtrlC: false, maxFps: 0,
    onRender: ({ output }) => { frame = stripVTControlCharacters(output); },
  });
  await vi.waitFor(() => expect(frame).toContain('Diff ·'));
  return {
    onClose, onFocus, onBlur, onToggleFile, onToggleAll, onSelectCommit, onShowWorkingTree,
    component,
    rerender: (next: DiffViewState) => app!.rerender(component(next)),
    get frame() { return frame; },
  };
}

describe('Git diff file list', () => {
  it.each([
    [false, false], [false, true], [true, false], [true, true],
  ])('shows the empty working-tree message once (docked=%s, history=%s)', async (docked, history) => {
    const test = await mount(makeView({ files: [], commits: history ? commits : null }), {
      docked, width: 84, height: 20,
    });
    expect(test.frame.match(/No changes detected\./g)).toHaveLength(1);
    expect(test.frame.split('\n')[1]).toContain('0 files');
    if (history) expect(test.frame).toContain('Working tree');
  });

  it.each([false, true])('keeps one legacy empty-state message (docked=%s)', async docked => {
    const test = await mount(makeView({ files: null, content: '' }), { docked });
    expect(test.frame.match(/No changes detected\./g)).toHaveLength(1);
  });

  it('updates the summary when the working tree becomes empty and changes again', async () => {
    const test = await mount(makeView());
    test.rerender(makeView({ files: [] }));
    await vi.waitFor(() => expect(test.frame.match(/No changes detected\./g)).toHaveLength(1));
    expect(test.frame.split('\n')[1]).toContain('0 files');
    test.rerender(makeView());
    await vi.waitFor(() => expect(test.frame.split('\n')[1]).toContain('4 files'));
    expect(test.frame).not.toContain('No changes detected.');
  });

  it('lists statuses and counts without loading any patch', async () => {
    const test = await mount(makeView());
    expect(test.frame).toContain('M');
    expect(test.frame).toContain('src/a.ts');
    expect(test.frame).toContain('+2');
    expect(test.frame).toContain('−1');
    expect(test.frame).toContain('old/gone.ts');
    expect(test.frame).toContain('assets/logo.png');
    expect(test.frame).toContain('bin');
    expect(test.frame).not.toContain('Loading diff');
    expect(test.frame).not.toContain('History');
  });

  it('expands the selected file and renders its patch at once', async () => {
    const test = await mount(makeView());
    key('return');
    expect(test.onToggleFile).toHaveBeenCalledWith('src/a.ts');

    test.rerender(makeView({
      expanded: ['working:src/a.ts'],
      patches: { 'working:src/a.ts': {
        loading: false, error: false,
        content: '@@ -1 +1 @@\n-old line\n+new line',
      } },
    }));
    await vi.waitFor(() => expect(test.frame).toContain('+new line'));
    expect(test.frame).toContain('-old line');
  });

  it('reports loading, read failures, and binary files inside the pane', async () => {
    const test = await mount(makeView({
      files: [files[0], files[1], files[3]],
      expanded: ['working:src/a.ts', 'working:src/new.ts', 'working:assets/logo.png'],
      patches: {
        'working:src/a.ts': { loading: true, content: '', error: false },
        'working:src/new.ts': {
          loading: false, error: true, content: 'Git diff is too large to display.',
        },
      },
    }));
    expect(test.frame).toContain('Loading diff…');
    expect(test.frame).toContain('Git diff is too large to display.');
    expect(test.frame).toContain('Binary file — no text diff.');
  });

  it('keeps every key except mouse input inert while a docked pane is unfocused', async () => {
    const test = await mount(makeView(), { docked: true, focused: false });
    key('return');
    key('a');
    key('q');
    key('w');
    key('tab');
    expect(test.onToggleFile).not.toHaveBeenCalled();
    expect(test.onToggleAll).not.toHaveBeenCalled();
    expect(test.onClose).not.toHaveBeenCalled();
    expect(test.onShowWorkingTree).not.toHaveBeenCalled();
  });

  it('returns focus on Esc and closes on q in docked mode', async () => {
    const test = await mount(makeView(), { docked: true, focused: true });
    key('escape');
    expect(test.onBlur).toHaveBeenCalledOnce();
    expect(test.onClose).not.toHaveBeenCalled();
    key('q');
    expect(test.onClose).toHaveBeenCalledOnce();
  });

  it('keeps the legacy raw diff pager for old backends', async () => {
    const test = await mount(makeView({
      files: null,
      content: 'diff --git a/a.txt b/a.txt\n--- a/a.txt\n+++ b/a.txt\n@@ -1 +1 @@\n-old\n+new',
    }));
    expect(test.frame).toContain('diff --git a/a.txt b/a.txt');
    expect(test.frame).toContain('+new');
    key('escape');
    expect(test.onClose).toHaveBeenCalledOnce();
  });

  it('keeps long patch lines on one row and scrolls horizontally', async () => {
    const long = `+head-${'x'.repeat(160)}-tail`;
    const test = await mount(makeView({
      files: [files[0]],
      expanded: ['working:src/a.ts'],
      patches: { 'working:src/a.ts': {
        loading: false, error: false, content: `@@ -1 +1 @@\n${long}`,
      } },
    }));
    expect(test.frame).toContain('head-');
    expect(test.frame).not.toContain('-tail');
    for (let index = 0; index < 6; index += 1) key('right', { shift: true });
    await vi.waitFor(() => expect(test.frame).toContain('-tail'));
  });

  it('drags the horizontal scrollbar to reach the tail', async () => {
    const long = `+head-${'x'.repeat(160)}-tail`;
    const test = await mount(makeView({
      files: [files[0]],
      expanded: ['working:src/a.ts'],
      patches: { 'working:src/a.ts': {
        loading: false, error: false, content: `@@ -1 +1 @@\n${long}`,
      } },
    }));
    const frameLines = test.frame.split('\n');
    const barRow = frameLines.findIndex(line => line.includes('━'));
    expect(barRow, test.frame).toBeGreaterThanOrEqual(0);
    const barLine = frameLines[barRow];
    const thumbStart = barLine.indexOf('━');
    const thumbEnd = barLine.lastIndexOf('━');
    expect(thumbEnd).toBeGreaterThan(thumbStart);
    const startX = thumbStart + Math.floor((thumbEnd - thumbStart) / 2) + 1;
    key('mouseclick', { sequence: `\x1b[<0;${startX};${barRow + 1}M` });
    key('mousemove', { sequence: `\x1b[<32;62;${barRow + 1}M` });
    key('mouserelease', { sequence: `\x1b[<0;62;${barRow + 1}m` });
    await vi.waitFor(() => expect(test.frame).toContain('-tail'));
  });

  it('toggles a file with a mouse press and release on the same row', async () => {
    const test = await mount(makeView());
    key('mouseclick', { sequence: '\x1b[<0;6;3M' });
    key('mouserelease', { sequence: '\x1b[<0;6;3m' });
    expect(test.onToggleFile).toHaveBeenCalledWith('src/a.ts');
  });
});

describe('Git diff bulk toggle', () => {
  function clickAction(frame: string, label: string) {
    const header = frame.split('\n')[0];
    expect(header).toContain(label);
    const x = stringWidth(header.slice(0, header.indexOf(label))) + 2;
    key('mouseclick', { sequence: `\x1b[<0;${x};1M` });
    key('mouserelease', { sequence: `\x1b[<0;${x};1m` });
  }

  it.each([
    [false, 28], [false, 64], [true, 28], [true, 64],
  ])('toggles all files from the header without wrapping (docked=%s, width=%s)', async (docked, width) => {
    const test = await mount(makeView(), { docked, width });
    clickAction(test.frame, 'Expand all (a)');
    expect(vi.mocked(test.onToggleAll).mock.calls).toEqual([[true]]);
    expect(test.frame.split('\n')[0]).toContain('Diff ·');
    if (docked) expect(test.frame.split('\n')[0]).toContain('×');

    test.rerender(makeView({ expanded: ['working:src/a.ts'] }));
    await vi.waitFor(() => expect(test.frame).toContain('Loading diff…'));
    clickAction(test.frame, 'Expand all (a)');
    expect(vi.mocked(test.onToggleAll).mock.calls).toEqual([[true], [true]]);

    test.rerender(makeView({ expanded: files.map(file => `working:${file.path}`) }));
    await vi.waitFor(() => expect(test.frame).toContain('Collapse all (z)'));
    clickAction(test.frame, 'Collapse all (z)');
    expect(vi.mocked(test.onToggleAll).mock.calls).toEqual([[true], [true], [false]]);

    test.rerender(makeView());
    await vi.waitFor(() => expect(test.frame).not.toContain('Loading diff…'));
    expect(test.frame.split('\n')[0]).toContain('Expand all (a)');
    expect(test.onToggleFile).not.toHaveBeenCalled();
    expect(test.onClose).not.toHaveBeenCalled();
    expect(test.frame.split('\n').every(line => stringWidth(line) <= width)).toBe(true);
  });

  it.each([28, 64])('restores bulk actions when an empty working tree changes again (width=%s)', async width => {
    let view = makeView({
      files: [files[0]], expanded: ['working:src/a.ts'],
      patches: { 'working:src/a.ts': { loading: false, content: '+before removal', error: false } },
    });
    const test = await mount(view, { docked: true, width });
    expect(test.frame).toContain('Collapse all (z)');
    view = resolveDiffRefreshResult(view, { requestId: view.requestId, files: [], patches: [] })!;
    test.rerender(view);
    await vi.waitFor(() => expect(test.frame).toContain('No changes detected.'));
    expect(test.frame).not.toContain('Expand all (a)');
    expect(test.frame).not.toContain('Collapse all (z)');
    expect(test.frame).not.toContain('+before removal');

    view = resolveDiffRefreshResult(view, { requestId: view.requestId, files: [files[0], files[1]] })!;
    test.rerender(view);
    await vi.waitFor(() => expect(test.frame).toContain('Expand all (a)'));
    expect(test.frame).not.toContain('No changes detected.');
    expect(test.frame).not.toContain('+before removal');
    expect(view.expanded).toEqual([]);
    expect(view.patches).toEqual({});
    clickAction(test.frame, 'Expand all (a)');
    expect(test.onToggleAll).toHaveBeenCalledWith(true);
  });

  it('derives the action from the active scope rather than cached expansions', async () => {
    const commit = commits[0].hash;
    const workingExpanded = files.map(file => `working:${file.path}`);
    const view = makeView({
      commits, scope: commit, commitFiles: { [commit]: [files[0]] },
      expanded: workingExpanded,
    });
    const test = await mount(view, { height: 20 });
    clickAction(test.frame, 'Expand all (a)');
    expect(test.onToggleAll).toHaveBeenLastCalledWith(true);

    test.rerender({ ...view, expanded: [...workingExpanded, `${commit}:${files[0].path}`] });
    await vi.waitFor(() => expect(test.frame).toContain('Collapse all (z)'));
    clickAction(test.frame, 'Collapse all (z)');
    expect(test.onToggleAll).toHaveBeenLastCalledWith(false);

    test.rerender({ ...view, scope: 'working', expanded: [`${commit}:${files[0].path}`] });
    await vi.waitFor(() => expect(test.frame).toContain('Expand all (a)'));
    clickAction(test.frame, 'Expand all (a)');
    expect(vi.mocked(test.onToggleAll).mock.calls).toEqual([[true], [false], [true]]);
  });

  it.each<[string, Partial<DiffViewState>]>([
    ['empty working tree', { files: [] }],
    ['loading working tree', { files: null, commits: [] }],
    ['legacy diff', { files: null, content: '+legacy line' }],
    ['empty commit', { commits, scope: 'aaa1111', commitFiles: { aaa1111: [] } }],
    ['loading commit', { commits, scope: 'aaa1111', commitFiles: { aaa1111: 'loading' } }],
    ['failed commit', { commits, scope: 'aaa1111', commitFiles: { aaa1111: { error: 'Unavailable.' } } }],
  ])('hides the action for %s', async (_name, overrides) => {
    const test = await mount(makeView(overrides), { docked: true });
    expect(test.frame).not.toContain('Expand all (a)');
    expect(test.frame).not.toContain('Collapse all (z)');
    expect(test.frame.split('\n')[0]).toContain('×');
    expect(test.onToggleAll).not.toHaveBeenCalled();
  });

  it('focuses an unfocused docked pane when the header action is clicked', async () => {
    const onFocus = vi.fn();
    const test = await mount(makeView(), { docked: true, focused: false, onFocus });
    key('a');
    key('z');
    expect(test.onToggleAll).not.toHaveBeenCalled();
    clickAction(test.frame, 'Expand all (a)');
    expect(onFocus).toHaveBeenCalledOnce();
    expect(vi.mocked(test.onToggleAll).mock.calls).toEqual([[true]]);
    expect(test.onClose).not.toHaveBeenCalled();
  });

  it('keeps a/z available alongside the visible action', async () => {
    const test = await mount(makeView());
    key('a');
    key('z');
    expect(vi.mocked(test.onToggleAll).mock.calls).toEqual([[true], [false]]);
  });

  it('returns to file controls when clicked from the history section', async () => {
    const test = await mount(makeView({ commits }), { height: 20 });
    key('tab');
    await vi.waitFor(() => expect(test.frame).toContain('Enter show'));
    clickAction(test.frame, 'Expand all (a)');
    await vi.waitFor(() => expect(test.frame).toContain('Enter expand'));
    key('z');
    expect(vi.mocked(test.onToggleAll).mock.calls).toEqual([[true], [false]]);
    expect(test.onSelectCommit).not.toHaveBeenCalled();
    expect(test.onShowWorkingTree).not.toHaveBeenCalled();
  });
});

describe('Git history list', () => {
  it.each([false, true])('keeps empty-commit status separate from file counts (docked=%s)', async docked => {
    const test = await mount(makeView({
      commits, scope: commits[0].hash, commitFiles: { [commits[0].hash]: [] },
    }), { docked, width: 84, height: 20 });
    expect(test.frame).toContain('aaa1111 · Add parser');
    expect(test.frame).toContain('0 files');
    expect(test.frame.match(/No files changed in this commit\./g)).toHaveLength(1);
    expect(test.frame).not.toContain('No changes detected.');
  });

  it('renders commits below the file list and selects with the keyboard', async () => {
    const test = await mount(makeView({ commits }));
    expect(test.frame).toContain('History');
    expect(test.frame).toContain('2 commits');
    expect(test.frame).toContain('aaa1111');
    expect(test.frame).toContain('Add parser');
    expect(test.frame).toContain('Initial import');
    expect(test.frame).toContain('main');

    const historyLine = test.frame.split('\n').findIndex(row => row.includes('▾ History'));
    expect(historyLine).toBeGreaterThan(0);
    expect(test.frame.split('\n')[historyLine - 1]).toContain('─');

    key('tab');
    await vi.waitFor(() => expect(test.frame).toContain('Enter show'));
    key('return');
    expect(test.onShowWorkingTree).toHaveBeenCalledOnce();
    key('down');
    await tick();
    key('return');
    expect(test.onSelectCommit).toHaveBeenCalledWith('aaa1111');
  });

  it('shows the files of the open commit and returns to the working tree with w', async () => {
    const test = await mount(makeView({
      commits,
      scope: commits[0].hash,
      commitFiles: { [commits[0].hash]: [files[1]] },
    }));
    expect(test.frame).toContain('aaa1111 · Add parser');
    expect(test.frame).toContain('src/new.ts');
    expect(test.frame).not.toContain('old/gone.ts');

    key('w');
    expect(test.onShowWorkingTree).toHaveBeenCalledOnce();
  });

  it('reports commit file loading and errors above the history', async () => {
    const test = await mount(makeView({
      commits,
      scope: commits[0].hash,
      commitFiles: { [commits[0].hash]: 'loading' },
    }));
    expect(test.frame).toContain('Loading commit…');

    test.rerender(makeView({
      commits,
      scope: commits[0].hash,
      commitFiles: { [commits[0].hash]: { error: 'Commit is unavailable.' } },
    }));
    await vi.waitFor(() => expect(test.frame).toContain('Commit is unavailable.'));
  });

  it('keeps Escape inside the history section before leaving a docked pane', async () => {
    const test = await mount(makeView({ commits }), { docked: true, focused: true });
    key('tab');
    await vi.waitFor(() => expect(test.frame).toContain('Enter show'));
    key('escape');
    expect(test.onBlur).not.toHaveBeenCalled();
    await tick();
    key('escape');
    expect(test.onBlur).toHaveBeenCalledOnce();
  });

  it('opens a commit with a mouse click on its history row', async () => {
    const test = await mount(makeView({ commits }));
    const line = test.frame.split('\n').findIndex(row => row.includes('Initial import'));
    expect(line).toBeGreaterThanOrEqual(0);
    key('mouseclick', { sequence: `\x1b[<0;4;${line + 1}M` });
    expect(test.onSelectCommit).toHaveBeenCalledWith('bbb2222');
  });

  it('returns to the working tree by clicking its history row', async () => {
    const test = await mount(makeView({
      commits,
      scope: commits[0].hash,
      commitFiles: { [commits[0].hash]: [files[0]] },
    }));
    const lines = test.frame.split('\n');
    const line = lines.findIndex(row => row.includes('Working tree'));
    expect(line).toBeGreaterThanOrEqual(0);
    const x = lines[line].indexOf('Working tree') + 2;
    key('mouseclick', { sequence: `\x1b[<0;${x};${line + 1}M` });
    expect(test.onShowWorkingTree).toHaveBeenCalledOnce();
  });

  it('draws merge lanes and closes them at the common ancestor', async () => {
    const test = await mount(makeView({ commits: mergeCommits }), { width: 64, height: 20 });
    expect(test.frame).toContain('⧲─╮');
    expect(test.frame).toContain('│ ⧳');
    expect(test.frame).toContain('⧳─╯');
    expect(test.frame).toContain('Merge branch');
    expect(test.frame).toContain('Base');
  });

  it('collapses the history to a bottom bar and restores it with h', async () => {
    const test = await mount(makeView({ commits }), { width: 64, height: 20 });
    expect(test.frame).toContain('▾ History');
    expect(test.frame).toContain('Initial import');

    key('h');
    await vi.waitFor(() => expect(test.frame).toContain('▸ History'));
    expect(test.frame).not.toContain('Initial import');
    expect(test.frame).toContain('Working tree');

    key('h');
    await vi.waitFor(() => expect(test.frame).toContain('▾ History'));
    expect(test.frame).toContain('Initial import');
  });

  it('expands a collapsed history from its bottom bar or with Tab', async () => {
    const test = await mount(makeView({ commits }), { width: 64, height: 20 });
    key('h');
    await vi.waitFor(() => expect(test.frame).toContain('▸ History'));

    const line = test.frame.split('\n').findIndex(row => row.includes('▸ History'));
    expect(line).toBeGreaterThanOrEqual(0);
    key('mouseclick', { sequence: `\x1b[<0;6;${line + 1}M` });
    await vi.waitFor(() => expect(test.frame).toContain('▾ History'));
    expect(test.frame).toContain('Initial import');

    key('h');
    await vi.waitFor(() => expect(test.frame).toContain('▸ History'));
    key('tab');
    await vi.waitFor(() => expect(test.frame).toContain('Enter show'));
    expect(test.frame).toContain('Initial import');
  });

  it('gives the freed history height back to the file list when collapsed', async () => {
    const manyFiles = Array.from({ length: 20 }, (_, index) => ({
      path: `f${index}.ts`, status: 'M' as const, additions: 1, deletions: 0, binary: false,
    }));
    const test = await mount(makeView({ commits, files: manyFiles }), {
      width: 64, height: 12,
    });
    expect(test.frame).not.toContain('f6.ts');

    key('h');
    await vi.waitFor(() => expect(test.frame).toContain('▸ History'));
    expect(test.frame).toContain('f6.ts');
  });

  it('collapses the history by clicking its title row', async () => {
    const test = await mount(makeView({ commits }), { width: 64, height: 20 });
    const line = test.frame.split('\n').findIndex(row => row.includes('▾ History'));
    expect(line).toBeGreaterThanOrEqual(0);
    key('mouseclick', { sequence: `\x1b[<0;6;${line + 1}M` });
    await vi.waitFor(() => expect(test.frame).toContain('▸ History'));
    expect(test.frame).not.toContain('Initial import');
  });

  it('keeps the working tree row at the top of a full docked history', async () => {
    const many: DiffCommit[] = Array.from({ length: 100 }, (_, index) => ({
      hash: `c${String(index).padStart(7, '0')}`,
      shortHash: `c${String(index).padStart(7, '0')}`,
      parents: [],
      author: 'Ada',
      authorTime: 1_700_000_000,
      subject: `Commit ${index} ${'x'.repeat(80)}`,
      refs: index === 0 ? 'HEAD -> main' : '',
    }));
    const test = await mount(makeView({ commits: many }), { width: 140, height: 43 });
    const lines = test.frame.split('\n');
    const history = lines.findIndex(line => line.includes('History · 100 commits'));
    expect(history).toBeGreaterThanOrEqual(0);
    expect(lines[history + 1]).toContain('Working tree');
    expect(lines[history + 2]).toContain('Commit 0');
  });
});
