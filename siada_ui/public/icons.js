import { dshIcon } from './assets/dsh-icons.js';

const sidebarFrame = '<rect x="3" y="4" width="18" height="16" rx="2"/><path d="M9 4v16"/>';
const paths = {
  tag: '<path d="M3 3h9l9 9-9 9-9-9Z"/><circle cx="8" cy="8" r="1.5"/>',
  target: '<circle cx="12" cy="12" r="9"/><circle cx="12" cy="12" r="5"/><circle cx="12" cy="12" r="1"/>',
  journal: '<path d="M5 3h13a1 1 0 0 1 1 1v17H5a2 2 0 0 1-2-2V5a2 2 0 0 1 2-2Z"/><path d="M7 3v18m3-13h5m-5 4h5"/>',
  reviews: '<path d="M4 20V10m6 10V4m6 16v-8m5 8H2"/><path d="m15 5 2 2 4-4"/>',
  chat: '<path d="M21 11.5a8.5 8.5 0 0 1-8.5 8.5H4l-2 2v-9.5A8.5 8.5 0 0 1 10.5 4h2A8.5 8.5 0 0 1 21 11.5Z"/><path d="M7 10h9m-9 4h6"/>',
  plus: '<path d="M12 5v14M5 12h14"/>',
  arrow: '<path d="M4 12h16m-6-6 6 6-6 6"/>',
  upRight: '<path d="M6 18 18 6M6 6h12v12"/>',
  chevron: '<path d="m9 5 7 7-7 7"/>',
  left: '<path d="m15 5-7 7 7 7"/>',
  down: '<path d="m6 9 6 6 6-6"/>',
  up: '<path d="m6 15 6-6 6 6"/>',
  check: '<path d="m5 12 4 4L19 6"/>',
  checks: '<path d="m2 12 4 4L16 6m-5 9 2 2L23 7"/>',
  filter: '<path d="M4 7h16M4 17h16M10 4v6m4 4v6"/>',
  close: '<path d="m6 6 12 12M6 18 18 6"/>',
  copy: '<rect x="8" y="8" width="12" height="12" rx="3"/><path d="M5 15h-.5A2.5 2.5 0 0 1 2 12.5v-8A2.5 2.5 0 0 1 4.5 2h8A2.5 2.5 0 0 1 15 4.5V5"/>',
  arrowDown: '<path d="M12 5v14m-6-6 6 6 6-6"/>',
  clock: '<circle cx="12" cy="12" r="9"/><path d="M12 7v5l3 2"/>',
  sparkles: '<path d="m12 3 2.5 6.5L21 12l-6.5 2.5L12 21l-2.5-6.5L3 12l6.5-2.5Z"/><path d="m20 2 .6 1.4L22 4l-1.4.6L20 6l-.6-1.4L18 4l1.4-.6Z"/>',
  pencil: '<path d="m15 4 5 5M4 20l4-1 12-12a2.8 2.8 0 0 0-4-4L4 15Z"/>',
  leaf: '<path d="M20 3C8 2 2 8 5 15s15 6 15-12Z"/><path d="M4 21 16 9"/>',
  book: '<path d="M12 5C8 2 4 3 2 4v15c3-1.5 6-1.5 10 1 4-2.5 7-2.5 10-1V4c-2-1-6-2-10 1Zm0 0v15"/>',
  layout: '<rect x="3" y="3" width="18" height="18" rx="3"/><path d="M3 9h18M9 9v12"/>',
  list: '<path d="M9 5h12M9 12h12M9 19h12"/><circle cx="4" cy="5" r="1"/><circle cx="4" cy="12" r="1"/><circle cx="4" cy="19" r="1"/>',
  mic: '<rect x="9" y="2" width="6" height="13" rx="3"/><path d="M5 10v2a7 7 0 0 0 14 0v-2M12 19v3m-4 0h8"/>',
  presentation: '<path d="M3 3h18M4 3v13h16V3M12 16v5m-4 0 4-5 4 5"/><path d="m8 11 3-3 2 2 3-4"/>',
  file: '<path d="M13 3H5v18h14V9Zm0 0v6h6M8 13h8m-8 4h5"/>',
  filePlus: '<path d="M13 3H5v18h14V9Zm0 0v6h6m-7 3v6m-3-3h6"/>',
  link: '<path d="m10 14 4-4m-6 7-2 2a4.2 4.2 0 0 1-6-6l5-5a4.2 4.2 0 0 1 6 0m2-1 2-2a4.2 4.2 0 0 1 6 6l-5 5a4.2 4.2 0 0 1-6 0" transform="translate(1 0)"/>',
  sun: '<circle cx="12" cy="12" r="4"/><path d="M12 2v2m0 16v2M2 12h2m16 0h2M5 5l1.5 1.5m11 11L19 19M5 19l1.5-1.5m11-11L19 5"/>',
  moon: '<path d="M20.5 14A9 9 0 0 1 10 3a9 9 0 1 0 10.5 11Z"/>',
  info: '<circle cx="12" cy="12" r="9"/><path d="M12 11v6m0-10v.1"/>',
  download: '<path d="M12 3v12m-5-5 5 5 5-5M4 16v5h16v-5"/>',
  pause: '<path d="M8 5v14m8-14v14"/>',
  play: '<path d="m8 4 12 8-12 8Z"/>',
  calendar: '<rect x="3" y="5" width="18" height="16" rx="3"/><path d="M7 3v4m10-4v4M3 11h18m-11 5h4"/>',
  image: '<rect x="3" y="3" width="18" height="18" rx="3"/><circle cx="8.5" cy="8.5" r="1.5"/><path d="m3 17 5-5 4 4 4-5 5 5"/>',
  inbox: '<path d="m5 4-3 9v7h20v-7l-3-9ZM2 13h6l2 3h4l2-3h6"/>',
  quote: '<path d="M9 6H3v7h6V6Zm0 7c0 4-2 5-4 5M21 6h-6v7h6V6Zm0 7c0 4-2 5-4 5"/>',
  reset: '<path d="M3 10a9 9 0 1 1 2 8M3 4v6h6"/>',
  refresh: `<circle cx="12" cy="12" r="8" stroke-opacity=".2"/>
    <g class="conversation-refresh-arrow">
      <path d="M5.072 8A8 8 0 0 1 8 5.072" stroke-opacity=".35"/>
      <path d="M8 5.072A8 8 0 0 1 12 4" stroke-opacity=".65"/>
      <path d="M12 4a8 8 0 0 1 8 8m-3-2.5 3 2.5 2-3.5"/>
    </g>`,
  search: '<circle cx="10.5" cy="10.5" r="6.5"/><path d="m16 16 5 5"/>',
  bookmark: '<path d="M6 3h12v18l-6-4-6 4Z"/>',
  sidebar: sidebarFrame,
  sidebarOpen: '<path d="M9 4H5a2 2 0 0 0-2 2v12a2 2 0 0 0 2 2h4Z" fill="currentColor" fill-opacity=".24" stroke="none"/>' + sidebarFrame,
  send: '<path d="M12 19V5m-6 6 6-6 6 6"/>',
  stop: '<rect x="6" y="6" width="12" height="12" rx="2"/>',
  stopSolid: '<rect x="4.5" y="4.5" width="15" height="15" rx="4.5" fill="currentColor" stroke="none"/>',
  folder: '<path d="M3 7a2 2 0 0 1 2-2h5l2 2h7a2 2 0 0 1 2 2v8a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2Z"/>',
  fullscreen: '<path d="M8 3H3v5m13-5h5v5M3 16v5h5m13-5v5h-5"/>',
};

export function icon(name, className = '') {
  if (!name) return '';
  if (!Object.hasOwn(paths, name)) {
    const artwork = dshIcon(name, `icon ${className}`);
    if (artwork) return artwork;
  }
  return `<svg class="icon ${className}" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.65" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">${paths[name] ?? paths.sparkles}</svg>`;
}