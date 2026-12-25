import React, { useMemo, useState } from 'react';
import { Box, Text } from '@jrichman/ink';
import { isClipboardPasteKey, isRightClickPasteKey, useClipboard } from '../../hooks/useClipboard.js';
import { useKeypress, type Key } from '../../hooks/useKeypress.js';
import { t } from '../../i18n/index.js';
import type { Message } from '../../types/index.js';
import {
  cleanSearchText, findConversationHits, indexConversation, searchContextRows, type SearchHit,
} from '../../utils/conversationSearch.js';
import { clipToColumns, displayWidth } from '../../utils/terminalWidth.js';
import { applyShortcutKey } from '../Input/shortcutKeymap.js';
import { useEnhancedTextBuffer } from '../Input/TextBuffer.js';
import { cpSlice } from '../Input/textUtils.js';

function plain(key: Key): boolean {
  return !key.ctrl && !key.alt && !key.cmd && !key.shift;
}

export function isConversationSearchKey(key: Key): boolean {
  return key.name === 'f' && key.ctrl && !key.alt && !key.cmd && !key.shift;
}

function wrapIndex(index: number, count: number): number {
  return (index % count + count) % count;
}

function sameHit(left: SearchHit, right: SearchHit | undefined): boolean {
  return Boolean(right && left.start === right.start && left.entry.message.id === right.entry.message.id);
}

const singleLine = (value: string) => cleanSearchText(value).replace(/\n+/g, ' ');

export function ConversationSearch({ messages, width, height, onClose }: {
  messages: readonly Message[];
  width: number;
  height: number;
  onClose: () => void;
}) {
  const buffer = useEnhancedTextBuffer({ width: 10_000, height: 1 });
  const query = buffer.text.trim();
  const clipboard = useClipboard({
    active: true, owner: `${buffer.text}\0${buffer.cursorCol}`,
    onPaste: content => { if (content.kind === 'text') buffer.insert(singleLine(content.text)); },
  });
  const searching = query.length > 0;
  const entries = useMemo(() => searching ? indexConversation(messages) : [], [messages, searching]);
  const hits = useMemo(() => findConversationHits(entries, query), [entries, query]);
  const [selection, setSelection] = useState<{ query: string; hit: SearchHit }>();
  const selectedIndex = selection?.query === query ? hits.findIndex(hit => sameHit(hit, selection.hit)) : -1;
  const index = Math.max(0, selectedIndex);
  const hit = hits[index];
  const text = hit?.entry.text;
  const columns = Math.max(2, width - 2);
  const rows = useMemo(() => text === undefined ? [] : searchContextRows(text, columns), [text, columns]);
  const pageRows = Math.max(1, height - 4);
  const maxTop = Math.max(0, rows.length - pageRows);
  const matchRow = hit ? rows.findIndex(row => row.end > hit.start) : 0;
  const clampTop = (row: number) => Math.max(0, Math.min(maxTop, row));
  const [page, setPage] = useState<{ hit: SearchHit; query: string; width: number; top: number }>();
  const top = page?.query === query && sameHit(page.hit, hit) && page.width === columns
    ? clampTop(page.top) : clampTop(matchRow - Math.floor(pageRows / 2));

  useKeypress(key => {
    if (key.name === 'escape' || isConversationSearchKey(key) || key.ctrl && key.name === 'c') {
      onClose();
      return;
    }
    if (plain(key) && ['up', 'down', 'return', 'enter'].includes(key.name)) {
      if (hits.length) {
        const delta = key.name === 'down' ? -1 : 1;
        setSelection(previous => {
          const previousIndex = previous?.query === query ? hits.findIndex(candidate => sameHit(candidate, previous.hit)) : -1;
          return { query, hit: hits[wrapIndex(Math.max(0, previousIndex) + delta, hits.length)] };
        });
        setPage(undefined);
      }
      return;
    }
    if (hit && plain(key) && ['pageup', 'pagedown', 'wheelup', 'wheeldown'].includes(key.name)) {
      const step = key.name.startsWith('page') ? Math.max(1, pageRows - 1) : 3;
      const delta = key.name.endsWith('up') ? -step : step;
      setSelection({ query, hit });
      setPage(previous => ({ hit, query, width: columns,
        top: clampTop((previous?.query === query && sameHit(previous.hit, hit) && previous.width === columns
          ? previous.top : top) + delta),
      }));
      return;
    }
    clipboard.onKey(key);
    if (isClipboardPasteKey(key)) clipboard.paste(false);
    else if (isRightClickPasteKey(key)) clipboard.pasteOnRightClick();
    else applyShortcutKey(key.name === 'paste' ? { ...key, sequence: singleLine(key.sequence) } : key,
      buffer, { onSubmit: () => {}, copyText: clipboard.copy });
  });

  const prompt = t('搜索: ', 'Find: ');
  const cursor = '█';
  const available = Math.max(1, columns - displayWidth(prompt) - displayWidth(cursor));
  const before = cpSlice(buffer.text, 0, buffer.cursorCol);
  const left = before.slice(searchContextRows(before, available).at(-1).start);
  const right = clipToColumns(cpSlice(buffer.text, buffer.cursorCol), available - displayWidth(left));
  const label = hit && cleanSearchText(hit.entry.message.author || hit.entry.message.type).replace(/\n/g, ' ');

  return <Box height={height} paddingX={1} flexDirection="column" overflow="hidden" opaque>
    <Text bold wrap="truncate-end">{t('搜索当前会话', 'Search current conversation')}</Text>
    <Text wrap="truncate-end">{prompt}{left}<Text color="cyan">{cursor}</Text>{right}</Text>
    <Text dimColor wrap="truncate-end">{clipboard.message || (hit
      ? `${index + 1}/${hits.length} · ${label} · ${top + 1}–${Math.min(rows.length, top + pageRows)}/${rows.length}`
      : query ? t('没有匹配结果', 'No matches') : t('输入关键词开始搜索', 'Type to search'))}</Text>
    <Box flexDirection="column" height={pageRows} flexShrink={0} overflow="hidden">
      {hit && rows.slice(top, top + pageRows).map(({ start, end }) => {
        const from = Math.max(start, hit.start);
        const to = Math.min(end, hit.end);
        return <Text key={start} wrap="truncate-end">{from < to
          ? <>{text.slice(start, from)}<Text inverse>{text.slice(from, to)}</Text>{text.slice(to, end)}</>
          : text.slice(start, end) || ' '}</Text>;
      })}
    </Box>
    <Text dimColor wrap="truncate-end">{t('Esc 关闭 · ↑↓ 切换 · PgUp/PgDn 查看上下文',
      'Esc close · ↑↓ matches · PgUp/PgDn context')}</Text>
  </Box>;
}