import { prepareDialog } from './dialogs.js';
import { REVIEW_PERIODS, shiftDay } from './data.js';
import { reviewRange } from './state.js';
import { escapeText as esc } from './text.js';
import { renderMarkdown } from './markdown.js';
import { dailyCalendarLabel, reviewCalendar, reviewCalendarRange } from './review-calendar.js';
import { interactivePageView } from './interactive-pages.js';
import { controlLabel } from './page-controls.js';
import { createReviewGenerationStatus, reviewNotice } from './review-generation.js';
import { icon } from './icons.js';
import { detailBackLink, detailDisclosure } from './detail-back.js';

const link = (hash, label, glyph) =>
  `<a class="text-button" href="#${esc(hash)}">${icon(glyph)}${esc(label)}</a>`;
const reviewActionIcons = {
  export: 'download-outline', generate: 'refresh-outline', 'generation-back': 'chevron-left-outline',
  'generation-close': 'close-outline', 'link-back': 'chevron-left-outline', reload: 'refresh-outline',
  'reset-draft': 'refresh-outline',
};
const button = (action, label, extra = '') => `<button type="button" class="button button-secondary button-small" data-action="fr-${action}" ${extra}>${icon(reviewActionIcons[action])}${esc(label)}</button>`;
const prose = (review) => {
  const cited = new Set();
  const content = renderMarkdown(review.content, (uri, label, formatted) => {
    const match = /^#journal\/([1-9][0-9]*)$/.exec(uri || '');
    if (match) {
      cited.add(match[1]);
      return `<a href="${esc(uri)}">${formatted || esc(label)}</a>`;
    }
    return formatted || esc(label);
  });
  const remaining = review.sources.filter((source) => !cited.has(String(source.id)));
  const references = remaining.length
    ? `<p>原文依据：${remaining.map((source) => link(`journal/${source.id}`, `记录 ${source.id}`)).join('、')}。</p>` : '';
  const stats = review.statistics;
  const actions = stats.actions.length
    ? `已完成的行动：${stats.actions.map((action) => link(`progress/${action.id}`, action.title)).join('、')}；结果可随后补充。` : '';
  return `${content}${references}<p>本期记录了 ${esc(stats.entries)} 条经历，完成了 ${esc(stats.completed)} 个行动，涉及 ${esc(stats.goals)} 个目标。${actions}</p>`;
};
export const reviewHash = (kind, start, card = '') => `reviews/${kind}/${start}${card ? `/${encodeURIComponent(card)}` : ''}`;

export function createReviewsClient({
  request, route, render, notify, updateEntry,
  setTimeoutImpl = globalThis.setTimeout, clearTimeoutImpl = globalThis.clearTimeout,
}) {
  let snapshot;
  let entry;
  let listing = [];
  let loaded = '';
  let snapshotRange = '';
  let failure = '';
  let ticket = 0;
  let draft;
  let draftKey;
  const drafts = new Map();
  let calendarCursor = '';
  let calendarKey = '';
  let dailyCalendar;
  let dailyDates = new Set();
  let anchorDay = '';
  let availableSources;
  let generation;
  let linkDrafts;
  let pageTimer;
  let pagePollTicket = 0;
  const pageRuns = new Map();
  const pageState = (id) => {
    if (!pageRuns.has(id)) pageRuns.set(id, { status: 'idle' });
    return pageRuns.get(id);
  };
  const pageActive = (state) => state.submitting || ['queued', 'running'].includes(state.status);
  const pageNotice = (review) => {
    const page = pageState(String(review.id));
    if (generationStatus.isActive()) return '';
    if (page.unavailable) return reviewNotice('reconnecting', 'refresh', '正在重新连接',
      '暂时无法获取交互页面生成状态，任务可能仍在运行。');
    if (pageActive(page)) {
      return page.status === 'queued'
        ? reviewNotice('queued', 'clock', '排队中', '交互页面生成任务已提交，完成后会自动刷新。')
        : reviewNotice('running', 'refresh', '正在生成交互页面', '你可以继续浏览，完成后会自动刷新。');
    }
    if (page.status === 'failed') return reviewNotice('failed', 'info', '交互页面生成失败',
      page.error_message || '回顾交互页面生成失败，请重试。',
      '<button type="button" class="button button-secondary button-small" data-action="fr-regenerate-page">重试生成</button>');
    return '';
  };
  const stopPagePolling = () => {
    pagePollTicket += 1;
    clearTimeoutImpl(pageTimer);
  };
  const generationStatus = createReviewGenerationStatus({
    request, setTimeoutImpl, clearTimeoutImpl,
    automaticPage: (page) => {
      if (!snapshot || loaded !== key() || route()[3] === 'edit' || generationStatus.isActive()) return;
      const state = pageState(String(snapshot.id));
      if (state.submitting || (!state.automatic && pageActive(state))) return;
      if (!page || String(page.review_id) !== String(snapshot.id)) {
        if (state.automatic) {
          pageRuns.delete(String(snapshot.id));
          render();
        }
        return;
      }
      if (state.request_id === page.request_id && state.status === page.status) return;
      const wasRunning = state.automatic && pageActive(state);
      Object.assign(state, page, { automatic: true, unavailable: false });
      if (page.status === 'succeeded') {
        const newer = page.version && !snapshot.interactive_page_url?.includes(`/${page.version}/`);
        if (wasRunning || newer) {
          generationStatus.pageCompleted();
          void refresh();
        }
      } else {
        generationStatus.dismiss();
        render();
      }
    },
    changed: () => {
      if (typeof document === 'undefined') return;
      const node = document.querySelector('.review-generation-status');
      if (node) {
        const generationHtml = generationStatus.view();
        const html = currentPageNotice() || generationHtml;
        const success = node.querySelector('.review-notice[data-state="succeeded"]');
        if (!generationHtml && success && !matchMedia('(prefers-reduced-motion: reduce)').matches) {
          const animation = success.animate([
            { height: `${success.offsetHeight}px`, opacity: 1 },
            { height: '0px', marginBottom: '0px', opacity: 0 },
          ], { duration: 200, easing: 'ease-out' });
          animation.onfinish = () => {
            success.remove();
            if (node.isConnected) node.innerHTML = currentPageNotice() || generationStatus.view();
          };
        } else {
          node.getAnimations().forEach((animation) => animation.cancel());
          node.innerHTML = html;
        }
      }
      const trigger = document.querySelector('[data-action=fr-generate]');
      if (trigger) trigger.disabled = availableSources === null || generationStatus.isActive();
    },
    completed: (run) => {
      if (!owns() || route()[1] === 'link') return;
      if (route()[3] === 'edit') {
        notify(run?.status === 'succeeded' ? '后台已生成新回顾；当前编辑草稿已保留，可点击「读取最新回顾」查看。'
          : run?.message || '生成状态已失效，请核对当前内容后重新生成。', { error: run?.status !== 'succeeded' });
        return;
      }
      void refresh();
    },
  });
  const owns = () => route()[0] === 'reviews';
  const key = () => route().join('/');
  const currentPageNotice = () => (
    snapshot && loaded === key() && route()[3] !== 'edit' ? pageNotice(snapshot) : ''
  );
  const selected = () => {
    const [, kind, day] = route();
    return reviewRange(REVIEW_PERIODS[kind] ? kind : 'daily', 0,
      day && /^\d{4}-\d{2}-\d{2}$/.test(day) ? `${day}T12:00:00` : new Date());
  };
  const header = (title, back = '', actions = '', pending = false) => `${back
    ? detailBackLink(`#${back}`, back.startsWith('journal/') ? '返回随手记' : '返回回顾', '← ', 'text-button') : ''}
    <header class="page-header${back ? '' : ' page-heading'}"><h1>${esc(title)}</h1>${actions ? `<div class="page-content-actions"${pending ? ' inert' : ''}>${actions}</div>` : ''}</header>`;
  const generationPanel = (review) => `<section class="review-generation-status" aria-label="回顾生成状态">${(review && pageNotice(review)) || generationStatus.view()}</section>`;
  const calendarMarkup = (kind, range, inline) =>
    reviewCalendar(kind, range, calendarCursor || range.start, new Date(), dailyDates, { inline });

  async function allReviews() {
    const items = [];
    while (true) {
      const page = await request(`/api/reviews?limit=200&offset=${items.length}`);
      items.push(...page.items);
      if (items.length >= page.total || !page.items.length) return items;
    }
  }

  async function loadDailyDates(range, { reload = false } = {}) {
    if (!range.key.startsWith('daily:')) return;
    const current = key();
    const cursor = calendarCursor || range.start;
    const month = cursor.slice(0, 7);
    if (!reload && dailyCalendar?.month === month && dailyCalendar.route === current) return;
    if (dailyCalendar?.month !== month) dailyDates = new Set();
    const loading = { month, route: current };
    dailyCalendar = loading;
    const { first, last } = reviewCalendarRange(cursor);
    try {
      const { dates } = await request(`/api/reviews/daily/dates?${new URLSearchParams({
        start_date: first, end_date: last,
      })}`);
      if (dailyCalendar !== loading || !owns() || current !== key()
          || (calendarCursor || range.start).slice(0, 7) !== month) return;
      dailyDates = new Set(dates);
      if (typeof document === 'undefined') return;
      const picker = document.querySelector('#review-period-picker');
      // Updating markers in place keeps the open calendar and its focus intact.
      for (const option of picker?.querySelectorAll('[data-action="fr-calendar-select"]') || []) {
        const day = option.dataset.value;
        const marked = dailyDates.has(day);
        const label = dailyCalendarLabel(day, marked);
        option.setAttribute('aria-label', label);
        if (option.classList.contains('calendar-day')) {
          option.title = label;
          if (marked) option.dataset.heat = '2';
          else delete option.dataset.heat;
        } else option.classList.toggle('has-review', marked);
      }
    } catch {
      if (dailyCalendar === loading) dailyCalendar = undefined;
    }
  }

  function generationSources(kind, day) {
    return request(`/api/reviews/generation-sources?${new URLSearchParams({ review_type: kind, date: day })}`)
      .catch((error) => error.code === 'missing_review' ? { items: [] } : undefined);
  }

  async function pollReviewPage(reviewId, pollTicket) {
    if (pollTicket !== pagePollTicket || !owns() || String(snapshot?.id) !== reviewId) return;
    const state = pageState(reviewId);
    try {
      const result = await request(`/api/reviews/${reviewId}/interactive-page`);
      if (pollTicket !== pagePollTicket || !owns() || String(snapshot?.id) !== reviewId) return;
      if (!['idle', 'queued', 'running', 'succeeded', 'failed'].includes(result?.status)) return;
      const wasActive = pageActive(state);
      const changed = state.unavailable || state.status !== result.status;
      const finished = wasActive && result.status === 'succeeded';
      Object.assign(state, { status: result.status, error_message: result.error_message,
        unavailable: false, finished: finished || state.finished });
      if (finished) {
        generationStatus.pageCompleted();
        await refresh();
        return;
      }
      if (changed && route()[3] !== 'edit') render();
    } catch {
      if (pollTicket !== pagePollTicket) return;
      if (pageActive(state) && !state.unavailable) {
        state.unavailable = true;
        if (route()[3] !== 'edit') render();
      }
    }
    if (pageActive(state)) {
      clearTimeoutImpl(pageTimer);
      pageTimer = setTimeoutImpl(() => { void pollReviewPage(reviewId, pollTicket); }, 2000);
      pageTimer?.unref?.();
    }
  }

  async function refresh() {
    stopPagePolling();
    if (!owns()) return;
    const refreshTicket = ++ticket;
    const current = key();
    if (generation && generation.route !== current) generation = undefined;
    if (calendarKey !== current) calendarCursor = '';
    loaded = '';
    failure = '';
    render();
    try {
      if (route()[1] === 'link') {
        const [detail, reviews] = await Promise.all([
          request(`/api/entries/${route()[2]}`), allReviews(),
        ]);
        if (refreshTicket !== ticket || current !== key()) return;
        entry = detail;
        linkDrafts = undefined;
        listing = reviews.filter((review) => !review.source_review_ids?.length);
        snapshot = undefined;
        snapshotRange = '';
      } else {
        const range = selected();
        const kind = range.key.split(':')[0];
        let detail;
        if (kind === 'daily') {
          const detailRequest = request(`/api/reviews/daily/by-date?${new URLSearchParams({ date: range.start })}`);
          void loadDailyDates(range, { reload: true });
          ({ review: detail } = await detailRequest);
        } else {
          const reviews = await request(`/api/reviews?${new URLSearchParams({ review_type: kind, start_date: range.start })}`);
          detail = reviews.items[0] ? await request(`/api/reviews/${reviews.items[0].id}`) : undefined;
        }
        const sources = kind !== 'daily' && !detail ? await generationSources(kind, range.start) : undefined;
        if (detail && (typeof detail.content !== 'string' || !detail.content.trim())) throw new Error('回顾正文无效。');
        if (refreshTicket !== ticket || current !== key()) return;
        snapshot = detail;
        snapshotRange = range.key;
        availableSources = kind === 'daily' && !detail ? null : sources?.items?.length;
        if (!anchorDay || anchorDay < range.start || anchorDay > range.end) anchorDay = range.start;
        if (route()[3] === 'edit' && draftKey !== current) { draft = drafts.get(current) ?? detail?.content; draftKey = current; }
        if (route()[3] !== 'edit') { draft = undefined; draftKey = undefined; }
      }
      loaded = current;
      render();
      if (snapshot?.id && route()[3] !== 'edit' && !pageState(String(snapshot.id)).automatic &&
          pageActive(pageState(String(snapshot.id)))) {
        void pollReviewPage(String(snapshot.id), pagePollTicket);
      }
      if (route()[1] !== 'link' && availableSources === null) {
        const sources = await generationSources('daily', selected().start);
        if (refreshTicket !== ticket || current !== key()) return;
        availableSources = sources?.has_cli ? 'cli' : sources?.items?.length;
        const calendarOpen = typeof document !== 'undefined'
          && document.querySelector('#review-period-picker:popover-open');
        render();
        if (calendarOpen) showCalendar();
      }
    } catch (error) {
      if (refreshTicket !== ticket || current !== key()) return;
      failure = error.message;
      loaded = current;
      render();
    }
  }

  function generationDialog() {
    if (!generation || generation.loading) return '';
    const label = REVIEW_PERIODS[generation.kind].label;
    const daily = generation.kind === 'daily';
    const sourceLabel = generation.kind === 'weekly' ? '日报' : '周报';
    const data = generation.sources;
    const form = data ? `<form data-form="fr-generate" class="form-stack">
      <p>生成${label}：${esc(data.start_date)} 至 ${esc(data.end_date)}</p>
      ${daily ? `<p>将使用 ${esc(data.start_date)} 的${data.items.length ? ` ${esc(data.items.length)} 条可用记录` : ''}${data.has_cli ? `${data.items.length ? '和' : ''} Siada CLI 工作摘要` : ''}生成日报。${data.items.length ? '记录按发生日期归属，发生时间未知时按记录日期归属。' : ''}${data.has_cli ? 'CLI 摘要按北京时间筛选，包含本机各项目的请求和回复摘录。' : ''}</p>` : `<fieldset><legend>选择用于总结的${sourceLabel}日期</legend>
      ${data.items.map((item) => `<label class="review-source-option"><input type="checkbox" name="source_dates" value="${esc(item.start_date)}" ${(generation.selected || data.items.map((source) => source.start_date)).includes(item.start_date) ? 'checked' : ''}>
        ${esc(item.start_date)}${item.start_date !== item.end_date ? ` 至 ${esc(item.end_date)}` : ''}</label>`).join('')
        || `<p>这个周期还没有可选${sourceLabel}，请先生成来源回顾或选择其他日期。</p>`}</fieldset>`}
      ${generation.kind === 'monthly' ? '<p>跨月周报会保留整周范围，请按需要选择。</p>' : ''}
      ${data.existing_review_id ? `<p class="review-overwrite-notice">生成后会覆盖本期${label}，包括手动修改的内容。</p>` : ''}
      <p role="alert" hidden></p>
      <div class="dialog-actions">${daily ? button('generation-close', '取消', 'autofocus') : button('generation-back', '重新选择日期')}
        <button type="submit" class="button button-primary" ${data.items.length || data.has_cli ? '' : 'disabled'}>${generation.busy ? '正在提交…' : generationLabel(label, data)}</button></div>
    </form>` : `<form data-form="fr-generation-date" class="form-stack">
      <label>选择${generation.kind === 'weekly' ? '目标周内的日期' : '目标月内的日期'}
        <input type="date" name="date" value="${esc(generation.date)}" required autofocus></label>
      <p>选择日期后，可以勾选该${generation.kind === 'weekly' ? '周' : '月'}内已有的${sourceLabel}进行总结。</p>
      <p role="alert" hidden></p>
      <div class="dialog-actions">${button('generation-close', '取消')}
        <button type="submit" class="button button-primary">选择${sourceLabel}日期</button></div>
    </form>`;
    const html = `<dialog id="review-generation-dialog" class="review-generation-dialog paper-dialog" aria-labelledby="review-generation-title">
      <div class="dialog-header"><h2 id="review-generation-title">生成${label}</h2>
        <button type="button" class="icon-button" data-action="fr-generation-close" aria-label="关闭" title="关闭">${icon('close')}</button></div>
      <div class="dialog-body">${form}</div></dialog>`;
    queueMicrotask(showGenerationDialog);
    return generation.busy ? html.replaceAll('<button ', '<button disabled ').replaceAll('<input ', '<input disabled ') : html;
  }

  function generationLabel(label, sources) {
    return sources.existing_review_id ? `生成${label}并覆盖已有内容` : `生成${label}`;
  }

  function showGenerationDialog() {
    const dialog = document.querySelector('#review-generation-dialog');
    if (!dialog) return;
    if (!dialog.dataset.bound) {
      dialog.dataset.bound = 'yes';
      dialog.addEventListener('cancel', (event) => {
        event.preventDefault();
        if (generation?.busy) return;
        generation = undefined;
        render();
      });
      dialog.addEventListener('change', (event) => {
        if (!generation) return;
        if (event.target.name === 'source_dates') {
          generation.selected = new FormData(dialog.querySelector('form')).getAll('source_dates');
        } else if (event.target.name === 'date') generation.date = event.target.value;
      });
    }
    if (!dialog.open) dialog.showModal();
  }

  function view(inlineCalendar = false) {
    const [, period, day, mode] = route();
    const loading = loaded !== key();
    const error = loading ? '' : failure;
    const status = loading ? reviewNotice('running', 'refresh', '正在读取回顾', '正在获取当前周期的回顾内容。')
      : error ? reviewNotice('failed', 'info', '读取回顾失败', error, button('reload', '重新加载')) : '';
    if (status && period === 'link') return header('回顾', `journal/${day}`) + generationPanel() + status;
    if (period === 'link') {
      if (linkDrafts) return header('调整关联回顾正文', `journal/${entry.entry.id}`)
        + `<form data-form="fr-link-save" class="form-stack card"><p>请同步调整受影响回顾的文字，移除已解除来源支持的内容。清空正文会删除该回顾。</p>
        ${Object.entries(linkDrafts.updates).map(([id, update]) => `<label>回顾 ${esc(id)} 正文<textarea name="review-${esc(id)}" rows="14">${esc(update.content)}</textarea></label>`).join('')}
        <p role="alert" hidden></p><div class="dialog-actions">${button('link-back', '重新选择回顾')}<button class="button button-primary">${icon('save-outline')}保存正文与关联</button></div></form>`;
      return header('选择回顾', `journal/${entry.entry.id}`) + `<form data-form="fr-link" class="form-stack card">
        <label>将记录放进哪一条回顾<select name="review_id"><option value="">不关联回顾</option>${listing.map((review) =>
          `<option value="${review.id}" ${entry.review?.id === review.id ? 'selected' : ''}>${esc(REVIEW_PERIODS[review.review_type].label)} · ${review.start_date}</option>`).join('')}</select></label>
        <p>较早记录可作为对照，未知发生时间可作为背景。每条记录只关联一条回顾。</p>
        <button class="button button-primary">继续调整回顾正文${icon('chevron-right-outline')}</button></form>`;
    }
    const range = selected();
    const kind = range.key.split(':')[0];
    const currentHash = reviewHash(kind, range.start);
    if (status && mode === 'edit') return header('回顾', `${currentHash}/text`) + generationPanel() + status;
    const config = REVIEW_PERIODS[kind];
    const review = status && snapshotRange !== range.key ? undefined : snapshot;
    const textMode = mode === 'text';
    const interactive = review?.has_interactive_page && mode !== 'edit'
      ? interactivePageView({
        url: review.interactive_page_url, title: `${config.label} · ${range.title}`,
        sourceIds: review.sources.map((source) => source.id),
      }) : '';
    const modeSwitch = interactive ? `<div class="topic-reading-bar">
      <nav class="topic-reading-views" aria-label="回顾视图">
        <a href="#${currentHash}"${textMode ? '' : ' aria-current="page"'}>交互页</a>
        <a href="#${currentHash}/text"${textMode ? ' aria-current="page"' : ''}>原文</a>
      </nav></div>` : '';
    const page = review ? pageState(String(review.id)) : { status: 'idle' };
    const pageLabel = pageActive(page) ? '正在生成交互页面…' : review?.has_interactive_page ? '重新生成交互页面' : '生成交互页面';
    const navigationDay = anchorDay >= range.start && anchorDay <= range.end ? anchorDay : range.start;
    const generateDisabled = availableSources === null || generationStatus.isActive() || generation?.loading ? 'disabled' : '';
    const actions = review ? `<span class="topic-control-group">
        <button type="button" class="icon-button" aria-label="${pageLabel}" data-action="fr-regenerate-page"${pageActive(page) || generationStatus.isActive() ? ' disabled' : ''}>${icon('refresh-outline')}</button>
        <span class="topic-control-tooltip" role="tooltip">${pageLabel}</span></span>
      <span class="topic-control-group"><a class="icon-button" aria-label="编辑回顾" href="#${currentHash}/edit">${icon('edit-outline')}</a>
        <span class="topic-control-tooltip" role="tooltip">编辑回顾</span></span>
      <button type="button" class="icon-button review-more-trigger" aria-label="更多回顾操作" title="更多回顾操作" popovertarget="review-more">${icon('ellipsis-outline')}</button>
      <div id="review-more" popover role="group" aria-label="更多回顾操作">${button('generate', `重新生成${config.label}`, generateDisabled)}${button('export', '导出 Markdown')}</div>` : '';
    const sourceLabel = { daily: '随手记', weekly: '日报', monthly: '周报' }[kind];
    const unit = { daily: '天', weekly: '周', monthly: '月' }[kind];
    const navigation = `<header class="page-heading review-workspace-heading"><h1>回顾</h1></header>
      <div class="review-toolbar report-navigation"><nav class="period-switch review-period-switch" aria-label="回顾周期">
      ${Object.entries(REVIEW_PERIODS).map(([type, item]) =>
      `<a class="${type === kind ? 'active' : ''}" href="#${esc(reviewHash(type, reviewRange(type, 0, `${navigationDay}T12:00:00`).start))}" ${type === kind ? 'aria-current="page"' : ''}>${esc(item.label)}</a>`).join('')}</nav>
      <nav class="review-period-nav" aria-label="日期导航">${link(reviewHash(kind, reviewRange(kind, 0, `${shiftDay(range.start, -1)}T12:00:00`).start), `上一${unit}`, 'chevron-left-outline')}
      <button type="button" class="review-control review-calendar-trigger" data-action="fr-calendar" aria-expanded="${Boolean(!status && calendarCursor)}" aria-controls="review-period-picker" ${status ? 'disabled' : ''}>${controlLabel('calendar', '选择日期')}</button>
      ${range.start >= reviewRange(kind, 0).start ? `<span class="review-control is-disabled" aria-disabled="true">下一${unit}</span>` : link(reviewHash(kind, reviewRange(kind, 1, `${range.start}T12:00:00`).start), `下一${unit}`, 'chevron-right-outline')}
      ${link(reviewHash(kind, reviewRange(kind, 0).start), kind === 'daily' ? '今天' : `本${unit}`)}</nav>${inlineCalendar
        ? calendarMarkup(kind, range, true) : ''}</div>
      ${header(`${config.label} · ${range.title}`, '', actions, Boolean(status))}
      ${modeSwitch}
      ${generationPanel(review)}`;
    if (status) return navigation + `<div class="review-main">${status}</div>`;
    if (review && mode === 'edit') {
      const hasDiverged = draft !== undefined && draft !== review.content;
      return header('按我的理解调整', `${currentHash}/text`)
        + `<form data-form="fr-content-edit" class="form-stack card"><label>回顾正文<textarea name="content" rows="20" required>${esc(draft ?? review.content)}</textarea></label>
        ${hasDiverged ? `<details class="review-latest-diff"><summary>查看服务器最新正文</summary><pre>${esc(review.content)}</pre>${button('reset-draft', '载入最新正文替换草稿')}</details>` : ''}
        <p role="alert" hidden></p><div class="dialog-actions"><button class="button button-primary">${icon('save-outline')}保存</button>${button('reload', '读取最新回顾')}${link(`${currentHash}/text`, '取消', 'close-outline')}</div></form>`;
    }
    const overlays = `${calendarCursor && !inlineCalendar ? calendarMarkup(kind, range, false) : ''}${generationDialog()}`;
    const sourceReviewsHtml = review?.source_reviews?.length
      ? `<details class="card" ${detailDisclosure(`${currentHash}-reviews`)}><summary>来源回顾</summary>${review.source_reviews.map((source) =>
        `<a class="review-source-row" href="#${esc(reviewHash(source.review_type, source.start_date))}">${esc(`${REVIEW_PERIODS[source.review_type].label} · ${source.start_date} 至 ${source.end_date}`)}</a>`).join('')}</details>` : '';
    const emptySourceHash = kind === 'daily' ? 'journal'
      : kind === 'weekly' ? reviewHash('daily', range.start)
      : reviewHash('weekly', reviewRange('weekly', 0, `${range.start}T12:00:00`).start);
    if (interactive && !textMode) {
      return navigation + overlays + interactive + `<section class="review-main review-interactive-footer">
        ${sourceReviewsHtml}
        <details class="card" ${detailDisclosure(`${currentHash}-records`)}><summary>原文依据与本期统计</summary><div class="review-prose">${prose(review)}</div></details>
        ${button('export', '导出 Markdown')}
      </section>`;
    }
    return navigation + overlays + `<section class="review-main">
      ${sourceReviewsHtml}
      ${review ? `<article class="card review-prose">${prose(review)}</article>`
        : `<section class="card review-empty"><h2>本期还没有${config.label}</h2>
          <p>${availableSources === 'cli' ? '当天有可用于生成日报的 Siada CLI 工作记录。' : availableSources === null ? '正在读取可用记录…' : availableSources === 0 ? `本期暂无可用于生成的${sourceLabel}。` : availableSources ? `可使用 ${availableSources} 条${sourceLabel}生成本期${config.label}。` : `从本期${sourceLabel}生成${config.label}。`}</p>
          ${availableSources === 0 ? link(emptySourceHash, `查看${sourceLabel}`)
            : `<button type="button" class="button button-primary" data-action="fr-generate" ${generateDisabled}>${icon('sparkle')}生成${config.label}</button>`}</section>`}
      </section>`;
  }

  function showCalendar(focusAction = '') {
    const popup = document.querySelector('#review-period-picker');
    const trigger = document.querySelector('[data-action=fr-calendar]');
    if (!popup || !trigger) return;
    popup.addEventListener('toggle', (event) => {
      if (event.newState !== 'closed' || !popup.isConnected) return;
      calendarCursor = '';
      trigger.setAttribute('aria-expanded', 'false');
      popup.remove();
      void loadDailyDates(selected());
    });
    popup.showPopover();
    const anchor = trigger.getBoundingClientRect();
    const box = popup.getBoundingClientRect();
    const left = Math.max(16, Math.min(anchor.right - box.width, innerWidth - box.width - 16));
    const top = anchor.bottom + 8 + box.height <= innerHeight - 16
      ? anchor.bottom + 8
      : Math.max(16, Math.min(anchor.top - box.height - 8, innerHeight - box.height - 16));
    popup.style.left = `${left}px`;
    popup.style.top = `${top}px`;
    const focus = focusAction ? popup.querySelector(`[data-action="${focusAction}"]`)
      : popup.querySelector('.review-calendar-option.selected:not(:disabled)');
    (focus || popup.querySelector('button')).focus({ preventScroll: true });
  }

  async function click(element) {
    const { action, block: blockId, row, column } = element.dataset;
    element.closest?.('#review-more')?.hidePopover();
    if (action === 'fr-generation-dismiss') {
      generationStatus.dismiss();
      return;
    }
    if (action === 'fr-generation-retry') {
      const run = generationStatus.current();
      if (!run || element.disabled) return;
      element.disabled = true;
      try {
        const receipt = await request(`/api/reviews/generation-runs/${encodeURIComponent(run.run_id)}/retry`, 'POST', {});
        generationStatus.accept(receipt);
      } catch (error) { notify(error.message, { error: true }); }
      finally { element.disabled = false; }
      return;
    }
    if (action === 'fr-generate') {
      const range = selected();
      const kind = range.key.split(':')[0];
      if (generation?.busy || generation?.loading || generationStatus.isActive()) return;
      const current = { kind, date: range.start, route: key(), loading: kind === 'daily' };
      generation = current;
      if (kind === 'daily') {
        element.disabled = true;
        const children = [...element.childNodes];
        element.textContent = '正在读取…';
        try {
          await prepareDialog(element, () => request(`/api/reviews/generation-sources?${new URLSearchParams({
            review_type: kind, date: range.start,
          })}`), sources => {
            if (generation !== current || key() !== current.route) return;
            current.sources = sources;
            current.loading = false;
          }, error => notify(error.message, { error: true }));
        } finally {
          element.disabled = false;
          element.replaceChildren(...children);
          if (generation === current && current.loading) {
            generation = undefined;
            if (!element.isConnected && key() === current.route) render();
          }
        }
        if (generation !== current) return;
      }
      render();
      showGenerationDialog();
      return;
    }
    if (action === 'fr-generation-close' || action === 'fr-generation-back') {
      if (generation?.busy) return;
      if (action === 'fr-generation-back') { generation.sources = undefined; generation.selected = undefined; }
      else generation = undefined;
      render();
      if (generation) showGenerationDialog();
      return;
    }
    if (action === 'fr-calendar' || action === 'fr-calendar-close') {
      calendarCursor = action === 'fr-calendar' && !calendarCursor ? selected().start : '';
      calendarKey = key();
      render();
      if (calendarCursor) showCalendar();
      else document.querySelector('[data-action=fr-calendar]')?.focus({ preventScroll: true });
      await loadDailyDates(selected());
      return;
    }
    if (action === 'fr-calendar-prev' || action === 'fr-calendar-next') {
      const range = selected();
      const kind = range.key.split(':')[0];
      const month = new Date(`${(calendarCursor || range.start).slice(0, 7)}-01T12:00:00`);
      const step = action === 'fr-calendar-prev' ? -1 : 1;
      month.setMonth(month.getMonth() + step * (kind === 'monthly' ? 12 : 1));
      calendarCursor = shiftDay(month, 0);
      calendarKey = key();
      const picker = document.querySelector('#review-period-picker');
      if (picker) {
        const inline = !picker.hasAttribute('popover');
        picker.outerHTML = calendarMarkup(kind, range, inline);
        if (inline) document.querySelector(`#review-period-picker [data-action="${action}"]`)?.focus({ preventScroll: true });
        else showCalendar(action);
      }
      await loadDailyDates(range);
      return;
    }
    if (action === 'fr-calendar-select') {
      const hash = reviewHash(selected().key.split(':')[0], element.dataset.value);
      calendarCursor = '';
      if (location.hash === `#${hash}`) {
        render();
        await loadDailyDates(selected());
      }
      else location.hash = hash;
      return;
    }
    if (action === 'fr-regenerate-page' && snapshot?.id) {
      const reviewId = String(snapshot.id);
      const state = pageState(reviewId);
      if (element.disabled || pageActive(state) || generationStatus.isActive()) return;
      state.submitting = true;
      state.automatic = false;
      state.finished = false;
      render();
      try {
        const receipt = await request(`/api/reviews/${reviewId}/interactive-page`, 'POST', {});
        if (!receipt.request_id || !['queued', 'running'].includes(receipt.status)) throw new Error('页面生成回执无效。');
        Object.assign(state, receipt, { submitting: false });
        render();
        void pollReviewPage(reviewId, pagePollTicket);
      } catch (error) {
        Object.assign(state, { submitting: false, status: 'failed', error_message: error.message });
        render();
        notify(error.message, { error: true });
      }
      return;
    }
    if (action === 'fr-link-back') { linkDrafts = undefined; render(); return; }
    if (action === 'fr-reset-draft' && snapshot) {
      draft = snapshot.content;
      if (draftKey) drafts.delete(draftKey);
      render();
      notify('已载入最新回顾正文。');
      return;
    }
    if (action === 'fr-reload') { calendarCursor = ''; await refresh(); return; }
    if (action === 'fr-cancel-edit') { location.hash = key().split('/').slice(0, 4).join('/'); return; }
    if (action === 'fr-export') {
      const range = selected();
      const markdown = [`# ${REVIEW_PERIODS[snapshot.review_type].label} · ${range.title}`,
        snapshot.content,
        '## 原文依据', ...snapshot.sources.map((e) => `- [记录 ${e.id}](${location.origin}/#journal/${e.id})\n\n${e.content}`)].join('\n\n');
      const url = URL.createObjectURL(new Blob([markdown], { type: 'text/markdown;charset=utf-8' }));
      const anchor = document.createElement('a');
      anchor.href = url; anchor.download = `siada-${snapshot.review_type}-${range.start}.md`; anchor.click();
      setTimeout(() => URL.revokeObjectURL(url), 1000);
      return;
    }
  }

  async function submit(form) {
    if (form.dataset.saving) return;
    form.dataset.saving = 'yes';
    const fields = Object.fromEntries(new FormData(form));
    try {
      if (form.dataset.form === 'fr-generation-date' || form.dataset.form === 'fr-generate') {
        const current = generation;
        if (!current || current.busy) return;
        if (form.dataset.form === 'fr-generation-date') {
          current.date = fields.date;
          const data = await request(`/api/reviews/generation-sources?${new URLSearchParams({
            review_type: current.kind, date: current.date,
          })}`);
          if (generation !== current) return;
          current.sources = data;
          render();
          showGenerationDialog();
          return;
        }
        const source_dates = new FormData(form).getAll('source_dates');
        if (current.kind !== 'daily' && !source_dates.length) throw new Error('请至少选择一条来源回顾。');
        current.selected = source_dates;
        current.busy = true;
        const controls = [...document.querySelector('#review-generation-dialog').querySelectorAll('button, input')];
        controls.forEach((control) => { control.disabled = true; });
        const submitButton = form.querySelector('[type=submit]');
        submitButton.textContent = '正在提交…';
        try {
          const statusUrl = `/api/reviews/generation-runs?${new URLSearchParams({
            review_type: current.kind, date: current.sources.start_date,
          })}`;
          const previous = await request(statusUrl).catch(() => null);
          let result;
          try {
            result = await request('/api/reviews/generation-runs', 'POST',
              current.kind === 'daily' ? { date: current.date } : {
                review_type: current.kind, date: current.date, source_dates,
              });
          } catch (error) {
            const recovered = await request(statusUrl).catch(() => null);
            const run = recovered?.run;
            if (!run || (run.run_id === previous?.run?.run_id && !['queued', 'running'].includes(run.status))
                || (!previous && !['queued', 'running'].includes(run.status))) {
              const uncertain = error.name === 'TimeoutError' || error.name === 'TypeError';
              throw new Error(uncertain ? '提交结果暂时无法确认，请重新读取生成状态后再试。' : error.message);
            }
            result = run;
          }
          if (generation === current) {
            // Close the native modal before refreshing the review data.
            document.querySelector('#review-generation-dialog')?.close();
            generation = undefined;
          }
          notify('已提交生成任务。');
          const hash = reviewHash(result.review_type, result.start_date);
          if (key() === current.route) {
            generationStatus.accept(result);
            if (location.hash !== `#${hash}`) {
              location.hash = hash;
              render();
            } else await refresh();
          }
        } finally {
          current.busy = false;
          controls.forEach((control) => { control.disabled = false; });
          submitButton.textContent = generationLabel(REVIEW_PERIODS[current.kind].label, current.sources);
        }
        return;
      } else if (form.dataset.form === 'fr-content-edit') {
        draft = fields.content;
        drafts.set(draftKey, draft);
        if (!draft.trim()) throw new Error('请填写回顾正文。');
        await request(`/api/reviews/${snapshot.id}`, 'PATCH', {
          expected_row_version: snapshot.row_version, content: draft,
          source_entry_ids: snapshot.sources.map((source) => source.id),
        });
        drafts.delete(draftKey);
        draft = undefined;
        location.hash = `${reviewHash(snapshot.review_type, snapshot.start_date)}/text`;
      } else if (form.dataset.form === 'fr-link') {
        const review_id = fields.review_id ? Number(fields.review_id) : null;
        const old = entry.review;
        const target = review_id ? await request(`/api/reviews/${review_id}`) : null;
        const updates = {};
        if (old) {
          const previous = await request(`/api/reviews/${old.id}`);
          updates[old.id] = { expected_row_version: previous.row_version,
            content: previous.content,
            source_entry_ids: previous.sources.filter((source) => source.id !== entry.entry.id).map((source) => source.id) };
        }
        if (target) {
          updates[target.id] = { expected_row_version: target.row_version, content: target.content,
            source_entry_ids: [...new Set([...target.sources.map((source) => source.id), entry.entry.id])] };
        }
        linkDrafts = { review_id, expected_review_id: old?.id || null, updates };
        render();
        return;
      } else if (form.dataset.form === 'fr-link-save') {
        for (const [id, update] of Object.entries(linkDrafts.updates)) update.content = fields[`review-${id}`];
        updateEntry(await request(`/api/entries/${entry.entry.id}/review-link`, linkDrafts.review_id ? 'POST' : 'DELETE', {
          ...linkDrafts,
        }));
        location.hash = `journal/${entry.entry.id}`;
      }
      notify('已保存。');
    } catch (error) {
      let message = error.message;
      if (form.dataset.form === 'fr-content-edit') {
        message += ' 输入已保留；请查看最新正文后再保存。';
      } else if (form.dataset.form === 'fr-link') {
        const latest = await request(`/api/entries/${entry.entry.id}`).catch(() => null);
        if (latest) entry = latest;
      }
      notify(message, { error: true });
      const errorNode = form.querySelector('[role=alert]');
      if (errorNode) { errorNode.hidden = false; errorNode.textContent = message; }
    } finally { delete form.dataset.saving; }
  }
  function setDraft(value) {
    draft = value;
    if (draftKey) drafts.set(draftKey, value);
  }
  function startGenerationStatus() {
    if (!owns() || route()[1] === 'link') { generationStatus.stop(); return; }
    const range = selected();
    generationStatus.start(range.key.split(':')[0], range.start);
  }
  return { owns, view, refresh, click, submit, setDraft,
    startGenerationStatus, stopGenerationStatus: () => { generationStatus.stop(); stopPagePolling(); } };
}