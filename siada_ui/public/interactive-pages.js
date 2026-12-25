import { escapeText as esc } from './text.js';
import { reviewNotice } from './review-generation.js';

const pagePath = /^\/api\/interactive-pages\/(topic|review)\/[1-9]\d*\/[a-f0-9]{32}\/index\.html$/;

export function notebookThumbnailUrl(topic) {
  const url = topic?.interactive_page_url;
  return topic?.has_interactive_page && pagePath.test(url || '')
    && url.startsWith('/api/interactive-pages/topic/') ? url : '';
}

export function interactivePageThumbnail(topic, title) {
  const url = notebookThumbnailUrl(topic);
  if (!url) return '';
  return `<iframe class="notebook-page-thumbnail" src="${esc(url)}" title="${esc(title)}"
    loading="lazy" sandbox="allow-scripts" referrerpolicy="no-referrer" inert tabindex="-1"></iframe>`;
}

export function interactivePageView({ url, title, sourceIds }) {
  if (!pagePath.test(url || '')) return '';
  const version = url.split('/').at(-2);
  return `<section class="interactive-page">
    <div class="interactive-page-status">${reviewNotice('running', 'refresh', '正在打开交互页面', '页面加载完成后会自动显示。')}</div>
    <iframe class="interactive-page-frame" src="${esc(url)}" title="${esc(title)}"
      sandbox="allow-scripts" referrerpolicy="no-referrer"
      data-version="${version}"${sourceIds ? ` data-sources="${esc(sourceIds.map(String).join(' '))}"` : ''}></iframe>
  </section>`;
}

export function handleInteractivePageMessage(event, root, navigate, allowsSource) {
  const frame = [...root.querySelectorAll('.interactive-page-frame')]
    .find((item) => item.contentWindow === event.source);
  const data = event.data;
  if (!frame || !data || typeof data !== 'object' || data.version !== frame.dataset.version) return false;
  const status = frame.closest('.interactive-page').querySelector('.interactive-page-status');
  if (data.type === 'journal-page-source') {
    if (typeof data.id !== 'string' || !/^[1-9]\d*$/.test(data.id)) return false;
    const openSource = () => navigate(`journal/${data.id}`, { trigger: frame });
    if (frame.dataset.sources !== undefined) {
      if (!frame.dataset.sources.split(' ').includes(data.id)) return false;
      openSource();
    } else {
      if (!allowsSource || !frame.closest('.topic-detail-page')) return false;
      void allowsSource(data.id).then((allowed) => {
        if (allowed && frame.isConnected) openSource();
      });
    }
  } else if (data.type === 'journal-page-resize') {
    if (!Number.isFinite(data.height) || data.height < 0) return false;
    // A body with min-height: 100vh reports the frame height back on every resize.
    const height = `${Math.max(480, Math.min(Math.ceil(data.height), 12000))}px`;
    if (frame.style.height !== height) frame.style.height = height;
  } else if (data.type === 'journal-page-ready') {
    frame.dataset.ready = 'true';
    if (frame.dataset.failed !== 'true') status.hidden = true;
  } else if (data.type === 'journal-page-error') {
    const error = {};
    for (const key of ['kind', 'message', 'filename', 'stack']) {
      if (typeof data.error?.[key] === 'string') error[key] = data.error[key].slice(0, 8000);
    }
    for (const key of ['line', 'column']) {
      if (Number.isSafeInteger(data.error?.[key]) && data.error[key] >= 0) error[key] = data.error[key];
    }
    // Use the reported location or first stack frame, not extension callers farther down the stack.
    const source = error.filename || (error.stack || '').split('\n')
      .find((line) => /^\s*at\s|^[^@\n]*@\S+:\/\//.test(line)) || '';
    const extensionError = /(?:^|[\s(@])(?:chrome|moz|safari-web)-extension:\/\//i.test(source);
    frame.dataset.error = JSON.stringify(error);
    frame.dataset.errorOrigin = extensionError ? 'extension' : 'page';
    console.error('[Siada interactive page]', {url: frame.getAttribute('src'), version: data.version, error});
    if (!extensionError) {
      frame.dataset.failed = 'true';
      status.hidden = false;
      status.innerHTML = reviewNotice('failed', 'info', '交互页面暂时无法完整运行', '可切换到文字视图继续查看。');
    }
  } else return false;
  return true;
}

export function attachInteractivePages(root) {
  for (const frame of root.querySelectorAll('.interactive-page-frame')) {
    setTimeout(() => {
      if (!frame.isConnected || frame.dataset.ready === 'true') return;
      frame.hidden = true;
      const status = frame.closest('.interactive-page').querySelector('.interactive-page-status');
      status.innerHTML = reviewNotice('failed', 'info', '交互页面未能打开', '可切换到文字视图继续查看。');
    }, 10000);
  }
}

export function bindInteractivePageNavigation(navigate, allowsSource) {
  window.addEventListener('message', (event) => {
    handleInteractivePageMessage(event, document, navigate, allowsSource);
  });
}