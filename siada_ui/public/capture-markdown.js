import { renderMarkdown } from './markdown.js';
import { escapeText as esc } from './text.js';
import { icon } from './icons.js';

const editors = new WeakMap();
let richEditor;

export async function loadCaptureEditor() {
  richEditor = await import('./assets/capture-editor.js');
}

const formats = {
  heading: { label: '标题', symbol: 'H', prefix: '## ', match: /^#{1,6}[ \t]+/ },
  bold: { label: '粗体', symbol: 'B', marker: '**' },
  italic: { label: '斜体', symbol: 'I', marker: '*' },
  bullets: { label: '无序列表', symbol: '• ☰', prefix: '- ', match: /^[-+*][ \t]+/ },
  numbers: { label: '有序列表', symbol: '1. ☰', prefix: (index) => `${index + 1}. `, match: /^\d{1,9}[.)][ \t]+/ },
  quote: { label: '引用', symbol: '❝', prefix: '> ', match: /^>[ \t]?/ },
};

const listIcons = {
  bullets: `<svg width="16" height="16" viewBox="0 0 16 16" aria-hidden="true">
    <path d="M6 4h8M6 8h8M6 12h8" fill="none" stroke="currentColor" stroke-width="1.4" stroke-linecap="round"/>
    <circle cx="2.5" cy="4" r="1" fill="currentColor"/>
    <circle cx="2.5" cy="8" r="1" fill="currentColor"/>
    <circle cx="2.5" cy="12" r="1" fill="currentColor"/>
  </svg>`,
  numbers: `<svg width="16" height="16" viewBox="0 0 16 16" aria-hidden="true">
    <path d="M7 4h7M7 8h7M7 12h7M2 3l1-1v4M2 6h2M1.5 10a1.25 1.25 0 1 1 2.2.8L1.5 13H4"
      fill="none" stroke="currentColor" stroke-width="1.25" stroke-linecap="round" stroke-linejoin="round"/>
  </svg>`,
};

export function captureMarkdownToolbar({ disabled = false, source = false } = {}) {
  const buttons = Object.entries(formats).filter(([name]) => source || name !== 'quote');
  return `<div class="capture-markdown-tools" role="group" aria-label="正文格式">
    ${buttons.map(([name, { label, symbol }]) =>
      `<button type="button" data-action="capture-format" data-value="${name}"
        aria-label="${label}" title="${label}" aria-pressed="false"${disabled ? ' disabled' : ''}>${listIcons[name] ?? symbol}</button>`).join('')}
    ${source ? `<button type="button" class="capture-source-toggle" data-action="capture-source" aria-pressed="false"
      aria-label="Markdown 源码" title="Markdown 源码"${disabled ? ' disabled' : ''}>${icon('code-outline', 'tiny')}Markdown</button>` : ''}
  </div>`;
}

function compatibleDocument(source) {
  const { parseCaptureMarkdown, serializeCaptureMarkdown } = richEditor;
  const doc = parseCaptureMarkdown(source);
  if (!doc) return null;
  // Use the reading view's renderer to detect syntax the editor cannot round-trip.
  const render = (markdown) => renderMarkdown(markdown, (url, _text, label) => (
    `<a href="${esc(url)}">${label ?? ''}</a>`
  )).trim();
  return render(source) === render(serializeCaptureMarkdown(doc)) ? doc : null;
}

export function captureEditorTarget(field) {
  return field?.form?.querySelector('[data-capture-editor]') || field;
}

export function focusCaptureEditor(field) {
  const editor = editors.get(field?.form);
  if (editor) editor.view.focus();
  else field?.focus({ preventScroll: true });
}

function updateTools(form, editor) {
  const active = editor?.view.activeFormats() || {};
  for (const button of form.querySelectorAll('[data-action="capture-format"]')) {
    button.setAttribute('aria-pressed', String(Boolean(active[button.dataset.value])));
  }
  form.querySelector('[data-action="capture-source"]')?.setAttribute('aria-pressed', String(!editor));
  if (editor) {
    editor.mount.toggleAttribute('data-empty', !editor.content && !editor.mount.textContent
      && Boolean(editor.mount.querySelector(':scope > p:only-child')));
  }
}

function displayEditor(form, editor) {
  const field = form.elements.content;
  if (field.required) field.dataset.captureRequired = '';
  field.hidden = Boolean(editor);
  field.required = !editor && Object.hasOwn(field.dataset, 'captureRequired');
  updateTools(form, editor);
}

function unmount(form) {
  const editor = editors.get(form);
  if (!editor) return;
  editor.view.destroy();
  editor.mount.remove();
  editors.delete(form);
}

function mountEditor(form, doc) {
  const field = form.elements.content;
  const mount = document.createElement('div');
  mount.className = 'capture-rich-editor';
  mount.dataset.captureEditor = '';
  mount.dataset.placeholder = field.placeholder;
  mount.setAttribute('role', 'textbox');
  mount.setAttribute('aria-multiline', 'true');
  mount.setAttribute('aria-label', field.labels[0].textContent);
  field.before(mount);
  const editor = { mount, form, content: field.value };
  editor.view = richEditor.createCaptureEditor(mount, doc, {
    maxLength: field.maxLength,
    editable: () => !editor.form.elements.content.disabled,
    change(content) {
      if (content !== undefined) {
        editor.content = content;
        const current = editor.form.elements.content;
        current.value = content;
        current.dispatchEvent(new Event('input', { bubbles: true }));
      }
      updateTools(editor.form, editor);
    },
  });
  editors.set(form, editor);
  return editor;
}

export function mountCaptureEditor(root, previous) {
  const form = root.querySelector('.capture-markdown-tools')?.closest('form');
  const old = editors.get(previous);
  if (form && previous?.elements.content.id === form.elements.content.id
      && previous.dataset.id === form.dataset.id) {
    if (previous.hasAttribute('data-capture-source')) form.dataset.captureSource = '';
    if (old && old.content === form.elements.content.value) {
      form.elements.content.before(old.mount);
      editors.delete(previous);
      editors.set(form, old);
      old.form = form;
      old.view.updateEditable();
      displayEditor(form, old);
      return;
    }
  }
  unmount(previous);
  if (!form) return;
  const doc = form.hasAttribute('data-capture-source') ? null : compatibleDocument(form.elements.content.value);
  displayEditor(form, doc && mountEditor(form, doc));
}

export function syncCaptureEditor(field) {
  const form = field.form;
  const editor = editors.get(form);
  if (!editor || editor.content === field.value) return;
  const focused = editor.mount.contains(document.activeElement);
  unmount(form);
  const doc = compatibleDocument(field.value);
  displayEditor(form, doc && mountEditor(form, doc));
  if (focused) focusCaptureEditor(field);
}

export function toggleCaptureSource(form) {
  const field = form.elements.content;
  if (editors.has(form)) {
    unmount(form);
    form.dataset.captureSource = '';
    displayEditor(form, null);
  } else {
    const doc = compatibleDocument(field.value);
    if (!doc) return false;
    delete form.dataset.captureSource;
    displayEditor(form, mountEditor(form, doc));
  }
  focusCaptureEditor(field);
  return true;
}

export function insertCaptureText(form, text, append) {
  const editor = editors.get(form);
  if (!editor || form.elements.content.disabled) return false;
  const before = editor.content;
  editor.view.insertText(text, append);
  return editor.content !== before;
}

export function applyCaptureFormat(field, name) {
  const editor = editors.get(field.form);
  if (editor) { editor.view.format(name); return; }
  const { value, selectionDirection } = field;
  let start = field.selectionStart;
  let end = field.selectionEnd;
  const collapsed = start === end;
  const format = formats[name];
  let replacement;
  let selectionStart;
  let selectionEnd;

  if (format.marker) {
    const { marker } = format;
    const length = marker.length;
    const selected = value.slice(start, end);
    const before = value.slice(0, start);
    const after = value.slice(end);
    const insideBold = length === 1 && /(?:^|[^*])\*\*$/.test(before) && /^\*\*(?!\*)/.test(after);
    const selectedBold = length === 1 && /^\*\*(?!\*)/.test(selected) && /(?:^|[^*])\*\*$/.test(selected);
    if (!insideBold && before.endsWith(marker) && after.startsWith(marker)) {
      start -= length;
      end += length;
      replacement = selected;
      selectionStart = start;
      selectionEnd = start + selected.length;
    } else if (!selectedBold && selected.length >= 2 * length
        && selected.startsWith(marker) && selected.endsWith(marker)) {
      replacement = selected.slice(length, -length);
      selectionStart = start;
      selectionEnd = start + replacement.length;
    } else {
      const text = selected.trim();
      const leading = text ? selected.length - selected.trimStart().length : selected.length;
      start += leading;
      end = start + text.length;
      replacement = `${marker}${text}${marker}`;
      selectionStart = start + length;
      selectionEnd = selectionStart + text.length;
    }
  } else {
    const caret = start;
    start = value.slice(0, start).lastIndexOf('\n') + 1;
    const nextBreak = value.indexOf('\n', !collapsed && value[end - 1] === '\n' ? end - 1 : end);
    end = nextBreak === -1 ? value.length : nextBreak;
    const lines = value.slice(start, end).split('\n');
    const remove = lines.every((line) => !line.trim() || format.match.test(line))
      && lines.some((line) => format.match.test(line));
    let index = 0;
    replacement = lines.map((line) => {
      if (remove) return line.replace(format.match, '');
      if (!line.trim() && lines.length > 1) {
        index = 0;
        return line;
      }
      const prefix = typeof format.prefix === 'function' ? format.prefix(index++) : format.prefix;
      return `${prefix}${line.replace(format.match, '')}`;
    }).join('\n');
    const caretOffset = Math.max(0, caret - start + replacement.length - (end - start));
    selectionStart = collapsed ? start + caretOffset : start;
    selectionEnd = collapsed ? selectionStart : start + replacement.length;
  }

  field.focus({ preventScroll: true });
  if (value.length - (end - start) + replacement.length > field.maxLength) return;
  field.setSelectionRange(start, end, selectionDirection);
  // Native text insertion keeps the edit in the textarea's undo history.
  const inserted = replacement
    ? document.execCommand('insertText', false, replacement)
    : document.execCommand('delete');
  if (!inserted) {
    field.setRangeText(replacement, start, end);
    field.dispatchEvent(new Event('input', { bubbles: true }));
  }
  field.setSelectionRange(selectionStart, selectionEnd, selectionDirection);
}
