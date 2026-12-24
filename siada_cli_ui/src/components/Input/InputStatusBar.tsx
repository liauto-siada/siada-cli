import React from 'react';
import { Box, Text } from '@jrichman/ink';
import stringWidth from 'string-width';

export interface StatusSegment { key: string; text: string; group: number }
const ITEM_SEPARATOR = '  ';
const GROUP_SEPARATOR = '  │  ';
const segmenter = new Intl.Segmenter(undefined, { granularity: 'grapheme' });

function joinSegments(segments: StatusSegment[]): string {
  return segments.map((segment, index) => (index === 0 ? ''
    : segments[index - 1].group === segment.group ? ITEM_SEPARATOR : GROUP_SEPARATOR) + segment.text).join('');
}

function clip(text: string, columns: number): string {
  const clean = text.replace(/[\x00-\x1f\x7f]/g, ' ');
  if (columns <= 0) return '';
  if (stringWidth(clean) <= columns) return clean;
  let result = '';
  for (const { segment } of segmenter.segment(clean)) {
    if (stringWidth(result + segment) > columns - 1) break;
    result += segment;
  }
  return result + '…';
}

export function fitStatusSegments(parts: StatusSegment[], columns: number): string {
  let segments = parts;
  const fits = () => stringWidth(joinSegments(segments)) <= columns;
  const removeIfNeeded = (keep: (segment: StatusSegment) => boolean) => {
    if (fits()) return;
    const remaining = segments.filter(keep);
    if (remaining.length) segments = remaining;
  };
  removeIfNeeded(segment => segment.group !== 2 || segment.key === 'total_cost');
  removeIfNeeded(segment => segment.key !== 'cost_time');
  // Discard cost before cache metrics, and Git/workspace metadata last.
  removeIfNeeded(segment => segment.group !== 2);
  removeIfNeeded(segment => segment.key !== 'hit_rate');
  removeIfNeeded(segment => !['git_branch', 'workspace'].includes(segment.key));
  if (!fits()) {
    const model = segments.find(segment => segment.key === 'model');
    if (model) {
      const otherWidth = stringWidth(joinSegments(segments.filter(segment => segment !== model)));
      const modelWidth = Math.max(0, columns - otherWidth - (segments.length > 1 ? 2 : 0));
      segments = segments.flatMap(segment => segment !== model ? [segment]
        : modelWidth > 0 ? [{ ...segment, text: clip(segment.text, modelWidth) }] : []);
    }
  }
  return clip(joinSegments(segments), columns);
}

/** Explicit column allocations and one physical row prevent wrapping into navigation. */
export function InputStatusBar({ width, segments, right }: {
  width: number; segments: StatusSegment[]; right: string | null;
}) {
  const inner = Math.max(0, width - 2);
  const balance = segments.find(segment => segment.key === 'balance');
  const minimumLeft = balance ? stringWidth(balance.text) + 10
    : Math.min(stringWidth(joinSegments(segments)), 20);
  const rightWidth = right ? Math.min(stringWidth(right), Math.max(0, inner - minimumLeft - 2)) : 0;
  const leftWidth = Math.max(0, inner - rightWidth - (rightWidth ? 2 : 0));
  return <Box width={width} paddingX={1} height={1} flexShrink={0} overflow="hidden">
    <Box width={leftWidth} flexShrink={0}>
      <Text wrap="truncate-end">{fitStatusSegments(segments, leftWidth)}</Text>
    </Box>
    {rightWidth > 0 && <Box width={rightWidth} marginLeft={2} flexShrink={0}>
      <Text color="cyan" dimColor wrap="truncate-end">{clip(right!, rightWidth)}</Text>
    </Box>}
  </Box>;
}