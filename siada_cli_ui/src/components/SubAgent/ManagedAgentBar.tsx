import React, { useEffect, useState } from 'react';
import { Box, Text } from '@jrichman/ink';
import stringWidth from 'string-width';
import { useAgentMouseTargets } from '../../hooks/useAgentMouseTargets.js';
import { colors } from '../../utils/colors.js';
import { agentCaption, agentChildren, agentLabel, agentPath, agentStatusSymbol } from '../../utils/agentHierarchy.js';
import { t } from '../../i18n/index.js';
import type { ManagedAgentView } from '../../hooks/useManagedAgents.js';
import { getActiveTheme, useThemeVersion } from '../../themes/index.js';

export function ManagedAgentBar({ current, agents, width, onRetry, onSelect, onBrowse,
  active = true, connectionStatus }: {
  current: ManagedAgentView; agents: ManagedAgentView[]; width: number;
  onRetry: () => void; onSelect: (id: string) => void;
  onBrowse: (id: string) => void; active?: boolean;
  connectionStatus?: 'connecting' | 'connected' | 'unconfirmed';
}) {
  useThemeVersion();
  const [start, setStart] = useState(0);
  const mouse = useAgentMouseTargets(active);
  const inner = Math.max(1, width - 2);
  const peers = agentChildren(agents, current.parentId ?? current.agent_id);
  const root = agents.find(agent => agent.parentId === null);
  const fullPath = agentPath(agents, current.agent_id);
  const rootPeers = root ? agentChildren(agents, root.agent_id) : [];
  const showRootPeers = fullPath.length > 2;
  const selectedBg = getActiveTheme() === 'dark' ? '#273d55' : '#e0ecf8';
  const rootVisible: Array<{ agent: ManagedAgentView; label: string }> = [];
  let rootUsed = 10;
  for (const agent of rootPeers) {
    const count = agentChildren(agents, agent.agent_id).length;
    const label = agentLabel(`${agentStatusSymbol(agent.status)} ${agentCaption(agent)}${count ? ` (${count})` : ''}`, 14);
    if (rootUsed + stringWidth(label) + 3 > inner) break;
    rootVisible.push({ agent, label });
    rootUsed += stringWidth(label) + 3;
  }
  const selected = Math.max(0, peers.findIndex(agent => agent.agent_id === current.agent_id));
  const controlsAvailable = !connectionStatus || connectionStatus === 'connected';
  const pending = current.status === 'running' && current.nextModel && current.nextModel !== current.model
    ? ` → ${current.nextModel}` : '';
  const pendingCount = current.pendingCount ?? current.pending?.length ?? 0;
  const state = width >= 60
    ? !controlsAvailable
      ? connectionStatus === 'connecting' ? t('正在连接', 'Connecting') : t('连接未确认', 'Unconfirmed')
      : `${agentStatusSymbol(current.status)} ${current.status}${width >= 80 ? ` ${current.model ?? ''}${pending}` : ''}${pendingCount ? ` +${pendingCount}` : ''}`
    : '';
  const stateWidth = Math.min(Math.floor(inner / 2), stringWidth(state));
  const pathWidth = Math.max(1, inner - stateWidth - Number(stateWidth > 0));
  const folded = fullPath.length > 2 &&
    stringWidth(fullPath.map(agentCaption).join(' › ')) + fullPath.filter(agent => agentChildren(agents, agent.agent_id).length).length > pathWidth;
  const trail: Array<ManagedAgentView | null> = folded
    ? [fullPath[0], null, current] : fullPath;
  const menuWidth = trail.filter(agent => agent && agentChildren(agents, agent.agent_id).length).length;
  const nameWidth = Math.max(1, Math.floor((pathWidth - 3 * (trail.length - 1) - menuWidth - 2) / Math.max(1, trail.length)));
  const actions: Array<[string, string, () => void]> = [
    ['browse', width < 50 ? '⌄' : t('浏览', 'Browse'), () => onBrowse(current.agent_id)],
  ];
  if (current.parentId && connectionStatus === 'unconfirmed') {
    actions.push(['retry', width < 50 ? '↻' : t('重试连接', 'Retry'), onRetry]);
  }
  const actionWidth = Math.min(inner, actions.reduce((sum, [, label]) => sum + stringWidth(label) + 1, 0));
  const railWidth = Math.max(1, inner - actionWidth - 1);
  const allPeerWidth = peers.reduce((total, agent) => total + stringWidth(
    `${agentStatusSymbol(agent.status)} ${agentCaption(agent)}${agentChildren(agents, agent.agent_id).length ? ` (${agentChildren(agents, agent.agent_id).length})` : ''}`,
  ) + 3, 0);
  const allPeersFit = allPeerWidth <= railWidth;
  useEffect(() => {
    setStart(allPeersFit ? 0 : selected);
  }, [current.agent_id, width, allPeersFit]);
  const navigationWidth = !allPeersFit && peers.length > 1 ? 4 : 0;
  const visible: Array<{ agent: ManagedAgentView; label: string }> = [];
  let used = navigationWidth;
  const offset = Math.min(start, Math.max(0, peers.length - 1));
  for (const agent of peers.slice(offset)) {
    const count = agentChildren(agents, agent.agent_id).length;
    const text = `${agentStatusSymbol(agent.status)} ${agentCaption(agent)}${count ? ` (${count})` : ''}`;
    const label = agentLabel(text, Math.max(1, railWidth - used - 3));
    if (visible.length && stringWidth(text) + used + 3 > railWidth) break;
    visible.push({ agent, label });
    used += stringWidth(label) + 3;
    if (used >= railWidth) break;
  }
  const control = (id: string, label: string, run: () => void, selected = false, chip = false) =>
    <Box key={id} flexShrink={0} marginRight={1} paddingX={chip ? 1 : 0}
      backgroundColor={selected ? selectedBg : mouse.hover === id ? colors.content.surface : undefined}
      ref={mouse.ref(id, run)}>
      <Text bold={selected} color={mouse.hover === id ? colors.gray[300] : colors.content.secondary}
        wrap="truncate-end">{label}</Text>
    </Box>;
  return <Box flexDirection="column" paddingX={1} width={width} flexShrink={0}>
    <Box height={1} userSelect="none">
      <Box width={pathWidth} overflowX="hidden">
        {trail.map((agent, index) => <React.Fragment key={agent?.agent_id ?? 'ellipsis'}>
          {index > 0 && <Text color={colors.content.tertiary}> › </Text>}
          {agent
            ? <Box flexShrink={0} backgroundColor={agent.agent_id === current.agent_id ? selectedBg : undefined}
              ref={mouse.ref(`path:${agent.agent_id}`, () => onSelect(agent.agent_id))}>
              <Text bold={agent.agent_id === current.agent_id} color={colors.content.secondary}
                wrap="truncate-end">{agentLabel(agentCaption(agent), nameWidth)}</Text>
            </Box>
            : <Box ref={mouse.ref('path:ellipsis', () => onBrowse(current.agent_id))}><Text>…</Text></Box>}
          {agent && agentChildren(agents, agent.agent_id).length > 0 &&
            <Box ref={mouse.ref(`path-menu:${agent.agent_id}`, () => onBrowse(agent.agent_id))}>
              <Text color={colors.content.tertiary}>⌄</Text>
            </Box>}
        </React.Fragment>)}
      </Box>
      {stateWidth > 0 && <Box width={stateWidth} marginLeft={1}>
        <Text color={colors.content.tertiary} wrap="truncate-end">{state}</Text>
      </Box>}
    </Box>
    {showRootPeers && <Box height={1} userSelect="none" overflowX="hidden">
      <Box width={8} flexShrink={0}><Text color={colors.content.tertiary}>Main ›</Text></Box>
      {rootVisible.map(({ agent, label }) =>
        control(`root-peer:${agent.agent_id}`, label,
          () => onSelect(agent.agent_id), agent.agent_id === fullPath[1]?.agent_id, true))}
      <Box ref={mouse.ref('root-tree', () => onBrowse(current.agent_id))}>
        <Text color={colors.content.tertiary}>…</Text>
      </Box>
    </Box>}
    <Box height={1} userSelect="none">
      <Box width={railWidth} overflowX="hidden">
        {!allPeersFit && peers.length > 1 && control('previous', '‹', () => setStart((offset - 1 + peers.length) % peers.length))}
        {visible.map(({ agent, label }) => control(`peer:${agent.agent_id}`, label,
          () => onSelect(agent.agent_id), agent.agent_id === current.agent_id, true))}
        {!allPeersFit && peers.length > visible.length && control('next', '›', () => setStart((offset + 1) % peers.length))}
      </Box>
      <Box marginLeft={1} width={actionWidth} overflowX="hidden">
        {actions.map(([id, label, run]) => control(id, label, run))}
      </Box>
    </Box>
  </Box>;
}