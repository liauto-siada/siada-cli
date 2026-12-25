import { DATA_SOURCE_URL } from './source-config.js';
import { migrateWorkspaceContent } from './legacy-content.js';
import { proseErrors } from './review-prose.js';
import { CATEGORIES, KINDS, localDate, shiftWorkspaceDates } from './data.js';
import { reviewRange } from './state.js';

export class DatasetError extends Error {
  constructor(message) {
    super(message);
    this.name = 'DatasetError';
  }
}

const collections = ['entries', 'goals', 'actions', 'reviewCards'];
const isObject = (value) => value !== null && typeof value === 'object' && !Array.isArray(value);
const isText = (value) => typeof value === 'string' && value.trim().length > 0;
const isDate = (value) => typeof value === 'string' && /^\d{4}-\d{2}-\d{2}(T.*)?$/.test(value)
  && Number.isFinite(new Date(value.length === 10 ? `${value}T12:00:00` : value).getTime())
  && localDate(new Date(`${value.slice(0, 10)}T12:00:00`)) === value.slice(0, 10);

export function validateDataset(dataset) {
  const require = (condition, message) => { if (!condition) throw new DatasetError(message); };
  require(isObject(dataset) && dataset.schemaVersion === 1, '页面数据版本不受支持。');
  require(isText(dataset.datasetId) && dataset.datasetId.length <= 160, '页面数据缺少空间标识。');
  require(Number.isInteger(dataset.revision) && dataset.revision > 0, '页面数据缺少有效版本。');
  const state = structuredClone(dataset.workspace);
  require(isObject(state), '页面数据缺少工作空间。');
  migrateWorkspaceContent(state);
  for (const name of collections) {
    require(Array.isArray(state[name]), `页面数据缺少 ${name} 集合。`);
    const ids = new Set();
    state[name].forEach((item) => {
      require(isObject(item) && isText(item.id) && item.id.length <= 160, `${name} 中存在没有有效标识的内容。`);
      require(!ids.has(item.id), `${name} 中的内容标识重复。`);
      ids.add(item.id);
    });
  }
  for (const name of ['reviewEdits']) {
    require(state[name] === undefined || isObject(state[name]), `${name} 状态格式不正确。`);
  }
  const entries = new Map(state.entries.map((entry) => [entry.id, entry]));
  const goals = new Map(state.goals.map((goal) => [goal.id, goal]));
  const references = (ids, label) => {
    require(Array.isArray(ids) && ids.every((id) => entries.has(id)), `${label} 引用了不存在的原始记录。`);
    require(new Set(ids).size === ids.length, `${label} 的原始记录引用重复。`);
  };
  state.entries.forEach((entry) => {
    require(isText(entry.content) && entry.content.length <= 100000, '原始记录内容格式不正确。');
    require(isDate(entry.occurredAt) && isDate(entry.recordedAt), '原始记录时间格式不正确。');
    require(['', ...CATEGORIES].includes(entry.category) && KINDS.includes(entry.kind) && isText(entry.source), '原始记录领域、类型或来源不受支持。');
    require(entry.important === undefined || typeof entry.important === 'boolean', '原始记录的重要标记格式不正确。');
    require(entry.whyImportant === undefined || typeof entry.whyImportant === 'string', '原始记录的补充格式不正确。');
    require(!entry.goalId || goals.has(entry.goalId), '原始记录关联的目标不存在。');
    require(entry.derived == null || (isObject(entry.derived) && typeof entry.derived.summary === 'string'
      && Array.isArray(entry.derived.tags) && entry.derived.tags.every(isText)), '原始记录的整理内容格式不正确。');
  });
  state.goals.forEach((goal) => {
    require(isText(goal.title) && typeof goal.why === 'string' && typeof goal.blocker === 'string', '目标内容格式不正确。');
    require(['active', 'idea', 'completed'].includes(goal.status) && isDate(goal.createdAt), '目标状态或时间格式不正确。');
    require(isText(goal.category), '目标领域不完整。');
    references(goal.sourceIds, '目标');
  });
  state.actions.forEach((action) => {
    require(goals.has(action.goalId), '行动必须属于一个目标。');
    require(isText(action.title) && typeof action.description === 'string' && isDate(action.scheduledAt), '行动内容或时间格式不正确。');
    require(['todo', 'done'].includes(action.status) && Number.isFinite(action.hours) && action.hours > 0, '行动状态或时长格式不正确。');
    require(Array.isArray(action.plan) && action.plan.every(isText), '行动步骤格式不正确。');
    require(action.status !== 'done' || isDate(action.completedAt), '已完成行动缺少完成时间。');
    require(!action.evidenceId || entries.has(action.evidenceId), '行动证据不存在。');
    references(action.sourceIds, '行动');
    if (action.focus) require(isText(action.focus.title) && isText(action.focus.description), '重点行动内容格式不正确。');
  });
  state.reviewCards.forEach((card) => {
    require(entries.has(card.anchorId), '回顾的本期经历不存在。');
    require(Number.isInteger(card.revision) && card.revision > 0 && Number.isFinite(card.priority), '回顾缺少内容版本或顺序。');
    require(['topic', 'category', 'kind'].every((key) => typeof card[key] === 'string'), '回顾信息不完整。');
    require(isObject(card.versions) && Object.keys(card.versions).length > 0
      && Object.keys(card.versions).every((period) => ['daily', 'weekly', 'monthly'].includes(period)), '回顾周期不受支持。');
    for (const [period, content] of Object.entries(card.versions)) {
      const cutoff = reviewRange(period, 0, entries.get(card.anchorId).occurredAt).end;
      require(proseErrors(content, card.sourceIds).length === 0, '回顾正文无效。');
      references(card.sourceIds, '回顾');
      require(card.sourceIds.includes(card.anchorId), '回顾来源必须包含本期经历。');
      require(card.sourceIds.every((id) => localDate(entries.get(id).occurredAt) <= cutoff), '回顾不能引用未来经历。');
    }
  });
  if (dataset.clock) require(isObject(dataset.clock) && isDate(dataset.clock.anchorDate)
    && dataset.clock.anchorDate.length === 10, '样例时钟格式不正确。');
  if (state.simulation) {
    require(isObject(state.simulation) && Array.isArray(state.simulation.topicRoutes)
      && isObject(state.simulation.artifacts), '模拟数据格式不正确。');
    state.simulation.topicRoutes.forEach((route) => {
      require(isText(route.pattern) && isText(route.tag) && isText(route.category), '模拟主题规则不完整。');
      try { new RegExp(route.pattern); } catch { throw new DatasetError('模拟主题规则格式不正确。'); }
    });
    Object.values(state.simulation.artifacts).forEach((artifact) => require(isText(artifact.title)
      && isText(artifact.body), '示例草稿内容不完整。'));
  }
  return dataset;
}

export function materializeDataset(dataset, now = new Date()) {
  validateDataset(dataset);
  const state = structuredClone(dataset.workspace);
  migrateWorkspaceContent(state);
  // Older data sources may still carry retired UI state.
  delete state.suggestions;
  delete state.preferences;
  if (dataset.clock) {
    const offset = Math.round((Date.parse(`${localDate(now)}T12:00:00Z`)
      - Date.parse(`${dataset.clock.anchorDate}T12:00:00Z`)) / 86400000);
    shiftWorkspaceDates(state, offset);
    state.sampleDate = localDate(now);
  }
  state.version = 4;
  state.datasetId = dataset.datasetId;
  state.datasetRevision = dataset.revision;
  state.reviewEdits ??= {};
  delete state.reflections;
  delete state.reviewCarry;
  delete state.insights;
  state.entries.forEach((entry) => {
    entry.important ??= false;
    entry.whyImportant ??= '';
  });
  return state;
}

export function createDataSource({ url = DATA_SOURCE_URL, fetchImpl = globalThis.fetch } = {}) {
  return {
    async load({ signal } = {}) {
      const response = await fetchImpl(url, { signal, cache: 'no-store', credentials: 'same-origin', redirect: 'error' });
      if (!response.ok) throw new DatasetError(`页面数据读取失败（${response.status}）。`);
      let dataset;
      try { dataset = await response.json(); } catch { throw new DatasetError('页面数据不是有效的 JSON。'); }
      return materializeDataset(dataset);
    },
  };
}