import { renderMarkdown } from './markdown.js';
import { escapeText as esc } from './text.js';
import { icon } from './icons.js';

const instances = new WeakMap();
const toolbar = [
  ['bold', '粗体', 'toggleBold'], ['italic', '斜体', 'toggleItalic'],
  ['heading', '标题', 'toggleHeadingSmaller'], '|',
  ['quote', '引用', 'toggleBlockquote'], ['unordered-list', '无序列表', 'toggleUnorderedList'],
  ['ordered-list', '有序列表', 'toggleOrderedList'], ['link', '链接', 'drawLink'],
  ['code', '代码块', 'toggleCodeBlock'], ['table', '表格', 'drawTable'], '|',
  ['undo', '撤销', 'undo'], ['redo', '重做', 'redo'], '|',
  ['preview', '预览', 'togglePreview'], ['side-by-side', '双栏', 'toggleSideBySide'],
];
const toolbarIcons = {
  link: 'link-outline', code: 'code-outline', preview: 'eye-outline',
  'side-by-side': 'compare-split-outline',
};

export function renderTopicMarkdown(source) {
  return renderMarkdown(source, (href, text, label = esc(text)) => {
    if (/^#journal\/\d+$/.test(href)) {
      return `<a href="${href}" class="topic-source-link">${label} ↗</a>`;
    }
    if (/^https?:\/\//i.test(href)) {
      return `<a href="${esc(href)}" target="_blank" rel="noopener noreferrer">${label}</a>`;
    }
    return label;
  }, { headingOffset: 1 });
}

export function topicPreviewText(source) {
  if (!source) return '';
  const preview = document.createElement('template');
  preview.innerHTML = renderMarkdown(source, (_href, text, label = esc(text)) => label);
  for (const line of preview.content.querySelectorAll('br')) line.replaceWith(' ');
  const blocks = preview.content.querySelectorAll('p, li:not(:has(p, li)), td');
  const text = [...blocks].map((block) => block.textContent).join(' ').replace(/\s+/g, ' ').trim();
  const characters = Array.from(text);
  return characters.length > 180 ? `${characters.slice(0, 180).join('').trimEnd()}…` : text;
}

export async function attachTopicEditor(form) {
  const textarea = form.querySelector('#topic-content');
  try {
    const { EasyMDE } = await import('./assets/topic-editor.js');
    if (!textarea.isConnected || instances.has(form)) return;
    const hadFocus = document.activeElement === textarea;
    const editor = new EasyMDE({
      element: textarea,
      forceSync: true,
      autoDownloadFontAwesome: false,
      spellChecker: false,
      status: false,
      minHeight: 'var(--topic-editor-min-height)',
      sideBySideFullscreen: false,
      previewClass: ['editor-preview', 'topic-markdown'],
      previewRender: renderTopicMarkdown,
      toolbar: toolbar.map((item) => {
        if (item === '|') return item;
        const [name, title, action] = item;
        return {
          name, title, action: EasyMDE[action], text: title,
          noDisable: name === 'preview' || name === 'side-by-side',
          noMobile: name === 'side-by-side',
        };
      }),
    });
    instances.set(form, editor);
    // Native validation cannot focus the hidden backing field.
    textarea.required = false;
    editor.codemirror.getInputField().setAttribute('aria-labelledby', 'topic-content-label');
    for (const button of form.querySelectorAll('.editor-toolbar button')) {
      button.tabIndex = 0;
      const name = Object.keys(toolbarIcons).find((key) => button.classList.contains(key));
      if (name) button.insertAdjacentHTML('afterbegin', `${icon(toolbarIcons[name], 'tiny')} `);
    }
    setTopicEditorReadOnly(form, textarea.disabled);
    if (hadFocus) editor.codemirror.focus();
  } catch (error) {
    console.warn('Could not initialize the topic Markdown editor.', error);
  }
}

export function refreshTopicEditor(form) {
  instances.get(form)?.codemirror.refresh();
}

export function detachTopicEditor(form) {
  instances.get(form)?.toTextArea();
  instances.delete(form);
}

export function setTopicEditorReadOnly(form, readOnly) {
  const editor = instances.get(form);
  if (!editor) return;
  editor.codemirror.setOption('readOnly', readOnly ? 'nocursor' : false);
  for (const button of form.querySelectorAll('.editor-toolbar button')) {
    button.disabled = readOnly;
  }
}