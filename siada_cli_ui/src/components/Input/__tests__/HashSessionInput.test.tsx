import React from 'react';
import { PassThrough } from 'node:stream';
import { render } from '@jrichman/ink';
import { beforeEach, afterEach, describe, expect, it, vi } from 'vitest';
import type { Key } from '../../../contexts/KeypressContext.js';
import { CompletionMode } from '../../../types/autocomplete.js';

const fake = vi.hoisted(() => ({
  key: null as ((key: Key) => void) | null,
  toggleScope: vi.fn(),
  navigateDown: vi.fn(),
  mode: 'IDLE' as CompletionMode,
  pattern: '#',
  suggestions: [] as any[],
  showSuggestions: false,
  hashScope: 'current' as 'current' | 'all',
  acceptSuggestion: vi.fn(() => null as string | null),
}));

vi.mock('../../../hooks/useKeypress.js', () => ({
  useKeypress: (handler: (key: Key) => void) => { fake.key = handler; },
}));
vi.mock('../../../utils/clipboard.js', () => ({
  readClipboardContent: vi.fn(),
  copyClipboardText: vi.fn(),
  discardClipboardContent: vi.fn(),
}));
vi.mock('../../../hooks/useCommandCompletion.js', () => ({
  useCommandCompletion: () => ({
    suggestions: fake.suggestions,
    activeIndex: fake.suggestions.length > 0 ? 0 : -1,
    visibleStartIndex: 0,
    isLoading: false,
    showSuggestions: fake.showSuggestions,
    pattern: fake.pattern,
    mode: fake.mode,
    isPerfectMatch: false,
    hashScope: fake.hashScope,
    toggleHashScope: fake.toggleScope,
    navigateUp: vi.fn(),
    navigateDown: fake.navigateDown,
    acceptSuggestion: fake.acceptSuggestion,
    reset: vi.fn(),
    trigger: vi.fn(),
  }),
}));
vi.mock('../../../hooks/useShellHistory.js', () => ({
  useShellHistory: () => ({ resetIndex: vi.fn() }),
}));
vi.mock('../../../components/EditorDialog/index.js', () => ({
  EditorDialog: () => null,
  useEditorDialog: () => ({ isOpen: false }),
}));
vi.mock('../../../components/StatusBarDialog/index.js', () => ({
  StatusBarDialog: () => null,
  StatusDialog: () => null,
  useStatusBarDialog: () => ({ isOpen: false, visibleItems: [] }),
  useStatusDialog: () => ({ isOpen: false }),
}));
vi.mock('../../../services/slashCommandService.js', () => ({
  slashCommandService: { getCommands: async () => [] },
}));
vi.mock('../../../utils/logger.js', () => ({
  logger: { info: vi.fn(), debug: vi.fn(), warn: vi.fn(), error: vi.fn() },
}));

import { InputPromptWithWrapUseKPC } from '../InputPromptWithWrapUseKPC.js';
import { DemoCompletionList } from '../../layouts/DemoCompletionList.js';
import { SuggestionsDisplay } from '../../AutoComplete/SuggestionsDisplay.js';
import { AppProvider } from '../../../store/context.js';
import { promptQueueStore } from '../../../store/promptQueueStore.js';
import { setUiLanguage } from '../../../i18n/index.js';

let app: ReturnType<typeof render> | undefined;
let output = '';
const submit = vi.fn();

function mount() {
  const stdout = Object.assign(new PassThrough(), { columns: 80, rows: 24 });
  stdout.on('data', data => { output += String(data); });
  app = render(
    <AppProvider>
      <InputPromptWithWrapUseKPC onSubmit={submit} width={80} />
    </AppProvider>,
    {
      stdout,
      stdin: new PassThrough(),
      patchConsole: false,
      exitOnCtrlC: false,
      maxFps: 0,
    },
  );
}

const send = (name: string, sequence = '', ctrl = false) => {
  fake.key!({ name, sequence, ctrl, insertable: !!sequence } as Key);
};

beforeEach(() => {
  vi.resetAllMocks();
  promptQueueStore.clear();
  setUiLanguage('en');
  output = '';
  fake.mode = CompletionMode.IDLE;
  fake.pattern = '#';
  fake.suggestions = [];
  fake.showSuggestions = false;
  fake.hashScope = 'current';
  fake.acceptSuggestion.mockReturnValue(null);
});

afterEach(() => {
  app?.unmount();
  app = undefined;
  promptQueueStore.clear();
  setUiLanguage('zh-CN');
});

describe('# session reference UX in InputPromptWithWrapUseKPC', () => {
  it('toggles scope with Ctrl+A, inserts #[session-<id>] with hint, and submits sessionRefs', async () => {
    const refHint = {
      session_id: 'sess_ref_1',
      project_root: '/synthetic/repo',
      project_hash: 'a'.repeat(64),
      title: 'Prior investigation',
    };
    fake.mode = CompletionMode.HASH;
    fake.showSuggestions = true;
    fake.suggestions = [
      {
        label: 'Prior investigation',
        value: '#[session-sess_ref_1]',
        description: '2m ago · 5 msgs · sess_ref',
        type: 'session',
        sessionRef: refHint,
      },
    ];
    fake.acceptSuggestion.mockImplementation(() => {
      // Mirrors real useHashCompletion.acceptSuggestion closing suggestions.
      fake.showSuggestions = false;
      fake.mode = CompletionMode.IDLE;
      return 'check #[session-sess_ref_1] ';
    });

    mount();
    send('a', 'a', true);
    expect(fake.toggleScope).toHaveBeenCalledTimes(1);

    // Accept the highlighted session suggestion via Tab
    send('tab');
    await vi.waitFor(() => expect(output).toContain('#[session-sess_ref_1]'));

    // Submit after re-render with suggestions closed
    send('return');
    await vi.waitFor(() =>
      expect(submit).toHaveBeenCalledWith('check #[session-sess_ref_1]', undefined, [refHint]),
    );
  });

  it('atomically deletes #[session-<id>] token on Backspace even after non-BMP Emoji', async () => {
    mount();
    send('paste', '🐛 #[session-sess_atomic]');
    await vi.waitFor(() => expect(output).toContain('#[session-sess_atomic]'));

    // Single backspace removes the entire token without misaligning surrogate pairs
    send('backspace');
    await new Promise(resolve => setTimeout(resolve, 30));
    send('return');
    await vi.waitFor(() => expect(submit).toHaveBeenCalledWith('🐛', undefined));
  });

  it('accepts highlighted session immediately on Enter for bare # / #all:', async () => {
    fake.mode = CompletionMode.HASH;
    fake.pattern = '#';
    fake.showSuggestions = true;
    fake.suggestions = [
      {
        label: 'Session 1',
        value: '#[session-1795879912345678]',
        description: '2m ago · 5 msgs · 12345678',
        type: 'session',
        sessionRef: { session_id: '1795879912345678' },
      },
    ];
    fake.acceptSuggestion.mockReturnValue('check #[session-1795879912345678] ');

    mount();
    send('paste', 'check #');
    await vi.waitFor(() => expect(output).toContain('check #'));
    send('return');
    await vi.waitFor(() => expect(fake.acceptSuggestion).toHaveBeenCalledTimes(1));
    expect(submit).not.toHaveBeenCalled();
  });

  it('submits plain #1 on Enter without hijacking even while pattern lags at #, unless user navigated', async () => {
    fake.mode = CompletionMode.HASH;
    // Simulate a 1-tick stale completionPattern ('#') right after fast-typing `#1` + Enter
    fake.pattern = '#';
    fake.showSuggestions = true;
    fake.suggestions = [
      {
        label: 'Session 1',
        value: '#[session-1795879912345678]',
        description: '2m ago · 5 msgs · 12345678',
        type: 'session',
        sessionRef: { session_id: '1795879912345678' },
      },
    ];
    fake.acceptSuggestion.mockReturnValue('fix issue #[session-1795879912345678] ');

    mount();
    send('paste', 'fix issue #1');
    await vi.waitFor(() => expect(output).toContain('fix issue #1'));

    // Direct Enter without navigating submits original text instead of replacing #1
    send('return');
    await vi.waitFor(() => expect(submit).toHaveBeenCalledWith('fix issue #1', undefined));
    expect(fake.acceptSuggestion).not.toHaveBeenCalled();

    // Navigating with Down then pressing Enter accepts the highlighted session
    submit.mockReset();
    send('paste', 'fix issue #1');
    await vi.waitFor(() => expect(output).toContain('fix issue #1'));
    send('down');
    expect(fake.navigateDown).toHaveBeenCalledTimes(1);
    send('return');
    await vi.waitFor(() => expect(fake.acceptSuggestion).toHaveBeenCalledTimes(1));
    expect(submit).not.toHaveBeenCalled();
  });

  it('keeps sessionRef hint when deleting one of two duplicate tokens', async () => {
    const refHint = {
      session_id: 'sess_dup',
      project_root: '/synthetic/repo',
      project_hash: 'c'.repeat(64),
      title: 'Duplicate token test',
    };
    fake.mode = CompletionMode.HASH;
    fake.showSuggestions = true;
    fake.suggestions = [
      {
        label: 'Duplicate token test',
        value: '#[session-sess_dup]',
        description: '1m ago · 2 msgs · sess_dup',
        type: 'session',
        sessionRef: refHint,
      },
    ];
    fake.acceptSuggestion.mockImplementation(() => {
      fake.showSuggestions = false;
      fake.mode = CompletionMode.IDLE;
      return '#[session-sess_dup] and #[session-sess_dup]';
    });

    mount();
    send('tab');
    await vi.waitFor(() => expect(output).toContain('#[session-sess_dup] and #[session-sess_dup]'));

    // Backspace deletes only the second occurrence; first still remains so hint must stay.
    send('backspace');
    await new Promise(resolve => setTimeout(resolve, 30));
    send('return');
    await vi.waitFor(() =>
      expect(submit).toHaveBeenCalledWith('#[session-sess_dup] and', undefined, [refHint]),
    );
  });

  it('drops sessionRef hint and uses 2-arg submit when deleting the only token via Backspace', async () => {
    const refHint = {
      session_id: 'sess_only',
      project_root: '/synthetic/repo',
      project_hash: 'd'.repeat(64),
      title: 'Single token test',
    };
    fake.mode = CompletionMode.HASH;
    fake.showSuggestions = true;
    fake.suggestions = [
      {
        label: 'Single token test',
        value: '#[session-sess_only]',
        description: '1m ago · 2 msgs · ess_only',
        type: 'session',
        sessionRef: refHint,
      },
    ];
    fake.acceptSuggestion.mockImplementation(() => {
      fake.showSuggestions = false;
      fake.mode = CompletionMode.IDLE;
      return 'keep #[session-sess_only]';
    });

    mount();
    send('tab');
    await vi.waitFor(() => expect(output).toContain('keep #[session-sess_only]'));

    send('backspace');
    await new Promise(resolve => setTimeout(resolve, 30));
    send('return');
    await vi.waitFor(() => expect(submit).toHaveBeenCalledWith('keep', undefined));
  });

  it('allows Enter to submit normally and Ctrl+A to toggle scope when HASH suggestion list is empty', async () => {
    fake.mode = CompletionMode.HASH;
    fake.showSuggestions = true;
    fake.suggestions = [];

    mount();
    send('paste', 'plain #nomatch');
    await vi.waitFor(() => expect(output).toContain('plain #nomatch'));

    send('a', 'a', true);
    expect(fake.toggleScope).toHaveBeenCalledTimes(1);

    send('return');
    await vi.waitFor(() => expect(submit).toHaveBeenCalledWith('plain #nomatch', undefined));
  });

  it('deduplicates and restores queued sessionRefs on Up-arrow queue recall', async () => {
    const refA = { session_id: 'sess_qa', project_root: '/synthetic/a', project_hash: 'a'.repeat(64) };
    const refB = { session_id: 'sess_qb', project_root: '/synthetic/b', project_hash: 'b'.repeat(64) };
    promptQueueStore.enqueue('first #[session-sess_qa]', undefined, [refA]);
    promptQueueStore.enqueue('second #[session-sess_qa] #[session-sess_qb]', undefined, [refA, refB]);

    mount();
    send('up');
    await vi.waitFor(() => expect(output).toContain('second #[session-sess_qa] #[session-sess_qb]'));

    send('return');
    await vi.waitFor(() =>
      expect(submit).toHaveBeenCalledWith(
        'first #[session-sess_qa]\nsecond #[session-sess_qa] #[session-sess_qb]',
        undefined,
        [refA, refB],
      ),
    );
  });

  it('renders scope header, empty states, and Ctrl+A footer in DemoCompletionList and SuggestionsDisplay', async () => {
    const renderToString = async (el: React.ReactElement) => {
      let buf = '';
      const stdout = Object.assign(new PassThrough(), { columns: 100, rows: 12 });
      stdout.on('data', d => { buf += String(d); });
      const inst = render(el, {
        stdout,
        stdin: new PassThrough(),
        patchConsole: false,
        exitOnCtrlC: false,
        maxFps: 0,
      });
      await new Promise(resolve => setTimeout(resolve, 25));
      inst.unmount();
      return buf.replace(/\x1b\[[0-9;]*m/g, '');
    };

    const demoEmptyCurrent = await renderToString(
      <DemoCompletionList suggestions={[]} activeIndex={-1} width={100} mode={CompletionMode.HASH} hashScope="current" />,
    );
    expect(demoEmptyCurrent).toContain('Reference Session (Current Project)');
    expect(demoEmptyCurrent).toContain('press Ctrl+A for all projects');
    expect(demoEmptyCurrent).toContain('Ctrl+A all projects');

    const demoEmptyAll = await renderToString(
      <DemoCompletionList suggestions={[]} activeIndex={-1} width={100} mode={CompletionMode.HASH} hashScope="all" />,
    );
    expect(demoEmptyAll).toContain('Reference Session (All Projects)');
    expect(demoEmptyAll).toContain('No matching sessions found');
    expect(demoEmptyAll).toContain('Ctrl+A current only');

    const dispEmptyCurrent = await renderToString(
      <SuggestionsDisplay
        suggestions={[]}
        activeIndex={-1}
        isLoading={false}
        width={100}
        mode={CompletionMode.HASH}
        hashScope="current"
      />,
    );
    expect(dispEmptyCurrent).toContain('Reference Session (Current Project)');
    expect(dispEmptyCurrent).toContain('press Ctrl+A for all projects');
  });
});
