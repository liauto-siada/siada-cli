import { stripVTControlCharacters } from 'node:util';
import type { Message } from '../types/index.js';
import { displayWidth } from './terminalWidth.js';

export interface SearchEntry {
  message: Message;
  text: string;
}

export interface SearchHit {
  entry: SearchEntry;
  start: number;
  end: number;
}

export function cleanSearchText(text: string): string {
  return stripVTControlCharacters(text)
    .replace(/\r\n?/g, '\n')
    .replace(/\t/g, '    ')
    .replace(/[\x00-\x08\x0b-\x1f\x7f-\x9f]/g, '');
}

const entryCache = new WeakMap<Message, SearchEntry>();

export function indexConversation(messages: readonly Message[]): SearchEntry[] {
  return messages.map(message => {
    const cached = entryCache.get(message);
    if (cached) return cached;
    const shell = message.metadata?.shellExecution;
    const text = [message.content, shell?.command, shell?.stdout, shell?.stderr]
      .filter(Boolean).filter((part, index, parts) => parts.indexOf(part) === index).join('\n');
    const entry = { message, text: cleanSearchText(text) };
    entryCache.set(message, entry);
    return entry;
  });
}

/** Find literal occurrences, newest message and latest occurrence first. */
export function findConversationHits(entries: readonly SearchEntry[], query: string): SearchHit[] {
  const term = query.trim();
  if (!term) return [];
  const pattern = new RegExp(term.replace(/[.*+?^${}()|[\]\\]/g, '\\$&'), 'giu');
  const hits: SearchHit[] = [];
  for (const entry of entries) {
    for (const match of entry.text.matchAll(pattern)) {
      hits.push({ entry, start: match.index, end: match.index + match[0].length });
    }
  }
  return hits.reverse();
}

const graphemes = new Intl.Segmenter(undefined, { granularity: 'grapheme' });

/** Wrap only the selected message, retaining source offsets for highlight and centering. */
export function searchContextRows(text: string, columns: number): Array<{ start: number; end: number }> {
  const rows: Array<{ start: number; end: number }> = [];
  let start = 0;
  let cells = 0;
  for (const { segment, index } of graphemes.segment(text)) {
    if (segment === '\n') {
      rows.push({ start, end: index });
      start = index + 1;
      cells = 0;
      continue;
    }
    const width = displayWidth(segment);
    if (cells && cells + width > columns) {
      rows.push({ start, end: index });
      start = index;
      cells = 0;
    }
    cells += width;
  }
  rows.push({ start, end: text.length });
  return rows;
}