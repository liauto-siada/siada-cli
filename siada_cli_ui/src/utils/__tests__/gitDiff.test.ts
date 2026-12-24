import { describe, expect, it } from 'vitest';
import { gitDiffLines, gitDiffRows, middleTruncate, sliceByWidth } from '../gitDiff.js';
import stringWidth from '../terminalWidth.js';

describe('literal Git diff presentation', () => {
  it('preserves metadata, hunk boundaries, and signs that resemble file headers', () => {
    const text = [
      'diff --git a/a.txt b/a.txt', '--- a/a.txt', '+++ b/a.txt',
      '@@ -1 +1 @@', '--- removed text', '+++ added text',
      'diff --git a/b.bin b/b.bin', 'Binary files a/b.bin and b/b.bin differ',
    ].join('\n');
    const rows = gitDiffRows(text, 100);
    expect(rows.map(row => row.text).join('\n')).toBe(text);
    expect(rows.map(row => row.kind)).toEqual([
      'header', 'header', 'header', 'hunk', 'remove', 'add', 'header', 'plain',
    ]);
  });

  it('wraps wide characters, emoji and tabs without exceeding the terminal columns', () => {
    const original = '+中文👨‍👩‍👧‍👦\tcode';
    const rows = gitDiffRows(original, 8);
    expect(rows.map(row => row.text).join('')).toBe(original.replaceAll('\t', '    '));
    expect(rows.every(row => stringWidth(row.text) <= 8)).toBe(true);
    expect(rows.every(row => row.kind === 'add')).toBe(true);
  });

  it('renders terminal and bidirectional controls as visible text', () => {
    const rows = gitDiffRows('+a\x1b]52;clipboard\x07\u202eb', 100);
    expect(rows[0].text).toBe('+a\\x1b]52;clipboard\\x07\\u202eb');
    expect(rows[0].text).not.toContain('\x1b');
  });

  it('keeps blank context rows and normalizes line endings', () => {
    expect(gitDiffRows('@@ -1 +1 @@\r\n \r\n+new\r\n', 80).map(row => row.text))
      .toEqual(['@@ -1 +1 @@', ' ', '+new']);
  });

  it('handles a long ASCII line without word-diff computation', () => {
    const text = '+' + 'x'.repeat(120_000);
    const rows = gitDiffRows(text, 80);
    expect(rows.map(row => row.text).join('')).toBe(text);
    expect(rows.every(row => row.text.length <= 80)).toBe(true);
  });
});

describe('unwrapped diff lines', () => {
  it('splits long lines without wrapping them', () => {
    const long = '+' + 'x'.repeat(200);
    const lines = gitDiffLines(`${long}\n@@ -1 +1 @@\n context`);
    expect(lines.map(line => line.text)).toEqual([long, '@@ -1 +1 @@', ' context']);
    expect(lines.map(line => line.kind)).toEqual(['add', 'hunk', 'plain']);
  });

  it('slices display columns for ASCII and wide characters', () => {
    expect(sliceByWidth('abcdef', 2, 3)).toBe('cde');
    expect(sliceByWidth('+中文abc', 1, 3)).toBe('中');
    expect(sliceByWidth('+中文abc', 1, 4)).toBe('中文');
    expect(sliceByWidth('+中文abc', 3, 3)).toBe('文a');
    expect(sliceByWidth('+中文abc', 5, 3)).toBe('abc');
    expect(sliceByWidth('abc', 10, 3)).toBe('');
    expect(sliceByWidth('assets/👨‍👩‍👧‍👦/banner.png', 7, 2)).toBe('👨‍👩‍👧‍👦');
  });
});

describe('path truncation', () => {
  it('keeps the basename and stays inside the column budget', () => {
    const path = 'very/long/directory/structure/with/a/file-name.ts';
    const short = middleTruncate(path, 24);
    expect(stringWidth(short)).toBeLessThanOrEqual(24);
    expect(short).toContain('…');
    expect(short).toContain('file-name');
    expect(middleTruncate('a.ts', 24)).toBe('a.ts');
  });

  it('accounts for wide characters and grapheme clusters', () => {
    const short = middleTruncate('目录/子目录/中文文件名.ts', 12);
    expect(stringWidth(short)).toBeLessThanOrEqual(12);
    expect(short).toContain('…');
    const emoji = middleTruncate('assets/👨‍👩‍👧‍👦/banner.png', 14);
    expect(stringWidth(emoji)).toBeLessThanOrEqual(14);
  });
});