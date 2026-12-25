import { escapeText as esc } from './text.js';

export function goalCardAnchor(id) {
  return `goal-card-${encodeURIComponent(id)}`;
}

export function goalDirectoryLayout(goals, cards, total = goals.length) {
  const countLabel = total > goals.length ? `${goals.length} / ${total}` : `${total}`;
  return `<div class="goal-directory-layout">
    <nav class="goal-directory" aria-labelledby="goal-directory-title">
      <h2><span id="goal-directory-title">目标目录</span><span class="goal-directory-count" title="当前页显示 ${esc(goals.length)} 个，共 ${esc(total)} 个目标">${esc(countLabel)}</span></h2>
      <div class="goal-directory-scroll">
        <ol class="goal-directory-list">${goals.map((goal) =>
          `<li><button type="button" aria-controls="${goalCardAnchor(goal.id)}" title="${esc(goal.title)}">${esc(goal.title)}</button></li>`).join('')}</ol>
      </div>
    </nav>
    ${cards}
  </div>`;
}

let unmount = () => {};

export function mountGoalDirectory(root) {
  unmount();
  unmount = () => {};
  const directory = root.querySelector('.goal-directory');
  if (!directory) return;

  const list = directory.querySelector('.goal-directory-list');
  const scroller = list.parentElement;
  const mobileNav = document.querySelector('.workspace-mobile-nav');
  const items = Array.from(list.querySelectorAll('button'), (button) => ({
    button,
    card: document.getElementById(button.getAttribute('aria-controls')),
  }));
  const headerInset = () => parseFloat(getComputedStyle(document.documentElement).scrollPaddingBlockStart) || 0;
  let current;
  let frame = 0;

  function update() {
    frame = 0;
    const start = headerInset();
    const end = document.documentElement.clientHeight - (mobileNav?.offsetHeight ?? 0);
    const visible = items.map((item, index) => ({ ...item, index, rect: item.card.getBoundingClientRect() }))
      .filter(({ rect, button }) => {
        const isVisible = Math.min(rect.bottom, end) - Math.max(rect.top, start) > 1;
        button.toggleAttribute('data-visible', isVisible);
        return isVisible;
      });

    const first = visible[0];
    const last = visible.at(-1);
    const next = visible.find(({ card }) => card === document.activeElement)?.button ?? first?.button;
    if (next !== current) {
      current?.removeAttribute('aria-current');
      current = next;
      current?.setAttribute('aria-current', 'location');
      if (current) {
        const row = current.getBoundingClientRect();
        const viewport = scroller.getBoundingClientRect();
        if (row.top < viewport.top) scroller.scrollTop += row.top - viewport.top;
        else if (row.bottom > viewport.bottom) scroller.scrollTop += row.bottom - viewport.bottom;
      }
    }

    if (first) {
      const from = (first.index + Math.max(0, start - first.rect.top) / first.rect.height) / items.length;
      const to = (last.index + Math.min(1, (end - last.rect.top) / last.rect.height)) / items.length;
      list.style.setProperty('--goal-marker', `translateY(${from * 100}%) scaleY(${to - from})`);
    }
    list.toggleAttribute('data-visible', Boolean(first));
  }

  function scheduleUpdate() {
    if (!frame) frame = requestAnimationFrame(update);
  }

  const controller = new AbortController();
  const options = { passive: true, signal: controller.signal };
  window.addEventListener('scroll', scheduleUpdate, options);
  window.addEventListener('resize', scheduleUpdate, options);
  list.addEventListener('click', (event) => {
    const item = items.find(({ button }) => button === event.target);
    if (!item) return;
    item.card.focus({ preventScroll: true });
    item.card.scrollIntoView({
      block: 'start',
      behavior: matchMedia('(prefers-reduced-motion: reduce)').matches ? 'instant' : 'smooth',
    });
    scheduleUpdate();
  }, { signal: controller.signal });
  const observer = new ResizeObserver(scheduleUpdate);
  observer.observe(directory.parentElement);
  for (const { card } of items) observer.observe(card);
  unmount = () => {
    controller.abort();
    observer.disconnect();
    cancelAnimationFrame(frame);
  };
  scheduleUpdate();
}