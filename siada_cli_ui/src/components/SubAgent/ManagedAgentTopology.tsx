import React, { useLayoutEffect, useRef, useState } from 'react';
import { Box, Text, getBoundingBox } from '@jrichman/ink';
import { agentCaption, agentLabel, agentStatusSymbol, agentTreeRows } from '../../utils/agentHierarchy.js';
import { useKeypress } from '../../hooks/useKeypress.js';
import { colors } from '../../utils/colors.js';
import { getActiveTheme } from '../../themes/index.js';
import type { DOMElement } from '@jrichman/ink';
import type { ManagedAgentView } from '../../hooks/useManagedAgents.js';

/** Keep the root visible above a single vertically scrolling descendant tree. */
export function ManagedAgentTopology({ agents, browseId, width, height, onBrowse, targetRef }: {
  agents: ManagedAgentView[]; browseId: string; width: number; height: number;
  onBrowse: (id: string) => void;
  targetRef: (id: string, run: () => void) => (node: DOMElement | null) => void;
}) {
  const root = agents.find(agent => agent.parentId === null);
  const rows = root ? agentTreeRows(agents, root.agent_id) : [];
  const limit = Math.max(0, height - 1);
  const maxOffset = Math.max(0, rows.length - limit);
  const [scrollTop, setScrollTop] = useState(0);
  const viewport = useRef<DOMElement>(null);
  const selected = rows.findIndex(row => row.agent.agent_id === browseId);
  useLayoutEffect(() => {
    setScrollTop(previous => {
      const offset = Math.min(previous, maxOffset);
      if (browseId === root?.agent_id) return 0;
      if (selected < 0 || limit === 0) return offset;
      if (selected < offset) return selected;
      if (selected >= offset + limit) return selected - limit + 1;
      return offset;
    });
  }, [browseId, root?.agent_id, selected, limit, maxOffset]);
  const offset = Math.min(scrollTop, maxOffset);
  useKeypress(key => {
    if (key.name !== 'wheelup' && key.name !== 'wheeldown' &&
      key.name !== 'pageup' && key.name !== 'pagedown') return;
    if (key.name === 'wheelup' || key.name === 'wheeldown') {
      const match = /^\x1b\[<\d+;(\d+);(\d+)M$/.exec(key.sequence);
      if (!match || !viewport.current) return;
      const bounds = getBoundingBox(viewport.current);
      const x = Number(match[1]) - 1, y = Number(match[2]) - 1;
      if (x < bounds.x || x >= bounds.x + bounds.width ||
        y < bounds.y || y >= bounds.y + bounds.height) return;
    }
    const step = key.name === 'pageup' || key.name === 'pagedown' ? Math.max(1, limit - 1) : 3;
    const direction = key.name === 'wheelup' || key.name === 'pageup' ? -1 : 1;
    setScrollTop(previous => Math.max(0, Math.min(maxOffset, previous + direction * step)));
  });
  if (!root) return <Box height={height} />;
  const overflowing = rows.length > limit && limit > 0;
  const labelWidth = Math.max(1, width - Number(overflowing));
  const thumbHeight = Math.max(1, Math.floor(limit * limit / Math.max(1, rows.length)));
  const thumbTop = maxOffset ? Math.round(offset / maxOffset * (limit - thumbHeight)) : 0;
  const selectedBg = getActiveTheme() === 'dark' ? '#273d55' : '#e0ecf8';
  return <Box height={height} width={width} flexDirection="column">
    <Box height={1}>
      <Box flexGrow={1} backgroundColor={browseId === root.agent_id ? selectedBg : undefined}
        ref={targetRef(`root:${root.agent_id}`, () => onBrowse(root.agent_id))}>
        <Text bold color={colors.content.secondary} wrap="truncate-end">{agentLabel(agentCaption(root), width)}</Text>
      </Box>
    </Box>
    <Box ref={viewport} height={limit} overflowY="hidden">
      <Box width={labelWidth} flexDirection="column" overflowX="hidden">
        {rows.slice(offset, offset + limit).map(({ agent, prefix }) => <Box key={agent.agent_id} height={1} flexShrink={0}
            backgroundColor={agent.agent_id === browseId ? selectedBg : undefined}
            ref={targetRef(`agent:${agent.agent_id}`, () => onBrowse(agent.agent_id))}>
            <Text bold={agent.agent_id === browseId} color={colors.content.secondary} wrap="truncate-end">
              {agentLabel(`${prefix}${agentStatusSymbol(agent.status)} ${agentCaption(agent)}`, labelWidth)}
            </Text>
        </Box>)}
        {rows.length === 0 && limit > 0 && <Text color={colors.content.tertiary} wrap="truncate-end">No child agents</Text>}
      </Box>
      {overflowing && <Box width={1} flexDirection="column">
        {Array.from({ length: limit }, (_, index) => <Text key={index} color={colors.content.tertiary}>
          {index >= thumbTop && index < thumbTop + thumbHeight ? '█' : '│'}
        </Text>)}
      </Box>}
    </Box>
  </Box>;
}