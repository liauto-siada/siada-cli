let sequence = 0;
const bound = new WeakSet();

export function bindCollaboratorPicker(form, request, standalone = false) {
  if (bound.has(form)) return;
  bound.add(form);
  const submit = form.querySelector('[type=submit]');
  const original = submit.innerHTML;
  const fields = [...form.querySelectorAll(standalone ? '[data-directory]' : '[name=title], [name=content]')];
  const list = document.createElement('div');
  list.id = `collaborators-${++sequence}`;
  list.className = 'collaborator-list';
  list.setAttribute('role', 'listbox');
  list.setAttribute('aria-label', '协作者');
  const status = document.createElement('div');
  status.setAttribute('role', 'status');
  const selected = document.createElement('button');
  selected.type = 'button';
  selected.className = 'button button-secondary collaborator-selected';
  const account = document.createElement('input');
  account.type = 'text';
  account.hidden = true;
  account.name = 'target_user_id';
  const area = document.createElement('div');
  area.className = 'collaborator-picker';
  area.append(account, selected, status, list);
  fields.at(-1).after(area);
  let timer, generation = 0, index = -1, active = fields[0];
  function close() {
    clearTimeout(timer);
    generation++;
    index = -1;
    list.replaceChildren();
    status.textContent = '';
    active.removeAttribute('aria-activedescendant');
    active.setAttribute('aria-expanded', 'false');
  }
  function showSelection(name = '') {
    selected.hidden = !account.value;
    selected.textContent = account.value ? `@ ${name} ${account.value} ×` : '';
    if (standalone) {
      active.hidden = Boolean(account.value);
      submit.disabled = !account.value;
    } else if (account.value) submit.textContent = '保存并发送';
    else submit.innerHTML = original;
  }
  account.addEventListener('change', () => showSelection());
  showSelection();
  selected.onclick = () => {
    if (submit.disabled) return;
    account.value = '';
    showSelection();
    active.focus();
  };
  function highlight(i) {
    index = i;
    Array.from(list.children).forEach((row, n) => row.setAttribute('aria-selected', String(i === n)));
    const option = list.children[i];
    active.setAttribute('aria-activedescendant', option.id);
    option.scrollIntoView({ block: 'nearest' });
  }
  function search(field) {
    close();
    active = field;
    if (account.value) return;
    const end = field.selectionStart;
    const before = field.value.slice(0, end);
    const match = standalone ? field.value.trim().match(/^@?([\p{L}\p{N}._-]*)$/u)
      : before.match(/(?:^|[^A-Za-z0-9._-])@([\p{L}\p{N}._-]*)$/u);
    if (!match) return;
    const term = match[1];
    if (!term || /^[a-z0-9]$/i.test(term)) {
      status.textContent = '输入姓名或至少两位域账号';
      return;
    }
    const token = generation;
    status.textContent = '正在搜索…';
    timer = setTimeout(async () => {
      if (!field.isConnected) return;
      try {
        const { items } = await request(`/api/collaborators/search?${new URLSearchParams({ keyword: term, limit: 8 })}`);
        if (token !== generation || !field.isConnected) return;
        status.textContent = items.length ? '' : '未找到匹配的协作者';
        items.forEach(({ user_id: id, name }, i) => {
          const row = document.createElement('div');
          row.id = `${list.id}-${i}`;
          row.setAttribute('role', 'option');
          row.textContent = name === id ? id : `${name} · ${id}`;
          row.onmousedown = event => event.preventDefault();
          row.onclick = () => {
            if (token !== generation || form.dataset.busy || (!standalone && submit.disabled)) return;
            close();
            account.value = id;
            if (standalone) field.value = '';
            else field.setRangeText('', end - term.length - 1, end, 'end');
            showSelection(name === id ? '' : name);
            if (standalone) selected.focus();
            else field.dispatchEvent(new Event('input', { bubbles: true }));
          };
          list.append(row);
        });
        if (items.length) {
          field.setAttribute('aria-expanded', 'true');
          highlight(0);
        }
      } catch (error) {
        if (token === generation) status.textContent = error.code === 'directory_rate_limited'
          ? error.message : '搜索失败，请重新输入或稍后重试';
      }
    }, 300);
  }
  for (const field of fields) {
    field.setAttribute('aria-controls', list.id);
    field.setAttribute('aria-autocomplete', 'list');
    if (standalone) field.setAttribute('role', 'combobox');
    field.addEventListener('input', event => event.isComposing ? close() : search(field));
    field.addEventListener('compositionend', () => search(field));
    field.addEventListener('blur', close);
    field.addEventListener('keydown', event => {
      if (event.isComposing || (!list.childElementCount && !status.textContent)) return;
      const count = list.childElementCount;
      if (event.key === 'Escape') close();
      else if (event.key === 'Enter') list.children[index]?.click();
      else if (count && ['ArrowDown', 'ArrowUp'].includes(event.key)) {
        highlight((index + (event.key === 'ArrowDown' ? 1 : -1) + count) % count);
      } else return;
      event.preventDefault();
      event.stopPropagation();
    });
  }
}

export async function sendSavedTodo(request, id, recipient) {
  try {
    if (!id) throw new Error('未获取到待办编号');
    await request(`/api/progress/${id}/collaboration`, 'POST', { target_user_id: recipient });
    return '待办已保存并发送。';
  } catch (error) {
    return `待办已保存。${error.message} 请核对发送状态后通过待办的 @ 按钮重试。`;
  }
}