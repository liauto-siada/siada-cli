/**
 * MarkdownText Component
 * Renders markdown content with proper formatting for terminal
 * 
 * Note: ink-markdown is incompatible with Ink v5 due to ESM/CommonJS issues.
 * This component uses a custom renderer with chalk for terminal styling.
 */

import React from 'react';
import { Box, Text, useStdout } from '@jrichman/ink';
import { logger } from '../../utils/logger.js';
import { colors } from '../../utils/colors.js';
import { theme } from '../markdown/theme.js';
import { useThemeVersion } from '../../themes/index.js';
import { RenderInline } from '../markdown/InlineMarkdownRenderer.js';
import { colorizeCode } from '../markdown/CodeColorizer.js';
import { TableRenderer } from '../markdown/TableRenderer.js';
import { MermaidDiagram, renderMermaidDiagram } from '../markdown/MermaidDiagram.js';
import { advanceMarkdownFence, type MarkdownCodeFence } from '../../utils/markdownUtilities.js';

export interface MarkdownTextProps {
  content: string;
  dimColor?: boolean;
  availableWidth?: number;
  maxDiagramHeight?: number;
  initialCodeFence?: MarkdownCodeFence;
}

/**
 * Parse and render markdown with terminal colors
 * Supports: headings, bold, italic, code blocks, inline code, lists
 */
function renderMarkdownLine(line: string, dimColor: boolean = false): React.ReactNode {
  // Empty line
  if (line.trim() === '') {
    return <Text key={Math.random()} dimColor={dimColor}>{' '}</Text>;
  }

  // Headings
  const headingMatch = line.match(/^(#{1,6})\s+(.+)$/);
  if (headingMatch) {
    const level = headingMatch[1].length;
    const text = headingMatch[2];
    // Theme-aware instead of literal 'cyan'/'blue'/'white': a light palette can
    // map 'white' onto its own background, hiding tool headings entirely.
    const color = level === 1 ? colors.info : level === 2 ? colors.primary : theme.text.primary;
    return (
      <Text key={Math.random()} bold color={color}>
        <RenderInline text={text} defaultColor={color} />
      </Text>
    );
  }

  // Code block markers (```)
  if (line.trim().startsWith('```')) {
    return (
      <Text key={Math.random()} color={colors.content.tertiary}>
        {line}
      </Text>
    );
  }

  // List items
  const listMatch = line.match(/^(\s*)([-*+]|\d+\.)\s+(.+)$/);
  if (listMatch) {
    const indent = listMatch[1];
    const marker = listMatch[2];
    const text = listMatch[3];
    return (
      <Text key={Math.random()} dimColor={dimColor}>
        {indent}
        <Text color={colors.warning}>{marker}</Text>
        {' '}
        <RenderInline text={text} />
      </Text>
    );
  }

  // Regular text with inline markdown
  return (
    <Text key={Math.random()} dimColor={dimColor}>
      <RenderInline text={line} />
    </Text>
  );
}

/**
 * MarkdownText - Renders markdown with terminal styling
 * Custom implementation compatible with Ink v5
 */
export const MarkdownText: React.FC<MarkdownTextProps> = ({ content, dimColor = false, availableWidth, maxDiagramHeight, initialCodeFence }) => {
  const { stdout } = useStdout();
  const terminalWidth = stdout?.columns || 80;
  // Tables and diagrams must be laid out for the slot that renders them, not
  // for the whole window: a docked /diff pane narrows the conversation column
  // while stdout.columns still reports the full terminal. Laying a table out
  // for the window makes every row wider than its container, so Ink wraps the
  // border strings and the table collapses into misaligned rows.
  const renderWidth = Math.max(availableWidth ?? (terminalWidth - 2), 1);
  useThemeVersion(); // repaint with the new palette after /theme
  
  logger.debug('MarkdownText: Rendering with custom markdown parser', {
    component: 'MarkdownText',
    contentLength: content.length,
    linesCount: content.split('\n').length
  });

  // Check if content contains markdown syntax
  const hasMarkdown = /[#*`\[\]_~]/.test(content);
  
  if (!hasMarkdown) {
    logger.debug('MarkdownText: No markdown syntax detected, rendering as plain text', {
      component: 'MarkdownText'
    });
  }

  // Preserve source whitespace inside fences; collapse paragraph spacing below.
  const normalizedContent = content.replace(/\r\n?/g, '\n');
  
  const lines = normalizedContent.split('\n');
  let activeFence = initialCodeFence;
  let inCodeBlock = Boolean(activeFence);
  const codeBlockLines: string[] = [];
  let codeBlockLang: string | null = initialCodeFence?.language ?? null;
  let continuedCodeBlock = Boolean(initialCodeFence);
  const elements: React.ReactNode[] = [];
  let currentKey = 0;
  let prevLineWasEmpty = false;
  
  // Table state
  let inTable = false;
  let tableHeaders: string[] = [];
  let tableRows: string[][] = [];
  const tableRowRegex = /^\s*\|(.+)\|\s*$/;
  const tableSeparatorRegex = /^\s*\|?\s*(:?-+:?)\s*(\|\s*(:?-+:?)\s*)+\|?\s*$/;

  function renderFence(closed: boolean): React.ReactNode {
    const source = codeBlockLines.join('\n');
    if (closed && !continuedCodeBlock && /^(mermaid|mmd)$/i.test(codeBlockLang ?? '')) {
      const art = renderMermaidDiagram(source, renderWidth, maxDiagramHeight);
      if (art) return <MermaidDiagram art={art} dimColor={dimColor} availableWidth={renderWidth} />;
    }
    return colorizeCode({
      code: source,
      language: codeBlockLang,
      maxWidth: 0,
      hideLineNumbers: true,
      constrainWidth: false,
    });
  }

  lines.forEach((line, idx) => {
    // Track code blocks
    const nextFence = advanceMarkdownFence(line, activeFence);
    if (nextFence !== activeFence) {
      prevLineWasEmpty = false;
      if (inCodeBlock) {
        // End of code block - render accumulated lines
        if (codeBlockLines.length > 0) {
          elements.push(
            <React.Fragment key={`codeblock_${currentKey++}`}>
              {renderFence(true)}
            </React.Fragment>
          );
          codeBlockLines.length = 0;
          codeBlockLang = null;
        }
      } else if (nextFence) {
        codeBlockLang = nextFence.language;
        continuedCodeBlock = false;
      }
      activeFence = nextFence;
      inCodeBlock = Boolean(activeFence);
      return;
    }

    // Accumulate code block lines
    if (inCodeBlock) {
      codeBlockLines.push(line);
      return;
    }

    // Check for table rows
    const tableRowMatch = line.match(tableRowRegex);
    const tableSeparatorMatch = line.match(tableSeparatorRegex);

    if (tableRowMatch || tableSeparatorMatch) {
      prevLineWasEmpty = false;
      if (!inTable) {
        // Start of table - first row is header
        inTable = true;
        if (tableRowMatch) {
          tableHeaders = tableRowMatch[1].split('|').map(cell => cell.trim());
        }
      } else if (tableSeparatorMatch) {
        // Separator line - skip it
        return;
      } else if (tableRowMatch) {
        // Data row
        const cells = tableRowMatch[1].split('|').map(cell => cell.trim());
        tableRows.push(cells);
      }
      return;
    }

    // If we were in a table and hit a non-table line, render the table
    if (inTable) {
      if (tableHeaders.length > 0 && tableRows.length > 0) {
        elements.push(
          <TableRenderer
            key={`table_${currentKey++}`}
            headers={tableHeaders}
            rows={tableRows}
            terminalWidth={renderWidth}
          />
        );
      }
      inTable = false;
      tableHeaders = [];
      tableRows = [];
    }

    // Empty line: render as an empty Box with height={0.5} for paragraph spacing.
    // Previously used <Text>{' '}</Text> which caused double spacing.
    if (line.trim() === '') {
      if (prevLineWasEmpty) return;
      prevLineWasEmpty = true;
      elements.push(
        <Box key={`empty_${currentKey++}`} height={0.5} />
      );
      return;
    }

    // Render regular markdown line
    prevLineWasEmpty = false;
    elements.push(
      <Box key={`line_${currentKey++}`}>
        {renderMarkdownLine(line, dimColor)}
      </Box>
    );
  });

  // Handle unclosed code block
  if (codeBlockLines.length > 0) {
    elements.push(
      <React.Fragment key={`codeblock_${currentKey++}`}>
        {renderFence(false)}
      </React.Fragment>
    );
  }

  // Handle table at end of content
  if (inTable && tableHeaders.length > 0 && tableRows.length > 0) {
    elements.push(
      <TableRenderer
        key={`table_${currentKey++}`}
        headers={tableHeaders}
        rows={tableRows}
        terminalWidth={renderWidth}
      />
    );
  }

  return (
    <Box flexDirection="column">
      {elements}
    </Box>
  );
};
