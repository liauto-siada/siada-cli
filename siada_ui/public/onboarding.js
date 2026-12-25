import { icon } from './icons.js';

const steps = [
  {
    label: '随手记', title: '先记下来，不必急着整理',
    text: '灵感、问题、待办，想到哪儿就写到哪儿。不用先选笔记本、目标或任务类型。',
    sample: `大家常找上周的记录，翻起来太慢。<br>给搜索加个日期筛选吧。<i class="tour-caret"></i>
      <div class="tour-tools">${icon('image')}${icon('mic')}<span>${icon('send')}</span></div>`,
  },
  {
    label: 'Siada 整理', title: '这一条，接下来能做什么？',
    text: 'Siada 会结合已有知识理解你的意思，按需生成待办或整理成主题。有些内容，保留原记录就够了。',
    sample: `<strong>一条随手记里的两条线索</strong>
      <div class="tour-row">给搜索加日期筛选<span class="tour-link">目标待办</span></div>
      <div class="tour-row">大家常找上周的记录<span class="tour-link">笔记本主题</span></div>`,
  },
  {
    label: '目标', title: '把待办交给 Siada 推进',
    text: '在「目标」查看自动生成的待办，可先点「编辑」补充详情。点「实现」就会新建对话，把待办发给 Siada。',
    sample: `<div class="tour-task"><span class="tour-box"></span><strong>添加日期筛选</strong><span>${icon('sparkle')} 实现</span></div>
      <div class="tour-row"><small>编辑详情</small>支持一键选择「上周」</div>
      <div class="tour-row"><small>对话</small>请添加「上周」快捷筛选。</div>`,
  },
  {
    label: '笔记本', title: '把新发现连到已有知识上',
    text: '这条记录还透露了用户的查找习惯。Siada 可以补充已有主题或新建主题，让你在笔记本里看清知识之间的联系。',
    sample: `<strong>用户如何查找记录</strong>
      <div class="tour-branch"><div>按关键词查找<span>已有笔记</span></div>
      <div>按时间查找<span>常找上周的记录</span></div></div>`,
  },
  {
    label: '回顾', title: '回头看，想法走到了哪一步',
    text: '选一天，用随手记和可用的 Siada CLI 工作摘要生成日报。再选几份日报生成周报，看看哪些想法有了进展。',
    sample: `<strong>日报 · 搜索体验优化</strong>
      <div class="tour-row"><small>随手记</small>查找上周的记录太慢</div>
      <div class="tour-row"><small>Siada CLI</small>已添加「上周」快捷筛选</div>`,
  },
];

export function createTour(store, navigate, focus, report) {
  const modal = document.createElement('dialog');
  modal.className = 'siada-tour';
  modal.setAttribute('aria-labelledby', 'tour-title');
  modal.setAttribute('aria-describedby', 'tour-text');
  document.body.append(modal);
  let generation = 0;
  let key;
  let index;
  const safe = () => !document.querySelector('dialog[open]:not(.siada-tour)')
    && ['', '#journal', '#goals', '#reviews', '#topics/tags', '#talk'].includes(location.hash);

  function save(status) {
    if (key) void store({ key, status, lastStep: index + 1 }).catch(() =>
      report('引导进度未保存，可在「更多」中重新查看。'));
  }

  function show(position) {
    index = position;
    const { label, title, text, sample } = steps[index];
    modal.innerHTML = `
      <div class="tour-top">Siada<span class="tour-progress" aria-label="第 ${index + 1} 步，共 ${steps.length} 步">
        ${steps.map((_, i) => `<i ${i === index ? 'aria-current="step"' : ''}></i>`).join('')}
      </span><button data-step="skip">跳过</button></div>
      <div aria-live="polite">
        <div class="tour-stage"><div class="tour-paper">
          <div class="tour-caption">${label}<span>示例</span></div>${sample}
        </div></div>
        <div class="tour-copy"><h2 id="tour-title">${title}</h2><p id="tour-text">${text}</p></div>
      </div>
      <div class="tour-actions">
        ${index ? '<button data-step="back">上一步</button>' : ''}
        <button autofocus data-step="next">${index === steps.length - 1 ? '开始记录' : '下一步'}</button>
      </div>`;
    if (!modal.open) modal.showModal();
    modal.querySelector('[autofocus]').focus({ preventScroll: true });
    modal.scrollTop = 0;
    save('in_progress');
  }

  function finish(completed) {
    save(completed ? 'completed' : 'skipped');
    modal.close();
    if (completed) {
      navigate('#journal', { replace: true });
      const token = generation;
      requestAnimationFrame(() => { if (token === generation) focus(); });
    }
  }

  modal.oncancel = event => { event.preventDefault(); finish(false); };
  modal.onkeydown = event => event.stopPropagation();
  modal.onclick = event => {
    const action = event.target.closest('[data-step]')?.dataset.step;
    if (action === 'skip') finish(false);
    if (action === 'back') show(index - 1);
    if (action === 'next') {
      if (index === steps.length - 1) finish(true);
      else show(index + 1);
    }
  };
  document.addEventListener('click', event => {
    if (!event.target.closest('[data-tour-start]') || modal.open) return;
    if (!safe()) return report('请先返回工作区首页，再打开新手引导。');
    generation++;
    key = null;
    show(0);
  });

  return {
    reset() {
      generation++;
      key = null;
      modal.close();
    },
    async start(ready) {
      const token = ++generation;
      try {
        await ready;
        if (token !== generation) return;
        const state = await store();
        if (token !== generation || !['new', 'in_progress'].includes(state?.status)) return;
        key = state.key;
        // Older tours used a welcome screen and five numbered pages.
        const step = Number.isInteger(state.lastStep) ? state.lastStep : 0;
        function offer() {
          if (token !== generation) return;
          if (safe()) show(Math.max(0, Math.min(step, steps.length) - 1));
          else window.addEventListener('siada-workspace-ready', offer, { once: true });
        }
        offer();
      } catch (error) {
        console.warn('Unable to initialize onboarding', error);
      }
    },
  };
}