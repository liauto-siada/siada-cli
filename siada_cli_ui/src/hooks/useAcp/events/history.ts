import type { AgentMessageSubtype, Message } from '../../../types/index.js';
import { isRenderableToolDiff } from '../../../utils/diff.js';
import type { GoalResult } from '../types.js';

interface HistoryMessage {
  role?: string;
  type?: Message['type'];
  content?: string;
  subtype?: AgentMessageSubtype;
  timestamp?: string | null;
  author?: string;
  eventId?: string;
  goalResult?: GoalResult;
  hookEvent?: string;
  hookStatus?: NonNullable<Message['metadata']>['hookStatus'];
  command?: string;
  commandId?: string;
  commandEchoRequestId?: string;
  submissionId?: string;
}

export interface HistoryPayload {
  sessionId?: string;
  snapshotId?: string;
  messages?: HistoryMessage[];
  goalResults?: GoalResult[];
}

export function latestGoalResult(results: GoalResult[] | undefined, goalId: string | undefined): GoalResult | undefined {
  if (!goalId || !results) return undefined;
  for (let index = results.length - 1; index >= 0; index--) {
    if (results[index].goalId === goalId) return results[index];
  }
  return undefined;
}

export function goalCard(result: GoalResult, createdAt?: string): Message {
  const id = result.id ?? JSON.stringify({ createdAt, result });
  return {
    id: `goal_result_${result.sessionId ? `${result.sessionId}_` : ''}${id}`,
    type: 'system',
    content: '',
    timestamp: result.timestamp ?? new Date().toISOString(),
    author: 'System',
    metadata: { subtype: 'goal_result', goalResult: result },
  };
}

export function normalizeHistory(payload: HistoryPayload, incremental = false): Message[] {
  const now = new Date().toISOString();
  const messages = Array.isArray(payload.messages) ? payload.messages : [];
  return messages.flatMap((message, index) => {
    if (message.subtype === 'goal_result' && message.goalResult) {
      return [goalCard(message.goalResult)];
    }
    const id = message.eventId
      ? `history_${payload.sessionId}_${message.eventId}`
      : `history_${now}_${index}_${Math.random()}`;
    if (message.subtype === 'shell') {
      return [];
    }
    if (!incremental && ((!message.role && !message.type) || !message.content)) return [];
    const content = message.content ?? '';
    const user = message.type === 'user' || (!message.type && message.role === 'user');
    const resolvedType: Message['type'] = message.type ?? (user ? 'user' : 'agent');
    // Plain assistant text in history has no subtype; mark it as an answer so
    // replayed snapshots render like live streamed answers.
    const assistantText = !user && (message.type === 'agent' ||
      (!message.type && (!message.role || message.role === 'assistant')));
    const subtype = message.subtype ?? (assistantText ? 'answer' : undefined);
    const defaultAuthor = resolvedType === 'system'
      ? 'System'
      : user
        ? (incremental ? 'You' : 'User')
        : (incremental ? 'Siada' : 'Assistant');
    const metadata: Message['metadata'] = subtype || message.commandEchoRequestId || message.submissionId ? {
      ...(subtype ? { subtype } : {}),
      ...(message.commandEchoRequestId ? { commandEchoRequestId: message.commandEchoRequestId } : {}),
      ...(user && message.submissionId ? { submissionId: message.submissionId } : {}),
      ...(subtype === 'tool_use' && isRenderableToolDiff(content) ? { streamEnd: true } : {}),
      ...(subtype === 'hook' ? {
        eventType: 'hook',
        ...(message.hookEvent ? { hookEvent: message.hookEvent } : {}),
        ...(message.hookStatus === 'blocked' || message.hookStatus === 'notification' || message.hookStatus === 'stopped'
          ? { hookStatus: message.hookStatus } : {}),
      } : {}),
      ...(subtype === 'error' ? { eventType: 'error' } : {}),
      ...(subtype === 'slash_command_result' ? {
        isStreaming: false,
        streamEnd: true,
        ...(message.command ? { command: message.command } : {}),
        ...(message.commandId ? { commandId: message.commandId } : {}),
      } : {}),
    } : undefined;
    return [{
      id,
      type: resolvedType,
      content,
      timestamp: message.timestamp ?? now,
      author: message.author ?? defaultAuthor,
      metadata,
    }];
  });
}

export function mergePulledHistory(
  previous: Message[], history: Message[], pendingUserMsgId: string | null, snapshot: boolean,
): Message[] {
  const index = pendingUserMsgId ? previous.findIndex(message => message.id === pendingUserMsgId) : -1;
  const before = snapshot ? [] : index < 0 ? previous : previous.slice(0, index);
  const after = index < 0 ? [] : previous.slice(index);
  const priorRows = [...before, ...after];
  const committed = new Map<string, Set<string>>();
  for (const message of [...priorRows, ...history]) {
    const submissionId = message.metadata?.submissionId;
    if (message.type !== 'user' || !submissionId) continue;
    const eventIds = committed.get(submissionId) ?? new Set<string>();
    eventIds.add(message.id);
    committed.set(submissionId, eventIds);
  }
  const redundantLocalRow = (message: Message) => message.type === 'user' && (
    committed.get(message.metadata?.localSubmissionId)?.size === 1
    || committed.get(message.metadata?.commandEchoRequestId)?.size === 1
  );
  const retainedEchoIds = new Set(priorRows.filter(message => !redundantLocalRow(message)).flatMap(message =>
    message.metadata?.commandEchoRequestId ? [message.metadata.commandEchoRequestId] : [],
  ));
  const retainedIds = new Set(priorRows.map(message => message.id));
  const newHistory = history.filter(message => !redundantLocalRow(message)
    && !retainedEchoIds.has(message.metadata?.commandEchoRequestId)
    && !(message.metadata?.submissionId && retainedIds.has(message.id)));
  return [...before.filter(message => !redundantLocalRow(message)), ...newHistory,
    ...after.filter(message => !redundantLocalRow(message))];
}
