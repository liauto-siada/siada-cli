/**
 * useCommandCompletion Hook
 * Unified completion orchestrator that coordinates between @ and / completions
 */

import { useMemo } from 'react';
import { useAtCompletion } from './useAtCompletion.js';
import {
  useHashCompletion,
  findActiveHashTrigger,
  type HashSessionScope,
} from './useHashCompletion.js';
import { useSlashCompletion } from './useSlashCompletion.js';
import { usePromptCompletion } from './usePromptCompletion.js';
import { cpSlice } from '../components/Input/textUtils.js';
import { findMentionStart } from '../services/mentionCompletion.js';
import { CompletionMode } from '../types/autocomplete.js';
import type { AutoCompleteState } from '../types/autocomplete.js';

export interface UseCommandCompletionOptions {
  /** Current input text */
  inputText: string;
  
  /** Cursor position */
  cursorPosition: number;
  
  /** Current working directory for @ and # completion */
  cwd: string;

  /** Current session ID (excluded from # session references) */
  currentSessionId?: string | null;
  
  /** Whether autocomplete is enabled */
  enabled?: boolean;

  /** Whether `#` session-reference completion is enabled (disabled in child sub-agent views) */
  hashCompletionEnabled?: boolean;
  
  /** MCP resources for @ completion */
  mcpResources?: Array<{
    uri: string;
    name: string;
    description?: string;
    mimeType?: string;
  }>;
  
  /** Debounce delay in ms */
  debounceMs?: number;
  
  /** Loading delay before showing spinner (ms) */
  loadingDelayMs?: number;
  
  /** Recent messages for prompt completion context */
  recentMessages?: Array<{
    role: 'user' | 'assistant';
    content: string;
  }>;
  
  /** Enable prompt suggestions */
  enablePromptSuggestions?: boolean;
}

export interface UseCommandCompletionReturn extends AutoCompleteState {
  /** Navigate to previous suggestion */
  navigateUp: () => void;
  
  /** Navigate to next suggestion */
  navigateDown: () => void;
  
  /** Accept current suggestion and return completed text */
  acceptSuggestion: () => string | null;
  
  /** Reset autocomplete state */
  reset: () => void;
  
  /** Manually trigger autocomplete */
  trigger: () => void;
  
  /** Current completion mode */
  mode: CompletionMode;

  /** Active scope for # session completion */
  hashScope?: HashSessionScope;

  /** Toggle # session completion scope between current workspace and all projects */
  toggleHashScope?: () => void;
}

/**
 * Unified command completion hook
 * Automatically detects and switches between @, #, /, and prompt completion modes
 */
export function useCommandCompletion({
  inputText,
  cursorPosition,
  cwd,
  currentSessionId,
  enabled = true,
  hashCompletionEnabled = true,
  mcpResources = [],
  debounceMs = 150,
  loadingDelayMs = 200,
  recentMessages = [],
  enablePromptSuggestions = false,
}: UseCommandCompletionOptions): UseCommandCompletionReturn {
  // Detect completion mode based on input
  const detectedMode = useMemo(() => {
    if (!enabled) return CompletionMode.IDLE;

    const firstLineEnd = inputText.indexOf('\n');
    const firstLine = firstLineEnd === -1 ? inputText : inputText.substring(0, firstLineEnd);
    const textBefore = cpSlice(inputText, 0, cursorPosition);
    const cursorLine = textBefore.split('\n').length - 1;

    // Priority 1: @ file completion vs # session completion.
    // Whichever valid token starts closer to the cursor wins, allowing both
    // `@file` and `#[session-xxx]` to coexist in the same prompt (including
    // after a leading `/command`).
    const validAtPos = findMentionStart(textBefore);

    const hashTrigger = hashCompletionEnabled
      ? findActiveHashTrigger(inputText, cursorPosition)
      : null;
    const validHashPos = hashTrigger ? hashTrigger.hashPos : -1;

    if (validAtPos !== -1 || validHashPos !== -1) {
      return validHashPos > validAtPos ? CompletionMode.HASH : CompletionMode.AT;
    }

    // Priority 2: slash command (must be at start of first line, cursor on line 0,
    // and command name must only contain [a-zA-Z0-9:_-] to exclude file paths)
    if (firstLine.startsWith('/') && cursorLine === 0) {
      const slashInput = firstLine.substring(1);
      const commandName = slashInput.split(' ')[0];
      if (/^[a-zA-Z0-9:_-]*$/.test(commandName)) {
        return CompletionMode.SLASH;
      }
    }
    
    // Check for prompt suggestions (plain text, no /, @, or #)
    if (enablePromptSuggestions && 
        !firstLine.startsWith('/') && 
        !inputText.includes('@') &&
        !inputText.includes('#') &&
        inputText.trim().length >= 2) {
      return CompletionMode.PROMPT;
    }
    
    return CompletionMode.IDLE;
  }, [inputText, cursorPosition, enabled, hashCompletionEnabled, enablePromptSuggestions]);

  // Initialize all completion hooks
  const atCompletion = useAtCompletion({
    inputText,
    cursorPosition,
    cwd,
    enabled: enabled && detectedMode === CompletionMode.AT,
    mcpResources,
    debounceMs,
    loadingDelayMs,
  });

  const hashCompletion = useHashCompletion({
    inputText,
    cursorPosition,
    cwd,
    currentSessionId,
    enabled: enabled && hashCompletionEnabled && detectedMode === CompletionMode.HASH,
  });

  const slashCompletion = useSlashCompletion({
    inputText,
    cursorPosition,
    enabled: enabled && detectedMode === CompletionMode.SLASH,
    debounceMs,
  });

  const promptCompletion = usePromptCompletion({
    inputText,
    cursorPosition,
    enabled: enabled && detectedMode === CompletionMode.PROMPT,
    debounceMs,
    recentMessages,
    cwd,
  });

  // Return the active completion based on detected mode
  if (detectedMode === CompletionMode.AT) {
    return {
      ...atCompletion,
      mode: CompletionMode.AT
    };
  } else if (detectedMode === CompletionMode.HASH) {
    return {
      ...hashCompletion,
      mode: CompletionMode.HASH,
      hashScope: hashCompletion.scope,
      toggleHashScope: hashCompletion.toggleScope,
    };
  } else if (detectedMode === CompletionMode.SLASH) {
    return {
      ...slashCompletion,
      mode: CompletionMode.SLASH
    };
  } else if (detectedMode === CompletionMode.PROMPT) {
    return {
      ...promptCompletion,
      mode: CompletionMode.PROMPT
    };
  } else {
    // IDLE mode - return empty state
    return {
      suggestions: [],
      activeIndex: -1,
      visibleStartIndex: 0,
      isLoading: false,
      showSuggestions: false,
      pattern: '',
      mode: CompletionMode.IDLE,
      isPerfectMatch: false,
      navigateUp: () => {},
      navigateDown: () => {},
      acceptSuggestion: () => null,
      reset: () => {},
      trigger: () => {},
    };
  }
}
