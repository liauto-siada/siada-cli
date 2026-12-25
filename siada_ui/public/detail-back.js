import { escapeText as esc } from './text.js';

export function detailBackLink(href, label, leading = '← ', className = 'back-link') {
  return `<a class="${esc(className)}" href="${esc(href)}" data-detail-back>${leading}<span data-detail-back-label>${esc(label)}</span></a>`;
}

const openDisclosures = new Set();
// The workspace rebuilds detail views during reads and route changes.
globalThis.document?.addEventListener('toggle', ({ target }) => {
  const key = target.dataset?.detailDisclosure;
  if (!key || !target.isConnected) return;
  if (target.open) openDisclosures.add(key);
  else openDisclosures.delete(key);
}, true);

export function detailDisclosure(key) {
  return `data-detail-disclosure="${esc(key)}"${openDisclosures.has(key) ? ' open' : ''}`;
}