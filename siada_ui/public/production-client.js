import { escapeText as esc } from './text.js';
import { interactivePageThumbnail, interactivePageView, notebookThumbnailUrl } from './interactive-pages.js';
import { controlLabel, listSearchBox } from './page-controls.js';
import { compactCaptureForm } from './capture-form.js';
import { renderTopicMarkdown, setTopicEditorReadOnly, topicPreviewText } from './topic-editor.js';
import { renderNotebookNavigation } from './workspace-navigation.js';
import { icon } from './icons.js';
import { detailBackLink, detailDisclosure } from './detail-back.js';

const link = (hash, text) => `<a class="text-button" href="#${esc(hash)}">${esc(text)}${icon('chevron-right-outline')}</a>`;
const button = (action, text, extra = '') =>
  `<button type="button" class="button button-secondary button-small" data-action="fp-${action}" ${extra}>${icon('refresh-outline')}${esc(text)}</button>`;
const manageTopicsLabel = (managing) => managing ? '完成' : '管理主题';
const TOPIC_PREVIEW_BATCH_SIZE = 50;
const references = (entries, context) => entries.map((entry) =>
  `<article data-navigation-anchor="${esc(context)}-${esc(entry.id)}"><p>${esc(entry.content)}</p>${link(`journal/${entry.id}`, '查看完整原文')}</article>`).join('');
export function createProductionClient({ request, route, render, renderNavigation = render,
  renderRail = render, renderSupplement = render, notify, updateEntry, openTopicDelete, openPrompt,
  setTimeoutImpl = globalThis.setTimeout, clearTimeoutImpl = globalThis.clearTimeout }) {
  let topics = [];
  let snapshot;
  let historyRequest;
  let sourceRequest;
  let loaded = '';
  let readingTicket;
  let error = '';
  let ticket = 0;
  let editing = '';
  let saving = false;
  let tags = [];
  let topicTags = [];
  let managingTopics = false;
  let notebookSearch = '';
  let navigationLoaded = false;
  let navigationPending = false;
  let navigationError = '';
  let navigationTicket = 0;
  let navigationOpen = false;
  let notebook;
  let supplementing = '';
  const supplementDrafts = new Map();
  const supplementRuns = new Map();
  const deletingTopics = new Set();
  let supplementPollTicket = 0;
  let supplementTimer;
  let pageTimer;
  const pageRuns = new Map();
  const pageState = (id) => {
    if (!pageRuns.has(id)) pageRuns.set(id, { status: 'idle' });
    return pageRuns.get(id);
  };
  const pageActive = (state) => state.submitting || ['queued', 'running'].includes(state.status);
  const supplementActive = (item) => ['queued', 'running', 'updating_page'].includes(item.status);
  const supplementState = (id) => {
    if (!supplementRuns.has(id)) supplementRuns.set(id, { items: [], submitting: false, message: '' });
    return supplementRuns.get(id);
  };
  const openTags = new Set();
  const key = () => route().join('/');
  const owns = () => route()[0] === 'topics';
  const isNotebookIndex = (id) => !id || id === 'tags' || id === 'tag';
  const header = (title, href = '#topics/tags', label = '返回笔记本') =>
    `${detailBackLink(href, label)}<header class="page-header"><h1>${esc(title)}</h1></header>`;

  function resetNotebook() {
    notebookSearch = '';
    ++ticket;
    ++navigationTicket;
    stopSupplementPolling();
    notebook = undefined;
    snapshot = undefined;
    historyRequest = null;
    sourceRequest = null;
    loaded = '';
    topics = [];
    tags = [];
    openTags.clear();
    navigationLoaded = false;
    navigationPending = false;
    navigationError = '';
  }

  async function refreshNavigation() {
    const generation = ++navigationTicket;
    navigationPending = true;
    try {
      const result = await request('/api/topics/navigation');
      if (!Array.isArray(result.items) || result.items.some((tag) => !Array.isArray(tag.topics))) {
        throw new Error('标签响应格式无效。');
      }
      if (generation !== navigationTicket) return;
      tags = result.items;
      navigationError = '';
    } catch (failure) {
      if (generation !== navigationTicket) return;
      navigationError = failure.message;
    }
    navigationPending = false;
    navigationLoaded = true;
    renderNavigation();
    if (owns() && loaded === key() && snapshot?.topic && route()[3]) render();
  }

  function readTopic(topicId, view, includeTags = false) {
    const query = new URLSearchParams({ view, include_tags: String(includeTags) });
    return request(`/api/topics/${topicId}/reading?${query}`);
  }

  function boundTags(topicId) {
    return tags.filter((tag) => tag.topics.some((topic) => String(topic.id) === topicId));
  }

  const showsInteractivePage = (topic) => route()[2] !== 'text' && Boolean(notebookThumbnailUrl(topic));
  const sameTopic = (id) => String(snapshot?.topic?.id) === id
    && (loaded.startsWith(`topics/${id}/`) || loaded === `topics/${id}`);

  async function refreshDetail(topicId, generation, current) {
    const previous = sameTopic(topicId) ? snapshot : null;
    const listed = topics.find((topic) => String(topic.id) === topicId);
    const hasListData = listed && navigationLoaded && !navigationError;
    const cached = previous || (hasListData ? { topic: listed } : null);
    let detail = cached;
    if (!detail) {
      detail = await readTopic(topicId, route()[2] === 'text' ? 'text' : 'auto', true);
    }
    if (!showsInteractivePage(detail.topic) && detail.status === undefined) {
      if (generation !== ticket || current !== key()) return;
      readingTicket = generation;
      let text;
      try {
        if (previous) render();
        text = await readTopic(topicId, 'text');
      } finally {
        if (readingTicket === generation) readingTicket = undefined;
      }
      detail = { ...detail, ...text, topic: { ...detail.topic, ...text.topic } };
    }
    if (generation !== ticket || current !== key()) return;
    topicTags = detail.tags ?? boundTags(topicId);
    snapshot = detail;
    loaded = current;
    render();
    void pollSupplements(topicId, supplementPollTicket);
    void pollPage(topicId, supplementPollTicket);
    const history = globalThis.document?.querySelector('[data-topic-history][open]');
    if (history) await loadHistory(history);
  }

  async function refresh({ keepIndex = false } = {}) {
    stopSupplementPolling();
    const [page, id, tab] = route();
    if (page === 'journal' && id) return;
    const showNotebook = owns() && isNotebookIndex(id);
    const showDetail = owns() && !showNotebook && id !== 'link';
    if (owns()) navigationOpen = !showDetail || navigationLoaded;
    else managingTopics = false;
    if ((page === 'progress' || (page === 'goals' && id))
        && (navigationPending || (navigationLoaded && !navigationError))) return;
    if (owns() && tab === 'edit') {
      location.hash = 'topics/tags';
      return;
    }
    const generation = ++ticket;
    const current = key();
    editing = '';
    error = '';
    try {
      if (showDetail) {
        await refreshDetail(id, generation, current);
        return;
      }
      const navigationRequest = refreshNavigation();
      if (!['journal', 'topics'].includes(page)) return;
      if (owns() && !showNotebook && !keepIndex) { loaded = ''; snapshot = null; topicTags = []; render(); }
      const listing = await request('/api/topics');
      if (!Array.isArray(listing.items)) throw new Error('主题响应格式无效。');
      if (generation !== ticket || current !== key()) return;
      if (showNotebook) {
        const [, cards] = await Promise.all([navigationRequest, loadNotebookCards(listing.items)]);
        if (generation !== ticket || current !== key()) return;
        const previousView = notebook && view();
        if (!navigationError) notebook = { cards, tags };
        topics = listing.items;
        if (!topics.length) managingTopics = false;
        loaded = current;
        if (previousView !== view()) render();
        return;
      }
      const detail = owns() && id === 'link' ? await request(`/api/entries/${tab}`) : undefined;
      if (generation !== ticket || current !== key()) return;
      topics = listing.items;
      if (!topics.length) managingTopics = false;
      snapshot = detail;
      loaded = current;
      render();
    } catch (failure) {
      if (generation !== ticket || current !== key()) return;
      if (showNotebook && notebook) {
        notify(failure.message, { error: true });
        return;
      }
      error = failure.message;
      loaded = current;
      render();
    }
  }

  function navigation() {
    const parts = route();
    return renderNotebookNavigation({
      page: parts[0], hash: `#${parts.join('/')}`, expanded: navigationOpen,
      tags: tags.filter((tag) => tag.topics.length > 0), openTags,
      loaded: navigationLoaded, error: navigationError,
    });
  }

  async function loadNotebookCards(items) {
    const ids = items.filter((topic) => !notebookThumbnailUrl(topic) && (topic.content_path || topic.entryCount))
      .map((topic) => topic.id);
    const requests = [];
    for (let offset = 0; offset < ids.length; offset += TOPIC_PREVIEW_BATCH_SIZE) {
      const topicIds = ids.slice(offset, offset + TOPIC_PREVIEW_BATCH_SIZE);
      requests.push(request('/api/topics/previews', 'POST', { topicIds }));
    }
    const previews = new Map();
    for (const result of await Promise.allSettled(requests)) {
      if (result.status === 'fulfilled') {
        for (const [id, content] of Object.entries(result.value.previews || {})) {
          if (content === null || typeof content === 'string') previews.set(id, content);
        }
      }
    }
    return items.map((topic) => previews.has(String(topic.id))
      ? { ...topic, previewText: topicPreviewText(previews.get(String(topic.id))) || '暂无正文' }
      : topic);
  }

  function mountNotebookSearch(index) {
    if (!index) return;
    const gallery = index.querySelector('.notebook-gallery');
    const search = index.querySelector('[data-input="topic-search"]');
    if (gallery && search) {
      search.oninput = () => {
        notebookSearch = search.value;
        const query = notebookSearch.trim().toLocaleLowerCase();
        let visible = 0;
        for (const group of gallery.querySelectorAll('.topic-tag-group')) {
          let count = 0;
          for (const card of group.querySelectorAll('.topic-title-row')) {
            card.hidden = !card.querySelector('.topic-title-link').textContent.toLocaleLowerCase().includes(query);
            if (!card.hidden) count++;
          }
          group.hidden = count === 0;
          visible += count;
        }
        gallery.querySelector('[data-filter-empty]').hidden = visible > 0;
      };
      if (notebookSearch) search.oninput();
    }
  }

  function notebookIndex(id = 'tags', tab) {
    if (!notebook && navigationError) return header('主题') + `<p role="alert">${esc(navigationError)}</p>${button('reload', '重新加载')}`;
    const { cards, tags: notebookTags } = notebook || { cards: topics, tags };
    const selected = id === 'tag' ? notebookTags.find((tag) => String(tag.id) === tab) : null;
    if (id === 'tag' && !selected) return header('标签不存在', '#topics/tags', '全部标签') + '<p>这个标签已不存在，请重新选择。</p>';
    const groups = selected ? [selected] : notebookTags.filter((tag) => tag.topics.length > 0);
    const taggedIds = new Set(notebookTags.flatMap((tag) => tag.topics.map((topic) => topic.id)));
    const untagged = selected ? [] : cards.filter((topic) => !taggedIds.has(topic.id));
    const byId = new Map(cards.map((topic) => [topic.id, topic]));
    const canManage = cards.length > 0;
    const card = (topic, href, groupName) => {
      const saved = byId.get(topic.id);
      const timestamp = saved?.updated_at || saved?.create_time;
      const cover = interactivePageThumbnail(saved, topic.name) || `<div class="notebook-sheet">${
        saved?.content_path || saved?.entryCount
          ? `<p class="topic-card-preview" data-topic-preview="${esc(topic.id)}">${esc(saved.previewText || '正文暂时无法加载')}</p>`
          : '<p class="topic-card-preview">暂无正文</p>'}</div>`;
      return `<li class="topic-title-row journal-link-card"><div class="topic-card-text">
        <div class="notebook-cover">${cover}</div>
        <a title="${esc(topic.name)}" class="topic-title-link" href="${esc(href)}" data-card-link>${esc(topic.name)}</a>
        <small class="notebook-caption"><span>${esc(groupName)}</span>
          ${timestamp ? `<time datetime="${esc(timestamp.replace(' ', 'T'))}">${saved.updated_at ? '更新' : '创建'} ${esc(timestamp.slice(0, 16).replace('T', ' '))}</time>` : ''}
        </small>
      </div>${canManage ? `<button type="button" class="button button-secondary button-small topic-row-delete"
        data-action="fp-delete" data-topic-id="${esc(topic.id)}" aria-label="${esc(`删除主题：${topic.name}`)}">${icon('trash-outline')}删除</button>` : ''}</li>`;
    };
    const renderGroups = groups.map((tag) => `<section class="card topic-tag-group" aria-label="${esc(tag.name)}">
        <ul class="topic-title-list" role="list">${tag.topics.map((topic) =>
          card(topic, `#topics/${topic.id}/read/${tag.id}`, tag.name)).join('') || '<li class="quiet-empty">还没有主题。</li>'}</ul>
      </section>`).join('');
    const untaggedSection = untagged.length ? `<section class="card topic-tag-group topic-untagged-group" aria-label="未分类主题">
        <ul class="topic-title-list" role="list">${untagged.map((topic) =>
          card(topic, `#topics/${topic.id}`, '未分类主题')).join('')}</ul>
      </section>` : '';
    const manageButton = canManage ? `<button type="button" class="icon-button notebook-manage-toggle"
        data-action="fp-manage-topics" aria-expanded="${managingTopics}" aria-controls="notebook-topics"
        aria-label="${manageTopicsLabel(managingTopics)}" title="${manageTopicsLabel(managingTopics)}">${icon(managingTopics ? 'check' : 'pencil')}</button>` : '';
    const searchBox = canManage ? `<search class="notebook-search">${listSearchBox('topic-search', '搜索主题', notebookSearch)}</search>` : '';
    return `<section class="topic-page topic-tag-page">
      ${selected ? detailBackLink('#topics/tags', '笔记本') : ''}
      <header class="page-header notebook-heading"><h1>${esc(selected ? selected.name : '笔记本')}</h1>${manageButton}${searchBox}</header>
      <div class="notebook-layout">
        <div id="notebook-topics" class="notebook-gallery" data-managing-topics="${canManage && managingTopics}">
          ${canManage ? '<p class="quiet-empty" data-filter-empty hidden>没有匹配的主题。</p>' : ''}
          ${renderGroups}${untaggedSection}${!renderGroups && !untaggedSection ? `<p class="quiet-empty">还没有主题。${selected ? '' : '先去<a href="#journal">随手记</a>记录想法，整理后可以在这里按标签查看相关主题。'}</p>` : ''}
        </div>
        <aside class="notebook-directory" aria-label="笔记本目录">${navigation()}</aside>
      </div>
    </section>`;
  }

  function topicRail(day = '') {
    const [year, month, date] = day.split('-');
    const title = day ? `${year}年${Number(month)}月${Number(date)}日在想的事` : '最近在想的事';
    // The complete index is ordered by the service's saved topic update time.
    const items = day ? topics.filter((topic) => topic.updated_at?.slice(0, 10) === day) : topics.slice(0, 10);
    const content = loaded !== key() ? '<p role="status">正在读取…</p>'
      : error ? `<p role="alert">${esc(error)}</p>${button('reload', '重新加载')}`
        : items.length
          ? `<div class="journal-topic-list">${items.map((t) =>
            `<a class="topic-rail-link" href="#topics/${t.id}">${esc(t.name)}</a>`).join('')}</div>`
          : `<p>${day ? '这一天没有更新的主题。' : '主题会随着记录逐渐形成。'}</p>`;
    return `<section class="card topics-card"><h3>${esc(title)}
      <a class="journal-topic-manage" href="#topics/tags" aria-label="打开笔记本" title="打开笔记本">${icon('chevron')}</a>
      </h3>${content}</section>`;
  }

  async function refreshJournalRail() {
    if (route()[0] !== 'journal' || route()[1]) return;
    const generation = ++ticket;
    const current = key();
    try {
      const result = await request('/api/topics');
      if (!Array.isArray(result.items)) throw new Error('主题响应格式无效。');
      if (generation !== ticket || current !== key()) return;
      topics = result.items;
      loaded = current;
      error = '';
    } catch (failure) {
      if (generation !== ticket || current !== key()) return;
      error = failure.message;
      loaded = current;
    }
    renderRail();
    void refreshNavigation();
  }

  function view() {
    const [, id, tab] = route();
    if (isNotebookIndex(id) && notebook) return notebookIndex(id, tab);
    const status = loaded !== key() || readingTicket === ticket ? '<p role="status">正在读取…</p>'
      : error ? `<p role="alert">${esc(error)}</p>${button('reload', '重新加载')}` : '';
    if (status && !(sameTopic(id) && notebookThumbnailUrl(snapshot.topic))) {
      return header('主题') + status;
    }
    if (isNotebookIndex(id)) return notebookIndex(id, tab);
    if (id === 'link') {
      return header('选择主题', `#journal/${tab}`, '返回记录') + `<form class="form-stack card" data-form="fp-link">
        <label>关联主题<select name="topic_id"><option value="">不关联主题</option>${topics.map((t) =>
          `<option value="${t.id}" ${snapshot.topic?.id === t.id ? 'selected' : ''}>${esc(t.name)}</option>`).join('')}</select></label>
        <button class="button button-primary">${icon('save-outline')}保存</button></form>`;
    }
    const topic = snapshot.topic;
    const isEditing = editing === key();
    const interactive = !isEditing && showsInteractivePage(topic);
    const preview = status || isEditing || interactive ? '' : snapshot.status === 'ready'
      ? renderTopicMarkdown(snapshot.content || '') || '<p class="quiet-empty">这个主题还没有正文。</p>'
      : `<p class="quiet-empty">${{ missing: '内容正在等待生成。', corrupt: '内容文件损坏，请重新生成。' }[snapshot.status] || '主题内容暂时无法读取。'}</p>`;
    const supplement = supplementState(String(topic.id));
    const page = pageState(String(topic.id));
    const interactivePage = interactive && !status
      ? interactivePageView({
        url: topic.interactive_page_url, title: topic.name,
        sourceIds: snapshot.sourceIds,
      }) : '';
    const originTag = tags.find((tag) => String(tag.id) === route()[3] && tag.topics.some((t) => t.id === topic.id));
    const tagSuffix = originTag ? `/${originTag.id}` : '';
    const generating = pageActive(page);
    const readingViews = !isEditing && notebookThumbnailUrl(topic) ? `<nav class="topic-reading-views" aria-label="主题视图">
      <a href="#topics/${topic.id}${tagSuffix ? `/read${tagSuffix}` : ''}"${interactive ? ' aria-current="page"' : ''}>交互页</a>
      <a href="#topics/${topic.id}/text${tagSuffix}"${tab === 'text' ? ' aria-current="page"' : ''}>原文</a>
    </nav>` : '';
    const generationStatus = generating ? '<span class="topic-generation-status" role="status">交互页生成中…</span>' : '';
    const updating = supplement.submitting || supplement.items.some(supplementActive);
    const tagBar = `<div class="topic-tag-bar">
      <span class="topic-record-count">${topic.entryCount} 条记录</span>
      ${topicTags.map((tag) => `<span class="fg-tag-pill"><a href="#topics/tag/${tag.id}">${esc(tag.name)}</a></span>`).join('')}
    </div>`;
    const heading = `<section class="topic-page topic-detail-page">
      ${isEditing ? `<form class="topic-inline-editor" data-form="fp-save-content" data-topic-route="${esc(key())}">` : ''}
      <div class="detail-page-toolbar">${isEditing ? '<strong>编辑主题</strong>' : detailBackLink(
        originTag ? `#topics/tag/${originTag.id}` : '#topics/tags', `返回${originTag?.name || '笔记本'}`,
      )}
      ${isEditing ? `<div class="topic-editor-actions">
        <button type="button" class="button button-secondary" data-action="fp-cancel-edit">${icon('close-outline')}取消</button>
        <button type="submit" class="button button-primary">${icon('save-outline')}保存</button></div></div>
        <label class="topic-title-editor">主题标题<input name="name" maxlength="160" required value="${esc(topic.name)}"/></label>` : `
        <h1>${esc(topic.name)}</h1>
        <div class="topic-heading-actions" role="toolbar" focusgroup="toolbar wrap" aria-label="主题操作"${status ? ' inert' : ''}>
          <span class="topic-control-group"><button type="button" class="icon-button" aria-describedby="topic-tip-supplement" data-action="fp-supplement" aria-expanded="${supplementing === String(topic.id)}" aria-controls="topic-supplement-composer"${supplement.submitting ? ' disabled' : ''}>${controlLabel('supplement', supplementing === String(topic.id) ? '收起' : '补充')}</button><span class="topic-control-tooltip" role="tooltip" id="topic-tip-supplement">AI 根据补充内容自行完善主题。</span></span>
          <span class="topic-control-group"><button type="button" class="icon-button" aria-label="编辑主题" aria-describedby="topic-tip-edit" data-action="fp-edit"${updating ? ' disabled' : ''}>${controlLabel('edit', '编辑主题')}</button><span class="topic-control-tooltip" role="tooltip" id="topic-tip-edit">人工完善主题。</span></span>
          <button type="button" class="icon-button topic-more-trigger" popovertarget="topic-more-menu" aria-expanded="false" aria-controls="topic-more-menu" aria-label="更多主题操作" title="更多主题操作">${icon('ellipsis-outline')}</button>
          <div id="topic-more-menu" class="topic-more" popover="auto">
            <span class="topic-control-group"><button type="button" class="button" aria-describedby="topic-tip-export" data-action="fp-export-feishu"${hasTopicContent() ? '' : ' disabled'}>${controlLabel('export', '导出')}</button><span class="topic-control-tooltip" role="tooltip" id="topic-tip-export">使用 Siada 生成飞书文档</span></span>
            <button type="button" class="button" data-action="fp-regenerate-page"${!hasTopicContent() || generating || updating ? ' disabled' : ''}>${controlLabel('interactive', topic.has_interactive_page ? '重新生成交互页' : '生成交互页')}</button>
            <button type="button" class="button topic-delete-control" data-action="fp-delete" data-topic-id="${topic.id}">${icon('trash-outline')}删除主题</button>
          </div>
        </div></div><header class="page-heading topic-heading">
        <div class="topic-heading-meta">${tagBar}</div>
      </header>`}
      ${page.unavailable ? '<p role="status">暂时无法获取页面生成状态，正在尝试重新连接…</p>' : ''}
      ${page.status === 'failed' ? `<p role="alert">${esc(page.error_message || '交互页面生成失败，请重试。')}</p>` : ''}
      ${page.finished ? `<p role="status">${tab === 'text'
        ? '交互页面已生成，点击“交互页”查看。' : '交互页面已生成。'}</p>` : ''}
      <div class="topic-supplement-composer" id="topic-supplement-composer">${isEditing ? '' : supplementComposer()}</div>
      <section class="topic-supplement-status" aria-label="主题更新状态">${supplementStatus()}</section>
      ${readingViews || generationStatus ? `<div class="topic-reading-bar">${readingViews}${generationStatus}</div>` : ''}`;
    if (status) return `${heading}${status}</section>`;
    return `${heading}
      ${isEditing ? `<section class="card topic-content-editor"><label class="topic-body-label" id="topic-content-label" for="topic-content">主题正文</label>
        <textarea id="topic-content" name="content" maxlength="100000" required>\n${esc(snapshot.content || '')}</textarea>
        </section></form>`
        : interactivePage || `<article class="card topic-reading-content">
          <div class="topic-markdown">${preview}</div>
        </article>`}
      ${topic.entryCount ? `<details class="notebook-history topic-history" data-topic-history="${topic.id}" ${detailDisclosure(`topic-${topic.id}-references`)}>
        <summary>历史记录（${topic.entryCount} 条）</summary>
        <div data-topic-history-content>${historyContent(topic)}</div>
      </details>` : ''}</section>`;
  }

  function historyContent(topic) {
    if (!topic.entries) return '<p role="status">正在读取历史记录…</p>';
    return `${topic.earliest ? `<section><h2>较早的一次</h2>${references([topic.earliest], `topic-${topic.id}-earliest`)}</section>` : ''}
      <section><h2>全部记录</h2>${references(topic.entries, `topic-${topic.id}-history`)}</section>`;
  }

  async function loadHistory(disclosure) {
    const topicId = disclosure?.dataset.topicHistory;
    if (!disclosure?.isConnected || !disclosure.open || !owns() || route()[1] !== topicId || loaded !== key()) return;
    const body = disclosure.querySelector('[data-topic-history-content]');
    if (snapshot.topic.entries) {
      if (body.querySelector('[role="status"]')) body.innerHTML = historyContent(snapshot.topic);
      return;
    }
    if (historyRequest?.ticket !== ticket || historyRequest.snapshot !== snapshot) {
      historyRequest = { ticket, snapshot, response: request(`/api/topics/${topicId}`) };
    }
    const pending = historyRequest;
    try {
      const { entryCount, entries, earliest, latest } = await pending.response;
      if (pending.ticket !== ticket || pending.snapshot !== snapshot || route()[1] !== topicId) return;
      snapshot.topic = { ...snapshot.topic, entryCount, entries, earliest, latest };
      if (disclosure.isConnected) body.innerHTML = historyContent(snapshot.topic);
    } catch (failure) {
      if (pending.snapshot === snapshot && disclosure.isConnected) {
        body.innerHTML = `<p role="alert">${esc(failure.message)}</p>${button('load-history', '重新读取')}`;
      }
    } finally {
      if (historyRequest === pending) historyRequest = null;
    }
  }

  async function allowsInteractiveSource(sourceId) {
    const [, topicId] = route();
    if (!owns() || loaded !== key() || !showsInteractivePage(snapshot?.topic)) return false;
    const current = snapshot;
    if (sourceRequest?.snapshot !== current) {
      const response = request(`/api/topics/${topicId}/sources`).catch((failure) => {
        if (sourceRequest?.snapshot === current) sourceRequest = null;
        if (loaded === key() && snapshot === current) notify(failure.message, { error: true });
        return { sourceIds: [] };
      });
      sourceRequest = { snapshot: current, response };
    }
    const { sourceIds } = await sourceRequest.response;
    return loaded === key() && snapshot === current && sourceIds.includes(sourceId);
  }

  function hasTopicContent() {
    return snapshot?.status === undefined ? Boolean(snapshot?.topic?.content_path)
      : snapshot.status === 'ready' && Boolean(snapshot.content?.trim());
  }

  function supplementComposer() {
    const topicId = String(snapshot?.topic?.id);
    if (!owns() || supplementing !== topicId || editing === key()) return '';
    const state = supplementState(topicId);
    return `<section class="card journal-composer notebook-page compact-composer">${compactCaptureForm({
      form: 'fp-supplement', id: 'topic-supplement', input: 'topic-supplement',
      draft: supplementDrafts.get(topicId) || '', label: '补充主题',
      placeholder: '写下你想补充的内容或修改意见，AI 会帮你整理到这个主题中。',
      status: state.message || '写下你的修改意见', saveLabel: '保存', saveSymbol: icon('send-outline'),
    })}</section>`;
  }

  function supplementStatus() {
    const state = supplementState(String(snapshot?.topic?.id));
    const running = state.items.some((item) => item.status === 'running');
    const page = state.items.some((item) => item.status === 'updating_page');
    const queued = state.items.filter((item) => item.status === 'queued').length;
    const failures = state.items.filter((item) => ['failed', 'interrupted', 'page_failed'].includes(item.status));
    const processing = state.submitting || running || page || queued;
    const title = state.submitting ? '正在提交…' : running ? '正在更新主题…'
      : page ? '正在更新交互页…' : '排队中…';
    return `${processing ? `<div class="review-processing" role="status" aria-live="polite">
      <span class="review-processing-spinner" aria-hidden="true"></span><div><strong>${title}</strong>
      <p>${queued ? `${queued} 条补充排队等待处理。` : ''}完成后会自动更新，你可以继续补充或浏览。</p></div></div>` : ''}
      ${state.unavailable ? '<p role="status">暂时无法获取更新状态，正在尝试重新连接…</p>' : ''}
      ${state.message ? `<p role="alert">${esc(state.message)}</p>` : ''}
      ${failures.map((item) => `<div role="alert"><p>${esc(item.error_message || '主题更新未完成，请核对当前内容后重试。')}</p>
        ${['failed', 'interrupted'].includes(item.status) ? button('supplement-retry', '重试更新', `data-run-id="${esc(item.run_id)}"`) : ''}</div>`).join('')}`;
  }

  async function click(element) {
    const { action } = element.dataset;
    const more = element.closest?.('.topic-more');
    if (more) {
      more.hidePopover();
      more.previousElementSibling.focus({ preventScroll: true });
    }
    if (action === 'fp-manage-topics') {
      managingTopics = !managingTopics;
      element.setAttribute('aria-expanded', String(managingTopics));
      element.title = manageTopicsLabel(managingTopics);
      element.setAttribute('aria-label', element.title);
      element.innerHTML = icon(managingTopics ? 'check' : 'pencil');
      element.closest('.topic-tag-page').querySelector('#notebook-topics').dataset.managingTopics = String(managingTopics);
      return;
    }
    if (action === 'fp-toggle-navigation') {
      navigationOpen = !navigationOpen;
      renderNavigation();
      if (navigationOpen && !navigationLoaded) void refreshNavigation();
      return;
    }
    if (action === 'fp-toggle-tag') {
      const id = Number(element.dataset.tagId);
      if (openTags.has(id)) openTags.delete(id); else openTags.add(id);
      renderNavigation();
      return;
    }
    if (action === 'fp-reload-navigation') {
      if (owns() && ['tags', 'tag'].includes(route()[1])) await refresh();
      else await refreshNavigation();
      return;
    }
    if (action === 'fp-reload') { await refresh(); return; }
    if (action === 'fp-load-history') { await loadHistory(element.closest('[data-topic-history]')); return; }
    if (action === 'fp-export-feishu') {
      if (element.disabled || loaded !== key() || !hasTopicContent()) return;
      const origin = key();
      const generation = ticket;
      element.disabled = true;
      try {
        const { topic, content } = snapshot.status === undefined ? await readTopic(snapshot.topic.id, 'text') : snapshot;
        if (generation !== ticket || key() !== origin || !content?.trim()) return;
        const task = await request(`/api/topics/${topic.id}/feishu-export-prompt`, 'POST', {
          title: topic.name, content,
        });
        if (key() !== origin) return;
        await openPrompt(`将《${topic.name}》生成为飞书文档`, task.prompt);
      } finally {
        element.disabled = false;
      }
      return;
    }
    if (action === 'fp-regenerate-page' && snapshot?.topic && !saving && editing !== key()) {
      const topicId = String(snapshot.topic.id);
      const state = pageState(topicId);
      const supplement = supplementState(topicId);
      if (element.disabled || pageActive(state) || supplement.submitting || supplement.items.some(supplementActive)) return;
      state.pollTicket = (state.pollTicket || 0) + 1;
      state.submitting = true;
      state.finished = false;
      render();
      globalThis.document?.querySelector('.topic-more-trigger')?.focus({ preventScroll: true });
      try {
        const receipt = await request(`/api/topics/${topicId}/interactive-page`, 'POST', {});
        if (!receipt.request_id || !['queued', 'running'].includes(receipt.status)) throw new Error('页面生成回执无效。');
        Object.assign(state, receipt, { submitting: false });
        if (owns() && route()[1] === topicId) {
          render();
          void pollPage(topicId, supplementPollTicket);
        }
      } catch (failure) {
        Object.assign(state, { submitting: false, status: 'failed', error_message: failure.message });
        if (owns() && route()[1] === topicId) render();
        notify(failure.message, { error: true });
      }
      return;
    }
    if (action === 'fp-supplement' && snapshot?.topic && !saving) {
      editing = '';
      const topicId = String(snapshot.topic.id);
      if (supplementState(topicId).submitting) return;
      supplementing = supplementing === topicId ? '' : topicId;
      if (!supplementing && supplementState(topicId).needsContentRender) {
        supplementState(topicId).needsContentRender = false;
        render();
      } else renderSupplement({ composer: true });
      if (supplementing) globalThis.document?.querySelector('#topic-supplement')?.focus();
      else globalThis.document?.querySelector('[data-action="fp-supplement"]')?.focus();
      return;
    }
    if (action === 'fp-supplement-retry' && snapshot?.topic) {
      if (element.disabled) return;
      element.disabled = true;
      try {
        await request(`/api/production-runs/${element.dataset.runId}/retry`, 'POST', {});
        const item = supplementState(String(snapshot.topic.id)).items.find((run) => run.run_id === element.dataset.runId);
        if (item) { item.status = 'queued'; item.error_message = ''; }
        renderSupplement();
        restartSupplementPolling(String(snapshot.topic.id));
      } catch (failure) { notify(failure.message, { error: true }); }
      finally { element.disabled = false; }
      return;
    }
    if (action === 'fp-edit' && snapshot?.topic && !saving) {
      const state = supplementState(String(snapshot.topic.id));
      if (state.submitting || state.items.some(supplementActive)) return;
      if (snapshot.status === undefined) {
        const generation = ticket;
        const detail = await readTopic(snapshot.topic.id, 'text');
        if (generation !== ticket || loaded !== key() || state.submitting || state.items.some(supplementActive)) return;
        snapshot = { ...snapshot, ...detail, topic: { ...snapshot.topic, ...detail.topic } };
      }
      editing = key();
      render();
      globalThis.document?.querySelector('.topic-title-editor input')?.focus();
      return;
    }
    if (action === 'fp-cancel-edit' && editing === key() && !saving) {
      editing = '';
      render();
      globalThis.document?.querySelector('.topic-more-trigger')?.focus();
      return;
    }
    const onNotebook = owns() && isNotebookIndex(route()[1]);
    if (action === 'fp-delete' && (onNotebook ? notebook : loaded === key())) {
      const id = element.dataset.topicId;
      const topic = onNotebook ? notebook.cards.find((item) => String(item.id) === id)
        : snapshot?.topic;
      if (String(topic?.id) !== id) return;
      if (deletingTopics.has(id)) return;
      openTopicDelete(topic, () => deleteTopic(id));
    }
  }

  async function deleteTopic(id) {
    if (deletingTopics.has(id)) return;
    deletingTopics.add(id);
    try {
      await request(`/api/topics/${id}`, 'DELETE', {});
      supplementDrafts.delete(id);
      supplementRuns.delete(id);
      pageRuns.delete(id);
      if (supplementing === id) supplementing = '';
      const [page, currentId, , tagContext] = route();
      if (page === 'topics' && currentId === id) {
        stopSupplementPolling();
        const originTag = tags.find((tag) => String(tag.id) === tagContext);
        location.hash = originTag ? `topics/tag/${originTag.id}` : 'topics/tags';
      } else if (page === 'topics' && (!currentId || ['tags', 'tag', 'link'].includes(currentId))) {
        await refresh({ keepIndex: currentId !== 'link' });
      } else if (page === 'journal' && !currentId) {
        await refreshJournalRail();
      } else {
        await refreshNavigation();
      }
    } finally {
      deletingTopics.delete(id);
    }
  }

  function supplementDraft(value) {
    if (snapshot?.topic) supplementDrafts.set(String(snapshot.topic.id), value);
  }

  function stopSupplementPolling() {
    supplementPollTicket += 1;
    clearTimeoutImpl(supplementTimer);
    clearTimeoutImpl(pageTimer);
  }

  async function reloadReading(topicId, pollTicket) {
    const detail = await readTopic(topicId, route()[2] === 'text' ? 'text' : 'auto');
    if (pollTicket !== supplementPollTicket || !owns() || route()[1] !== topicId || editing === key()) return false;
    snapshot = { tags: snapshot.tags, ...detail };
    topics = topics.map((topic) => topic.id === detail.topic.id ? detail.topic : topic);
    return true;
  }

  async function pollPage(topicId, pollTicket) {
    if (pollTicket !== supplementPollTicket || !owns() || route()[1] !== topicId) return;
    const state = pageState(topicId);
    const generation = state.pollTicket = (state.pollTicket || 0) + 1;
    try {
      const result = await request(`/api/topics/${topicId}/interactive-page?status_only=true`);
      if (generation !== state.pollTicket || pollTicket !== supplementPollTicket || !owns() || route()[1] !== topicId) return;
      if (!['idle', 'queued', 'running', 'succeeded', 'failed'].includes(result.status)) return;
      const wasActive = pageActive(state);
      const changed = state.unavailable || state.status !== result.status;
      // Keep the finished page as page state so leaving and returning still shows
      // the result after the temporary toast has gone.
      const finished = wasActive && result.status === 'succeeded';
      if (finished && editing !== key()) {
        if (!await reloadReading(topicId, pollTicket) || generation !== state.pollTicket) return;
      }
      Object.assign(state, { status: result.status, error_message: result.error_message,
        unavailable: false, finished: finished || state.finished });
      if (changed && editing !== key()) render();
      if (finished) notify(route()[2] === 'text'
        ? '交互页面已生成，点击“交互页”查看。' : '交互页面已生成。');
    } catch (failure) {
      if (generation !== state.pollTicket || pollTicket !== supplementPollTicket) return;
      if (pageActive(state) && !state.unavailable) {
        state.unavailable = true;
        if (editing !== key()) render();
      }
    }
    if (pageActive(state)) {
      clearTimeoutImpl(pageTimer);
      pageTimer = setTimeoutImpl(() => { void pollPage(topicId, pollTicket); }, 2000);
      pageTimer?.unref?.();
    }
  }

  function restartSupplementPolling(topicId) {
    stopSupplementPolling();
    void pollSupplements(topicId, supplementPollTicket);
    void pollPage(topicId, supplementPollTicket);
  }

  async function pollSupplements(topicId, pollTicket) {
    if (pollTicket !== supplementPollTicket || !owns() || route()[1] !== topicId) return;
    const state = supplementState(topicId);
    try {
      const result = await request(`/api/topics/${topicId}/supplements?status_only=true`);
      if (!Array.isArray(result.items) || result.items.some((item) =>
        !['queued', 'running', 'updating_page', 'succeeded', 'failed', 'interrupted', 'page_failed'].includes(item.status))) {
        throw new Error('主题更新状态响应格式无效。');
      }
      if (pollTicket !== supplementPollTicket || !owns() || route()[1] !== topicId) return;
      const wasActive = state.items.some(supplementActive);
      const pending = result.items.some(supplementActive);
      const contentChanged = wasActive && !pending && result.items.some((item) =>
        ['succeeded', 'page_failed'].includes(item.status)
        && state.items.some((previous) => previous.run_id === item.run_id
          && previous.status !== item.status));
      if (contentChanged && editing !== key() && !await reloadReading(topicId, pollTicket)) return;
      const updated = state.unavailable || JSON.stringify(state.items) !== JSON.stringify(result.items);
      state.items = result.items;
      state.unavailable = false;
      if (wasActive && !state.items.length) state.message = '更新任务状态已失效，请核对当前主题后重新补充。';
      if (updated) renderSupplement();
      if (!pending && wasActive) {
        if (contentChanged) {
          if (supplementing === topicId || editing === key()) state.needsContentRender = true;
          else render();
          void refreshNavigation();
        }
        const failed = state.items.some((item) => ['failed', 'interrupted', 'page_failed'].includes(item.status));
        notify(state.message || (failed ? '补充处理已结束，请查看更新结果和失败提示。' : '主题已更新。'), { error: failed });
      }
      if (!pending && !state.submitting) {
        return;
      }
    } catch (failure) {
      if (pollTicket !== supplementPollTicket) return;
      if (!state.unavailable) { state.unavailable = true; renderSupplement(); }
    }
    supplementTimer = setTimeoutImpl(() => { void pollSupplements(topicId, pollTicket); }, 2000);
    supplementTimer?.unref?.();
  }

  async function submit(form) {
    if (form.dataset.saving) return;
    form.dataset.saving = 'yes';
    const fields = Object.fromEntries(new FormData(form));
    const [, , tab] = route();
    try {
      switch (form.dataset.form) {
        case 'fp-supplement': {
          const topic = snapshot?.topic;
          if (!topic || supplementState(String(topic.id)).submitting) break;
          const content = String(fields.content || '').trim();
          if (!content) { notify('补充内容不能为空。', { error: true }); break; }
          const topicId = String(topic.id);
          const state = supplementState(topicId);
          supplementDrafts.set(topicId, content);
          state.submitting = true;
          state.message = '';
          supplementing = '';
          renderSupplement({ composer: true });
          try {
            // Feedback applies to the latest topic; the displayed body remains
            // stable while earlier queue items and page generation finish.
            const latest = await request(`/api/topics/${topic.id}/content`);
            const expected = { expected_updated_at: latest.topic.updated_at, expected_content_hash: latest.contentHash };
            const receipt = await request(`/api/topics/${topic.id}/supplements`, 'POST', { content, ...expected });
            if (!receipt.run_id) throw new Error('主题更新回执无效。');
            state.items.push(receipt);
            state.submitting = false;
            if (supplementDrafts.get(topicId) === content) supplementDrafts.delete(topicId);
            if (owns() && route()[1] === topicId) {
              renderSupplement({ composer: true });
              restartSupplementPolling(topicId);
            }
          } catch (failure) {
            state.submitting = false;
            state.message = failure.message;
            if (owns() && route()[1] === topicId) {
              supplementing = topicId;
              renderSupplement({ composer: true });
            }
            throw failure;
          }
          break;
        }
        case 'fp-save-content': {
          if (saving || editing !== key()) break;
          if (!String(fields.name || '').trim() || !String(fields.content || '').trim()) {
            notify('标题和正文不能为空。', { error: true });
            break;
          }
          if (fields.content.length > 100000) {
            notify('主题正文不能超过 100,000 字符。', { error: true });
            break;
          }
          const current = key();
          const topic = snapshot.topic;
          const submitButton = form.querySelector('[type="submit"]');
          const cancelButton = form.querySelector('[data-action="fp-cancel-edit"]');
          const inputs = [...form.querySelectorAll('input[name="name"], textarea[name="content"]')];
          saving = true;
          inputs.forEach((input) => { input.disabled = true; });
          setTopicEditorReadOnly(form, true);
          if (cancelButton) cancelButton.disabled = true;
          if (submitButton) { submitButton.disabled = true; submitButton.textContent = '保存中…'; }
          try {
            const saved = await request(`/api/topics/${topic.id}/content`, 'PUT', {
              name: fields.name, content: fields.content, expected_name: topic.name,
              expected_updated_at: topic.updated_at, expected_content_hash: snapshot.contentHash,
            });
            if (current !== key()) break;
          snapshot = { tags: snapshot.tags, ...saved };
            topics = topics.map((item) => item.id === saved.topic.id ? { ...item, ...saved.topic } : item);
            editing = '';
            const [, , currentTab, currentTag] = route();
            const switchedToText = saved.topic.has_interactive_page && currentTab !== 'text';
            if (switchedToText) {
              const tagSuffix = currentTag ? `/${currentTag}` : '';
              location.hash = `topics/${saved.topic.id}/text${tagSuffix}`;
            }
            render();
            void refreshNavigation();
            notify(switchedToText ? '主题已保存。可在更多操作中选择「重新生成交互页」，将修改同步到交互页。' : '主题已保存。');
          } finally {
            saving = false;
            inputs.forEach((input) => { input.disabled = false; });
            setTopicEditorReadOnly(form, false);
            if (cancelButton) cancelButton.disabled = false;
            if (submitButton) { submitButton.disabled = false; submitButton.textContent = '保存'; }
          }
          break;
        }
        case 'fp-link': {
          const topic_id = fields.topic_id ? Number(fields.topic_id) : null;
          const detail = await request(`/api/entries/${tab}/topic-link`, topic_id === null ? 'DELETE' : 'POST',
            { topic_id, expected_topic_id: snapshot.topic?.id || null });
          updateEntry(detail);
          location.hash = `journal/${tab}`; break;
        }
      }
    } catch (failure) { notify(failure.message, { error: true }); }
    finally { delete form.dataset.saving; }
  }
  return { owns, refresh, refreshNavigation, refreshJournalRail, view, navigation, notebookIndex, resetNotebook, mountNotebookSearch, topicRail, click, submit,
    loadHistory, allowsInteractiveSource,
    supplementDraft, supplementComposer, supplementStatus, supplementControls: () => {
      const topicId = String(snapshot?.topic?.id);
      const state = supplementState(topicId);
      return { expanded: supplementing === topicId, submitting: state.submitting,
        active: state.items.some(supplementActive),
        pageDisabled: !hasTopicContent() || pageActive(pageState(topicId)) };
    } };
}