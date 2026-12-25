import { randomUUID } from 'node:crypto';
import type { SiadaACPClient } from '../acp/client.js';
import type { Suggestion } from '../types/autocomplete.js';

let backend: SiadaACPClient | undefined;

export function bindMentionCompletion(client: SiadaACPClient): void {
  backend = client;
  client.once('disconnected', () => {
    if (backend === client) backend = undefined;
  });
}

export function findMentionStart(before: string): number {
  const match = /(?<![\w.@＠])[@＠]([^@\r\n＠「」]{0,80})$/u.exec(before);
  if (!match || /\s$/u.test(match[1]) || /^\.\/.*(?<!\\)\s/u.test(match[1])) return -1;
  return match.index;
}

export function searchComposerMentions(
  pattern: string, signal: AbortSignal, offset = 0,
  onPartial?: (items: Suggestion[]) => void,
): Promise<Suggestion[] | undefined> {
  const client = backend;
  if (!client || signal.aborted) return Promise.resolve(undefined);
  const requestId = randomUUID();
  return new Promise(resolve => {
    let partial: Suggestion[] | undefined;
    const finish = (items?: Suggestion[]) => {
      clearTimeout(timer);
      client.adapter.off('ui:mentionResult', receive);
      signal.removeEventListener('abort', cancel);
      resolve(items);
    };
    const cancel = () => finish();
    const receive = (reply: { requestId: string; partial?: boolean; nextOffset?: number; items: Array<{
      title: string; reference: string; group: string; description?: string;
    }> }) => {
      if (reply.requestId !== requestId) return;
      const items: Suggestion[] = reply.items.map(item => ({
        label: item.title, value: item.reference, reference: item.reference, group: item.group,
        description: item.description, type: item.reference.startsWith('＠') ? 'journal' : 'file',
      }));
      if (reply.partial) {
        partial = items;
        onPartial?.(items);
        return;
      }
      if (reply.nextOffset) items.push({
        label: '加载更多', value: '', type: 'journal', nextMentionOffset: reply.nextOffset,
      });
      finish(items);
    };
    const timer = setTimeout(() => finish(partial), 2500);
    client.adapter.on('ui:mentionResult', receive);
    signal.addEventListener('abort', cancel, { once: true });
    client.sendNotification('ui/requestMentions', { requestId, query: pattern.slice(1).trim(), offset });
  });
}