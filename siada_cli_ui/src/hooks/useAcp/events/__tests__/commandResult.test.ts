import { describe, it, expect } from 'vitest';
import type { Message } from '../../../../types/index.js';
import { appendCommandResult, resolveCommitFilesResult, resolveDiffFileResult, resolveDiffRefreshResult, resolveDiffResult } from '../commandResult.js';
import type { DiffViewState } from '../../types.js';

describe('independent command results', () => {
  it('preserves the active answer object and streaming metadata', () => {
    const answer: Message = {
      id: 'answer', type: 'agent', content: 'unfinished answer', author: 'Siada', timestamp: '',
      metadata: { subtype: 'answer', isStreaming: true, streamEnd: false },
    };
    const result = appendCommandResult([answer], {
      commandId: 'q1', command: 'status', content: 'Model: synthetic',
    });
    expect(result[0]).toBe(answer);
    expect(result[0].metadata?.streamEnd).toBe(false);
    expect(result[1].metadata?.subtype).toBe('slash_command_result');
    expect(result[1].content).toBe('Model: synthetic');
  });

  it('deduplicates by command id and keeps errors out of the model stream', () => {
    const data = { commandId: 'q1', command: 'status', content: 'synthetic failure', error: true };
    const once = appendCommandResult([], data);
    expect(once[0].type).toBe('error');
    expect(appendCommandResult(once, data)).toBe(once);
  });
});

describe('independent diff results', () => {
  const pending: DiffViewState = {
    requestId: 'diff-request', workingDir: '/synthetic/project', content: null,
    files: null, patches: {}, expanded: [], error: false,
    commits: null, scope: 'working', commitFiles: {},
  };
  const result = {
    commandId: 'diff-command', requestId: pending.requestId, command: 'diff', content: '+new line',
  };

  it.each(['+new line', ''])('accepts complete output, including an empty diff: %j', content => {
    const view = resolveDiffResult(pending, { ...result, content });
    expect(view).toMatchObject({ ...pending, content });
    expect(pending.content).toBeNull();
  });

  it('shows query errors locally', () => {
    expect(resolveDiffResult(pending, { ...result, content: 'Not inside a Git repository.', error: true }))
      .toMatchObject({ content: 'Not inside a Git repository.', error: true });
  });

  it('accepts the changed-file summary and resets per-file expansion', () => {
    const files = [
      { path: 'a.txt', status: 'M' as const, additions: 1, deletions: 0, binary: false },
      { path: 'bin.dat', status: 'M' as const, additions: 0, deletions: 0, binary: true },
    ];
    const view = resolveDiffResult(pending, { ...result, content: '', files });
    expect(view).toMatchObject({ files, content: null, patches: {}, expanded: [], error: false });
  });

  it('ignores closed, superseded, duplicate, and malformed replies', () => {
    expect(resolveDiffResult(null, result)).toBeNull();
    expect(resolveDiffResult(pending, { ...result, requestId: 'older-request' })).toBe(pending);
    expect(resolveDiffResult(pending, { ...result, requestId: undefined })).toBe(pending);
    const completed = resolveDiffResult(pending, result);
    expect(resolveDiffResult(completed, { ...result, content: 'duplicate' })).toBe(completed);
    expect(resolveDiffResult(pending, { ...result, content: null } as any)).toBe(pending);
  });

  it('keeps diff output out of the main conversation and preserves active streaming', () => {
    const answer: Message = {
      id: 'answer', type: 'agent', content: 'unfinished answer', author: 'Siada', timestamp: '',
      metadata: { subtype: 'answer', isStreaming: true, streamEnd: false },
    };
    const messages = [answer];
    expect(appendCommandResult(messages, result)).toBe(messages);
    expect(answer.metadata?.isStreaming).toBe(true);
    expect(answer.metadata?.streamEnd).toBe(false);
  });
});

describe('lazily loaded diff file patches', () => {
  const file = { path: 'src/a.ts', status: 'M' as const, additions: 2, deletions: 1, binary: false };
  const listed: DiffViewState = {
    requestId: 'diff-request', workingDir: '/synthetic/project', content: null,
    files: [file], patches: { 'working:src/a.ts': { loading: true, content: '', error: false } },
    expanded: ['working:src/a.ts'], error: false,
    commits: null, scope: 'working', commitFiles: {},
  };
  const patch = { requestId: listed.requestId, path: 'src/a.ts', content: '+one\n−two' };

  it('fills an expanded file and ignores collapsed, stale, or malformed replies', () => {
    const view = resolveDiffFileResult(listed, patch);
    expect(view?.patches['working:src/a.ts'])
      .toEqual({ loading: false, content: '+one\n−two', error: false });
    expect(listed.patches['working:src/a.ts'].loading).toBe(true);

    const collapsed = { ...listed, expanded: [] };
    expect(resolveDiffFileResult(collapsed, patch)).toBe(collapsed);
    expect(resolveDiffFileResult(listed, { ...patch, requestId: 'older' })).toBe(listed);
    expect(resolveDiffFileResult(null, patch)).toBeNull();
    expect(resolveDiffFileResult({ ...listed, files: null }, patch)).toEqual({ ...listed, files: null });
  });

  it('surfaces per-file read failures inside the pane', () => {
    const view = resolveDiffFileResult(listed, {
      ...patch, content: 'Git diff is too large to display.', error: true,
    });
    expect(view?.patches['working:src/a.ts']).toEqual({
      loading: false, content: 'Git diff is too large to display.', error: true,
    });
  });

  it('keys commit patches by scope and leaves the working tree patch alone', () => {
    const commit = 'aaa1111';
    const scoped: DiffViewState = {
      ...listed,
      scope: commit,
      expanded: [`${commit}:src/a.ts`],
      commitFiles: { [commit]: [file] },
    };
    const view = resolveDiffFileResult(scoped, {
      requestId: scoped.requestId, path: 'src/a.ts', commit, content: '+commit',
    });
    expect(view?.patches[`${commit}:src/a.ts`])
      .toEqual({ loading: false, content: '+commit', error: false });
    expect(view?.patches['working:src/a.ts'])
      .toEqual({ loading: true, content: '', error: false });
  });
});

describe('commit file results', () => {
  const file = { path: 'src/a.ts', status: 'M' as const, additions: 2, deletions: 1, binary: false };
  const view: DiffViewState = {
    requestId: 'diff-request', workingDir: '/synthetic/project', content: null,
    files: [file], patches: {}, expanded: [], error: false,
    commits: null, scope: 'working', commitFiles: { aaa1111: 'loading' },
  };

  it('caches commit files and replaces the loading placeholder', () => {
    const next = resolveCommitFilesResult(view, {
      requestId: view.requestId, commit: 'aaa1111', files: [file],
    });
    expect(next?.commitFiles.aaa1111).toEqual([file]);
    expect(view.commitFiles.aaa1111).toBe('loading');
  });

  it('stores a readable error and ignores stale or malformed replies', () => {
    expect(resolveCommitFilesResult(view, {
      requestId: view.requestId, commit: 'aaa1111', files: null, error: true,
      message: 'Git diff failed.',
    })?.commitFiles.aaa1111).toEqual({ error: 'Git diff failed.' });
    expect(resolveCommitFilesResult(view, {
      requestId: 'older', commit: 'aaa1111', files: [file],
    })).toBe(view);
    expect(resolveCommitFilesResult(view, {
      requestId: view.requestId, commit: '', files: [file],
    })).toBe(view);
    expect(resolveCommitFilesResult(null, {
      requestId: view.requestId, commit: 'aaa1111', files: [file],
    })).toBeNull();
  });
});

describe('live working-tree refresh', () => {
  const file = { path: 'src/a.ts', status: 'M' as const, additions: 2, deletions: 1, binary: false };
  const live = { path: 'src/live.ts', status: 'A' as const, additions: 1, deletions: 0, binary: false };
  const binary = { path: 'bin.dat', status: 'M' as const, additions: 0, deletions: 0, binary: true };
  const commit = {
    hash: 'aaa1111', shortHash: 'aaa1111', parents: [], author: 'Ada',
    authorTime: 1_700_000_000, subject: 'Add parser', refs: 'HEAD -> main',
  };
  const view: DiffViewState = {
    requestId: 'diff-request', workingDir: '/synthetic/project', content: null,
    files: [file], patches: {
      'working:src/a.ts': { loading: false, content: 'old', error: false },
      'working:src/gone.ts': { loading: false, content: 'gone', error: false },
      'aaa1111:src/a.ts': { loading: false, content: 'commit', error: false },
    },
    expanded: ['working:src/a.ts', 'working:src/gone.ts', 'aaa1111:src/a.ts'],
    error: false, commits: null, scope: 'working', commitFiles: {},
  };

  it('updates files, history, and open patches without resetting scope', () => {
    const next = resolveDiffRefreshResult(view, {
      requestId: view.requestId,
      files: [file, live],
      commits: [commit],
      patches: [{ path: 'src/a.ts', content: 'new', error: false }],
    });

    expect(next?.files).toEqual([file, live]);
    expect(next?.commits).toEqual([commit]);
    expect(next?.scope).toBe('working');
    expect(next?.patches['working:src/a.ts'])
      .toEqual({ loading: false, content: 'new', error: false });
    expect(next?.patches['working:src/gone.ts']).toBeUndefined();
    expect(next?.patches['aaa1111:src/a.ts']).toBeDefined();
    expect(next?.expanded).toEqual(['working:src/a.ts', 'aaa1111:src/a.ts']);
  });

  it('leaves newly changed files collapsed after expanding the previous list', () => {
    const expanded: DiffViewState = {
      ...view, expanded: ['working:src/a.ts', 'aaa1111:src/a.ts'],
    };
    const next = resolveDiffRefreshResult(expanded, {
      requestId: view.requestId,
      files: [file, live, binary],
      patches: [
        { path: file.path, content: 'updated' },
        { path: live.path, content: 'unsolicited new patch' },
      ],
    });
    expect(next?.files).toEqual([file, live, binary]);
    expect(next?.expanded).toEqual(expanded.expanded);
    expect(next?.patches['working:src/a.ts'].content).toBe('updated');
    expect(next?.patches['working:src/live.ts']).toBeUndefined();
    expect(next?.patches['working:bin.dat']).toBeUndefined();
    expect(next?.patches['aaa1111:src/a.ts']).toBe(view.patches['aaa1111:src/a.ts']);
  });

  it('updates an expanded patch even when file status and line counts are unchanged', () => {
    const next = resolveDiffRefreshResult(view, {
      requestId: view.requestId,
      files: [file],
      patches: [{ path: file.path, content: 'same counts, new content' }],
    });
    expect(next?.files).toEqual(view.files);
    expect(next?.expanded).toContain('working:src/a.ts');
    expect(next?.patches['working:src/a.ts'].content).toBe('same counts, new content');
  });

  it('keeps new changes collapsed and drops old caches after collapsing all', () => {
    const collapsed: DiffViewState = { ...view, expanded: ['aaa1111:src/a.ts'] };
    const next = resolveDiffRefreshResult(collapsed, {
      requestId: view.requestId,
      files: [file, live],
      patches: [{ path: file.path, content: 'new' }, { path: live.path, content: 'new file' }],
    });
    expect(next?.expanded).toEqual(collapsed.expanded);
    expect(next?.patches).toEqual({ 'aaa1111:src/a.ts': view.patches['aaa1111:src/a.ts'] });
  });

  it('does not revive expansion or stale caches when an empty tree changes again', () => {
    const empty = resolveDiffRefreshResult(view, { requestId: view.requestId, files: [], patches: [] });
    expect(empty?.files).toEqual([]);
    expect(empty?.expanded).toEqual(['aaa1111:src/a.ts']);
    expect(empty?.patches).toEqual({ 'aaa1111:src/a.ts': view.patches['aaa1111:src/a.ts'] });
    const reopened = resolveDiffRefreshResult(empty, {
      requestId: view.requestId,
      files: [file, live],
      patches: [{ path: file.path, content: 'reappearing file' }],
    });
    expect(reopened?.files).toEqual([file, live]);
    expect(reopened?.expanded).toEqual(empty?.expanded);
    expect(reopened?.patches).toEqual(empty?.patches);
    expect(resolveDiffFileResult(reopened, {
      requestId: view.requestId, path: file.path, content: 'late pre-removal response',
    })).toBe(reopened);
  });

  it('drops open patches for binary files', () => {
    const withBinary: DiffViewState = {
      ...view,
      expanded: ['working:bin.dat'],
      patches: { 'working:bin.dat': { loading: false, content: 'old', error: false } },
    };
    const next = resolveDiffRefreshResult(withBinary, {
      requestId: view.requestId,
      files: [binary],
      patches: [{ path: 'bin.dat', content: 'binary', error: false }],
    });
    expect(next?.patches['working:bin.dat']).toBeUndefined();
  });

  it('drops cached patches for collapsed files so re-expanding refetches', () => {
    const collapsed: DiffViewState = {
      ...view,
      expanded: [],
      patches: {
        'working:src/a.ts': { loading: false, content: 'stale', error: false },
      },
    };
    const next = resolveDiffRefreshResult(collapsed, {
      requestId: view.requestId,
      files: [file],
      patches: [{ path: 'src/a.ts', content: 'new', error: false }],
    });
    expect(next?.patches['working:src/a.ts']).toBeUndefined();
  });

  it('ignores stale, errored, commit-scoped, and malformed snapshots', () => {
    expect(resolveDiffRefreshResult(view, {
      requestId: 'older', files: [file],
    })).toBe(view);
    expect(resolveDiffRefreshResult(view, {
      requestId: view.requestId, files: [file], error: true,
    })).toBe(view);
    expect(resolveDiffRefreshResult(view, {
      requestId: view.requestId, files: null,
    })).toBe(view);
    expect(resolveDiffRefreshResult({ ...view, scope: 'aaa1111' }, {
      requestId: view.requestId, files: [file],
    })?.scope).toBe('aaa1111');
    expect(resolveDiffRefreshResult(null, {
      requestId: view.requestId, files: [file],
    })).toBeNull();
  });
});