import { describe, expect, it } from 'vitest';
import { NativeHistoryBuffer } from '../src/utils/nativeHistory.js';
import type { Message } from '../src/types/index.js';

function answer(content: string, complete = false): Message {
  return { id: 'answer', type: 'agent', content, author: 'Synthetic', timestamp: '',
    metadata: { subtype: 'answer', streamEnd: complete, isStreaming: !complete } };
}

describe('native history source ownership', () => {
  it('commits a completed response once and keeps the source intact', () => {
    const buffer = new NativeHistoryBuffer();
    const message = answer('COMPLETE\nSECOND LINE', true);
    expect(buffer.update([message], 'first', false, 80, 8).appended[0].message.content).toBe(message.content);
    expect(buffer.update([{ ...message }], 'first', false, 60, 4)).toEqual({ appended: [], pending: [] });
    expect(message.content).toBe('COMPLETE\nSECOND LINE');
  });
  it('moves complete lines into history while retaining an editable tail', () => {
    const buffer = new NativeHistoryBuffer();
    const content = Array.from({ length: 100 }, (_, i) => `LINE_${i}\n`).join('');
    const first = buffer.update([answer(content)], 'first', true, 80, 8);
    expect(first.appended[0].message.content).toContain('LINE_0\n');
    expect(first.appended[0].message.content).not.toContain('LINE_99\n');
    expect(first.pending[0].content).toContain('LINE_99\n');
    expect(first.pending[0].metadata?.nativeHistoryContinuation).toBe(true);
    const last = buffer.update([answer(content, true)], 'first', false, 80, 8);
    expect(first.appended[0].message.content + last.appended[0].message.content).toBe(content);
    expect(last.pending).toEqual([]);
    expect(buffer.update([answer(content, true)], 'first', false, 80, 8).appended).toEqual([]);
  });
  it('does not freeze a short incomplete line', () => {
    const buffer = new NativeHistoryBuffer();
    expect(buffer.update([answer('unfinished **bold')], 'first', true, 80, 8).appended).toEqual([]);
    expect(buffer.update([answer('unfinished **bold text**', true)], 'first', false, 80, 8)
      .appended[0].message.content).toBe('unfinished **bold text**');
  });
  it('keeps ordinary code fences around every continuation without repeating source lines', () => {
    const buffer = new NativeHistoryBuffer();
    const content = '```ts\n' + Array.from({ length: 50 }, (_, i) => `const VALUE_${i} = ${i};\n`).join('');
    const first = buffer.update([answer(content)], 'first', true, 80, 8);
    expect(first.appended[0].message.content).toMatch(/^```ts\n[\s\S]+\n```$/);
    expect(first.pending[0].content).toMatch(/^```ts\n/);
    const last = buffer.update([answer(content + '```\nAFTER_CODE', true)], 'first', false, 80, 8);
    const source = [...first.appended, ...last.appended].map(chunk => chunk.message.content).join('\n');
    for (let i = 0; i < 50; i++) expect(source.split(`const VALUE_${i} =`).length - 1).toBe(1);
    expect(source).toContain('AFTER_CODE');
  });
  it('holds an unfinished diagram instead of printing an invalid partial graph', () => {
    const buffer = new NativeHistoryBuffer();
    const content = '```mermaid\nflowchart TD\n' + 'A --> B\n'.repeat(50);
    expect(buffer.update([answer(content)], 'first', true, 80, 8).appended).toEqual([]);
    expect(buffer.update([answer(content + '```', true)], 'first', false, 80, 8)
      .appended[0].message.content).toBe(content + '```');
  });
  it.each(['mmd', 'MERMAID'])('keeps an unfinished %s diagram intact', language => {
    const buffer = new NativeHistoryBuffer();
    const content = `\`\`\`${language}\nflowchart TD\n` + 'A --> B\n'.repeat(50);
    expect(buffer.update([answer(content)], 'first', true, 80, 8).appended).toEqual([]);
  });
  it('holds later messages behind an unfinished earlier message', () => {
    const buffer = new NativeHistoryBuffer();
    const earlier = answer('pending');
    const later = { ...answer('LATER', true), id: 'later' };
    expect(buffer.update([earlier, later], 'first', true, 80, 8).appended).toEqual([]);
    expect(buffer.update([answer('pending', true), later], 'first', false, 80, 8)
      .appended.map(chunk => chunk.message.content)).toEqual(['pending', 'LATER']);
  });
  it('distinguishes sessions and prints corrections without erasing old output', () => {
    const buffer = new NativeHistoryBuffer();
    const message = answer('ORIGINAL', true);
    expect(buffer.update([message], 'first', false, 80, 8).appended).toHaveLength(1);
    expect(buffer.update([message], 'second', false, 80, 8).appended).toHaveLength(1);
    expect(buffer.update([message], 'first', false, 80, 8).appended).toEqual([]);
    expect(buffer.update([answer('CORRECTION', true)], 'first', false, 80, 8)
      .appended[0].message.content).toBe('CORRECTION');
  });
  it('retains a running shell until its output and exit status are final', () => {
    const buffer = new NativeHistoryBuffer();
    const shell: Message = { id: 'shell', type: 'tool', content: 'Executing: echo synthetic',
      author: 'System', timestamp: '', metadata: { subtype: 'shell',
        shellExecution: { command: 'echo synthetic', executing: true, stdout: '', stderr: '' } } };
    expect(buffer.update([shell], 'first', false, 80, 8).appended).toEqual([]);
    const done: Message = { ...shell, content: 'Executed: echo synthetic', metadata: { subtype: 'shell',
      shellExecution: { command: 'echo synthetic', executing: false, stdout: 'synthetic', stderr: '', exitCode: 0 } } };
    const complete = buffer.update([done], 'first', false, 80, 8);
    expect(complete.appended).toHaveLength(1);
    expect(complete.pending).toEqual([]);
    expect(complete.appended[0].message.metadata?.shellExecution?.stdout).toBe('synthetic');
    expect(buffer.update([done], 'first', false, 80, 8).appended).toEqual([]);
  });
  it('recognizes structured result updates even when content does not change', () => {
    const buffer = new NativeHistoryBuffer();
    const shell: Message = { id: 'shell', type: 'tool', content: '', author: 'System', timestamp: '',
      metadata: { subtype: 'shell', shellExecution: {
        command: 'synthetic', executing: false, stdout: 'FIRST', stderr: '', exitCode: 0,
      } } };
    buffer.update([shell], 'first', false, 80, 8);
    const update = { ...shell, metadata: { ...shell.metadata, shellExecution: {
      ...shell.metadata!.shellExecution!, stdout: 'UPDATED',
    } } };
    expect(buffer.update([update], 'first', false, 80, 8).appended[0]
      .message.metadata?.shellExecution?.stdout).toBe('UPDATED');
  });
  it('holds a trailing tool run and commits it as one group when the answer arrives', () => {
    const buffer = new NativeHistoryBuffer();
    const tool = (id: string): Message => ({ ...answer(`Read file: ${id}.ts`, true),
      id, metadata: { subtype: 'tool_use', streamEnd: true } });
    const first = tool('first'), second = tool('second');
    expect(buffer.update([first], 'first', true, 80, 8).appended).toEqual([]);
    const live = buffer.update([first, second], 'first', true, 80, 8);
    expect(live.pending).toHaveLength(2);
    const complete = buffer.update([first, second, answer('FINAL', true)], 'first', true, 80, 8);
    expect(complete.appended[0].messages?.map(message => message.id)).toEqual(['first', 'second']);
    expect(complete.appended[1].message.content).toBe('FINAL');
    expect(buffer.update([first, second, answer('FINAL', true)], 'first', false, 80, 8).appended).toEqual([]);
  });

  it.each([
    'Compacted: 100 → 22 messages (78 removed)',
    'Basic compaction: 100 → 22 messages (98000 → 62000 estimated tokens)',
    'Nothing to compact (conversation too short or already compact).',
    'Compaction failed: synthetic failure',
    'Compaction interrupted.',
  ])('prints standalone compaction notices without waiting for another token: %s', content => {
    const buffer = new NativeHistoryBuffer();
    const notice = (id: string, text: string): Message => ({ ...answer(text, true), id,
      metadata: { subtype: 'tool_use', eventType: 'info', streamEnd: true, isStreaming: false } });
    const start = notice('start', 'Compacting context...');
    const end = notice('end', content);
    expect(buffer.update([start], 'first', true, 80, 8).appended[0]?.message.content).toBe(start.content);
    const complete = buffer.update([start, end], 'first', true, 80, 8);
    expect(complete.appended[0]?.message.content).toBe(content);
    expect(complete.pending).toEqual([]);
    expect(buffer.update([start, end], 'first', true, 80, 8).appended).toEqual([]);
  });

  it.each([
    { content: 'Compacting context...', eventType: 'tool_result' },
    { content: 'Compacting context...', eventType: 'tool_use', chunkIndex: 0 },
    { content: 'Compacted: 100 → 22 messages (78 removed)', eventType: 'tool_use', chunkIndex: 0 },
    { content: 'Basic compaction: 100 → 22 messages (98000 → 62000 estimated tokens)', eventType: 'tool_result' },
  ])('does not treat ordinary tool output as a compaction notice: $eventType / $content', ({ content, eventType, chunkIndex }) => {
    const buffer = new NativeHistoryBuffer();
    const message: Message = { ...answer(content, true),
      metadata: { subtype: 'tool_use', eventType, chunkIndex, streamEnd: true, isStreaming: false } };
    const update = buffer.update([message], 'first', true, 80, 8);
    expect(update.appended).toEqual([]);
    expect(update.pending).toHaveLength(1);
  });
});