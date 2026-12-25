import { escapeText as esc } from './text.js';
import { icon } from './icons.js';
import { captureEditorTarget, focusCaptureEditor } from './capture-markdown.js';

export function compactCaptureForm({ form, id, input, draft = '', label, heading = label, placeholder,
  status, saveLabel, saveSymbol = '', disabled = false, saving = false,
  requireText = true, maxLength = 10000, toolbar = '', toolbarInFooter = false, attachments = '', attachmentControl = '' }) {
  const statusText = toolbarInFooter
    ? `<small class="sr-only" role="status" data-notebook-status>${esc(status)}</small>`
    : `<small data-notebook-status>${esc(status)}</small>`;
  return `<form data-form="${esc(form)}" class="capture-form capture-wide notebook-writing compact-writing">
    ${heading ? `<div class="notebook-paper-meta"><span>${esc(heading)}</span>${statusText}</div>` : ''}
    <label class="sr-only" for="${esc(id)}">${esc(label)}</label>
    ${toolbarInFooter ? '' : toolbar}
    <textarea id="${esc(id)}" name="content" rows="3" maxlength="${maxLength}" ${requireText ? 'required' : ''}
      placeholder="${esc(placeholder)}" data-input="${esc(input)}" ${disabled ? 'disabled' : ''}>${toolbar ? '\n' : ''}${esc(draft)}</textarea>
    ${attachments}
    <div class="capture-footer">${heading ? '' : statusText}${toolbarInFooter ? toolbar : ''}${attachmentControl}
      <p class="capture-bottom-note">⌘ / Ctrl + Enter 保存</p>
      <button class="button button-primary button-small" type="submit" ${disabled || saving ? 'disabled' : ''}>${esc(saveLabel)}${saveSymbol}</button>
    </div></form>`;
}

export function journalCaptureForm({ draft, placeholder, status, disabled, saving, voice, hasVoice,
  hasImages, toolbar, attachments, attachmentControl }) {
  return `<button class="journal-composer-preview" type="button" aria-controls="journal-writing" inert></button>
    <form data-form="capture" class="capture-form capture-wide notebook-writing compact-writing">
      <div class="journal-writing" id="journal-writing">
        <label class="sr-only" for="journal-capture">记录内容</label>
        <textarea id="journal-capture" name="content" rows="3" maxlength="32000" placeholder="${esc(placeholder)}"
          data-input="capture" ${disabled ? 'disabled' : ''}>\n${esc(draft)}</textarea>
        ${attachments}
        <div class="capture-footer">
          <small class="sr-only" role="status" data-notebook-status>${esc(status)}</small>
          ${toolbar}${attachmentControl}
        </div>
      </div>
      <div class="journal-composer-actions">
        ${hasVoice ? `<button class="conversation-mic journal-composer-mic" type="button"
          data-action="capture-voice">${icon('mic')}</button>` : ''}
        <button class="button button-primary button-small journal-composer-save" type="submit"
          aria-describedby="journal-save-tip" ${disabled || saving || voice ? 'disabled' : ''}
          ${draft.trim() || hasImages ? '' : 'hidden'}>${saving ? '正在保存…' : '保存'}</button>
        <span class="journal-save-tip" id="journal-save-tip" role="tooltip">⌘ / Ctrl + Enter 保存</span>
        <span class="sr-only" data-journal-voice-status role="status"></span>
      </div>
    </form>`;
}

let mountedComposer;

export function syncJournalComposer(field) {
  const composer = field?.closest('.journal-composer');
  if (!composer) return;
  const editor = captureEditorTarget(field);
  const draft = (editor === field ? field.value : editor.innerText).trim();
  const preview = composer.querySelector('.journal-composer-preview');
  preview.textContent = draft.split(/\r?\n/, 1)[0] || field.placeholder;
  preview.toggleAttribute('data-draft', Boolean(draft));
  const save = composer.querySelector('.journal-composer-save');
  save.hidden = !field.value.trim() && !composer.querySelector('.capture-image-tile');
}

export function syncJournalVoice(form, voice, saving) {
  const mic = form?.querySelector('.journal-composer-mic');
  if (!mic) return;
  const label = voice?.finishing ? '正在转写…' : voice ? '结束录音' : '开始录音';
  mic.title = label;
  mic.setAttribute('aria-label', label);
  mic.setAttribute('aria-pressed', String(Boolean(voice)));
  mic.classList.toggle('is-recording', Boolean(voice && !voice.finishing));
  mic.disabled = Boolean(voice?.finishing || saving || form.elements.content.disabled);
  form.querySelector('[data-journal-voice-status]').textContent = voice
    ? voice.finishing ? label : '正在录音'
    : '';
  form.querySelector('.journal-composer-save').disabled = Boolean(voice || saving || form.elements.content.disabled);
}

export function focusJournalComposer() {
  mountedComposer?.focus();
}

export function mountJournalComposer(scroller) {
  mountedComposer?.dispose();
  mountedComposer = undefined;
  const composer = scroller?.querySelector('.journal-composer');
  if (!composer) return;
  const form = composer.querySelector('form');
  const field = form.elements.content;
  const writing = composer.querySelector('.journal-writing');
  const preview = composer.querySelector('.journal-composer-preview');
  const reducedMotion = matchMedia('(prefers-reduced-motion: reduce)');
  const shortViewport = matchMedia('(max-height: 320px)');
  const listeners = new AbortController();
  const { signal } = listeners;
  const barHeight = 44;
  let height;
  let heldOpen = false;
  let frame = 0;

  function draw() {
    const travel = Math.max(0, height - barHeight);
    const progress = heldOpen || shortViewport.matches ? 0
      : Math.min(1, Math.max(0, scroller.scrollTop) / Math.max(1, travel));
    const collapsed = progress >= .55;
    const visualProgress = reducedMotion.matches ? Number(collapsed) : progress;
    const visible = height - travel * visualProgress;
    const previewFocused = document.activeElement === preview;
    const writingFocused = writing.contains(document.activeElement);
    composer.style.setProperty('--journal-composer-visible', `${visible}px`);
    scroller.style.setProperty('--journal-date-top', `${shortViewport.matches ? 0 : heldOpen ? visible : barHeight}px`);
    composer.style.setProperty('--journal-composer-fade', Math.max(0, 1 - visualProgress / .55));
    composer.style.setProperty('--journal-composer-clip', visualProgress
      ? `inset(0 0 ${travel * visualProgress}px round 22px)` : 'none');
    writing.inert = collapsed;
    preview.inert = !collapsed;
    if (collapsed && writingFocused) preview.focus({ preventScroll: true });
    if (!collapsed && previewFocused) focusCaptureEditor(field);
  }

  function measure() {
    height = form.offsetHeight;
    composer.style.setProperty('--journal-composer-height', `${height}px`);
    draw();
  }

  function scheduleDraw() {
    if (frame) return;
    frame = requestAnimationFrame(() => {
      frame = 0;
      draw();
    });
  }

  function focus() {
    if (field.disabled) return;
    heldOpen = scroller.scrollTop > 0;
    draw();
    focusCaptureEditor(field);
  }

  const observer = new ResizeObserver(measure);
  observer.observe(form);
  scroller.addEventListener('scroll', scheduleDraw, { passive: true, signal });
  reducedMotion.addEventListener('change', scheduleDraw, { signal });
  shortViewport.addEventListener('change', scheduleDraw, { signal });
  preview.addEventListener('click', focus, { signal });
  composer.addEventListener('focusout', (event) => {
    if (!composer.contains(event.relatedTarget)) {
      heldOpen = false;
      scheduleDraw();
    }
  }, { signal });
  composer.addEventListener('mousedown', (event) => {
    if (event.button === 0 && event.target.closest('.journal-composer-actions button')
        && writing.contains(document.activeElement)) event.preventDefault();
  }, { signal });
  mountedComposer = {
    focus,
    dispose() {
      listeners.abort();
      observer.disconnect();
      cancelAnimationFrame(frame);
    },
  };
  syncJournalComposer(field);
  measure();
}