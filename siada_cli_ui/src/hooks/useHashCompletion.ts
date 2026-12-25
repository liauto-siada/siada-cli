/**
 * useHashCompletion Hook
 * Provides `#` autocomplete for referencing saved sessions with `/resume`-parity ordering and scope switching.
 */

import { useState, useEffect, useCallback, useRef } from 'react';
import { loadSessions } from '../services/sessionLoader.js';
import { sortSessions, filterSessions, formatTimeAgo } from '../utils/sessionUtils.js';
import { cpSlice } from '../components/Input/textUtils.js';
import { CompletionMode } from '../types/autocomplete.js';
import type { Suggestion, AutoCompleteState } from '../types/autocomplete.js';
import type { SessionInfo, SessionRefHint } from '../types/session.js';
import { logger } from '../utils/logger.js';

export type HashSessionScope = 'current' | 'all';

export interface ActiveHashTrigger {
  /** UTF-16 start index of `#` within the code-point slice before the cursor */
  hashPos: number;
  /** Raw token from `#` up to cursorPosition */
  pattern: string;
  /** Parsed filter query after `#` (or `#all:`) */
  query: string;
  /** True when user explicitly typed `#all:` to force all-projects scope */
  forceAllScope: boolean;
}

/** Format a selected session ID into the composer reference token. */
export function formatSessionRefToken(sessionId: string): string {
  return `#[session-${sessionId}]`;
}

/** Detect an active `#` completion token at the code-point cursor position. */
export function findActiveHashTrigger(
  inputText: string,
  cursorPosition: number,
): ActiveHashTrigger | null {
  const textBefore = cpSlice(inputText, 0, cursorPosition);
  const hashPos = textBefore.lastIndexOf('#');
  if (hashPos === -1) return null;

  const charBefore = hashPos === 0 ? '' : textBefore[hashPos - 1];
  if (hashPos > 0 && !/\s/.test(charBefore ?? '')) {
    return null;
  }

  const afterHash = textBefore.substring(hashPos + 1);
  // Stop completion on whitespace or once a `#[session-...]` token is closed.
  if (/\s/.test(afterHash) || afterHash.includes(']')) {
    return null;
  }

  const textAfter = cpSlice(inputText, cursorPosition);
  const spaceAfter = textAfter.indexOf(' ');
  const hashAfter = textAfter.indexOf('#');
  // Do not interrupt mid-word edits (mirrors useAtCompletion).
  if (textAfter.length > 0 && spaceAfter !== 0 && (spaceAfter > 0 || hashAfter < 0)) {
    return null;
  }

  const forceAllScope = afterHash.toLowerCase().startsWith('all:');
  const query = forceAllScope ? afterHash.slice(4) : afterHash;
  return {
    hashPos,
    pattern: textBefore.substring(hashPos),
    query,
    forceAllScope,
  };
}

export interface UseHashCompletionOptions {
  inputText: string;
  cursorPosition: number;
  cwd: string;
  currentSessionId?: string | null;
  enabled?: boolean;
}

export interface UseHashCompletionResult extends AutoCompleteState {
  scope: HashSessionScope;
  toggleScope: () => void;
  navigateUp: () => void;
  navigateDown: () => void;
  acceptSuggestion: () => string | null;
  reset: () => void;
  trigger: () => void;
}

interface SessionCacheEntry {
  sessions: SessionInfo[];
  timestamp: number;
}

const sessionCache = new Map<string, SessionCacheEntry>();
const SESSION_CACHE_TTL_MS = 10_000;
const MAX_VISIBLE_SUGGESTIONS = 8;
const MAX_RESULTS = 30;

export function clearHashSessionCache(): void {
  sessionCache.clear();
}

function loadCachedSessions(
  scope: HashSessionScope,
  cwd: string,
  currentSessionId?: string | null,
): SessionInfo[] {
  const cacheKey = `${cwd}::${scope}::${currentSessionId ?? ''}`;
  const cached = sessionCache.get(cacheKey);
  if (cached && Date.now() - cached.timestamp < SESSION_CACHE_TTL_MS) {
    return cached.sessions;
  }

  const loaded = loadSessions(scope, cwd, currentSessionId ?? undefined);
  const sorted = sortSessions(loaded, 'date', false);
  sessionCache.set(cacheKey, { sessions: sorted, timestamp: Date.now() });
  return sorted;
}

function toSessionSuggestion(session: SessionInfo, scope: HashSessionScope): Suggestion {
  const rawTitle = (session.displayName || session.firstUserMessage || 'Untitled Session')
    .replace(/[\r\n]+/g, ' ')
    .replace(/\s+/g, ' ')
    .trim();

  const label =
    scope === 'all' && session.projectName
      ? `[${session.projectName}] ${rawTitle}`
      : rawTitle;

  const shortId = session.sessionId.slice(-8);
  const timeAgo = formatTimeAgo(session.lastUpdated);
  const description = `${timeAgo} · ${session.messageCount} msgs · ${shortId}`;

  const sessionRef: SessionRefHint = {
    session_id: session.sessionId,
    ...(session.projectRoot && session.projectRoot !== 'Unknown'
      ? { project_root: session.projectRoot }
      : {}),
    ...(session.projectHash ? { project_hash: session.projectHash } : {}),
    ...(rawTitle ? { title: rawTitle } : {}),
  };

  return {
    label,
    value: formatSessionRefToken(session.sessionId),
    description,
    type: 'session',
    sessionRef,
  };
}

export function useHashCompletion({
  inputText,
  cursorPosition,
  cwd,
  currentSessionId,
  enabled = true,
}: UseHashCompletionOptions): UseHashCompletionResult {
  const [scope, setScope] = useState<HashSessionScope>('current');
  const [state, setState] = useState<AutoCompleteState>({
    suggestions: [],
    activeIndex: -1,
    isLoading: false,
    showSuggestions: false,
    pattern: '',
    mode: CompletionMode.IDLE,
    visibleStartIndex: 0,
    isPerfectMatch: false,
  });

  const wasForceAllRef = useRef(false);

  const computeSuggestions = useCallback(
    (triggerInfo: ActiveHashTrigger, effectiveScope: HashSessionScope) => {
      try {
        const allLoaded = loadCachedSessions(effectiveScope, cwd, currentSessionId);
        // Exclude the active session itself by default so `#` references other sessions.
        const candidates = currentSessionId
          ? allLoaded.filter(session => session.sessionId !== currentSessionId)
          : allLoaded;

        const filtered = filterSessions(candidates, triggerInfo.query);
        const suggestions = filtered
          .slice(0, MAX_RESULTS)
          .map(session => toSessionSuggestion(session, effectiveScope));

        setState({
          suggestions,
          activeIndex: suggestions.length > 0 ? 0 : -1,
          isLoading: false,
          showSuggestions: true,
          pattern: triggerInfo.pattern,
          mode: CompletionMode.HASH,
          visibleStartIndex: 0,
          isPerfectMatch: false,
        });
      } catch (error) {
        logger.warn('[#Completion] Failed to load session suggestions', { error });
        setState(prev => ({
          ...prev,
          suggestions: [],
          activeIndex: -1,
          isLoading: false,
          showSuggestions: false,
          mode: CompletionMode.IDLE,
        }));
      }
    },
    [cwd, currentSessionId],
  );

  useEffect(() => {
    if (!enabled) {
      wasForceAllRef.current = false;
      setScope(prev => (prev === 'current' ? prev : 'current'));
      setState(prev =>
        prev.showSuggestions || prev.mode !== CompletionMode.IDLE
          ? {
              ...prev,
              suggestions: [],
              activeIndex: -1,
              showSuggestions: false,
              mode: CompletionMode.IDLE,
              visibleStartIndex: 0,
            }
          : prev,
      );
      return;
    }

    const triggerInfo = findActiveHashTrigger(inputText, cursorPosition);
    if (!triggerInfo) {
      wasForceAllRef.current = false;
      setScope(prev => (prev === 'current' ? prev : 'current'));
      setState(prev =>
        prev.showSuggestions || prev.mode !== CompletionMode.IDLE
          ? {
              ...prev,
              suggestions: [],
              activeIndex: -1,
              showSuggestions: false,
              mode: CompletionMode.IDLE,
              visibleStartIndex: 0,
            }
          : prev,
      );
      return;
    }

    // Typing `#all:` transitions scope to `'all'` once; subsequent Ctrl+A presses
    // can still toggle cleanly between `'all'` and `'current'`.
    const enteredForceAll = triggerInfo.forceAllScope && !wasForceAllRef.current;
    wasForceAllRef.current = triggerInfo.forceAllScope;
    const effectiveScope: HashSessionScope = enteredForceAll ? 'all' : scope;
    if (enteredForceAll && scope !== 'all') {
      setScope('all');
    }

    computeSuggestions(triggerInfo, effectiveScope);
  }, [enabled, inputText, cursorPosition, scope, computeSuggestions]);

  const toggleScope = useCallback(() => {
    setScope(prev => (prev === 'current' ? 'all' : 'current'));
  }, []);

  const navigateUp = useCallback(() => {
    setState(prev => {
      if (prev.suggestions.length === 0) return prev;
      const newIndex = prev.activeIndex <= 0 ? prev.suggestions.length - 1 : prev.activeIndex - 1;
      let newVisibleStart = prev.visibleStartIndex;
      if (newIndex < newVisibleStart) {
        newVisibleStart = newIndex;
      } else if (newIndex >= newVisibleStart + MAX_VISIBLE_SUGGESTIONS) {
        newVisibleStart = Math.max(0, newIndex - MAX_VISIBLE_SUGGESTIONS + 1);
      }
      return {
        ...prev,
        activeIndex: newIndex,
        visibleStartIndex: newVisibleStart,
      };
    });
  }, []);

  const navigateDown = useCallback(() => {
    setState(prev => {
      if (prev.suggestions.length === 0) return prev;
      const newIndex = prev.activeIndex >= prev.suggestions.length - 1 ? 0 : prev.activeIndex + 1;
      let newVisibleStart = prev.visibleStartIndex;
      if (newIndex < newVisibleStart) {
        newVisibleStart = 0;
      } else if (newIndex >= newVisibleStart + MAX_VISIBLE_SUGGESTIONS) {
        newVisibleStart = Math.min(
          Math.max(0, prev.suggestions.length - MAX_VISIBLE_SUGGESTIONS),
          newIndex - MAX_VISIBLE_SUGGESTIONS + 1,
        );
      }
      return {
        ...prev,
        activeIndex: newIndex,
        visibleStartIndex: newVisibleStart,
      };
    });
  }, []);

  const acceptSuggestion = useCallback((): string | null => {
    if (state.activeIndex < 0 || state.activeIndex >= state.suggestions.length) {
      return null;
    }
    const suggestion = state.suggestions[state.activeIndex];
    const triggerInfo = findActiveHashTrigger(inputText, cursorPosition);
    if (!triggerInfo) return null;

    const textBefore = cpSlice(inputText, 0, cursorPosition);
    const before = textBefore.slice(0, triggerInfo.hashPos);
    const after = cpSlice(inputText, cursorPosition);
    const separator = after.startsWith(' ') ? '' : ' ';
    const completed = `${before}${suggestion.value}${separator}${after}`;

    wasForceAllRef.current = false;
    setScope('current');
    setState(prev => ({
      ...prev,
      showSuggestions: false,
      activeIndex: -1,
    }));

    return completed;
  }, [state.activeIndex, state.suggestions, inputText, cursorPosition]);

  const reset = useCallback(() => {
    wasForceAllRef.current = false;
    setScope('current');
    setState({
      suggestions: [],
      activeIndex: -1,
      isLoading: false,
      showSuggestions: false,
      pattern: '',
      mode: CompletionMode.IDLE,
      visibleStartIndex: 0,
      isPerfectMatch: false,
    });
  }, []);

  const trigger = useCallback(() => {
    if (!enabled) return;
    const triggerInfo = findActiveHashTrigger(inputText, cursorPosition);
    if (triggerInfo) {
      sessionCache.clear();
      computeSuggestions(triggerInfo, scope);
    }
  }, [enabled, inputText, cursorPosition, scope, computeSuggestions]);

  return {
    ...state,
    scope,
    toggleScope,
    navigateUp,
    navigateDown,
    acceptSuggestion,
    reset,
    trigger,
  };
}
