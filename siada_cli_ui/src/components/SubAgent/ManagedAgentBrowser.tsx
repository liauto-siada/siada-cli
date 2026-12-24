import React, { useEffect, useState } from 'react';
import { Box, Text } from '@jrichman/ink';
import { useKeypress } from '../../hooks/useKeypress.js';
import { useAgentMouseTargets } from '../../hooks/useAgentMouseTargets.js';
import { agentCaption, agentChildren, agentLabel, agentPath, agentTreeRows } from '../../utils/agentHierarchy.js';
import { ManagedAgentTopology } from './ManagedAgentTopology.js';
import { useThemeVersion } from '../../themes/index.js';
import { colors } from '../../utils/colors.js';
import { t } from '../../i18n/index.js';
import type { ManagedAgentView } from '../../hooks/useManagedAgents.js';
import stringWidth from 'string-width';

/** Browsing has its own identity; only explicit confirmation changes input focus. */
export function ManagedAgentBrowser({ agents, initialId, currentId, width, height, onSelect, onClose }: {
  agents: ManagedAgentView[]; initialId: string; currentId: string;
  width: number; height: number; onSelect: (id: string) => void; onClose: () => void;
}) {
  useThemeVersion();
  const [browseId, setBrowseId] = useState(initialId);
  const mouse = useAgentMouseTargets();
  useEffect(() => { setBrowseId(initialId); }, [initialId]);
  const browse = agents.find(agent => agent.agent_id === browseId) ?? agents.find(agent => agent.agent_id === currentId);
  const current = agents.find(agent => agent.agent_id === currentId);
  const path = agentPath(agents, browse?.agent_id ?? currentId);
  const inner = Math.max(1, width - 2);
  const bodyHeight = Math.max(1, height - 4);
  const switchLabel = browse ? `${t('切换至', 'Switch to')} ${agentLabel(agentCaption(browse), Math.max(1, Math.floor(inner / 2) - 10))}` : '';
  const switchWidth = Math.min(inner, stringWidth(switchLabel));
  useKeypress(key => {
    if (key.name === 'escape' || key.ctrl && key.name === 'c') { onClose(); return; }
    if (!browse) return;
    if (key.name === 'return') { onSelect(browse.agent_id); return; }
    if (key.name === 'left' && browse.parentId) setBrowseId(browse.parentId);
    if (key.name === 'right') {
      const child = agentChildren(agents, browse.agent_id)[0];
      if (child) setBrowseId(child.agent_id);
    }
    if (key.name === 'up' || key.name === 'down') {
      const root = agents.find(agent => agent.parentId === null);
      const peers = root ? [root, ...agentTreeRows(agents, root.agent_id).map(row => row.agent)] : [];
      const index = peers.findIndex(agent => agent.agent_id === browse.agent_id);
      const next = index < 0 ? 0 : (index + (key.name === 'down' ? 1 : -1) + peers.length) % peers.length;
      if (peers[next]) setBrowseId(peers[next].agent_id);
    }
  });
  return <Box width={width} height={height} paddingX={1} flexDirection="column"
    backgroundColor={colors.content.surface} userSelect="none">
    <Box height={1}>
      <Box flexGrow={1}><Text bold wrap="truncate-end">{t('浏览层级', 'Browse hierarchy')} · {width < 60 ? 'Input' : t('输入目标', 'Input target')}: {current ? agentCaption(current) : ''}</Text></Box>
      <Box ref={mouse.ref('close', onClose)}><Text> × </Text></Box>
    </Box>
    <Box height={1}>
      <Text color={colors.content.tertiary} wrap="truncate-end">
        {agentLabel(path.map(agentCaption).join(' › '), inner)}
      </Text></Box>
    <ManagedAgentTopology agents={agents} browseId={browseId}
      width={inner} height={bodyHeight} onBrowse={setBrowseId} targetRef={mouse.ref} />
    <Box height={1}><Text color={colors.content.tertiary} wrap="truncate-end">
      {browse?.status} · {browse?.model}
      {browse?.taskTitle ? ` · ${browse.taskTitle}` : ''}
    </Text></Box>
    <Box height={1}>
      <Box width={Math.max(0, inner - switchWidth - 1)} flexShrink={0} overflowX="hidden"><Text color={colors.content.tertiary} wrap="truncate-end">← → · ↑ ↓ · Enter · Esc</Text></Box>
      {browse && <Box width={switchWidth} flexShrink={0} marginLeft={1} ref={mouse.ref(`switch:${browse.agent_id}`, () => onSelect(browse.agent_id))}>
        <Text bold color={colors.content.secondary} wrap="truncate-end">
          {switchLabel}
        </Text>
      </Box>}
    </Box>
  </Box>;
}