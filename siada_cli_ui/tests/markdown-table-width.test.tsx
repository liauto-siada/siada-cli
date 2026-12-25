import React from 'react';
import { PassThrough } from 'node:stream';
import { Box, render } from '@jrichman/ink';
import stringWidth from 'string-width';
import { describe, expect, it, vi } from 'vitest';
import { MarkdownText } from '../src/components/common/MarkdownText.js';

const table = [
  '| 章节 | 内容 |',
  '| --- | --- |',
  '| 0. 术语与背景 | dsh / ACP / 渠道 / gap 标记定义，以及「为什么两件事绑在一起」 |',
  '| 1. 目标与范围 | 三阶段目标 + 4 条非目标 |',
].join('\n');

function layout(contentWidth: number) {
  return (
    <Box paddingLeft={2} width={contentWidth + 2} flexDirection="column">
      <MarkdownText content={table} availableWidth={contentWidth} />
    </Box>
  );
}

describe('Markdown table layout', () => {
  it('lays tables out for the available column instead of the whole terminal', async () => {
    // A wide terminal with a docked pane: the table must target the narrowed
    // conversation column, or Ink wraps its border strings and breaks the rows.
    const stdout = Object.assign(new PassThrough(), { columns: 120, rows: 30 });
    let output = '';
    const app = render(layout(60), {
      stdout, stdin: new PassThrough(), patchConsole: false, exitOnCtrlC: false, maxFps: 0,
      onRender: ({ output: frame }) => { output = frame.replace(/\x1b\[[0-9;]*m/g, ''); },
    });
    try {
      await vi.waitFor(() => expect(output).toContain('dsh / ACP'));
      const lines = output.split('\n').map(line => line.trimEnd());
      const top = lines.find(line => line.includes('┌'));
      const bottom = lines.find(line => line.includes('└'));
      expect(top, output).toBeDefined();
      expect(top!.endsWith('┐'), output).toBe(true);
      expect(bottom, output).toBeDefined();
      expect(bottom!.endsWith('┘'), output).toBe(true);
      expect(stringWidth(top!)).toBeLessThanOrEqual(62);

      const rows = lines.filter(line => line.trimStart().startsWith('│'));
      expect(rows.length).toBeGreaterThan(0);
      for (const row of rows) {
        expect(row.match(/│/g), output).toHaveLength(3);
        expect(stringWidth(row)).toBeLessThanOrEqual(62);
      }
    } finally {
      app.unmount();
      app.cleanup();
    }
  });

  it('re-renders the table when the available column widens', async () => {
    const stdout = Object.assign(new PassThrough(), { columns: 120, rows: 30 });
    let output = '';
    const options = {
      stdout, stdin: new PassThrough(), patchConsole: false, exitOnCtrlC: false, maxFps: 0,
      onRender: ({ output: frame }: { output: string }) => { output = frame.replace(/\x1b\[[0-9;]*m/g, ''); },
    };
    const topBorder = () => output.split('\n').map(line => line.trimEnd()).find(line => line.includes('┌')) ?? '';
    const app = render(layout(60), options);
    try {
      await vi.waitFor(() => expect(output).toContain('dsh / ACP'));
      const narrowTop = topBorder();
      expect(narrowTop.endsWith('┐'), output).toBe(true);
      app.rerender(layout(110));
      await vi.waitFor(() => {
        const wideTop = topBorder();
        expect(wideTop.endsWith('┐'), output).toBe(true);
        expect(stringWidth(wideTop)).toBeGreaterThan(stringWidth(narrowTop));
      });
    } finally {
      app.unmount();
      app.cleanup();
    }
  });
});
