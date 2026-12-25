/**
 * useAtCompletion Hook
 * Provides @ file path autocomplete functionality with MCP resource support
 */

import { useState, useEffect, useCallback, useRef, useMemo } from 'react';
import { FileSearchService } from '../services/fileSearch.js';
import { CompletionMode } from '../types/autocomplete.js';
import type { Suggestion, AutoCompleteState } from '../types/autocomplete.js';
import { logger } from '../utils/logger.js';
import { cpSlice } from '../components/Input/textUtils.js';
import { findMentionStart, searchComposerMentions } from '../services/mentionCompletion.js';

export interface UseAtCompletionOptions {
  /** Current input text */
  inputText: string;
  
  /** Cursor position */
  cursorPosition: number;
  
  /** Current working directory */
  cwd: string;
  
  /** Whether autocomplete is enabled */
  enabled?: boolean;
  
  /** Debounce delay in ms */
  debounceMs?: number;
  
  /** Loading delay before showing spinner (ms) */
  loadingDelayMs?: number;
  
  /** MCP resources (if available) */
  mcpResources?: Array<{
    uri: string;
    name: string;
    mimeType?: string;
    description?: string;
  }>;
}

export interface UseAtCompletionResult extends AutoCompleteState {
  /** Navigate to previous suggestion */
  navigateUp: () => void;
  
  /** Navigate to next suggestion */
  navigateDown: () => void;
  
  /** Accept current suggestion */
  acceptSuggestion: () => string | null;
  
  /** Reset autocomplete state */
  reset: () => void;
  
  /** Manually trigger autocomplete */
  trigger: () => void;
}

// Cache for file search results with TTL
interface CacheEntry {
  suggestions: Suggestion[];
  timestamp: number;
}

const searchCache = new Map<string, CacheEntry>();
const CACHE_TTL_MS = 30000; // 30 seconds

function mergeResources(suggestions: Suggestion[], resources: Suggestion[]): Suggestion[] {
  const more = suggestions.at(-1);
  return more?.nextMentionOffset
    ? [...suggestions.slice(0, -1), ...resources, more]
    : [...suggestions, ...resources];
}

export function useAtCompletion({
  inputText,
  cursorPosition,
  cwd,
  enabled = true,
  debounceMs = 500,  // Increased to 500ms to avoid blocking with sync I/O
  loadingDelayMs = 200,
  mcpResources = []
}: UseAtCompletionOptions): UseAtCompletionResult {
  const [state, setState] = useState<AutoCompleteState>({
    suggestions: [],
    activeIndex: -1,
    isLoading: false,
    showSuggestions: false,
    pattern: '',
    mode: CompletionMode.IDLE,
    visibleStartIndex: 0,
    isPerfectMatch: false
  });

  const fileSearchRef = useRef<FileSearchService | null>(null);
  const debounceTimerRef = useRef<NodeJS.Timeout | null>(null);
  const loadingDelayTimerRef = useRef<NodeJS.Timeout | null>(null);
  const abortControllerRef = useRef<AbortController | null>(null);
  const [triggerRevision, setTriggerRevision] = useState(0);

  // Stabilize mcpResources to prevent infinite loops
  // Use JSON.stringify to create a stable key for comparison
  const mcpResourcesKey = useMemo(
    () => JSON.stringify(mcpResources?.map(r => r.uri) || []),
    [mcpResources]
  );

  // Initialize file search service
  useEffect(() => {
    fileSearchRef.current = new FileSearchService(cwd, {
      maxResults: 20,
      maxDepth: 10,  // Increased to 10 for deeper monorepo structures
      respectGitIgnore: true
    });
  }, [cwd]);

  // Helper function to get MCP resource suggestions
  // Note: We inline this in useEffect to avoid dependency issues
  const getMcpResourceSuggestions = (searchPattern: string, resources: typeof mcpResources): Suggestion[] => {
    if (!resources || resources.length === 0) {
      return [];
    }

    const query = searchPattern.replace('@', '').toLowerCase();
    
    return resources
      .filter(resource => {
        const name = resource.name.toLowerCase();
        const uri = resource.uri.toLowerCase();
        return query === '' || name.includes(query) || uri.includes(query);
      })
      .map(resource => ({
        label: resource.name,
        value: resource.uri,
        description: resource.description || resource.mimeType || 'MCP Resource',
        type: 'resource' as const,
        icon: '',
        group: 'MCP',
      }))
      .slice(0, 10); // Limit MCP resources to 10
  };

  // Detect @ symbol and trigger autocomplete
  useEffect(() => {
    // Only log when enabled to avoid unnecessary overhead
    if (!enabled || !fileSearchRef.current) {
      return;
    }

    logger.debug('[@Completion] useEffect triggered', {
      component: 'useAtCompletion',
      inputText: inputText.substring(0, 50),
      cursorPosition,
      hasFileSearch: !!fileSearchRef.current
    });

    // Clear previous timers
    if (debounceTimerRef.current) {
      clearTimeout(debounceTimerRef.current);
    }
    if (loadingDelayTimerRef.current) {
      clearTimeout(loadingDelayTimerRef.current);
    }
    // Abort previous search
    if (abortControllerRef.current) {
      abortControllerRef.current.abort();
    }

    const textBefore = cpSlice(inputText, 0, cursorPosition);
    const atPos = findMentionStart(textBefore);

    logger.debug('[@Completion] Checking @ position', {
      component: 'useAtCompletion',
      textBefore: textBefore.substring(Math.max(0, textBefore.length - 30)),
      atPos,
      cursorPosition
    });

    // No @ symbol found
    if (atPos === -1) {
      logger.debug('[@Completion] No @ symbol found', {
        component: 'useAtCompletion'
      });
      setState(prev => ({
        ...prev,
        showSuggestions: false,
        mode: CompletionMode.IDLE
      }));
      return;
    }

    const pattern = textBefore.substring(atPos);
    const textAfter = cpSlice(inputText, cursorPosition);
    
    logger.debug('[@Completion] Pattern extracted', {
      component: 'useAtCompletion',
      pattern,
      atPos,
      textAfter: textAfter.substring(0, 20)
    });
    
    // Check if cursor is in the middle of an @ command
    const spaceAfter = textAfter.indexOf(' ');
    const atAfter = textAfter.indexOf('@');
    
    // If there's text after cursor without space, we're in the middle
    if (textAfter.length > 0 && spaceAfter !== 0 && (spaceAfter > 0 || atAfter < 0)) {
      // User is editing in the middle, don't show suggestions
      setState(prev => ({
        ...prev,
        showSuggestions: false
      }));
      return;
    }

    // Check cache first
    const cacheKey = `${cwd}:${pattern}`;
    const cached = searchCache.get(cacheKey);
    if (cached && Date.now() - cached.timestamp < CACHE_TTL_MS) {
      // Merge with MCP resources
      const mcpSuggestions = getMcpResourceSuggestions(pattern, mcpResources);
      const allSuggestions = mergeResources(cached.suggestions, mcpSuggestions);
      
      setState(prev => ({
        ...prev,
        suggestions: allSuggestions,
        isLoading: false,
        showSuggestions: allSuggestions.length > 0,
        activeIndex: allSuggestions.length > 0 ? 0 : -1,
        pattern,
        mode: CompletionMode.AT,
        visibleStartIndex: 0,
      }));
      return;
    }

    // Debounce the search
    setState(prev => ({ ...prev, showSuggestions: false, isLoading: false }));
    debounceTimerRef.current = setTimeout(async () => {
      logger.debug('[@Completion] Starting file search', {
        component: 'useAtCompletion',
        pattern,
        cwd
      });

      // Start loading indicator after delay to avoid flicker
      loadingDelayTimerRef.current = setTimeout(() => {
        setState(prev => ({
          ...prev,
          isLoading: true
        }));
      }, loadingDelayMs);

      setState(prev => ({
        ...prev,
        pattern,
        mode: CompletionMode.AT
      }));

      const controller = new AbortController();
      abortControllerRef.current = controller;

      try {
        const remote = await searchComposerMentions(pattern, controller.signal, 0, items => {
          if (controller.signal.aborted) return;
          if (loadingDelayTimerRef.current) clearTimeout(loadingDelayTimerRef.current);
          const suggestions = mergeResources(items, getMcpResourceSuggestions(pattern, mcpResources));
          setState(prev => ({ ...prev, suggestions, activeIndex: 0, visibleStartIndex: 0,
            showSuggestions: true, isLoading: false }));
        });
        if (controller.signal.aborted) return;
        const fileSuggestions = remote ?? (await fileSearchRef.current!.search('@' + pattern.slice(1)))
          .map(suggestion => ({ ...suggestion, group: '文件和文件夹',
            reference: '@./' + suggestion.value.replace(/\\/g, '\\\\').replace(/ /g, '\\ ') }));
        
        logger.debug('[@Completion] File search completed', {
          component: 'useAtCompletion',
          pattern,
          resultCount: fileSuggestions.length,
          firstFew: fileSuggestions.slice(0, 3).map(s => s.label)
        });
        
        // Don't update if aborted
        if (controller.signal.aborted) {
          return;
        }

        // Merge file suggestions with MCP resources
        const mcpSuggestions = getMcpResourceSuggestions(pattern, mcpResources);
        const allSuggestions = mergeResources(fileSuggestions, mcpSuggestions);

        // Cache file results
        if (remote) {
          if (searchCache.size >= 64) searchCache.delete(searchCache.keys().next().value!);
          searchCache.set(cacheKey, { suggestions: fileSuggestions, timestamp: Date.now() });
        }

        // Clear loading delay timer
        if (loadingDelayTimerRef.current) {
          clearTimeout(loadingDelayTimerRef.current);
        }

        setState(prev => {
          const active = prev.showSuggestions ? prev.suggestions[prev.activeIndex]?.value : undefined;
          const index = allSuggestions.findIndex(item => item.value === active);
          return { ...prev, suggestions: allSuggestions, isLoading: false,
            showSuggestions: allSuggestions.length > 0,
            activeIndex: index >= 0 ? index : allSuggestions.length > 0 ? 0 : -1,
            visibleStartIndex: index >= 0 ? prev.visibleStartIndex : 0 };
        });
      } catch (error) {
        if (controller.signal.aborted) return;
        // Clear loading delay timer
        if (loadingDelayTimerRef.current) {
          clearTimeout(loadingDelayTimerRef.current);
        }
        
        // Error is silently handled by resetting state
        setState(prev => ({
          ...prev,
          isLoading: false,
          showSuggestions: false,
          suggestions: []
        }));
      }
    }, debounceMs);

    return () => {
      if (debounceTimerRef.current) {
        clearTimeout(debounceTimerRef.current);
      }
      if (loadingDelayTimerRef.current) {
        clearTimeout(loadingDelayTimerRef.current);
      }
      if (abortControllerRef.current) {
        abortControllerRef.current.abort();
      }
    };
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [inputText, cursorPosition, cwd, enabled, debounceMs, loadingDelayMs, mcpResourcesKey, triggerRevision]);

  // Navigate up (previous suggestion)
  const navigateUp = useCallback(() => {
    setState(prev => {
      if (prev.suggestions.length === 0) return prev;
      
      const newIndex = prev.activeIndex <= 0
        ? prev.suggestions.length - 1
        : prev.activeIndex - 1;
      
      // Adjust visible window for scrolling
      const MAX_VISIBLE = 8;
      let newVisibleStart = prev.visibleStartIndex;
      if (newIndex < newVisibleStart) {
        newVisibleStart = newIndex;
      } else if (newIndex >= newVisibleStart + MAX_VISIBLE) {
        newVisibleStart = Math.max(0, newIndex - MAX_VISIBLE + 1);
      }
      
      return {
        ...prev,
        activeIndex: newIndex,
        visibleStartIndex: newVisibleStart
      };
    });
  }, []);

  // Navigate down (next suggestion)
  const navigateDown = useCallback(() => {
    setState(prev => {
      if (prev.suggestions.length === 0) return prev;
      
      const newIndex = prev.activeIndex >= prev.suggestions.length - 1
        ? 0
        : prev.activeIndex + 1;
      
      // Adjust visible window for scrolling
      const MAX_VISIBLE = 8;
      let newVisibleStart = prev.visibleStartIndex;
      if (newIndex < newVisibleStart) {
        newVisibleStart = 0;
      } else if (newIndex >= newVisibleStart + MAX_VISIBLE) {
        newVisibleStart = Math.min(
          prev.suggestions.length - MAX_VISIBLE,
          newIndex - MAX_VISIBLE + 1
        );
      }
      
      return {
        ...prev,
        activeIndex: newIndex,
        visibleStartIndex: newVisibleStart
      };
    });
  }, []);

  // Accept current suggestion
  const acceptSuggestion = useCallback((): string | null => {
    if (state.activeIndex < 0 || state.activeIndex >= state.suggestions.length) {
      return null;
    }

    const suggestion = state.suggestions[state.activeIndex];
    if (suggestion.nextMentionOffset && !state.isLoading) {
      const controller = new AbortController();
      abortControllerRef.current?.abort();
      abortControllerRef.current = controller;
      setState(prev => ({ ...prev, isLoading: true }));
      const offset = suggestion.nextMentionOffset;
      void searchComposerMentions(state.pattern, controller.signal, offset).then(items => {
        if (controller.signal.aborted) return;
        setState(prev => {
          if (!items) return { ...prev, isLoading: false };
          const grouped = new Map<string, Suggestion[]>();
          const known = new Set<string>();
          for (const row of [...prev.suggestions, ...items]) {
            if (row.nextMentionOffset || known.has(row.value)) continue;
            known.add(row.value);
            const group = row.group ?? '';
            if (!grouped.has(group)) grouped.set(group, []);
            grouped.get(group)!.push(row);
          }
          const firstNew = items.find(row => row.reference && !prev.suggestions.some(old => old.value === row.value));
          const suggestions = [...grouped.values()].flat();
          if (items.at(-1)?.nextMentionOffset) suggestions.push(items.at(-1)!);
          const activeIndex = firstNew ? suggestions.indexOf(firstNew) : Math.min(prev.activeIndex, suggestions.length - 1);
          return { ...prev, suggestions, activeIndex, isLoading: false,
            visibleStartIndex: Math.max(0, activeIndex - 7) };
        });
      });
      return null;
    }
    if (suggestion.nextMentionOffset) return null;
    
    // Find @ position
    const textBefore = cpSlice(inputText, 0, cursorPosition);
    const atPos = findMentionStart(textBefore);
    
    if (atPos === -1) {
      return null;
    }

    // Replace from @ to cursor with completed value
    const before = textBefore.substring(0, atPos);
    const after = cpSlice(inputText, cursorPosition);
    
    // Add space after completion for better UX
    const completed = `${before}${suggestion.reference ?? `@${suggestion.value}`} ${after}`;
    
    // Reset suggestions after completion
    abortControllerRef.current?.abort();
    setState(prev => ({
      ...prev,
      showSuggestions: false,
      activeIndex: -1
    }));
    
    return completed;
  }, [state.activeIndex, state.suggestions, state.pattern, state.isLoading, inputText, cursorPosition]);

  // Reset autocomplete state
  const reset = useCallback(() => {
    // Clear timers
    if (debounceTimerRef.current) {
      clearTimeout(debounceTimerRef.current);
    }
    if (loadingDelayTimerRef.current) {
      clearTimeout(loadingDelayTimerRef.current);
    }
    if (abortControllerRef.current) {
      abortControllerRef.current.abort();
    }
    
    setState({
      suggestions: [],
      activeIndex: -1,
      isLoading: false,
      showSuggestions: false,
      pattern: '',
      mode: CompletionMode.IDLE,
      visibleStartIndex: 0,
      isPerfectMatch: false
    });
  }, []);

  // Manually trigger autocomplete
  const trigger = useCallback(() => {
    if (!enabled || !fileSearchRef.current) {
      return;
    }

    setTriggerRevision(revision => revision + 1);
  }, [enabled]);

  return {
    ...state,
    navigateUp,
    navigateDown,
    acceptSuggestion,
    reset,
    trigger
  };
}
