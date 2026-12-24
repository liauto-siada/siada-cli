import type { Message } from '../types/index.js';
import { BASIC_COMPACTION_COMPLETE_PATTERN, COMPACTION_CONTENT_PATTERN, COMPACTION_COMPLETE_PATTERN, type ThinkingStep } from '../constants/phrases.js';

/** Recognize standalone system notices, never tool chunks or model prose. */
export function getCompactionNoticeStep(message: Pick<Message, 'content' | 'metadata'>): ThinkingStep | null {
  const metadata = message.metadata;
  if (metadata?.subtype === 'thinking' || metadata?.subtype === 'answer') return null;
  const isNotice = (metadata?.isStreaming === false || metadata?.streamEnd === true) &&
    metadata?.chunkIndex === undefined;
  if (!isNotice) return null;
  const content = (message.content || '').replace(/^[▶►]\s*TOOL\s*USE\s*/i, '').trim();
  const eventType = metadata?.eventType;
  if ((!eventType || eventType === 'info') && COMPACTION_CONTENT_PATTERN.test(content)) {
    return 'compaction';
  }
  if ((!eventType || eventType === 'info' || eventType === 'error') &&
      (COMPACTION_COMPLETE_PATTERN.test(content) || BASIC_COMPACTION_COMPLETE_PATTERN.test(content))) {
    return 'reasoning';
  }
  return null;
}