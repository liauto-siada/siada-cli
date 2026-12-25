import { renderMarkdown } from './markdown.js';
import { escapeText as esc } from './text.js';

export function proseErrors(content, sourceIds = []) {
  if (typeof content !== 'string' || !content.trim() || content.includes('\0')
    || new TextEncoder().encode(content).length > 524288) return [{ message: '请填写有效的回顾正文。' }];
  for (const match of content.matchAll(/#journal\/([^\s)<>"']+)/g)) {
    if (!sourceIds.map(String).includes(match[1])) return [{ message: '正文链接引用了不可用的来源记录。' }];
  }
  return [];
}

export function renderProse(content, sourceIds = []) {
  return renderMarkdown(content, (uri, label, formatted) => {
    const match = /^#journal\/([A-Za-z0-9_-]+)$/.exec(uri || '');
    return match && sourceIds.map(String).includes(match[1])
      ? `<a href="${esc(uri)}">${formatted || esc(label)}</a>` : formatted || esc(label);
  });
}