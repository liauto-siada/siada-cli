import stringWidth from './terminalWidth.js';

export interface GitDiffRow {
  text: string;
  kind: 'plain' | 'header' | 'hunk' | 'add' | 'remove';
}

const segmenter = new Intl.Segmenter(undefined, { granularity: 'grapheme' });

function lineKind(line: string, inHunk: boolean): GitDiffRow['kind'] {
  if (line.startsWith('diff ') || !inHunk && (line.startsWith('--- ') || line.startsWith('+++ '))) return 'header';
  if (line.startsWith('@@')) return 'hunk';
  if (line.startsWith('+')) return 'add';
  if (line.startsWith('-')) return 'remove';
  return 'plain';
}

function sanitizeLine(line: string): string {
  return line.replaceAll('\t', '    ').replace(
    /[\x00-\x08\x0b-\x1f\x7f-\x9f\u061c\u200e\u200f\u202a-\u202e\u2066-\u2069]/g,
    character => {
      const code = character.charCodeAt(0);
      return code <= 0xff ? `\\x${code.toString(16).padStart(2, '0')}`
        : `\\u${code.toString(16).padStart(4, '0')}`;
    },
  );
}

function wrapLine(line: string, width: number): string[] {
  if (/^[\x20-\x7e]*$/.test(line)) {
    const rows: string[] = [];
    for (let start = 0; start < line.length; start += width) rows.push(line.slice(start, start + width));
    return rows.length ? rows : [''];
  }
  const rows: string[] = [];
  let row = '', used = 0;
  for (const { segment } of segmenter.segment(line)) {
    const size = stringWidth(segment);
    if (row && used + size > width) {
      rows.push(row);
      row = '';
      used = 0;
    }
    row += segment;
    used += size;
  }
  rows.push(row);
  return rows;
}

/** Split Git output into display lines without wrapping them. */
export function gitDiffLines(content: string): GitDiffRow[] {
  let inHunk = false;
  return content.replace(/\r\n/g, '\n').replace(/\n$/, '').split('\n').map(line => {
    if (line.startsWith('diff ')) inHunk = false;
    else if (line.startsWith('@@')) inHunk = true;
    return { text: sanitizeLine(line), kind: lineKind(line, inHunk) };
  });
}

/** Keep repository text literal while matching Ink's terminal-cell wrapping. */
export function gitDiffRows(content: string, columns: number): GitDiffRow[] {
  const width = Math.max(2, Math.floor(columns));
  return gitDiffLines(content).flatMap(line =>
    wrapLine(line.text, width).map(text => ({ text, kind: line.kind })));
}

/** Return the display-column slice [start, start + columns) without wrapping. */
export function sliceByWidth(text: string, start: number, columns: number): string {
  const left = Math.max(0, Math.floor(start));
  const width = Math.max(1, Math.floor(columns));
  if (/^[\x20-\x7e]*$/.test(text)) return text.slice(left, left + width);
  let position = 0;
  let used = 0;
  let output = '';
  for (const { segment } of segmenter.segment(text)) {
    const size = stringWidth(segment);
    if (position + size <= left) {
      position += size;
      continue;
    }
    if (position < left) {
      // Include a wide grapheme that straddles the left edge in full.
      if (used + size > width) break;
      output += segment;
      used += size;
      position += size;
      continue;
    }
    if (used + size > width) break;
    output += segment;
    used += size;
    position += size;
  }
  return output;
}

/** Return the UTF-16 character index where display-column `start` begins. */
export function sliceStartOffsetByWidth(text: string, start: number): number {
  const left = Math.max(0, Math.floor(start));
  if (left === 0) return 0;
  if (/^[\x20-\x7e]*$/.test(text)) return Math.min(text.length, left);
  let position = 0;
  let offset = 0;
  for (const { segment } of segmenter.segment(text)) {
    const size = stringWidth(segment);
    if (position + size <= left) {
      position += size;
      offset += segment.length;
      continue;
    }
    break;
  }
  return offset;
}

/** Shorten a path in the middle so the basename and repository root stay visible. */
export function middleTruncate(text: string, columns: number): string {
  const width = Math.max(4, Math.floor(columns));
  if (stringWidth(text) <= width) return text;
  const segments = [...segmenter.segment(text)].map(part => part.segment);
  const budget = width - 1;
  const headBudget = Math.max(1, Math.floor(budget * 0.4));
  let head = '';
  let headWidth = 0;
  for (const segment of segments) {
    const size = stringWidth(segment);
    if (headWidth + size > headBudget) break;
    head += segment;
    headWidth += size;
  }
  let tail = '';
  let tailWidth = 0;
  for (let index = segments.length - 1; index >= 0; index -= 1) {
    const segment = segments[index];
    const size = stringWidth(segment);
    if (tailWidth + size > budget - headWidth) break;
    tail = segment + tail;
    tailWidth += size;
  }
  return `${head}…${tail}`;
}