import React, { useEffect, useRef, useState } from 'react';
import { Box, Text, getBoundingBox, type DOMElement } from '@jrichman/ink';
import { useKeypress } from '../../hooks/useKeypress.js';
import { useThemeVersion } from '../../themes/index.js';
import { colors } from '../../utils/colors.js';
import { sgrMouseMotionButton, SGR_HOVER, SGR_LEFT_DRAG } from '../../utils/terminalMouse.js';

/**
 * Width of the pointer handle that opens and closes the docked /diff pane.
 * One cell is a thin, scrollbar-like strip that never covers content.
 */
export const DIFF_RAIL_WIDTH = 1;

/** Docked pane width used until the user drags its left edge. */
export const DIFF_PANE_DEFAULT_WIDTH = 80;

/** Docked pane width floor: below this the file list and patches are useless. */
export const DIFF_PANE_MIN_WIDTH = 60;

/**
 * Keep a docked pane inside the space it may use: never narrower than
 * {@link DIFF_PANE_MIN_WIDTH} and never wider than half of the terminal, so the
 * conversation always keeps its own room. Narrow terminals that cannot host the
 * floor collapse to the half-width ceiling instead.
 */
export function clampDiffPaneWidth(width: number, columns: number): number {
  const maximum = Math.max(1, Math.floor(columns / 2));
  const minimum = Math.min(DIFF_PANE_MIN_WIDTH, maximum);
  return Math.min(maximum, Math.max(minimum, Math.round(width)));
}

/**
 * The idle separator and the heavier stroke the pointer turns it into. The
 * highlight stays a dark gray so it never glares against the conversation, and
 * the double chevron at its middle sits inside the line's own cell so it stays
 * centred on it.
 */
const RAIL_LINE = '│';
const RAIL_BAR = '┃';
const RAIL_OPEN = '«';
const RAIL_CLOSE = '»';

/**
 * Pointer handle for the docked /diff pane.
 *
 * `closed` is the transparent strip on the terminal's right edge that reveals
 * the pane. `docked` is the pane's left separator: press and drag it to resize
 * the pane, or click the chevron in its middle to hide the pane again. Both
 * light up under the pointer so the edge reads as a control instead of frame
 * decoration.
 */
export function DiffRail({ variant, height, columns, active = true, onToggle, onResize }: {
  variant: 'closed' | 'docked';
  height: number;
  /** Terminal width, needed to turn the pointer column into a pane width. */
  columns: number;
  /** Modals own the screen while open; the handle stays inert behind them. */
  active?: boolean;
  /** Missing when the host cannot open a pane (test fixtures, previews). */
  onToggle?: () => void;
  /** Docked only: report the dragged pane width for the host to clamp. */
  onResize?: (width: number) => void;
}) {
  useThemeVersion();
  const rootRef = useRef<DOMElement | null>(null);
  const [hovered, setHovered] = useState(false);
  const pressed = useRef<{ x: number; y: number; moved: boolean } | null>(null);
  const interactive = Boolean(onToggle) && active;
  const rows = Math.max(0, height);
  const middle = Math.floor(rows / 2);
  const draggable = variant === 'docked' && onResize !== undefined;

  // A variant swap or a modal invalidates the pointer position recorded for
  // the previous layout, so a stale highlight or drag must not survive it.
  useEffect(() => {
    setHovered(false);
    pressed.current = null;
  }, [variant, interactive]);

  useKeypress(key => {
    const point = /^\x1b\[<(\d+);(\d+);(\d+)[Mm]$/.exec(key.sequence);
    if (!point) return;
    const node = rootRef.current;
    if (!node) return;
    const x = Number(point[2]) - 1;
    const y = Number(point[3]) - 1;
    const box = getBoundingBox(node);
    const row = y - box.y;
    // The closed handle is the window edge, so everything at or past its column
    // belongs to it; the docked one must not swallow the pane beside it.
    const inside = row >= 0 && row < box.height && (variant === 'closed'
      ? x >= box.x
      : x >= box.x && x < box.x + box.width);

    if (key.name === 'mousemove') {
      const button = sgrMouseMotionButton(key.sequence);
      if (button === SGR_HOVER) pressed.current = null;
      const drag = pressed.current;
      if (drag) {
        if (button !== SGR_LEFT_DRAG) return;
        drag.moved ||= x !== drag.x || y !== drag.y;
        if (drag.moved && draggable) {
          // The border follows the pointer: the pane takes every column to its
          // right, so its width is the distance from the pointer to the edge.
          setHovered(true);
          onResize(columns - DIFF_RAIL_WIDTH - x);
        }
        return;
      }
      setHovered(inside);
      return;
    }
    if (key.name === 'mouseclick') {
      pressed.current = inside ? { x, y, moved: false } : null;
      return;
    }
    if (key.name === 'mouserelease') {
      const press = pressed.current;
      pressed.current = null;
      // The docked pane only collapses from the chevron cell: every other cell
      // of the border belongs to the drag gesture.
      if (press && !press.moved && (variant === 'closed' || row === middle)) onToggle?.();
    }
  }, { isActive: interactive });

  const highlighted = interactive && hovered;
  // The docked column is the pane separator, so it always draws. Hovering
  // thickens the stroke and drops the direction chevron into its middle; the
  // closed edge stays blank until the pointer reveals it against the window edge.
  const chevron = variant === 'closed' ? RAIL_OPEN : RAIL_CLOSE;
  const line = variant === 'docked' || highlighted
    ? Array.from({ length: rows }, (_, index) => highlighted
        ? index === middle ? chevron : RAIL_BAR
        : RAIL_LINE).join('\n')
    : null;
  return <Box ref={rootRef} width={DIFF_RAIL_WIDTH} height={height} flexShrink={0}
    flexDirection="column" overflow="hidden">
    {line !== null && <Text color={highlighted ? colors.gray[500] : colors.content.border}>{line}</Text>}
  </Box>;
}
