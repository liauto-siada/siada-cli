import { describe, it, expect, beforeEach, afterEach, vi } from 'vitest';
import { mkdtempSync, mkdirSync, writeFileSync, rmSync } from 'fs';
import { join } from 'path';
import { tmpdir } from 'os';
import { createHash } from 'crypto';
import React from 'react';
import { PassThrough } from 'node:stream';
import { render } from '@jrichman/ink';

const mockedHome = vi.hoisted(() => ({ dir: '' }));
vi.mock('os', async importOriginal => {
  const actual = await importOriginal<typeof import('os')>();
  return {
    ...actual,
    homedir: () => mockedHome.dir || actual.homedir(),
  };
});

import {
  findActiveHashTrigger,
  formatSessionRefToken,
  useHashCompletion,
  clearHashSessionCache,
  type UseHashCompletionResult,
} from '../useHashCompletion.js';
import { useCommandCompletion, type UseCommandCompletionReturn } from '../useCommandCompletion.js';
import { CompletionMode } from '../../types/autocomplete.js';

function projectHash(projectRoot: string): string {
  return createHash('sha256').update(projectRoot).digest('hex');
}

function createFakeSession(
  homeDir: string,
  projectRoot: string,
  sessionId: string,
  opts: { title?: string; firstUserMessage?: string; lastUpdated: string; messageCount?: number },
) {
  const hash = projectHash(projectRoot);
  const projDir = join(homeDir, '.siada-cli', 'data', 'tmp', hash);
  const sessDir = join(projDir, 'sessions', sessionId);
  mkdirSync(sessDir, { recursive: true });
  writeFileSync(
    join(projDir, 'project_metadata.json'),
    JSON.stringify({ project_root: projectRoot, project_name: projectRoot.split('/').pop() }),
  );
  writeFileSync(
    join(sessDir, 'metadata.json'),
    JSON.stringify({
      created_at: opts.lastUpdated,
      last_updated: opts.lastUpdated,
      message_count: opts.messageCount ?? 3,
      first_user_message: opts.firstUserMessage ?? 'hello',
      ...(opts.title ? { custom_name: opts.title } : {}),
      history_format: 'jsonl',
    }),
  );
  writeFileSync(join(sessDir, 'api_history.jsonl'), '{}\n');
  writeFileSync(join(sessDir, 'api_message.jsonl'), '{}\n');
  return hash;
}

describe('findActiveHashTrigger', () => {
  it('detects # at start of line, after whitespace, and after @file', () => {
    expect(findActiveHashTrigger('#', 1)).toEqual({
      hashPos: 0,
      pattern: '#',
      query: '',
      forceAllScope: false,
    });
    expect(findActiveHashTrigger('compare @src/a.ts #auth', 23)).toEqual({
      hashPos: 18,
      pattern: '#auth',
      query: 'auth',
      forceAllScope: false,
    });
    expect(findActiveHashTrigger('check #all:login', 16)).toEqual({
      hashPos: 6,
      pattern: '#all:login',
      query: 'login',
      forceAllScope: true,
    });
    expect(findActiveHashTrigger('line1\n#ALL:auth', 15)).toEqual({
      hashPos: 6,
      pattern: '#ALL:auth',
      query: 'auth',
      forceAllScope: true,
    });
    expect(findActiveHashTrigger('tab\t#all:', 9)).toEqual({
      hashPos: 4,
      pattern: '#all:',
      query: '',
      forceAllScope: true,
    });
    expect(findActiveHashTrigger('#[session-a] and #b', 19)).toEqual({
      hashPos: 17,
      pattern: '#b',
      query: 'b',
      forceAllScope: false,
    });
    // Cursor at end of token followed by whitespace
    expect(findActiveHashTrigger('#foo bar', 4)).toEqual({
      hashPos: 0,
      pattern: '#foo',
      query: 'foo',
      forceAllScope: false,
    });
    // Non-BMP Emoji before `#` (cursorPosition is measured in Unicode code points)
    expect(findActiveHashTrigger('🚀 #', 3)).toEqual({
      hashPos: 3, // UTF-16 offset inside textBefore ('🚀 '.length === 3)
      pattern: '#',
      query: '',
      forceAllScope: false,
    });
    expect(findActiveHashTrigger('🚀 #auth tail', 7)).toEqual({
      hashPos: 3,
      pattern: '#auth',
      query: 'auth',
      forceAllScope: false,
    });
  });

  it('ignores non-trigger hashes and already-completed session tokens', () => {
    expect(findActiveHashTrigger('C# code', 2)).toBeNull();
    expect(findActiveHashTrigger('foo#bar', 7)).toBeNull();
    expect(findActiveHashTrigger('#[session-abc123]', 17)).toBeNull();
    expect(findActiveHashTrigger('#[session-abc123] next', 22)).toBeNull();
    expect(findActiveHashTrigger('#foo]', 5)).toBeNull();
    expect(findActiveHashTrigger('#abc def', 8)).toBeNull();
    // Mid-word edit
    expect(findActiveHashTrigger('#abXYZ', 3)).toBeNull();
  });

  it('formats session reference tokens with the session- prefix', () => {
    expect(formatSessionRefToken('sess_001')).toBe('#[session-sess_001]');
  });
});

describe('useHashCompletion', () => {
  let tempHome: string;
  let currentWorkspace: string;
  let otherWorkspace: string;
  let currentHash: string;
  let otherHash: string;

  beforeEach(() => {
    clearHashSessionCache();
    tempHome = mkdtempSync(join(tmpdir(), 'siada-hash-test-'));
    mockedHome.dir = tempHome;
    currentWorkspace = '/synthetic/workspace-a';
    otherWorkspace = '/synthetic/workspace-b';
    currentHash = createFakeSession(tempHome, currentWorkspace, 'sess_current', {
      firstUserMessage: 'active session',
      lastUpdated: '2026-11-29T10:00:00Z',
    });
    createFakeSession(tempHome, currentWorkspace, 'sess_a1', {
      title: 'Auth bug investigation',
      firstUserMessage: 'check token expiry',
      lastUpdated: '2026-11-29T09:00:00Z',
      messageCount: 6,
    });
    createFakeSession(tempHome, currentWorkspace, '1795879912345678', {
      firstUserMessage: 'Refactor parser',
      lastUpdated: '2026-11-29T09:30:00Z',
      messageCount: 10,
    });
    otherHash = createFakeSession(tempHome, otherWorkspace, 'sess_b1', {
      title: 'Deploy pipeline note',
      firstUserMessage: 'fix deploy',
      lastUpdated: '2026-11-29T09:45:00Z',
      messageCount: 4,
    });
  });

  afterEach(() => {
    mockedHome.dir = '';
    clearHashSessionCache();
    rmSync(tempHome, { recursive: true, force: true });
  });

  it('loads current workspace sessions newest-first, excludes active session, toggles scope, and accepts token with hint', async () => {
    let latest!: UseHashCompletionResult;
    function Harness({ inputText, cursorPosition }: { inputText: string; cursorPosition: number }) {
      latest = useHashCompletion({
        inputText,
        cursorPosition,
        cwd: currentWorkspace,
        currentSessionId: 'sess_current',
        enabled: true,
      });
      return null;
    }

    const stdout = Object.assign(new PassThrough(), { columns: 80, rows: 24 });
    const app = render(React.createElement(Harness, { inputText: 'review #', cursorPosition: 8 }), {
      stdout,
      stdin: new PassThrough(),
      patchConsole: false,
      exitOnCtrlC: false,
      maxFps: 0,
    });

    try {
      await vi.waitFor(() => expect(latest.mode).toBe(CompletionMode.HASH));
      expect(latest.scope).toBe('current');
      expect(latest.showSuggestions).toBe(true);
      expect(latest.suggestions.map(s => s.sessionRef?.session_id)).toEqual(['1795879912345678', 'sess_a1']);
      expect(latest.suggestions[0].value).toBe('#[session-1795879912345678]');
      expect(latest.suggestions[0].description).toContain('· 12345678');
      expect(latest.suggestions[0].sessionRef).toMatchObject({
        session_id: '1795879912345678',
        project_root: currentWorkspace,
        project_hash: currentHash,
      });

      // Toggle scope to all projects
      latest.toggleScope();
      await vi.waitFor(() => expect(latest.scope).toBe('all'));
      expect(latest.suggestions.map(s => s.sessionRef?.session_id)).toEqual([
        'sess_b1',
        '1795879912345678',
        'sess_a1',
      ]);
      expect(latest.suggestions[0].label).toContain('[workspace-b]');
      expect(latest.suggestions[0].sessionRef).toMatchObject({
        session_id: 'sess_b1',
        project_root: otherWorkspace,
        project_hash: otherHash,
        title: 'Deploy pipeline note',
      });

      // Accept active suggestion resets scope back to 'current' for subsequent triggers
      const completed = latest.acceptSuggestion();
      expect(completed).toBe('review #[session-sess_b1] ');
      await vi.waitFor(() => expect(latest.scope).toBe('current'));
    } finally {
      app.unmount();
    }
  });

  it('allows Ctrl+A toggle back to current after #all: and resets scope on dismiss/Emoji completion', async () => {
    let latest!: UseHashCompletionResult;
    function Harness({ inputText, cursorPosition }: { inputText: string; cursorPosition: number }) {
      latest = useHashCompletion({
        inputText,
        cursorPosition,
        cwd: currentWorkspace,
        currentSessionId: 'sess_current',
        enabled: true,
      });
      return null;
    }

    const stdout = Object.assign(new PassThrough(), { columns: 80, rows: 24 });
    const app = render(
      React.createElement(Harness, { inputText: '🚀 #all:auth', cursorPosition: 12 }),
      {
        stdout,
        stdin: new PassThrough(),
        patchConsole: false,
        exitOnCtrlC: false,
        maxFps: 0,
      },
    );

    try {
      await vi.waitFor(() => expect(latest.scope).toBe('all'));
      expect(latest.suggestions.map(s => s.sessionRef?.session_id)).toEqual(['sess_a1']);

      // Pressing Ctrl+A while `#all:` is active cleanly switches back to `'current'`
      latest.toggleScope();
      await vi.waitFor(() => expect(latest.scope).toBe('current'));

      // Accepting with leading Emoji preserves the Emoji and replaces `#all:auth` accurately
      expect(latest.acceptSuggestion()).toBe('🚀 #[session-sess_a1] ');

      // Leaving `#` resets scope back to `'current'` even if it had been toggled to `'all'`
      app.rerender(React.createElement(Harness, { inputText: '#', cursorPosition: 1 }));
      await vi.waitFor(() => expect(latest.mode).toBe(CompletionMode.HASH));
      latest.toggleScope();
      await vi.waitFor(() => expect(latest.scope).toBe('all'));

      app.rerender(React.createElement(Harness, { inputText: 'plain text', cursorPosition: 10 }));
      await vi.waitFor(() => expect(latest.mode).toBe(CompletionMode.IDLE));
      expect(latest.scope).toBe('current');

      // Next `#` starts fresh in `'current'`
      app.rerender(React.createElement(Harness, { inputText: 'next #', cursorPosition: 6 }));
      await vi.waitFor(() => expect(latest.mode).toBe(CompletionMode.HASH));
      expect(latest.scope).toBe('current');
    } finally {
      app.unmount();
    }
  });

  it('forces all-projects scope via #all:, filters by projectName/displayName/id, omits Unknown project_root, and avoids double space', async () => {
    // Orphan session with no project_metadata.json -> projectRoot === 'Unknown'
    const orphanHash = 'f'.repeat(64);
    const orphanDir = join(tempHome, '.siada-cli', 'data', 'tmp', orphanHash, 'sessions', 's1');
    mkdirSync(orphanDir, { recursive: true });
    writeFileSync(
      join(orphanDir, 'metadata.json'),
      JSON.stringify({
        created_at: '2026-11-29T09:50:00Z',
        last_updated: '2026-11-29T09:50:00Z',
        message_count: 2,
        first_user_message: 'line one\nline two   orphan',
        history_format: 'jsonl',
      }),
    );
    writeFileSync(join(orphanDir, 'api_history.jsonl'), '{}\n');

    let latest!: UseHashCompletionResult;
    function Harness({ inputText, cursorPosition, enabled = true }: { inputText: string; cursorPosition: number; enabled?: boolean }) {
      latest = useHashCompletion({
        inputText,
        cursorPosition,
        cwd: currentWorkspace,
        currentSessionId: 'sess_current',
        enabled,
      });
      return null;
    }

    const stdout = Object.assign(new PassThrough(), { columns: 80, rows: 24 });
    const app = render(
      React.createElement(Harness, { inputText: 'check #all:workspace-b next', cursorPosition: 22 }),
      {
        stdout,
        stdin: new PassThrough(),
        patchConsole: false,
        exitOnCtrlC: false,
        maxFps: 0,
      },
    );

    try {
      await vi.waitFor(() => expect(latest.mode).toBe(CompletionMode.HASH));
      expect(latest.scope).toBe('all');
      expect(latest.suggestions.map(s => s.sessionRef?.session_id)).toEqual(['sess_b1']);
      // Text after cursor already starts with space -> no double space inserted.
      expect(latest.acceptSuggestion()).toBe('check #[session-sess_b1] next');

      // Orphan session: short ID (<8 chars) preserved, multiline title collapsed, project_root omitted.
      app.rerender(React.createElement(Harness, { inputText: '#all:orphan', cursorPosition: 11 }));
      await vi.waitFor(() => expect(latest.suggestions[0]?.sessionRef?.session_id).toBe('s1'));
      expect(latest.suggestions[0].label).toContain('line one line two orphan');
      expect(latest.suggestions[0].description).toContain('· s1');
      expect(latest.suggestions[0].sessionRef).toEqual({
        session_id: 's1',
        project_hash: orphanHash,
        title: 'line one line two orphan',
      });

      // Disabling hook clears suggestions and resets to IDLE.
      app.rerender(
        React.createElement(Harness, { inputText: '#all:orphan', cursorPosition: 11, enabled: false }),
      );
      await vi.waitFor(() => expect(latest.mode).toBe(CompletionMode.IDLE));
      expect(latest.showSuggestions).toBe(false);
      expect(latest.suggestions).toEqual([]);
    } finally {
      app.unmount();
    }
  });

  it('wraps navigation, updates scroll window, caps results at 30, and busts cache on trigger()', async () => {
    for (let i = 0; i < 35; i++) {
      const sec = String(i).padStart(2, '0');
      createFakeSession(tempHome, currentWorkspace, `bulk_sess_${sec}`, {
        firstUserMessage: `Bulk session ${sec}`,
        lastUpdated: `2026-11-29T08:00:${sec}Z`,
      });
    }

    let latest!: UseHashCompletionResult;
    function Harness({ inputText, cursorPosition }: { inputText: string; cursorPosition: number }) {
      latest = useHashCompletion({
        inputText,
        cursorPosition,
        cwd: currentWorkspace,
        currentSessionId: 'sess_current',
        enabled: true,
      });
      return null;
    }

    const stdout = Object.assign(new PassThrough(), { columns: 80, rows: 24 });
    const app = render(React.createElement(Harness, { inputText: '#', cursorPosition: 1 }), {
      stdout,
      stdin: new PassThrough(),
      patchConsole: false,
      exitOnCtrlC: false,
      maxFps: 0,
    });

    try {
      await vi.waitFor(() => expect(latest.suggestions.length).toBe(30));
      expect(latest.activeIndex).toBe(0);
      expect(latest.visibleStartIndex).toBe(0);

      // Wrap upward from index 0 -> last item (29) and scroll window shifts.
      latest.navigateUp();
      await vi.waitFor(() => expect(latest.activeIndex).toBe(29));
      expect(latest.visibleStartIndex).toBe(22);

      // Wrap downward from last item -> index 0 and scroll window resets.
      latest.navigateDown();
      await vi.waitFor(() => expect(latest.activeIndex).toBe(0));
      expect(latest.visibleStartIndex).toBe(0);

      // Add a newer session on disk and call trigger() to bust the 10s cache.
      createFakeSession(tempHome, currentWorkspace, 'brand_new_top', {
        title: 'Freshly created',
        lastUpdated: '2026-11-29T11:00:00Z',
      });
      latest.trigger();
      await vi.waitFor(() =>
        expect(latest.suggestions[0]?.sessionRef?.session_id).toBe('brand_new_top'),
      );
    } finally {
      app.unmount();
    }
  });

  it('routes closest trigger between @ and #, handles leading Emoji, and respects hashCompletionEnabled=false', async () => {
    let latest!: UseCommandCompletionReturn;
    function Harness({
      inputText,
      cursorPosition,
      hashCompletionEnabled = true,
    }: {
      inputText: string;
      cursorPosition: number;
      hashCompletionEnabled?: boolean;
    }) {
      latest = useCommandCompletion({
        inputText,
        cursorPosition,
        cwd: currentWorkspace,
        currentSessionId: 'sess_current',
        enabled: true,
        hashCompletionEnabled,
        enablePromptSuggestions: true,
      });
      return null;
    }

    const stdout = Object.assign(new PassThrough(), { columns: 80, rows: 24 });
    const app = render(
      React.createElement(Harness, { inputText: '🚀 @src/a.ts #auth', cursorPosition: 18 }),
      {
        stdout,
        stdin: new PassThrough(),
        patchConsole: false,
        exitOnCtrlC: false,
        maxFps: 0,
      },
    );

    try {
      await vi.waitFor(() => expect(latest.mode).toBe(CompletionMode.HASH));

      app.rerender(
        React.createElement(Harness, { inputText: '🚀 #[session-sess_a1] @src', cursorPosition: 26 }),
      );
      await vi.waitFor(() => expect(latest.mode).toBe(CompletionMode.AT));

      app.rerender(
        React.createElement(Harness, { inputText: '/goal review #auth', cursorPosition: 18 }),
      );
      await vi.waitFor(() => expect(latest.mode).toBe(CompletionMode.HASH));

      // Disabling `#` completion (e.g., focused on a child sub-agent) keeps `#` idle while `@` still works
      app.rerender(
        React.createElement(Harness, {
          inputText: 'review #auth',
          cursorPosition: 12,
          hashCompletionEnabled: false,
        }),
      );
      await vi.waitFor(() => expect(latest.mode).toBe(CompletionMode.IDLE));

      app.rerender(
        React.createElement(Harness, {
          inputText: 'review @src',
          cursorPosition: 11,
          hashCompletionEnabled: false,
        }),
      );
      await vi.waitFor(() => expect(latest.mode).toBe(CompletionMode.AT));

      // `#` suppresses plain prompt suggestions even after closing bracket
      app.rerender(
        React.createElement(Harness, { inputText: '#[session-sess_a1] hello', cursorPosition: 24 }),
      );
      await vi.waitFor(() => expect(latest.mode).toBe(CompletionMode.IDLE));
    } finally {
      app.unmount();
    }
  });
});
