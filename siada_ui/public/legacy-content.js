/** Convert saved legacy content once at the storage boundary. */
export function legacyMarkdown(content) {
  if (typeof content === 'string') return content;
  if (!content || typeof content !== 'object') throw new Error('旧内容无法读取。');
  const parts = [`## ${content.title || '回顾'}`, content.summary || content.event || ''];
  if (content.blocks) for (const block of content.blocks) {
    parts.push(`### ${block.heading}`);
    if (['text', 'quote'].includes(block.type)) parts.push(block.type === 'quote'
      ? block.text.split('\n').map((line) => `> ${line}`).join('\n') : block.text);
    else if (block.type === 'comparison') parts.push(`**${block.beforeLabel}**\n\n${block.before}\n\n**${block.afterLabel}**\n\n${block.after}`);
    else if (block.type === 'list') parts.push(block.items.map((item, index) => `${block.ordered ? `${index + 1}.` : '-'} ${item}`).join('\n'));
    else if (block.type === 'timeline') parts.push(block.items.map((item) => `- ${item.label}：${item.text}`).join('\n'));
    else if (block.type === 'table') parts.push([block.columns, block.columns.map(() => '---'), ...block.rows]
      .map((row) => `| ${row.map((cell) => cell.replace(/\|/g, '\\|').replace(/\n/g, ' ')).join(' | ')} |`).join('\n'));
    else throw new Error('未知旧内容类型，原数据已保留。');
    if (block.attribution) parts.push(block.attribution);
  }
  else parts.push(content.meaning, content.before && `之前：${content.before}`,
    content.after && `现在：${content.after}`, content.takeaway);
  return parts.filter(Boolean).join('\n\n');
}

export function migrateLegacyContent(content) {
  return legacyMarkdown(content);
}

export function migrateWorkspaceContent(state) {
  if (Array.isArray(state.goals)) {
    for (const goal of state.goals) if (goal?.status === 'paused') goal.status = 'active';
  }
  for (const item of state.reviewCards || []) {
    item.sourceIds ??= [...new Set(Object.values(item.versions).flatMap((content) => content.sourceIds || []))];
    item.versions = Object.fromEntries(Object.entries(item.versions).map(([period, content]) => [period, legacyMarkdown(content)]));
  }
  for (const edit of Object.values(state.reviewEdits || {})) if (edit.content) edit.content = legacyMarkdown(edit.content);
  for (const entry of state.entries || []) {
    for (const session of [entry.recording, entry.conversation, ...(entry.recordingHistory || [])].filter(Boolean)) {
      for (const field of ['summary', 'pendingQuestion']) if (session[field] && typeof session[field] !== 'string') {
        session[field] = session[field].summary || legacyMarkdown(session[field]);
      }
      for (const message of session.messages || []) if (message.role === 'assistant' && typeof message.content !== 'string') {
        message.content = message.content?.summary || message.text || '';
      }
    }
  }
  return state;
}