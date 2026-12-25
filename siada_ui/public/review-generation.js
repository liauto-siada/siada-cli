import { escapeText as esc } from './text.js';
import { icon } from './icons.js';

const active = (run) => ['queued', 'running'].includes(run?.status);
const terminal = (run) => ['succeeded', 'failed', 'interrupted'].includes(run?.status);

export function reviewNotice(state, glyph, title, description, action = '') {
  const role = ['failed', 'expired'].includes(state) ? 'alert' : 'status';
  return `<div class="review-notice" data-state="${state}" role="${role}" aria-atomic="true">
    ${icon(glyph, 'review-notice-icon')}
    <div class="review-notice-copy"><strong>${esc(title)}</strong><p>${esc(description)}</p></div>
    ${action}</div>`;
}

export function createReviewGenerationStatus({
  request, changed, completed, automaticPage,
  setTimeoutImpl = globalThis.setTimeout, clearTimeoutImpl = globalThis.clearTimeout,
}) {
  let period;
  let snapshot;
  let unavailable = false;
  let expired = false;
  let running = false;
  let ticket = 0;
  let timer;
  let successTimer;
  let pageSuccess = false;

  function dismiss() {
    if (successTimer === undefined) return;
    clearTimeoutImpl(successTimer);
    successTimer = undefined;
    pageSuccess = false;
    changed();
  }

  function showSuccess(interactive = false) {
    pageSuccess = interactive;
    clearTimeoutImpl(successTimer);
    successTimer = setTimeoutImpl(dismiss, 3000);
  }

  const url = () => `/api/reviews/generation-runs?${new URLSearchParams({
    review_type: period.kind, date: period.date,
  })}`;

  async function poll(currentTicket) {
    try {
      const result = await request(url());
      if (!result || !Object.hasOwn(result, 'run') ||
          (result.run && (!result.run.run_id || !terminal(result.run) && !active(result.run)))) {
        throw new Error('生成状态响应格式无效。');
      }
      if (!running || currentTicket !== ticket) return;
      const previous = snapshot;
      const finished = active(previous) && (!result.run || terminal(result.run));
      if (active(previous) && !result.run) expired = true;
      if (result.run) expired = false;
      const updated = unavailable || JSON.stringify(snapshot) !== JSON.stringify(result.run);
      snapshot = result.run;
      unavailable = false;
      if (finished && snapshot?.status === 'succeeded') showSuccess();
      automaticPage?.(result.automatic_page);
      if (updated) changed();
      if (finished) completed(result.run);
    } catch {
      if (!running || currentTicket !== ticket) return;
      if (!unavailable) { unavailable = true; changed(); }
    } finally {
      if (running && currentTicket === ticket) {
        timer = setTimeoutImpl(() => { void poll(currentTicket); }, 2000);
      }
    }
  }

  function stop() {
    running = false;
    unavailable = false;
    expired = false;
    ticket += 1;
    clearTimeoutImpl(timer);
    clearTimeoutImpl(successTimer);
    successTimer = undefined;
    pageSuccess = false;
  }

  return {
    start(kind, date) {
      if (running && period?.kind === kind && period?.date === date) return;
      stop();
      if (period?.kind !== kind || period?.date !== date) {
        snapshot = undefined;
        expired = false;
      }
      period = { kind, date };
      running = true;
      unavailable = false;
      changed();
      void poll(++ticket);
    },
    stop,
    dismiss,
    pageCompleted() {
      showSuccess(true);
      changed();
    },
    accept(run) {
      const wasRunning = running;
      stop();
      period = { kind: run.review_type, date: run.start_date };
      snapshot = run;
      if (run.status === 'succeeded') showSuccess();
      unavailable = expired = false;
      changed();
      if (wasRunning) {
        running = true;
        void poll(++ticket);
      }
    },
    current: () => snapshot,
    isActive: () => active(snapshot),
    view() {
      if (unavailable) return reviewNotice('reconnecting', 'refresh', '正在重新连接', '暂时无法获取生成状态，任务可能仍在运行。');
      if (expired) return reviewNotice('expired', 'info', '生成任务状态已失效', '请核对当前内容后重新生成。');
      if (pageSuccess || snapshot?.status === 'succeeded') {
        return successTimer === undefined ? '' : reviewNotice('succeeded', 'check', '生成已完成',
          pageSuccess ? '交互页面已更新。' : '回顾内容已更新。',
          `<button type="button" class="review-notice-close" data-action="fr-generation-dismiss" aria-label="关闭生成提示">${icon('close')}</button>`);
      }
      if (!snapshot) return '';
      if (snapshot.status === 'queued') return reviewNotice('queued', 'clock', '排队中', '任务已提交，你可以继续浏览其他内容。');
      if (snapshot.status === 'running') return reviewNotice('running', 'refresh', '正在生成', '你可以继续浏览，完成后自动更新。');
      return reviewNotice('failed', 'info', snapshot.status === 'interrupted' ? '生成已中断' : '生成失败',
        snapshot.message || '请核对当前内容后重试。',
        '<button type="button" class="button button-secondary button-small" data-action="fr-generation-retry">重试生成</button>');
    },
  };
}