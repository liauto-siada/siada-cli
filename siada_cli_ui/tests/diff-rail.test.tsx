import './helpers/chineseLocale.js';
import React from 'react';
import chalk from 'chalk';
import { PassThrough } from 'node:stream';
import { stripVTControlCharacters } from 'node:util';
import { Text, render } from '@jrichman/ink';
import { afterEach, describe, expect, it, vi } from 'vitest';
import { MainLayout, type MainLayoutProps } from '../src/components/layouts/MainLayout.js';
import {
  DIFF_PANE_DEFAULT_WIDTH, DIFF_RAIL_WIDTH, clampDiffPaneWidth,
} from '../src/components/diff/DiffRail.js';
import { AppProvider } from '../src/store/context.js';
import { colors } from '../src/utils/colors.js';
import type { Key } from '../src/hooks/useKeypress.js';
import type { Message } from '../src/types/index.js';
import { sliceByWidth } from '../src/utils/gitDiff.js';

const dimensions = vi.hoisted(() => ({ columns: 80, rows: 24 }));
const handlers = new Set<(key: Key) => void>();
vi.mock('../src/hooks/useTerminalSize.js', () => ({ useTerminalSize: () => dimensions }));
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

const messages: Message[] = Array.from({ length: 6 }, (_, index): Message => ({
  id: `answer-${index}`, type: 'agent', author: 'Synthetic', timestamp: '',
  content: `RAIL_ROW_${index}`, metadata: { subtype: 'answer' },
}));

/** The dark gray highlight, independent of the active theme's palette. */
const accent = new RegExp(`\\x1b\\[38;2;${[1, 3, 5]
  .map(index => parseInt(colors.gray[500].slice(index, index + 2), 16)).join(';')}m┃`);

let app: ReturnType<typeof render> | undefined;
const originalLevel = chalk.level;
afterEach(() => {
  app?.unmount(); app?.cleanup(); app = undefined;
  handlers.clear(); chalk.level = originalLevel;
  dimensions.columns = 80;
});

type PointerName = 'mousemove' | 'mouseclick' | 'mouserelease';

/** SGR reports are one-based, exactly like the terminal sends them. */
function pointer(name: PointerName, x: number, y: number, dragging = false) {
  const key: Key = {
    name, ctrl: false, cmd: false, alt: false, shift: false, insertable: false,
    sequence: `\x1b[<${name === 'mousemove' ? (dragging ? 32 : 35) : 0};${x};${y}${name === 'mouserelease' ? 'm' : 'M'}`,
  };
  [...handlers].forEach(handler => handler(key));
}

/** Press and release in one cell: a complete click. */
function click(x: number, y: number) {
  pointer('mouseclick', x, y);
  pointer('mouserelease', x, y);
}

type Props = Partial<MainLayoutProps> & { onToggleDiff: () => void };

function mount(props: Props) {
  chalk.level = 3;
  const stdout = Object.assign(new PassThrough(), dimensions);
  const frames: { raw: string; plain: string }[] = [];
  const view = (next: Props) => <AppProvider><MainLayout messages={messages}
    workingDir="/synthetic/project" onSendMessage={() => {}} model="synthetic" {...next} />
  </AppProvider>;
  app = render(view(props), {
    stdout, stdin: new PassThrough(), patchConsole: false, exitOnCtrlC: false,
    alternateBuffer: true, maxFps: 0,
    onRender: ({ output }) => frames.push({ raw: output, plain: stripVTControlCharacters(output) }),
  });
  return { frames, rerender: (next: Props) => app!.rerender(view(next)) };
}

const bodyRows = dimensions.rows - 1;
const middleRow = Math.floor(bodyRows / 2);

/** The cells a column occupies on every body row of the latest frame. */
function column(frames: { plain: string }[], x: number): string[] {
  return frames.at(-1)!.plain.split('\n').slice(0, bodyRows)
    .map(line => sliceByWidth(line, x, 1));
}

const blank = (frames: { plain: string }[], x: number) =>
  column(frames, x).every(cell => cell === ' ' || cell === '');

/** The hovered handle: a dark gray stroke holding half of the two-cell hint. */
const hoveredRail = (arrow: string) => {
  const rows = Array<string>(bodyRows).fill('┃');
  rows[middleRow] = arrow;
  return rows;
};

const pane = ({ width }: { width: number }) => <Text>{`PANE_WIDTH_${width}`}</Text>;

describe('diff pane edge handle', () => {
  it('opens the pane from the transparent strip on the window edge', async () => {
    const toggleDiff = vi.fn();
    const { frames } = mount({ onToggleDiff: toggleDiff });
    await vi.waitFor(() => expect(frames.at(-1)!.plain).toContain('RAIL_ROW_0'));

    const edge = dimensions.columns - DIFF_RAIL_WIDTH;
    // Idle: the strip owns one column but draws nothing.
    expect(blank(frames, edge)).toBe(true);

    // The conversation keeps its own cells.
    click(edge, 3);
    expect(toggleDiff).not.toHaveBeenCalled();

    // The handle and everything past it light up, chevrons pointing left.
    pointer('mousemove', dimensions.columns + 1, 3);
    await vi.waitFor(() => expect(column(frames, edge)).toEqual(hoveredRail('«')));
    expect(frames.at(-1)!.raw).toMatch(accent);
    expect(toggleDiff).not.toHaveBeenCalled();

    // Clicking the handle, or the margin past it, opens the pane.
    click(dimensions.columns, 3);
    expect(toggleDiff).toHaveBeenCalledTimes(1);
    click(dimensions.columns + 1, 3);
    expect(toggleDiff).toHaveBeenCalledTimes(2);
  });

  it('resizes the docked pane from its edge and collapses from the chevron', async () => {
    dimensions.columns = 200;
    const toggleDiff = vi.fn();
    const resize = vi.fn();
    const paneWidth = clampDiffPaneWidth(DIFF_PANE_DEFAULT_WIDTH, dimensions.columns);
    const edge = dimensions.columns - paneWidth - DIFF_RAIL_WIDTH;
    const { frames } = mount({
      onToggleDiff: toggleDiff, onResizeDiff: resize, diffPaneWidth: paneWidth, diffPane: pane,
    });
    await vi.waitFor(() => expect(frames.at(-1)!.plain).toContain(`PANE_WIDTH_${paneWidth}`));

    // The docked edge is the pane separator, so it always draws a thin line.
    expect(column(frames, edge)).toEqual(Array(bodyRows).fill('│'));
    expect(frames.at(-1)!.raw).not.toMatch(accent);

    // Dragging the border reports the columns the pane should take.
    pointer('mouseclick', edge + 1, 3);
    pointer('mousemove', edge + 1 - 20, 3, true);
    expect(resize).toHaveBeenLastCalledWith(dimensions.columns - 1 - (edge - 20));
    pointer('mousemove', 40, 3, true);
    expect(resize).toHaveBeenLastCalledWith(dimensions.columns - 1 - 39);
    pointer('mouserelease', 40, 3);
    // A drag never collapses: the border belongs to the resize gesture.
    expect(toggleDiff).not.toHaveBeenCalled();

    // Hover after an unreported release cannot resize or toggle the pane.
    resize.mockClear();
    pointer('mouseclick', edge + 1, middleRow + 1);
    pointer('mousemove', edge + 1 - 20, middleRow + 1);
    pointer('mouserelease', edge + 1, middleRow + 1);
    expect(resize).not.toHaveBeenCalled();
    expect(toggleDiff).not.toHaveBeenCalled();

    // Hovering highlights the edge with the direction chevron.
    pointer('mousemove', edge + 1, 3);
    await vi.waitFor(() => expect(column(frames, edge)).toEqual(hoveredRail('»')));

    // A click away from the chevron only focuses the drag target.
    click(edge + 1, 3);
    expect(toggleDiff).not.toHaveBeenCalled();

    // Only the chevron in the middle of the edge collapses the pane.
    click(edge + 1, middleRow + 1);
    expect(toggleDiff).toHaveBeenCalledTimes(1);
  });

  it('drops the highlight when the handle moves to the other edge', async () => {
    const toggleDiff = vi.fn();
    const paneWidth = clampDiffPaneWidth(DIFF_PANE_DEFAULT_WIDTH, dimensions.columns);
    const { frames, rerender } = mount({
      onToggleDiff: toggleDiff, diffPaneWidth: paneWidth, diffPane: pane,
    });
    await vi.waitFor(() => expect(frames.at(-1)!.plain).toContain(`PANE_WIDTH_${paneWidth}`));
    pointer('mousemove', dimensions.columns - paneWidth, 3);
    await vi.waitFor(() => expect(frames.at(-1)!.raw).toMatch(accent));

    // The pane closes and the handle returns to the window edge; the highlight
    // must not follow the pointer position it was measured at.
    rerender({ onToggleDiff: toggleDiff });
    await vi.waitFor(() => expect(blank(frames, dimensions.columns - DIFF_RAIL_WIDTH)).toBe(true));
    expect(frames.at(-1)!.raw).not.toMatch(accent);
  });

  it('stays inert while a pane owns the screen', async () => {
    const toggleDiff = vi.fn();
    const { frames } = mount({
      onToggleDiff: toggleDiff, demoOverlayHeight: 6,
      demoOverlay: <Text>{'MODAL_MARKER'}</Text>,
    });
    await vi.waitFor(() => expect(frames.at(-1)!.plain).toContain('MODAL_MARKER'));

    pointer('mousemove', dimensions.columns, 3);
    click(dimensions.columns, 3);
    expect(blank(frames, dimensions.columns - DIFF_RAIL_WIDTH)).toBe(true);
    expect(toggleDiff).not.toHaveBeenCalled();
  });
});

describe('docked pane width', () => {
  it('keeps the pane between 60 columns and half of the terminal', () => {
    expect(clampDiffPaneWidth(200, 200)).toBe(100);
    expect(clampDiffPaneWidth(10, 200)).toBe(60);
    expect(clampDiffPaneWidth(80, 200)).toBe(80);
    expect(clampDiffPaneWidth(79.6, 200)).toBe(80);
    // A narrow terminal cannot host the floor, so the ceiling wins.
    expect(clampDiffPaneWidth(80, 100)).toBe(50);
    expect(clampDiffPaneWidth(10, 100)).toBe(50);
  });
});
