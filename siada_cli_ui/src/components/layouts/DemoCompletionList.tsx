import React from 'react';
import { PANEL_TIPS } from '../../constants/tips.js';
import { Box, Text } from '@jrichman/ink';
import { CompletionMode, type Suggestion } from '../../types/autocomplete.js';
import type { HashSessionScope } from '../../hooks/useHashCompletion.js';
import { colors } from '../../utils/colors.js';
import { t, useUiLanguage } from '../../i18n/index.js';
import { slashCommandService } from '../../services/slashCommandService.js';

/** Use the same typography and selection treatment as the demo's other lists. */
export function DemoCompletionList({ suggestions, activeIndex, width, mode, hashScope }: {
  suggestions: Suggestion[];
  activeIndex: number;
  width: number;
  mode?: CompletionMode;
  hashScope?: HashSessionScope;
}) {
  useUiLanguage();
  const isHashMode = mode === CompletionMode.HASH;
  const scopeLabel = hashScope === 'all' ? t('所有项目', 'All Projects') : t('当前项目', 'Current Project');
  const toggleHint = hashScope === 'all' ? t('Ctrl+A 仅当前项目', 'Ctrl+A current only') : t('Ctrl+A 所有项目', 'Ctrl+A all projects');
  const title = isHashMode
    ? `${t('引用会话', 'Reference Session')} (${scopeLabel})`
    : t('命令建议', 'Suggestions');
  const footer = isHashMode
    ? `${PANEL_TIPS.demoCompletion} · ${toggleHint}`
    : PANEL_TIPS.demoCompletion;
  const start = Math.max(0, activeIndex - 4);
  return <Box width={width} paddingX={1} flexDirection="column">
    <Box height={1}><Text bold color={colors.content.secondary}>{title}</Text></Box>
    {suggestions.length === 0 && isHashMode ? (
      <Box height={1}>
        <Text color={colors.content.secondary} wrap="truncate-end">
          {hashScope === 'all'
            ? t('未找到匹配的会话', 'No matching sessions found')
            : t('当前项目暂无其他会话，按 Ctrl+A 查看所有项目', 'No other sessions in this workspace · press Ctrl+A for all projects')}
        </Text>
      </Box>
    ) : suggestions.slice(start, start + 5).map((suggestion, offset) => {
      const selected = start + offset === activeIndex;
      const tone = selected ? '#1f2328' : colors.content.secondary;
      const labelWidth = suggestion.description
        ? Math.min(isHashMode ? 36 : 22, Math.max(12, Math.floor(width / (isHashMode ? 2 : 3))), Math.max(0, width - 2))
        : Math.max(0, width - 2);
      return <Box key={`${start + offset}:${suggestion.value}`} height={1}
        backgroundColor={selected ? '#8aa8c8' : undefined}>
        <Box width={2} flexShrink={0}>
          <Text color={tone} bold={selected}>{selected ? '›' : ' '} </Text>
        </Box>
        <Box width={Math.max(0, labelWidth - (suggestion.description ? 3 : 2))} flexShrink={0}>
          <Text color={tone} bold={selected} wrap="truncate-middle">{suggestion.label}</Text>
        </Box>
        {suggestion.description && <Box marginLeft={1} flexShrink={1} overflowX="hidden">
          <Text color={tone} wrap="truncate-end">{suggestion.type === 'command'
            ? slashCommandService.describeCommand(suggestion.label, suggestion.description)
            : suggestion.description || ''}</Text>
        </Box>}
      </Box>;
    })}
    <Text color={colors.content.secondary} wrap="truncate-end">{footer}</Text>
  </Box>;
}