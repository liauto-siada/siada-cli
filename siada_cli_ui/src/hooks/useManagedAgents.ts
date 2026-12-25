import { useCallback, useEffect, useRef, useState } from 'react';
import type { AgentControlOptions, SiadaACPClient } from '../acp/client.js';
import type { Message } from '../types/index.js';
import { compareAgentOrder } from '../utils/agentHierarchy.js';
import { logger } from '../utils/logger.js';
import type { CacheUsage } from '../utils/cacheUsage.js';

export interface ManagedAgentSummary {
  agent_id: string;
  rootId: string;
  parentId: string | null;
  title: string;
  displayName?: string;
  number?: string;
  ordinal?: number;
  taskTitle?: string;
  status: string;
  turn_id: number;
  model?: string;
  nextModel?: string;
  controlMode: string;
  sequence: number;
  cacheUsage?: CacheUsage | null;
  pendingCount?: number;
}

export interface ManagedAgentView extends ManagedAgentSummary {
  metadataSequence?: number;
  snapshotSequence?: number;
  error?: string;
  entries: ManagedAgentEntry[];
  historyBefore?: number | null;
  pending?: Array<{ id: string; text: string; state: string }>;
}

interface ManagedAgentEntry {
  id?: string;
  kind: string;
  text: string;
  isComplete?: boolean;
  origin?: string;
  sequence?: number;
  historyIndex?: number;
  fromOlderPage?: boolean;
}

interface ManagedAgentHistoryPage {
  rootId: string;
  agent_id: string;
  entries: ManagedAgentEntry[];
  historyBefore: number | null;
}

export interface ManagedAgentConnection {
  agentId: string;
  status: 'connecting' | 'connected' | 'unconfirmed';
  error?: string;
}

export function managedAgentMessages(view: ManagedAgentView, includeOlder = true): Message[] {
  const messages = view.entries.flatMap<Message>((entry, index) => {
    // Match the legacy detail view: raw tool results duplicate the call row.
    if (entry.kind === 'tool_output' || !includeOlder && entry.fromOlderPage) return [];
    return [{
      id: `${view.agent_id}:${entry.id ?? entry.historyIndex ?? index}`,
      type: entry.kind === 'user' ? 'user' : entry.kind === 'error' ? 'error' : 'agent',
      author: entry.kind === 'user' ? entry.origin?.startsWith('agent:') ? 'Parent agent' : 'You' : view.title,
      timestamp: '1970-01-01T00:00:00Z',
      content: entry.text,
      metadata: entry.kind === 'thinking'
        ? { subtype: 'thinking', isStreaming: entry.isComplete === false, streamEnd: entry.isComplete !== false }
        : entry.kind === 'tool_call'
          ? { subtype: 'tool_use' } : { subtype: 'answer' },
    }];
  });
  if (view.error) messages.push({
    id: `${view.agent_id}:error:${view.turn_id}`, type: 'error', author: view.title,
    timestamp: '1970-01-01T00:00:00Z', content: view.error,
  });
  return messages;
}

export function useManagedAgents(client: SiadaACPClient | null, rootId: string | null) {
  const [views, setViews] = useState<Map<string, ManagedAgentView>>(new Map());
  const [focusedId, setFocusedId] = useState<string | null>(null);
  const [connection, setConnection] = useState<ManagedAgentConnection | null>(null);
  const connectionRef = useRef<ManagedAgentConnection | null>(null);
  const focusedRef = useRef<string | null>(null);
  const rootRef = useRef(rootId);
  rootRef.current = rootId;
  const clientRef = useRef(client);
  clientRef.current = client;
  const selectionGeneration = useRef(0);
  const sessionGeneration = useRef(0);
  const lateResponseAbort = useRef<AbortController | null>(null);
  const historyRequests = useRef(new Map<string, Promise<void>>());
  const updateConnection = useCallback((value: ManagedAgentConnection | null) => {
    connectionRef.current = value;
    setConnection(value);
  }, []);

  const merge = useCallback((view: ManagedAgentSummary | ManagedAgentView) => {
    if (!view || view.rootId !== rootRef.current) return;
    setViews(previous => {
      const current = previous.get(view.agent_id);
      const metadataSequence = current?.metadataSequence ?? -1;
      const snapshotSequence = current?.snapshotSequence ?? -1;
      const sequence = Math.max(view.sequence, current?.sequence ?? -1);
      if (!('entries' in view)) {
        if (metadataSequence > view.sequence) return previous;
        // A roster response can update state without covering any history entries.
        return new Map(previous).set(view.agent_id, {
          ...current, ...view, entries: current?.entries ?? [],
          metadataSequence: view.sequence, snapshotSequence, sequence,
        });
      }
      if (snapshotSequence > view.sequence) return previous;
      let historyBefore = view.historyBefore;
      const start = historyBefore ?? 0;
      const keepPrefix = historyBefore !== undefined && current?.historyBefore !== undefined
        && current.entries.some(entry => entry.historyIndex === start - 1);
      const entries = keepPrefix
        ? current.entries.filter(entry => (entry.historyIndex ?? Infinity) < start)
        : [];
      if (keepPrefix) historyBefore = current.historyBefore;
      const newerEntries = current?.entries.filter(entry => (entry.sequence ?? -1) > view.sequence
        && (entry.historyIndex ?? Infinity) >= start) ?? [];
      const newerById = new Map(newerEntries.map(entry => [entry.id, entry]));
      const olderIndexes = new Set(current?.entries.filter(entry => entry.fromOlderPage).map(entry => entry.historyIndex));
      for (const entry of view.entries) {
        const latest = (entry.id && newerById.get(entry.id)) || entry;
        entries.push(olderIndexes.has(entry.historyIndex) ? { ...latest, fromOlderPage: true } : latest);
        if (entry.id) newerById.delete(entry.id);
      }
      for (const entry of newerEntries) {
        if (newerById.has(entry.id)) entries.push(entry);
      }
      const metadata = current && metadataSequence > view.sequence ? current : view;
      return new Map(previous).set(view.agent_id, {
        ...metadata, entries, historyBefore, error: view.error, pending: view.pending,
        metadataSequence: Math.max(metadataSequence, view.sequence), snapshotSequence: view.sequence, sequence,
      });
    });
  }, []);

  const mergeEntry = useCallback((update: {
    rootId: string; agentId: string; sequence: number; entry: ManagedAgentView['entries'][number];
  }) => {
    if (update?.rootId !== rootRef.current || !update.entry?.id) return;
    setViews(previous => {
      const view = previous.get(update.agentId);
      if (!view || (view.snapshotSequence ?? -1) >= update.sequence) return previous;
      const historyIndex = update.entry.historyIndex;
      if (historyIndex !== undefined && view.historyBefore != null && historyIndex < view.historyBefore) {
        return previous;
      }
      const entries = [...view.entries];
      const index = entries.findIndex(entry => entry.id === update.entry.id);
      if (index >= 0 && (entries[index].sequence ?? -1) >= update.sequence) return previous;
      const entry = { ...entries[index], ...update.entry, sequence: update.sequence };
      if (index < 0) entries.push(entry);
      else entries[index] = entry;
      return new Map(previous).set(update.agentId, {
        ...view, entries, sequence: Math.max(view.sequence, update.sequence),
      });
    });
  }, []);

  useEffect(() => {
    setViews(new Map());
    setFocusedId(null);
    focusedRef.current = null;
    updateConnection(null);
    selectionGeneration.current++;
    sessionGeneration.current++;
    const disconnected = () => {
      lateResponseAbort.current?.abort();
      selectionGeneration.current++;
      sessionGeneration.current++;
      const agentId = focusedRef.current;
      if (agentId) updateConnection({ agentId, status: 'unconfirmed' });
    };
    client?.adapter.on('context/agentSnapshot', merge);
    client?.adapter.on('context/agentEntry', mergeEntry);
    client?.on('disconnected', disconnected);
    return () => {
      lateResponseAbort.current?.abort();
      selectionGeneration.current++;
      sessionGeneration.current++;
      client?.adapter.off('context/agentSnapshot', merge);
      client?.adapter.off('context/agentEntry', mergeEntry);
      client?.off('disconnected', disconnected);
    };
  }, [client, rootId, merge, mergeEntry, updateConnection]);

  const request = useCallback(async (
    action: string, agentId: string, options = {}, handlers?: AgentControlOptions,
  ) => {
    if (!client || !rootId) throw new Error('Agent session is not ready');
    return handlers
      ? client.controlAgent({ rootId, agentId, action, ...options }, handlers)
      : client.controlAgent({ rootId, agentId, action, ...options });
  }, [client, rootId]);

  const refresh = useCallback(async () => {
    if (!rootId) return;
    const result = await request('list', rootId);
    for (const view of result.agents) merge(view);
  }, [request, rootId, merge]);

  useEffect(() => {
    if (!client || !rootId) return;
    let cancelled = false;
    let rosterGeneration = 0;
    const load = () => {
      const generation = ++rosterGeneration;
      void request('list', rootId).then(result => {
        if (!cancelled && generation === rosterGeneration) {
          for (const view of result.agents) merge(view);
        }
      }).catch(error => {
        if (!cancelled) logger.warn('Unable to load managed agent roster', {
          component: 'useManagedAgents', operation: 'list', error: String(error),
        });
      });
    };
    client.adapter.on('ready', load);
    client.adapter.on('ui:loadHistory', load);
    load();
    return () => {
      cancelled = true;
      client.adapter.off('ready', load);
      client.adapter.off('ui:loadHistory', load);
    };
  }, [client, rootId, request, merge]);

  const select = useCallback(async (agentId: string | null) => {
    lateResponseAbort.current?.abort();
    lateResponseAbort.current = new AbortController();
    const generation = ++selectionGeneration.current;
    if (!agentId || agentId === rootId) {
      focusedRef.current = null;
      setFocusedId(null);
      updateConnection(null);
      return;
    }
    // Focus belongs to the user; a backend response must never decide it later.
    focusedRef.current = agentId;
    setFocusedId(agentId);
    updateConnection({ agentId, status: 'connecting' });
    const session = sessionGeneration.current;
    const isCurrentSession = () => session === sessionGeneration.current
      && rootId === rootRef.current && client === clientRef.current;
    const applyView = (view: ManagedAgentView) => {
      if (!isCurrentSession()) return;
      if (view?.agent_id !== agentId || view?.rootId !== rootId) {
        throw new Error('Agent response identity mismatch');
      }
      merge(view);
      if (generation === selectionGeneration.current && focusedRef.current === agentId) {
        updateConnection({ agentId, status: 'connected' });
      }
    };
    void request('resume', agentId, {}, {
      lateResponseSignal: lateResponseAbort.current.signal,
      onLateResponse: (view, error) => {
        if (!error) applyView(view);
      },
    }).then(applyView).catch(error => {
      if (!isCurrentSession() || generation !== selectionGeneration.current) return;
      updateConnection({ agentId, status: 'unconfirmed', error: String(error) });
      logger.warn('Unable to confirm managed agent connection', {
        component: 'useManagedAgents', operation: 'resume', agentId, error: String(error),
      });
    });
  }, [request, rootId, client, merge, updateConnection]);

  const retry = useCallback(async () => {
    if (focusedRef.current) await select(focusedRef.current);
  }, [select]);

  const current = focusedId ? views.get(focusedId) : undefined;
  const loadOlder = useCallback(async (forNativeReplay = false) => {
    const before = current?.historyBefore;
    const target = current?.agent_id;
    if (before == null || !target || focusedRef.current !== target ||
      connectionRef.current?.status !== 'connected') return;
    const session = sessionGeneration.current;
    const key = `${session}:${target}:${before}`;
    const inFlight = historyRequests.current.get(key);
    if (inFlight) return inFlight;
    const task = request('history', target, { before }).then((page: ManagedAgentHistoryPage) => {
      if (session !== sessionGeneration.current || rootId !== rootRef.current || client !== clientRef.current) return;
      if (page.rootId !== rootId || page.agent_id !== target) throw new Error('Agent history identity mismatch');
      if (page.historyBefore !== null &&
          (!Number.isInteger(page.historyBefore) || page.historyBefore < 1 || page.historyBefore >= before)) {
        throw new Error('Agent history cursor did not advance');
      }
      setViews(previous => {
        const view = previous.get(target);
        if (!view || view.historyBefore !== before) return previous;
        const older = forNativeReplay ? page.entries :
          page.entries.map(entry => ({ ...entry, fromOlderPage: true }));
        return new Map(previous).set(target, {
          ...view, entries: [...older, ...view.entries], historyBefore: page.historyBefore,
        });
      });
    }).catch(error => {
      if (session === sessionGeneration.current && focusedRef.current === target) throw error;
    }).finally(() => {
      historyRequests.current.delete(key);
    });
    historyRequests.current.set(key, task);
    return task;
  }, [current?.historyBefore, current?.agent_id, request, rootId, client]);

  const perform = useCallback(async (action: string, options = {}) => {
    const target = focusedRef.current;
    if (!target) throw new Error('Select a child agent first');
    if (connectionRef.current?.agentId !== target || connectionRef.current.status !== 'connected') {
      throw new Error('Agent connection is not confirmed; retry before sending controls');
    }
    const result = await request(action, target, options);
    if (result.agent_id) merge(result);
    return result;
  }, [request, merge]);

  return {
    agents: [...views.values()].sort(compareAgentOrder),
    focusedId, current,
    connection: focusedId && connection?.agentId === focusedId ? connection : null,
    refresh, select, retry, perform, loadOlder,
  };
}