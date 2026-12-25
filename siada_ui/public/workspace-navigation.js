import { escapeText as esc } from './text.js';
import { icon } from './icons.js';

const links = [
  ['对话', 'talk', ['talk'], '<path d="M21 12a8 8 0 0 1-11.6 7.1L4 20l1.1-4.8A8 8 0 1 1 21 12Z"/>'],
  ['随手记', 'journal', ['journal'], '<rect x="5" y="3" width="14" height="18" rx="2"/><path d="M9 8h6m-6 4h6m-6 4h4"/>'],
  ['目标', 'goals', ['goals', 'actions', 'progress'], '<circle cx="12" cy="12" r="8"/><circle cx="12" cy="12" r="4"/><circle cx="12" cy="12" r="1"/>'],
  ['回顾', 'reviews', ['reviews', 'daily-plan'], '<path d="M4 20h16M6 15l4-4 4 3 5-6"/>'],
];

const notebook = ['笔记本', 'topics/tags', ['topics'],
  '<path d="M12 6v14m0-14C9 4 5 4 2 5v14c3-1 7-1 10 1 3-2 7-2 10-1V5c-3-1-7-1-10 1Z"/>'];

function glyph(paths, size = 18) {
  return `<svg aria-hidden="true" width="${size}" height="${size}" viewBox="0 0 24 24" fill="none"
    stroke="currentColor" stroke-width="1.75" stroke-linecap="round" stroke-linejoin="round">${paths}</svg>`;
}

const chevron = `<span class="siada-journal-nav-chevron">${glyph('<path d="m9 6 6 6-6 6"/>', 14)}</span>`;

export const messageLinkLabel = (count) => count > 0 ? `消息，${count} 条未读` : '消息';

function messageBell(page, unreadCount) {
  if (unreadCount === undefined) return '';
  return `<a class="siada-journal-nav-row workspace-message-bell" href="#messages" data-message-link
    title="消息" aria-label="${messageLinkLabel(unreadCount)}"${page === 'messages' ? ' aria-current="page"' : ''}>
    ${glyph('<path d="M18 8a6 6 0 0 0-12 0c0 7-3 7-3 9h18c0-2-3-2-3-9m-8 12a2 2 0 0 0 4 0"/>')}
    <span class="journal-message-count" data-message-count aria-hidden="true"${unreadCount ? '' : ' hidden'}>${esc(unreadCount || '')}</span>
  </a>`;
}

function row({ label, href, current, expanded, controls, action, icon = '', level = '', tagId }) {
  const name = href ? 'a' : 'button';
  return `<${name} ${href ? `href="${esc(href)}"` : 'type="button"'}
    class="siada-journal-nav-row siada-journal-nav-${level || 'primary'}"
    ${level ? `title="${esc(label)}"` : ''} ${current ? 'aria-current="page"' : ''}
    ${expanded === undefined ? '' : `aria-expanded="${expanded}" aria-controls="${esc(controls)}"`}
    ${action ? `data-action="${action}"` : ''} ${tagId === undefined ? '' : `data-tag-id="${esc(tagId)}"`}>
    ${icon}<span class="siada-journal-nav-label">${esc(label)}</span>${expanded === undefined ? '' : chevron}
  </${name}>`;
}

export function renderNotebookNavigation({ page, hash, expanded, tags, openTags, loaded, error }) {
  const [label, route, pages, paths] = notebook;
  const parts = hash.replace(/^#/, '').split('/');
  const activeTopicId = parts[0] === 'topics' && /^\d+$/.test(parts[1] || '') ? parts[1] : '';
  const activeTagContext = activeTopicId && ['read', 'text'].includes(parts[2]) ? parts[3] || '' : '';
  return `<div class="topic-navigation">
    <div class="siada-journal-nav-heading">
      ${row({ label, href: `#${route}`, current: pages.includes(page), icon: glyph(paths), level: 'secondary' })}
      <button type="button" class="siada-journal-nav-toggle" data-action="fp-toggle-navigation"
        aria-label="${expanded ? '收起' : '展开'}笔记本导航"
        aria-expanded="${expanded}" aria-controls="notebook-tree">${chevron}</button>
    </div>
    <div id="notebook-tree" class="topic-nav-tree" aria-label="标签与主题" ${expanded ? '' : 'hidden'}>
    ${!expanded ? '' : error ? row({ label: '重试读取标签', level: 'tag', action: 'fp-reload-navigation' })
      : !loaded ? '<p role="status">正在读取标签…</p>'
      : tags.slice(0, 10).map((tag) => {
        const tagHash = `#topics/tag/${tag.id}`;
        const tagExpanded = openTags.has(tag.id);
        const controls = `notebook-tag-${tag.id}`;
        return `<div><div class="siada-journal-nav-heading">
          ${row({ label: tag.name, href: tagHash, level: 'tag', current: hash === tagHash })}
          <button type="button" class="siada-journal-nav-toggle" data-action="fp-toggle-tag" data-tag-id="${esc(tag.id)}"
            aria-label="${tagExpanded ? '收起' : '展开'}标签 ${esc(tag.name)}"
            aria-expanded="${tagExpanded}" aria-controls="${esc(controls)}">${chevron}</button>
        </div>
          <div id="${esc(controls)}" ${tagExpanded ? '' : 'hidden'}>${tagExpanded ? tag.topics.slice(0, 10).map((topic) => {
            const href = `#topics/${topic.id}/read/${tag.id}`;
            const isCurrent = activeTopicId === String(topic.id)
              && (!activeTagContext || activeTagContext === String(tag.id));
            return row({ label: topic.name, href, current: isCurrent, level: 'topic' });
          }).join('') + (tag.topics.length > 10 ? row({ label: '查看所有主题', href: tagHash, level: 'topic' }) : '') : ''}</div></div>`;
      }).join('') || '<p role="status">还没有标签</p>'}
    ${expanded && tags.length > 10 && !error ? row({ label: '查看所有标签', href: `#${route}`, level: 'tag' }) : ''}
    </div></div>`;
}

function renderWorkspaceMenu() {
  const more = glyph('<circle cx="5" cy="12" r="1" fill="currentColor"/><circle cx="12" cy="12" r="1" fill="currentColor"/><circle cx="19" cy="12" r="1" fill="currentColor"/>');
  return `<div class="workspace-account">
    <button type="button" class="siada-journal-nav-row workspace-account-trigger"
      aria-expanded="false" aria-controls="workspace-account-actions">
      <span data-account-icon="more">${more}</span>
      <span class="siada-journal-nav-label">更多</span>
    </button>
    <div id="workspace-account-actions" class="workspace-account-actions" hidden>
      <button type="button" class="siada-journal-nav-row" data-open-settings>${icon('settings-outline')}设置</button>
      <button type="button" class="siada-journal-nav-row" data-tour-start>${icon('sparkles')}新手引导</button>
    </div>
  </div>`;
}

export function bindWorkspaceMenu(root, openSettings, notify) {
  const trigger = root.querySelector('.workspace-account-trigger');
  const actions = root.querySelector('.workspace-account-actions');
  let pending;

  function setOpen(open) {
    actions.hidden = !open;
    trigger.setAttribute('aria-expanded', String(open));
  }

  trigger.addEventListener('click', () => setOpen(actions.hidden));
  actions.addEventListener('click', async (event) => {
    if (!event.target.closest('button')) return;
    setOpen(false);
    trigger.focus();
    if (!event.target.closest('[data-open-settings]')) return;
    if (pending) return;
    pending = true;
    try {
      await openSettings();
    } catch {
      notify('无法打开 Siada 设置。', { error: true });
    } finally {
      pending = false;
    }
  });
  document.addEventListener('pointerdown', (event) => {
    if (!root.contains(event.target)) setOpen(false);
  });
  root.addEventListener('focusout', (event) => {
    if (event.relatedTarget && !root.contains(event.relatedTarget)) setOpen(false);
  });
  root.addEventListener('keydown', (event) => {
    if (event.key !== 'Escape' || actions.hidden) return;
    event.stopPropagation();
    setOpen(false);
    trigger.focus();
  });
}

export function renderWorkspaceHistory({ canBack, canForward }) {
  const button = (direction, label, glyph, enabled) =>
    `<button type="button" data-action="workspace-${direction}" aria-label="${label}" title="${label}" ${enabled ? '' : 'disabled'}>${icon(glyph)}</button>`;
  return `<div class="workspace-history" role="group" aria-label="浏览历史">
    ${button('back', '返回上一处', 'left', canBack)}
    ${button('forward', '前往下一处', 'chevron', canForward)}
  </div>`;
}

export function renderWorkspaceNavigation({
  page, showNotebook, notebookTree, guide, journalExpanded, desktopMenu, historyControls = '', messageUnreadCount,
}) {
  const [conversation, journal, ...journalPages] = links;
  const tab = ([label, route, pages, paths], level) =>
    row({ label, href: `#${route}`, current: pages.includes(page), icon: glyph(paths), level });
  const tabs = [conversation, journal, ...journalPages, ...(showNotebook ? [notebook] : [])];
  const bell = messageBell(page, messageUnreadCount);
  return `<aside class="workspace-rail">
    ${historyControls}
    <div class="workspace-wordmark">Siada</div>
    <nav class="main-nav siada-journal-nav" aria-label="主导航">
      ${tab(conversation)}
      <div class="siada-journal-nav-heading" ${page === 'talk' ? '' : 'data-journal-section-current'}>
        ${tab(journal)}
        <button type="button" class="siada-journal-nav-toggle" data-action="toggle-journal-nav"
          aria-label="${journalExpanded ? '收起' : '展开'}随手记导航"
          aria-expanded="${journalExpanded}" aria-controls="journal-nav-children">${chevron}</button>
      </div>
      <div id="journal-nav-children" class="siada-journal-nav-children" ${journalExpanded ? '' : 'hidden'}>
        ${journalPages.map((item) => tab(item, 'secondary')).join('')}${notebookTree || (showNotebook ? tab(notebook, 'secondary') : '')}
      </div>
    </nav>
    ${guide}
    ${desktopMenu || bell ? `<div class="workspace-rail-bottom">${desktopMenu ? renderWorkspaceMenu() : ''}${bell}</div>` : ''}
    <button type="button" class="workspace-resize" data-resize-column="navigation"
      aria-label="调整主导航宽度"></button>
  </aside><nav class="workspace-mobile-nav" aria-label="移动端主导航">${historyControls}${tabs.map((item) => tab(item)).join('')}${bell}</nav>`;
}