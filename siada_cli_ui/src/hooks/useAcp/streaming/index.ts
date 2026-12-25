import { useRef, useCallback, Dispatch, SetStateAction, MutableRefObject } from 'react';
import { Writable } from 'stream';
import { Message, type ACPStreamEnd } from '../../../types/index.js';
import { BannerInfo, TodoItem, TodoMessageRange } from '../types.js';
import { logger } from '../../../utils/logger.js';
import {
  findLastSafeSplitPoint,
  countLines,
  findEnclosingCodeBlockStart,
} from '../../../utils/markdownUtilities.js';
import {
  StreamRepetitionDetector,
  isRepetitionGuardModel,
} from '../../../utils/streamRepetition.js';
import { ThinkingStep } from '../../../constants/phrases.js';
import { getCompactionNoticeStep } from '../../../utils/compactionNotices.js';
import { isFileEditAwaitingResult, isRenderableToolDiff, parseFileEditPresentation } from '../../../utils/diff.js';

// Throttle interval for streaming message flushes.
// 50-120ms is the sweet spot: lower causes too-frequent redraws, higher hurts the "typing" feel.
const STREAM_FLUSH_MS = 80;

interface StreamingDeps {
  setMessages: Dispatch<SetStateAction<Message[]>>;
  setBannerInfo: Dispatch<SetStateAction<BannerInfo | null>>;
  stdout: (Writable & { rows?: number }) | null;
  workingDir: string;
  model: string | undefined;
  pullHistoryTimeoutRef: MutableRefObject<NodeJS.Timeout | null>;
  messagesRef: MutableRefObject<Message[]>;
  setTodoItems: Dispatch<SetStateAction<TodoItem[]>>;
  setTodoMessageRanges: Dispatch<SetStateAction<Map<string, TodoMessageRange>>>;
  setActiveStep?: Dispatch<SetStateAction<ThinkingStep | null>>;
  /** The conversation viewport handles wrapping and virtualization instead of Static. */
  boundedViewport?: boolean;
}


/**
 * Classify an agent message into the current agent activity step, used to
 * label the thinking indicator / thinking content:
 *   - thinking / answer streams → model reasoning
 *   - tool_use streams         → tool execution
 *   - the backend's one-shot compaction start notice → context compaction
 *   - terminal compaction notices → model reasoning
 *   - anything else (process/system notices)  → system processing
 *
 * Info notices share the tool_use renderer, but actual tool chunks and results
 * must never select compaction just because their content mentions it. Older
 * backends may omit eventType, so exact one-shot notices remain compatible.
 */
function classifyAgentStep(message: Message): ThinkingStep {
  const subtype = message.metadata?.subtype;
  if (subtype === 'thinking' || subtype === 'answer') return 'reasoning';
  const compactionStep = getCompactionNoticeStep(message);
  if (compactionStep) return compactionStep;
  if (subtype === 'tool_use') return 'tool_execution';
  return 'system_processing';
}

export function useStreamingMessages({ setMessages, setBannerInfo, stdout, workingDir, model, pullHistoryTimeoutRef, messagesRef, setActiveStep, boundedViewport = false }: StreamingDeps) {
  const toolMessageIdCounterRef = useRef(0);
  const currentStreamingMessageRef = useRef<{
    id: string;
    type: 'answer' | 'thinking' | 'tool_use' | null;
    messageId?: string;
  } | null>(null);
  const accumulatedContentRef = useRef<string>('');
  const splitCounterRef = useRef<number>(0);

  // ------------------------------
  // Stream throttling: coalesce frequent answer/thinking/tool_use chunks
  // ------------------------------
  const streamFlushTimerRef = useRef<NodeJS.Timeout | null>(null);
  const streamPendingAppendRef = useRef<string>('');
  const streamTargetSubtypeRef = useRef<'answer' | 'thinking' | 'tool_use' | null>(null);

  // ------------------------------
  // Repetition guard (deepseek-v4-flash family only):
  // while a stream looks repetitive we HOLD rendering (stop flushing) and wait
  // for the backend's verdict — a `stream_aborted` lifecycle event means the
  // backend caught the same loop and is retrying, so the held/rendered content
  // is dropped. A normal streamEnd means false positive → flush as usual.
  // ------------------------------
  const repetitionDetectorRef = useRef<StreamRepetitionDetector | null>(null);
  const streamHeldRef = useRef<boolean>(false);

  const flushStreamingNow = useCallback(() => {
    if (streamFlushTimerRef.current) {
      clearTimeout(streamFlushTimerRef.current);
      streamFlushTimerRef.current = null;
    }

    const subtype = streamTargetSubtypeRef.current;
    const targetId = currentStreamingMessageRef.current?.id;

    if (subtype === 'answer') {
      // Repetition guard hold: don't flush suspicious content to the screen.
      if (streamHeldRef.current) {
        streamPendingAppendRef.current = '';
        return;
      }
      const fullContent = accumulatedContentRef.current;
      streamPendingAppendRef.current = '';
      if (!fullContent) return;

      // Guard: if the pending portion of the answer is too tall for the dynamic
      // (non-Static) area, skip the overwrite. The target message is likely
      // already in Static — overwriting its content would change content.length,
      // which (before the signature fix) triggered a flicker loop of
      // clear-screen + remount every 80ms.
      //
      // The content will still be flushed when:
      //   - A split happens in handleAgentMessage (freezes old part, creates new pending block)
      //   - The stream ends (streamEnd handler sets final content + metadata)
      //   - A new stream starts (flushStreamingNow is called explicitly)
      const splitPoint = findLastSafeSplitPoint(fullContent);
      const afterText = fullContent.substring(splitPoint);
      const afterLines = countLines(afterText);
      const terminalHeight = stdout?.rows || 50;
      const maxDynamicLines = Math.max(terminalHeight / 2, 5);

      if (!boundedViewport && afterLines > maxDynamicLines) {
        logger.debug('flushStreamingNow skipped — answer content too tall for pending area', {
          component: 'Streaming',
          operation: 'flush_skip',
          afterLines,
          maxDynamicLines,
          contentLength: fullContent.length,
        });
        return;
      }

      setMessages(prev => {
        for (let i = prev.length - 1; i >= 0; i--) {
          const m = prev[i];
          if (m.type === 'agent' && m.metadata?.subtype === 'answer' && (!targetId || m.id === targetId)) {
            const updated = [...prev];
            updated[i] = { ...m, content: fullContent };
            return updated;
          }
        }
        return prev;
      });
      return;
    }

    // For thinking / tool_use: keep the original append logic
    const append = streamPendingAppendRef.current;
    if (!append || subtype === null) {
      streamPendingAppendRef.current = '';
      return;
    }

    streamPendingAppendRef.current = '';

    setMessages(prev => {
      // Scan from the tail to find the latest message with the same subtype, avoiding index races
      for (let i = prev.length - 1; i >= 0; i--) {
        const m = prev[i];
        if (m.type === 'agent' && m.metadata?.subtype === subtype && (!targetId || m.id === targetId)) {
          const updated = [...prev];
          updated[i] = { ...m, content: (m.content || '') + append };
          return updated;
        }
      }
      return prev;
    });
  }, [boundedViewport, setMessages, stdout]);

  const scheduleStreamingFlush = useCallback(() => {
    if (streamFlushTimerRef.current) return;
    streamFlushTimerRef.current = setTimeout(() => {
      streamFlushTimerRef.current = null;
      flushStreamingNow();
    }, STREAM_FLUSH_MS);
  }, [flushStreamingNow]);

  const resetStreaming = useCallback(() => {
    if (streamFlushTimerRef.current) {
      clearTimeout(streamFlushTimerRef.current);
      streamFlushTimerRef.current = null;
    }
    // Clear pullHistory timeout
    if (pullHistoryTimeoutRef.current) {
      clearTimeout(pullHistoryTimeoutRef.current);
      pullHistoryTimeoutRef.current = null;
    }
    streamPendingAppendRef.current = '';
    streamTargetSubtypeRef.current = null;
    currentStreamingMessageRef.current = null;
    accumulatedContentRef.current = '';
    splitCounterRef.current = 0;
    repetitionDetectorRef.current = null;
    streamHeldRef.current = false;
    setActiveStep?.(null);
  }, [setActiveStep]);

  const handleStreamEnd = useCallback((data: ACPStreamEnd) => {
    if (data.messageType !== 'thinking' && data.messageType !== 'answer' && data.messageType !== 'tool_use') return;
    const current = currentStreamingMessageRef.current;
    const endsCurrent = current?.type === data.messageType && current.messageId === data.messageId;
    if (endsCurrent) flushStreamingNow();
    setMessages(previous => {
      let index = previous.length - 1;
      while (index >= 0) {
        const message = previous[index];
        if (message.type === 'agent' && message.metadata?.subtype === data.messageType &&
            message.metadata?.messageId === data.messageId) break;
        index--;
      }
      if (index < 0) return previous;
      const message = previous[index];
      // The bounded viewport holds one message per wire stream. Static may have
      // split that stream, so its final fragment must retain its own text.
      const content = boundedViewport ? data.totalContent : message.content;
      if (message.content === content && message.metadata?.streamEnd && !message.metadata?.isStreaming) return previous;
      const next = [...previous];
      next[index] = { ...message, content, metadata: { ...message.metadata, streamEnd: true, isStreaming: false } };
      return next;
    });
    if (endsCurrent) {
      streamTargetSubtypeRef.current = null;
      streamPendingAppendRef.current = '';
      currentStreamingMessageRef.current = null;
      accumulatedContentRef.current = '';
      repetitionDetectorRef.current = null;
      streamHeldRef.current = false;
    }
  }, [boundedViewport, flushStreamingNow, setMessages]);

  const handleAgentMessage = useCallback((message: Message) => {
    if (message.metadata?.reason === 'quota_update') {
      try {
        const info = JSON.parse(message.content);
        setBannerInfo(prev => prev ? { ...prev, quotaUsage: info.quota_usage ?? null } : prev);
      } catch (e) {
        logger.error('Failed to parse quota_update', e);
      }
      return;
    }

    if (message.metadata?.reason === 'banner_info' && message.metadata?.type === 'banner') {
      try {
        const info = JSON.parse(message.content);
        setBannerInfo({
          version: info.version,
          workingDir: info.working_dir || workingDir,
          agent: info.agent || 'coder',
          provider: info.provider || 'default',
          model: info.model || model,
          thinkingTokens: info.thinking_tokens,
          reasoningEffort: info.reasoning_effort,
          thinkingEnabled: info.thinking_enabled ?? undefined,
          parallelToolCalls: info.parallel_tool_calls,
          quotaUsage: info.quota_usage ?? null,
          memoryEnabled: info.memory_enabled ?? true,
          startupPending: info.startup_pending === true,
        });
        logger.info('Banner info updated', { info });
      } catch (e) {
        logger.error('Failed to parse banner info', e);
      }
      return;
    }

    const subtype = message.metadata?.subtype;
    const isStreamingChunk = subtype === 'answer' || subtype === 'thinking' || subtype === 'tool_use';
    const streamEnd = message.metadata?.streamEnd || false;

    // Track the current agent activity step (reasoning / tool execution /
    // system processing / compaction) for the thinking indicator's label.
    if (setActiveStep) setActiveStep(classifyAgentStep(message));

    if (isStreamingChunk) {
      const activeStream = currentStreamingMessageRef.current;
      const messageId = message.metadata?.messageId;
      const sameStream = activeStream?.type === subtype &&
        (!messageId || !activeStream.messageId || activeStream.messageId === messageId);
      const shouldStartNewStream = !currentStreamingMessageRef.current ||
                                   currentStreamingMessageRef.current.type !== subtype ||
                                   !sameStream ||
                                   streamEnd;

      if (!shouldStartNewStream) {
        streamPendingAppendRef.current += message.content;
        streamTargetSubtypeRef.current = subtype as 'answer' | 'thinking' | 'tool_use';

        if (subtype === 'answer') {
          accumulatedContentRef.current += message.content;

          // Repetition guard (whitelisted models: deepseek-v4-flash family,
          // lpai-glm-5.3): once the tail of this stream is a repeating loop,
          // stop flushing to the screen and wait for the backend verdict
          // (stream_aborted vs normal streamEnd).
          if (isRepetitionGuardModel(model)) {
            if (streamHeldRef.current) {
              // Already holding — keep buffering, render nothing more.
              return;
            }
            if (!repetitionDetectorRef.current) {
              repetitionDetectorRef.current = new StreamRepetitionDetector();
            }
            const hit = repetitionDetectorRef.current.feed(message.content);
            if (hit) {
              streamHeldRef.current = true;
              logger.warn('Repetition suspected in answer stream — holding render until backend verdict', {
                component: 'Streaming',
                operation: 'repetition_hold',
                kind: repetitionDetectorRef.current.kind,
                unitLength: hit.unit.length,
                repeats: hit.repeats,
                unitPreview: hit.unit.slice(0, 80),
              });
              return;
            }
          }

          if (boundedViewport) {
            scheduleStreamingFlush();
            return;
          }

          // If inside an unfinished code block, only render the stable content before it
          const enclosingCodeBlockStart = findEnclosingCodeBlockStart(
            accumulatedContentRef.current,
            accumulatedContentRef.current.length,
          );

          if (enclosingCodeBlockStart !== -1) {
            const beforeCodeBlock = accumulatedContentRef.current.substring(0, enclosingCodeBlockStart);
            streamPendingAppendRef.current = '';
            if (streamFlushTimerRef.current) {
              clearTimeout(streamFlushTimerRef.current);
              streamFlushTimerRef.current = null;
            }
            setMessages(prev => {
              for (let i = prev.length - 1; i >= 0; i--) {
                const m = prev[i];
                if (m.type === 'agent' && m.metadata?.subtype === 'answer') {
                  const updated = [...prev];
                  updated[i] = { ...m, content: beforeCodeBlock };
                  return updated;
                }
              }
              return prev;
            });
            return;
          }

          const splitPoint = findLastSafeSplitPoint(accumulatedContentRef.current);
          const afterText = accumulatedContentRef.current.substring(splitPoint);
          const afterLines = countLines(afterText);
          const terminalHeight = stdout?.rows || 50;
          const maxDynamicLines = Math.max(terminalHeight / 2, 5);

          if (afterLines > maxDynamicLines) {
            return;
          }

          if (splitPoint < accumulatedContentRef.current.length) {
            const beforeText = accumulatedContentRef.current.substring(0, splitPoint);
            flushStreamingNow();
            splitCounterRef.current += 1;
            const splitIndex = splitCounterRef.current;

            let originalMetadata: any = {};
            setMessages(prev => {
              for (let i = prev.length - 1; i >= 0; i--) {
                const m = prev[i];
                if (m.type === 'agent' && m.metadata?.subtype === 'answer') {
                  originalMetadata = m.metadata;
                  const updated = [...prev];
                  updated[i] = { ...m, content: beforeText };
                  return updated;
                }
              }
              return prev;
            });

            const newMessage: Message = {
              id: `${message.id}_split_${splitIndex}`,
              type: 'agent',
              content: afterText,
              timestamp: new Date().toISOString(),
              author: 'Siada',
              metadata: {
                ...originalMetadata,
                subtype: 'answer',
                streamEnd: false,
                splitIndex,
              },
            };

            setMessages(prev => [...prev, newMessage]);
            accumulatedContentRef.current = afterText;
            streamPendingAppendRef.current = '';
            currentStreamingMessageRef.current = { id: newMessage.id, type: 'answer', messageId };
          } else {
            scheduleStreamingFlush();
          }
        } else {
          scheduleStreamingFlush();
        }

      } else {
        if (streamEnd && sameStream && subtype === 'answer') {
          // Lifecycle messages carry deltas; the legacy final packet repeats
          // the full response and must replace the accumulated text.
          if (messageId) accumulatedContentRef.current += message.content;
          else if (message.content) accumulatedContentRef.current = message.content;
        }
        flushStreamingNow();
        const finalAnswer = sameStream ? accumulatedContentRef.current : '';
        streamTargetSubtypeRef.current = null;
        streamPendingAppendRef.current = '';

        if (streamEnd) {
          setMessages(prev => {
            for (let i = prev.length - 1; i >= 0; i--) {
              const m = prev[i];
              if (m.type === 'agent' && m.metadata?.subtype === subtype &&
                  (sameStream ? m.id === activeStream!.id :
                    messageId ? m.metadata?.messageId === messageId : true)) {
                const updated = [...prev];
                updated[i] = {
                  ...m,
                  content: subtype === 'answer'
                    ? (finalAnswer || m.content || message.content)
                    : ((m.content || '') + (message.content || '')),
                  metadata: { ...m.metadata, ...message.metadata, streamEnd: true, isStreaming: false },
                };
                return updated;
              }
            }
            return [...prev, message];
          });
          currentStreamingMessageRef.current = null;
          accumulatedContentRef.current = '';
          // Stream ended normally — any repetition hold was a false positive;
          // the final flush above already wrote the full accumulated content.
          repetitionDetectorRef.current = null;
          streamHeldRef.current = false;
        } else {
          currentStreamingMessageRef.current = {
            id: message.id,
            type: subtype as 'answer' | 'thinking' | 'tool_use',
            messageId,
          };
          streamTargetSubtypeRef.current = subtype as 'answer' | 'thinking' | 'tool_use';
          setMessages(prev => [...prev, message]);
          if (subtype === 'answer') {
            accumulatedContentRef.current = message.content;
            splitCounterRef.current = 0;
            // New answer stream — re-arm the repetition detector.
            repetitionDetectorRef.current = null;
            streamHeldRef.current = false;
          }
        }
      }
    } else {
      flushStreamingNow();
      streamTargetSubtypeRef.current = null;
      streamPendingAppendRef.current = '';
      currentStreamingMessageRef.current = null;
      accumulatedContentRef.current = '';
      setMessages(prev => [...prev, message]);
    }
  }, [boundedViewport, setMessages, setBannerInfo, stdout, workingDir, model, flushStreamingNow, scheduleStreamingFlush, setActiveStep]);

  /**
   * Backend confirmed the current stream was bad (repetition loop) and is
   * retrying the request. Discard everything this stream produced: drop the
   * pending/held buffers and remove any already-rendered messages carrying
   * this streamStartId. The retried request arrives as a brand-new stream.
   */
  const handleStreamAborted = useCallback((data: { streamStartId?: string; reason?: string }) => {
    const { streamStartId, reason } = data;
    logger.warn('Stream aborted by backend — discarding rendered content', {
      component: 'Streaming',
      operation: 'stream_aborted',
      streamStartId,
      reason,
      wasHeld: streamHeldRef.current,
    });

    if (streamFlushTimerRef.current) {
      clearTimeout(streamFlushTimerRef.current);
      streamFlushTimerRef.current = null;
    }
    streamPendingAppendRef.current = '';
    streamTargetSubtypeRef.current = null;
    currentStreamingMessageRef.current = null;
    accumulatedContentRef.current = '';
    repetitionDetectorRef.current = null;
    streamHeldRef.current = false;

    if (streamStartId) {
      setMessages(prev => {
        const kept = prev.filter(m => m.metadata?.streamStartId !== streamStartId);
        if (kept.length !== prev.length) {
          logger.warn('Dropped aborted stream messages', {
            component: 'Streaming',
            operation: 'stream_aborted_drop',
            streamStartId,
            droppedCount: prev.length - kept.length,
          });
        }
        return kept;
      });
    }
  }, [setMessages]);

  const handleToolUse = useCallback((toolData: any) => {
    const chunkIndex = toolData.metadata?.chunkIndex ?? 0;
    const isFinal = toolData.metadata?.streamEnd;
    const content = toolData.content || '';

    const compactionStep = getCompactionNoticeStep(toolData);
    if (compactionStep) {
      flushStreamingNow();
      streamTargetSubtypeRef.current = null;
      streamPendingAppendRef.current = '';
      currentStreamingMessageRef.current = null;
      accumulatedContentRef.current = '';
      setActiveStep?.(compactionStep);
      setMessages(prev => [...prev, {
        id: `tool_${Date.now()}_${toolMessageIdCounterRef.current++}`,
        type: 'agent', content, timestamp: new Date().toISOString(), author: 'Siada',
        metadata: { ...toolData.metadata, subtype: 'tool_use', isStreaming: false, streamEnd: true },
      }]);
      return;
    }

    const fileEdit = parseFileEditPresentation(content);
    if (fileEdit) {
      flushStreamingNow();
      streamTargetSubtypeRef.current = null;
      streamPendingAppendRef.current = '';
      currentStreamingMessageRef.current = null;
      accumulatedContentRef.current = '';
      setActiveStep?.('tool_execution');
      const awaitingResult = isFileEditAwaitingResult(fileEdit);
      const id = `tool_${Date.now()}_${toolMessageIdCounterRef.current++}`;
      setMessages(prev => {
        const index = prev.findIndex(message => message.metadata?.subtype === 'tool_use' &&
          message.metadata?.toolCallId === fileEdit.callId);
        const metadata = { subtype: 'tool_use' as const, toolCallId: fileEdit.callId,
          argumentsComplete: fileEdit.argumentsComplete, executionStatus: fileEdit.executionStatus,
          streamEnd: !awaitingResult, isStreaming: awaitingResult };
        if (index < 0) return [...prev, { id, type: 'agent' as const, content,
          timestamp: new Date().toISOString(), author: 'Siada', metadata }];
        // Late pending updates must not overwrite an already terminal result.
        if (prev[index]!.metadata?.streamEnd && awaitingResult) return prev;
        if (prev[index]!.content === content) return prev;
        const next = [...prev];
        next[index] = { ...prev[index]!, content, metadata };
        return next;
      });
      return;
    }

    setActiveStep?.(classifyAgentStep({
      ...toolData,
      metadata: { ...toolData.metadata, subtype: 'tool_use' },
    }));

    if (chunkIndex === 0) {
      flushStreamingNow();
      streamTargetSubtypeRef.current = null;
      streamPendingAppendRef.current = '';
      currentStreamingMessageRef.current = null;
      accumulatedContentRef.current = '';
      const toolMessageId = `tool_${Date.now()}_${toolMessageIdCounterRef.current++}`;
      const newMessage: Message = {
        id: toolMessageId,
        type: 'agent',
        content,
        timestamp: new Date().toISOString(),
        author: 'Siada',
        // Only complete one-shot diff boxes bypass the dynamic area. Leave
        // all other tool messages and the chunked tool path unchanged.
        metadata: {
          subtype: 'tool_use',
          chunkIndex,
          ...(isFinal && isRenderableToolDiff(content) ? { streamEnd: true } : {}),
        },
      };
      currentStreamingMessageRef.current = { id: newMessage.id, type: 'tool_use' };
      setMessages(prev => [...prev, newMessage]);
    } else if (currentStreamingMessageRef.current?.type === 'tool_use') {
      setMessages(prev => {
        for (let i = prev.length - 1; i >= 0; i--) {
          const m = prev[i];
          if (m.type === 'agent' && m.metadata?.subtype === 'tool_use') {
            const updated = [...prev];
            const nextContent = (m.content || '') + content;
            const completedDiff = isFinal && isRenderableToolDiff(nextContent);
            updated[i] = {
              ...m,
              content: nextContent,
              metadata: {
                ...m.metadata,
                chunkIndex,
                ...(completedDiff ? { streamEnd: true, isStreaming: false } : {}),
              },
            };
            return updated;
          }
        }
        return prev;
      });
    }

    if (isFinal) {
      flushStreamingNow();
      streamTargetSubtypeRef.current = null;
      streamPendingAppendRef.current = '';
      currentStreamingMessageRef.current = null;
      accumulatedContentRef.current = '';
      // Tool input can fail validation; context/todoState owns the saved list.
    }
  }, [setMessages, flushStreamingNow, setActiveStep]);

  return { flushStreamingNow, resetStreaming, handleAgentMessage, handleToolUse, handleStreamAborted, handleStreamEnd };
}
