import { randomUUID } from 'node:crypto';
import type { Message } from '../../types/index.js';

export function createSystemMessage(content: string): Message {
  return {
    id: `system_${randomUUID()}`,
    type: 'system',
    content,
    timestamp: new Date().toISOString(),
    author: 'System',
  };
}