import { icon } from './icons.js';
import { escapeText as esc } from './text.js';

export function confirmAction(title, description, label = '确认删除') {
  const dialog = document.createElement('dialog');
  dialog.className = 'paper-dialog compact-dialog';
  dialog.setAttribute('aria-labelledby', 'action-title');
  dialog.setAttribute('aria-describedby', 'action-description');
  dialog.innerHTML = `<form method="dialog">
    <div class="dialog-header"><h2 id="action-title">${esc(title)}</h2>
      <button class="icon-button" title="关闭" aria-label="关闭" value="cancel">${icon('close')}</button></div>
    <div class="dialog-body"><p id="action-description">${esc(description)}</p>
      <div class="dialog-actions">
        <button class="button button-secondary" value="cancel" autofocus>取消</button>
        <button class="button button-primary" value="accept">${esc(label)}</button>
      </div>
    </div></form>`;
  document.body.append(dialog);
  const dismiss = () => dialog.close('cancel');
  window.addEventListener('hashchange', dismiss);
  return new Promise(resolve => {
    dialog.addEventListener('close', () => {
      window.removeEventListener('hashchange', dismiss);
      dialog.remove();
      resolve(dialog.returnValue === 'accept');
    }, { once: true });
    dialog.showModal();
  });
}

// Ignore late results after the user leaves the initiating control or page.
export async function prepareDialog(trigger, load, show, fail) {
  if (trigger.hasAttribute('aria-busy')) return;
  const pending = new AbortController();
  const cancel = () => pending.abort();
  const options = { capture: true, signal: pending.signal };
  window.addEventListener('click', event => {
    if (!trigger.contains(event.target)) cancel();
  }, options);
  window.addEventListener('hashchange', cancel, options);
  window.addEventListener('keydown', event => {
    if (event.key === 'Escape') cancel();
  }, options);
  trigger.setAttribute('aria-busy', 'true');
  const cancelled = new Promise(resolve => {
    pending.signal.addEventListener('abort', () => {
      trigger.removeAttribute('aria-busy');
      resolve();
    }, { once: true });
  });
  const parent = trigger.closest('dialog');
  const current = () => !pending.signal.aborted && trigger.isConnected
    && (parent ? parent.open : !document.querySelector('dialog:modal'));
  try {
    let result;
    try {
      result = await Promise.race([load(pending.signal), cancelled]);
    } catch (error) {
      if (current()) fail(error);
      return;
    }
    if (current()) show(result);
  } finally {
    cancel();
  }
}