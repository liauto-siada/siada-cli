import { Range, Selection } from '@jrichman/ink';
import { afterEach, describe, expect, it, vi } from 'vitest';
import {
  ConversationSelectionLayout, ConversationTextSelection, DiffTextSelection,
  createSelectionFrame, SELECTION_FRAME_MS,
} from '../src/utils/conversationSelection.js';

const textNode = (nodeValue: string): any => ({ nodeName: '#text', nodeValue });
afterEach(() => vi.useRealTimers());
describe('conversation selection Unicode boundaries', () => {
  it('uses an exclusive character endpoint for both drag directions', () => {
    const layout = new ConversationSelectionLayout();
    layout.entries.set('a', { text: '中文内容', fragments: [] });
    const forward = new ConversationTextSelection(['a'], { id: 'a', offset: 0 }, 'character', layout);
    expect(forward.empty).toBe(true);
    forward.extend({ id: 'a', offset: 1 }, layout);
    expect(forward.text()).toBe('中');
    forward.extend({ id: 'a', offset: 0 }, layout);
    expect(forward.empty).toBe(true);
    const backward = new ConversationTextSelection(['a'], { id: 'a', offset: 1 }, 'character', layout);
    backward.extend({ id: 'a', offset: 0 }, layout);
    expect(backward.text()).toBe('中');
  });
  it('keeps emoji sequences and combining marks intact', () => {
    const text = 'A👩‍💻éZ';
    const layout = new ConversationSelectionLayout();
    layout.entries.set('a', { text, fragments: [] });
    const selection = new ConversationTextSelection(['a'], { id: 'a', offset: 2 }, 'character', layout);
    selection.extend({ id: 'a', offset: 7 }, layout);
    expect(selection.text()).toBe('👩‍💻');
    selection.extend({ id: 'a', offset: 8 }, layout);
    expect(selection.text()).toBe('👩‍💻é');
  });
  it('double click selects a word and triple click selects its full logical line', () => {
    const layout = new ConversationSelectionLayout();
    layout.entries.set('a', { text: 'first line\nhello world\nlast', fragments: [] });
    expect(new ConversationTextSelection(['a'], { id: 'a', offset: 13 }, 'word', layout).text()).toBe('hello');
    expect(new ConversationTextSelection(['a'], { id: 'a', offset: 13 }, 'line', layout).text()).toBe('hello world');
  });
  it('retains selected draft text while unselected status text changes', () => {
    const layout = new ConversationSelectionLayout();
    layout.entries.set('composer', { text: 'draft\nmodel one', fragments: [] });
    const selection = new ConversationTextSelection(['composer'], { id: 'composer', offset: 0 }, 'character', layout);
    selection.extend({ id: 'composer', offset: 5 }, layout);
    layout.entries.set('composer', { text: 'draft\nmodel two changed', fragments: [] });
    expect(selection.matchesSource(layout)).toBe(true);
    layout.entries.set('composer', { text: 'new draft\nmodel two changed', fragments: [] });
    expect(selection.matchesSource(layout)).toBe(false);
  });
});
describe('conversation selection block separators', () => {
  it.each([false, true])('keeps tool rows adjacent and separate groups spaced, reverse=%s', reverse => {
    const layout = new ConversationSelectionLayout();
    const entries = [
      ['command', '├─ npm test'],
      ['edit', '└─ Update example.ts'],
      ['answer', 'Done'],
      ['read', '├─ Read example.ts'],
      ['next-command', '└─ npm run build'],
    ];
    for (const [id, text] of entries) layout.entries.set(id, { text, fragments: [] });
    const first = { id: 'command', offset: 0 };
    const last = { id: 'next-command', offset: entries.at(-1)![1].length };
    const selection = new ConversationTextSelection(entries.map(([id]) => id),
      reverse ? last : first, 'character', layout, new Set(), new Set(['edit', 'next-command']));
    selection.extend(reverse ? first : last, layout);
    expect(selection.text()).toBe('├─ npm test\n└─ Update example.ts\n\nDone\n\n├─ Read example.ts\n└─ npm run build');
  });

  it('joins continuous text fragments without adding a newline and preserves logical newlines', () => {
    const layout = new ConversationSelectionLayout();
    layout.entries.set('first', { text: 'first line\nsecond ', fragments: [] });
    layout.entries.set('rest', { text: 'line', fragments: [] });
    const selection = new ConversationTextSelection(['first', 'rest'],
      { id: 'first', offset: 0 }, 'character', layout, new Set(['rest']));
    selection.extend({ id: 'rest', offset: 4 }, layout);
    expect(selection.text()).toBe('first line\nsecond line');
  });
});
describe('selection frame and visible projection', () => {
  it('commits a replacement once and skips identical ranges', () => {
    const node = textNode('hello world'), selection = new Selection();
    const changed = vi.fn();
    selection.onChange(changed);
    const range = new Range();
    range.setStart(node, 0); range.setEnd(node, 5);
    selection.setRange(range);
    expect(changed).toHaveBeenCalledTimes(1);
    const replacement = new Range();
    replacement.setStart(node, 0); replacement.setEnd(node, 5);
    selection.setRange(replacement);
    expect(changed).toHaveBeenCalledTimes(1);
    replacement.setEnd(node, 11);
    selection.setRange(replacement);
    expect(changed).toHaveBeenCalledTimes(2);
    selection.setRange();
    expect(changed).toHaveBeenCalledTimes(3);
    expect(selection.isCollapsed).toBe(true);
  });
  it('replaces queued motion within a frame, flushes on release, and cancels on close', () => {
    vi.useFakeTimers();
    const update = vi.fn(), frame = createSelectionFrame(update);
    for (let x = 0; x < 1000; x++) frame.queue({ x, y: 4 });
    expect(update).not.toHaveBeenCalled();
    vi.advanceTimersByTime(SELECTION_FRAME_MS);
    expect(update).toHaveBeenCalledTimes(1);
    expect(update).toHaveBeenCalledWith({ x: 999, y: 4 });
    frame.queue({ x: 10, y: 5 }); frame.flush();
    expect(update).toHaveBeenLastCalledWith({ x: 10, y: 5 });
    frame.queue({ x: 3, y: 2 }); frame.cancel();
    vi.advanceTimersByTime(SELECTION_FRAME_MS);
    expect(update).toHaveBeenCalledTimes(2);
  });

  it('DiffTextSelection.paint only highlights selected rows and never borrows a foreign range', () => {
    const mkEntry = (id: string, text: string, y: number) => {
      const leaf = textNode(text);
      const domNode: any = { nodeName: 'ink-text', childNodes: [leaf] };
      return {
        id,
        domNode,
        entry: {
          text,
          fragments: [{
            id,
            node: domNode,
            start: 0,
            text,
            bounds: { x: 0, y, width: text.length, height: 1 },
            leaves: [{ node: leaf, start: 0, end: text.length }],
          }],
        },
      };
    };

    const row0 = mkEntry('0', 'M src/a.ts +1', 0);
    const row1 = mkEntry('1', '-const alpha = 1;', 1);
    const row2 = mkEntry('2', '+const beta = 2;', 2);
    const row3 = mkEntry('3', 'M src/b.ts +1', 3);

    const layout = new ConversationSelectionLayout();
    (layout as any).clip = { x: 0, y: 0, width: 40, height: 10 };
    for (const r of [row0, row1, row2, row3]) layout.entries.set(r.id, r.entry);

    const visibleRows = new Map([
      [0, { visStart: 0, visLen: row0.entry.text.length }],
      [1, { visStart: 0, visLen: row1.entry.text.length }],
      [2, { visStart: 0, visLen: row2.entry.text.length }],
      [3, { visStart: 0, visLen: row3.entry.text.length }],
    ]);

    const selection = new Selection();
    const texts = [row0.entry.text, row1.entry.text, row2.entry.text, row3.entry.text];
    const diffSel = new DiffTextSelection({ row: 1, offset: 7 }, 'character', row => texts[row] ?? '');
    diffSel.extend({ row: 1, offset: 12 });

    const painted = diffSel.paint(layout, visibleRows, selection);
    expect(painted).not.toBeNull();
    expect(selection.isCollapsed).toBe(false);
    expect(selection.textRanges?.size).toBe(1);
    expect(selection.textRanges?.get(row1.domNode)).toEqual({ start: 7, end: 12 });
    expect(selection.textRanges?.has(row0.domNode)).toBe(false);
    expect(selection.textRanges?.has(row2.domNode)).toBe(false);
    expect(selection.textRanges?.has(row3.domNode)).toBe(false);

    // A foreign range already held on Ink Selection must not be borrowed when nothing is visible.
    const foreignNode = textNode('foreign text');
    const foreignRange = new Range();
    foreignRange.setStart(foreignNode, 0);
    foreignRange.setEnd(foreignNode, 6);
    selection.setRange(foreignRange);

    const offscreenSel = new DiffTextSelection({ row: 10, offset: 0 }, 'character', () => 'offscreen line');
    offscreenSel.extend({ row: 10, offset: 9 });
    const offscreenPainted = offscreenSel.paint(layout, visibleRows, selection);
    expect(offscreenPainted?.range).toBeUndefined();
    expect(selection.rangeCount).toBe(0);
    expect(selection.isCollapsed).toBe(true);
  });
});