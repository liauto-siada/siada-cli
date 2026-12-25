import React from 'react';
import { PassThrough } from 'node:stream';
import { stripVTControlCharacters } from 'node:util';
import { render } from '@jrichman/ink';
import { afterEach, describe, expect, it, vi } from 'vitest';
import type { Key } from '../src/hooks/useKeypress.js';
import type { DiffCommit, DiffViewState } from '../src/hooks/useAcp/types.js';

const handlers = new Set<(key: Key) => void>();
const clipboard = vi.hoisted(() => ({ copy: vi.fn().mockResolvedValue('native') }));
vi.mock('../src/utils/clipboard.js', async importOriginal => ({
  ...await importOriginal<typeof import('../src/utils/clipboard.js')>(),
  copySelectionToClipboard: clipboard.copy,
}));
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
  clipboard.copy.mockReset().mockResolvedValue('native');
});

function key(name: string, extra: Partial<Key> = {}) {
  const isCollapsed = app ? app.getSelection().isCollapsed : true;
  if (!isCollapsed) {
    const rightCopy = name === 'mouseright' && !extra.ctrl && !extra.cmd && !extra.alt && !extra.shift;
    if ((((extra.ctrl || extra.cmd) && name === 'c') || rightCopy)) {
      name = 'selectioncopy';
    } else if (name === 'escape') {
      name = 'selectionclear';
    }
  }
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
  const stdout = Object.assign(new PassThrough(), { columns: width, rows: height + 3 });
  const component = (next: DiffViewState = view, override: { docked?: boolean; focused?: boolean; width?: number } = {}) =>
    <GitDiffView view={next} width={override.width ?? width} height={height} onClose={onClose}
      onToggleFile={onToggleFile} onToggleAll={onToggleAll}
      onSelectCommit={onSelectCommit} onShowWorkingTree={onShowWorkingTree}
      docked={override.docked ?? options.docked} focused={override.focused ?? options.focused}
      onFocus={onFocus} onBlur={onBlur} />;
  app = render(component(), {
    stdout,
    stdin: new PassThrough(), patchConsole: false, exitOnCtrlC: false, maxFps: 0,
    onRender: ({ output }) => { frame = stripVTControlCharacters(output); },
  });
  await vi.waitFor(() => expect(frame).toContain('Diff ·'));
  return {
    onClose, onFocus, onBlur, onToggleFile, onToggleAll, onSelectCommit, onShowWorkingTree,
    component,
    rerender: (next: DiffViewState, override?: { docked?: boolean; focused?: boolean; width?: number }) => {
      if (override?.width !== undefined) stdout.columns = override.width;
      app!.rerender(component(next, override));
    },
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

  it('collapses history by default and expands commits below the file list for keyboard selection', async () => {
    const test = await mount(makeView({ commits }));
    expect(test.frame).toContain('▸ History');
    expect(test.frame).toContain('2 commits');
    expect(test.frame).toContain('h show');
    expect(test.frame).not.toContain('aaa1111');
    expect(test.frame).not.toContain('Initial import');

    key('tab');
    await vi.waitFor(() => expect(test.frame).toContain('▾ History'));
    expect(test.frame).toContain('aaa1111');
    expect(test.frame).toContain('Add parser');
    expect(test.frame).toContain('Initial import');
    expect(test.frame).toContain('main');
    expect(test.frame).toContain('Enter show');

    const historyLine = test.frame.split('\n').findIndex(row => row.includes('▾ History'));
    expect(historyLine).toBeGreaterThan(0);
    expect(test.frame.split('\n')[historyLine - 1]).toContain('─');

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
    await vi.waitFor(() => expect(test.frame).toContain('Enter expand'));
    key('escape');
    expect(test.onBlur).toHaveBeenCalledOnce();
  });

  it('opens a commit with a mouse click on its history row', async () => {
    const test = await mount(makeView({ commits }));
    key('h');
    await vi.waitFor(() => expect(test.frame).toContain('Initial import'));
    const line = test.frame.split('\n').findIndex(row => row.includes('Initial import'));
    expect(line).toBeGreaterThanOrEqual(0);
    key('mouseclick', { sequence: `\x1b[<0;4;${line + 1}M` });
    key('mouserelease', { sequence: `\x1b[<0;4;${line + 1}m` });
    expect(test.onSelectCommit).toHaveBeenCalledWith('bbb2222');
  });

  it('returns to the working tree by clicking its history row', async () => {
    const test = await mount(makeView({
      commits,
      scope: commits[0].hash,
      commitFiles: { [commits[0].hash]: [files[0]] },
    }));
    key('h');
    await vi.waitFor(() => expect(test.frame).toContain('▾ History'));
    const lines = test.frame.split('\n');
    const line = lines.findIndex(row => row.includes('Working tree'));
    expect(line).toBeGreaterThanOrEqual(0);
    const x = lines[line].indexOf('Working tree') + 2;
    key('mouseclick', { sequence: `\x1b[<0;${x};${line + 1}M` });
    key('mouserelease', { sequence: `\x1b[<0;${x};${line + 1}m` });
    expect(test.onShowWorkingTree).toHaveBeenCalledOnce();
  });

  it('draws merge lanes and closes them at the common ancestor', async () => {
    const test = await mount(makeView({ commits: mergeCommits }), { width: 64, height: 20 });
    key('h');
    await vi.waitFor(() => expect(test.frame).toContain('Merge branch'));
    expect(test.frame).toContain('⧲─╮');
    expect(test.frame).toContain('│ ⧳');
    expect(test.frame).toContain('⧳─╯');
    expect(test.frame).toContain('Base');
  });

  it('expands the collapsed history and collapses it back with h', async () => {
    const test = await mount(makeView({ commits }), { width: 64, height: 20 });
    expect(test.frame).toContain('▸ History');
    expect(test.frame).not.toContain('Initial import');
    expect(test.frame).toContain('Working tree');

    key('h');
    await vi.waitFor(() => expect(test.frame).toContain('▾ History'));
    expect(test.frame).toContain('Initial import');

    key('h');
    await vi.waitFor(() => expect(test.frame).toContain('▸ History'));
    expect(test.frame).not.toContain('Initial import');
  });

  it('expands a collapsed history from its bottom bar or with Tab', async () => {
    const test = await mount(makeView({ commits }), { width: 64, height: 20 });
    expect(test.frame).toContain('▸ History');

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
    expect(test.frame).toContain('▸ History');
    expect(test.frame).toContain('f6.ts');

    key('h');
    await vi.waitFor(() => expect(test.frame).toContain('▾ History'));
    expect(test.frame).not.toContain('f6.ts');

    key('h');
    await vi.waitFor(() => expect(test.frame).toContain('▸ History'));
    expect(test.frame).toContain('f6.ts');
  });

  it('collapses the history by clicking its title row', async () => {
    const test = await mount(makeView({ commits }), { width: 64, height: 20 });
    key('h');
    await vi.waitFor(() => expect(test.frame).toContain('▾ History'));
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
    key('h');
    await vi.waitFor(() => expect(test.frame).toContain('Commit 0'));
    const lines = test.frame.split('\n');
    const history = lines.findIndex(line => line.includes('▾ History · 100 commits'));
    expect(history).toBeGreaterThanOrEqual(0);
    expect(lines[history + 1]).toContain('Working tree');
    expect(lines[history + 2]).toContain('Commit 0');
  });
});

describe('Git diff mouse selection and copy', () => {
  const locate = (frame: string, needle: string) => {
    const lines = frame.split('\n');
    const row = lines.findIndex(line => line.includes(needle));
    expect(row, frame).toBeGreaterThanOrEqual(0);
    const col = stringWidth(lines[row].slice(0, lines[row].indexOf(needle)));
    return { x: col + 1, y: row + 1 };
  };

  const waitSelection = () => new Promise(resolve => setTimeout(resolve, 40));

  it('selects and copies patch lines by dragging without toggling files', async () => {
    const test = await mount(makeView({
      files: [files[0]],
      expanded: ['working:src/a.ts'],
      patches: {
        'working:src/a.ts': {
          loading: false,
          error: false,
          content: '@@ -1,2 +1,2 @@\n-const alpha = 1;\n+const beta = 2;',
        },
      },
    }), { docked: true, focused: true, width: 64, height: 12 });

    const start = locate(test.frame, 'alpha');
    key('mouseclick', { sequence: `\x1b[<0;${start.x};${start.y}M` });
    key('mousemove', { sequence: `\x1b[<32;${start.x + 5};${start.y}M` });
    await waitSelection();
    expect(app!.getSelection().isCollapsed).toBe(false);
    expect(app!.getSelection().textRanges?.size).toBe(1);
    key('mouserelease', { sequence: `\x1b[<0;${start.x + 5};${start.y}m` });
    await waitSelection();

    expect(clipboard.copy).toHaveBeenCalledTimes(1);
    expect(clipboard.copy.mock.calls[0][0]).toBe('alpha');
    expect(test.onToggleFile).not.toHaveBeenCalled();

    // Multi-line drag copies across lines without the 2-space visual indent.
    clipboard.copy.mockClear();
    const line1 = locate(test.frame, '-const alpha = 1;');
    const line2 = locate(test.frame, '+const beta = 2;');
    key('mouseclick', { sequence: `\x1b[<0;${line1.x + 1};${line1.y}M` });
    key('mousemove', { sequence: `\x1b[<32;${line2.x + 11};${line2.y}M` });
    await waitSelection();
    key('mouserelease', { sequence: `\x1b[<0;${line2.x + 11};${line2.y}m` });
    await waitSelection();

    expect(clipboard.copy).toHaveBeenCalledTimes(1);
    expect(clipboard.copy.mock.calls[0][0]).toBe('const alpha = 1;\n+const beta');
  });

  it('supports backward drag, double-click word, and triple-click full line copy (including truncated tail)', async () => {
    const longLine = `+const prefixValue = "middle_${'x'.repeat(80)}_TAIL_END";`;
    const test = await mount(makeView({
      files: [files[0]],
      expanded: ['working:src/a.ts'],
      patches: {
        'working:src/a.ts': {
          loading: false,
          error: false,
          content: `@@ -1 +1 @@\n${longLine}`,
        },
      },
    }), { docked: true, focused: true, width: 48, height: 10 });

    // Backward drag on "prefixValue"
    const word = locate(test.frame, 'prefixValue');
    key('mouseclick', { sequence: `\x1b[<0;${word.x + 6};${word.y}M` });
    key('mousemove', { sequence: `\x1b[<32;${word.x};${word.y}M` });
    await waitSelection();
    key('mouserelease', { sequence: `\x1b[<0;${word.x};${word.y}m` });
    await waitSelection();
    expect(clipboard.copy.mock.calls.at(-1)?.[0]).toBe('prefix');

    // Double-click word, then triple-click full logical line (including off-screen tail)
    clipboard.copy.mockClear();
    key('mouseclick', { sequence: `\x1b[<0;${word.x + 2};${word.y}M` });
    key('mouserelease', { sequence: `\x1b[<0;${word.x + 2};${word.y}m` });
    await tick();
    key('mouseclick', { sequence: `\x1b[<0;${word.x + 2};${word.y}M` });
    key('mouserelease', { sequence: `\x1b[<0;${word.x + 2};${word.y}m` });
    await waitSelection();
    expect(clipboard.copy.mock.calls.at(-1)?.[0]).toBe('prefixValue');

    key('mouseclick', { sequence: `\x1b[<0;${word.x + 2};${word.y}M` });
    key('mouserelease', { sequence: `\x1b[<0;${word.x + 2};${word.y}m` });
    await waitSelection();
    expect(clipboard.copy.mock.calls.at(-1)?.[0]).toBe(longLine);
  });

  it('copies the right slice after scrolling horizontally', async () => {
    const longLine = `+HEAD_PART_${'a'.repeat(40)}_SCROLL_TARGET_END`;
    const test = await mount(makeView({
      files: [files[0]],
      expanded: ['working:src/a.ts'],
      patches: {
        'working:src/a.ts': {
          loading: false,
          error: false,
          content: `@@ -1 +1 @@\n${longLine}`,
        },
      },
    }), { docked: true, focused: true, width: 48, height: 10 });

    for (let i = 0; i < 4; i++) key('right', { shift: true });
    await vi.waitFor(() => expect(test.frame).toContain('SCROLL_TARGET'));

    const target = locate(test.frame, 'SCROLL_TARGET');
    key('mouseclick', { sequence: `\x1b[<0;${target.x};${target.y}M` });
    key('mousemove', { sequence: `\x1b[<32;${target.x + 13};${target.y}M` });
    await waitSelection();
    key('mouserelease', { sequence: `\x1b[<0;${target.x + 13};${target.y}m` });
    await waitSelection();

    expect(clipboard.copy.mock.calls.at(-1)?.[0]).toBe('SCROLL_TARGET');
  });

  it('clears selection on Esc and copies/clears on Ctrl+C or right-click without closing the pane', async () => {
    const test = await mount(makeView({
      files: [files[0]],
      expanded: ['working:src/a.ts'],
      patches: {
        'working:src/a.ts': {
          loading: false,
          error: false,
          content: '@@ -1 +1 @@\n+copyableToken',
        },
      },
    }), { docked: true, focused: true, width: 64, height: 10 });

    const tok = locate(test.frame, 'copyableToken');
    key('mouseclick', { sequence: `\x1b[<0;${tok.x};${tok.y}M` });
    key('mousemove', { sequence: `\x1b[<32;${tok.x + 13};${tok.y}M` });
    await waitSelection();
    key('mouserelease', { sequence: `\x1b[<0;${tok.x + 13};${tok.y}m` });
    await waitSelection();
    expect(app!.getSelection().isCollapsed).toBe(false);

    // Esc clears selection without blurring or closing
    key('escape');
    await tick();
    expect(app!.getSelection().isCollapsed).toBe(true);
    expect(test.onBlur).not.toHaveBeenCalled();
    expect(test.onClose).not.toHaveBeenCalled();

    // Select again and press Ctrl+C -> keeps clipboard content and clears selection without blurring
    clipboard.copy.mockClear();
    key('mouseclick', { sequence: `\x1b[<0;${tok.x + 1};${tok.y}M` });
    key('mousemove', { sequence: `\x1b[<32;${tok.x + 9};${tok.y}M` });
    await waitSelection();
    key('mouserelease', { sequence: `\x1b[<0;${tok.x + 9};${tok.y}m` });
    await waitSelection();
    expect(clipboard.copy.mock.calls.at(-1)?.[0]).toBe('opyableT');
    key('c', { ctrl: true });
    await waitSelection();
    expect(app!.getSelection().isCollapsed).toBe(true);
    expect(test.onBlur).not.toHaveBeenCalled();

    // Retry via Ctrl+C when initial native copy on release failed
    clipboard.copy.mockClear();
    clipboard.copy.mockResolvedValueOnce('failed');
    key('mouseclick', { sequence: `\x1b[<0;${tok.x};${tok.y}M` });
    key('mousemove', { sequence: `\x1b[<32;${tok.x + 8};${tok.y}M` });
    await waitSelection();
    key('mouserelease', { sequence: `\x1b[<0;${tok.x + 8};${tok.y}m` });
    await waitSelection();
    expect(app!.getSelection().isCollapsed).toBe(false);
    key('c', { ctrl: true });
    await waitSelection();
    expect(clipboard.copy).toHaveBeenCalledTimes(2);
    expect(app!.getSelection().isCollapsed).toBe(true);

    // Right-click copies/clears selection when inside pane
    clipboard.copy.mockClear();
    clipboard.copy.mockResolvedValueOnce('failed');
    key('mouseclick', { sequence: `\x1b[<0;${tok.x + 2};${tok.y}M` });
    key('mousemove', { sequence: `\x1b[<32;${tok.x + 8};${tok.y}M` });
    await waitSelection();
    key('mouserelease', { sequence: `\x1b[<0;${tok.x + 8};${tok.y}m` });
    await waitSelection();
    key('mouseright', { sequence: `\x1b[<2;${tok.x + 2};${tok.y}M` });
    await waitSelection();
    expect(clipboard.copy).toHaveBeenCalledTimes(2);
    expect(app!.getSelection().isCollapsed).toBe(true);
  });

  it('focuses an unfocused docked pane and starts selection in one drag', async () => {
    const test = await mount(makeView({
      files: [files[0]],
      expanded: ['working:src/a.ts'],
      patches: {
        'working:src/a.ts': {
          loading: false,
          error: false,
          content: '@@ -1 +1 @@\n+focusDragText',
        },
      },
    }), { docked: true, focused: false, width: 64, height: 10 });

    const tok = locate(test.frame, 'focusDragText');
    key('mouseclick', { sequence: `\x1b[<0;${tok.x};${tok.y}M` });
    expect(test.onFocus).toHaveBeenCalledOnce();
    key('mousemove', { sequence: `\x1b[<32;${tok.x + 9};${tok.y}M` });
    await waitSelection();
    key('mouserelease', { sequence: `\x1b[<0;${tok.x + 9};${tok.y}m` });
    await waitSelection();
    expect(clipboard.copy).toHaveBeenCalledWith('focusDrag', expect.anything(), expect.anything());
  });

  it('does not toggle a file row when dragging across it, and still toggles on plain click', async () => {
    const test = await mount(makeView(), { docked: true, focused: true, width: 64, height: 10 });
    const filePos = locate(test.frame, 'src/a.ts');
    key('mouseclick', { sequence: `\x1b[<0;${filePos.x};${filePos.y}M` });
    key('mousemove', { sequence: `\x1b[<32;${filePos.x + 5};${filePos.y}M` });
    await waitSelection();
    key('mouserelease', { sequence: `\x1b[<0;${filePos.x + 5};${filePos.y}m` });
    await waitSelection();
    expect(test.onToggleFile).not.toHaveBeenCalled();
    expect(clipboard.copy.mock.calls.at(-1)?.[0]).toBe('src/a');

    // Plain click without movement still toggles
    key('mouseclick', { sequence: `\x1b[<0;${filePos.x};${filePos.y}M` });
    key('mouserelease', { sequence: `\x1b[<0;${filePos.x};${filePos.y}m` });
    expect(test.onToggleFile).toHaveBeenCalledWith('src/a.ts');
  });

  it('supports drag selection and copy in legacy raw diff mode', async () => {
    const test = await mount(makeView({
      files: null,
      content: 'diff --git a/a.txt b/a.txt\n@@ -1 +1 @@\n-legacyOld\n+legacyNew',
    }), { docked: false, width: 64, height: 10 });

    const tok = locate(test.frame, 'legacyNew');
    key('mouseclick', { sequence: `\x1b[<0;${tok.x};${tok.y}M` });
    key('mousemove', { sequence: `\x1b[<32;${tok.x + 9};${tok.y}M` });
    await waitSelection();
    key('mouserelease', { sequence: `\x1b[<0;${tok.x + 9};${tok.y}m` });
    await waitSelection();
    expect(clipboard.copy.mock.calls.at(-1)?.[0]).toBe('legacyNew');
  });

  it('clears an active selection when a docked pane loses focus without an outside click', async () => {
    const view = makeView({
      files: [files[0]],
      expanded: ['working:src/a.ts'],
      patches: {
        'working:src/a.ts': {
          loading: false,
          error: false,
          content: '@@ -1 +1 @@\n+blurClearText',
        },
      },
    });
    const test = await mount(view, { docked: true, focused: true, width: 64, height: 10 });

    const tok = locate(test.frame, 'blurClearText');
    key('mouseclick', { sequence: `\x1b[<0;${tok.x};${tok.y}M` });
    key('mousemove', { sequence: `\x1b[<32;${tok.x + 9};${tok.y}M` });
    await waitSelection();
    key('mouserelease', { sequence: `\x1b[<0;${tok.x + 9};${tok.y}m` });
    await waitSelection();
    expect(app!.getSelection().isCollapsed).toBe(false);

    test.rerender(view, { docked: true, focused: false });
    await vi.waitFor(() => expect(app!.getSelection().isCollapsed).toBe(true));
  });

  it('clears cached file row texts when patches load above a file row', async () => {
    const test = await mount(makeView({
      files: [files[0], files[1]],
      expanded: ['working:src/a.ts'],
      patches: {
        'working:src/a.ts': { loading: true, error: false, content: '' },
      },
    }), { docked: true, focused: true, width: 64, height: 12 });

    const fileB = locate(test.frame, 'src/new.ts');
    key('mouseclick', { sequence: `\x1b[<0;${fileB.x};${fileB.y}M` });
    key('mousemove', { sequence: `\x1b[<32;${fileB.x + 5};${fileB.y}M` });
    await waitSelection();
    key('mouserelease', { sequence: `\x1b[<0;${fileB.x + 5};${fileB.y}m` });
    await waitSelection();
    expect(app!.getSelection().isCollapsed).toBe(false);

    // Loading a multi-line patch for src/a.ts shifts src/b.ts downward, invalidating the old row selection.
    test.rerender(makeView({
      files: [files[0], files[1]],
      expanded: ['working:src/a.ts'],
      patches: {
        'working:src/a.ts': { loading: false, error: false, content: '@@ -1 +1 @@\n-old\n+new' },
      },
    }));
    await vi.waitFor(() => expect(app!.getSelection().isCollapsed).toBe(true));
  });

  it('only right-click copies when the pointer is inside the diff body', async () => {
    const test = await mount(makeView({
      files: [files[0]],
      expanded: ['working:src/a.ts'],
      patches: {
        'working:src/a.ts': {
          loading: false,
          error: false,
          content: '@@ -1 +1 @@\n+rightClickBody',
        },
      },
    }), { docked: true, focused: true, width: 64, height: 10 });

    const tok = locate(test.frame, 'rightClickBody');
    clipboard.copy.mockResolvedValueOnce('failed');
    key('mouseclick', { sequence: `\x1b[<0;${tok.x};${tok.y}M` });
    key('mousemove', { sequence: `\x1b[<32;${tok.x + 10};${tok.y}M` });
    await waitSelection();
    key('mouserelease', { sequence: `\x1b[<0;${tok.x + 10};${tok.y}m` });
    await waitSelection();
    expect(clipboard.copy).toHaveBeenCalledTimes(1);

    // Right-click on the title bar (row 1) should not trigger copy/clear.
    key('mouseright', { sequence: '\x1b[<2;4;1M' });
    await waitSelection();
    expect(clipboard.copy).toHaveBeenCalledTimes(1);
    expect(app!.getSelection().isCollapsed).toBe(false);
  });

  it('supports drag selection and copy in expanded git history without switching commits, while plain clicks still switch', async () => {
    const view = makeView({ commits });
    const test = await mount(view, {
      docked: true, focused: true, width: 72, height: 14,
      onSelectCommit: commit => {
        test.rerender({ ...view, scope: commit });
      },
    });
    key('h');
    await vi.waitFor(() => expect(test.frame).toContain('Initial import'));

    // Drag across a commit subject without triggering onSelectCommit
    const parser = locate(test.frame, 'Add parser');
    key('mouseclick', { sequence: `\x1b[<0;${parser.x};${parser.y}M` });
    key('mousemove', { sequence: `\x1b[<32;${parser.x + 10};${parser.y}M` });
    await waitSelection();
    expect(app!.getSelection().isCollapsed).toBe(false);
    expect(app!.getSelection().textRanges?.size).toBe(1);
    key('mouserelease', { sequence: `\x1b[<0;${parser.x + 10};${parser.y}m` });
    await waitSelection();
    expect(clipboard.copy.mock.calls.at(-1)?.[0]).toBe('Add parser');

    // Multi-row drag from Working tree to the second commit omits graph glyphs and alignment padding
    clipboard.copy.mockClear();
    const working = locate(test.frame, 'Working tree');
    const second = locate(test.frame, 'Initial import');
    key('mouseclick', { sequence: `\x1b[<0;${working.x};${working.y}M` });
    key('mousemove', { sequence: `\x1b[<32;${second.x + 7};${second.y}M` });
    await waitSelection();
    key('mouserelease', { sequence: `\x1b[<0;${second.x + 7};${second.y}m` });
    await waitSelection();
    const multiCopied = clipboard.copy.mock.calls.at(-1)?.[0] ?? '';
    expect(multiCopied).toContain('Working tree 4 files');
    expect(multiCopied).toContain('aaa1111 Add parser main');
    expect(multiCopied).toContain('Initial');
    expect(multiCopied).not.toMatch(/[●○│⧲⧳]/);
    expect(multiCopied).not.toMatch(/ {2,}/);
    expect(test.onShowWorkingTree).not.toHaveBeenCalled();

    // Right-click inside history list copies; right-click in body or title bar does not; Esc clears selection without leaving history
    clipboard.copy.mockClear();
    clipboard.copy.mockResolvedValueOnce('failed');
    key('mouseclick', { sequence: `\x1b[<0;${parser.x};${parser.y}M` });
    key('mousemove', { sequence: `\x1b[<32;${parser.x + 6};${parser.y}M` });
    await waitSelection();
    key('mouserelease', { sequence: `\x1b[<0;${parser.x + 6};${parser.y}m` });
    await waitSelection();
    expect(app!.getSelection().isCollapsed).toBe(false);
    key('mouseright', { sequence: '\x1b[<2;4;1M' });
    await waitSelection();
    expect(clipboard.copy).toHaveBeenCalledTimes(1);
    const bodyRow = locate(test.frame, 'src/a.ts');
    key('mouseright', { sequence: `\x1b[<2;${bodyRow.x};${bodyRow.y}M` });
    await waitSelection();
    expect(clipboard.copy).toHaveBeenCalledTimes(1);
    key('mouseright', { sequence: `\x1b[<2;${parser.x + 2};${parser.y}M` });
    await waitSelection();
    expect(clipboard.copy).toHaveBeenCalledTimes(2);
    expect(app!.getSelection().isCollapsed).toBe(true);

    key('mouseclick', { sequence: `\x1b[<0;${parser.x};${parser.y}M` });
    key('mousemove', { sequence: `\x1b[<32;${parser.x + 6};${parser.y}M` });
    await waitSelection();
    key('mouserelease', { sequence: `\x1b[<0;${parser.x + 6};${parser.y}m` });
    await waitSelection();
    expect(app!.getSelection().isCollapsed).toBe(false);
    key('escape');
    await vi.waitFor(() => expect(app!.getSelection().isCollapsed).toBe(true));
    expect(test.frame).toContain('▾ History');
    expect(test.onBlur).not.toHaveBeenCalled();

    // Plain click without movement (even repeated quickly) switches commit cleanly
    const hash = locate(test.frame, 'bbb2222');
    key('mouseclick', { sequence: `\x1b[<0;${hash.x + 2};${hash.y}M` });
    key('mouserelease', { sequence: `\x1b[<0;${hash.x + 2};${hash.y}m` });
    await vi.waitFor(() => expect(test.frame).toContain('Loading commit…'));
  });

  it('updates cached history row texts when pane width crosses the author column threshold', async () => {
    const view = makeView({ commits });
    const test = await mount(view, { docked: true, focused: true, width: 72, height: 14 });
    key('h');
    await vi.waitFor(() => expect(test.frame).toContain('Initial import'));

    const working = locate(test.frame, 'Working tree');
    const second = locate(test.frame, 'Initial import');
    key('mouseclick', { sequence: `\x1b[<0;${working.x};${working.y}M` });
    key('mousemove', { sequence: `\x1b[<32;${second.x + 14};${second.y}M` });
    await waitSelection();
    key('mouserelease', { sequence: `\x1b[<0;${second.x + 14};${second.y}m` });
    await waitSelection();
    expect(clipboard.copy.mock.calls.at(-1)?.[0]).not.toContain('Lin');

    // Resize wider (>= 84): author column appears and cached texts must clear so new selection reflects it
    test.rerender(view, { width: 96 });
    await vi.waitFor(() => expect(test.frame).toContain('Lin ·'));
    clipboard.copy.mockClear();
    const row2 = locate(test.frame, 'Initial import');
    const author = locate(test.frame, 'Lin ·');
    key('mouseclick', { sequence: `\x1b[<0;${row2.x};${row2.y}M` });
    key('mousemove', { sequence: `\x1b[<32;${author.x + 3};${author.y}M` });
    await waitSelection();
    key('mouserelease', { sequence: `\x1b[<0;${author.x + 3};${author.y}m` });
    await waitSelection();
    expect(clipboard.copy.mock.calls.at(-1)?.[0]).toBe('Initial import Lin');
  });

  it('keeps upward history edge drag off sticky Working tree while scrolled and preserves Shift+Click across scroll', async () => {
    const manyCommits = Array.from({ length: 12 }, (_, index) => ({
      hash: `c${String(index).padStart(6, '0')}`,
      shortHash: `c${String(index).padStart(6, '0')}`,
      parents: index < 11 ? [`c${String(index + 1).padStart(6, '0')}`] : [],
      author: 'Ada',
      authorTime: 1_700_000_000,
      subject: `Commit item ${index}`,
      refs: '',
    }));
    const test = await mount(makeView({ commits: manyCommits }), { docked: true, focused: true, width: 96, height: 18 });
    key('h');
    await vi.waitFor(() => expect(test.frame).toContain('Commit item 0'));

    // Scroll history down so Commit item 0..2 are above the visible window
    const item0 = locate(test.frame, 'Commit item 0');
    key('wheeldown', { sequence: `\x1b[<65;${item0.x};${item0.y}M` });
    await vi.waitFor(() => expect(test.frame).toContain('Commit item 6'));

    // Drag on a visible commit at the bottom, scroll up so it leaves the viewport, Shift+Click an upper commit, then scroll back
    const visibleBottom = locate(test.frame, 'Commit item 6');
    key('mouseclick', { sequence: `\x1b[<0;${visibleBottom.x};${visibleBottom.y}M` });
    key('mousemove', { sequence: `\x1b[<32;${visibleBottom.x + 6};${visibleBottom.y}M` });
    await waitSelection();
    key('mouserelease', { sequence: `\x1b[<0;${visibleBottom.x + 6};${visibleBottom.y}m` });
    await waitSelection();
    expect(app!.getSelection().isCollapsed).toBe(false);

    key('wheelup', { sequence: `\x1b[<64;${visibleBottom.x};${visibleBottom.y}M` });
    await vi.waitFor(() => expect(test.frame).toContain('Commit item 0'));
    const topCommit = locate(test.frame, 'Commit item 0');
    clipboard.copy.mockClear();
    key('mouseclick', { shift: true, sequence: `\x1b[<0;${topCommit.x};${topCommit.y}M` });
    key('mouserelease', { shift: true, sequence: `\x1b[<0;${topCommit.x};${topCommit.y}m` });
    await waitSelection();
    const copiedAcrossScroll = clipboard.copy.mock.calls.at(-1)?.[0] ?? '';
    expect(copiedAcrossScroll).toContain('Commit item 0 Ada ·');
    expect(copiedAcrossScroll).toContain('Commit item 5 Ada ·');
    expect(copiedAcrossScroll).toContain('Commit');
    expect(copiedAcrossScroll).not.toMatch(/ {2,}/);

    // Scroll back down so Commit item 6 remounts: matchesSource must keep the selection valid
    key('wheeldown', { sequence: `\x1b[<65;${topCommit.x};${topCommit.y}M` });
    await vi.waitFor(() => expect(test.frame).toContain('Commit item 6'));
    expect(app!.getSelection().isCollapsed).toBe(false);

    // Drag from a scrolled commit up onto the sticky Working tree row: while historyOffset > 0, selection must not jump to Working tree
    key('escape');
    await vi.waitFor(() => expect(app!.getSelection().isCollapsed).toBe(true));
    key('wheeldown', { sequence: `\x1b[<65;${topCommit.x};${topCommit.y}M` });
    await vi.waitFor(() => expect(test.frame).toContain('Commit item 9'));

    const startCommit = locate(test.frame, 'Commit item 8');
    const stickyWorking = locate(test.frame, 'Working tree');
    clipboard.copy.mockClear();
    key('mouseclick', { sequence: `\x1b[<0;${startCommit.x};${startCommit.y}M` });
    key('mousemove', { sequence: `\x1b[<32;${stickyWorking.x};${stickyWorking.y}M` });
    await waitSelection();
    key('mouserelease', { sequence: `\x1b[<0;${stickyWorking.x};${stickyWorking.y}m` });
    await waitSelection();
    const copiedUpward = clipboard.copy.mock.calls.at(-1)?.[0] ?? '';
    expect(copiedUpward).toContain('c000008');
    expect(copiedUpward).toContain('Commit item 6');
    expect(copiedUpward).not.toContain('Working tree');
    expect(copiedUpward).not.toContain('Commit item 0');
  });
});
