/**
 * Inline Markdown Renderer
 * Renders inline markdown elements (bold, italic, code, links, etc.)
 * With smart highlighting for file paths and bash commands
 */

import React from 'react';
import { Text } from '@jrichman/ink';
import { theme } from './theme.js';
import { useThemeVersion } from '../../themes/index.js';
import stringWidth from '../../utils/terminalWidth.js';
import { HighlightedText } from '../common/HighlightedText.js';
import { decodeHtmlEntities } from '../../utils/htmlEntities.js';

// Constants for Markdown parsing
const BOLD_MARKER_LENGTH = 2; // For "**"
const ITALIC_MARKER_LENGTH = 1; // For "*" or "_"
const STRIKETHROUGH_MARKER_LENGTH = 2; // For "~~"
const INLINE_CODE_MARKER_LENGTH = 1; // For "`"
const UNDERLINE_TAG_START_LENGTH = 3; // For "<u>"
const UNDERLINE_TAG_END_LENGTH = 4; // For "</u>"

interface RenderInlineProps {
  text: string;
  defaultColor?: string;
}

function renderProseText(text: string): string {
  // Circled digits can occupy different numbers of cells in Ink and the terminal.
  // Use ASCII for these labels so wrapping cannot put adjacent text off-screen.
  return decodeHtmlEntities(text).replace(/[⓪①-⑳]/gu, digit => `(${digit.normalize('NFKC')})`);
}

const RenderInlineInternal: React.FC<RenderInlineProps> = ({
  text,
  defaultColor,
}) => {
  useThemeVersion(); // repaint on theme change (memo blocks prop-driven re-renders)
  const baseColor = defaultColor ?? theme.text.primary;
  
  // Early return for plain text without markdown or URLs
  // But still apply smart highlighting for paths and commands
  if (!/[*_~`<[https?:]/.test(text)) {
    return <HighlightedText text={renderProseText(text)} defaultColor={baseColor} enableCodeHighlight={false} />;
  }

  const nodes: React.ReactNode[] = [];
  let lastIndex = 0;
  const inlineRegex =
    /(\*\*.*?\*\*|\*.*?\*|_.*?_|~~.*?~~|\[.*?\]\(.*?\)|`+.+?`+|<u>.*?<\/u>|https?:\/\/\S+)/g;
  let match;

  while ((match = inlineRegex.exec(text)) !== null) {
    if (match.index > lastIndex) {
      // Apply smart highlighting to text between markdown elements
      const plainText = text.slice(lastIndex, match.index);
      nodes.push(
        <HighlightedText 
          key={`t-${lastIndex}`} 
          text={renderProseText(plainText)}
          enableCodeHighlight={false}
          defaultColor={baseColor}
        />
      );
    }

    const fullMatch = match[0];
    let renderedNode: React.ReactNode = null;
    const key = `m-${match.index}`;

    try {
      if (
        fullMatch.startsWith('**') &&
        fullMatch.endsWith('**') &&
        fullMatch.length > BOLD_MARKER_LENGTH * 2
      ) {
        renderedNode = (
          <Text key={key} bold color={baseColor}>
            {renderProseText(fullMatch.slice(BOLD_MARKER_LENGTH, -BOLD_MARKER_LENGTH))}
          </Text>
        );
      } else if (
        fullMatch.length > ITALIC_MARKER_LENGTH * 2 &&
        ((fullMatch.startsWith('*') && fullMatch.endsWith('*')) ||
          (fullMatch.startsWith('_') && fullMatch.endsWith('_'))) &&
        !/\w/.test(text.substring(match.index - 1, match.index)) &&
        !/\w/.test(
          text.substring(inlineRegex.lastIndex, inlineRegex.lastIndex + 1),
        ) &&
        !/\S[./\\]/.test(text.substring(match.index - 2, match.index)) &&
        !/[./\\]\S/.test(
          text.substring(inlineRegex.lastIndex, inlineRegex.lastIndex + 2),
        )
      ) {
        renderedNode = (
          <Text key={key} italic color={baseColor}>
            {renderProseText(fullMatch.slice(ITALIC_MARKER_LENGTH, -ITALIC_MARKER_LENGTH))}
          </Text>
        );
      } else if (
        fullMatch.startsWith('~~') &&
        fullMatch.endsWith('~~') &&
        fullMatch.length > STRIKETHROUGH_MARKER_LENGTH * 2
      ) {
        renderedNode = (
          <Text key={key} strikethrough color={baseColor}>
            {renderProseText(fullMatch.slice(
              STRIKETHROUGH_MARKER_LENGTH,
              -STRIKETHROUGH_MARKER_LENGTH,
            ))}
          </Text>
        );
      } else if (
        fullMatch.startsWith('`') &&
        fullMatch.endsWith('`') &&
        fullMatch.length > INLINE_CODE_MARKER_LENGTH
      ) {
        const codeMatch = fullMatch.match(/^(`+)(.+?)\1$/s);
        if (codeMatch && codeMatch[2]) {
          renderedNode = (
            <Text key={key} color={theme.text.accent}>
              {codeMatch[2]}
            </Text>
          );
        }
      } else if (
        fullMatch.startsWith('[') &&
        fullMatch.includes('](') &&
        fullMatch.endsWith(')')
      ) {
        const linkMatch = fullMatch.match(/\[(.*?)\]\((.*?)\)/);
        if (linkMatch) {
          const linkText = linkMatch[1];
          const url = linkMatch[2];
          renderedNode = (
            <Text key={key} color={baseColor}>
              {renderProseText(linkText)}
              <Text color={theme.text.link}> ({decodeHtmlEntities(url)})</Text>
            </Text>
          );
        }
      } else if (
        fullMatch.startsWith('<u>') &&
        fullMatch.endsWith('</u>') &&
        fullMatch.length >
          UNDERLINE_TAG_START_LENGTH + UNDERLINE_TAG_END_LENGTH - 1
      ) {
        renderedNode = (
          <Text key={key} underline color={baseColor}>
            {renderProseText(fullMatch.slice(
              UNDERLINE_TAG_START_LENGTH,
              -UNDERLINE_TAG_END_LENGTH,
            ))}
          </Text>
        );
      } else if (fullMatch.match(/^https?:\/\//)) {
        renderedNode = (
          <Text key={key} color={theme.text.link}>
            {decodeHtmlEntities(fullMatch)}
          </Text>
        );
      }
    } catch (e) {
      // 🔥 REMOVED: console.error to prevent terminal rendering conflicts
      // Silently handle parsing errors by rendering as plain text
      renderedNode = null;
    }

    nodes.push(
      renderedNode ?? (
        <Text key={key} color={baseColor}>
          {renderProseText(fullMatch)}
        </Text>
      ),
    );
    lastIndex = inlineRegex.lastIndex;
  }

  if (lastIndex < text.length) {
    // Apply smart highlighting to remaining text
    const remainingText = text.slice(lastIndex);
    nodes.push(
      <HighlightedText 
        key={`t-${lastIndex}`} 
        text={renderProseText(remainingText)}
        enableCodeHighlight={false}
        defaultColor={baseColor}
      />
    );
  }

  return <>{nodes.filter((node) => node !== null)}</>;
};

export const RenderInline = React.memo(RenderInlineInternal);

/**
 * Utility function to get the plain text length of a string with markdown formatting
 * This is useful for calculating column widths in tables
 */
export const getPlainTextLength = (text: string): number => {
  // Code spans retain entity spelling, just as they do in RenderInline.
  const cleanText = text.split(/(`+.+?`+)/g)
    .map(part => part.startsWith('`')
      ? part.replace(/^(`+)(.*?)\1$/s, '$2')
      : decodeHtmlEntities(part
        .replace(/\*\*(.*?)\*\*/g, '$1')
        .replace(/\*(.+?)\*/g, '$1')
        .replace(/_(.*?)_/g, '$1')
        .replace(/~~(.*?)~~/g, '$1')
        .replace(/<u>(.*?)<\/u>/g, '$1')
        .replace(/.*\[(.*?)\]\(.*\)/g, '$1'))).join('');
  return stringWidth(cleanText);
};
