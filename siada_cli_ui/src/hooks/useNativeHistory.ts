import { useLayoutEffect, useRef, useState } from 'react';
import type { Message } from '../types/index.js';
import { NativeHistoryBuffer, type NativeHistoryChunk } from '../utils/nativeHistory.js';
import { t } from '../i18n/index.js';

export function useNativeHistory(
  active: boolean, messages: Message[], session: string, loading: boolean,
  width: number, tailRows: number, ready = true, paused = false,
) {
  const buffer = useRef(new NativeHistoryBuffer());
  const [chunks, setChunks] = useState<NativeHistoryChunk[]>([]);
  const [pending, setPending] = useState(messages);
  const previousSession = useRef(session);
  const sessionSequence = useRef(0);
  useLayoutEffect(() => {
    if (!active || !ready || paused) return;
    const update = buffer.current.update(messages, session, loading, width, tailRows);
    if (previousSession.current !== session) {
      previousSession.current = session;
      update.appended.unshift({
        id: `native-session-${++sessionSequence.current}`, complete: true, continuation: false,
        message: { id: `session-${session}`, type: 'system', author: 'System', timestamp: '',
          content: t(`会话：${session}`, `Session: ${session}`) },
      });
    }
    if (update.appended.length) setChunks(previous => [...previous, ...update.appended]);
    setPending(update.pending);
  }, [active, messages, session, loading, width, tailRows, ready, paused]);
  return { chunks, pending: active ? pending : messages };
}