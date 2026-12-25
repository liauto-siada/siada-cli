import { confirmAction, prepareDialog } from './dialogs.js';
import {
  CATEGORIES, REVIEW_PERIODS, localDate, shiftDay,
  formatDate, formatTime, dayLabel,
} from './data.js';
import {
  loadState, persistState, storageKey, goalProgress, goalEvidence,
  nextAction, addEntry, enrichEntryTopics, addAction, completeAction, setActionCompleted,
  reviewRange, inRange,
} from './state.js';
import {
  buildReview, getReviewItem, reviewRangeFromKey,
  toggleEntryImportant, updateReviewItem, reviewMarkdown,
} from './reviews.js';
import { createDataSource } from './data-source.js';
import { archivedMessages, createJournalClient, applyRecording, recordingImages } from './journal-client.js';
import { focusJournalComposer, journalCaptureForm, mountJournalComposer, syncJournalComposer, syncJournalVoice } from './capture-form.js';
import {
  applyCaptureFormat, captureEditorTarget, captureMarkdownToolbar, focusCaptureEditor, insertCaptureText,
  loadCaptureEditor, mountCaptureEditor, syncCaptureEditor, toggleCaptureSource,
} from './capture-markdown.js';
import { prepareMarkdown } from './import-markdown.js';
import { controlLabel, listSearchBox } from './page-controls.js';
import { bindGoalMenu, createGoalsClient, syncFilterTags } from './goals-client.js';
import { calendarGrid, calendarTitle, calendarView } from './mini-calendar.js';
import { createUserMessages } from './user-messages.js';
import { createJournalDetail } from './journal-detail.js';
import { goalCardAnchor, goalDirectoryLayout, mountGoalDirectory } from './goal-directory.js';
import { createProductionClient } from './production-client.js';
import { attachTopicEditor, detachTopicEditor, refreshTopicEditor } from './topic-editor.js';
import { createDailyPlanClient } from './daily-plan-client.js';
import { createReviewsClient, reviewHash } from './reviews-client.js';
import { attachInteractivePages, bindInteractivePageNavigation } from './interactive-pages.js';
import { entryFromResponse } from './journal-client.js';
import { renderProse, proseErrors } from './review-prose.js';
import { renderMarkdown } from './markdown.js';
import {
  getJournalNotebook, saveJournalNote, answerJournalQuestion, pauseJournalQuestions,
  applyJournalDecision, createJournalJudge, journalInput, journalRecord,
  journalBody, journalHistory, entryTitle,
} from './journal-dialogue.js';
import { createConversationClient } from './conversation.js';
import { attachmentDataURL, attachmentMimeType, isTextAttachment } from './conversation-attachments.js';
import { bindWorkspaceMenu, messageLinkLabel, renderWorkspaceHistory, renderWorkspaceNavigation } from './workspace-navigation.js';
import {
  captureWorkspacePosition, createWorkspaceHistory, restoreWorkspacePosition, workspaceHash, workspaceLink,
} from './workspace-history.js';
import { detailBackLink } from './detail-back.js';
import { icon } from './icons.js';

const JOURNAL_PAGE_SIZE = 20;
const JOURNAL_GENERATION_POLL_MS = 2000;
const JOURNAL_CAPTURE_HINT = '想到哪儿就写到哪儿，没想完整也没关系。';

const app = document.querySelector('#app');
const dialog = document.querySelector('#dialog');
const toastElement = document.querySelector('#toast');
const workspacePages = {
  goals: '目标', progress: '待办', actions: '下一小步', journal: '随手记', topics: '笔记本',
  'daily-plan': '今日规划', reviews: '回顾', talk: '对话',
};
const workspaceHistory = createWorkspaceHistory({
  remember: rememberWorkspacePosition,
  changed: changeWorkspaceRoute,
});
let renderedWorkspaceVisit;
let workspaceRestore;
const dataSource = createDataSource();
const journalJudge = createJournalJudge();
const journalClient = createJournalClient();
import { createTour } from './onboarding.js';
const desktop = globalThis.siadaDesktop;
const tour = desktop?.onboarding && createTour(desktop.onboarding, (hash, options) => {
  journalExpanded = true;
  navigateWorkspace(hash, options);
},
  () => focusJournalComposer(), message => notifyError(message));
const desktopConversation = desktop ? await desktop.conversationOptions() : {};
const conversationComposerObserver = new ResizeObserver(([{ target }]) => {
  const field = target.querySelector('textarea');
  resizeConversationInput(field);
  conversationClient.updateCommandMenu(field);
});
const conversationHistoryObserver = new ResizeObserver(([{ target }]) => {
  conversationClient.updateListOverflow(target);
});
const conversationMessageObserver = new ResizeObserver((entries) => {
  for (const { target } of entries) updateConversationMessageToggle(target);
});
let journalDetailRoute = '';
let journalExpanded = true;
let workspaceMenu;
let transcriptionAvailable = false;
let availabilityRequest = 0;
let journalVoice;
const conversationClient = createConversationClient({
  ...desktopConversation, route, copyCode: desktop?.copyCode,
  chooseWorkspace: desktop?.chooseWorkspace, voiceInput: desktop?.voiceInput,
  canTranscribe: () => transcriptionAvailable,
  onVoiceEvent: desktop?.onVoiceEvent,
  journalRoute: desktop ? () => journalDetailRoute : undefined,
  navigate: navigateWorkspace,
  requestJournal: journalClient.request,
  notify: (...args) => notify(...args),
  changed: () => { if (route()[0] === 'talk') renderKeepingFocus(); },
});
const goalsClient = createGoalsClient({
  request: (...args) => journalClient.request(...args), render: () => render(),
  canCollaborate: () => ui.todoCollaborationEnabled,
  progressLoaded: (id, failure) => userMessages.progressLoaded(id, failure),
  replaceRoute: (hash) => navigateWorkspace(hash, { replace: true }),
  renderResults: (html, { tagId, activeCount, searchInput, tags, sortSummary }) => {
    const results = app.querySelector('#fg-list-results');
    if (!results) return render();
    const filterTrigger = app.querySelector('[popovertarget="fg-filter-panel"]');
    if (filterTrigger) {
      filterTrigger.innerHTML = `${icon('filter')}${activeCount ? `<span>${activeCount}</span>` : ''}`;
    }
    const pending = html === null;
    results.inert = pending;
    results.setAttribute('aria-busy', String(pending));
    const search = app.querySelector('[data-input="goal-search"]');
    if (search.value !== searchInput) search.value = searchInput;
    const select = app.querySelector('#fg-tag');
    if (select.dataset.appliedTag !== tagId) {
      select.value = tagId;
      select.dataset.appliedTag = tagId;
    }
    if (pending) return;
    const options = Array.from(select.options).slice(1);
    if (options.length !== tags.length || tags.some((tag, index) =>
      options[index].value !== String(tag.id) || options[index].text !== tag.name)) {
      const selected = select.value;
      select.replaceChildren(select.options[0], ...tags.map((tag) => new Option(tag.name, String(tag.id))));
      const values = Array.from(select.options, (option) => option.value);
      select.value = values.includes(selected) ? selected : values.includes(tagId) ? tagId : '';
    }
    syncFilterTags(select);
    goalsClient.captureDisclosures(results);
    results.innerHTML = html;
    const rail = results.closest('.fg-page')?.querySelector('.directory-sidebar');
    if (rail) {
      rail.querySelector('.goal-directory')?.remove();
      const directory = results.querySelector('.goal-directory');
      if (directory) rail.append(directory);
    }
    mountGoalDirectory(rail || results);
    const announcement = app.querySelector('#fg-sort-status');
    if (announcement.textContent !== sortSummary) announcement.textContent = sortSummary;
  },
  notify: (...args) => notify(...args), route,
  updateEntry: (detail) => replaceFormalEntry(entryFromResponse(detail)),
  copyText: desktop?.copyCode,
  implementTodo: (prompt, source) => conversationClient.openPrompt(prompt, source),
});
const productionClient = createProductionClient({
  openPrompt: (summary, task) => conversationClient.openPrompt(summary, null, task),
  request: (...args) => journalClient.request(...args), render: () => renderKeepingFocus(),
  renderNavigation: () => renderTopicNavigation(),
  renderSupplement: (options) => renderTopicSupplement(options),
  renderRail: () => {
    for (const card of app.querySelectorAll('.journal-rail .topics-card')) {
      card.outerHTML = productionClient.topicRail(ui.journalDay);
    }
  },
  notify: (...args) => notify(...args), route,
  updateEntry: (detail) => replaceFormalEntry(entryFromResponse(detail)),
  openTopicDelete,
});
const reviewsClient = createReviewsClient({
  request: (...args) => journalClient.request(...args), route, render: () => render(),
  notify: (...args) => notify(...args),
  updateEntry: (detail) => replaceFormalEntry(entryFromResponse(detail)),
});
const dailyPlanClient = createDailyPlanClient({
  request: (...args) => journalClient.request(...args), route, render,
  notify: (...args) => notify(...args),
  implement: (prompt, source) => conversationClient.openPrompt(prompt, source),
});
const journalDetail = createJournalDetail({
  canCollaborate: () => ui.todoCollaborationEnabled,
  request: (...args) => journalClient.request(...args),
  saveEntry: async (id, changes) => {
    const generation = ui.generation;
    const entry = await journalClient.edit(id, changes);
    if (generation !== ui.generation) throw new Error('工作空间已切换。');
    return mergeJournalDetail(entry);
  },
  resaveEntry: async (id, content, important) => {
    const generation = ui.generation;
    const entry = await journalClient.resave(id, { content, important: Boolean(important) });
    if (generation !== ui.generation) throw new Error('工作空间已切换。');
    return mergeJournalDetail(entry);
  },
  saveMeaning: async (id, important, text) => {
    const generation = ui.generation;
    const entry = await journalClient.meaning(id, Boolean(important), text);
    if (generation !== ui.generation) throw new Error('工作空间已切换。');
    return mergeJournalDetail(entry);
  },
  updateEntry: (detail) => mergeJournalDetail(entryFromResponse(detail)),
  historyFor: (entry) => journalHistory(state, entry),
  loadRecordingHistory: loadJournalRecordingHistory,
  renderBody: (entry, content, inlineImages) => renderJournalMarkdown(content, entry, inlineImages),
  renderImages: renderRecordingImages,
  copyText: desktop?.copyCode,
  implement: (prompt, source) => conversationClient.openPrompt(prompt, source),
  notify: (...args) => notify(...args),
  // Preserve the existing local browser draft keys.
  workspace: () => JSON.stringify([state.datasetId, '']),
});
let seed;
let state;
let loading = false;
let journalGenerationActive = false;
let journalGenerationRequest = false;
let journalGenerationTimer;
let journalGenerationSave = 0;
const userMessages = createUserMessages({
  request: (...args) => journalClient.request(...args), render: () => render(),
  navigate: (...args) => navigateWorkspace(...args), notify: (...args) => notify(...args), route,
  enabled: () => state?.formal && ui.todoCollaborationEnabled,
  updateBadge: (count) => {
    for (const badge of app.querySelectorAll('[data-message-count]')) {
      badge.textContent = count || '';
      badge.hidden = count === 0;
      badge.closest('[data-message-link]')?.setAttribute('aria-label', messageLinkLabel(count));
    }
  },
  openText: (sender, text) => openDialog('journal-message', esc(sender),
    `<p class="journal-message-body">${esc(text)}</p>`),
});
const ui = {
  goalFilter: 'active', goalView: 'cards',
  todoCollaborationEnabled: false,
  journalCategory: '全部', journalTopic: '', journalDay: '', journalRange: null,
  journalType: '',
  calendarMonth: '', journalScrollDay: '', journalOffset: 0, journalTotal: 0, journalSearch: '',
  expandedJournalCards: new Set(),
  collapsedJournalDays: new Set(),
  reviewPeriod: 'daily', reviewOffset: 0, reviewExpanded: false,
  modal: null, toastTimer: null, toastAction: null,
  jobs: {}, generation: 0, editingArtifact: '', confirmReset: false,
  journalRequests: new Map(),
  captureSaves: new Set(),
  captureImages: [],
  readingCaptureImages: false,
  pendingImageCapture: null,
  captureComposition: null,
  deferredCaptureDraft: null,
  entryLoad: null,
  editingEntry: '',
  contentEditor: null,
  conversationComposition: null,
  conversationFullscreen: false,
};

function brandMark() {
  return '<img class="brand-mark" src="./assets/siada-brand.png" alt="" />';
}

function esc(value = '') {
  return String(value).replace(/[&<>"']/g, (char) => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' })[char]);
}

if (desktop) document.documentElement.dataset.desktopJournal = 'main';
await loadCaptureEditor();

function route() {
  return workspaceHash(location.hash).slice(1).split('/').map((part) => {
    try { return decodeURIComponent(part); } catch { return ''; }
  });
}

function href(page, id = '', tab = '') {
  return `#${page}${id ? `/${encodeURIComponent(id)}` : ''}${tab ? `/${encodeURIComponent(tab)}` : ''}`;
}

function sourceLink(id, label = '查看原始记录') {
  if (!state.entries.some((entry) => entry.id === id)) return '';
  return `<a class="source-link" href="${href('journal', id)}">${icon('file')}${esc(label)}${icon('upRight', 'tiny')}</a>`;
}

function sources(ids, compact = false) {
  return `<div class="source-stack ${compact ? 'compact' : ''}">${[...new Set(ids)].map((id) => {
    const entry = state.entries.find((item) => item.id === id);
    if (!entry) return '';
    return `<a class="source-card" href="${href('journal', id)}">
      <span class="source-meta">${icon('journal')} ${esc(dayLabel(entry.occurredAt))} · ${formatTime(entry.occurredAt)} <span>${esc(entry.source)}</span>${icon('upRight', 'tiny')}</span>
      <p>${esc(entry.content)}</p>
    </a>`;
  }).join('')}</div>`;
}

function emptyState(title, description, button = '') {
  return `<div class="empty-state"><span class="empty-symbol">${icon('leaf')}</span><h3>${esc(title)}</h3><p>${esc(description)}</p>${button}</div>`;
}

function pageHeading(title, description = '', actions = '') {
  return `<div class="page-heading"><div><h1>${title}</h1>${description ? `<p>${description}</p>` : ''}</div>${actions ? `<div class="heading-actions">${actions}</div>` : ''}</div>`;
}

function sectionHeading(title, subtitle = '', action = '') {
  return `<div class="section-heading"><div><h2>${title}</h2>${subtitle ? `<p>${subtitle}</p>` : ''}</div>${action}</div>`;
}

function shell(content, page) {
  const navigation = renderWorkspaceNavigation({
    page, journalExpanded, desktopMenu: Boolean(desktop?.openSettings),
    historyControls: workspaceHistoryControls(),
    showNotebook: state.formal,
    messageUnreadCount: state.formal && ui.todoCollaborationEnabled
      ? userMessages.unreadCount() : undefined,
    notebookTree: '',
    guide: state.formal ? '' : `<button class="guide-link" data-action="guide">${icon('info')}体验指南</button>`,
  });
  return `${navigation}<div class="workspace">
    <main class="main-content ${page === 'talk' ? 'conversation-page' : ''}" id="main-content" tabindex="-1">${content}</main>
  </div>`;
}

function workspaceHistoryControls() {
  return renderWorkspaceHistory({ canBack: workspaceHistory.canBack(), canForward: workspaceHistory.canForward() });
}

function navigateWorkspace(hash, options) {
  return workspaceHistory.navigate(hash, options);
}

function moveDetailBackToNavigation() {
  const link = [...app.querySelectorAll('a[data-detail-back]')].find(link => !link.closest('[inert]'));
  if (!link) return;
  const source = workspaceHistory.source();
  const label = source?.label ? `返回${source.label}`
    : (link.querySelector('[data-detail-back-label]') || link).textContent.trim();
  for (const button of app.querySelectorAll('.workspace-history [data-action="workspace-back"]')) {
    button.dataset.returnHash = source?.label ? source.hash : link.hash;
    button.disabled = false;
    button.setAttribute('aria-label', label);
    button.title = label;
  }
  const [page, id] = route();
  if ((page === 'journal' && id) || (['goals', 'topics'].includes(page) && /^\d+$/.test(id))) {
    if (source?.label) {
      link.href = source.hash;
      link.querySelector('[data-detail-back-label]').textContent = label;
    }
  } else {
    link.remove();
  }
}

function returnFromDetail() {
  const fallback = app.querySelector('.workspace-history [data-action="workspace-back"]')?.dataset.returnHash;
  workspaceHistory.returnToSource(fallback || `#${route()[0]}`);
}

function renderTopicNavigation() {
  const navigation = app.querySelector('.topic-navigation');
  if (!navigation) return;
  const nav = navigation.closest('.notebook-directory');
  if (!nav) return;
  const scroll = nav.scrollTop;
  navigation.outerHTML = productionClient.navigation();
  nav.scrollTop = scroll;
}

function mountDirectorySidebar() {
  const toolbar = app.querySelector('.main-content > .review-toolbar:has(.review-calendar)');
  if (toolbar) {
    const main = toolbar.parentElement;
    const layout = document.createElement('section');
    layout.className = 'review-sidebar-page';
    const body = document.createElement('div');
    body.className = 'review-sidebar-body';
    body.append(...main.childNodes);
    layout.append(body);
    main.append(layout);
  }
  const heading = app.querySelector('.main-content > .fg-page > .fg-list-heading, .main-content > .topic-tag-page > .notebook-heading, .review-sidebar-body > .page-heading');
  if (!heading) return;
  const page = toolbar ? heading.closest('.review-sidebar-page') : heading.parentElement;
  const goals = heading.classList.contains('fg-list-heading');
  const name = toolbar ? '回顾侧栏' : goals ? '目标目录' : '笔记本目录';
  const key = toolbar ? 'reviews-sidebar-visible' : goals ? 'goals-sidebar-visible' : 'notebook-sidebar-visible';
  const rail = document.createElement('aside');
  rail.id = 'directory-sidebar';
  rail.className = 'journal-sidebar directory-sidebar';
  rail.setAttribute('aria-label', name);
  const top = document.createElement('div');
  top.className = 'journal-sidebar-top';
  const toggle = document.createElement('button');
  toggle.type = 'button';
  toggle.className = 'icon-button journal-sidebar-toggle';
  toggle.setAttribute('aria-controls', rail.id);
  function show(visible) {
    rail.hidden = !visible;
    (visible ? top : heading).prepend(toggle);
    toggle.setAttribute('aria-expanded', String(visible));
    toggle.title = `${visible ? '折叠' : '展开'}${name}`;
    toggle.setAttribute('aria-label', toggle.title);
    toggle.innerHTML = icon(visible ? 'sidebarOpen' : 'sidebar');
  }
  toggle.onclick = () => {
    show(rail.hidden);
    localStorage.setItem(key, String(!rail.hidden));
    toggle.focus();
  };
  rail.append(top);
  if (toolbar) {
    const modes = toolbar.querySelector('.period-switch');
    const card = document.createElement('section');
    card.className = 'card topics-card';
    const title = document.createElement('h3');
    title.textContent = '规划与回顾';
    modes.className = 'journal-topic-list';
    for (const link of modes.querySelectorAll('a')) link.classList.add('topic-rail-link');
    card.append(title, modes);
    toolbar.append(card);
    rail.append(toolbar);
  }
  const filter = heading.querySelector('.journal-type-controls');
  filter?.querySelector('[popovertarget="fg-filter-panel"]')?.classList.replace('journal-type', 'icon-button');
  const createGoal = heading.querySelector('[data-action="fg-add-goal"]');
  if (filter && createGoal) {
    createGoal.className = 'icon-button';
    createGoal.title = '新建目标';
    createGoal.setAttribute('aria-label', createGoal.title);
    createGoal.innerHTML = icon('plus');
    filter.prepend(createGoal);
  }
  if (filter && !goals) top.append(filter);
  const search = heading.querySelector('.notebook-search, .fg-list-controls > .journal-toolbar');
  if (search) rail.append(search);
  const directory = page.querySelector('.goal-directory, .notebook-directory');
  if (directory) rail.append(directory);
  if (!toolbar) {
    const resize = document.createElement('button');
    resize.type = 'button';
    resize.className = 'workspace-resize';
    resize.dataset.resizeColumn = goals ? 'goals' : 'notebook';
    resize.setAttribute('aria-label', `调整${name}宽度`);
    rail.append(resize);
  }
  page.prepend(rail);
  const stored = localStorage.getItem(key);
  show(stored === null ? window.innerWidth >= 900 : stored === 'true');
}

function renderTopicSupplement({ composer = false } = {}) {
  if (!productionClient.owns()) return;
  const status = app.querySelector('.topic-supplement-status');
  if (status) {
    const html = productionClient.supplementStatus();
    if (status.innerHTML !== html) status.innerHTML = html;
  }
  if (composer) {
    const panel = app.querySelector('.topic-supplement-composer');
    if (panel) {
      panel.innerHTML = productionClient.supplementComposer();
      panel.querySelectorAll('[data-input="topic-supplement"]').forEach(resizeCapture);
    }
  }
  const controls = productionClient.supplementControls();
  const supplement = app.querySelector('[data-action="fp-supplement"]');
  if (supplement) {
    supplement.disabled = controls.submitting;
    supplement.setAttribute('aria-expanded', String(controls.expanded));
    supplement.innerHTML = controlLabel('supplement', controls.expanded ? '收起' : '补充');
  }
  const edit = app.querySelector('[data-action="fp-edit"]');
  if (edit) edit.disabled = controls.submitting || controls.active;
  const regenerate = app.querySelector('[data-action="fp-regenerate-page"]');
  if (regenerate) regenerate.disabled = controls.submitting || controls.active || Boolean(controls.pageDisabled);
}

const JOURNAL_IMAGE_TYPES = ['image/png', 'image/jpeg', 'image/webp'];
const JOURNAL_MIB = 1024 * 1024;

function journalImage(url, alt, className = '') {
  return `<button type="button" class="journal-image-preview" data-action="preview-journal-image" aria-label="放大查看${esc(alt || '图片')}"><img class="${className}" src="${esc(url)}" alt="${esc(alt)}" loading="lazy"></button>`;
}

function renderRecordingImages(images = []) {
  if (!images.length) return '';
  return `<div class="journal-images">${images.map((url, index) =>
    journalImage(url, `记录图片 ${index + 1}`),
  ).join('')}</div>`;
}

async function addCaptureImages(files) {
  if (!files.length || ui.readingCaptureImages || ui.captureSaves.has('')) return;
  if (files.some((file) => !JOURNAL_IMAGE_TYPES.includes(file.type))) {
    return notifyError('请选择 PNG、JPEG 或 WebP 图片。');
  }
  if (files.some((file) => file.size > 16 * JOURNAL_MIB)) {
    return notifyError('单张图片最多 16 MiB。');
  }
  ui.readingCaptureImages = true;
  renderKeepingFocus();
  try {
    const images = [...ui.captureImages];
    const seen = new Set(images.map(image => image.url));
    let total = images.reduce((sum, image) => sum + image.size, 0);
    let duplicates = 0;
    for (const file of files) {
      const url = await new Promise((resolve, reject) => {
        const reader = new FileReader();
        reader.onload = () => resolve(reader.result);
        reader.onerror = () => reject(reader.error);
        reader.readAsDataURL(file);
      });
      if (seen.has(url)) {
        duplicates++;
        continue;
      }
      if (images.length >= 32) return notifyError('每条记录最多添加 32 张图片。');
      total += file.size;
      if (total > 64 * JOURNAL_MIB) return notifyError('图片合计最多 64 MiB。');
      const preview = new Image();
      preview.src = url;
      await preview.decode();
      images.push({ url, size: file.size, name: file.name });
      seen.add(url);
    }
    ui.captureImages = images;
    if (duplicates) notify(`已跳过 ${duplicates} 张重复图片。`);
  } catch {
    notifyError('图片无法读取，请重新选择。');
  } finally {
    ui.readingCaptureImages = false;
    renderKeepingFocus();
  }
}

function chooseImportOption(title, options) {
  openDialog('markdown-choice', esc(title), `${options.length > 1 ? `<label>导入选项 <select>${options.map((option, i) =>
    `<option value="${i}">${esc(option)}</option>`).join('')}</select></label>` : '<p>可取消后重新选择包含资源的 ZIP 或文件夹。</p>'}
    <div class="dialog-actions"><button type="button" class="button button-secondary" data-action="close-dialog">取消</button>
    <button type="button" class="button button-primary" data-import-confirm>${options.length > 1 ? '继续' : esc(options[0])}</button></div>`);
  return new Promise((resolve, reject) => {
    const cancel = () => {
      if (dialog.open) return;
      dialog.removeEventListener('close', cancel);
      reject(new DOMException('取消导入', 'AbortError'));
    };
    dialog.addEventListener('close', cancel);
    dialog.querySelector('[data-import-confirm]').onclick = () => {
      const selected = options[Number(dialog.querySelector('select')?.value || 0)];
      dialog.removeEventListener('close', cancel);
      closeDialog();
      resolve(selected);
    };
  });
}

async function timedJournalStep(name, operation) {
  const start = performance.now();
  try { return await operation(); }
  finally { console.debug(`[journal] ${name}: ${Math.round(performance.now() - start)} ms`); }
}

async function refreshAfterCapture(existing, captureRoute, recordingId) {
  await timedJournalStep('refresh after save', () => refreshFormalJournal());
  if (location.hash !== captureRoute) return;
  if (existing && document.activeElement === document.body) {
    app.querySelector('[data-action="entry-edit"]')?.focus({ preventScroll: true });
  }
  if (!recordingId) return;
  let entry = state.entries.find(item => item.id === recordingId);
  if (!entry?.recording) {
    const detail = await journalClient.detail(recordingId);
    if (location.hash !== captureRoute) return;
    entry = replaceFormalEntry(detail);
    renderKeepingFocus();
  }
  watchFormalEntry(entry);
}

function importStatus(message) {
  ui.importingMarkdown = message;
  const status = app.querySelector('[data-import-status]');
  if (status) status.textContent = message;
}

async function importMarkdown(input) {
  const files = [...input.files];
  input.value = '';
  if (!files.length || ui.importingMarkdown) return;
  importStatus('正在读取文档和配图…');
  const startRoute = location.href;
  try {
    const { missing, ...document } = await timedJournalStep('prepare files', () =>
      prepareMarkdown(files, chooseImportOption, window.siadaDesktop?.markdownImages));
    if (location.href !== startRoute) return;
    let id;
    if (state.formal) {
      const pending = ui.pendingMarkdownImport;
      const body = pending && pending.document.content === document.content
        && pending.document.images.length === document.images.length
        && pending.document.images.every((image, i) => image === document.images[i])
        ? pending.body : { requestId: crypto.randomUUID(), saveMode: 'raw', content: document.content,
          ...(document.images.length ? { images: document.images } : {}) };
      ui.pendingMarkdownImport = { document, body };
      importStatus(document.images.length ? `正在保存文档和 ${document.images.length} 张配图…` : '正在保存文档…');
      const { entry } = await timedJournalStep('create entry', () =>
        journalClient.create(body, () => importStatus('正在确认保存结果…')));
      id = entry.id;
      replaceFormalEntry(entry);
      startJournalGenerationPoll();
      ui.pendingMarkdownImport = null;
    } else {
      const entry = addEntry(state, { content: document.content, kind: '随记' });
      entry.content = document.content;
      entry.images = document.images;
      id = entry.id;
      if (!persistState(state)) {
        state.entries = state.entries.filter(item => item !== entry);
        throw new Error('浏览器本地存储空间不足，请减少图片或使用正式随手记。');
      }
      enqueueTopicEnrichment(id);
    }
    if (location.href === startRoute) location.hash = href('journal', id);
    const status = '文档已保存';
    notify(missing.length ? `${status}，${missing.length} 个图片引用未能导入：${missing.join('、')}` : status);
  } catch (error) {
    if (error.name !== 'AbortError') notifyError(error.message || '导入失败，请重新选择。');
  } finally {
    importStatus('');
  }
}

function captureForm(entry = null) {
  const notebook = getJournalNotebook(state);
  const pending = ui.deferredCaptureDraft;
  const draft = pending?.id === (entry?.id || '') ? pending.content : savedCaptureDraft(notebook, entry);
  const hasDraft = entry ? pending?.id === entry.id || Object.hasOwn(notebook.drafts, entry.id) : Boolean(draft);
  const saving = ui.captureSaves.has(entry?.id || '');
  const saveLabel = saving ? '正在保存…' : '保存修改';
  if (!entry) {
    const withImages = state.formal;
    const images = withImages ? ui.captureImages : [];
    const imageBusy = saving || ui.readingCaptureImages;
    return journalCaptureForm({
      draft,
      placeholder: `记下此刻的想法或待办${withImages ? '，也可以粘贴图片' : ''}…`,
      status: hasDraft ? '草稿已保留' : JOURNAL_CAPTURE_HINT,
      saving, voice: journalVoice, hasVoice: Boolean(desktop?.voiceInput) && transcriptionAvailable, hasImages: Boolean(images.length),
      disabled: withImages && ui.readingCaptureImages,
      toolbar: captureMarkdownToolbar({
        disabled: withImages && ui.readingCaptureImages,
      }),
      attachments: images.length ? `<div class="journal-images">${images.map((image, index) =>
        `<div class="capture-image-tile">${journalImage(image.url, image.name)}<button class="icon-button capture-image-remove" type="button"
          data-action="capture-image-remove" data-value="${index}" aria-label="移除图片 ${index + 1}"
          ${imageBusy ? 'disabled' : ''}>${icon('close')}</button></div>`,
      ).join('')}</div>` : '',
      attachmentControl: `<span role="status" data-import-status>${esc(ui.importingMarkdown || '')}</span><input type="file" hidden data-input="capture-markdown-file" accept=".md,.zip">
        <input type="file" hidden data-input="capture-markdown-folder" webkitdirectory multiple>
        <button type="button" class="icon-button markdown-import-button" data-action="capture-markdown-add"
          aria-label="导入 Markdown 文档" ${imageBusy ? 'disabled' : ''}>${icon('plus')}
          <span class="capture-tooltip" aria-hidden="true">导入 Markdown 文档</span></button>
        <button type="button" class="icon-button markdown-import-button" data-action="capture-markdown-folder"
          aria-label="导入 Markdown 文件夹" ${imageBusy ? 'disabled' : ''}>${icon('folder')}
          <span class="capture-tooltip" aria-hidden="true">导入文件夹</span></button>` +
        (withImages ? `<input type="file" data-input="capture-images" hidden multiple
        accept="${JOURNAL_IMAGE_TYPES.join(',')}"><button type="button" class="icon-button"
        data-action="capture-image-add" aria-label="上传图片" title="上传图片"
        ${imageBusy ? 'disabled' : ''}>${icon('image')}</button>` : ''),
    });
  }
  const important = Boolean(entry.important);
  const organized = entry.formal && entry.recordType === 'organized';
  return `<form data-form="capture" data-id="${esc(entry.id)}" class="capture-form capture-wide notebook-writing">
    <div class="notebook-paper-meta">
      <label class="${organized ? 'journal-body-label' : 'sr-only'}" for="entry-capture">${organized ? '整理后正文' : '记录内容'}</label>
      <small data-notebook-status>${hasDraft ? '草稿已保留' : '已保存'}</small>
    </div>
    ${captureMarkdownToolbar({ source: true })}
    <textarea id="entry-capture" name="content" rows="6" maxlength="${entry.markdownImport ? 100000 : 32000}" required data-input="capture">
${esc(draft)}</textarea>
    <div class="capture-footer">
      <button type="button" class="importance-button ${important ? 'is-important' : ''}" data-action="capture-important" aria-pressed="${important}">${icon('bookmark')}${important ? '已标重要' : '标为重要'}</button>
      <div class="entry-edit-actions">
        <button class="button button-secondary button-small" type="button" data-action="entry-edit-cancel" data-id="${esc(entry.id)}" ${saving ? 'disabled' : ''}>${icon('close-outline')}取消</button>
        <button class="button button-primary button-small" type="submit" ${saving ? 'disabled' : ''}>${saveLabel}${saving ? '' : icon('check')}</button>
      </div>
    </div>
    <p class="capture-bottom-note">⌘ / Ctrl + Enter 保存</p>
  </form>`;
}

function renderNotebookHistory(entry, expanded = false, showImages = true) {
  if (journalRecord(entry).type !== 'summary') return '';
  const messages = journalHistory(state, entry);
  if (!messages.length) return '';
  return `<details class="notebook-history" ${expanded ? 'open' : ''}><summary>原始聊天记录 · ${messages.length} 条</summary><div>${messages.map((message, index) =>
    `<section class="journal-history-message"><small>${message.role === 'user' ? index === 0 ? '我 · 原始记录' : '我 · 回答或补充' : 'Siada · 提问'}${message.createdAt ? `<time>${formatTime(message.createdAt)}</time>` : ''}</small><p>${esc(message.role === 'user' ? message.text : message.content)}</p>${showImages ? renderRecordingImages(message.images) : ''}</section>`).join('')}</div></details>`;
}

function recordBadge(entry, processing = false) {
  const record = journalRecord(entry);
  return `<span class="record-format record-format-${record.type}">${processing ? '正在整理' : record.label}</span>`;
}

function recordStatus(entry) {
  const status = entry.recording?.status;
  if (entry.recording?.phase === 'tags') {
    return status === 'error'
      ? `<button class="text-button" data-action="journal-retry" data-id="${esc(entry.id)}">原话已保存 · 时间未推断 · 重试</button>`
      : '';
  }
  if (status === 'checking') return '<span class="record-processing">正在整理…</span>';
  if (status === 'error') return `<button class="text-button" data-action="journal-retry" data-id="${esc(entry.id)}">${icon('refresh-outline')}整理未完成 · 重试</button>`;
  if (['awaiting', 'paused'].includes(status)) return `<button class="text-button purple-text" data-action="journal-resume" data-id="${esc(entry.id)}">${icon('sparkles')}继续回答</button>`;
  return '';
}

function applicationGenerationText(status) {
  const labels = { pending: '未生成', generating: '生成中' };
  return Object.hasOwn(labels, status) ? labels[status] : '';
}

function applicationGenerationStatus(entry) {
  if (!entry.formal || entry.pendingRecording) return '';
  const text = applicationGenerationText(entry.applicationGenerationStatus);
  return `<span class="record-processing" data-entry-generation-id="${esc(entry.id)}"${text ? '' : ' hidden'}>${text}</span>`;
}

function startJournalGenerationPoll() {
  journalGenerationSave += 1;
  journalGenerationActive = true;
  syncJournalGenerationPoll();
}

function canPollJournalGeneration() {
  return state?.formal && !loading && !document.hidden && route()[0] === 'journal';
}

function syncJournalGenerationPoll() {
  if (!journalGenerationActive || !canPollJournalGeneration()) {
    clearTimeout(journalGenerationTimer);
    journalGenerationTimer = undefined;
  } else if (journalGenerationTimer === undefined && !journalGenerationRequest) {
    journalGenerationTimer = setTimeout(pollJournalGeneration, JOURNAL_GENERATION_POLL_MS);
  }
}

async function pollJournalGeneration() {
  journalGenerationTimer = undefined;
  if (!journalGenerationActive || !canPollJournalGeneration()) return;
  journalGenerationRequest = true;
  const saveVersion = journalGenerationSave;
  try {
    const ids = new Set([...app.querySelectorAll('[data-entry-generation-id]')]
      .map((badge) => badge.dataset.entryGenerationId));
    const query = new URLSearchParams([...ids].map(id => ['entry_id', id]));
    for (const entry of state.entries) {
      if (ids.has(entry.id) && applicationGenerationText(entry.applicationGenerationStatus)) {
        query.append('pending_entry_id', entry.id);
      }
    }
    const { entries, unfinished, application_references: references = {} } =
      await journalClient.request(`/api/entries/generation-status?${query}`);
    if (saveVersion !== journalGenerationSave || !canPollJournalGeneration()) return;
    if (typeof unfinished !== 'boolean' || !entries) return;
    let viewHasChanged = false;
    const appliedStatuses = new Map();
    const updatedEntries = new Map();
    for (const entry of state.entries) {
      if (!Object.hasOwn(entries, entry.id)) continue;
      const status = entries[entry.id];
      const links = references[entry.id];
      if (status === 'completed' && applicationGenerationText(entry.applicationGenerationStatus) && !Array.isArray(links)) {
        // A list or detail read can discover a pending entry during an in-flight poll.
        viewHasChanged = true;
        continue;
      }
      entry.applicationGenerationStatus = status;
      appliedStatuses.set(entry.id, status);
      if (Array.isArray(links)) {
        entry.applicationReferences = links;
        updatedEntries.set(entry.id, entry);
      }
    }
    for (const badge of app.querySelectorAll('[data-entry-generation-id]')) {
      const id = badge.dataset.entryGenerationId;
      if (!ids.has(id)) viewHasChanged = true;
      if (!appliedStatuses.has(id)) continue;
      const text = applicationGenerationText(appliedStatuses.get(id));
      badge.textContent = text;
      badge.hidden = !text;
    }
    for (const region of app.querySelectorAll('[data-entry-application-links]')) {
      const entry = updatedEntries.get(region.dataset.entryApplicationLinks);
      if (!entry) continue;
      const links = journalApplicationLinks(entry);
      if (region.innerHTML !== links) region.innerHTML = links;
    }
    journalGenerationActive = unfinished || viewHasChanged;
  } catch {
    // Keep the last known statuses and retry while the journal is visible.
  } finally {
    journalGenerationRequest = false;
    syncJournalGenerationPoll();
  }
}

function watchJournalGeneration(entries) {
  if (entries.some((entry) => applicationGenerationText(entry.applicationGenerationStatus))) {
    journalGenerationActive = true;
    syncJournalGenerationPoll();
  }
}

function openJournalHistory(id, trigger) {
  const entry = state.entries.find((item) => item.id === id);
  if (!entry || journalRecord(entry).type !== 'summary') return;
  const title = '这条记录，怎样留下来。';
  const show = entry => openDialog('journal-history', title, `<div class="journal-history-record">${recordBadge(entry)}<p>${esc(journalRecord(entry).content.summary)}</p></div>${renderNotebookHistory(entry, true)}
    <div class="dialog-actions">${recordStatus(entry)}<a class="button button-secondary button-small" href="${href('journal', id)}" target="_blank" rel="noopener">完整记录${icon('upRight')}</a></div>`, true);
  if (!entry.formal) return show(entry);
  return prepareDialog(trigger, () => journalClient.detail(id), show,
    error => openDialog('journal-history', title, `<p role="alert">${esc(error.message)}</p>`));
}

function goalCard(goal) {
  const anchor = goalCardAnchor(goal.id);
  const next = nextAction(state, goal);
  const evidence = goalEvidence(state, goal.id);
  const progress = goalProgress(state, goal);
  return `<article class="goal-card" id="${anchor}" tabindex="-1" aria-labelledby="${anchor}:title">
    <div class="goal-card-top"><span class="goal-symbol">${icon('target')}</span>${goal.category ? `<span class="category-label">${esc(goal.category)}</span>` : ''}<span class="goal-status ${goal.blocker ? 'blocked' : ''}">${goal.blocker ? '需要一点澄清' : goal.status === 'completed' ? '已完成' : goal.status === 'idea' ? '未开始' : '进行中'}</span></div>
    <h3 id="${anchor}:title"><a href="${href('goals', goal.id)}">${esc(goal.title)}</a></h3>
    <p class="goal-why">${esc(goal.why)}</p>
    <div class="goal-stage-label"><span>${goal.status === 'completed' ? '每一步，都留下了痕迹' : '待办进展'}</span><small>${progress.completed} / ${progress.total} 待办</small></div>
    <div class="segmented-progress" aria-label="已完成 ${progress.completed} 个待办，共 ${progress.total} 个">${state.actions.filter((action) => action.goalId === goal.id).map((action) => `<span class="${action.status === 'done' ? 'done' : ''}"></span>`).join('')}</div>
    <div class="goal-task-progress">${progress.total ? `${progress.completed} / ${progress.total} 个关联待办已完成` : '还没有待办事项'}</div><div class="goal-next"><span>下一小步</span><p>${next ? esc(next.title) : goal.status === 'completed' ? '回看成果，留住经验。' : '先留一个具体待办，慢慢往前。'}</p></div>
    <div class="goal-card-footer"><a href="${href('goals', goal.id, 'evidence')}">${icon('file')}${evidence.length} 条进展证据</a><a class="icon-link" href="${href('goals', goal.id)}" aria-label="查看目标：${esc(goal.title)}">${icon('arrow')}</a></div>
  </article>`;
}

function actionRow(action, showGoal = true) {
  const goal = state.goals.find((item) => item.id === action.goalId);
  return `<div class="action-row ${action.status === 'done' ? 'action-done' : ''}">
    <button class="action-check ${action.status === 'done' ? 'checked' : ''}" data-action="toggle-action" data-id="${esc(action.id)}" role="checkbox" aria-checked="${action.status === 'done'}" aria-label="${action.status === 'done' ? '取消完成' : '完成'}：${esc(action.title)}">${action.status === 'done' ? icon('check') : ''}</button>
    <div class="action-row-content"><a href="${href('actions', action.id)}">${esc(action.title)}</a><span>${showGoal && goal ? `${esc(goal.title)} <i>·</i> ` : ''}${action.artifact && action.status !== 'done' ? '<b class="draft-label">草稿待你看</b>' : action.status === 'done' ? `已完成 · ${action.evidenceId ? '有进展证据' : '可补充证据'}` : `${action.hours} 小时 · ${localDate(action.scheduledAt) === localDate() ? '今天' : formatDate(`${action.scheduledAt}T12:00:00`)}`}</span></div>
    ${action.evidenceId ? `<a class="action-open" href="${href('journal', action.evidenceId)}" aria-label="查看进展证据" title="查看进展证据">${icon('file')}</a>` : ''}
    <a class="action-open" href="${href('actions', action.id)}" aria-label="查看行动详情">${icon('arrow')}</a>
  </div>`;
}

function renderGoals() {
  const filters = [['all', '全部'], ['idea', '未开始'], ['active', '进行中'], ['completed', '已完成']];
  const goals = state.goals.filter((goal) => ui.goalFilter === 'all' || goal.status === ui.goalFilter);
  return `${pageHeading('目标')}
    <div class="view-toolbar"><div class="tabs" aria-label="目标筛选">${filters.map(([value, label]) => `<button class="${ui.goalFilter === value ? 'active' : ''}" data-action="goal-filter" data-value="${value}">${label}<span>${state.goals.filter((goal) => value === 'all' || goal.status === value).length}</span></button>`).join('')}</div>
      <div class="view-switch" aria-label="目标展示方式"><button class="${ui.goalView === 'cards' ? 'active' : ''}" data-action="goal-view" data-value="cards" aria-label="卡片视图">${icon('layout')}</button><button class="${ui.goalView === 'path' ? 'active' : ''}" data-action="goal-view" data-value="path" aria-label="路径视图">${icon('list')}</button></div></div>
    ${goals.length ? ui.goalView === 'cards' ? goalDirectoryLayout(goals, `<div class="goal-grid full-goal-grid">${goals.map((goal) => goalCard(goal)).join('')}</div>`) : `<div class="goal-path-list">${goals.map((goal) => `<a href="${href('goals', goal.id)}" class="goal-path-row"><span class="goal-symbol">${icon('target')}</span><div><h3>${esc(goal.title)}</h3><p>${esc(goal.why)}</p></div><div class="path-mini">${state.actions.filter((action) => action.goalId === goal.id).map((action) => {
      return `<span class="${action.status === 'done' ? 'done' : ''}">${action.status === 'done' ? icon('check') : ''}<small>${esc(action.title)}</small></span>`;
    }).join('')}</div>${icon('arrow')}</a>`).join('')}</div>`
      : emptyState('这里还留着一点空间', '从一个你真正在意的想法开始，不必想清所有步骤。', '<a class="button button-primary" href="#journal">记一下</a>')}
    <div class="gentle-note">${icon('leaf')}目标可以调整，也可以暂时搁置。它们是你的方向，不是另一张催促你的清单。</div>`;
}

function renderGoalDetail(id, tab = 'path') {
  const goal = state.goals.find((item) => item.id === id);
  if (!goal) return notFound('这个目标还没有留下来。');
  const goalActions = state.actions.filter((action) => action.goalId === id);
  const completed = goalActions.filter((action) => action.status === 'done').length;
  const evidence = goalEvidence(state, id);
  const related = state.entries.filter((entry) => entry.goalId === id || goal.sourceIds.includes(entry.id)).sort((a, b) => b.occurredAt.localeCompare(a.occurredAt));
  let content;
  if (tab === 'evidence') {
    content = `${sectionHeading('每一次进展，都有依据', `${evidence.length} 条证据，保留了当时的变化和结果。`,
      `<button class="text-button purple-text" data-action="add-evidence" data-id="${esc(id)}">${icon('plus')}补一条进展</button>`)}
      ${evidence.length ? `<div class="evidence-timeline">${evidence.map((entry) => `<div class="evidence-item"><span class="evidence-dot">${icon('check')}</span><div><span class="entry-meta">${formatDate(entry.occurredAt)} · ${formatTime(entry.occurredAt)}</span><h3>${esc(entryTitle(entry))}</h3><p>${esc(entry.content)}</p>${sourceLink(entry.id, '查看完整证据')}</div></div>`).join('')}</div>` : emptyState('第一条进展，等你来留下', '一次决定、一份草稿、一句反馈，都可以成为证据。')}`;
  } else if (tab === 'records') {
    content = `${sectionHeading('从这些记录里，慢慢成形', '原始想法和后来的变化，放在一起看。')}<div class="journal-list">${related.map((entry) => journalCard(entry)).join('')}</div>`;
  } else {
    content = `${goal.blocker ? `<div class="blocker-banner">${icon('info')}<div><strong>这一步有一点卡住</strong><p>${esc(goal.blocker)}</p></div><button class="button button-secondary button-small" data-action="resolve-blocker" data-id="${esc(id)}">先解开它${icon('arrow')}</button></div>` : ''}
      ${sectionHeading('待办事项', `${goalActions.length} 个待办 · ${completed} 个已完成 · ${goalActions.length - completed} 个待完成`, `<button class="text-button purple-text" data-action="add-action" data-id="${esc(id)}">${icon('plus')}添加待办</button>`)}
      <p class="goal-task-caption">勾选后目标进度立即更新。至少有一个待办且全部完成时，目标随之完成。</p>
      <div class="card action-detail-list">${goalActions.map((action) => actionRow(action, false)).join('') || '<p class="quiet-empty">添加一个具体待办，让目标更容易开始。</p>'}</div>
      <section class="goal-recent-evidence">${sectionHeading('最近留下的进展', '', `<a href="${href('goals', id, 'evidence')}" class="text-button">全部证据${icon('arrow')}</a>`)}${evidence.slice(0, 2).map((entry) => `<a class="evidence-preview" href="${href('journal', entry.id)}"><span>${icon('check')}</span><div><strong>${esc(entryTitle(entry))}</strong><p>${formatDate(entry.occurredAt)} · ${esc(entry.source)}</p></div>${icon('upRight')}</a>`).join('') || '<p class="quiet-empty">推进之后，变化会被留在这里。</p>'}</section>`;
  }
  return `${detailBackLink('#goals', '所有目标', icon('left'))}
    <div class="detail-heading"><div class="detail-title-group"><span class="goal-symbol">${icon('target')}</span><div><h1>${esc(goal.title)}</h1><span class="eyebrow">${goal.category ? `${esc(goal.category)} / ` : ''}${goal.status === 'idea' ? '一个未开始的目标' : goal.status === 'completed' ? '已经完成的目标' : '进行中的目标'}</span><p>${esc(goal.why)}</p></div></div><button class="button button-secondary button-small" data-action="edit-goal" data-id="${esc(id)}">${icon('pencil')}调整目标</button></div>
    <div class="detail-grid"><section class="detail-main"><nav class="detail-tabs" aria-label="目标详情">${[['path', '推进路径'], ['evidence', `进展证据 ${evidence.length}`], ['records', `相关记录 ${related.length}`]].map(([key, label]) => `<a href="${href('goals', id, key)}" class="${tab === key ? 'active' : ''}">${label}</a>`).join('')}</nav>${content}</section>
    <aside class="detail-rail"><section class="card origin-card"><div class="rail-title">${icon('quote')}这件事的起点</div><p class="origin-quote">${esc(state.entries.find((entry) => entry.id === goal.sourceIds[0])?.content || goal.why)}</p>${sourceLink(goal.sourceIds[0], '回到最初的记录')}</section>
      <section class="card goal-context-card"><div class="rail-title">${icon('target')}关于这个方向</div><dl><div><dt>开始于</dt><dd>${formatDate(goal.createdAt)}</dd></div><div><dt>待办进展</dt><dd>${completed} / ${goalActions.length}</dd></div><div><dt>留下的证据</dt><dd>${evidence.length} 条</dd></div><div><dt>关联的记录</dt><dd>${related.length} 条</dd></div></dl>
      ${goal.status === 'completed' ? `<span class="completed-goal-label">${icon('check')}每一小步，都走到了这里。</span>` : ''}</section>
      <div class="detail-rail-note">${icon('leaf')}方向可以变。留下变化的理由，就能理解自己为什么走到这里。</div></aside></div>`;
}

function markdown(text) {
  return text.split('\n').map((line) => {
    if (line.startsWith('### ')) return `<h4>${esc(line.slice(4))}</h4>`;
    if (line.startsWith('## ')) return `<h3>${esc(line.slice(3))}</h3>`;
    if (line.startsWith('# ')) return `<h2>${esc(line.slice(2))}</h2>`;
    if (line.startsWith('- ')) return `<p class="markdown-bullet">${esc(line.slice(2))}</p>`;
    return line ? `<p>${esc(line)}</p>` : '<div class="markdown-space"></div>';
  }).join('');
}

function renderAction(id) {
  const action = state.actions.find((item) => item.id === id);
  const goal = state.goals.find((item) => item.id === action?.goalId);
  if (!action || !goal) return notFound('这一步还没有留下来。');
  const working = ui.jobs[id];
  return `${detailBackLink(href('goals', goal.id), goal.title, icon('left'))}
    ${pageHeading(esc(action.title), esc(action.description), `<span class="time-badge">${icon('clock')}约 ${action.hours} 小时</span>`)}
    ${action.status === 'done' ? `<div class="completion-banner">${icon('check')}这一步已完成，目标进度已更新。<div class="completion-links">${action.evidenceId ? sourceLink(action.evidenceId, '查看完成证据') : `<button class="text-button" data-action="complete" data-id="${esc(id)}">补一条证据</button>`}<button class="text-button subtle" data-action="toggle-action" data-id="${esc(id)}">取消完成</button></div></div>` : ''}
    <div class="detail-grid action-page"><div class="detail-main">
      <section class="card action-plan"><span class="eyebrow">一个足够小的推进路径</span><h2>不用想完所有事，先走这几步。</h2><ol class="plan-steps">${action.plan.map((step, index) => `<li><span>${index + 1}</span><p>${esc(step)}</p></li>`).join('')}</ol>
      ${action.status !== 'done' ? `<div class="plan-buttons"><button class="button button-primary" data-action="prepare" data-id="${esc(id)}" ${working ? 'disabled' : ''}>${icon('sparkles')}${working ? '正在准备…' : action.artifact ? '重新准备示例草稿' : '让 Siada 准备一个草稿'}</button><button class="button button-secondary" data-action="toggle-action" data-id="${esc(id)}">我已经完成了${icon('check')}</button>${!action.artifact ? `<button class="text-button purple-text" data-action="complete" data-id="${esc(id)}">完成并留证据</button>` : ''}</div>` : ''}</section>
      ${working ? `<section class="card preparing-card" aria-live="polite"><span class="preparing-spinner">${brandMark()}</span><div><h3>先把你留下的线索放在一起。</h3><p>${['回看这一步相关的记录…', '整理一个可以编辑的小起点…', '把草稿留在这一步里…'][working.step]}</p></div><span class="sample-label">演示流程</span></section>` : ''}
      ${action.artifact ? `<section class="card artifact-card"><div class="artifact-header"><div>${icon('file')}<span><strong>${esc(action.artifact.title)}</strong><small>示例草稿 · 等你来决定下一步</small></span></div><button class="icon-button" data-action="download-artifact" data-id="${esc(id)}" aria-label="下载草稿">${icon('download')}</button></div>
        ${ui.editingArtifact === id ? `<form data-form="artifact" data-id="${esc(id)}"><label class="sr-only" for="artifact-body">编辑草稿</label><textarea id="artifact-body" name="body" class="artifact-editor" maxlength="10000">${esc(action.artifact.body)}</textarea><button class="button button-primary button-small" type="submit">${icon('check')}保存修改</button></form>` : `<div class="draft-preview">${markdown(action.artifact.body)}</div>`}
        <div class="artifact-footer"><span>${action.status === 'done' ? '已经作为这一步的成果保留。' : '看过、调整过，再决定是否完成这一步。'}</span><div>${ui.editingArtifact !== id ? `<button class="button button-secondary button-small" data-action="edit-artifact" data-id="${esc(id)}">${icon('pencil')}编辑草稿</button>` : ''}${action.status !== 'done' ? `<button class="button button-primary button-small" data-action="complete" data-id="${esc(id)}">完成并留证据${icon('check')}</button>` : ''}</div></div></section>` : ''}
    </div><aside class="detail-rail"><section class="card action-source-card"><div class="rail-title">${icon('link')}这一步，从哪里来</div><p class="rail-caption">回到原文，看看它是否贴合你当时的想法。</p>${sources(action.sourceIds, true)}</section><div class="detail-rail-note">${icon('sparkles')}Siada 可以先准备一个起点。是否采纳、怎样调整，仍由你决定。</div></aside></div>`;
}

function applicationReferenceLink(item) {
  const kind = item.application_type;
  if (kind === 'review') {
    const period = REVIEW_PERIODS[item.review_type];
    const dates = item.start_date === item.end_date ? item.start_date : `${item.start_date} 至 ${item.end_date}`;
    return { type: '回顾', title: `${period.label} · ${dates}`, url: `#${reviewHash(item.review_type, item.start_date)}` };
  }
  const { page, type } = {
    goal: { page: 'goals', type: '目标' },
    todo: { page: 'progress', type: '待办' },
    topic: { page: 'topics', type: '笔记本' },
  }[kind];
  return { type, title: item.title, url: href(page, item.application_id) };
}

function journalApplicationLinks(entry, { omitGoal = false } = {}) {
  const references = (entry.applicationReferences || []).filter((item) => !omitGoal || item.application_type !== 'goal');
  const hasRelatedTodos = references.some((item) => item.application_type === 'todo');
  const links = references
    .filter((item) => item.application_type !== 'todo')
    .map((item) => {
      const link = applicationReferenceLink(item);
      if (item.application_type === 'goal' && hasRelatedTodos) {
        link.url = href('goals', item.application_id, `from-record-${entry.id}`);
      }
      return link;
    });
  if (!links.length) return '';
  return `<ul class="journal-application-links" aria-label="关联应用数据">${links.map(({ type, title, url }) =>
    `<li><a href="${esc(url)}">${esc(type === '回顾' ? title : `${type} · ${title}`)}</a></li>`).join('')}</ul>`;
}

function journalApplicationLinksRegion(entry) {
  return `<div data-entry-application-links="${esc(entry.id)}">${journalApplicationLinks(entry)}</div>`;
}

function journalAttachment(entry) {
  const attachment = entry.attachment;
  if (!attachment) return '';
  const url = `/api/entries/${encodeURIComponent(entry.id)}/attachment`;
  let preview = '';
  if (attachment.kind === 'image' && attachment.media_type?.startsWith('image/')) {
    preview = journalImage(url, attachment.name);
  } else if (attachment.kind === 'audio' && attachment.media_type?.startsWith('audio/')) {
    preview = `<audio src="${url}" controls preload="none" aria-label="${esc(attachment.name)}"></audio>`;
  }
  return `<div class="journal-attachment">${preview}<a class="source-link" href="${url}?download=true" download>${icon('download')}下载附件</a></div>`;
}

function isJournalProcessing(entry) {
  return entry.recording?.status === 'checking' && !entry.recording?.paused && entry.recording.phase !== 'tags';
}

function journalCard(entry, { compact = false, time = entry.occurredAt, timeline = false } = {}) {
  const processing = timeline && isJournalProcessing(entry);
  const status = processing ? '' : recordStatus(entry);
  const inlineImages = new Set();
  if (entry.pendingRecording) {
    const body = entry.content || '图片记录';
    const cancel = entry.recording?.id
      ? `<button type="button" class="text-button entry-delete-button" data-action="journal-cancel" data-id="${esc(entry.id)}">${icon('close-outline')}取消整理</button>` : '';
    return `<article data-recording-id="${esc(entry.recording.id)}" class="journal-card">
      <div class="journal-card-meta">${recordBadge(entry, processing)}</div>
      <div class="journal-markdown journal-card-body">${renderJournalMarkdown(body, entry, inlineImages)}</div>
      ${renderRecordingImages(entry.images?.filter(url => !inlineImages.has(url)))}${status || cancel ? `<div class="journal-card-footer"><div class="journal-card-actions">${status}${cancel}</div></div>` : ''}
    </article>`;
  }
  const goal = !state.formal && state.goals.find((item) => item.id === entry.goalId);
  const record = journalRecord(entry);
  const edit = state.formal ? `<button type="button" class="text-button" data-action="entry-edit" data-id="${esc(entry.id)}">${icon('edit-outline')}编辑</button>` : '';
  const body = record.content.summary;
  const expandable = body.length > 280 || (body.match(/\n/g) || []).length > 5;
  const content = renderJournalMarkdown(body, entry, inlineImages);
  const text = timeline ? timelineNote(entry.id, content) : `<div class="journal-markdown journal-card-body${expandable ? ' desktop-note-excerpt' : ''}">${content}</div>
    ${expandable ? `<details class="desktop-note-details" ${ui.expandedJournalCards.has(entry.id) ? 'open' : ''}>
      <summary><span>展开全文</span><span>收起全文</span></summary>
      <div class="journal-markdown journal-card-body">${content}</div></details>` : ''}`;
  const actions = `<button class="importance-button ${entry.important ? 'is-important' : ''}" data-action="entry-important" data-id="${esc(entry.id)}" aria-pressed="${Boolean(entry.important)}">${icon('bookmark')}${entry.important ? '已标重要' : '标为重要'}</button>${edit}${state.formal ? `<button type="button" class="text-button entry-delete-button" data-action="entry-delete" data-id="${esc(entry.id)}" aria-label="删除这条记录">${icon('trash-outline')}删除</button>` : ''}`;
  const importantLabel = entry.important ? '已标为重要' : '标为重要';
  const timelineActions = `<button type="button" class="icon-button fg-tip ${entry.important ? 'is-important' : ''}" data-action="entry-important" data-id="${esc(entry.id)}" aria-label="${importantLabel}" aria-pressed="${Boolean(entry.important)}">${icon('bookmark')}<span class="capture-tooltip" aria-hidden="true">${importantLabel}</span></button>${state.formal ? `<button type="button" class="icon-button fg-tip" data-action="entry-edit" data-id="${esc(entry.id)}" aria-label="编辑这条记录">${icon('edit-outline')}<span class="capture-tooltip" aria-hidden="true">编辑</span></button><button type="button" class="icon-button fg-tip entry-delete-button" data-action="entry-delete" data-id="${esc(entry.id)}" aria-label="删除这条记录">${icon('trash-outline')}<span class="capture-tooltip" aria-hidden="true">删除</span></button>` : ''}`;
  return `<article data-entry-id="${esc(entry.id)}" class="journal-card journal-link-card tone-${{ 创作: 'lavender', 工作: 'blue', 成长: 'peach', 生活: 'sage' }[entry.category] || 'lavender'} ${compact ? 'compact' : ''} ${entry.important ? 'journal-important' : ''}">
    <div class="journal-card-meta">${timeline ? '' : `<time>${formatTime(time)}</time>`}${recordBadge(entry)}${applicationGenerationStatus(entry)}${entry.kind === '随记' ? '' : `<span class="entry-kind">${icon(entry.kind === '进展' ? 'check' : entry.kind === '决定' ? 'target' : entry.kind === '灵感' ? 'sparkles' : 'pencil')}${esc(entry.kind)}</span>`}${timeline ? `<div class="journal-card-actions">${timelineActions}</div><a class="sr-only card-open-link" href="${href('journal', entry.id)}" data-card-link aria-label="打开完整记录">打开完整记录</a>` : `<a class="icon-link" href="${href('journal', entry.id)}" data-card-link aria-label="打开完整记录">${icon('upRight')}</a>`}</div>
    ${record.type === 'summary' ? `<div class="journal-summary">
      ${text}
      <button type="button" class="journal-history-button" data-action="journal-history" data-id="${esc(entry.id)}">查看历史会话${icon('chevron', 'tiny')}</button>
    </div>` : text}
    ${journalAttachment(entry)}
    ${renderRecordingImages(entry.images?.filter(url => !inlineImages.has(url)))}
    ${entry.whyImportant ? `<div class="journal-meaning"><span>我想记住</span><p>${esc(entry.whyImportant)}</p></div>` : ''}
    <div class="journal-card-footer">
      <div class="journal-card-context">
        ${state.formal ? journalApplicationLinksRegion(entry) : ''}
        ${goal ? `<a class="linked-goal" href="${href('goals', goal.id)}">${icon('target')}${esc(goal.title)}</a>` : ''}
        <div class="entry-tags">${(entry.derived?.tags || []).map((tag) => `<button data-action="journal-topic" data-value="${esc(tag)}"># ${esc(tag)}</button>`).join('')}${!entry.derived && !processing ? '<span class="organizing-label">已记录 · 线索稍后整理</span>' : ''}</div>
      </div>
      ${status || !timeline ? `<div class="journal-card-actions">${status}${timeline ? '' : actions}</div>` : ''}
    </div>
  </article>`;
}

function filteredEntries() {
  // The server returns unfinished recordings separately from paginated entries.
  const showPending = state.formal && ui.journalOffset === 0
    && !['summarized', 'unlinked', 'important'].includes(ui.journalType);
  return state.entries.filter((entry) =>
    (entry.pendingRecording
      ? showPending && (!ui.journalSearch || entry.whyImportant.includes(ui.journalSearch)
        || entry.recording.messages.some((message) => message.role === 'user' && message.text.includes(ui.journalSearch)))
      : !state.formal || ui.journalVisibleIds?.has(entry.id))
    && (ui.journalCategory === '全部' || entry.category === ui.journalCategory || entry.kind === ui.journalCategory)
    && (ui.journalType !== 'important' || entry.important)
    && (!ui.journalTopic || entry.derived?.tags?.includes(ui.journalTopic))
    && (!ui.journalRange || inRange(entry.recordedAt, ui.journalRange))
    && (!ui.journalDay || localDate(entry.recordedAt) === ui.journalDay))
    .sort((a, b) => (b.recordedAt || '').localeCompare(a.recordedAt || ''));
}

function journalTimeline() {
  const entries = filteredEntries();
  const groups = Object.groupBy(entries, (entry) => localDate(entry.recordedAt));
  const topicEntries = ui.journalTopic ? state.entries.filter((entry) => entry.derived?.tags?.includes(ui.journalTopic))
    .sort((a, b) => a.recordedAt.localeCompare(b.recordedAt)) : [];
  const first = topicEntries[0];
  const latest = topicEntries.at(-1);
  return `${ui.journalDay || ui.journalTopic || ui.journalRange ? `<div class="active-filter">${icon(ui.journalDay || ui.journalRange ? 'calendar' : 'link')}${esc(ui.journalRange?.title || (ui.journalDay ? formatDate(`${ui.journalDay}T12:00:00`) : `# ${ui.journalTopic}`))}<button data-action="clear-journal" aria-label="清除筛选">${icon('close')}</button></div>` : ''}
    ${topicEntries.length > 1 ? `<section class="card topic-context"><span class="eyebrow">把不同日子的经历放在一起</span><h3>${esc(ui.journalTopic)}</h3><div class="topic-comparison"><div><span>较早的一次 · ${formatDate(first.recordedAt)}</span><p>${esc(first.content)}</p>${sourceLink(first.id, '查看当时记录')}</div><div><span>最近的一次 · ${formatDate(latest.recordedAt)}</span><p>${esc(latest.content)}</p>${sourceLink(latest.id, '查看最近记录')}</div></div><p class="topic-context-note">这里保留的是你的经历。怎样理解其中的变化，可以在回顾中继续校准。</p></section>` : ''}
    ${entries.length ? Object.entries(groups).map(([date, items]) => {
      const dateTime = date ? `${date}T12:00:00` : '';
      const weekday = date && new Intl.DateTimeFormat('zh-CN', { weekday: 'long' }).format(new Date(dateTime));
      return `<details class="timeline-group" data-journal-day="${esc(date)}"${ui.collapsedJournalDays.has(date) ? '' : ' open'}>
        <summary class="timeline-date">
          <span class="timeline-day-label">${formatDate(dateTime)}</span>
          ${icon('chevron', 'timeline-chevron')}
          <span>${weekday ? `${weekday} · ` : ''}${items.length} 条</span>
        </summary>
        <ol class="journal-list">${items.map((entry) => `<li class="journal-timeline-row">
          <time class="journal-timeline-time"${entry.recordedAt ? ` datetime="${esc(entry.recordedAt)}"` : ''}>${formatTime(entry.recordedAt)}</time>
          <span class="journal-timeline-marker${isJournalProcessing(entry) ? ' is-processing' : ''}" aria-hidden="true"></span>
          ${journalCard(entry, { timeline: true })}
        </li>`).join('')}</ol>
      </details>`;
    }).join('')
      : ui.journalType || ui.journalSearch || ui.journalDay || ui.journalTopic
        ? emptyState('没有符合条件的记录', '可以调整筛选条件或搜索词。',
          `<div class="dialog-actions">${ui.journalSearch ? '<button class="button button-secondary" data-action="clear-search">清除搜索</button>' : ''}${ui.journalType || ui.journalDay || ui.journalTopic ? '<button class="button button-secondary" data-action="clear-journal">清除筛选</button>' : ''}</div>`)
        : ui.journalRange ? emptyState('这段时间还没有记录', '可以换个时间看看。', '<button class="button button-secondary" data-action="clear-journal">查看全部记录</button>')
        : emptyState('从今天的第一条记录开始', '在上方写下一句话、一个灵感，或者今天发生的事。')}`;
}

const calendarDaysByMonth = new Map();
const calendarRequests = new Map();

function journalCalendarMonth() {
  return ui.calendarMonth || localDate().slice(0, 7);
}

function journalCalendarActiveDay() {
  return ui.journalDay || ui.journalScrollDay || localDate();
}

function journalCalendarGrid(monthKey) {
  let days = calendarDaysByMonth.get(monthKey);
  if (!state.formal) {
    days = {};
    for (const entry of state.entries) {
      const date = localDate(entry.recordedAt);
      if (date.startsWith(monthKey) && !entry.pendingRecording) days[date] = (days[date] || 0) + 1;
    }
  }
  const activeDay = journalCalendarActiveDay();
  const today = localDate();
  return calendarGrid(monthKey, (date, day) => {
    const total = days?.[date] || 0;
    const heat = total >= 10 ? 4 : total >= 5 ? 3 : total >= 2 ? 2 : total;
    const label = `${date}${date === today ? '，今天' : ''}，${days ? `${total} 条随手记` : '随手记数量暂不可用'}`;
    return `<button type="button" class="calendar-day${date === today ? ' today' : ''}" data-action="journal-day" data-value="${date}"${heat ? ` data-heat="${heat}"` : ''} title="${label}" aria-label="${label}" aria-pressed="${ui.journalDay === date}"${date === activeDay ? ' aria-current="date"' : ''}>${day}</button>`;
  });
}

function miniCalendar() {
  const monthKey = journalCalendarMonth();
  return calendarView(monthKey, journalCalendarGrid(monthKey));
}

function updateJournalCalendar({ countsChanged = false } = {}) {
  const monthKey = journalCalendarMonth();
  const activeDay = journalCalendarActiveDay();
  for (const calendar of app.querySelectorAll('.journal-home .calendar-card')) {
    const grid = calendar.querySelector('.calendar-grid');
    if (grid.dataset.month !== monthKey || countsChanged) {
      const focusedDay = grid.contains(document.activeElement) && document.activeElement.dataset.value;
      calendar.querySelector('.calendar-header strong').textContent = calendarTitle(monthKey);
      grid.dataset.month = monthKey;
      grid.innerHTML = journalCalendarGrid(monthKey);
      if (focusedDay) grid.querySelector(`[data-value="${CSS.escape(focusedDay)}"]`)?.focus({ preventScroll: true });
    } else {
      const current = grid.querySelector('[aria-current]');
      if (current?.dataset.value === activeDay) continue;
      current?.removeAttribute('aria-current');
      grid.querySelector(`[data-value="${CSS.escape(activeDay)}"]`)?.setAttribute('aria-current', 'date');
    }
  }
}

function loadJournalCalendar(monthKey, { refresh = false } = {}) {
  if (!state.formal) return;
  if (!refresh && calendarRequests.has(monthKey)) return calendarRequests.get(monthKey);
  const request = journalClient.request(`/api/entries/calendar?month=${monthKey}&time_field=create_time`)
    .then(({ days }) => {
      if (calendarRequests.get(monthKey) !== request) return;
      calendarDaysByMonth.set(monthKey, days);
      if (journalCalendarMonth() === monthKey) updateJournalCalendar({ countsChanged: true });
    }).finally(() => {
      if (calendarRequests.get(monthKey) === request) calendarRequests.delete(monthKey);
    });
  calendarRequests.set(monthKey, request);
  return request;
}

function displayJournalCalendarMonth(monthKey) {
  const changed = journalCalendarMonth() !== monthKey;
  ui.calendarMonth = monthKey;
  updateJournalCalendar();
  if (!changed && calendarDaysByMonth.has(monthKey)) return;
  void loadJournalCalendar(monthKey)?.catch((error) => {
    if (journalCalendarMonth() === monthKey && app.querySelector('.journal-home')) notifyError(error.message);
  });
}

let journalScrollFrame = 0;
function trackJournalScroll(list) {
  cancelAnimationFrame(journalScrollFrame);
  journalScrollFrame = requestAnimationFrame(() => {
    if (!list.isConnected || ui.journalDay) return;
    const groups = [...list.querySelectorAll('[data-journal-day]:not([data-journal-day=""])')];
    const first = groups[0];
    if (!first) {
      ui.journalScrollDay = '';
      updateJournalCalendar();
      return;
    }
    const stickyTop = parseFloat(getComputedStyle(first.firstElementChild).insetBlockStart) || 0;
    const readingLine = list.getBoundingClientRect().top + stickyTop + 1;
    const atEnd = list.scrollTop > 0 && list.scrollHeight - list.clientHeight - list.scrollTop <= 1;
    // Day groups are ordered by their position even when their headers are sticky.
    const active = atEnd ? groups.at(-1)
      : groups.findLast((group) => group.getBoundingClientRect().top <= readingLine) || first;
    const day = active.dataset.journalDay;
    if (ui.journalScrollDay === day && journalCalendarMonth() === day.slice(0, 7)) return;
    ui.journalScrollDay = day;
    displayJournalCalendarMonth(day.slice(0, 7));
  });
}

function journalCount() {
  const count = state.formal ? ui.journalTotal : state.entries.length;
  return `共 ${count} 条记录`;
}

function journalResults() {
  const currentPage = Math.floor(ui.journalOffset / JOURNAL_PAGE_SIZE) + 1;
  const totalPages = Math.ceil(ui.journalTotal / JOURNAL_PAGE_SIZE);
  return `<div id="journal-timeline">${journalTimeline()}</div>
      ${state.formal && totalPages > 1 ? `<div class="dialog-actions"><button class="text-button" data-action="journal-page" data-value="-1" ${ui.journalOffset === 0 ? 'disabled' : ''}>${icon('chevron-left-outline')}上一页</button><span>第 ${currentPage} 页 / 共 ${totalPages} 页</span><button class="text-button" data-action="journal-page" data-value="1" ${ui.journalOffset + JOURNAL_PAGE_SIZE >= ui.journalTotal ? 'disabled' : ''}>下一页${icon('chevron-right-outline')}</button></div>` : ''}`;
}

function renderJournal() {
  const noteTypes = [['', '全部笔记']];
  if (state.formal) noteTypes.push(['summarized', '模型已总结'], ['unlinked', '未被引用']);
  noteTypes.push(['important', '重要记录']);
  const activeType = noteTypes.find(([value]) => value && value === ui.journalType)?.[1];
  const filter = `<div class="journal-type-controls">
          <button type="button" class="journal-type" data-input="journal-type" popovertarget="journal-type-menu"
            aria-label="${activeType ? `笔记类型：${activeType}` : '筛选笔记类型'}" title="${activeType ? `笔记类型：${activeType}` : '筛选笔记类型'}">${icon('filter')}</button>
          <div id="journal-type-menu" class="journal-type-menu" popover role="group" aria-label="笔记类型">
            ${noteTypes.map(([value, label]) => `<button type="button" data-action="journal-type" data-value="${value}"
              aria-pressed="${ui.journalType === value}" ${ui.journalType === value ? 'autofocus' : ''}>
              ${label}${ui.journalType === value ? icon('check') : ''}
            </button>`).join('')}
          </div>
        </div>`;
  const search = `<div class="journal-search-controls">
        ${state.formal ? listSearchBox('journal-search', '搜索笔记', ui.journalSearch, '搜索随手记…') : ''}
        ${filter}
      </div>`;
  const visible = localStorage.getItem('journal-sidebar-visible') === 'true';
  const toggle = `<button type="button" class="icon-button journal-sidebar-toggle" data-action="journal-sidebar"
    aria-expanded="${visible}" aria-controls="journal-sidebar" aria-label="${visible ? '折叠' : '展开'}随手记侧栏" title="${visible ? '折叠' : '展开'}随手记侧栏">${icon(visible ? 'sidebarOpen' : 'sidebar')}</button>`;
  return `<div class="journal-home">
    <aside class="journal-sidebar" id="journal-sidebar" aria-label="随手记侧栏" data-expanded="${visible}">
      ${search}<div class="journal-rail">${renderJournalRail()}</div></aside>
    <header class="journal-controls">
      <div class="journal-title"><h1>随手记</h1><span class="journal-count">${journalCount()}</span></div>
      ${toggle}
    </header>
    ${state.formal ? '' : `<div class="journal-demo-categories"><div class="filter-pills">${['全部', '创作', '工作', '成长', '生活', '进展'].map((category) => `<button class="${ui.journalCategory === category ? 'active' : ''}" data-action="journal-filter" data-value="${category}">${category}</button>`).join('')}</div></div>`}
    <div class="journal-grid">${renderJournalGrid()}</div></div>`;
}

function renderJournalRail() {
  const calendar = `<section class="card calendar-card" aria-label="记录日历">${miniCalendar()}</section>`;
  if (state.formal) {
    return `${calendar}${productionClient.topicRail(ui.journalDay)}`;
  }
  const topicCounts = new Map();
  state.entries.forEach((entry) => (entry.derived?.tags || []).forEach((tag) => topicCounts.set(tag, (topicCounts.get(tag) || 0) + 1)));
  const topics = [...topicCounts].sort((a, b) => b[1] - a[1]).slice(0, 10);
  return `${calendar}<section class="card topics-card"><h3>最近在想的事</h3><div class="journal-topic-list">${topics.map(([topic]) => `<button class="topic-rail-link" type="button" data-action="journal-topic" data-value="${esc(topic)}" aria-pressed="${ui.journalTopic === topic}">${esc(topic)}</button>`).join('')}</div></section>`;
}

function renderJournalGrid() {
  const listKey = JSON.stringify([ui.journalOffset, ui.journalSearch, ui.journalType,
    ui.journalDay, ui.journalTopic, ui.journalCategory, ui.journalRange]);
  return `<section class="notebook-index" tabindex="0" aria-label="笔记列表" data-list-key="${esc(listKey)}">
      <section class="journal-composer" aria-label="新建记录">${captureForm()}</section>
      <div class="journal-results">${journalResults()}</div>
    </section>`;
}

function renderJournalMarkdown(source, entry, inlineImages) {
  return renderMarkdown(source, (url, text, label = esc(text)) => {
    if (/^#journal\/\d+$/.test(url)) return `<a href="${esc(url)}">${label}</a>`;
    if (/^https?:\/\//i.test(url)) {
      return `<a href="${esc(url)}" target="_blank" rel="noopener noreferrer">${label}</a>`;
    }
    return label;
  }, { headingOffset: 1, journal: true, renderImage: entry && ((ref, alt) => {
    const refs = entry.markdownImport?.imageRefs;
    const index = refs && Object.hasOwn(refs, ref) ? refs[ref] : /^attachment:(0|[1-9]\d*)$/.exec(ref)?.[1];
    const url = index != null && entry.images?.[index];
    if (url) {
      inlineImages?.add(url);
      return journalImage(url, alt, 'journal-inline-image');
    }
    if (/^https?:\/\//i.test(ref)) return `<a href="${esc(ref)}" target="_blank" rel="noopener noreferrer">${esc(alt || ref)}</a>`;
    return esc(alt || ref);
  }) });
}

function renderEntry(id) {
  const back = `<div class="detail-page-toolbar">${detailBackLink('#journal', '返回随手记')}</div>`;
  const entry = state.entries.find((item) => item.id === id);
  if (state.formal && ui.entryLoad?.id === id) {
    if (entry) {
      const rendered = new Set();
      const body = renderJournalMarkdown(journalBody(entry), entry, rendered);
      const status = ui.entryLoad.status === 'error'
        ? `${esc(ui.entryLoad.message)} <button class="button button-secondary" data-action="entry-reload">重试</button>`
        : '正在读取完整详情…';
      return `${back}<article class="card"><div class="journal-markdown">${body}</div>${renderRecordingImages(entry.images?.filter(url => !rendered.has(url)))}<p role="status">${status}</p></article>`;
    }
    if (ui.entryLoad.status === 'loading') {
      return `${back}<section class="card" role="status" aria-busy="true"><h1>正在打开完整记录。</h1></section>`;
    }
    if (ui.entryLoad.status === 'error') {
      return `${back}<section class="card" role="status"><h1>暂时无法打开这条记录。</h1><p>${esc(ui.entryLoad.message)}</p><button class="button button-secondary" data-action="entry-reload" data-id="${esc(id)}">重新加载</button></section>`;
    }
  }
  if (state.formal && !entry) {
    return `${back}<section class="card" role="status" aria-busy="true"><h1>正在打开完整记录。</h1></section>`;
  }
  if (!entry) return notFound('这段记录还没有留下来。');
  const inlineImages = new Set();
  if (entry.formal && entry.pendingRecording) {
    return `${back}<section class="card"><h1>正在整理的随手记</h1><div class="journal-markdown">${renderJournalMarkdown(entry.content || '图片记录', entry, inlineImages)}</div>${renderRecordingImages(entry.images?.filter(url => !inlineImages.has(url)))}<div class="dialog-actions">${recordStatus(entry)}<button type="button" class="text-button entry-delete-button" data-action="journal-cancel" data-id="${esc(entry.id)}">${icon('close-outline')}取消整理</button></div></section>`;
  }
  const goals = state.goals.filter((goal) => goal.id === entry.goalId || goal.sourceIds.includes(id));
  const actions = state.actions.filter((action) => action.sourceIds.includes(id) || action.evidenceId === id);
  const related = state.entries.filter((item) => item.id !== id && (item.derived?.tags || [])
    .some((tag) => entry.derived?.tags?.includes(tag))).sort((a, b) => (b.occurredAt || '').localeCompare(a.occurredAt || '')).slice(0, 3);
  const editing = ui.editingEntry === id;
  const organized = entry.formal && entry.recordType === 'organized';
  return `${back}${pageHeading(esc(entryTitle(entry)), `${formatDate(entry.recordedAt, { year: 'numeric', weekday: 'long' })} · ${formatTime(entry.recordedAt)}`,
    `<button class="button button-secondary button-small ${entry.important ? 'is-important' : ''}" data-action="entry-important" data-id="${esc(id)}" aria-pressed="${Boolean(entry.important)}">${icon('bookmark')}${entry.important ? '已标重要' : '标为重要'}</button>`)}
    <div${state.formal ? '' : ' class="detail-grid"'}><div class="detail-main"><article class="card journal-record-detail">
      <div class="journal-record-header"><div class="journal-record-labels">${recordBadge(entry)}${applicationGenerationStatus(entry)}</div>${editing ? '' : `<div class="journal-record-actions">
        <button type="button" class="text-button" data-action="entry-edit" data-id="${esc(id)}">${icon('pencil')}编辑</button>
        ${state.formal ? `<button type="button" class="text-button entry-delete-button" data-action="entry-delete" data-id="${esc(id)}">${icon('trash-outline')}删除</button>` : ''}
      </div>`}</div>
      ${editing ? captureForm(entry) : entry.markdownImport ? `<h2 class="journal-body-label">导入原文</h2>
        <div class="journal-markdown">${renderJournalMarkdown(entry.markdownImport.content, entry)}</div>
        ${organized || entry.content !== entry.markdownImport.content ? `<details><summary>查看当前记录正文</summary>
          <div class="journal-markdown">${renderJournalMarkdown(entry.content)}</div></details>` : ''}` : `${organized ? '<h2 class="journal-body-label">整理后正文</h2>' : ''}
        <div class="journal-markdown">${renderJournalMarkdown(journalBody(entry), entry, inlineImages)}</div>`}
      ${journalAttachment(entry)}
      ${entry.markdownImport ? '' : renderRecordingImages(entry.images?.filter(url => !inlineImages.has(url)))}
      ${state.formal ? journalApplicationLinksRegion(entry) : ''}${recordStatus(entry)}${entry.conversationRef ? `<a class="source-link conversation-origin" href="${href('talk', entry.conversationRef.sessionId, entry.conversationRef.messageId)}">${icon('chat')}回到这段对话${icon('upRight')}</a>` : ''}
      ${renderNotebookHistory(entry, !entry.markdownImport && !(organized && editing), !entry.images?.length)}</article>
      ${entry.derived?.summary ? `<section class="card derived-detail"><div class="rail-title">${icon('sparkles')}整理后的线索</div><p>${esc(entry.derived.summary)}</p><div class="entry-tags">${entry.derived.tags.map((tag) => `<span># ${esc(tag)}</span>`).join('')}</div></section>` : ''}
      ${related.length ? `<section class="entry-related">${sectionHeading('这些经历，也许可以一起看', '沿着同一个主题，回到不同日子的自己。')}${related.map((item) => `<a class="related-entry-link" href="${href('journal', item.id)}"><span>${formatDate(item.recordedAt)}</span><h3>${esc(entryTitle(item))}</h3>${icon('upRight')}</a>`).join('')}</section>` : ''}
      ${goals.length || actions.length ? `<section class="entry-continuations">${sectionHeading('与这条记录有关的行动')}${goals.map((goal) => `<a class="continuation-row" href="${href('goals', goal.id)}"><span class="goal-symbol">${icon('target')}</span><div><small>目标</small><h3>${esc(goal.title)}</h3></div>${icon('arrow')}</a>`).join('')}${actions.map((action) => `<a class="continuation-row" href="${href('actions', action.id)}"><span class="continuation-icon">${icon(action.status === 'done' ? 'check' : 'arrow')}</span><div><small>${action.evidenceId === id ? '这一步的完成证据' : '这条记录支持的行动'}</small><h3>${esc(action.title)}</h3></div>${icon('arrow')}</a>`).join('')}</section>` : ''}</div>
      ${state.formal ? '' : `<aside class="detail-rail"><section class="card"><div class="rail-title">${icon('reviews')}把经历，放进回顾</div><p class="rail-caption">标记重要后，这条记录会出现在它发生那一天、那一周和那个月的回顾里。</p><button class="button button-secondary button-small full-width" data-action="entry-review" data-id="${esc(id)}">回看当时这一周${icon('arrow')}</button></section></aside>`}</div>`;
}

function reviewData() {
  return buildReview(state, ui.reviewPeriod, ui.reviewOffset);
}

function reviewActivity(range, entries) {
  const days = [];
  for (let day = range.start; day <= range.end; day = shiftDay(`${day}T12:00:00`, 1)) {
    days.push({ day, count: entries.filter((entry) => localDate(entry.occurredAt) === day).length });
  }
  const monthly = range.key.startsWith('monthly:');
  const blanks = monthly ? (new Date(`${range.start}T12:00:00`).getDay() + 6) % 7 : 0;
  return `<div class="review-activity ${monthly ? 'activity-month' : ''}">${'<span></span>'.repeat(blanks)}${days.map(({ day, count }) => `<button data-action="journal-day" data-value="${day}" aria-label="${day}，${count} 条记录" title="${formatDate(`${day}T12:00:00`)} · ${count} 条记录"><span class="activity-cell ${count ? `level-${Math.min(count, 3)}` : ''}">${monthly ? Number(day.slice(-2)) : count || '·'}</span><small>${monthly ? '' : new Intl.DateTimeFormat('zh-CN', { weekday: 'narrow' }).format(new Date(`${day}T12:00:00`))}</small></button>`).join('')}</div>`;
}

function contentFailure() {
  return `<div class="card content-error" role="status"><h3>这段内容暂时无法读取。</h3><p>请重新加载，或回到原始记录查看。</p><button class="text-button" data-action="retry-data">重新加载${icon('reset')}</button></div>`;
}

function reviewStats(review) {
  const { entries, completed, goals, range } = review;
  return `<details class="card review-stats"><summary><span>${icon('reviews')}本期统计与行动清单</span><small>${entries.length} 条记录 · ${completed.length} 个已完成行动</small>${icon('down')}</summary><div class="review-stats-body">
    <div class="review-metrics"><div><strong>${entries.length}<span>条</span></strong><p>留下的记录</p></div><div><strong>${completed.length}<span>个</span></strong><p>已完成行动</p></div><div><strong>${goals.length}<span>个</span></strong><p>有线索的目标</p></div></div>
    <div class="review-stats-grid"><section><div class="rail-title">${icon('calendar')}回到当时的记录</div>${reviewActivity(range, entries)}<p class="activity-caption">点击日期查看原始记录。</p></section><section><div class="rail-title">${icon('check')}本期完成的行动</div><div class="review-action-list">${completed.map((action) => `<a href="${href('actions', action.id)}">${icon('check')}<span>${esc(action.title)}</span>${icon('arrow')}</a>`).join('') || '<p class="quiet-empty">这一期没有勾选完成的行动。</p>'}</div></section></div>
    ${goals.length ? `<div class="review-goal-links">${goals.map((goal) => `<a href="${href('goals', goal.id)}">${icon('target')}${esc(goal.title)}${icon('arrow')}</a>`).join('')}</div>` : ''}
  </div></details>`;
}

function renderReviews() {
  const review = reviewData();
  const { range, items } = review;
  const config = REVIEW_PERIODS[ui.reviewPeriod];
  const selected = ui.reviewExpanded ? items : items.slice(0, 4);
  const topics = [...new Set(items.map((item) => item.topic).filter(Boolean))];
  return `${pageHeading('回顾', '',
    `<button class="button button-secondary button-small" data-action="download-review">${icon('download')}保存回顾</button>`)}
    <div class="review-toolbar"><div class="period-switch" aria-label="回顾周期">${Object.entries(REVIEW_PERIODS).map(([value, period]) => `<button class="${ui.reviewPeriod === value ? 'active' : ''}" data-action="review-period" data-value="${value}" aria-pressed="${ui.reviewPeriod === value}">${period.label}</button>`).join('')}</div>
      <div class="review-date"><button class="icon-button" data-action="review-prev" aria-label="上一期">${icon('left')}</button><strong>${range.title}</strong><button class="icon-button" data-action="review-next" aria-label="下一期" ${ui.reviewOffset >= 0 ? 'disabled' : ''}>${icon('chevron')}</button>${ui.reviewOffset ? '<button class="text-button purple-text" data-action="review-now">回到本期</button>' : ''}</div></div>
    <div class="review-grid"><div class="review-main">
      <div class="review-opening"><span class="eyebrow">${config.eyebrow}</span><p>${config.title}</p></div>
      ${review.content ? `<article class="card review-prose">${renderProse(review.content, items.flatMap((item) => item.sourceIds))}
        <button class="text-button" data-action="review-correct" data-range="${esc(range.key)}">按我的理解调整${icon('pencil')}</button></article>
        <details class="card"><summary>原文依据</summary>${sources([...new Set(items.flatMap((item) => item.sourceIds))])}</details>`
        : emptyState('这一期，有什么值得记住？', '可以回到记录查看经历。', '<button class="button button-secondary" data-action="review-journal">看看本期记录</button>')}
      ${reviewStats(review)}
    </div><aside class="review-rail">
      ${topics.length ? `<section class="card review-topics-card"><div class="rail-title">${icon('link')}沿着主题，回看自己</div><div class="review-topic-links">${topics.map((topic) => `<button data-action="review-topic" data-value="${esc(topic)}"><span>${esc(topic)}</span>${icon('arrow')}</button>`).join('')}</div></section>` : ''}
      <div class="review-rail-note">${icon('quote')}一次失败，一个新问题，<br />或生活里真实的感受，<br />都可以成为有用的回顾。</div>
    </aside></div>`;
}

function renderReviewDetail(id, key) {
  const range = reviewRangeFromKey(key);
  if (!range) return notFound('这条回顾暂时找不到。');
  const review = buildReview(state, range.key.split(':')[0], 0, range);
  if (id === 'edit') {
    if (ui.contentEditor?.key !== key) ui.contentEditor = { key, content: review.content };
    return `${detailBackLink('#reviews', '返回回顾')}<h1>按我的理解调整</h1>
      <form data-form="content-edit" class="form-stack card"><label>回顾正文<textarea name="content" rows="20" required>${esc(ui.contentEditor.content)}</textarea></label>
      <p class="editor-error" role="alert" hidden></p><button type="submit" class="button button-primary">保存</button></form>`;
  }
  const config = REVIEW_PERIODS[range.key.split(':')[0]];
  const sourceIds = [...new Set(review.items.flatMap((item) => item.sourceIds))];
  return `${detailBackLink('#reviews', '返回回顾', icon('left'))}
    ${pageHeading(`${config.label} · ${esc(range.title)}`)}
    <article class="card review-prose">${renderProse(review.content, sourceIds)}
      <button class="text-button" data-action="review-correct" data-range="${esc(key)}">按我的理解调整</button></article>
    <section>${sources(sourceIds)}</section>${reviewStats(review)}`;
}

function notFound(message) {
  return `${pageHeading('这条线索，暂时找不到了', esc(message))}<a class="button button-primary" href="#journal">回到随手记</a>`;
}

function render() {
  if (!state || loading) return;
  const composition = ui.captureComposition || ui.conversationComposition;
  if (composition?.route === location.hash) {
    // Replacing the focused editor would commit or cancel its native IME text.
    composition.renderPending = true;
    return false;
  }
  const visit = workspaceHistory.current();
  const sameVisit = renderedWorkspaceVisit === visit;
  const position = sameVisit && !workspaceRestore ? captureWorkspacePosition(app) : null;
  const historyAction = document.activeElement?.closest('.workspace-history button')?.dataset.action;
  for (const details of app.querySelectorAll('.desktop-note-details')) {
    const id = details.closest('[data-entry-id]').dataset.entryId;
    if (details.open) ui.expandedJournalCards.add(id);
    else ui.expandedJournalCards.delete(id);
  }
  for (const group of app.querySelectorAll('details[data-journal-day]')) {
    const day = group.dataset.journalDay;
    if (group.open) ui.collapsedJournalDays.delete(day);
    else ui.collapsedJournalDays.add(day);
  }
  const previousList = app.querySelector('.journal-home .notebook-index');
  const listPosition = previousList && {
    key: previousList.dataset.listKey, top: previousList.scrollTop,
    focused: previousList === document.activeElement,
    firstDay: previousList.querySelector('[data-journal-day]')?.dataset.journalDay,
  };
  if (state.formal) goalsClient.captureDisclosures(app);
  const [page = 'journal', id, tab] = route();
  if (page !== 'talk' && ui.conversationFullscreen) {
    ui.conversationFullscreen = false;
    conversationClient.setFullscreen(false);
  }
  const previousCapture = app.querySelector('.capture-markdown-tools')?.closest('form');
  if (sameVisit && page === 'journal' && !id && document.activeElement?.matches('[data-input="journal-search"]')) {
    // Update the results without replacing the focused search field.
    const results = app.querySelector('.journal-grid');
    const count = app.querySelector('.journal-count');
    const draft = ui.deferredCaptureDraft?.id === '' ? ui.deferredCaptureDraft.content
      : getJournalNotebook(state).draft;
    const draftInSync = app.querySelector('#journal-capture')?.value === draft;
    if (results && count && draftInSync) {
      results.innerHTML = renderJournalGrid();
      journalDetail.mountCards(results);
      count.textContent = journalCount();
      mountCaptureEditor(results, previousCapture);
      results.querySelectorAll('[data-input="capture"]').forEach(resizeCapture);
      restoreJournalList(listPosition);
      return;
    }
  }
  if (page === 'reviews' && id && tab) selectReviewRange(tab);
  const view = userMessages.owns() ? userMessages.view()
    : state.formal && dailyPlanClient.owns() ? dailyPlanClient.view(true)
    : state.formal && reviewsClient.owns() ? reviewsClient.view(true)
    : state.formal && productionClient.owns() ? productionClient.view()
    : state.formal && goalsClient.owns() ? goalsClient.view()
    : page === 'goals' ? id ? renderGoalDetail(id, tab) : renderGoals()
      : page === 'actions' ? renderAction(id)
        : page === 'journal' ? id ? renderEntry(id) : renderJournal()
          : page === 'reviews' ? id ? renderReviewDetail(id, tab) : renderReviews()
            : page === 'talk' ? conversationClient.view() : notFound('试试从主导航找回你的记录。');
  const navScroll = app.querySelector('.main-nav')?.scrollTop || 0;
  const focusedCard = page === 'journal' && !id
    ? document.activeElement?.closest('.journal-card [data-card-link]')
    : null;
  const focusedCardHref = focusedCard?.getAttribute('href');
  const activeForm = app.querySelector('.topic-inline-editor');
  const focused = activeForm?.contains(document.activeElement) ? document.activeElement : null;
  const menuFocus = workspaceMenu?.contains(document.activeElement) ? document.activeElement : null;
  const mainFocused = document.activeElement === app.querySelector('#main-content');
  app.classList.add('workspace-shell');
  if (hintTrigger) closeAttachmentHint();
  app.innerHTML = shell(view, page === 'progress' ? 'goals' : page);
  moveDetailBackToNavigation();
  journalDetail.mount(app.querySelector('[data-note-page]'));
  journalDetail.mountCards(app);
  const nextMenu = app.querySelector('.workspace-account');
  if (workspaceMenu) {
    nextMenu.replaceWith(workspaceMenu);
    menuFocus?.focus({ preventScroll: true });
  } else if (nextMenu) {
    workspaceMenu = nextMenu;
    bindWorkspaceMenu(nextMenu, desktop.openSettings, notify);
  }
  mountCaptureEditor(app, previousCapture);
  const nextForm = app.querySelector('.topic-inline-editor');
  if (activeForm && nextForm?.dataset.topicRoute === activeForm.dataset.topicRoute) {
    // Keep the same editor, draft and undo history through unrelated UI renders.
    nextForm.replaceWith(activeForm);
    refreshTopicEditor(activeForm);
    focused?.focus({ preventScroll: true });
  } else {
    if (activeForm) detachTopicEditor(activeForm);
    if (nextForm) void attachTopicEditor(nextForm);
  }
  syncConversationFullscreen();
  const navigation = app.querySelector('.main-nav');
  if (navigation) navigation.scrollTop = navScroll;
  if (focusedCardHref) {
    app.querySelector(`.journal-card [data-card-link][href="${CSS.escape(focusedCardHref)}"]`)
      ?.focus({ preventScroll: true });
  }
  attachInteractivePages(app);
  mountDirectorySidebar();
  mountGoalDirectory(app);
  initTopicToolbars(app);
  app.querySelectorAll('[data-input="capture"], [data-input="topic-supplement"]').forEach(resizeCapture);
  restoreJournalList(listPosition);
  if (mainFocused && document.activeElement === document.body) {
    app.querySelector('#main-content')?.focus({ preventScroll: true });
  }
  conversationComposerObserver.disconnect();
  conversationHistoryObserver.disconnect();
  conversationMessageObserver.disconnect();
  for (const answer of app.querySelectorAll('.from-user .conversation-answer[id]')) {
    updateConversationMessageToggle(answer);
    conversationMessageObserver.observe(answer);
  }
  const conversationInput = app.querySelector('#talk-input');
  if (conversationInput) {
    resizeConversationInput(conversationInput);
    conversationComposerObserver.observe(conversationInput.parentElement);
  }
  const recentConversations = app.querySelector('#conversation-history-list');
  if (recentConversations) conversationHistoryObserver.observe(recentConversations);
  document.title = `Siada · ${page === 'talk' ? '与 Siada 对话' : workspacePages[page] || '我的空间'}`;
  renderedWorkspaceVisit = visit;
  if (position) restoreWorkspacePosition(app, position);
  applyWorkspaceRestore();
  productionClient.mountNotebookSearch(app.querySelector('.main-content > .topic-tag-page'));
  if (historyAction && !workspaceRestore) {
    const controls = app.querySelectorAll(`.workspace-history [data-action="${historyAction}"]:enabled`);
    [...controls].find((button) => button.getClientRects().length)?.focus({ preventScroll: true });
  }
  syncReviewGenerationStatus();
}

function timelineNote(id, content) {
  const open = ui.expandedJournalCards.has(String(id));
  return `<div class="timeline-note">
    <div class="note-preview" id="note-preview-${esc(id)}"><div class="journal-markdown journal-card-body">${content}</div></div>
    <button type="button" hidden class="note-toggle" aria-expanded="${open}" aria-controls="note-preview-${esc(id)}">
      <span>${open ? '收起全文' : '展开全文'}</span>${icon('down')}
    </button>
  </div>`;
}

function measureNotes(bodies) {
  const sizes = [];
  for (const body of bodies) {
    const rect = body.getBoundingClientRect();
    if (!rect.width) continue;
    const line = parseFloat(getComputedStyle(body).lineHeight);
    let limit = line * 6;
    if (rect.height > limit + 1) {
      // Paragraph margins shift the line grid. Snap to the nearest complete line.
      for (const block of body.children) {
        const bounds = block.getBoundingClientRect();
        if (bounds.bottom <= rect.top + limit) continue;
        const start = bounds.top - rect.top;
        if (block.matches('p') && !block.querySelector('img')) {
          const lines = Math.max(0, Math.round((limit - start) / line));
          limit = Math.min(bounds.bottom - rect.top, start + lines * line);
        } else if (start >= line * 4) limit = start;
        break;
      }
    }
    sizes.push([body.parentElement, limit, rect.height <= limit + 1]);
  }
  for (const [preview, limit, fits] of sizes) {
    preview.style.setProperty('--preview-height', `${limit}px`);
    preview.nextElementSibling.hidden = fits;
  }
}

const noteSizes = new ResizeObserver(entries => measureNotes(entries.map(entry => entry.target)));

function toggleTimelineNote(button) {
  const card = button.closest('[data-entry-id]');
  const list = card.closest('.notebook-index');
  const preview = button.previousElementSibling;
  const open = button.getAttribute('aria-expanded') !== 'true';
  const before = preview.getBoundingClientRect().height;
  for (const animation of preview.getAnimations()) animation.cancel();
  if (open) ui.expandedJournalCards.add(card.dataset.entryId);
  else ui.expandedJournalCards.delete(card.dataset.entryId);
  button.setAttribute('aria-expanded', String(open));
  button.querySelector('span').textContent = open ? '收起全文' : '展开全文';
  if (!open) {
    const header = card.closest('.timeline-group').querySelector('.timeline-date');
    const top = list.getBoundingClientRect().top + parseFloat(getComputedStyle(header).top) + header.offsetHeight;
    const delta = card.getBoundingClientRect().top - top;
    if (delta < 0) list.scrollTop += delta;
  }
  if (!matchMedia('(prefers-reduced-motion: reduce)').matches) {
    const after = preview.getBoundingClientRect().height;
    preview.animate([{ height: `${before}px` }, { height: `${after}px` }], { duration: 180, easing: 'ease-out' });
  }
}

function restoreJournalList(position) {
  const list = app.querySelector('.journal-home .notebook-index');
  noteSizes.disconnect();
  const bodies = list?.querySelectorAll('.note-preview > .journal-card-body') || [];
  measureNotes(bodies);
  for (const body of bodies) {
    noteSizes.observe(body);
    const toggle = body.parentElement.nextElementSibling;
    toggle.onclick = () => toggleTimelineNote(toggle);
    body.addEventListener('focusin', event => {
      if (!toggle.hidden && toggle.getAttribute('aria-expanded') === 'false'
          && event.target.getBoundingClientRect().bottom > body.parentElement.getBoundingClientRect().bottom) {
        toggleTimelineNote(toggle);
      }
    });
  }
  mountJournalComposer(list);
  syncJournalVoice(app.querySelector('#journal-capture')?.form, journalVoice, ui.captureSaves.has(''));
  if (!list) return;
  if (list.dataset.listKey !== position?.key) {
    trackJournalScroll(list);
    return;
  }
  list.scrollTop = position.top;
  if (position.focused) list.focus({ preventScroll: true });
  if (list.querySelector('[data-journal-day]')?.dataset.journalDay !== position.firstDay) trackJournalScroll(list);
}

function syncReviewGenerationStatus() {
  if (state?.formal && !loading && route()[0] === 'reviews' && !document.hidden) {
    reviewsClient.startGenerationStatus();
  } else reviewsClient.stopGenerationStatus();
}

function syncConversationFullscreen() {
  document.body.classList.toggle('conversation-fullscreen', ui.conversationFullscreen);
  const button = app.querySelector('[data-action="conversation-fullscreen"]');
  if (!button) return;
  button.setAttribute('aria-pressed', String(ui.conversationFullscreen));
  button.title = ui.conversationFullscreen ? '退出全屏（Esc）' : '全屏对话';
  button.querySelector('span').textContent = ui.conversationFullscreen ? '退出全屏' : '全屏';
  button.querySelector('path').setAttribute('d', ui.conversationFullscreen
    ? 'M3 8h5V3m8 0v5h5M8 21v-5H3m18 0h-5v5'
    : 'M8 3H3v5m13-5h5v5M3 16v5h5m13-5v5h-5');
}

function setConversationFullscreen(fullscreen) {
  ui.conversationFullscreen = fullscreen;
  conversationClient.setFullscreen(fullscreen);
  renderKeepingFocus();
  app.querySelector('[data-action="conversation-fullscreen"]')?.focus({ preventScroll: true });
}

function resizeConversationInput(field) {
  if (field.hasAttribute('data-composing')) return;
  const row = field.parentElement;
  // Measure at the single-row width so resizing can also return to that layout.
  row.removeAttribute('data-stacked');
  field.style.removeProperty('height');
  if (!field.value) return;
  const style = getComputedStyle(field);
  const padding = parseFloat(style.paddingTop) + parseFloat(style.paddingBottom);
  const wraps = field.scrollHeight - padding > parseFloat(style.lineHeight) * 1.5;
  row.toggleAttribute('data-stacked', field.value.includes('\n') || wraps);
  if (!CSS.supports('field-sizing', 'content')) field.style.height = `${field.scrollHeight}px`;
}

function syncConversationDraft(field) {
  conversationClient.editCommandDraft(field.value);
  conversationClient.updateComposerActions(field);
  resizeConversationInput(field);
  conversationClient.updateCommandMenu(field);
}

function isAtConversationEnd(feed) {
  return feed.scrollHeight - feed.clientHeight - feed.scrollTop < 48;
}

function updateConversationMessageToggle(answer) {
  const style = getComputedStyle(answer);
  const previewHeight = parseFloat(style.lineHeight) * Number(style.getPropertyValue('--message-preview-lines'));
  answer.nextElementSibling.hidden = answer.scrollHeight <= Math.ceil(previewHeight);
}

function updateConversationScrollState(feed) {
  const button = feed.nextElementSibling;
  if (!button?.matches('[data-action="conversation-scroll-end"]')) return;
  const atEnd = isAtConversationEnd(feed);
  if (button.hidden !== atEnd) button.hidden = atEnd;
  feed.parentElement.toggleAttribute('data-scrolled', feed.scrollTop > 1);
}

function scrollConversationToEnd(messageId = '') {
  const feed = app.querySelector('#conversation-feed');
  if (!feed) return;
  const target = messageId && [...feed.querySelectorAll('[data-message-id]')].find((message) => message.dataset.messageId === messageId);
  if (target) {
    target.scrollIntoView({ block: 'center', behavior: 'instant' });
    target.classList.add('conversation-highlight');
  } else feed.scrollTop = feed.scrollHeight;
  updateConversationScrollState(feed);
}

function openConversation() {
  if (dialog.open) closeDialog();
  if (route()[0] !== 'talk') location.hash = '#talk';
  else {
    app.querySelector('#talk-input')?.focus({ preventScroll: true });
    scrollConversationToEnd();
  }
}

function resizeCapture(field) {
  if (field.id === 'journal-capture') {
    syncJournalComposer(field);
    return;
  }
  if (field.hidden) return;
  field.style.height = 'auto';
  const maximum = field.closest('.compact-writing') ? 300 : field.closest('.notebook-writing') ? 600 : 220;
  field.style.height = `${Math.min(maximum, field.scrollHeight)}px`;
}

function appendJournalTranscript(field, text) {
  focusJournalComposer();
  if (!field.disabled && captureEditorTarget(field) !== field) return insertCaptureText(field.form, text, true);
  if (field.value.length + text.length > field.maxLength) return false;
  field.setRangeText(text, field.value.length, field.value.length, 'end');
  field.dispatchEvent(new Event('input', { bubbles: true }));
  return true;
}

async function toggleJournalVoice() {
  const field = app.querySelector('#journal-capture');
  if (!desktop?.voiceInput || !field) return;
  const updateControls = () => syncJournalVoice(app.querySelector('#journal-capture')?.form,
    journalVoice, ui.captureSaves.has(''));
  const reportError = (error) => notifyError(error.message.replace(
    /^Error invoking remote method 'siada-desktop:dictation': (?:Error: )?/, ''));
  if (journalVoice) {
    const recording = journalVoice;
    if (recording.finishing) return;
    recording.finishing = true;
    updateControls();
    try {
      await desktop.voiceInput('finish');
    } catch (error) {
      if (journalVoice === recording) {
        cancelJournalVoice();
        updateControls();
        reportError(error);
      }
    }
    return;
  }
  if (field.disabled || ui.captureSaves.has('')) return;
  const recording = { hash: location.hash, finishing: false };
  journalVoice = recording;
  updateControls();
  try {
    const result = await desktop.voiceInput('start');
    if (journalVoice !== recording || recording.hash !== location.hash || result == null) return;
    const text = (typeof result === 'string' ? result : result.text)?.trim();
    const current = app.querySelector('#journal-capture');
    if (!current) return;
    if (!text) notifyError('没有识别到语音。');
    else if (ui.captureComposition?.field === current) ui.captureComposition.voiceText = text;
    else if (!appendJournalTranscript(current, text)) notifyError('输入框空间不足。');
  } catch (error) {
    if (journalVoice === recording) reportError(error);
  } finally {
    if (journalVoice === recording) {
      journalVoice = undefined;
      updateControls();
    }
  }
}

function cancelJournalVoice() {
  if (!journalVoice) return;
  journalVoice = undefined;
  void desktop.voiceInput('cancel').catch(() => {});
}

function selectNotebookEntry() {
  getJournalNotebook(state).activeEntryId = '';
  save();
  if (location.hash !== '#journal') location.hash = '#journal';
  else render();
  focusJournalComposer();
}

function replaceFormalEntry(entry) {
  const pending = !entry.pendingRecording && entry.recording && state.entries.find(
    (item) => item.pendingRecording && item.recording.id === entry.recording.id);
  if (pending) {
    entry.recording.draft = pending.recording.draft || '';
    entry.recording.paused = pending.recording.paused || false;
    if (ui.modal?.entryId === pending.id) ui.modal.entryId = entry.id;
    state.entries = state.entries.filter((item) => item.id !== pending.id);
  }
  const index = state.entries.findIndex((item) => item.id === entry.id);
  if (index === -1) {
    if (entry.recording) entry.recording.draft = state.recordingDrafts?.[entry.recording.id] || '';
    state.entries.unshift(entry);
  }
  else {
    const previous = state.entries[index].recording;
    if (entry.recording && previous?.id === entry.recording.id) {
      entry.recording.draft = previous.draft || '';
      entry.recording.paused = previous.paused || false;
      entry.recording.ready = previous.ready || false;
    }
    state.entries[index] = entry;
  }
  return entry;
}

function mergeJournalDetail(entry) {
  const previous = state.entries.find(({ id }) => id === entry.id);
  if (!entry.recordingHistory && previous?.recordingPath === entry.recordingPath && previous?.recordingHistory) {
    entry.recordingHistory = previous.recordingHistory;
  }
  return replaceFormalEntry(entry);
}

async function loadJournalRecordingHistory(entry) {
  const recording = await journalClient.request(`/api/entries/${encodeURIComponent(entry.id)}/recording`);
  return archivedMessages(entry.id, recording.messages);
}

async function refreshFormalJournal({ persist = true, focusEditor = false } = {}) {
  if (!state?.formal) return;
  const generation = ui.journalLoad = (ui.journalLoad || 0) + 1;
  const [page, id] = route();
  if (page === 'journal' && id) {
    if (ui.entryLoad?.id !== id || ui.entryLoad.status !== 'loading') {
      ui.entryLoad = { id, status: 'loading' };
      renderKeepingFocus();
    }
    try {
      const entry = await timedJournalStep('read detail', () => journalClient.detail(id));
      if (id.startsWith('recording:') && entry.id !== id && generation === ui.journalLoad && route()[1] === id) {
        location.replace(href('journal', entry.id));
        return;
      }
      if (generation !== ui.journalLoad || route()[0] !== page || route()[1] !== id) return;
      replaceFormalEntry(entry);
      watchJournalGeneration([entry]);
      ui.entryLoad = null;
      if (persist) save();
      renderKeepingFocus();
      if (['checking', 'summarizing', 'awaiting'].includes(entry.recording?.status)) watchFormalEntry(entry);
      if (focusEditor) captureEditorTarget(app.querySelector('#entry-capture'))?.focus({ preventScroll: true });
    } catch (error) {
      if (generation !== ui.journalLoad || route()[0] !== page || route()[1] !== id) return;
      ui.entryLoad = { id, status: 'error', message: error.message };
      renderKeepingFocus();
    }
    return;
  }
  ui.entryLoad = null;
  const timeField = 'create_time';
  const [listing, calendar] = await Promise.allSettled([
    journalClient.list({
      offset: ui.journalOffset, limit: JOURNAL_PAGE_SIZE, tag: ui.journalTopic,
      search: ui.journalSearch,
      important: (ui.journalType === 'important') || undefined,
      summarized_only: (ui.journalType === 'summarized') || undefined,
      unlinked_only: (ui.journalType === 'unlinked') || undefined,
      start: ui.journalDay || ui.journalRange?.start,
      end: ui.journalDay || ui.journalRange?.end,
      time_field: timeField,
    }),
    loadJournalCalendar(journalCalendarMonth(), { refresh: true }),
  ]);
  if (generation !== ui.journalLoad) return;
  if (listing.status === 'fulfilled') {
    const result = listing.value;
    const pendingIds = new Set(result.pendingEntries.map((entry) => entry.id));
    result.pendingEntries.forEach(replaceFormalEntry);
    result.entries.forEach(replaceFormalEntry);
    watchJournalGeneration(result.entries);
    state.entries = state.entries.filter((entry) => !entry.pendingRecording || pendingIds.has(entry.id));
    ui.journalVisibleIds = new Set(result.entries.map((entry) => entry.id));
    ui.journalTotal = result.total;
  }
  if (persist) save();
  renderKeepingFocus();
  if (listing.status === 'rejected') throw listing.reason;
  if (calendar.status === 'rejected') throw calendar.reason;
}

function watchFormalEntry(entry) {
  if (!entry.recording || entry.recording.phase === 'tags' || entry.recording.paused
    || entry.recording.status === 'complete') return;
  const watchRoute = location.hash;
  if (entry.recording.phase === 'question' || entry.recording.status === 'error') openJournalQuestion(entry.id);
  journalClient.subscribe(entry, (updated) => {
    replaceFormalEntry(updated);
    save(); renderKeepingFocus();
    const active = ui.modal?.type === 'journal-question' && ui.modal.entryId === updated.id;
    if (updated.recording.status === 'complete') {
      startJournalGenerationPoll();
      if (active) closeDialog();
      if (reviewsClient.owns()) void reviewsClient.refresh();
      void refreshFormalJournal().catch((error) => notifyError(error.message));
      notify('整理结果已保存。');
    } else if (active || (!ui.modal && location.hash === watchRoute && updated.recording.status === 'awaiting')) {
      openJournalQuestion(updated.id);
    }
  }, (error) => notifyError(error.message), (text) => {
    if (ui.modal?.type !== 'journal-question' || ui.modal.entryId !== entry.id) return;
    const preview = dialog.querySelector('[data-question-preview]');
    if (preview) preview.textContent = text || '正在整理已保存的内容…';
  });
}

async function submitFormalCapture(form) {
  const existing = form.dataset.id || '';
  if (ui.captureSaves.has(existing) || ui.captureComposition?.field.form === form || !form.reportValidity()) return;
  // Preserve the submitted wording exactly; blank-only input is rejected.
  const content = String(new FormData(form).get('content') || '');
  const images = existing ? [] : ui.captureImages;
  if ((!existing && ui.readingCaptureImages) || (!content.trim() && !images.length)) return;
  const captureRoute = location.hash;
  let body;
  if (images.length) {
    const pending = ui.pendingImageCapture;
    body = pending?.images === images && pending.body.content === content ? pending.body
      : { requestId: crypto.randomUUID(), content, images: images.map((image) => image.url) };
    ui.pendingImageCapture = { images, body };
  } else if (!existing) {
    const changes = { content, important: false, important_meaning: '', occurred_time: null };
    const pending = state.pendingCapture;
    const samePending = pending && Object.entries(changes).every(([key, value]) => pending[key] === value);
    body = { requestId: samePending ? pending.requestId : crypto.randomUUID(), ...changes };
    state.pendingCapture = body;
    save();
  }
  ui.captureSaves.add(existing);
  if (!existing) syncJournalVoice(form, journalVoice, true);
  const button = form.querySelector('[type="submit"]');
  const cancel = form.querySelector('[data-action="entry-edit-cancel"]');
  if (cancel) cancel.disabled = true;
  button.disabled = true;
  button.textContent = '正在保存…';
  form.querySelectorAll('[data-action^="capture-image-"]').forEach((control) => { control.disabled = true; });
  let savedMessage;
  try {
    let entry, recordingId;
    if (existing) {
      const changes = { content };
      if (form.dataset.important !== undefined) changes.important = form.dataset.important === 'true';
      entry = await journalClient.resave(existing, changes);
    } else ({ entry, recordingId } = await timedJournalStep('create entry', () => journalClient.create(body)));
    const editMessages = {
      accepted: '修改已保存，已提交应用数据生成。',
      awaiting_recording: '修改已保存，记录整理完成后将生成应用数据。',
      unavailable: '修改已保存，应用数据生成提交失败。可重新保存以重试。',
    };
    savedMessage = existing ? editMessages[entry.productionStatus] || '修改已保存。' : images.length ? '图片已保存。'
      : recordingId ? '已开始整理，请补充回答。' : '原话已保存。';
    if (entry) replaceFormalEntry(entry);
    if (entry) startJournalGenerationPoll();
    const notebook = getJournalNotebook(state);
    if (existing) {
      if (notebook.drafts[existing] === content) delete notebook.drafts[existing];
    } else if (notebook.draft === content) {
      notebook.draft = '';
      notebook.importantMeaning = '';
    }
    if (ui.deferredCaptureDraft?.id === existing && ui.deferredCaptureDraft.content === content) {
      ui.deferredCaptureDraft = null;
    }
    if (existing && ui.editingEntry === existing && !Object.hasOwn(notebook.drafts, existing)) ui.editingEntry = '';
    if (body && state.pendingCapture?.requestId === body.requestId) delete state.pendingCapture;
    if (images.length) {
      ui.captureImages = [];
      ui.pendingImageCapture = null;
    }
    save();
    if (location.hash !== captureRoute) { notify(savedMessage); return; }
    if (entry && !existing && !ui.journalOffset && !ui.journalSearch && !ui.journalType &&
        !ui.journalDay && !ui.journalRange && !ui.journalTopic) ui.journalVisibleIds?.add(entry.id);
    renderKeepingFocus();
    notify(savedMessage);
    void refreshAfterCapture(existing, captureRoute, recordingId).catch(error => {
      if (location.hash === captureRoute) notifyError(`记录已保存，页面刷新失败：${error.message}`);
    });
  } catch (error) {
    notifyError(savedMessage ? `原话已保存。暂时无法打开整理：${error.message}` : error.message);
  } finally {
    ui.captureSaves.delete(existing);
    const current = app.querySelector('[data-form="capture"]');
    if (current && (current.dataset.id || '') === existing) {
      const currentButton = current.querySelector('[type="submit"]');
      currentButton.disabled = false;
      currentButton.innerHTML = existing ? `保存修改${icon('check')}` : '保存';
      if (!existing) syncJournalVoice(current, journalVoice, false);
      const currentCancel = current.querySelector('[data-action="entry-edit-cancel"]');
      if (currentCancel) currentCancel.disabled = false;
      current.querySelectorAll('[data-action^="capture-image-"]').forEach((control) => { control.disabled = false; });
    }
  }
}

async function formalCommand(id, action, answer) {
  const entry = state.entries.find((item) => item.id === id);
  if (!entry?.recording || ui.journalRequests.has(id)) return;
  if (action === 'answers' && (!entry.recording.ready || !entry.recording.pendingQuestion)) return;
  if (action === 'retry') entry.recording.paused = false;
  const hasRecordingSession = entry.recording.phase !== 'tags';
  ui.journalRequests.set(id, new AbortController());
  if (hasRecordingSession) openJournalQuestion(id, true);
  try {
    const result = await journalClient.command(entry, action, answer);
    if (action === 'answers' && result.answerSaved) entry.recording.draft = '';
    if (result.code) {
      save(); renderKeepingFocus();
      if (hasRecordingSession) openJournalQuestion(id);
      notify(result.message);
      return;
    }
    save(); renderKeepingFocus();
    if (entry.recording.phase !== 'tags') watchFormalEntry(entry);
  } catch (error) {
    entry.recording.status = 'error';
    save(); renderKeepingFocus();
    if (hasRecordingSession) openJournalQuestion(id);
    notifyError(error.message);
  } finally {
    ui.journalRequests.delete(id);
  }
}

async function formalUpdate(id, changes) {
  try {
    replaceFormalEntry(await journalClient.edit(id, changes));
    save(); renderKeepingFocus();
  } catch (error) { notifyError(error.message); }
}

function submitCapture(form) {
  if (!form.dataset.id && journalVoice) return;
  if (state.formal) { void submitFormalCapture(form); return; }
  if (form.dataset.saving === 'yes') return null;
  if (!form.reportValidity()) return null;
  const content = String(new FormData(form).get('content') || '').trim();
  if (!content) return null;
  const result = saveJournalNote(state, content, {
    entryId: form.dataset.id || '', kind: '随记',
  });
  if (!result) return null;
  form.dataset.saving = 'yes';
  const { entry, created } = result;
  if (!created) ui.editingEntry = '';
  ui.journalRequests.get(entry.id)?.abort();
  ui.journalRequests.delete(entry.id);
  if (form.dataset.important !== undefined) entry.important = form.dataset.important === 'true';
  save();
  render();
  if (created) focusJournalComposer();
  else app.querySelector('[data-action="entry-edit"]')?.focus({ preventScroll: true });
  notify(created ? '记下了。' : '修改已保存。', '查看完整记录', () => { location.hash = href('journal', entry.id); });
  if (created) enqueueTopicEnrichment(entry.id);
  void processJournalEntry(entry.id);
  return result;
}

function openJournalQuestion(id, busy = false) {
  const entry = state.entries.find((item) => item.id === id);
  const session = entry?.recording;
  if (!session?.pendingQuestion && session?.status !== 'error' && !(entry?.formal && session?.status === 'checking')) return;
  if (entry.formal) busy ||= session.status === 'checking' || !session.ready;
  const error = session.status === 'error';
  const original = session.messages.find((message) => message.role === 'user');
  const question = session.pendingQuestion || '正在整理已保存的内容…';
  openDialog('journal-question', error ? '这条记录，稍后接着整理。' : '再说清楚一点。', `
    <p class="journal-question-context">${esc(original.text)}</p>${renderRecordingImages(original.images)}
    ${error ? '<p class="journal-question-error" role="status">这次整理没有完成，原话和已回答的内容都已保留。可以重试。</p>' : `<p class="journal-question-text"${entry.formal && session.status === 'checking' ? ' data-question-preview' : ''}>${esc(question)}</p>
    <form data-form="journal-answer" data-id="${esc(id)}" class="form-stack journal-answer-form">
      <label for="journal-answer">你的回答或补充<textarea id="journal-answer" name="content" data-input="journal-answer" data-id="${esc(id)}" required maxlength="10000" placeholder="想到什么就写什么……" ${busy ? 'disabled' : 'autofocus'}>${esc(session.draft)}</textarea></label>
      <div class="dialog-actions"><button type="button" class="button button-secondary" data-action="journal-finish" data-id="${esc(id)}" ${busy ? 'disabled' : ''}>先记到这里</button><button type="submit" class="button button-primary" ${busy ? 'disabled' : ''}>${busy ? '正在整理…' : '保存回答'}</button></div>
    </form>`}
    ${error ? `<div class="dialog-actions"><button class="button button-secondary" data-action="close-dialog">稍后处理</button><button class="button button-primary" data-action="journal-retry" data-id="${esc(id)}">重新整理${icon('reset')}</button></div>` : ''}`);
  ui.modal.entryId = id;
  dialog.classList.add('journal-question-dialog');
}

async function processJournalEntry(id, { finish = false } = {}) {
  if (state.formal) { await formalCommand(id, finish ? 'finish' : 'retry'); return; }
  const entry = state.entries.find((item) => item.id === id);
  if (!entry?.recording || ui.journalRequests.has(id)) return;
  const sessionId = entry.recording.id;
  const revision = entry.recording.revision;
  const generation = ui.generation;
  const controller = new AbortController();
  ui.journalRequests.set(id, controller);
  entry.recording.status = 'checking';
  save();
  renderKeepingFocus();
  if (ui.modal?.type === 'journal-question' && ui.modal.entryId === id) openJournalQuestion(id, true);
  try {
    const decision = await journalJudge.judge(entry, { finish, signal: controller.signal });
    if (generation !== ui.generation) return;
    const current = state.entries.find((item) => item.id === id);
    if (!current || !applyJournalDecision(current, decision, sessionId, revision)) return;
    if (current.recording.pauseRequested) {
      pauseJournalQuestions(current);
      delete current.recording.pauseRequested;
    }
    if (current.recording.status === 'complete') delete current.recording.finishRequested;
    save();
    renderKeepingFocus();
    const activeDialog = ui.modal?.type === 'journal-question' && ui.modal.entryId === id;
    if (current.recording.status === 'awaiting') {
      if (!dialog.open || activeDialog) openJournalQuestion(id);
      else {
        pauseJournalQuestions(current); save(); renderKeepingFocus();
      }
    } else if (activeDialog) {
      closeDialog();
      notify(current.recording.hasQuestions ? '回答已整理，记录保存好了。' : '记录保存好了。');
    }
  } catch (error) {
    if (controller.signal.aborted || generation !== ui.generation) return;
    const current = state.entries.find((item) => item.id === id);
    if (!current?.recording || current.recording.id !== sessionId || current.recording.revision !== revision) return;
    current.recording.status = 'error';
    current.recording.finishRequested = finish;
    save(); renderKeepingFocus();
    if (ui.modal?.type === 'journal-question' && ui.modal.entryId === id) openJournalQuestion(id);
    else notify('原话已保留，整理暂时未完成。', { error: true, label: '重试' }, () => { void processJournalEntry(id, { finish }); });
    console.info('Journal processing failed:', error.name);
  } finally {
    if (ui.journalRequests.get(id) === controller) ui.journalRequests.delete(id);
  }
}

function pauseOpenJournalQuestion() {
  if (ui.modal?.type !== 'journal-question') return;
  const entry = state?.entries.find((item) => item.id === ui.modal.entryId);
  if (entry) {
    if (entry.formal) {
      entry.recording.paused = true;
      journalClient.unsubscribe(entry.id);
    }
    if (entry.recording?.status === 'checking') entry.recording.pauseRequested = true;
    pauseJournalQuestions(entry);
    save(); renderKeepingFocus();
  }
}

function cancelJournalRequests() {
  journalClient.close();
  ui.journalRequests.forEach((controller) => controller.abort());
  ui.journalRequests.clear();
}

function save() {
  if (!persistState(state) && !ui.storageNotice) {
    ui.storageNotice = true;
    notifyError('当前浏览器无法保存数据；这次打开期间仍可继续体验。');
  }
}

function notifyError(message) {
  notify(message, { error: true });
}

function notify(message, action = '', callback = null) {
  const actionLabel = typeof action === 'string' ? action : action?.label;
  const failed = action?.error === true;
  clearTimeout(ui.toastTimer);
  ui.toastAction = callback;
  toastElement.removeAttribute('data-conversation-file-error');
  toastElement.toggleAttribute('data-error', failed);
  toastElement.innerHTML = `${icon(failed ? 'info' : 'check')}<span>${esc(message)}</span>${actionLabel ? `<button data-action="toast-action">${esc(actionLabel)}</button>` : ''}<button class="toast-close" data-action="toast-close" aria-label="关闭提示">${icon('close')}</button>`;
  toastElement.classList.add('visible');
  ui.toastTimer = setTimeout(() => toastElement.classList.remove('visible'), 5000);
}

function openDialog(type, title, body, wide = false) {
  if (ui.modal?.type === 'journal-question' && type !== 'journal-question') pauseOpenJournalQuestion();
  ui.modal = { type };
  dialog.className = [wide ? 'dialog-wide' : '', type === 'settings' ? 'dialog-settings' : ''].filter(Boolean).join(' ');
  if (type === 'settings') {
    dialog.innerHTML = `<div class="dialog-header settings-dialog-header"><h1 id="dialog-title">${title}</h1><button type="button" class="icon-button settings-close-button" data-action="close-dialog" aria-label="关闭" title="关闭">${icon('close')}</button></div><div class="dialog-body settings-dialog-body">${body}</div>`;
  } else {
    dialog.classList.add('paper-dialog');
    dialog.classList.toggle('compact-dialog', ['entry-delete', 'topic-delete', 'markdown-choice'].includes(type));
    dialog.innerHTML = `<div class="dialog-header"><h2 id="dialog-title">${title}</h2><button class="icon-button" data-action="close-dialog" aria-label="关闭" title="关闭">${icon('close')}</button></div><div class="dialog-body">${body}</div>`;
  }
  if (!dialog.open) dialog.showModal();
  const autofocus = dialog.querySelector('[autofocus]');
  if (autofocus) autofocus.focus();
}

function closeDialog() {
  pauseOpenJournalQuestion();
  dialog.close();
  ui.modal = null;
  ui.contentEditor = null;
}

function showFilePreview(name, path = name, { href, filename = '' } = {}) {
  const preview = document.createElement('dialog');
  preview.className = 'conversation-file-preview';
  preview.setAttribute('aria-labelledby', 'file-preview-title');
  preview.setAttribute('closedby', 'any');
  preview.innerHTML = `<header>
    <h2 id="file-preview-title" title="${esc(path)}">${esc(name)}</h2>
    ${href ? `<a href="${esc(href)}" download="${esc(filename)}">下载</a>` : ''}
    <form method="dialog"><button class="icon-button" autofocus aria-label="关闭文件预览" title="关闭">${icon('close')}</button></form>
  </header>`;
  document.body.append(preview);
  preview.addEventListener('close', () => preview.remove(), { once: true });
  preview.showModal();
  return preview;
}

function openFilePreview(reference) {
  const url = new URL(reference, location.href);
  const path = url.searchParams.get('path');
  const name = path.split('/').at(-1) || path;
  const download = new URL('/api/acp/files', url);
  download.search = url.search;
  download.searchParams.set('download', 'true');
  const preview = showFilePreview(name, path, { href: download.href });
  const frame = document.createElement('iframe');
  frame.setAttribute('sandbox', 'allow-scripts');
  frame.title = name;
  frame.src = url.href;
  preview.append(frame);
}

async function previewDraftFile(file) {
  const type = attachmentMimeType(file);
  const image = type.startsWith('image/');
  const text = isTextAttachment(type);
  if (!image && !text && desktop?.previewAttachment) {
    await desktop.previewAttachment(file.name, await file.arrayBuffer());
    return;
  }
  const preview = showFilePreview(file.name);
  const body = document.createElement('div');
  body.className = 'conversation-draft-preview';
  const status = document.createElement('p');
  status.setAttribute('role', 'status');
  status.textContent = '正在加载预览…';
  body.append(status);
  preview.append(body);
  try {
    if (image) {
      const picture = new Image();
      picture.alt = file.name;
      picture.src = await attachmentDataURL(file);
      await picture.decode();
      if (preview.open) body.replaceChildren(picture);
    } else if (text) {
      const content = document.createElement('pre');
      content.textContent = new TextDecoder('utf-8', { fatal: true }).decode(await file.arrayBuffer());
      if (preview.open) body.replaceChildren(content);
    } else {
      const href = await attachmentDataURL(file);
      if (!preview.open) return;
      status.textContent = '请下载后查看此格式。';
      const download = document.createElement('a');
      download.href = href;
      download.download = file.name;
      download.textContent = '下载';
      preview.querySelector('header form').before(download);
    }
  } catch {
    if (preview.open) status.textContent = '无法读取附件预览。';
  }
}

const attachmentHint = document.createElement('div');
attachmentHint.className = 'conversation-attachment-hint';
attachmentHint.id = 'conversation-attachment-hint';
attachmentHint.setAttribute('popover', 'manual');
attachmentHint.setAttribute('role', 'tooltip');
document.body.append(attachmentHint);
const attachmentTrigger = '[data-action="ac-preview-file"]';
let hintTrigger;
let hintOpenTimer;
let hintCloseTimer;

function closeAttachmentHint() {
  clearTimeout(hintOpenTimer);
  clearTimeout(hintCloseTimer);
  hintTrigger?.removeAttribute('aria-describedby');
  hintTrigger = undefined;
  attachmentHint.hidePopover();
  attachmentHint.replaceChildren();
}

function queueAttachmentHint(trigger) {
  clearTimeout(hintCloseTimer);
  if (hintTrigger === trigger) return;
  closeAttachmentHint();
  hintTrigger = trigger;
  hintOpenTimer = setTimeout(async () => {
    const file = conversationClient.draftFile(Number(trigger.dataset.index));
    if (!trigger.isConnected || !file) {
      closeAttachmentHint();
      return;
    }
    const type = attachmentMimeType(file);
    const fallback = `${file.name} · ${Math.ceil(file.size / 1024)} KB`;
    attachmentHint.textContent = fallback;
    trigger.setAttribute('aria-describedby', attachmentHint.id);
    attachmentHint.showPopover({ source: trigger });
    const bound = trigger.getBoundingClientRect();
    attachmentHint.style.left = `${Math.max(8, Math.min(bound.left, innerWidth - attachmentHint.offsetWidth - 8))}px`;
    const above = bound.top > innerHeight - bound.bottom;
    attachmentHint.style.setProperty('--hint-space', `${Math.max(0, (above ? bound.top : innerHeight - bound.bottom) - 14)}px`);
    if (above) {
      attachmentHint.style.top = 'auto';
      attachmentHint.style.bottom = `${innerHeight - bound.top + 6}px`;
    } else {
      attachmentHint.style.top = `${bound.bottom + 6}px`;
      attachmentHint.style.bottom = 'auto';
    }
    try {
      let content;
      if (isTextAttachment(type)) {
        content = document.createElement('pre');
        content.textContent = new TextDecoder('utf-8', { fatal: true }).decode(await file.arrayBuffer());
      } else {
        const url = type.startsWith('image/') ? await attachmentDataURL(file)
          : await desktop?.attachmentThumbnail?.(file.name, await file.arrayBuffer());
        if (!url) return;
        content = new Image();
        content.alt = file.name;
        content.src = url;
        await content.decode();
      }
      if (hintTrigger === trigger && trigger.isConnected) attachmentHint.replaceChildren(content);
    } catch {
      // File details remain available when the thumbnail cannot be decoded.
    }
  }, 180);
}

function leaveAttachmentHint(event) {
  const next = event.relatedTarget;
  if (next instanceof Node && (hintTrigger?.contains(next) || attachmentHint.contains(next))) return;
  clearTimeout(hintCloseTimer);
  hintCloseTimer = setTimeout(closeAttachmentHint, 120);
}

document.addEventListener('pointerover', (event) => {
  const trigger = event.target.closest(attachmentTrigger);
  if (trigger && event.pointerType !== 'touch') queueAttachmentHint(trigger);
});
document.addEventListener('pointerout', (event) => {
  if (hintTrigger?.contains(event.target)) leaveAttachmentHint(event);
});
document.addEventListener('focusin', (event) => {
  const trigger = event.target.closest(attachmentTrigger);
  if (trigger?.matches(':focus-visible')) queueAttachmentHint(trigger);
});
document.addEventListener('focusout', (event) => {
  if (hintTrigger?.contains(event.target)) leaveAttachmentHint(event);
});
attachmentHint.addEventListener('pointerenter', () => clearTimeout(hintCloseTimer));
attachmentHint.addEventListener('pointerleave', leaveAttachmentHint);
document.addEventListener('keydown', (event) => {
  if (event.key === 'Escape' && hintTrigger) closeAttachmentHint();
});
window.addEventListener('resize', closeAttachmentHint);
window.addEventListener('hashchange', closeAttachmentHint);

function runFileAction(reference, action, anchor) {
  if (action === 'preview' || !globalThis.siadaDesktop?.fileAction) {
    openFilePreview(reference);
    return;
  }
  const bounds = anchor?.getBoundingClientRect();
  const position = bounds && { x: Math.round(bounds.left), y: Math.round(bounds.bottom) };
  const fileRoute = location.hash;
  void globalThis.siadaDesktop.fileAction(reference, action, position).catch((error) => {
    if (location.hash !== fileRoute) return;
    notifyError(error.message.replace(/^Error invoking remote method '[^']+': Error: /, ''));
    toastElement.setAttribute('data-conversation-file-error', '');
  });
}

function openTopicDelete(topic, remove) {
  openDialog('topic-delete', '删除这个主题？', `
    <p>「${esc(topic.name)}」及其正文和交互页将无法再打开。原始记录仍可在随手记中查看。</p>
    <p class="editor-error" role="alert" hidden></p>
    <div class="dialog-actions">
      <button type="button" class="button button-secondary" data-action="close-dialog" autofocus>取消</button>
      <button type="button" class="button button-primary" data-action="topic-delete-confirm">确认删除</button>
    </div>`);
  ui.modal.removeTopic = remove;
}

async function confirmTopicDelete(element) {
  const modal = ui.modal;
  if (modal?.type !== 'topic-delete' || element.disabled) return;
  const errorNode = dialog.querySelector('.editor-error');
  errorNode.hidden = true;
  element.disabled = true;
  element.textContent = '正在删除…';
  try {
    await modal.removeTopic();
    if (ui.modal === modal) {
      closeDialog();
      const index = app.querySelector('.main-content > .topic-tag-page');
      if (index && document.activeElement === document.body) {
        (index.querySelector('.notebook-manage-toggle') || index.parentElement).focus({ preventScroll: true });
      }
    }
    notify('主题已删除，原始记录已保留。');
  } catch (error) {
    if (ui.modal === modal && dialog.open) {
      errorNode.hidden = false;
      errorNode.textContent = error.message;
      element.disabled = false;
      element.textContent = '确认删除';
    } else notifyError(error.message);
  }
}

function openEntryDelete(id, trigger) {
  return prepareDialog(trigger, async () => {
    const references = await journalClient.request(`/api/entries/${id}/references`);
    const items = references.items.map((item) => {
      const { type, title, url } = applicationReferenceLink(item);
      return `<li>${type}：<a href="${esc(url)}" target="_blank" rel="noopener">${esc(title)}</a>${item.indirect ? '（间接引用）' : ''}</li>`;
    }).join('');
    return items
      ? `相关应用数据将保留，但原有链接将无法打开这条记录。以下内容引用了这条记录：<ul class="entry-delete-references">${items}</ul>`
      : '这条记录尚未被应用数据引用。';
  }, message => showEntryDelete(id, message), error => showEntryDelete(id, esc(error.message), true));
}

function showEntryDelete(id, message, failed = false) {
  openDialog('entry-delete', '删除这条记录？', `
    <div class="entry-delete-info">
      <p>删除后无法恢复。</p>
      <div>${message}</div>
    </div>
    <p class="editor-error" role="alert" hidden></p>
    <div class="dialog-actions"><button type="button" class="button button-secondary" data-action="close-dialog" autofocus>取消</button><button type="button" class="button button-primary" data-action="${failed ? 'entry-delete' : 'entry-delete-confirm'}" data-id="${esc(id)}">${failed ? '重新查询' : '确认删除'}</button></div>`);
  ui.modal.entryId = id;
}

async function confirmEntryDelete(id, element) {
  const modal = ui.modal;
  if (modal?.type !== 'entry-delete' || modal.entryId !== id || modal.deleting) return;
  modal.deleting = true;
  element.disabled = true;
  element.textContent = '正在删除…';
  const errorNode = dialog.querySelector('.editor-error');
  errorNode.hidden = true;
  try {
    await journalClient.request(`/api/entries/${id}`, 'DELETE', {});
    journalClient.unsubscribe(id);
    journalDetail.clearEntry(id);
    delete getJournalNotebook(state).drafts[id];
    state.entries = state.entries.filter((entry) => entry.id !== id);
    ui.journalTotal = Math.max(0, ui.journalTotal - 1);
    if (ui.journalOffset > 0 && ui.journalOffset >= ui.journalTotal) {
      ui.journalOffset = Math.max(0, ui.journalOffset - JOURNAL_PAGE_SIZE);
    }
    if (ui.modal === modal) closeDialog();
    const wasDetail = route()[0] === 'journal' && route()[1] === id;
    if (wasDetail) location.hash = '#journal';
    else render();
    notify('记录已删除。');
    void productionClient.refreshJournalRail();
    void productionClient.refreshNavigation?.();
    if (!wasDetail) await refreshFormalJournal();
  } catch (error) {
    if (ui.modal === modal && dialog.open) {
      errorNode.hidden = false;
      errorNode.textContent = error.message;
    } else notifyError(error.message);
  } finally {
    modal.deleting = false;
    element.disabled = false;
    element.textContent = '确认删除';
  }
}

function openCapture() {
  if (dialog.open) closeDialog();
  selectNotebookEntry();
}

function openGoalForm({ goalId }) {
  const goal = state.goals.find((item) => item.id === goalId);
  if (!goal) return;
  const { title, why, category } = goal;
  openDialog('goal-form', '调整这个方向。', `<p class="dialog-caption">先写下你在意的事。下一步可以很小，也可以暂时空着。</p>
    <form data-form="goal" data-id="${esc(goalId)}" class="form-stack">
      <label>我想做到什么<input name="title" maxlength="120" value="${esc(title)}" required placeholder="例如：做一个愿意分享的小作品" autofocus /></label>
      <label>为什么这件事对我重要<textarea name="why" maxlength="2000" placeholder="真正想得到什么？">${esc(why)}</textarea></label>
      <label>它属于<input name="category" maxlength="24" value="${esc(category)}" list="goal-category-options" placeholder="留空表示尚未分类" /><datalist id="goal-category-options">${[...new Set(state.goals.map((item) => item.category).filter(Boolean))].map((item) => `<option value="${esc(item)}"></option>`).join('')}</datalist></label>
      <div class="dialog-actions"><button class="button button-secondary" type="button" data-action="close-dialog">再想想</button><button class="button button-primary" type="submit">保存调整${icon('arrow')}</button></div></form>`);
}

function openComplete(id) {
  const action = state.actions.find((item) => item.id === id);
  if (!action) return;
  const completed = action.status === 'done';
  openDialog('complete', completed ? '给这一步，补一点具体的变化。' : '这一步，有了什么变化？', `<p class="dialog-caption">${completed ? '完成状态已经更新。可以再留下结果、反馈，或你学到的一件事。' : '留下结果、反馈，或你学到的一件事。也可以直接勾选完成，之后再补证据。'}</p>
    <div class="completion-action">${icon('check')}${esc(action.title)}</div><form data-form="complete" data-id="${esc(id)}" class="form-stack"><label>留一条进展证据<textarea name="content" maxlength="10000" required autofocus placeholder="我完成了什么？留下了怎样的结果？">${esc(action.artifact ? `完成了「${action.title}」，留下了这份草稿：\n\n${action.artifact.body}` : '')}</textarea></label><div class="completion-note">${icon('link')}这条证据会同时进入目标进展和随手记。</div><div class="dialog-actions"><button class="button button-secondary" type="button" data-action="close-dialog">${completed ? '稍后再补' : '先不标记'}</button><button class="button button-primary" type="submit">${completed ? '留下进展证据' : '完成并留下证据'}${icon('check')}</button></div></form>`);
}

function openReviewCorrection(id, key) {
  const range = reviewRangeFromKey(key);
  if (!range) return;
  ui.contentEditor = { key, content: buildReview(state, key.split(':')[0], 0, range).content };
  location.hash = href('reviews', 'edit', key);
}

function selectReviewRange(key) {
  const range = reviewRangeFromKey(key);
  if (!range) return false;
  const period = key.split(':')[0];
  const current = reviewRange(period);
  if (period === 'monthly') {
    const selectedDate = new Date(`${range.start}T12:00:00`);
    const currentDate = new Date(`${current.start}T12:00:00`);
    ui.reviewOffset = (selectedDate.getFullYear() - currentDate.getFullYear()) * 12
      + selectedDate.getMonth() - currentDate.getMonth();
  } else {
    // UTC date labels keep day offsets stable across daylight-saving changes.
    ui.reviewOffset = Math.round((Date.parse(`${range.start}T12:00:00Z`)
      - Date.parse(`${current.start}T12:00:00Z`)) / (86400000 * (period === 'weekly' ? 7 : 1)));
  }
  ui.reviewPeriod = period;
  ui.reviewExpanded = false;
  return true;
}

async function openSettingsDialog() {
  const hasDesktopSettings = Boolean(desktop?.dictationSettings && desktop?.updateDictationSettings);
  let polishEnabled = false;
  let dockEdge = 'left';
  let voiceState = { running: false, listening: false };
  if (desktop?.voiceAssistant) {
    try { voiceState = await desktop.voiceAssistant('state'); } catch {}
  }
  if (hasDesktopSettings) {
    try {
      const current = await desktop.dictationSettings();
      polishEnabled = current?.polishEnabled === true;
      if (current?.dockEdge === 'left' || current?.dockEdge === 'bottom' || current?.dockEdge === 'right') {
        dockEdge = current.dockEdge;
      }
    } catch {
      notifyError('读取实时转录设置失败');
    }
  }
  const wandGlyph = `<svg viewBox="0 0 24 24" width="16" height="16" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M15 4V2"/><path d="M15 16v-2"/><path d="M8 9h2"/><path d="M20 9h2"/><path d="M17.8 11.8 19 13"/><path d="M15 9h.01"/><path d="M17.8 6.2 19 5"/><path d="m3 21 9-9"/><path d="M12.2 6.2 11 5"/></svg>`;
  const dockGlyph = `<svg viewBox="0 0 24 24" width="16" height="16" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><rect x="3" y="4" width="18" height="16" rx="3"/><line x1="9" y1="4" x2="9" y2="20"/></svg>`;
  const dockOptions = [
    ['left', '左侧'],
    ['bottom', '底部'],
    ['right', '右侧'],
  ];
  openDialog(
    'settings',
    '设置',
    `<section class="app-settings-section" aria-label="实时转录">
      <h2 class="app-settings-group-title">实时转录</h2>
      <div class="app-settings-group">
        <div class="app-settings-row">
          <span class="app-settings-icon">${wandGlyph}</span>
          <div class="app-settings-copy">
            <strong><label for="dictation-polish">实时转录润色</label></strong>
            <p id="dictation-polish-description">${hasDesktopSettings
              ? '关闭时直接写入识别结果。开启后，录音结束时会润色文字。'
              : '此开关仅在 Siada 桌面客户端中生效。'}</p>
          </div>
          <label class="app-settings-switch">
            <input type="checkbox" role="switch" id="dictation-polish" data-setting="dictation-polish" aria-describedby="dictation-polish-description" ${polishEnabled ? 'checked' : ''} ${hasDesktopSettings ? '' : 'disabled'} />
            <span class="app-settings-switch-track" aria-hidden="true"></span>
          </label>
        </div>
        <div class="app-settings-row">
          <span class="app-settings-icon">${dockGlyph}</span>
          <div class="app-settings-copy">
            <strong>悬浮条停靠位置</strong>
            <p>也可直接拖动屏幕边缘悬浮条切换位置。</p>
          </div>
          <div class="app-settings-segmented" role="group" aria-label="悬浮条停靠位置">
            ${dockOptions.map(([edge, label]) => `<button type="button" class="app-settings-segment" data-setting="dictation-dock" data-edge="${edge}" aria-pressed="${dockEdge === edge ? 'true' : 'false'}" ${hasDesktopSettings ? '' : 'disabled'}>${label}</button>`).join('')}
          </div>
        </div>
      </div>
      <p class="app-settings-footnote">按住 <kbd>fn</kbd> 开始语音转录，松开自动上屏。</p>
      ${desktop?.voiceAssistant ? `<h2 class="app-settings-group-title">Siada 语音助手</h2>
      <div class="app-settings-group">
        <div class="app-settings-row">
          <span class="app-settings-icon">${icon('settings')}</span>
          <div class="app-settings-copy"><strong>模型与 API Key</strong><p>使用自己的视觉模型服务，配置 API 地址、模型名称与 Key。</p></div>
          <button type="button" class="button button-secondary" data-voice-assistant="settings">配置</button>
        </div>
        <div class="app-settings-row">
          <span class="app-settings-icon">${dockGlyph}</span>
          <div class="app-settings-copy"><strong>监听状态</strong><p data-voice-status aria-live="polite">${voiceState.listening ? '正在监听' : voiceState.running ? '已暂停' : '已退出'}</p></div>
          <div class="app-settings-segmented" role="group" aria-label="语音助手控制">
            <button type="button" class="app-settings-segment" data-voice-assistant="listen" ${voiceState.listening ? 'disabled' : ''}>开始</button>
            <button type="button" class="app-settings-segment" data-voice-assistant="pause" ${voiceState.listening ? '' : 'disabled'}>暂停</button>
            <button type="button" class="app-settings-segment" data-voice-assistant="quit" ${voiceState.running ? '' : 'disabled'}>退出</button>
          </div>
        </div>
      </div>
      <p class="app-settings-footnote">点击停靠栏第三个图标开始或暂停，<kbd>⌃ Space</kbd> 快速切换；右键可配置模型或退出。暂停会停止麦克风、屏幕采集及当前任务。</p>` : ''}
    </section>`,
  );
}

function openGuide() {
  openDialog('guide', '把想法，慢慢变成现实。', `<p class="dialog-caption">试着走一遍从记录到行动的路径，看看怎样的主动协作更适合你。</p>
    <div class="guide-steps">${[
      ['pencil', '随手留下一句话', '记录经历、感受和新认识。提示句可以跳过，重要的事也可以保存后再标记。', 'journal'],
      ['target', '把一小步走完', '勾选待办，目标进度立即变化。也可以准备示例草稿、补充证据，或取消完成。', 'goals'],
      ['reviews', '回看自己的变化', '日、周、月各自回看经历与变化；原文可查，理解可纠正。', 'reviews'],
    ].map(([symbol, title, text, page], index) => `<a href="#${page}" class="guide-step"><span>${icon(symbol)}</span><div><small>0${index + 1}</small><h3>${title}</h3><p>${text}</p></div>${icon('arrow')}</a>`).join('')}</div>
    <div class="demo-explanation">${icon('info')}这个体验空间使用虚构记录。主题整理和草稿准备为模拟流程；随手记默认模拟判断，配置模型后可连接真实小模型。记录仅保存在当前浏览器。</div>
    <div class="guide-footer"><span><kbd>⌘ K</kbd> 与 Siada 对话 &nbsp; <kbd>N</kbd> 记一下</span><button class="text-button subtle" data-action="reset-show">${icon('reset')}重置体验数据</button></div>
    ${ui.confirmReset ? `<div class="reset-confirm"><p>重置后，将清除你在此 demo 中新增的记录、目标和操作，恢复初始示例。</p><div class="dialog-actions"><button class="button button-secondary" data-action="reset-cancel" autofocus>保留当前内容</button><button class="button button-primary" data-action="reset-confirm">确认重置</button></div></div>` : ''}`, true);
}

// Event handlers keep record admission immediate; enrichment runs after the receipt.
function filterWorkspacePicker(field) {
  const picker = field.closest('[popover]');
  const query = field.value.trim().toLowerCase();
  let hasMatches = false;
  for (const option of picker.querySelectorAll('[data-workspace]')) {
    const matches = `${option.dataset.workspace}\n${option.querySelector('strong').textContent}`.toLowerCase().includes(query);
    option.closest('li').hidden = !matches;
    hasMatches ||= matches;
  }
  picker.querySelector('[role="status"]').hidden = hasMatches;
}

function renderKeepingFocus() {
  const active = document.activeElement;
  const workspacePicker = app.querySelector('#conversation-workspace-picker:popover-open');
  const workspaceSearch = workspacePicker?.querySelector('input').value;
  const focusedWorkspace = active?.closest('#conversation-workspace-picker [data-workspace]')?.dataset.workspace;
  const focusedBrowse = active?.matches('.conversation-workspace-browse');
  const viewMenuOpen = app.querySelector('#conversation-view-menu')?.matches(':popover-open');
  const focusedViewOption = active?.closest('#conversation-view-menu button')?.dataset.value;
  const statusDetails = app.querySelector('#conversation-status-details:popover-open');
  const statusScroll = statusDetails?.scrollTop;
  const focusedStatus = active?.matches('.conversation-status-trigger') || statusDetails?.contains(active);
  const richCapture = active?.closest('[data-capture-editor]')?.closest('form')?.elements.content;
  const input = (richCapture || active)?.dataset?.input;
  const start = active?.selectionStart;
  const end = active?.selectionEnd;
  const direction = active?.selectionDirection;
  const feed = app.querySelector('#conversation-feed');
  const focusedDetail = feed?.contains(active) && active.matches('details[data-ac-detail] > summary')
    ? active.parentElement.dataset.acDetail : '';
  const focusedMessage = active?.matches('.conversation-message-toggle') && active.getAttribute('aria-controls');
  const feedTop = feed?.scrollTop;
  const atEnd = feed && isAtConversationEnd(feed);
  const historyTop = app.querySelector('#conversation-history-list')?.scrollTop;
  if (render() === false) return;
  const nextFeed = app.querySelector('#conversation-feed');
  if (nextFeed && typeof feedTop === 'number') {
    nextFeed.scrollTop = atEnd ? nextFeed.scrollHeight : feedTop;
    updateConversationScrollState(nextFeed);
    if (focusedDetail) {
      nextFeed.querySelector(`details[data-ac-detail="${CSS.escape(focusedDetail)}"] > summary`)?.focus({ preventScroll: true });
    }
    if (focusedMessage) {
      document.getElementById(focusedMessage)?.nextElementSibling.focus({ preventScroll: true });
    }
  }
  const nextHistory = app.querySelector('#conversation-history-list');
  if (nextHistory && historyTop) nextHistory.scrollTop = historyTop;
  if (workspacePicker) {
    const picker = app.querySelector('#conversation-workspace-picker');
    if (picker && !picker.previousElementSibling.disabled) {
      const field = picker.querySelector('input');
      field.value = workspaceSearch;
      filterWorkspacePicker(field);
      picker.showPopover({ source: picker.previousElementSibling });
      if (focusedWorkspace) picker.querySelector(`[data-workspace="${CSS.escape(focusedWorkspace)}"]`)?.focus();
      if (focusedBrowse) picker.querySelector('.conversation-workspace-browse')?.focus();
    }
  }
  if (input && !dialog.open) {
    const field = app.querySelector(`[data-input="${input}"]`);
    if (field && captureEditorTarget(field) !== document.activeElement) {
      if (field.id === 'journal-capture') focusJournalComposer();
      else focusCaptureEditor(field);
      if (!field.hidden && typeof start === 'number' && field.setSelectionRange) field.setSelectionRange(start, end, direction);
    }
  }
  if (viewMenuOpen) {
    const menu = app.querySelector('#conversation-view-menu');
    if (menu && !menu.closest('[hidden]')) {
      menu.showPopover({ source: menu.previousElementSibling });
      if (focusedViewOption) menu.querySelector(`[data-value="${focusedViewOption}"]`)?.focus();
    }
  }
  if (statusDetails || focusedStatus) {
    const details = app.querySelector('#conversation-status-details');
    if (details && (!statusDetails || details.dataset.sessionId === statusDetails.dataset.sessionId)) {
      const trigger = details.previousElementSibling;
      if (focusedStatus) trigger.focus({ preventScroll: true });
      if (statusDetails) {
        details.showPopover({ source: trigger });
        details.scrollTop = statusScroll;
      }
    }
  }
  applyWorkspaceRestore();
}

function enqueueTopicEnrichment(entryId) {
  const generation = ui.generation;
  setTimeout(() => {
    if (generation !== ui.generation || !enrichEntryTopics(state, entryId)) return;
    save();
    const [page, id] = route();
    if ((!id && ['journal', 'reviews'].includes(page)) || !page || id === entryId) renderKeepingFocus();
  }, 850);
}

function artifactFor(action) {
  const templates = state.simulation?.artifacts;
  const category = state.goals.find((goal) => goal.id === action.goalId)?.category;
  const template = templates?.[action.goalId] || templates?.[category] || templates?.default;
  if (!template) return null;
  const fields = { title: action.title, description: action.description, plan: action.plan.map((step) => `- ${step}`).join('\n') };
  const fill = (value) => value.replace(/\{(title|description|plan)\}/g, (_, key) => fields[key]);
  return {
    title: fill(template.title),
    body: fill(template.body),
    createdAt: new Date().toISOString(),
  };
}

function prepareArtifact(id) {
  const action = state.actions.find((item) => item.id === id);
  if (!action || action.status === 'done' || ui.jobs[id]) return;
  const generation = ui.generation;
  ui.jobs[id] = { step: 0 };
  render();
  [650, 1300].forEach((delay, index) => setTimeout(() => {
    if (generation !== ui.generation || !ui.jobs[id]) return;
    ui.jobs[id].step = index + 1;
    if (route()[0] === 'actions' && route()[1] === id) render();
  }, delay));
  setTimeout(() => {
    if (generation !== ui.generation) return;
    const current = state.actions.find((item) => item.id === id);
    delete ui.jobs[id];
    if (!current) return;
    current.artifact = artifactFor(current);
    save();
    renderKeepingFocus();
    notify(current.artifact ? '一个可以修改的起点，已经留在这一步里。' : '这一步还没有准备好的草稿。', current.artifact ? '看看草稿' : '', () => {
      location.hash = href('actions', id);
    });
  }, 1900);
}

function downloadText(filename, content, mimeType = 'text/markdown') {
  const url = URL.createObjectURL(new Blob([content], { type: `${mimeType};charset=utf-8` }));
  const link = document.createElement('a');
  link.href = url;
  link.download = filename.replace(/[\\/:*?"<>|]/g, '-');
  document.body.append(link);
  link.click();
  link.remove();
  setTimeout(() => URL.revokeObjectURL(url), 1000);
}

function exportReview() {
  const review = reviewData();
  downloadText(`Siada-${REVIEW_PERIODS[ui.reviewPeriod].label}-${review.range.start}.md`, reviewMarkdown(state, review));
  notify('回顾已保存为 Markdown 文件。');
}

function initTopicToolbars(root) {
  if ('focusGroup' in HTMLElement.prototype) return;
  for (const bar of root.querySelectorAll('.topic-actions-bar[role="toolbar"]')) {
    const getItems = () => Array.from(bar.querySelectorAll('.review-control')).filter(
      (item) => !item.disabled && !item.closest('[popover]'),
    );
    const initial = getItems();
    initial.forEach((item, index) => { item.tabIndex = index ? -1 : 0; });
    bar.addEventListener('focusin', ({ target }) => {
      const items = getItems();
      if (!items.includes(target)) return;
      items.forEach((item) => { item.tabIndex = item === target ? 0 : -1; });
    });
    bar.addEventListener('keydown', (event) => {
      const items = getItems();
      const index = items.indexOf(event.target);
      if (index < 0) return;
      const rtl = getComputedStyle(bar).direction === 'rtl';
      const steps = { ArrowRight: rtl ? -1 : 1, ArrowLeft: rtl ? 1 : -1 };
      let next = -1;
      if (event.key in steps) next = (index + steps[event.key] + items.length) % items.length;
      else if (event.key === 'Home') next = 0;
      else if (event.key === 'End') next = items.length - 1;
      if (next < 0) return;
      event.preventDefault();
      items[next].focus();
    });
  }
}

bindGoalMenu();
document.addEventListener('toggle', (event) => {
  const menu = event.target;
  if (state?.formal && menu.isConnected && menu.matches('details[data-fg-options]')) {
    void goalsClient.openOptions(menu);
  }
  if (state?.formal && menu.isConnected && menu.matches('details[data-fg-todo-goal]')) {
    void goalsClient.openCardTodos(menu);
  }
  if (menu.id === 'conversation-workspace-picker' && menu.isConnected && !menu.matches(':popover-open')) {
    const field = menu.querySelector('input');
    field.value = '';
    filterWorkspacePicker(field);
    return;
  }
  if (menu.id === 'topic-more-menu' && menu.isConnected) {
    const trigger = app.querySelector('[popovertarget="topic-more-menu"]');
    const open = menu.matches(':popover-open');
    trigger?.setAttribute('aria-expanded', String(open));
    if (open && trigger && !CSS.supports('position-area', 'block-end')) {
      const t = trigger.getBoundingClientRect();
      const m = menu.getBoundingClientRect();
      const below = t.bottom + 6 + m.height <= innerHeight;
      menu.style.top = `${Math.max(8, below ? t.bottom + 6 : t.top - 6 - m.height)}px`;
      menu.style.left = `${Math.max(8, Math.min(t.right - m.width, innerWidth - m.width - 8))}px`;
    }
    return;
  }
  if (menu.id !== 'conversation-view-menu' || !menu.isConnected) return;
  const trigger = menu.previousElementSibling;
  const open = menu.matches(':popover-open');
  trigger.setAttribute('aria-expanded', String(open));
  if (open && trigger.hasAttribute('data-enter-menu')) {
    menu.querySelector('button').focus({ preventScroll: true });
  }
  trigger.removeAttribute('data-enter-menu');
}, true);

document.addEventListener('focusout', (event) => {
  const picker = event.target.closest('.conversation-view-picker');
  if (picker && event.relatedTarget && !picker.contains(event.relatedTarget)) {
    picker.querySelector(':popover-open')?.hidePopover();
  }
});

document.addEventListener('click', (event) => {
  if (state?.formal) goalsClient.dismissTodoHighlight(event.target);
}, true);

document.addEventListener('click', (event) => {
  const fileButton = event.target.closest('[data-file-action]');
  if (fileButton && !event.defaultPrevented) {
    runFileAction(fileButton.closest('[data-file-reference]').dataset.fileReference, fileButton.dataset.fileAction, fileButton);
    return;
  }
  const fileLink = event.target.closest('a[data-ac-file-preview]');
  if (fileLink && !event.defaultPrevented) {
    event.preventDefault();
    runFileAction(fileLink.href, 'open');
    return;
  }
  const link = workspaceLink(event);
  const selectedSession = link?.closest('#conversation-history-list');
  conversationClient.dismissHistorySearch(event.target, Boolean(selectedSession));
  if (!event.target.closest('.conversation-model')) conversationClient.dismissModels();
  const viewTrigger = event.target.closest('.conversation-view-trigger');
  if (viewTrigger) {
    viewTrigger.toggleAttribute('data-enter-menu', event.detail === 0);
    return;
  }
  if (!event.defaultPrevented && !event.target.closest(
    'a, button, input, select, textarea, label, summary, [contenteditable], [data-action], [data-note-card]',
  )) {
    const card = event.target.closest('.journal-link-card');
    if (card) {
      const selection = document.getSelection();
      if (selection && !selection.isCollapsed && selection.containsNode(card, true)) return;
      card.querySelector('a[data-card-link]')?.click();
      return;
    }
  }
  const element = event.target.closest('[data-action]');
  if (link?.matches('[data-detail-back], [data-workspace-return]')) {
    event.preventDefault();
    workspaceHistory.returnToSource(link.hash, link);
    return;
  }
  if (!element) {
    if (link) {
      event.preventDefault();
      if (dialog.open && link.hash === location.hash) closeDialog();
      if (!journalExpanded && link.matches('.siada-journal-nav-heading > a')) link.nextElementSibling.click();
      navigateWorkspace(link.hash, { trigger: link });
    }
    return;
  }
  const { action, id, value } = element.dataset;
  if (action === 'workspace-back' || action === 'workspace-forward') {
    if (action === 'workspace-back' && element.dataset.returnHash) returnFromDetail();
    else workspaceHistory.go(action === 'workspace-back' ? -1 : 1);
    return;
  }
  if (action === 'toggle-journal-nav') {
    journalExpanded = !journalExpanded;
    element.setAttribute('aria-expanded', String(journalExpanded));
    element.setAttribute('aria-label', `${journalExpanded ? '收起' : '展开'}随手记导航`);
    document.getElementById('journal-nav-children').hidden = !journalExpanded;
    return;
  }
  if (action === 'capture-source') {
    if (toggleCaptureSource(element.form)) resizeCapture(element.form.elements.content);
    else notify('这段 Markdown 含有仅能在源码模式编辑的格式。');
    return;
  }
  if (action === 'capture-format') {
    const field = element.form.elements.namedItem('content');
    if (!field.disabled && ui.captureComposition?.field !== field) applyCaptureFormat(field, value);
    return;
  }
  if (action === 'conversation-fullscreen') {
    event.preventDefault();
    setConversationFullscreen(!ui.conversationFullscreen);
    return;
  }
  if (action === 'conversation-scroll-end') {
    scrollConversationToEnd();
    app.querySelector('#conversation-feed')?.focus({ preventScroll: true });
    return;
  }
  if (action === 'ac-add-file') {
    element.form.querySelector('[data-input="ac-files"]').click();
    return;
  }
  if (action === 'ac-preview-file') {
    closeAttachmentHint();
    const file = conversationClient.draftFile(Number(element.dataset.index));
    if (file) void previewDraftFile(file).catch(() => notifyError('无法打开附件预览。'));
    return;
  }
  if (action === 'ac-history-view') {
    element.closest('[popover]').hidePopover();
    conversationClient.setHistoryView(element.dataset.setting, value);
    app.querySelector('.conversation-view-trigger')?.focus({ preventScroll: true });
    return;
  }
  if (action.startsWith('ac-')) {
    event.preventDefault();
    void conversationClient.click(element).catch((error) => notifyError(error.message));
    return;
  }
  if (state?.formal && action.startsWith('fr-')) {
    event.preventDefault();
    void reviewsClient.click(element).catch((error) => notifyError(error.message));
    return;
  }
  if (state?.formal && dailyPlanClient.owns() && action.startsWith('daily-plan-')) {
    if (action !== 'daily-plan-toggle') event.preventDefault();
    void dailyPlanClient.click(element).catch((error) => notifyError(error.message));
    return;
  }
  if (state?.formal && action.startsWith('fp-')) {
    event.preventDefault();
    element.closest('#topic-more-menu[popover]')?.hidePopover();
    void productionClient.click(element).catch((error) => notifyError(error.message));
    return;
  }
  if (state?.formal && action.startsWith('fg-')) {
    if (action !== 'fg-toggle-todo') event.preventDefault();
    void goalsClient.click(element).catch((error) => notifyError(error.message));
    return;
  }
  if (userMessages.owns() && action.startsWith('jm-')) {
    if (element.tagName === 'A' && !link) return;
    event.preventDefault();
    void userMessages.click(element).catch((error) => notifyError(error.message));
    return;
  }
  if (state?.formal && ['journal-topic', 'journal-day', 'clear-search', 'clear-journal'].includes(action)) {
    queueMicrotask(() => {
      ui.journalOffset = 0;
      void refreshFormalJournal().catch((error) => notifyError(error.message));
    });
  }
  if (element.tagName === 'A') event.preventDefault();
  if (action === 'retry-data') { void initializeWorkspace(); return; }
  if (!state || loading) return;
  switch (action) {
    case 'journal-toc': {
      const heading = element.closest('.journal-markdown')?.querySelector(`[data-toc-heading="${CSS.escape(value)}"]`);
      heading?.focus({ preventScroll: true });
      heading?.scrollIntoView({ block: 'start' });
      break;
    }
    case 'entry-reload': void refreshFormalJournal(); break;
    case 'journal-history': void openJournalHistory(id, element); break;
    case 'journal-resume':
      if (state.formal) {
        void journalClient.detail(id).then((entry) => {
          replaceFormalEntry(entry);
          entry.recording.paused = false;
          watchFormalEntry(entry);
        }).catch((error) => notifyError(error.message));
      } else openJournalQuestion(id);
      break;
    case 'journal-retry': {
      const entry = state.entries.find((item) => item.id === id);
      if (!entry) break;
      const retry = () => processJournalEntry(id, { finish: Boolean(entry.recording?.finishRequested) });
      if (entry.formal && entry.recording && entry.recording.phase !== 'tags' && !entry.recording.messages.length) {
        void journalClient.detail(id).then((updated) => {
          replaceFormalEntry(updated);
          return retry();
        }).catch((error) => notifyError(error.message));
      } else void retry();
      break;
    }
    case 'journal-cancel': {
      const entry = state.entries.find((item) => item.id === id);
      if (!entry?.pendingRecording || !entry.recording?.id) break;
      void (async () => {
        if (!await confirmAction('取消整理这条随手记？', '未完成的问答将被放弃。', '确认取消')) return;
        try {
          await journalClient.request(`/api/runs/${encodeURIComponent(entry.recording.id)}/cancel`, 'POST', {
            requestId: crypto.randomUUID(),
          });
          journalClient.unsubscribe(entry.id);
          state.entries = state.entries.filter((item) => item.id !== entry.id);
          if (route()[0] === 'journal' && route()[1] === id) location.hash = '#journal';
          else render();
          notify('已取消整理。');
        } catch (error) { notifyError(error.message); }
      })();
      break;
    }
    case 'journal-finish': {
      const entry = state.entries.find((item) => item.id === id);
      if (!entry || ui.journalRequests.has(id)) break;
      if (state.formal) {
        void (async () => {
          const draft = entry.recording.draft;
          if (draft?.trim()) {
            await formalCommand(id, 'answers', draft);
            if (entry.recording.status === 'error' || entry.recording.phase === 'summary') return;
            await new Promise((resolve) => setTimeout(resolve, 150));
          }
          if (entry.recording.phase === 'summary' || entry.recording.status === 'error') return;
          await formalCommand(id, 'finish');
        })();
        break;
      }
      const draft = entry.recording?.draft;
      if (draft?.trim()) answerJournalQuestion(entry, draft);
      else { entry.recording.status = 'checking'; entry.recording.revision += 1; }
      entry.recording.finishRequested = true;
      save();
      void processJournalEntry(id, { finish: true });
      break;
    }
    case 'capture': openCapture(); break;
    case 'capture-voice': void toggleJournalVoice(); break;
    case 'capture-markdown-add':
    case 'capture-markdown-folder':
      if (event.target.closest('.capture-tooltip')) break;
      if (ui.importingMarkdown) { notify('正在导入文档…'); break; }
      element.form.querySelector(`[data-input="capture-markdown-${action.endsWith('folder') ? 'folder' : 'file'}"]`).click();
      break;
    case 'capture-image-add':
      element.form.querySelector('[data-input="capture-images"]').click();
      break;
    case 'preview-journal-image': {
      const image = element.querySelector('img');
      const previewHash = location.hash;
      const preview = document.createElement('dialog');
      preview.className = 'journal-image-dialog';
      preview.setAttribute('aria-label', '图片预览');
      preview.setAttribute('closedby', 'any');
      preview.innerHTML = `<form method="dialog"><button class="icon-button" autofocus aria-label="关闭图片预览" title="关闭">${icon('close')}</button></form>`;
      const fullImage = new Image();
      fullImage.src = image.currentSrc || image.src;
      fullImage.alt = image.alt;
      preview.append(fullImage);
      document.body.append(preview);
      preview.addEventListener('close', () => {
        preview.remove();
        if (location.hash === previewHash && document.activeElement === document.body) {
          app.querySelector('#main-content')?.focus({ preventScroll: true });
        }
      }, { once: true });
      // Make the thumbnail the native return target even when pointer activation doesn't focus it.
      element.focus({ preventScroll: true });
      preview.showModal();
      break;
    }
    case 'capture-image-remove':
      ui.captureImages = ui.captureImages.filter((_, index) => index !== Number(value));
      ui.pendingImageCapture = null;
      renderKeepingFocus();
      app.querySelector('[data-action="capture-image-add"]')?.focus({ preventScroll: true });
      break;
    case 'entry-edit':
      if (route()[1] !== id) {
        ui.openEntryEditor = id;
        location.hash = href('journal', id);
        break;
      }
      ui.editingEntry = id;
      render();
      captureEditorTarget(app.querySelector('#entry-capture'))?.focus({ preventScroll: true });
      break;
    case 'entry-edit-cancel':
      if (ui.editingEntry !== id || ui.captureSaves.has(id)) break;
      ui.editingEntry = '';
      if (ui.captureComposition?.field.form === element.form) ui.captureComposition = null;
      if (ui.deferredCaptureDraft?.id === id) ui.deferredCaptureDraft = null;
      delete getJournalNotebook(state).drafts[id];
      save();
      render();
      (app.querySelector('[data-note-edit-body]') || app.querySelector('[data-action="entry-edit"]'))?.focus({ preventScroll: true });
      break;
    case 'capture-important': {
      const important = element.getAttribute('aria-pressed') !== 'true';
      element.form.dataset.important = String(important);
      element.classList.toggle('is-important', important);
      element.setAttribute('aria-pressed', String(important));
      element.innerHTML = `${icon('bookmark')}${important ? '已标重要' : '标为重要'}`;
      break;
    }
    case 'entry-important': {
      if (state.formal) {
        const entry = state.entries.find((item) => item.id === id);
        if (entry) void formalUpdate(id, { important: !entry.important });
        break;
      }
      const entry = toggleEntryImportant(state, id);
      if (!entry) break;
      save(); render();
      notify(entry.important ? '已标为重要，会出现在当时的日、周、月回顾里。' : '重要标记已取消。');
      break;
    }
    case 'topic-delete-confirm':
      void confirmTopicDelete(element);
      break;
    case 'entry-delete':
      void openEntryDelete(id, element);
      break;
    case 'entry-delete-confirm':
      void confirmEntryDelete(id, element);
      break;
    case 'journal-page':
      ui.journalOffset = Math.max(0, ui.journalOffset + Number(value) * JOURNAL_PAGE_SIZE);
      void refreshFormalJournal().catch((error) => notifyError(error.message));
      break;
    case 'entry-review': {
      const entry = state.entries.find((item) => item.id === id);
      if (!entry) break;
      selectReviewRange(reviewRange('weekly', 0, entry.occurredAt).key);
      if (location.hash === '#reviews') render(); else location.hash = '#reviews';
      break;
    }
    case 'open-settings': void openSettingsDialog(); break;
    case 'guide': openGuide(); break;
    case 'close-dialog': closeDialog(); break;
    case 'toast-action':
      ui.toastAction?.();
      toastElement.classList.remove('visible');
      break;
    case 'toast-close': toastElement.classList.remove('visible'); break;
    case 'goal-filter': ui.goalFilter = value; render(); break;
    case 'goal-view': ui.goalView = value; render(); break;
    case 'edit-goal': openGoalForm({ goalId: id }); break;
    case 'complete': openComplete(id); break;
    case 'toggle-action': {
      const item = state.actions.find((candidate) => candidate.id === id);
      const goal = state.goals.find((candidate) => candidate.id === item?.goalId);
      if (!item || !goal) break;
      const completed = item.status !== 'done';
      if (!setActionCompleted(state, id, completed)) break;
      save(); render();
      const progress = goalProgress(state, goal);
      notify(completed ? progress.done ? '关联待办全部完成，这个目标也完成了。' : `已完成。这个目标：${progress.completed} / ${progress.total} 个待办。` : '已恢复为待完成，目标进度已更新。',
        completed && !item.evidenceId ? '补一条证据' : '查看目标',
        () => { if (completed && !item.evidenceId) openComplete(id); else location.hash = href('goals', goal.id); });
      break;
    }
    case 'prepare': prepareArtifact(id); break;
    case 'edit-artifact': ui.editingArtifact = id; render(); document.querySelector('.artifact-editor')?.focus(); break;
    case 'download-artifact': {
      const artifact = state.actions.find((item) => item.id === id)?.artifact;
      if (artifact) downloadText(`${artifact.title}.md`, artifact.body);
      break;
    }
    case 'journal-sidebar':
      localStorage.setItem('journal-sidebar-visible', String(element.getAttribute('aria-expanded') !== 'true'));
      render();
      app.querySelector('.journal-sidebar-toggle:not([hidden] *)')?.focus();
      break;
    case 'journal-filter': ui.journalCategory = value; render(); break;
    case 'journal-type':
      element.closest('[popover]').hidePopover();
      app.querySelector('[data-input="journal-type"]').focus({ preventScroll: true });
      ui.journalType = value;
      if (state.formal) {
        clearTimeout(ui.journalSearchTimer);
        ui.journalOffset = 0;
        void refreshFormalJournal().catch((error) => notifyError(error.message));
      } else {
        renderKeepingFocus();
      }
      break;
    case 'journal-topic':
      ui.journalTopic = ui.journalTopic === value ? '' : value;
      ui.journalDay = ''; ui.journalRange = null; ui.journalCategory = '全部';
      if (ui.journalType === 'important') ui.journalType = '';
      if (route()[0] !== 'journal' || route()[1]) location.hash = '#journal';
      else render();
      break;
    case 'journal-day':
      ui.journalDay = ui.journalDay === value && route()[0] === 'journal' ? '' : value;
      ui.journalTopic = ''; ui.journalRange = null; ui.journalCategory = '全部';
      if (!state.formal) ui.journalType = '';
      if (route()[0] !== 'journal' || route()[1]) location.hash = '#journal';
      else render();
      break;
    case 'clear-search':
      clearTimeout(ui.journalSearchTimer);
      ui.journalSearch = '';
      app.querySelector('[data-input="journal-search"]').value = '';
      render();
      app.querySelector('[data-input="journal-search"]')?.focus({ preventScroll: true });
      break;
    case 'clear-journal':
      ui.journalDay = ''; ui.journalRange = null; ui.journalTopic = ''; ui.journalCategory = '全部'; ui.journalType = '';
      ui.journalSearch = '';
      ui.journalOffset = 0;
      if (state.formal) void refreshFormalJournal().catch((error) => notifyError(error.message));
      else render();
      break;
    case 'calendar-prev':
    case 'calendar-next': {
      const month = new Date(`${journalCalendarMonth()}-01T12:00:00`);
      month.setMonth(month.getMonth() + (action === 'calendar-prev' ? -1 : 1));
      displayJournalCalendarMonth(localDate(month).slice(0, 7));
      break;
    }
    case 'review-period': ui.reviewPeriod = value; ui.reviewOffset = 0; ui.reviewExpanded = false; render(); break;
    case 'review-prev': ui.reviewOffset -= 1; ui.reviewExpanded = false; render(); break;
    case 'review-next': if (ui.reviewOffset < 0) { ui.reviewOffset += 1; ui.reviewExpanded = false; render(); } break;
    case 'review-now': ui.reviewOffset = 0; ui.reviewExpanded = false; render(); break;
    case 'review-expand': ui.reviewExpanded = !ui.reviewExpanded; render(); break;
    case 'review-correct': openReviewCorrection(id, element.dataset.range); break;
    case 'review-topic':
      ui.journalTopic = value; ui.journalDay = ''; ui.journalRange = null; ui.journalCategory = '全部';
      if (ui.journalType === 'important') ui.journalType = '';
      if (location.hash === '#journal') render(); else location.hash = '#journal';
      break;
    case 'review-journal': {
      const range = reviewRange(ui.reviewPeriod, ui.reviewOffset);
      ui.journalDay = ''; ui.journalRange = range;
      ui.journalTopic = ''; ui.journalCategory = '全部';
      if (ui.journalType === 'important') ui.journalType = '';
      location.hash = '#journal';
      break;
    }
    case 'schedule': {
      const item = state.actions.find((candidate) => candidate.id === id);
      if (item) {
        item.scheduledAt = shiftDay(new Date(), 1);
        save(); render();
        notify('留到明天，给今天留一点空间。');
      }
      break;
    }
    case 'download-review': exportReview(); break;
    case 'add-evidence':
      openDialog('evidence', '留下一点看得见的变化。', `<form data-form="evidence" data-id="${esc(id)}" class="form-stack"><label>这件事，有了什么进展<textarea name="content" required maxlength="10000" autofocus placeholder="留下一份结果、一句反馈，或一个决定。"></textarea></label><p class="dialog-caption">证据用来保留变化。目标的完成进度由关联待办的勾选状态计算。</p><div class="dialog-actions"><button type="button" class="button button-secondary" data-action="close-dialog">先放一放</button><button type="submit" class="button button-primary">留下进展${icon('check')}</button></div></form>`);
      break;
    case 'add-action': {
      const goal = state.goals.find((item) => item.id === id);
      if (goal) openDialog('add-action', '下一步，可以很小。', `<form data-form="add-action" data-id="${esc(id)}" class="form-stack"><label>一个具体的动作<input name="title" maxlength="160" required autofocus placeholder="例如：为一个作品写一句介绍" /></label><label>做到什么就算完成<textarea name="description" maxlength="2000" placeholder="留下一个能看见的结果。"></textarea></label><div class="form-two"><label>大约需要几小时<input name="hours" type="number" min="0.5" max="8" step="0.5" value="1" required /></label><label>先留在哪一天<input name="scheduledAt" type="date" value="${localDate()}" required /></label></div><div class="dialog-actions"><button type="button" class="button button-secondary" data-action="close-dialog">再想想</button><button type="submit" class="button button-primary">留下下一步${icon('arrow')}</button></div></form>`);
      break;
    }
    case 'resolve-blocker': {
      const goal = state.goals.find((item) => item.id === id);
      if (!goal) break;
      openDialog('blocker', '把卡住的地方，说清一点。', `<form data-form="blocker" data-id="${esc(id)}" class="form-stack"><label>眼下卡住的原因<textarea name="content" maxlength="2000" placeholder="清楚了的话，也可以留空。">${esc(goal.blocker)}</textarea></label><div class="dialog-actions"><button type="button" class="button button-secondary" data-action="close-dialog">先放着</button><button type="submit" class="button button-primary">保存现在的理解${icon('check')}</button></div></form>`);
      break;
    }
    case 'reset-show': ui.confirmReset = true; openGuide(); break;
    case 'reset-cancel': ui.confirmReset = false; openGuide(); break;
    case 'reset-confirm':
      cancelJournalRequests();
      ui.generation += 1; ui.jobs = {};
      ui.journalCategory = '全部'; ui.journalTopic = ''; ui.journalDay = ''; ui.journalRange = null; ui.journalType = '';
      ui.reviewOffset = 0; ui.reviewExpanded = false; ui.goalFilter = 'active'; ui.confirmReset = false;
      state = loadState(seed, { fresh: true }); save(); closeDialog();
      if (location.hash === '#journal') render(); else location.hash = '#journal';
      notify('示例已恢复，可以重新走一遍。');
      break;
  }
});

document.addEventListener('contextmenu', (event) => {
  if (!globalThis.siadaDesktop?.fileAction || event.defaultPrevented) return;
  const target = event.target.closest('[data-file-reference], a[data-ac-file-preview]');
  if (!target) return;
  event.preventDefault();
  runFileAction(target.dataset.fileReference || target.href, 'menu');
});

document.addEventListener('submit', (event) => {
  const form = event.target.closest('[data-form]');
  if (!form) return;
  event.preventDefault();
  if (!state || loading) return;
  const fields = Object.fromEntries(new FormData(form));
  if (form.dataset.form.startsWith('ac-')) {
    void conversationClient.submit(form).catch((error) => notifyError(error.message));
    return;
  }
  if (state.formal && form.dataset.form.startsWith('fr-')) {
    void reviewsClient.submit(form);
    return;
  }
  if (state.formal && form.dataset.form.startsWith('fp-')) {
    void productionClient.submit(form);
    return;
  }
  if (state.formal && form.dataset.form.startsWith('fg-')) {
    void goalsClient.submit(form);
    return;
  }
  const { id, entry: entryId } = form.dataset;
  const content = String(fields.content || '').trim();
  switch (form.dataset.form) {
    case 'capture': submitCapture(form); break;
    case 'journal-answer': {
      if (state.formal) { void formalCommand(id, 'answers', String(fields.content || '')); break; }
      const entry = state.entries.find((item) => item.id === id);
      if (entry && !ui.journalRequests.has(id) && answerJournalQuestion(entry, content)) {
        delete entry.recording.finishRequested;
        save();
        void processJournalEntry(id);
      }
      break;
    }
    case 'content-edit': {
      const editor = ui.contentEditor;
      if (!editor) return;
      const next = fields.content;
      editor.content = next;
      const range = reviewRangeFromKey(editor.key);
      const review = range && buildReview(state, editor.key.split(':')[0], 0, range);
      const errors = proseErrors(next, review?.items.flatMap((item) => item.sourceIds));
      if (errors.length) {
        const message = form.querySelector('.editor-error');
        message.textContent = errors[0].message;
        message.hidden = false;
        message.scrollIntoView({ block: 'nearest' });
        return;
      }
      if (!range) return;
      state.reviewProseEdits ??= {};
      state.reviewProseEdits[range.key] = { content: next, savedAt: new Date().toISOString() };
      save();
      ui.contentEditor = undefined;
      location.hash = href('reviews', 'text', range.key);
      notify('已按你的理解保存，原始依据完整保留。');
      break;
    }
    case 'goal': {
      if (!String(fields.title || '').trim()) return;
      const goal = state.goals.find((item) => item.id === id);
      if (goal) {
        goal.title = fields.title.trim(); goal.why = fields.why.trim(); goal.category = fields.category;
        addEntry(state, { content: `调整了「${goal.title}」的方向：${goal.why}`, kind: '决定', category: goal.category, goalId: goal.id, source: '操作记录' });
        save(); closeDialog(); render(); notify('方向已调整，也留下了这一次变化。');
      }
      break;
    }
    case 'complete': {
      if (!content) return;
      const evidence = completeAction(state, id, content);
      if (evidence) {
        save(); closeDialog(); render();
        notify('这一步完成了，目标和回顾里都留下了证据。', '看看证据', () => { location.hash = href('journal', evidence.id); });
      }
      break;
    }
    case 'artifact': {
      const action = state.actions.find((item) => item.id === id);
      if (action?.artifact) {
        action.artifact.body = String(fields.body || '').slice(0, 10000);
        action.artifact.editedAt = new Date().toISOString();
        ui.editingArtifact = '';
        save(); render(); notify('草稿已按你的想法更新。');
      }
      break;
    }
    case 'evidence': {
      const goal = state.goals.find((item) => item.id === id);
      if (goal && content) {
        addEntry(state, { content, kind: '进展', category: goal.category, goalId: goal.id, source: '进展补记' });
        save(); closeDialog(); render(); notify('这份变化，已经作为进展证据留下。');
      }
      break;
    }
    case 'add-action': {
      const created = addAction(state, id, {
        title: String(fields.title || ''), description: String(fields.description || ''),
        hours: Number(fields.hours), scheduledAt: fields.scheduledAt,
      });
      if (!created) return;
      save(); closeDialog(); render(); notify('下一小步已经留下，不必一下子走完所有路。');
      break;
    }
    case 'blocker': {
      const goal = state.goals.find((item) => item.id === id);
      if (goal) {
        goal.blocker = content;
        addEntry(state, { content: `「${goal.title}」${content ? `目前卡住的原因：${content}` : '眼下的阻塞已经澄清，可以继续下一小步。'}`, kind: '决定', category: goal.category, goalId: id, source: '操作记录' });
        save(); closeDialog(); render(); notify('现在的理解，已经留在这个方向里。');
      }
      break;
    }
  }
});

function savedCaptureDraft(notebook, entry) {
  return entry ? notebook.drafts[entry.id] ?? journalInput(entry) : notebook.draft;
}

function saveCaptureDraft(field) {
  const form = field.form;
  const id = form.dataset.id || '';
  const notebook = getJournalNotebook(state);
  if (id) notebook.drafts[id] = field.value;
  else notebook.draft = field.value;
  if (ui.deferredCaptureDraft?.id === id) ui.deferredCaptureDraft = null;
  const status = form.querySelector('[data-notebook-status]');
  if (status) status.textContent = '草稿已保留';
  resizeCapture(field);
  save();
}

function setJournalSearch(value) {
  ui.journalSearch = value;
  ui.journalOffset = 0;
  ui.journalLoad += 1;
  clearTimeout(ui.journalSearchTimer);
  ui.journalSearchTimer = setTimeout(() => {
    const [page, id] = route();
    if (page === 'journal' && !id) {
      void refreshFormalJournal().catch((error) => notifyError(error.message));
    }
  }, 250);
}

function captureField(target) {
  return target.closest('[data-capture-editor]')?.closest('form').elements.content
    || (target.dataset.input === 'capture' ? target : null);
}

document.addEventListener('mousedown', (event) => {
  if (event.target.closest('.capture-markdown-tools button')
      && document.activeElement.closest('[data-capture-editor]')) event.preventDefault();
});

document.addEventListener('siada-capture-insert-text', (event) => {
  const form = event.target.closest('form[data-form="capture"]');
  if (form && typeof event.detail?.text === 'string') insertCaptureText(form, event.detail.text, event.detail.append);
});

document.addEventListener('focusin', (event) => {
  if (event.target.id === 'talk-input') conversationClient.updateCommandMenu(event.target);
  else conversationClient.dismissCommands(app.querySelector('#conversation-command-list'));
});

app.addEventListener('selectionchange', (event) => {
  if (event.target.id === 'talk-input') conversationClient.updateCommandMenu(event.target);
});

document.addEventListener('pointerdown', (event) => {
  if (!event.target.closest('.conversation-composer')) {
    conversationClient.dismissCommands(app.querySelector('#conversation-command-list'));
  }
}, true);

app.addEventListener('mousedown', (event) => {
  if (event.button === 0 && event.target.closest('[data-action="ac-command"]')) event.preventDefault();
});

app.addEventListener('mousemove', (event) => {
  const option = event.target.closest('[data-action="ac-command"]');
  if (option) conversationClient.hoverCommand(option);
});

document.addEventListener('compositionstart', (event) => {
  if (event.target.id === 'talk-input') {
    const field = event.target;
    ui.conversationComposition = { field, route: location.hash };
    // Keep native field sizing from growing on uncommitted IME text.
    field.style.blockSize = getComputedStyle(field).blockSize;
    field.dataset.composing = '';
    conversationClient.updateCommandMenu(field);
    return;
  }
  const field = captureField(event.target);
  if (!state || !field) return;
  ui.captureComposition = { field, route: location.hash, initial: field.value };
});

document.addEventListener('compositionend', (event) => {
  if (event.target.id === 'talk-input') {
    const composition = ui.conversationComposition;
    event.target.style.removeProperty('block-size');
    delete event.target.dataset.composing;
    if (composition?.field !== event.target) return;
    ui.conversationComposition = null;
    if (composition.route !== location.hash) return;
    syncConversationDraft(event.target);
    // Wait for any final input event before rebuilding the conversation.
    if (composition.renderPending) requestAnimationFrame(() => {
      if (location.hash === composition.route) renderKeepingFocus();
    });
    return;
  }
  if (event.target.dataset.input === 'ac-history-search') {
    conversationClient.searchHistory(event.target.value);
    return;
  }
  if (event.target.dataset.input === 'goal-search' && state?.formal) {
    goalsClient.setSearch(event.target.value);
    return;
  }
  if (event.target.dataset.input === 'journal-search' && state?.formal) {
    setJournalSearch(event.target.value);
    return;
  }
  const composition = ui.captureComposition;
  const field = captureField(event.target);
  if (!composition || composition.field !== field) return;
  ui.captureComposition = null;
  if (field.value !== composition.initial) saveCaptureDraft(field);
  if (composition.voiceText) requestAnimationFrame(() => {
    const current = app.querySelector('#journal-capture');
    if (current && location.hash === composition.route && !appendJournalTranscript(current, composition.voiceText)) {
      notifyError('输入框空间不足。');
    }
  });
  // Let a browser that emits its final input after compositionend finish first.
  if (composition.renderPending) requestAnimationFrame(() => {
    if (location.hash === composition.route) renderKeepingFocus();
  });
});

document.addEventListener('input', (event) => {
  const { input } = event.target.dataset;
  if (input === 'goal-search' && state?.formal && !event.isComposing) {
    goalsClient.setSearch(event.target.value);
  }
  if (event.target.closest('[data-form="fr-content-edit"]')) reviewsClient.setDraft(event.target.value);
  if (event.target.closest('[data-form="content-edit"]') && ui.contentEditor) ui.contentEditor.content = event.target.value;
  if (state?.formal && event.target.dataset.reviewDraft) {
    try { localStorage.setItem(`review-draft:${event.target.dataset.reviewDraft}`, event.target.value); } catch {}
  }
  if (input === 'journal-search' && state?.formal && !event.isComposing) setJournalSearch(event.target.value);
  if (input === 'ac-draft' && !event.isComposing && ui.conversationComposition?.field !== event.target) {
    syncConversationDraft(event.target);
  }
  if (input === 'ac-workspace-search') filterWorkspacePicker(event.target);
  if (input === 'ac-history-search' && !event.isComposing) conversationClient.searchHistory(event.target.value);
  if (input === 'ac-model-search') conversationClient.searchModels(event.target.value);
  if (input === 'journal-answer' && state) {
    const entry = state.entries.find((item) => item.id === event.target.dataset.id);
    if (entry?.recording) { entry.recording.draft = event.target.value; save(); }
  }
  if (input === 'capture' && state) {
    syncCaptureEditor(event.target);
    if (event.isComposing || ui.captureComposition?.field === event.target) resizeCapture(event.target);
    else saveCaptureDraft(event.target);
  }
  if (input === 'topic-supplement') {
    productionClient.supplementDraft(event.target.value);
    resizeCapture(event.target);
  }
});

document.addEventListener('focusout', (event) => {
  const draft = ui.deferredCaptureDraft;
  const form = event.target.closest('[data-form="capture"]');
  if (!form || form.contains(event.relatedTarget)) return;
  if (draft?.id !== (form.dataset.id || '')) return;
  queueMicrotask(() => {
    const field = app.querySelector('[data-input="capture"]');
    if (ui.deferredCaptureDraft !== draft || !field || field.form.contains(document.activeElement)) return;
    ui.deferredCaptureDraft = null;
    const entry = state.entries.find((item) => item.id === draft.id);
    const notebook = getJournalNotebook(state);
    field.value = savedCaptureDraft(notebook, entry);
    syncCaptureEditor(field);
    const status = field.form.querySelector('[data-notebook-status]');
    if (status) status.textContent = (entry ? Object.hasOwn(notebook.drafts, draft.id) : Boolean(field.value))
      ? '草稿已保留' : entry ? '已保存' : JOURNAL_CAPTURE_HINT;
    resizeCapture(field);
  });
});
window.matchMedia('(min-width: 821px)').addEventListener('change', () => {
  if (state && route()[0] === 'talk') renderKeepingFocus();
});
window.addEventListener('resize', () => {
  const field = app.querySelector('#talk-input');
  if (field) conversationClient.updateCommandMenu(field);
});
app.addEventListener('scroll', (event) => {
  if (event.target.id === 'conversation-feed') {
    updateConversationScrollState(event.target);
    if (toastElement.hasAttribute('data-conversation-file-error')) {
      toastElement.classList.remove('visible');
      toastElement.removeAttribute('data-conversation-file-error');
    }
  } else if (event.target.matches('.journal-home .notebook-index')) trackJournalScroll(event.target);
  else if (event.target.matches('#conversation-command-options, #conversation-history-list')) {
    conversationClient.updateListOverflow(event.target);
  }
}, true);

matchMedia('(min-width: 821px)').addEventListener('change', () => {
  if (route()[0] === 'talk') renderKeepingFocus();
});

const columnWidths = {
  navigation: [72, 427], conversation: [176, 460],
  goals: [176, 460], notebook: [176, 460],
};
let columnDrag;

function resizeColumn(handle, width) {
  const column = handle.dataset.resizeColumn;
  const [min, max] = columnWidths[column];
  app.style.setProperty(`--${column}-width`, `${Math.max(min, Math.min(max, Math.round(width)))}px`);
}

app.addEventListener('pointerdown', (event) => {
  const handle = event.target.closest('[data-resize-column]');
  if (!handle || event.button !== 0) return;
  event.preventDefault();
  app.setPointerCapture(event.pointerId);
  columnDrag = { handle, startX: event.clientX, width: handle.parentElement.getBoundingClientRect().width };
});
app.addEventListener('pointermove', (event) => {
  if (!columnDrag || !app.hasPointerCapture(event.pointerId)) return;
  resizeColumn(columnDrag.handle, columnDrag.width + event.clientX - columnDrag.startX);
});
app.addEventListener('lostpointercapture', () => { columnDrag = undefined; });
app.addEventListener('keydown', (event) => {
  const handle = event.target.closest('[data-resize-column]');
  if (!handle || !['ArrowLeft', 'ArrowRight'].includes(event.key)) return;
  event.preventDefault();
  resizeColumn(handle, handle.parentElement.getBoundingClientRect().width + (event.key === 'ArrowLeft' ? -8 : 8));
});

document.addEventListener('toggle', (event) => {
  if (event.target.dataset?.acDetail && event.target.isConnected) {
    conversationClient.toggleDetail(event.target.dataset.acDetail, event.target.open);
  }
  if (event.target.dataset?.topicHistory && event.target.open) {
    void productionClient.loadHistory(event.target);
  }
}, true);

app.addEventListener('focusin', (event) => {
  const answer = event.target.closest('.from-user .conversation-answer[data-collapsed]');
  if (answer && event.target.getBoundingClientRect().bottom > answer.getBoundingClientRect().bottom) {
    answer.nextElementSibling.click();
  }
});

document.addEventListener('change', (event) => {
  const input = event.target.dataset.input;
  if (input === 'ac-files') {
    try { conversationClient.addFiles(event.target.files); }
    catch (error) { notifyError(error.message); }
    event.target.value = '';
    return;
  }
  if (input === 'daily-plan-date' && state?.formal && dailyPlanClient.owns()) {
    void dailyPlanClient.setDate(event.target.value);
    return;
  }
  if (input === 'capture-markdown-file' || input === 'capture-markdown-folder') {
    void importMarkdown(event.target);
    return;
  }
  if (input === 'capture-images') {
    const files = [...event.target.files];
    event.target.value = '';
    void addCaptureImages(files);
    return;
  }
  switch (input) {
    default: return;
  }
  if (state.formal) {
    ui.journalOffset = 0;
    void refreshFormalJournal().catch((error) => notifyError(error.message));
  } else {
    renderKeepingFocus();
  }
});

document.addEventListener('paste', (event) => {
  const pastedFiles = event.clipboardData?.files;
  if (!pastedFiles?.length) return;
  if (event.target.id === 'talk-input') {
    event.preventDefault();
    try { conversationClient.addFiles(pastedFiles); }
    catch (error) { notifyError(error.message); }
    return;
  }
  if (!state?.formal || captureField(event.target)?.id !== 'journal-capture') return;
  const files = [...pastedFiles].filter((file) => file.type.startsWith('image/'));
  if (!files.length) return;
  event.preventDefault();
  void addCaptureImages(files);
});

for (const type of ['dragover', 'drop']) {
  document.addEventListener(type, (event) => {
    const capture = event.target.closest('form[data-form="capture"]');
    if (capture?.querySelector('[data-input="capture-images"]') && event.dataTransfer.types.includes('Files')) {
      event.preventDefault();
      if (type === 'drop') {
        const images = Array.from(event.dataTransfer.files).filter(file => file.type.startsWith('image/'));
        if (images.length) void addCaptureImages(images);
      }
      return;
    }
    if (!event.target.closest('.conversation-composer') || !event.dataTransfer.types.includes('Files')) return;
    event.preventDefault();
    if (type === 'drop') {
      try { conversationClient.addFiles(event.dataTransfer.files); }
      catch (error) { notifyError(error.message); }
    }
  });
}

document.addEventListener('keydown', (event) => {
  if (!state || loading) return;
  if (event.target.closest('dialog:modal:not(#dialog)')) return;
  if (event.isComposing || event.keyCode === 229 || ui.conversationComposition?.field === event.target) return;
  if (event.target.id === 'talk-input' && conversationClient.commandKey(event)) return;
  const workspacePicker = event.target.closest('.conversation-workspace-bar')?.querySelector(':popover-open');
  if (workspacePicker && event.key === 'Escape') {
    event.preventDefault();
    workspacePicker.hidePopover();
    workspacePicker.previousElementSibling.focus();
    return;
  }
  if (workspacePicker && event.target.matches('[data-input="ac-workspace-search"]')
      && ['ArrowDown', 'Enter'].includes(event.key)) {
    event.preventDefault();
    const first = workspacePicker.querySelector('li:not([hidden]) button');
    if (event.key === 'Enter') first?.click();
    else (first || workspacePicker.querySelector('.conversation-workspace-browse'))?.focus();
    return;
  }
  const models = event.target.closest('#conversation-model-list');
  if (models && event.key === 'Escape') {
    event.preventDefault();
    app.querySelector('[data-action="ac-models"]')?.click();
    return;
  }
  if (models && ['ArrowDown', 'ArrowUp', 'Enter'].includes(event.key)) {
    const choices = [...models.querySelectorAll('button:enabled')];
    if (event.key === 'Enter' && event.target.matches('input')) {
      event.preventDefault();
      choices[0]?.click();
    } else if (choices.length && event.key !== 'Enter') {
      event.preventDefault();
      const current = choices.indexOf(event.target);
      const delta = event.key === 'ArrowDown' ? 1 : -1;
      choices[current < 0 ? (delta > 0 ? 0 : choices.length - 1)
        : (current + delta + choices.length) % choices.length].focus();
    }
    return;
  }
  const viewPicker = event.target.closest('.conversation-view-picker');
  if (viewPicker) {
    const trigger = viewPicker.querySelector('button');
    const menu = viewPicker.querySelector('[popover]');
    const open = menu.matches(':popover-open');
    if (event.target === trigger && event.key === 'ArrowDown') {
      event.preventDefault();
      if (open) menu.querySelector('button').focus({ preventScroll: true });
      else trigger.click();
      return;
    }
    if (open && event.key === 'Escape') {
      event.preventDefault();
      menu.hidePopover();
      trigger.focus({ preventScroll: true });
      return;
    }
    if (open && menu.contains(event.target) && ['ArrowDown', 'ArrowUp', 'Home', 'End'].includes(event.key)) {
      if ('focusGroup' in HTMLElement.prototype && event.key.startsWith('Arrow')) return;
      event.preventDefault();
      const items = [...menu.querySelectorAll('button')];
      const current = items.indexOf(event.target);
      const delta = event.key === 'ArrowDown' ? 1 : -1;
      const next = event.key === 'Home' ? 0 : event.key === 'End' ? items.length - 1
        : (current + delta + items.length) % items.length;
      items[next].focus();
      return;
    }
  }
  const sessions = event.target.closest('#conversation-sessions');
  if (sessions && event.key === 'Escape') {
    event.preventDefault();
    const searchTrigger = sessions.querySelector('[data-action="ac-toggle-history-search"][aria-expanded="true"]');
    (searchTrigger || app.querySelector('[data-action="ac-sessions"]'))?.click();
    return;
  }
  if (sessions && ['ArrowDown', 'ArrowUp'].includes(event.key)
      && event.target.matches('[data-input="ac-history-search"], nav a')) {
    const rows = [...sessions.querySelectorAll('nav a:not([hidden] *)')];
    if (rows.length) {
      event.preventDefault();
      const current = rows.indexOf(event.target);
      const next = current < 0 ? 0 : Math.max(0, Math.min(rows.length - 1, current + (event.key === 'ArrowDown' ? 1 : -1)));
      rows[next].focus();
    }
    return;
  }
  if (event.key === 'Escape' && !dialog.open) {
    const tipHost = app.querySelector(
      ':is(.markdown-import-button, .fg-tip):enabled:not([data-tooltip-dismissed]):is(:hover, :focus-visible), '
      + '.topic-control-group:not([data-tooltip-dismissed]):is(:hover, :has(> :is(.review-control, .icon-button):focus-visible))',
    );
    if (tipHost) {
      tipHost.dataset.tooltipDismissed = '';
      return;
    }
  }
  if (event.key === 'Escape' && ui.conversationFullscreen && !dialog.open) {
    event.preventDefault();
    setConversationFullscreen(false);
    return;
  }
  if ((event.metaKey || event.ctrlKey) && event.key.toLowerCase() === 'k') {
    event.preventDefault(); openConversation(); return;
  }
  if (event.target.id === 'talk-input' && event.key === 'Enter' && !event.shiftKey && !event.altKey) {
    event.preventDefault();
    if (!event.repeat) {
      const form = event.target.form;
      if (event.metaKey || event.ctrlKey) {
        void conversationClient.submit(form, { steer: true }).catch((error) => notifyError(error.message));
      } else form.requestSubmit();
    }
    return;
  }
  if ((event.metaKey || event.ctrlKey) && event.key === 'Enter') {
    const form = document.activeElement.closest('form[data-form]');
    if (form) {
      event.preventDefault();
      const button = form.querySelector('.journal-composer-save');
      if (!button || (!button.hidden && !button.disabled)) form.requestSubmit();
    }
    return;
  }
  if (!event.metaKey && !event.ctrlKey && !event.altKey && event.key.toLowerCase() === 'n'
    && !['INPUT', 'TEXTAREA', 'SELECT'].includes(document.activeElement.tagName)
    && !document.activeElement.isContentEditable && !dialog.open) {
    event.preventDefault(); openCapture();
  }
});

dialog.addEventListener('click', async (event) => {
  const voiceButton = event.target?.closest?.('[data-voice-assistant]');
  if (voiceButton && desktop?.voiceAssistant && !voiceButton.disabled) {
    const buttons = [...dialog.querySelectorAll('[data-voice-assistant]')];
    buttons.forEach((button) => { button.disabled = true; });
    let result;
    try {
      result = await desktop.voiceAssistant(voiceButton.dataset.voiceAssistant);
      if (result?.error) notifyError(result.error);
      if (result?.configurationRequired) notify('请先配置视觉模型与 API Key');
    } catch (error) {
      notifyError(error.message || '语音助手操作失败');
    } finally {
      try { result = await desktop.voiceAssistant('state'); } catch {}
      const status = dialog.querySelector('[data-voice-status]');
      if (status) status.textContent = result?.listening ? '正在监听' : result?.running ? '已暂停' : '已退出';
      buttons.forEach((button) => {
        const action = button.dataset.voiceAssistant;
        button.disabled = action === 'listen' ? Boolean(result?.listening) : action === 'pause' ? !result?.listening : action === 'quit' ? !result?.running : false;
      });
    }
    return;
  }
  const dockButton = event.target?.closest?.('[data-setting="dictation-dock"]');
  if (dockButton && desktop?.updateDictationSettings && !dockButton.disabled) {
    const nextEdge = dockButton.dataset.edge;
    if (!nextEdge) return;
    const buttons = Array.from(dialog.querySelectorAll('[data-setting="dictation-dock"]'));
    const previousEdge = buttons.find((btn) => btn.getAttribute('aria-pressed') === 'true')?.dataset.edge;
    buttons.forEach((btn) => {
      btn.setAttribute('aria-pressed', String(btn.dataset.edge === nextEdge));
      btn.disabled = true;
    });
    try {
      const saved = await desktop.updateDictationSettings({ dockEdge: nextEdge });
      const activeEdge = saved?.dockEdge || nextEdge;
      buttons.forEach((btn) => btn.setAttribute('aria-pressed', String(btn.dataset.edge === activeEdge)));
    } catch {
      buttons.forEach((btn) => btn.setAttribute('aria-pressed', String(btn.dataset.edge === previousEdge)));
      notifyError('保存悬浮条位置失败');
    } finally {
      buttons.forEach((btn) => { btn.disabled = false; });
    }
    return;
  }
  if ('closedBy' in HTMLDialogElement.prototype) return;
  if (event.target !== dialog) return;
  const rect = dialog.getBoundingClientRect();
  if (event.clientX < rect.left || event.clientX > rect.right || event.clientY < rect.top || event.clientY > rect.bottom) closeDialog();
});
dialog.addEventListener('change', async (event) => {
  const input = event.target?.closest?.('[data-setting="dictation-polish"]');
  if (!input || !desktop?.updateDictationSettings) return;
  const nextValue = input.checked;
  input.disabled = true;
  try {
    const saved = await desktop.updateDictationSettings({ polishEnabled: nextValue });
    input.checked = saved?.polishEnabled === true;
    notify(input.checked ? '已开启实时转录润色' : '已关闭实时转录润色');
  } catch {
    input.checked = !nextValue;
    notifyError('保存实时转录设置失败');
  } finally {
    input.disabled = false;
  }
});
dialog.addEventListener('cancel', () => { pauseOpenJournalQuestion(); });
dialog.addEventListener('close', () => { pauseOpenJournalQuestion(); ui.modal = null; });
function rememberWorkspacePosition(visit, trigger) {
  if (renderedWorkspaceVisit !== visit || workspaceRestore?.visit === visit) return;
  const page = visit.hash.slice(1).split('/')[0];
  const view = app.querySelector('#main-content');
  const heading = view?.querySelector('.page-header h1, .page-heading h1, .detail-heading h1, .fg-heading h1, .conversation-room-title h1, .journal-title h1');
  const label = heading?.textContent.trim().replace(/\s+/g, ' ');
  visit.label = label ? `${label.slice(0, 42)}${label.length > 42 ? '…' : ''}` : workspacePages[page];
  visit.position = captureWorkspacePosition(
    app, trigger?.isConnected ? trigger : document.activeElement, visit.position?.anchor,
  );
}

function applyWorkspaceRestore({ focus = false } = {}) {
  if (!workspaceRestore || workspaceRestore.visit !== renderedWorkspaceVisit) return false;
  return restoreWorkspacePosition(app, workspaceRestore.position, { focus });
}

function changeWorkspaceRoute(visit, previousHash, restoring) {
  workspaceRestore = restoring && visit.position ? { visit, position: visit.position } : null;
  renderedWorkspaceVisit = null;
  rememberJournalDetail();
  syncJournalGenerationPoll();
  closeAttachmentHint();
  const imagePreview = document.querySelector('.journal-image-dialog[open]');
  imagePreview?.close();
  conversationClient.stopVoiceOnNavigation();
  const [page, id] = route();
  if (previousHash.startsWith('#journal/') && (page !== 'journal' || previousHash !== location.hash)) {
    journalDetail.flush();
  }
  if (dialog.open) closeDialog();
  if (ui.captureComposition?.route !== location.hash) ui.captureComposition = null;
  if (ui.conversationComposition?.route !== location.hash) ui.conversationComposition = null;
  if (journalVoice && journalVoice.hash !== location.hash) cancelJournalVoice();
  ui.deferredCaptureDraft = null;
  const focusEditor = page === 'journal' && Boolean(id && ui.openEntryEditor === id);
  ui.openEntryEditor = '';
  ui.editingEntry = focusEditor ? id : '';
  ui.editingArtifact = '';
  if (state?.formal && page === 'journal' && id) ui.entryLoad = { id, status: 'loading' };
  render();
  if (!workspaceRestore) {
    window.scrollTo({ top: 0, behavior: 'instant' });
    if (location.hash === '#journal') focusJournalComposer();
  }
  void refreshWorkspaceRoute({ focusEditor });
  if (imagePreview && document.activeElement === document.body) {
    app.querySelector('#main-content')?.focus({ preventScroll: true });
  }
}

workspaceHistory.start();
window.addEventListener('popstate', workspaceHistory.sync);
window.addEventListener('hashchange', workspaceHistory.sync);
bindInteractivePageNavigation(navigateWorkspace, productionClient.allowsInteractiveSource);

async function refreshTranscriptionAvailability() {
  if (!desktop?.voiceInput || !['talk', 'journal'].includes(route()[0])) return;
  const request = ++availabilityRequest;
  const result = await fetch('/api/transcribe/availability', { cache: 'no-store' })
    .then((response) => response.ok ? response.json() : null).catch(() => null);
  if (request !== availabilityRequest) return;
  const available = result?.available === true;
  if (available === transcriptionAvailable) return;
  transcriptionAvailable = available;
  if (state && ['talk', 'journal'].includes(route()[0])) renderKeepingFocus();
}
window.addEventListener('focus', refreshTranscriptionAvailability);
window.addEventListener('focus', () => { void userMessages.refreshCount(); });

async function refreshWorkspaceRoute({ focusEditor = false } = {}) {
  userMessages.routeChanged();
  const [page, , messageId] = route();
  const hash = location.hash;
  const restoring = workspaceRestore;
  const requests = [];
  if (page === 'talk') {
    void refreshTranscriptionAvailability();
    if (!restoring) {
      scrollConversationToEnd(messageId);
      app.querySelector('#talk-input')?.focus({ preventScroll: true });
    }
    requests.push(conversationClient.refresh().then(() => {
      if (!restoring && messageId && location.hash === hash) scrollConversationToEnd(messageId);
    }).catch((error) => notifyError(error.message)));
  }
  if (state?.formal && page === 'journal') {
    void refreshTranscriptionAvailability();
    requests.push(refreshFormalJournal({ focusEditor }).catch((error) => notifyError(error.message)));
  }
  if (state?.formal) {
    if (userMessages.owns()) requests.push(userMessages.refresh());
    if (goalsClient.owns()) requests.push(goalsClient.refresh({ locateTodo: !restoring }));
    const production = productionClient.refresh();
    if (productionClient.owns()) requests.push(production);
    if (dailyPlanClient.owns()) requests.push(dailyPlanClient.refresh(restoring ? null : undefined));
    if (reviewsClient.owns()) requests.push(reviewsClient.refresh());
  }
  await Promise.all(requests);
  if (tour && hash === location.hash) window.dispatchEvent(new Event('siada-workspace-ready'));
  if (restoring && workspaceRestore === restoring) {
    applyWorkspaceRestore({ focus: true });
    const feed = app.querySelector('#conversation-feed');
    if (feed) updateConversationScrollState(feed);
    workspaceRestore = null;
  }
}
window.addEventListener('storage', (event) => {
  if (!seed || loading || event.key !== storageKey(seed)) return;
  if (state?.formal) {
    const restored = loadState({ ...seed, entries: state.entries });
    const field = document.activeElement.closest('[data-form="capture"]')?.querySelector('[data-input="capture"]');
    if (field) {
      const id = field.form.dataset.id || '';
      const entry = state.entries.find((item) => item.id === id);
      const composition = ui.captureComposition;
      const content = composition?.field === field ? composition.initial : field.value;
      // Keep the active draft on screen while accepting the shared draft into state.
      ui.deferredCaptureDraft = content === savedCaptureDraft(restored.journalNotebook, entry)
        ? null : { id, content };
    }
    state.journalNotebook = restored.journalNotebook;
    state.pendingCapture = restored.pendingCapture;
    state.recordingDrafts = restored.recordingDrafts;
    state.entries.forEach((entry) => {
      if (entry.recording) entry.recording.draft = restored.recordingDrafts[entry.recording.id] || '';
    });
    // A storage-triggered refresh must not write back to the shared key.
    void refreshFormalJournal({ persist: false }).catch((error) => notifyError(error.message));
    return;
  }
  state = loadState(seed);
  renderKeepingFocus();
});

function rememberJournalDetail() {
  if (/^#(?:topics|goals|journal|progress)\/\d+(?:\/[\w-]+){0,2}$|^#reviews\/(?:daily|weekly|monthly)\/\d{4}-\d{2}-\d{2}(?:\/text)?$/.test(location.hash)) {
    journalDetailRoute = location.hash;
  } else if (/^#(?:journal|goals|topics\/tags|topics|reviews|daily-plan)$/.test(location.hash)) {
    journalDetailRoute = '';
  }
}

rememberJournalDetail();

async function initializeWorkspace() {
  if (loading) return;
  loading = true;
  journalGenerationActive = false;
  journalGenerationSave += 1;
  syncJournalGenerationPoll();
  userMessages.reset();
  reviewsClient.stopGenerationStatus();
  cancelJournalRequests();
  ui.generation += 1;
  ui.jobs = {};
  if (dialog.open) closeDialog();
  app.innerHTML = `<main class="workspace-loading" aria-busy="true">${brandMark()}<h1>正在打开你的空间。</h1><p>把留下的经历和想法，放回眼前。</p></main>`;
  try {
    const status = await fetch('/api/status', { cache: 'no-store' }).then((response) => response.ok ? response.json() : null).catch(() => null);
    ui.todoCollaborationEnabled = status?.todo_collaboration_enabled === true;
    if (desktop && !status?.business_ready) throw new Error('Journal service is not ready.');
    const incoming = status?.business_ready ? {
      formal: true, version: 4, datasetId: 'siada-journal', entries: [], goals: [], actions: [],
      reviewCards: [], reviewEdits: {},
    } : await dataSource.load();
    const loaded = loadState(incoming);
    seed = incoming;
    state = loaded;
    ui.entryLoad = null;
    loading = false;
    getJournalNotebook(state);
    save();
    render();
    if (desktop && state.formal) {
      if (!userMessages.owns()) void userMessages.refreshCount();
      const ready = refreshWorkspaceRoute();
      tour?.start(ready);
      await ready;
      return;
    }
    if (route()[0] === 'talk') {
      void refreshTranscriptionAvailability();
      void conversationClient.refresh().catch((error) => notifyError(error.message));
    }
    if (state.formal) {
      void productionClient.refresh();
      if (userMessages.owns()) await userMessages.refresh();
      else void userMessages.refreshCount();
      if (reviewsClient.owns()) await reviewsClient.refresh();
      if (dailyPlanClient.owns()) await dailyPlanClient.refresh();
      ui.journalLoad = 0;
      if (goalsClient.owns()) await goalsClient.refresh({ locateTodo: true });
      else if (route()[0] === 'journal') await refreshFormalJournal();
      return;
    }
    state.entries.filter((entry) => !entry.derived).forEach((entry) => enqueueTopicEnrichment(entry.id));
    state.entries.filter((entry) => entry.recording?.status === 'checking').forEach((entry) => {
      void processJournalEntry(entry.id, { finish: Boolean(entry.recording.finishRequested) });
    });
    if (route()[0] === 'talk') scrollConversationToEnd(route()[2]);
  } catch (error) {
    loading = false;
    state = undefined;
    app.innerHTML = `<main class="workspace-loading" role="status">${brandMark()}<h1>暂时没能打开你的空间。</h1><p>内容还没准备好，或这次读取没有成功。请再试一次。</p><button class="button button-primary" data-action="retry-data">重新加载${icon('reset')}</button></main>`;
    console.info('Workspace load failed:', error.name);
  }
}

for (const type of ['pointerout', 'focusout']) {
  app.addEventListener(type, (event) => {
    const host = event.target.closest?.(':is(.markdown-import-button, .fg-tip, .topic-control-group)[data-tooltip-dismissed]');
    if (host && !host.contains(event.relatedTarget)) delete host.dataset.tooltipDismissed;
  });
}

window.addEventListener('pagehide', () => {
  cancelJournalVoice();
  conversationClient.close();
  reviewsClient.stopGenerationStatus();
  clearTimeout(journalGenerationTimer);
  journalGenerationTimer = undefined;
});
document.addEventListener('visibilitychange', syncReviewGenerationStatus);
document.addEventListener('visibilitychange', syncJournalGenerationPoll);
if (desktop) window.addEventListener('siada-note:captured', () => {
  const [page, id] = route();
  if (!state?.formal) return;
  startJournalGenerationPoll();
  if (page === 'journal' && !id) {
    void refreshFormalJournal().catch((error) => notifyError(error.message));
  }
});
window.addEventListener('pageshow', () => {
  syncReviewGenerationStatus();
  syncJournalGenerationPoll();
  if (state && route()[0] === 'talk') void conversationClient.refresh().catch((error) => notifyError(error.message));
});
void initializeWorkspace();