import { escapeText as esc } from './text.js';
import { icon } from './icons.js';

export function todoEditor(row, attributes, cancel, autofocus = false) {
  return `<form class="fg-card-editor" aria-label="${row ? '编辑' : '添加'}待办" ${attributes}>
    <input name="title" aria-label="待办标题" placeholder="待办标题" required maxlength="160" value="${esc(row?.title || '')}" ${autofocus ? 'autofocus' : ''}>
    <textarea name="content" aria-label="详情" placeholder="添加详情…" rows="3" maxlength="10000">\n${esc(row?.content || '')}</textarea>
    <p class="fg-error" role="alert"></p>
    <div class="fg-card-editor-actions">
      ${cancel}
      <button class="button button-primary button-small" type="submit">${row ? '保存修改' : '添加待办'} ${icon('check')}</button>
    </div>
  </form>`;
}