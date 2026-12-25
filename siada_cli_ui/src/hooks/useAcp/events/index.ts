import { useEffect, useRef, MutableRefObject, Dispatch, SetStateAction } from 'react';
import { SiadaACPClient } from '../../../acp/client.js';
import { bindMentionCompletion } from '../../../services/mentionCompletion.js';
import { ClientConfig, Message, ConnectionStatus, type ACPStreamEnd } from '../../../types/index.js';
import { logger } from '../../../utils/logger.js';
import { recordFlicker } from '../../../utils/flickerMonitor.js';
import { TokenUsage, InteractiveInputRequest, LoginState, TodoItem, BannerInfo, TodoMessageRange, CacheStatusData, GoalState, SubAgentItem, SubAgentMessageEntry } from '../types.js';
import { mergeSubAgentEntry } from '../../../utils/subAgentMessages.js';
import { promptQueueStore } from '../../../store/promptQueueStore.js';
import { inputRestoreStore } from '../../../store/inputRestoreStore.js';
import { removeLastUserMessage } from './messageRemoval.js';
import { createSystemMessage } from '../systemMessage.js';
import { appendCommandResult, resolveCommitFilesResult, resolveDiffFileResult, resolveDiffRefreshResult, resolveDiffResult, type CommandResult, type CommitFilesResult, type DiffFileResult, type DiffRefreshResult } from './commandResult.js';
import { updateContextWindow } from './contextWindow.js';
import type { DiffViewState } from '../types.js';
import { setTerminalTitle } from '../../../utils/terminalTitle.js';
import { isThemeName, setActiveTheme } from '../../../themes/index.js';
import type { ThinkingStep } from '../../../constants/phrases.js';
import { isRenderableToolDiff } from '../../../utils/diff.js';
import {
  beginProgramStatusTurn, finishProgramStatusTurn, interruptProgramStatusTurn,
  reportProgramStatus, resetProgramStatusSession, resumeProgramStatusInput,
  setProgramStatusActivity, setProgramStatusProgress, setProgramStatusSubAgents,
} from '../../../utils/programStatus.js';
import { writeToStdout } from '../../../utils/stdio.js';
import { parseTokenSpeed, type TokenSpeed } from '../../../utils/tokenSpeed.js';
import { mergeCacheUsage, type AgentCacheUsage } from '../../../utils/cacheUsage.js';
import { goalCard, latestGoalResult, mergePulledHistory, normalizeHistory, type HistoryPayload } from './history.js';

interface EventHandlers {
  setClient: Dispatch<SetStateAction<SiadaACPClient | null>>;
  setConnectionStatus: Dispatch<SetStateAction<ConnectionStatus>>;
  setLoading: Dispatch<SetStateAction<boolean>>;
  setStartupComplete: Dispatch<SetStateAction<boolean>>;
  setActiveStep?: Dispatch<SetStateAction<ThinkingStep | null>>;
  setTokenUsage: Dispatch<SetStateAction<TokenUsage | null>>;
  interactiveInputRef: MutableRefObject<InteractiveInputRequest | null>;
  setInteractiveInput: (input: InteractiveInputRequest | null) => void;
  setLoginState: Dispatch<SetStateAction<LoginState>>;
  setMessages: Dispatch<SetStateAction<Message[]>>;
  setDiffView: Dispatch<SetStateAction<DiffViewState | null>>;
  setTodoItems: Dispatch<SetStateAction<TodoItem[]>>;
  setTodoMessageRanges: Dispatch<SetStateAction<Map<string, TodoMessageRange>>>;
  setGoalState: Dispatch<SetStateAction<GoalState | null>>;
  setSubAgentItems: Dispatch<SetStateAction<SubAgentItem[]>>;
  setSubAgentMessages: Dispatch<SetStateAction<Map<string, SubAgentMessageEntry[]>>>;
  messagesRef: MutableRefObject<Message[]>;
  clientRef: MutableRefObject<SiadaACPClient | null>;
  currentSessionIdRef: MutableRefObject<string | null>;
  pendingHistoryRef: MutableRefObject<boolean>;
  historyBufferRef: MutableRefObject<Message[]>;
  pendingUserMessageIdRef: MutableRefObject<string | null>;
  pullHistoryTimeoutRef: MutableRefObject<NodeJS.Timeout | null>;
  setBannerInfo: Dispatch<SetStateAction<BannerInfo | null>>;
  setCacheStatus: Dispatch<SetStateAction<CacheStatusData | null>>;
  setCacheUsageByAgent?: Dispatch<SetStateAction<Map<string, AgentCacheUsage>>>;
  setTokenSpeed?: Dispatch<SetStateAction<TokenSpeed | null>>;
  handleAgentMessage: (message: Message) => void;
  handleToolUse: (toolData: any) => void;
  handleStreamAborted: (data: { streamStartId?: string; reason?: string }) => void;
  handleStreamEnd: (data: ACPStreamEnd) => void;
  flushStreamingNow: () => void;
  resetStreaming: () => void;
}

export function useClientEvents(config: ClientConfig, handlers: EventHandlers): void {
  const pendingTokenSpeed = useRef<TokenSpeed | null>(null);
  const {
    setClient, setConnectionStatus, setLoading, setStartupComplete, setActiveStep, setTokenUsage,
    interactiveInputRef, setInteractiveInput, setLoginState, setMessages, setDiffView,
    setTodoItems, setTodoMessageRanges, setGoalState, setSubAgentItems, setSubAgentMessages, messagesRef,
    clientRef, currentSessionIdRef,
    pendingHistoryRef, historyBufferRef, pendingUserMessageIdRef, pullHistoryTimeoutRef,
    setBannerInfo,
    setCacheStatus, setCacheUsageByAgent,
    handleAgentMessage, handleToolUse, handleStreamAborted, handleStreamEnd, flushStreamingNow, resetStreaming,
  } = handlers;

  useEffect(() => {
    let mounted = true;
    // De-dup guard: a given queue id should only ever land on screen once,
    // even if the backend emits queue_item_consumed more than once for it.
    const consumedIds = new Set<string>();

    const initClient = async () => {
      try {
        const _acpStart = Date.now();
        logger.info(`[PERF][acp] initClient start`);
        const acpClient = new SiadaACPClient(config);
        bindMentionCompletion(acpClient);
        logger.info(`[PERF][acp] SiadaACPClient created | +${Date.now() - _acpStart}ms`);
        // Make acpClient available immediately so login-choice can be sent
        // during the startup window (before waitForReady / banner_info resolves).
        clientRef.current = acpClient;
        setStartupComplete(false);
        const todoItemsLocal: { current: TodoItem[] } = { current: [] };
        const todoRangesLocal: { current: Map<string, TodoMessageRange> } = { current: new Map() };
        let historySnapshot: HistoryPayload | undefined;
        let activeVerification: string | undefined;
        let turnActive = false;
        let suspendedPrompt: InteractiveInputRequest | null = null;
        const endInteractiveTurn = () => {
          turnActive = false;
          suspendedPrompt = null;
        };
        const seenGoalCards = new Set<string>();
        const isCurrentSession = (id?: string) => !id || !currentSessionIdRef.current || currentSessionIdRef.current === id;

        acpClient.on('connected', () => {
          if (mounted) {
            logger.info(`[PERF][acp] Client connected | +${Date.now() - _acpStart}ms`);
            setConnectionStatus(prev => ({ connected: true, connecting: false, ready: prev.ready }));
          }
        });

        acpClient.on('ready', () => {
          if (mounted) {
            logger.info(`[PERF][acp] Client ready | +${Date.now() - _acpStart}ms`);
            setConnectionStatus({ connected: true, connecting: false, ready: true });
          }
        });

        acpClient.on('agentMessage', (message: Message) => {
          if (mounted) {
            if (message.type === 'error' || message.metadata?.subtype === 'error') {
              reportProgramStatus({ state: 'error', msg: 'Agent execution failed' });
            }
            logger.debug('Received agent message', message);
            handleAgentMessage(message);
          }
        });

        acpClient.adapter.on('ui:commandResult', (result: CommandResult) => {
          if (!mounted) return;
          if (typeof result?.queueId === 'string') promptQueueStore.removeById(result.queueId);
          if (result?.command === 'diff') {
            setDiffView(previous => resolveDiffResult(previous, result));
            return;
          }
          setMessages(previous => appendCommandResult(previous, result));
        });

        acpClient.adapter.on('ui:diffFileResult', (result: DiffFileResult) => {
          if (!mounted) return;
          setDiffView(previous => resolveDiffFileResult(previous, result));
        });

        acpClient.adapter.on('ui:commitFilesResult', (result: CommitFilesResult) => {
          if (!mounted) return;
          setDiffView(previous => resolveCommitFilesResult(previous, result));
        });

        acpClient.adapter.on('ui:diffRefreshResult', (result: DiffRefreshResult) => {
          if (!mounted) return;
          setDiffView(previous => resolveDiffRefreshResult(previous, result));
        });

        // Register before connect: startup replay can finish in its stdout chunk.
        acpClient.adapter.on('ui:startupComplete', () => {
          if (mounted) setStartupComplete(true);
        });

        // A cold --resume can send ui/loadHistory immediately after its first
        // (restored) banner_info. Register before connect() resolves; App's
        // later useAdapterEvents effect would miss history arriving in the
        // same stdout chunk as that ready signal.
        acpClient.adapter.on('ui:loadHistory', (params: HistoryPayload) => {
          if (!mounted || !isCurrentSession(params?.sessionId)) return;
          const rawMessages = params?.messages;
          logger.info('Received ui:loadHistory', { messageCount: rawMessages?.length ?? 0 });
          recordFlicker('clearMessages', `ui:loadHistory — replacing messages with ${rawMessages?.length ?? 0} history items`);
          // The backend follows restored history with the matching Goal snapshot.
          historySnapshot = params?.snapshotId ? params : undefined;
          activeVerification = undefined;
          seenGoalCards.clear();
          setGoalState(historySnapshot ? {
            goal: null, verifying: false, results: historySnapshot.goalResults,
          } : null);
          setDiffView(null);
          const historyMessages = normalizeHistory(params ?? {});
          // State snapshots can arrive in the same chunk as history replay.
          // Keep range anchors in sync before React commits the replacement.
          messagesRef.current = historyMessages;
          setMessages(historyMessages);
        });

        acpClient.on('toolUse', (toolData: any) => {
          if (mounted) handleToolUse(toolData);
        });

        acpClient.on('fileEdit', (fileData: any) => {
          if (mounted) {
            flushStreamingNow();
            setMessages(prev => [...prev, {
              id: `file_${Date.now()}`,
              type: 'system',
              content: `File edited: ${fileData.path || 'unknown'}`,
              timestamp: new Date().toISOString(),
              author: 'Siada',
              fileEdits: [fileData],
            }]);
          }
        });

        acpClient.on('slashCommands:update', (commands: Array<{ name: string; description: string }>) => {
          if (mounted) {
            import('../../../services/slashCommandService.js').then(({ slashCommandService }) => {
              slashCommandService.updateCommandsFromBackend(commands);
            });
          }
        });

        acpClient.on('checkpoints:update', (checkpoints: Array<{ file_name: string; timestamp: string; tool: string; modified_files: string }>) => {
          if (mounted) {
            import('../../../services/checkpointService.js').then(({ checkpointService }) => {
              checkpointService.updateCheckpointsFromBackend(checkpoints);
            });
          }
        });

        acpClient.on('session:id', (sessionId: string) => {
          if (mounted) {
            const previousSessionId = currentSessionIdRef.current;
            const isSessionChange = previousSessionId !== null && previousSessionId !== sessionId;

            if (isSessionChange) {
              endInteractiveTurn();
              historySnapshot = undefined;
              activeVerification = undefined;
              seenGoalCards.clear();
              resetProgramStatusSession();
              setDiffView(null);
              setMessages([]);
              messagesRef.current = [];
              todoItemsLocal.current = [];
              todoRangesLocal.current.clear();
              setTodoItems([]);
              setTodoMessageRanges(new Map());
              setGoalState(null);
              setSubAgentItems([]);
              setSubAgentMessages(new Map());
              setTokenUsage(null);
              setCacheStatus(null);
              setCacheUsageByAgent?.(new Map());
              resetStreaming();
              // Reset the queue de-dup table alongside the message history.
              // Otherwise it grows monotonically across a long-lived session
              // (it is only ever added to) since ids never repeat across turns.
              consumedIds.clear();

              // Reset deferred rendering state on session change
              pendingHistoryRef.current = false;
              historyBufferRef.current = [];
              pendingUserMessageIdRef.current = null;
              if (pullHistoryTimeoutRef.current) {
                clearTimeout(pullHistoryTimeoutRef.current);
                pullHistoryTimeoutRef.current = null;
              }
              logger.info('Session changed, cleared message history', { previousSessionId, sessionId });
            }

            currentSessionIdRef.current = sessionId;
            const restored = pendingTokenSpeed.current;
            pendingTokenSpeed.current = null;
            handlers.setTokenSpeed?.(previous => {
              return restored?.session_id === sessionId ? restored : previous?.session_id === sessionId ? previous : null;
            });
            import('../../../services/checkpointService.js').then(({ checkpointService }) => {
              checkpointService.setSessionId(sessionId);
            });
          }
        });

        acpClient.on('session:title', (title: string) => {
          if (mounted) {
            setTerminalTitle(title);
          }
        });

        acpClient.on('project:hash', (projectHash: string) => {
          if (mounted) {
            import('../../../services/checkpointService.js').then(({ checkpointService }) => {
              checkpointService.setProjectHash(projectHash);
            });
          }
        });

        acpClient.on('tokenUsage', (data: any) => {
          if (mounted) {
            setTokenUsage({ contextSize: data.contextSize, contextMax: data.contextMax, message: data.message });
          }
        });

        acpClient.on('cacheStatus', (data: CacheStatusData) => {
          if (mounted && (!data.session_id || data.session_id === currentSessionIdRef.current)) {
            logger.debug('[CacheStatus] received', {
              component: 'useClientEvents',
              totalCost: data.accumulated_total_cost,
              timeSeconds: data.cost_time_seconds,
            });
            setCacheStatus(data);
          }
        });

        acpClient.adapter.on('context/cacheUsage', (value: unknown) => {
          if (mounted) {
            const sessionId = currentSessionIdRef.current;
            setCacheUsageByAgent?.(previous => mergeCacheUsage(previous, sessionId, value));
          }
        });

        acpClient.on('tokenSpeed', (value: unknown) => {
          if (!mounted) return;
          const data = parseTokenSpeed(value);
          if (!data) return;
          const current = currentSessionIdRef.current;
          if (current === null || current === data.session_id) {
            handlers.setTokenSpeed?.(data);
          } else if (data.restored === true) {
            // Restore publication may precede the session:id notification.
            pendingTokenSpeed.current = data;
          }
        });

        acpClient.on('animation:stop', () => {
          if (mounted) {
            setLoading(false);
            // Animation may stop for a prompt as well as a finished turn.
            setActiveStep?.(null);
          }
        });
        acpClient.on('animation:start', () => {
          if (mounted) {
            turnActive = true;
            suspendedPrompt = null;
            setActiveStep?.('reasoning');
            setLoading(true);
            beginProgramStatusTurn();
          }
        });
        acpClient.on('turn:end', () => {
          if (mounted) {
            endInteractiveTurn();
            flushStreamingNow();
            finishProgramStatusTurn();
          }
        });
        acpClient.on('turn:cancelled', () => {
          if (mounted) {
            endInteractiveTurn();
            interruptProgramStatusTurn();
          }
        });
        acpClient.on('stream:start', (data: { messageType: string }) => {
          if (!mounted) return;
          if (data.messageType === 'thinking' || data.messageType === 'answer') {
            setActiveStep?.('reasoning');
            setProgramStatusActivity(data.messageType === 'thinking' ? 'Thinking' : 'Writing response');
          } else if (data.messageType === 'tool_call' || data.messageType === 'tool_use' || data.messageType === 'tool_result') {
            setActiveStep?.('tool_execution');
            setProgramStatusActivity('Running tools');
          }
        });

        acpClient.on('stream:end', (data: ACPStreamEnd) => {
          if (mounted) handleStreamEnd(data);
        });

        // Backend aborted a bad stream (repetition loop, deepseek-v4-flash
        // family) and is retrying — discard whatever the stream produced.
        acpClient.on('stream:aborted', (data: { streamStartId?: string; reason?: string }) => {
          if (mounted) handleStreamAborted(data);
        });

        // queue:itemConsumed — the backend has actually consumed a queued prompt
        // (mid-turn injection or end-of-turn flush). This is the moment the
        // prompt should appear in the main conversation: render it as a user
        // bubble now, then remove it from the preview overlay. Rendering here
        // (instead of at submit time) is what gives the "queue → consume"
        // behaviour: while the agent is busy the prompt only lives in the
        // preview list, and only "lands" on screen once the backend picks it up.
        acpClient.adapter.on('queue:itemConsumed', (data: { id: string; content?: string }) => {
          if (mounted && data?.id) {
            // Prefer the local preview entry, but fall back to the content
            // carried by the notification. This guarantees the prompt lands on
            // screen even when usePromptDrain already cleared the preview queue
            // before this consume event arrived (the turn-boundary race).
            const item = promptQueueStore.getById(data.id);
            const content = item ? item.content : data.content;
            if (content && !consumedIds.has(data.id)) {
              consumedIds.add(data.id);
              setMessages(prev => [...prev, {
                id: `user_${Date.now()}_${Math.floor(Math.random() * 1e6)}`,
                type: 'user',
                content,
                timestamp: new Date().toISOString(),
                author: 'You',
              }]);
            }
            promptQueueStore.removeById(data.id);
          }
        });

        // input:restore — the user interrupted (Ctrl+C) before their input was
        // persisted to the session. The backend hands the text back so the
        // input box can be refilled rather than losing the message. The
        // optimistically-rendered user bubble goes with it: the message never
        // reached the session history, so it must not stay on screen.
        acpClient.adapter.on('input:restore', (data: { content?: string }) => {
          if (mounted && data?.content) {
            // The App-level Ctrl+C handler already handled this interrupt
            // synchronously on keypress (bubble removed by id + text refilled).
            // Skip the duplicate entirely: refilling would clobber in-progress
            // typing, and removing by content again could drop an OLDER
            // identical bubble instead of the already-removed one.
            if (inputRestoreStore.wasRecentlyRequested(data.content)) {
              return;
            }
            inputRestoreStore.request(data.content);
            setMessages(prev => removeLastUserMessage(prev, data.content!));
          }
        });

        acpClient.on('interactive:input', (data: { prompt: string; inputType: string; isPassword: boolean }) => {
          if (mounted) {
            const masked = data.isPassword || data.inputType === 'password';
            const prompt: InteractiveInputRequest = {
              prompt: data.prompt,
              inputType: data.inputType as 'text' | 'password' | 'confirmation',
              isPassword: masked,
            };
            suspendedPrompt = turnActive ? prompt : null;
            setInteractiveInput(prompt);
            setLoading(false);
            setActiveStep?.(null);
            // OSC 7501: the turn is parked until the human answers. A masked
            // prompt never carries its text into the terminal status line.
            reportProgramStatus({
              state: 'blocked',
              kind: masked
                ? 'auth'
                : data.inputType === 'confirmation' ? 'permission' : 'question',
              msg: masked ? 'Waiting for credentials' :
                data.inputType === 'confirmation' ? 'Approval required' : 'Answer required',
            });
          }
        });

        acpClient.on('interactive:cancel', (data: { reason: string }) => {
          if (mounted) {
            const shouldResume = suspendedPrompt !== null && suspendedPrompt === interactiveInputRef.current
              && data.reason !== 'interrupted';
            suspendedPrompt = null;
            setInteractiveInput(null);
            if (shouldResume) setLoading(true);
            // OSC 7501: the wait is over, the turn is running again.
            resumeProgramStatusInput();
            if (data.reason === 'timeout') {
              const message = createSystemMessage('Command timed out');
              setMessages(prev => [...prev, message]);
            }
          }
        });

        acpClient.on('error', (error: Error) => {
          if (mounted) {
            endInteractiveTurn();
            setDiffView(null);
            logger.error('Client error', error);
            reportProgramStatus({ state: 'error', msg: 'Connection error' });
            setConnectionStatus({ connected: false, connecting: false, ready: false, error: error.message });
            setMessages(prev => [...prev, {
              id: `error_${Date.now()}`,
              type: 'error',
              content: `Error: ${error.message}`,
              timestamp: new Date().toISOString(),
              author: 'System',
            }]);
            setLoading(false);
            setActiveStep?.(null);
          }
        });

        acpClient.on('disconnected', () => {
          if (mounted) {
            endInteractiveTurn();
            setLoading(false);
            setActiveStep?.(null);
            setDiffView(null);
            setCacheStatus(null);
            setCacheUsageByAgent?.(new Map());
            setConnectionStatus({ connected: false, connecting: false, ready: false });
            reportProgramStatus({ state: 'error', msg: 'Disconnected from siada-cli' });
            const message = createSystemMessage('Disconnected from siada-cli');
            setMessages(prev => [...prev, message]);
          }
        });

        // Fatal startup error from backend (e.g. invalid model name in config).
        // Backend sends `session/update` with reason=FAILED + _meta.type='startup_error',
        // then exits. Without handling here, the UI stays stuck on the
        // "Loading configuration…" spinner forever — the user can only force-kill.
        acpClient.adapter.on('startup:error', (params: { content: string; fatal?: boolean }) => {
          if (!mounted) return;
          endInteractiveTurn();
          const errMsg = params?.content || 'Unknown startup error';
          logger.error('Startup error from backend', new Error(errMsg));
          reportProgramStatus({ state: 'error', msg: 'Startup failed' });
          // 1) Stop the spinner / loading state
          setLoading(false);
          // 2) Mark connection as failed so App can render an error state
          setConnectionStatus({
            connected: false,
            connecting: false,
            ready: false,
            error: errMsg,
          });
          // 3) Surface a visible error message in the conversation pane
          setMessages(prev => [...prev, {
            id: `startup_error_${Date.now()}`,
            type: 'error',
            content: `Startup failed: ${errMsg}\n\nThe backend exited. Please fix the configuration (e.g. ~/.siada-cli/conf.yaml) and restart.`,
            timestamp: new Date().toISOString(),
            author: 'System',
          }]);
          // 4) Dismiss any login UI / interactive input so the error is visible
          setInteractiveInput(null);
          setLoginState(null);
        });

        // Login events must be registered before connect() — they fire during the startup window
        let embeddedLogin = false;
        acpClient.adapter.on('ui:showLoginSelector', (params: any) => {
          if (mounted) {
            // Clear the terminal BEFORE the state update so Ink renders the login
            // view onto a clean screen (not appended below the main view content).
            embeddedLogin = !!params?.cancelable;
            if (!embeddedLogin) writeToStdout('\x1b[2J\x1b[H');
            setLoginState({
              phase: 'selecting',
              requestId: typeof params?.requestId === 'string' ? params.requestId : undefined,
              providers: params?.providers,
              freeTrialModels: params?.freeTrialModels,
              cancelable: params?.cancelable ?? false,
              liidDisabled: params?.liidDisabled !== false,
            });
            // OSC 7501: sign-in is the one wait that is not an agent prompt.
            reportProgramStatus({ state: 'blocked', kind: 'auth', msg: 'Sign in to continue' });
          }
        });
        acpClient.adapter.on('ui:loginDeviceUrl', (params: any) => {
          if (mounted) {
            embeddedLogin = false;
            writeToStdout('\x1b[2J\x1b[H');
            setLoginState({ phase: 'waiting', url: params?.url || '', openBrowser: !!params?.openBrowser });
            reportProgramStatus({ state: 'blocked', kind: 'auth', msg: 'Waiting for sign-in to finish' });
          }
        });
        acpClient.adapter.on('ui:loginSuccess', () => {
          if (mounted) {
            // Clear login UI before switching back to main view
            if (!embeddedLogin) writeToStdout('\x1b[2J\x1b[H');
            embeddedLogin = false;
            setLoginState(null);
            reportProgramStatus({ state: 'idle' });
          }
        });
        acpClient.adapter.on('ui:loginDismiss', () => {
          if (mounted) {
            if (!embeddedLogin) writeToStdout('\x1b[2J\x1b[H');
            embeddedLogin = false;
            setLoginState(null);
            reportProgramStatus({ state: 'idle' });
          }
        });

        // Deferred rendering: handle session/pullHistoryDone from backend
        // Now receives history messages directly in params.messages (atomic, no separate appendHistory)
        acpClient.on('session:pullHistoryDone', (data?: HistoryPayload) => {
          if (mounted && isCurrentSession(data?.sessionId)) {
            // Clear the timeout
            if (pullHistoryTimeoutRef.current) {
              clearTimeout(pullHistoryTimeoutRef.current);
              pullHistoryTimeoutRef.current = null;
            }
            
            const pendingUserMsgId = pendingUserMessageIdRef.current;
            pendingHistoryRef.current = false;
            pendingUserMessageIdRef.current = null;
            historyBufferRef.current = [];
            
            const snapshot = Boolean(data?.snapshotId);
            if (snapshot) {
              if (data?.snapshotId === historySnapshot?.snapshotId && data?.sessionId === historySnapshot?.sessionId) return;
              historySnapshot = data;
              seenGoalCards.clear();
              setGoalState(previous => ({
                goal: previous?.goal ?? null,
                verifying: previous?.verifying ?? false,
                results: data?.goalResults,
                latestResult: latestGoalResult(data?.goalResults, previous?.goal?.id),
              }));
            }
            const normalizedMessages = normalizeHistory(data ?? {}, !snapshot);
            if (snapshot || normalizedMessages.length > 0) {

              logger.info('📥 pullHistoryDone: inserting history messages', {
                component: 'useACP',
                operation: 'pullHistoryDone',
                count: normalizedMessages.length,
                pendingUserMessageId: pendingUserMsgId,
              });

              setMessages(prev => mergePulledHistory(prev, normalizedMessages, pendingUserMsgId, snapshot));
            } else {
              logger.info('📥 pullHistoryDone: no history messages', {
                component: 'useACP',
                operation: 'pullHistoryDone',
              });
            }
          }
        });

        // Todo state tracking: record message index ranges per todo step
        const handleTodoState = (params: { todos: TodoItem[] }) => {
          if (!mounted) return;
          const newItems: TodoItem[] = params?.todos ?? [];
          const ranges = todoRangesLocal.current;

          const prevInProgressKeys = new Set(
            todoItemsLocal.current.filter(t => t.status === 'in_progress').map(t => t.content)
          );
          const newInProgressKeys = new Set(
            newItems.filter(t => t.status === 'in_progress').map(t => t.content)
          );

          // todos that left in_progress: close their range
          for (const key of prevInProgressKeys) {
            if (!newInProgressKeys.has(key)) {
              const range = ranges.get(key);
              if (range && range.endIdx === null) {
                ranges.set(key, { ...range, endIdx: messagesRef.current.length });
              }
            }
          }

          // todos newly entering in_progress: open their range
          for (const key of newInProgressKeys) {
            if (!prevInProgressKeys.has(key)) {
              ranges.set(key, { startIdx: messagesRef.current.length, endIdx: null });
            }
          }

          // all todos cleared (all_done rule): close any open ranges
          if (newItems.length === 0) {
            for (const [key, range] of ranges.entries()) {
              if (range.endIdx === null) {
                ranges.set(key, { ...range, endIdx: messagesRef.current.length });
              }
            }
          }

          todoItemsLocal.current = newItems;
          setProgramStatusProgress(newItems.filter(item => item.status === 'completed').length, newItems.length);
          setTodoItems([...newItems]);
          // Preserve earlier task ranges when applying confirmed transitions.
          setTodoMessageRanges(prev => {
            const merged = new Map(prev);
            for (const [key, range] of ranges.entries()) {
              merged.set(key, range);
            }
            return merged;
          });
          logger.debug('[TodoState] updated', { count: newItems.length });
        };

        acpClient.adapter.on('context:todoState', handleTodoState);

        // Goal state tracking: mirror the backend's context/goalState push
        // directly into React state. Unlike todoState, there's no ranges/
        // transitions bookkeeping to do here — the backend already computed
        // the full { goal, verifying, notice? } shape.
        const handleGoalState = (params: GoalState) => {
          if (!mounted || !isCurrentSession(params.sessionId ?? params.result?.sessionId)) return;
          const result = params.result;
          if (params.verifying) activeVerification = params.verificationId;
          setGoalState(previous => {
            const base = historySnapshot ? previous?.results : params.results ?? previous?.results;
            const results = result?.id && !base?.some(item => item.id === result.id)
              ? [...(base ?? []), result] : base;
            const latest = latestGoalResult(results, params.goal?.id);
            return {
              ...params,
              results,
              latestResult: historySnapshot || result?.sessionId ? latest :
                params.latestResult ?? result ??
                (params.goal?.createdAt && params.goal.createdAt === previous?.goal?.createdAt
                  ? previous.latestResult ?? previous.result : undefined),
            };
          });
          if (result) {
            const card = goalCard(result, params.goal?.createdAt);
            if (!seenGoalCards.has(card.id) && !historySnapshot?.goalResults?.some(item => item.id === result.id)) {
              if (!result.sessionId || (result.afterEventId && activeVerification === result.id)) {
                flushStreamingNow();
                setMessages(prev => prev.some(message => message.id === card.id) ? prev : [...prev, card]);
                seenGoalCards.add(card.id);
              } else if (result.afterEventId) {
                acpClient.sendNotification('session/pullHistory', { forceSnapshot: true });
              }
            }
          }
          if (!params.verifying) activeVerification = undefined;
          logger.debug('[GoalState] updated', { status: params?.goal?.status, verifying: params?.verifying });
        };

        acpClient.adapter.on('context:goalState', handleGoalState);

        // Sub-agent item list snapshot: full replace (backend sends the whole list).
        const handleSubAgentState = (params: { items?: SubAgentItem[] }) => {
          if (!mounted) return;
          setSubAgentItems(params?.items ?? []);
          setProgramStatusSubAgents(params?.items ?? []);
          logger.debug('[SubAgentState] updated', { count: params?.items?.length ?? 0 });
        };

        // Sub-agent content: append legacy entries or replace streaming snapshots.
        // Entries arriving before their state snapshot (or with unknown id) are
        // still accumulated — ordering loss never drops content.
        const handleSubAgentMessage = (params: { id?: string; entry?: SubAgentMessageEntry }) => {
          if (!mounted || !params?.id || !params.entry) return;
          const { id, entry } = params;
          setSubAgentMessages(prev => {
            const next = new Map(prev);
            next.set(id, mergeSubAgentEntry(next.get(id) ?? [], entry));
            return next;
          });
        };

        acpClient.adapter.on('context:subAgentState', handleSubAgentState);
        acpClient.adapter.on('context:subAgentMessage', handleSubAgentMessage);

        // Deferred rendering: handle ui/appendHistory from backend (legacy/fallback path)
        acpClient.adapter.on('ui:appendHistory', (data: { messages: any[] }) => {
          if (mounted && data?.messages?.length) {
            // Normalize backend format {role, content} → frontend format
            const normalizedMessages: Message[] = data.messages.map((m: any, i: number) => ({
              id: `history_${Date.now()}_${i}`,
              type: (m.type || (m.role === 'user' ? 'user' : 'agent')) as Message['type'],
              content: m.content || '',
              timestamp: m.timestamp || new Date().toISOString(),
              author: m.author || (m.role === 'user' ? 'You' : 'Siada'),
              metadata: m.subtype ? {
                subtype: m.subtype,
                ...(m.subtype === 'tool_use' && isRenderableToolDiff(m.content || '') ? { streamEnd: true } : {}),
              } : undefined,
            }));

            // Always render immediately (pullHistoryDone now handles buffered flow)
            setMessages(prev => [...prev, ...normalizedMessages]);
          }
        });

        // Handle runtime memory enable/disable notifications from backend (/memory enable|disable)
        acpClient.adapter.on('ui:memoryStatusChanged', (params: { enabled: boolean }) => {
          if (mounted) {
            logger.info('Memory status changed', { component: 'useClientEvents', enabled: params?.enabled });
            setBannerInfo(prev => prev ? { ...prev, memoryEnabled: params.enabled } : prev);
          }
        });

        // Update the model label and context limit without replacing the session.
        acpClient.adapter.on('ui:modelChanged', (params: { model?: string; contextMax?: number }) => {
          if (mounted && params?.model) {
            logger.info('Model changed', { component: 'useClientEvents', model: params.model });
            setBannerInfo(prev => prev ? { ...prev, model: params.model } : prev);
            setTokenUsage(prev => updateContextWindow(prev, params.contextMax));
          }
        });

        // Handle runtime reasoning-effort changes from backend (/effort <level>)
        acpClient.adapter.on('ui:reasoningEffortChanged', (params: { effort?: string }) => {
          if (mounted) {
            logger.info('Reasoning effort changed', { component: 'useClientEvents', effort: params?.effort });
            setBannerInfo(prev => prev ? { ...prev, reasoningEffort: params?.effort } : prev);
          }
        });

        // Handle runtime thinking on/off changes from backend (/thinking on|off)
        acpClient.adapter.on('ui:thinkingChanged', (params: { thinking?: boolean | null }) => {
          if (mounted) {
            logger.info('Thinking state changed', { component: 'useClientEvents', thinking: params?.thinking });
            // null (backend "not configured") normalizes to undefined = model default.
            setBannerInfo(prev => prev ? { ...prev, thinkingEnabled: params?.thinking ?? undefined } : prev);
          }
        });

        // Handle theme changes from backend (/theme dark|light and the
        // startup theme carried by banner_info)
        acpClient.adapter.on('ui:themeChanged', (params: { theme?: string }) => {
          if (mounted && isThemeName(params?.theme)) {
            logger.info('Theme changed', { component: 'useClientEvents', theme: params.theme });
            setActiveTheme(params.theme);
          }
        });

        await acpClient.connect();
        logger.info(`[PERF][acp] connect() resolved | +${Date.now() - _acpStart}ms`);

        if (mounted) {
          setClient(acpClient);
          clientRef.current = acpClient;
        }
      } catch (error) {
        if (mounted) {
          logger.error('Failed to initialize client', error);
          reportProgramStatus({ state: 'error', msg: 'Failed to connect' });
          setConnectionStatus({
            connected: false,
            connecting: false,
            ready: false,
            error: error instanceof Error ? error.message : 'Unknown error',
          });
          setMessages(prev => [...prev, {
            id: `error_${Date.now()}`,
            type: 'error',
            content: `Failed to connect: ${error instanceof Error ? error.message : 'Unknown error'}`,
            timestamp: new Date().toISOString(),
            author: 'System',
          }]);
        }
      }
    };

    initClient();

    return () => {
      mounted = false;
      resetStreaming();
      if (clientRef.current) {
        clientRef.current.disconnect().catch(err => logger.error('Error during cleanup', err));
      }
    };
  }, [config]);
}
