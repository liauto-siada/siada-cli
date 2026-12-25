import { REVIEW_PERIODS, localDate } from './data.js';
import { inRange, reviewRange } from './state.js';
import { proseErrors } from './review-prose.js';
import { journalBody } from './journal-dialogue.js';

export function reviewRangeFromKey(key) {
  const match = /^(daily|weekly|monthly):(\d{4}-\d{2}-\d{2})$/.exec(key || '');
  if (!match) return null;
  const date = new Date(`${match[2]}T12:00:00`);
  if (!Number.isFinite(date.getTime()) || localDate(date) !== match[2]) return null;
  const range = reviewRange(match[1], 0, date);
  return range.key === key ? range : null;
}

export function reviewEditKey(range, id) {
  return `${range.key}|${id}`;
}

function entryTitle(entry) {
  const text = journalBody(entry).split('\n')[0];
  return (!entry.notebook && entry.derived?.summary) || `${text.slice(0, 40)}${text.length > 40 ? '…' : ''}`;
}

export function getReviewItem(state, id, range) {
  const period = range.key.split(':')[0];
  const card = state.reviewCards?.find((item) => item.id === id);
  let item;
  if (card) {
    const anchor = state.entries.find((entry) => entry.id === card.anchorId);
    if (!anchor || !inRange(anchor.occurredAt, range) || !card.versions[period]) return null;
    item = {
      ...card, content: card.versions[period], occurredAt: anchor.occurredAt,
      important: anchor.important, priority: card.priority + (anchor.important ? 30 : 0),
      entryId: anchor.id,
    };
  } else if (id.startsWith('entry:')) {
    const entry = state.entries.find((candidate) => candidate.id === id.slice(6));
    if (!entry?.important || !inRange(entry.occurredAt, range)) return null;
    item = {
      id, revision: 1, content: `## ${entryTitle(entry)}\n\n${journalBody(entry)}${entry.whyImportant ? `\n\n${entry.whyImportant}` : ''}`,
      sourceIds: [entry.id],
      evidence: '由你选择的重要记录',
      kind: '你标记的重要', category: entry.category, topic: entry.derived?.tags?.[0] || '',
      entryId: entry.id, occurredAt: entry.occurredAt,
      priority: 200, important: true, personal: true,
    };
  } else if (id.startsWith('action:')) {
    const action = state.actions.find((candidate) => candidate.id === id.slice(7));
    if (action?.status !== 'done' || !inRange(action.completedAt, range)) return null;
    const goal = state.goals.find((candidate) => candidate.id === action.goalId);
    if (!goal) return null;
    const evidence = state.entries.find((entry) => entry.id === action.evidenceId
      && localDate(entry.occurredAt) <= range.end);
    item = {
      id, revision: 1, content: `## ${action.title}\n\n${evidence?.content || `你完成了「${action.title}」。`}`,
      sourceIds: evidence ? [evidence.id] : [],
      evidence: evidence ? '行动与留下的结果' : '已勾选完成，结果可以随后补充',
      kind: '行动的进展', category: goal.category, topic: evidence?.derived?.tags?.[0] || '',
      entryId: evidence?.id || '',
      actionId: action.id, occurredAt: action.completedAt, priority: evidence?.important ? 200 : 65,
      personal: true,
    };
  }
  if (!item) return null;
  const edit = state.reviewEdits?.[reviewEditKey(range, id)];
  const content = edit?.content || item.content;
  return {
    ...item, content,
    baseRevision: edit?.baseRevision || item.revision,
    contentErrors: proseErrors(content, item.sourceIds),
    hasNewVersion: Boolean(edit && edit.baseRevision !== undefined && edit.baseRevision !== item.revision),
  };
}

export function buildReview(state, period = 'weekly', offset = 0, selectedRange) {
  const range = selectedRange || reviewRange(period, offset);
  const entries = state.entries.filter((entry) => inRange(entry.occurredAt, range));
  const completed = state.actions.filter((action) => action.status === 'done' && inRange(action.completedAt, range));
  const goalIds = new Set([
    ...entries.map((entry) => entry.goalId),
    ...completed.map((action) => action.goalId),
  ].filter(Boolean));
  const goals = state.goals.filter((goal) => goalIds.has(goal.id));
  const curated = (state.reviewCards || [])
    .map((card) => getReviewItem(state, card.id, range)).filter(Boolean);
  const curatedAnchors = new Set(curated.map((item) => item.entryId));
  const personal = entries.filter((entry) => entry.important && !curatedAnchors.has(entry.id))
    .map((entry) => getReviewItem(state, `entry:${entry.id}`, range));
  const usedEvidence = new Set([...curated, ...personal]
    .filter((item) => !item.contentErrors.length).flatMap((item) => item.sourceIds));
  const actionItems = completed.filter((action) => !usedEvidence.has(action.evidenceId))
    .map((action) => getReviewItem(state, `action:${action.id}`, range)).filter(Boolean);
  const items = [...curated, ...personal, ...actionItems].sort((a, b) =>
    b.priority - a.priority || b.occurredAt.localeCompare(a.occurredAt));
  const content = state.reviewProseEdits?.[range.key]?.content
    ?? [...curated, ...personal].filter((item) => !item.contentErrors.length).map((item) => item.content).join('\n\n');
  return { range, entries, completed, goals, items, content };
}

export function toggleEntryImportant(state, id) {
  const entry = state.entries.find((item) => item.id === id);
  if (!entry) return null;
  entry.important = !entry.important;
  return entry;
}

export function updateReviewItem(state, id, range, content) {
  const item = getReviewItem(state, id, range);
  if (!item || proseErrors(content, item.sourceIds).length) return null;
  state.reviewEdits ??= {};
  state.reviewEdits[reviewEditKey(range, id)] = {
    content: structuredClone(content), baseRevision: item.baseRevision,
    savedAt: new Date().toISOString(),
  };
  return getReviewItem(state, id, range);
}

export function reviewMarkdown(state, review) {
  const { range, items, completed, entries, goals } = review;
  const period = REVIEW_PERIODS[range.key.split(':')[0]];
  const sourceText = (ids) => ids.map((id) => state.entries.find((entry) => entry.id === id)).filter(Boolean)
    .map((entry) => `- ${localDate(entry.occurredAt)} · ${entry.content}`).join('\n');
  const highlights = items.map((item) => {
    if (item.contentErrors.length) return '这条经历的内容暂时无法读取。';
    return [
      item.content,
      item.evidence && `记录说明：${item.evidence}`,
      `原始依据：\n${sourceText(item.sourceIds)}`,
    ].filter(Boolean).join('\n\n');
  }).join('\n\n');
  return [
    `# Siada · ${period.label} · ${range.title}`,
    review.content || highlights || '这一期还没有选出重要的经历。可以回到记录，标记自己想记住的事。',
    `## 本期统计\n${entries.length} 条记录 · ${completed.length} 个完成的行动 · ${goals.length} 个有线索的目标`,
    completed.length && `### 完成的行动\n${completed.map((action) => `- ${action.title}`).join('\n')}`,
    '---\n这份回顾来自 Siada 产品交互 demo，示例记录为虚构内容。',
  ].filter(Boolean).join('\n\n') + '\n';
}