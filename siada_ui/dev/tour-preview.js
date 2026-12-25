import { createTour } from './onboarding.js';
import { renderWorkspaceNavigation, bindWorkspaceMenu } from './workspace-navigation.js';

const preview = {
  journal: ['随手记', '写下第一条记录'],
  'topics/tags': ['笔记本', '还没有主题'],
  goals: ['目标', '从一件在意的事开始'],
  reviews: ['回顾', '本期还没有回顾'],
  talk: ['对话', '有什么想聊的？'],
};
let state = { status: 'new', key: 'preview' };
window.siadaDesktop = { onboarding: async change => change ? state = change : state };
const tour = createTour(window.siadaDesktop.onboarding, hash => {
  history.replaceState(null, '', hash);
  render();
},
  () => document.querySelector('textarea')?.focus(), console.warn);
let first = true;
function render() {
  const page = location.hash.slice(1) || 'journal';
  const [title, hint] = preview[page] || preview.journal;
  const root = document.querySelector('#app');
  root.className = 'workspace-shell';
  if (first) root.innerHTML = `
    ${renderWorkspaceNavigation({ page, showNotebook: true, journalExpanded: true, desktopMenu: true, guide: '' })}
    <div class="workspace"><main class="main-content"></main></div>`;
  root.querySelector('main').innerHTML = `<h1>${title}</h1><p>空数据预览 · 仅供演示</p>
    ${page === 'journal' ? `<textarea class="journal-composer" rows="6" cols="48" placeholder="${hint}"></textarea>` : `<p>${hint}</p>`}`;
  if (!first) return;
  first = false;
  bindWorkspaceMenu(document.querySelector('.workspace-account'), () => {}, console.warn);
}
window.onhashchange = render;
render();
void tour.start();