import { useCallback, useEffect, useRef } from 'react';
import { randomUUID } from 'node:crypto';
import { useStdout } from '@jrichman/ink';
import { ClientConfig, Message } from '../../types/index.js';
import { logger } from '../../utils/logger.js';
import { recordFlicker } from '../../utils/flickerMonitor.js';
import { createWorkspaceWatcher } from '../../utils/workspaceWatcher.js';
import { UseACPResult, DiffViewState, DiffFileSummary } from './types.js';
import { useACPState } from './state/index.js';
import { useStreamingMessages } from './streaming/index.js';
import { useClientEvents } from './events/index.js';
import { createSystemMessage } from './systemMessage.js';
import { slashCommandService } from '../../services/slashCommandService.js';
import { beginProgramStatusTurn, interruptProgramStatusTurn, reportProgramStatus, resumeProgramStatusInput } from '../../utils/programStatus.js';

export * from './types.js';

export function useACP(config: ClientConfig): UseACPResult {
  const state = useACPState();
  const { stdout } = useStdout();
  const diffViewRef = useRef(state.diffView);
  diffViewRef.current = state.diffView;

  // Keep messagesRef in sync with messages state for todo range tracking
  useEffect(() => {
    state.messagesRef.current = state.messages;
  }, [state.messages]);

  const { flushStreamingNow, resetStreaming, handleAgentMessage, handleToolUse, handleStreamAborted, handleStreamEnd } = useStreamingMessages({
    setMessages: state.setMessages,
    setBannerInfo: state.setBannerInfo,
    stdout,
    workingDir: config.workingDir,
    model: config.model,
    boundedViewport: true,
    pullHistoryTimeoutRef: state.pullHistoryTimeoutRef,
    messagesRef: state.messagesRef,
    setTodoItems: state.setTodoItems,
    setTodoMessageRanges: state.setTodoMessageRanges,
    setActiveStep: state.setActiveStep,
  });

  useClientEvents(config, {
    setClient: state.setClient,
    setConnectionStatus: state.setConnectionStatus,
    setLoading: state.setLoading,
    setStartupComplete: state.setStartupComplete,
    setActiveStep: state.setActiveStep,
    setTokenUsage: state.setTokenUsage,
    interactiveInputRef: state.interactiveInputRef,
    setInteractiveInput: state.setInteractiveInput,
    setLoginState: state.setLoginState,
    setMessages: state.setMessages,
    setDiffView: state.setDiffView,
    setTodoItems: state.setTodoItems,
    setTodoMessageRanges: state.setTodoMessageRanges,
    setGoalState: state.setGoalState,
    setSubAgentItems: state.setSubAgentItems,
    setSubAgentMessages: state.setSubAgentMessages,
    messagesRef: state.messagesRef,
    clientRef: state.clientRef,
    currentSessionIdRef: state.currentSessionIdRef,
    pendingHistoryRef: state.pendingHistoryRef,
    historyBufferRef: state.historyBufferRef,
    pendingUserMessageIdRef: state.pendingUserMessageIdRef,
    pullHistoryTimeoutRef: state.pullHistoryTimeoutRef,
    setBannerInfo: state.setBannerInfo,
    setCacheStatus: state.setCacheStatus,
    setCacheUsageByAgent: state.setCacheUsageByAgent,
    setTokenSpeed: state.setTokenSpeed,
    handleAgentMessage,
    handleToolUse,
    handleStreamAborted,
    handleStreamEnd,
    flushStreamingNow,
    resetStreaming,
  });

  useEffect(() => {
    state.setDiffView(null);
  }, [config.workingDir, state.bannerInfo?.workingDir]);

  const diffRequestId = state.diffView?.requestId;
  const diffScope = state.diffView?.scope;
  const diffWorkingDir = state.diffView?.workingDir;
  const diffHasFiles = Array.isArray(state.diffView?.files);
  useEffect(() => {
    const client = state.client;
    if (!client || !diffRequestId || diffScope !== 'working' ||
        !diffWorkingDir || !diffHasFiles) {
      return;
    }
    return createWorkspaceWatcher({
      workspace: diffWorkingDir,
      onChange: () => {
        const view = diffViewRef.current;
        if (!view || view.requestId !== diffRequestId || view.scope !== 'working') return;
        const paths = Array.from(new Set(view.expanded
          .filter(key => key.startsWith('working:'))
          .map(key => key.slice('working:'.length))
          .filter(Boolean)))
          .slice(0, 100);
        try {
          client.sendNotification('ui/requestDiffRefresh', {
            requestId: diffRequestId,
            paths,
          });
        } catch (error) {
          logger.warn('Failed to request a working-tree diff refresh', {
            requestId: diffRequestId, error: String(error),
          });
        }
      },
    });
  }, [state.client, diffRequestId, diffScope, diffWorkingDir, diffHasFiles]);

  const closeDiffView = useCallback(() => {
    if (state.diffView) state.client?.reportPanelToggle('diff', false);
    state.setDiffView(null);
  }, [state.diffView, state.client]);

  /**
   * Open the /diff pane from a pointer affordance instead of the composer.
   * The request id keeps results from a superseded request out of the view.
   */
  const openDiffView = useCallback(() => {
    const client = state.client;
    if (!client || !client.isConnected()) return;
    const requestId = randomUUID();
    state.setDiffView({
      requestId, content: null, error: false, files: null, patches: {}, expanded: [],
      commits: null, scope: 'working', commitFiles: {},
      workingDir: state.bannerInfo?.workingDir || config.workingDir,
    });
    client.sendMessage('/diff', undefined, { requestId }).catch(error => {
      state.setDiffView(previous => previous?.requestId === requestId &&
        previous.content === null && previous.files === null
        ? {
            ...previous, error: true,
            content: `Failed to read Git diff: ${error instanceof Error ? error.message : error}`,
          }
        : previous);
    });
  }, [state.client, state.bannerInfo?.workingDir, config.workingDir]);

  const requestDiffFile = useCallback((view: DiffViewState, path: string) => {
    state.client?.sendNotification('ui/requestDiffFile', {
      requestId: view.requestId,
      path,
      ...(view.scope === 'working' ? {} : { commit: view.scope }),
    });
  }, [state.client]);

  const scopeFiles = useCallback((view: DiffViewState): DiffFileSummary[] => {
    if (view.scope === 'working') return view.files ?? [];
    const filesState = view.commitFiles[view.scope];
    return Array.isArray(filesState) ? filesState : [];
  }, []);

  const toggleDiffFile = useCallback((path: string) => {
    const view = state.diffView;
    if (!view?.files) return;
    const key = `${view.scope}:${path}`;
    if (view.expanded.includes(key)) {
      state.setDiffView(previous => previous && previous.requestId === view.requestId
        ? { ...previous, expanded: previous.expanded.filter(item => item !== key) }
        : previous);
      return;
    }
    const file = scopeFiles(view).find(item => item.path === path);
    if (!file) return;
    const cached = view.patches[key];
    const needsPatch = !file.binary && (!cached || cached.error);
    state.setDiffView(previous => previous && previous.requestId === view.requestId
      ? {
          ...previous,
          expanded: previous.expanded.includes(key) ? previous.expanded : [...previous.expanded, key],
          patches: needsPatch
            ? { ...previous.patches, [key]: { loading: true, content: '', error: false } }
            : previous.patches,
        }
      : previous);
    if (needsPatch) requestDiffFile(view, path);
  }, [state.diffView, state.setDiffView, requestDiffFile, scopeFiles]);

  const toggleAllDiffFiles = useCallback((expand: boolean) => {
    const view = state.diffView;
    if (!view?.files) return;
    const files = scopeFiles(view);
    const keys = files.map(file => `${view.scope}:${file.path}`);
    if (!expand) {
      state.setDiffView(previous => previous && previous.requestId === view.requestId
        ? { ...previous, expanded: previous.expanded.filter(key => !keys.includes(key)) }
        : previous);
      return;
    }
    const missing = files.filter(file => !file.binary && !view.patches[`${view.scope}:${file.path}`]);
    state.setDiffView(previous => previous && previous.requestId === view.requestId
      ? {
          ...previous,
          expanded: Array.from(new Set([...previous.expanded, ...keys])),
          patches: missing.reduce((patches, file) => ({
            ...patches,
            [`${view.scope}:${file.path}`]: { loading: true, content: '', error: false },
          }), previous.patches),
        }
      : previous);
    missing.forEach(file => requestDiffFile(view, file.path));
  }, [state.diffView, state.setDiffView, requestDiffFile, scopeFiles]);

  const selectDiffCommit = useCallback((commit: string) => {
    const view = state.diffView;
    if (!view?.commits?.some(entry => entry.hash === commit)) return;
    const cached = view.commitFiles[commit];
    // An error entry is retryable; a loading entry must not duplicate requests.
    const needsFiles = cached === undefined ||
      (!Array.isArray(cached) && cached !== 'loading');
    if (view.scope === commit && !needsFiles) return;
    state.setDiffView(previous => previous && previous.requestId === view.requestId
      ? {
          ...previous,
          scope: commit,
          commitFiles: needsFiles
            ? { ...previous.commitFiles, [commit]: 'loading' }
            : previous.commitFiles,
        }
      : previous);
    if (needsFiles) {
      state.client?.sendNotification('ui/requestCommitFiles', {
        requestId: view.requestId, commit,
      });
    }
  }, [state.diffView, state.setDiffView, state.client]);

  const showWorkingTree = useCallback(() => {
    const view = state.diffView;
    if (!view || view.scope === 'working') return;
    state.setDiffView(previous => previous && previous.requestId === view.requestId
      ? { ...previous, scope: 'working' } : previous);
  }, [state.diffView, state.setDiffView]);

  const sendMessage = useCallback(async (
    content: string,
    imagePaths?: string[],
    options?: { queueId?: string; sessionRefs?: import('../../types/index.js').SessionRefHint[] },
  ) => {
    if (!state.client) {
      state.setMessages(prev => [...prev, {
        id: `warning_${Date.now()}`,
        type: 'system',
        content: 'Agent is not initialized yet. Please wait...',
        timestamp: new Date().toISOString(),
        author: 'System',
      }]);
      return;
    }
    if (!state.client.isConnected()) {
      state.setMessages(prev => [...prev, {
        id: `warning_${Date.now()}`,
        type: 'system',
        content: 'Not connected to siada-cli. Please reconnect.',
        timestamp: new Date().toISOString(),
        author: 'System',
      }]);
      return;
    }

    // Queries have their own result event: no history pull or main-turn state.
    if (/^\/effort(?:\s|$)/.test(content.trim()) || slashCommandService.isImmediateCommand(content)) {
      const isDiff = /^\/diff(?:\s|$)/.test(content.trim());
      const requestId = isDiff ? randomUUID() : undefined;
      if (requestId) state.setDiffView({
        requestId, content: null, error: false, files: null, patches: {}, expanded: [],
        commits: null, scope: 'working', commitFiles: {},
        workingDir: state.bannerInfo?.workingDir || config.workingDir,
      });
      try {
        await state.client.sendMessage(content, imagePaths, requestId ? { ...options, requestId } : options);
      } catch (error) {
        if (requestId) {
          state.setDiffView(previous => previous?.requestId === requestId &&
            previous.content === null && previous.files === null
            ? { ...previous, content: `Failed to read Git diff: ${error instanceof Error ? error.message : error}`, error: true }
            : previous);
          return;
        }
        state.setMessages(previous => [...previous, {
          id: `command_error_${Date.now()}`, type: 'error',
          content: `Failed to send command: ${error instanceof Error ? error.message : error}`,
          timestamp: new Date().toISOString(), author: 'System',
        }]);
      }
      return;
    }

    // Queued send (agent is busy): the prompt is held in the preview queue and
    // is only rendered into the main conversation when the backend actually
    // consumes it (queue_item_consumed — either a mid-turn injection or an
    // end-of-turn flush). Skip the optimistic user bubble AND the pullHistory
    // sync here: rendering now would put the prompt on screen prematurely, and
    // a mid-turn pullHistory could later re-render the already-injected item
    // (signature divergence), causing duplicates.
    if (options?.queueId) {
      // TODO: Reconcile queue rows by queueId for mid-turn injection and ordered queue IDs for a merged flush.
      try {
        await state.client.sendMessage(content, imagePaths, options);
      } catch (error) {
        state.setMessages(prev => [...prev, {
          id: `error_${Date.now()}`,
          type: 'error',
          content: `Failed to send message: ${error instanceof Error ? error.message : 'Unknown error'}`,
          timestamp: new Date().toISOString(),
          author: 'System',
        }]);
      }
      return;
    }

    // /btw side-question commands are rendered in the SideQuestionPanel only;
    // they must NOT appear as a user bubble in the main conversation.
    const trimmedContent = content.trim();
    const isBtwCommand =
      trimmedContent === '/btw' || trimmedContent.startsWith('/btw ');
    // Side questions and queued prompts do not own the main agent's state.
    if (!isBtwCommand) beginProgramStatusTurn();

    // Deferred rendering: send pullHistory notification before user message
    // This triggers cross-channel session sync (IM → TUI)
    const submissionId = randomUUID();
    const userMsgId = `user_${submissionId}`;
    state.pendingHistoryRef.current = true;
    state.historyBufferRef.current = [];
    // Only track the pending user message id when we will actually render it.
    state.pendingUserMessageIdRef.current = isBtwCommand ? null : userMsgId;
    state.client.sendNotification('session/pullHistory', {});
    
    // Set a timeout to auto-reset the pending flag in case pullHistoryDone never arrives
    if (state.pullHistoryTimeoutRef.current) {
      clearTimeout(state.pullHistoryTimeoutRef.current);
    }
    state.pullHistoryTimeoutRef.current = setTimeout(() => {
      if (state.pendingHistoryRef.current) {
        logger.warn('pullHistory timeout, flushing buffer before user message', {
          component: 'useACP',
          operation: 'pullHistory_timeout',
        });
        // Flush any buffered messages, inserting before the user message by ID
        const buffered = state.historyBufferRef.current;
        const pendingId = state.pendingUserMessageIdRef.current;
        state.historyBufferRef.current = [];
        state.pendingHistoryRef.current = false;
        state.pendingUserMessageIdRef.current = null;
        if (buffered.length > 0) {
          state.setMessages(prev => {
            const userIdx = pendingId ? prev.findIndex(m => m.id === pendingId) : -1;
            if (userIdx >= 0) {
              const before = prev.slice(0, userIdx);
              const after = prev.slice(userIdx);
              return [...before, ...buffered, ...after];
            }
            return [...prev, ...buffered];
          });
        }
      }
      state.pullHistoryTimeoutRef.current = null;
    }, 3000);

    if (!isBtwCommand) {
      const commandEchoRequestId = state.client.reportCommandEcho?.(trimmedContent, submissionId);
      state.setMessages(prev => [...prev, {
        id: userMsgId,
        type: 'user',
        content,
        timestamp: new Date().toISOString(),
        author: 'You',
        metadata: { sendPending: true, commandEchoRequestId, localSubmissionId: submissionId },
      }]);
    }

    try {
      await state.client.sendMessage(content, imagePaths, { ...options, requestId: submissionId });
      if (!isBtwCommand) state.setMessages(previous => previous.map(message =>
        message.id === userMsgId ? { ...message, metadata: { ...message.metadata, sendPending: false } } : message));
    } catch (error) {
      if (!isBtwCommand) state.setMessages(previous => previous.map(message =>
        message.id === userMsgId ? { ...message, metadata: { ...message.metadata, sendPending: false, sendFailed: true } } : message));
      state.setMessages(prev => [...prev, {
        id: `error_${Date.now()}`,
        type: 'error',
        content: `Failed to send message: ${error instanceof Error ? error.message : 'Unknown error'}`,
        timestamp: new Date().toISOString(),
        author: 'System',
      }]);
      state.setLoading(false);
      reportProgramStatus({ state: 'error', msg: 'Failed to send message' });
    }
  }, [state.client, config.workingDir, state.bannerInfo?.workingDir]);

  const cancelPendingQueue = useCallback(() => {
    state.client?.cancelPendingQueue();
  }, [state.client]);

  // Keep the durable interrupt notice separate from the expiring quit shortcut.
  // Esc (flush queue and run) suppresses it because a queued prompt replaces it.
  const stopExecution = useCallback(async (showInterruptMessage: boolean = true) => {
    if (!state.client || !state.client.isConnected()) return;
    interruptProgramStatusTurn();
    try {
      await state.client.interrupt({ silent: !showInterruptMessage });
      state.setInteractiveInput(null);
      if (showInterruptMessage) {
        const message = createSystemMessage('Execution interrupted');
        state.setMessages(prev => [...prev, message]);
      }
    } catch (error) {
      logger.error('Failed to interrupt execution', error);
      state.setInteractiveInput(null);
    }
  }, [state.client]);


  const addMessage = useCallback((message: Message) => {
    state.setMessages(prev => [...prev, message]);
  }, []);

  const updateMessage = useCallback((id: string, updates: Partial<Message>) => {
    state.setMessages(prev => prev.map(msg => msg.id === id ? { ...msg, ...updates } : msg));
  }, []);

  const removeMessage = useCallback((id: string) => {
    // If the removed message is the deferred-rendering anchor, drop the
    // anchor as well so a late pullHistory flush appends at the end instead
    // of hunting for a message that no longer exists.
    if (state.pendingUserMessageIdRef.current === id) {
      state.pendingUserMessageIdRef.current = null;
    }
    state.setMessages(prev => prev.filter(msg => msg.id !== id));
  }, []);

  const sendInteractiveInput = useCallback(async (input: string) => {
    if (!state.client || !state.client.isConnected()) return;
    resumeProgramStatusInput();
    try {
      await state.client.sendMessage(input, undefined, { historyObservation: false });
      state.setInteractiveInput(null);
      state.setLoading(true);
    } catch (error) {
      reportProgramStatus({ state: 'error', msg: 'Failed to send interactive input' });
      logger.error('Failed to send interactive input', error);
      state.setInteractiveInput(null);
    }
  }, [state.client]);

  const clearMessages = useCallback(() => {
    recordFlicker('clearMessages', `useACP.clearMessages — clearing ${state.messagesRef.current?.length ?? 0} messages`);
    state.setMessages([]);
  }, []);

  return {
    client: state.client,
    clientRef: state.clientRef,
    messages: state.messages,
    connectionStatus: state.connectionStatus,
    loading: state.loading,
    startupComplete: state.startupComplete,
    activeStep: state.activeStep,
    bannerInfo: state.bannerInfo,
    tokenUsage: state.tokenUsage,
    interactiveInput: state.interactiveInput,
    loginState: state.loginState,
    diffView: state.diffView,
    closeDiffView,
    openDiffView,
    toggleDiffFile,
    toggleAllDiffFiles,
    selectDiffCommit,
    showWorkingTree,
    sendMessage,
    sendInteractiveInput,
    stopExecution,
    cancelPendingQueue,
    addMessage,
    updateMessage,
    removeMessage,
    clearMessages,
    sessionId: state.currentSessionIdRef.current,
    cacheStatus: state.cacheStatus,
    cacheUsageByAgent: state.cacheUsageByAgent,
    tokenSpeed: state.tokenSpeed,
    todoItems: state.todoItems,
    todoMessageRanges: state.todoMessageRanges,
    goalState: state.goalState,
    subAgentItems: state.subAgentItems,
    subAgentMessages: state.subAgentMessages,
  };
}
