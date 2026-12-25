import React from 'react';
import { EventEmitter } from 'node:events';
import { PassThrough } from 'node:stream';
import { render } from '@jrichman/ink';
import { expect, it } from 'vitest';
import type { SiadaACPClient } from '../../acp/client.js';
import { SuggestionsDisplay } from '../../components/AutoComplete/SuggestionsDisplay.js';
import { bindMentionCompletion } from '../../services/mentionCompletion.js';
import { useCommandCompletion, type UseCommandCompletionReturn } from '../useCommandCompletion.js';

it('renders grouped files and journal results and accepts a goal after a Unicode prefix', async () => {
  let finishSearch: () => void = () => {};
  const client = Object.assign(new EventEmitter(), {
    adapter: new EventEmitter(),
    sendNotification(method: string, params: { requestId: string; query: string }) {
      expect(method).toBe('ui/requestMentions');
      expect(params.query).toBe('计划');
      const file = { title: '计划.md', reference: '@./计划.md', group: '文件和文件夹' };
      queueMicrotask(() => client.adapter.emit('ui:mentionResult', {
        requestId: params.requestId, partial: true, items: [file],
      }));
      finishSearch = () => client.adapter.emit('ui:mentionResult', {
        requestId: params.requestId, items: [file,
          { title: '发布计划', reference: '＠目标#1「发布计划」', group: '目标' },
        ],
      });
    },
  });
  bindMentionCompletion(client as unknown as SiadaACPClient);
  const stdout = new PassThrough() as NodeJS.WriteStream;
  stdout.columns = 100;
  let output = '';
  stdout.on('data', chunk => { output += String(chunk); });
  const draft = '📌 结合 ＠计划';
  let completion: UseCommandCompletionReturn;

  function Composer() {
    completion = useCommandCompletion({
      inputText: draft, cursorPosition: Array.from(draft).length, cwd: process.cwd(), debounceMs: 0,
    });
    return completion.showSuggestions
      ? <SuggestionsDisplay {...completion} width={100} maxHeight={8} />
      : null;
  }

  const app = render(<Composer />, { stdout, debug: true, exitOnCtrlC: false });
  try {
    await expect.poll(() => completion?.suggestions.map(row => row.label)).toEqual(['计划.md']);
    finishSearch();
    await expect.poll(() => completion?.suggestions.length).toBe(2);
    await expect.poll(() => output.includes('文件和文件夹') && output.includes('目标')).toBe(true);
    completion!.navigateDown();
    await expect.poll(() => completion?.activeIndex).toBe(1);
    expect(completion!.acceptSuggestion()).toBe('📌 结合 ＠目标#1「发布计划」 ');
  } finally {
    app.unmount();
    client.emit('disconnected');
  }
});