import { escapeText as esc } from './text.js';

export function listSearchBox(input, label, value, placeholder = `${label}…`) {
  return `<div class="journal-toolbar"><label class="journal-search-box">
    <svg class="icon" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.65" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><circle cx="10.5" cy="10.5" r="6.5"/><path d="m16 16 5 5"/></svg>
    <input type="search" aria-label="${esc(label)}" placeholder="${esc(placeholder)}" data-input="${esc(input)}" value="${esc(value)}"/>
  </label></div>`;
}

export const controlLabel = (name, label) => {
  const paths = {
    supplement: '<path d="m12 3 2.5 6.5L21 12l-6.5 2.5L12 21l-2.5-6.5L3 12l6.5-2.5Z"/><path d="M20 2v4m-2-2h4"/>',
    edit: '<path d="m16 3 5 5-12 12-6 1 1-6Z"/><path d="m14 5 5 5"/>',
    text: '<path d="M8 3h8l4 4v14H4V3Z"/><path d="M14 3v6h6M8 13h8M8 17h6"/>',
    interactive: '<rect x="3" y="4" width="18" height="16" rx="2"/><path d="M3 9h18M8 4v5m3 4 4 2-4 2Z"/>',
    export: '<path d="M12 3v11m-4-7 4-4 4 4"/><path d="M4 14v5a2 2 0 0 0 2 2h12a2 2 0 0 0 2-2v-5"/>',
    calendar: '<rect x="3" y="5" width="18" height="16" rx="2"/><path d="M7 3v4m10-4v4M3 11h18m-13 4h2m4 0h2"/>',
  };
  return `<svg class="review-control-icon" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.6" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">${paths[name]}</svg><span>${esc(label)}</span>`;
};