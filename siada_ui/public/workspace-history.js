const stateKey = 'siadaWorkspaceVisit';
const pages = /^(?:talk|journal|goals|progress|actions|reviews|daily-plan|topics|messages|home)(?:\/|$)/;
const scrollSurfaces = [
  '.workspace', '#main-content', '.main-nav', '.notebook-index', '.journal-entry-panel',
  '.journal-sidebar', '.notebook-directory', '.notebook-layout', '.review-sidebar-body',
  '.goal-directory-scroll', '.conversation-history-content', '#conversation-history-list', '#conversation-feed',
];

export function workspaceHash(value) {
  const hash = value?.replace(/^#/, '') || '';
  if (hash === 'topics') return '#topics/tags';
  return !hash || /^home(?:\/|$)/.test(hash) ? '#journal' : `#${hash}`;
}

function contentKey(hash) {
  const [page, id, mode, tag] = hash.slice(1).split('/');
  if (page === 'talk' && id) return `${page}/${id}`;
  if (page === 'goals' && id && !['link', 'new'].includes(id) && mode !== 'edit') return `${page}/${id}`;
  if (page === 'topics' && /^\d+$/.test(id) && ['', 'read', 'text'].includes(mode || '')) {
    return `${page}/${id}/${tag || ''}`;
  }
  if (page === 'reviews' && /^(daily|weekly|monthly)$/.test(id) && mode && tag !== 'edit') {
    return `${page}/${id}/${mode}`;
  }
  return hash;
}

export function workspaceLink(event) {
  if (event.defaultPrevented || event.button !== 0 || event.metaKey || event.ctrlKey || event.shiftKey || event.altKey) return null;
  const link = event.target.closest('a[href^="#"]');
  if (!link || (link.target && link.target !== '_self') || link.hasAttribute('download')) return null;
  return pages.test(link.hash.slice(1)) ? link : null;
}

export function createWorkspaceHistory({ remember, changed }) {
  const documentId = `${Date.now()}-${Math.random()}`;
  let nextId = 0;
  let visits = [];
  let index = 0;
  let traversing = false;
  const current = () => visits[index];
  const newVisit = (hash, source) => ({ key: `${documentId}/${nextId++}`, hash, source });

  function write(visit, method) {
    history[method]({ [stateKey]: visit.key }, '', visit.hash);
  }

  function start() {
    history.scrollRestoration = 'manual';
    visits = [newVisit(workspaceHash(location.hash), null)];
    write(current(), 'replaceState');
  }

  function push(hash, trigger, native = false) {
    const previous = current();
    remember(previous, trigger);
    // A presentation switch within the same content retains its original entry point.
    const source = contentKey(hash) === contentKey(previous.hash) ? previous.source : previous;
    visits.splice(++index, visits.length, newVisit(hash, source));
    write(current(), native ? 'replaceState' : 'pushState');
    changed(current(), previous.hash, false);
  }

  function replace(hash) {
    const visit = current();
    const previousHash = visit.hash;
    visit.hash = hash;
    visit.position = null;
    write(visit, 'replaceState');
    changed(visit, previousHash, false);
  }

  function navigate(value, { replace: replaceCurrent = false, trigger, expectedVisit } = {}) {
    const hash = workspaceHash(value);
    if (traversing || (expectedVisit && expectedVisit !== current()) || hash === current().hash) return current();
    if (replaceCurrent) replace(hash);
    else push(hash, trigger);
    return current();
  }

  function sync() {
    traversing = false;
    const hash = workspaceHash(location.hash);
    const key = history.state?.[stateKey];
    const previous = current();
    const destination = visits.findIndex((visit) => visit.key === key);
    if (destination === index) {
      if (hash !== previous.hash) replace(hash);
      if (location.hash !== hash) write(current(), 'replaceState');
    } else if (destination >= 0) {
      remember(previous);
      index = destination;
      changed(current(), previous.hash, true);
    } else if (key) {
      // The browser can reach entries created before this document was reloaded.
      // Start tracking its current segment from here.
      index = 0;
      visits = [newVisit(hash, null)];
      write(current(), 'replaceState');
      changed(current(), previous.hash, false);
    } else if (hash !== previous.hash) {
      push(hash, undefined, true);
    } else {
      write(current(), 'replaceState');
    }
  }

  function go(delta) {
    if (!delta || traversing || !visits[index + delta]) return;
    traversing = true;
    history.go(delta);
  }

  function returnToSource(fallback, trigger) {
    const source = current().source;
    const sourceIndex = visits.indexOf(source);
    if (sourceIndex >= 0 && source.hash === fallback) go(sourceIndex - index);
    else navigate(fallback, { trigger });
  }

  return {
    start, current, navigate, sync, go, returnToSource,
    source: () => current()?.source,
    canBack: () => index > 0,
    canForward: () => index + 1 < visits.length,
  };
}

function attributeSelector(element, attribute) {
  return `[${attribute}="${CSS.escape(element.getAttribute(attribute))}"]`;
}

function selectorFor(element, attributes) {
  const attribute = attributes.find((name) => element.hasAttribute(name));
  return attribute && attributeSelector(element, attribute);
}

function captureAnchor(root, trigger, elements) {
  if (!trigger || !root.contains(trigger) || trigger.closest('.workspace-history')) return null;
  const stableAttributes = ['data-navigation-anchor', 'id', 'data-message-id', 'data-entry-id'];
  const scope = trigger.parentElement?.closest(stableAttributes.map((name) => `[${name}]`).join(','));
  const scopeSelector = scope && selectorFor(scope, stableAttributes);
  const scopeIndex = scopeSelector ? [...root.querySelectorAll(scopeSelector)].indexOf(scope) : -1;
  let selector = selectorFor(trigger, [...stableAttributes, 'href']);
  if (!selector && trigger.hasAttribute('data-action')) {
    selector = [...trigger.attributes].filter(({ name }) => name.startsWith('data-'))
      .map(({ name }) => attributeSelector(trigger, name)).join('');
  }
  if (!selector && trigger.matches('iframe[data-version]')) selector = attributeSelector(trigger, 'data-version');
  if (!selector) return null;
  const matchIndex = [...(scopeIndex >= 0 ? scope : root).querySelectorAll(selector)].indexOf(trigger);
  if (matchIndex < 0) return null;
  const scroller = elements.findLast(([, element]) => element?.contains(trigger)
    && element.scrollHeight > element.clientHeight + 1
    && /^(auto|scroll|overlay)$/.test(getComputedStyle(element).overflowY));
  const offset = trigger.getBoundingClientRect().top - (scroller?.[1].getBoundingClientRect().top || 0);
  return { selector, matchIndex, scopeSelector, scopeIndex, offset, scroller: scroller?.[0] };
}

function locateAnchor(root, anchor) {
  if (!anchor) return null;
  const scope = anchor.scopeIndex >= 0 ? root.querySelectorAll(anchor.scopeSelector)[anchor.scopeIndex] : root;
  const target = scope?.querySelectorAll(anchor.selector)[anchor.matchIndex];
  return target?.getClientRects().length && !target.closest('[hidden], [inert]') ? target : null;
}

export function captureWorkspacePosition(root, trigger, previousAnchor) {
  const elements = scrollSurfaces.map((selector) => [selector, root.querySelector(selector)]);
  const frame = root.querySelector('.interactive-page-frame');
  // Traversing with the title bar leaves the source link as the return target.
  const anchor = captureAnchor(root, trigger, elements)
    || (previousAnchor && captureAnchor(root, locateAnchor(root, previousAnchor), elements));
  return {
    windowTop: window.scrollY,
    scroll: elements.filter(([, element]) => element).map(([selector, element]) => [selector, element.scrollTop]),
    anchor,
    frame: frame?.style.height ? { version: frame.dataset.version, height: frame.style.height } : null,
  };
}

export function restoreWorkspacePosition(root, position, { focus = false } = {}) {
  if (position.frame) {
    const frame = root.querySelector(`.interactive-page-frame[data-version="${CSS.escape(position.frame.version)}"]`);
    if (frame && !frame.style.height) frame.style.height = position.frame.height;
  }
  if (window.scrollY !== position.windowTop) window.scrollTo({ top: position.windowTop, behavior: 'instant' });
  for (const [selector, top] of position.scroll) {
    const element = root.querySelector(selector);
    if (element && element.scrollTop !== top) element.scrollTop = top;
  }
  const { anchor } = position;
  const target = locateAnchor(root, anchor);
  if (!target) return false;
  const scroller = anchor.scroller && root.querySelector(anchor.scroller);
  const offset = target.getBoundingClientRect().top - (scroller?.getBoundingClientRect().top || 0);
  const delta = offset - anchor.offset;
  if (Math.abs(delta) > 1) {
    if (scroller) scroller.scrollTop += delta;
    else window.scrollBy({ top: delta, behavior: 'instant' });
  }
  if (focus) target.focus({ preventScroll: true });
  return true;
}