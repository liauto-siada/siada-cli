import { dshIcon } from "./assets/dsh-icons.js";
import { createVoiceSettings } from "./voice-settings.js";

const api = window.siadaSettings;
const navigation = document.querySelector("#settings-navigation");
const form = document.querySelector("#settings-form");
const fields = document.querySelector("#settings-fields");
const status = document.querySelector("#settings-status");
const save = document.querySelector("#settings-save");
const reset = document.querySelector("#settings-reset");
const retry = document.querySelector("#settings-retry");
save.insertAdjacentHTML("afterbegin", dshIcon("save-outline"));
reset.insertAdjacentHTML("afterbegin", dshIcon("refresh-outline"));
retry.insertAdjacentHTML("afterbegin", dshIcon("refresh-outline"));

let settings;
let activeGroup = 0;
let busy = true;
let editors = [];
let pendingVoice = false;
const voice = api.voiceSettings && createVoiceSettings({
  request: api.voiceSettings, buildEditor, updateButtons,
  announce: (message, error) => { if (isVoiceGroup()) announce(message, error); },
});
api.onOpenVoice?.(() => {
  if (settings) selectGroup(settings.groups.length);
  else pendingVoice = true;
});

function isVoiceGroup() {
  return voice && activeGroup === settings?.groups.length;
}

function announce(text, error = false) {
  status.textContent = text;
  status.toggleAttribute("data-error", error);
}

function selectGroup(index) {
  if (index !== activeGroup && voice && (isVoiceGroup() || index === settings.groups.length)) announce("");
  activeGroup = index;
  reset.hidden = save.hidden = !isVoiceGroup() && settings.groups[index].fields.length === 0;
  [...navigation.children].forEach((button, i) => {
    if (i === index) button.setAttribute("aria-current", "true");
    else button.removeAttribute("aria-current");
    fields.children[i].hidden = i !== index;
  });
  fields.closest("main").scrollTop = 0;
  if (isVoiceGroup()) voice.ensureLoaded();
  updateButtons();
}

function updateButtons() {
  const voiceActive = isVoiceGroup();
  const dirty = voiceActive ? voice.dirty() : editors.some(({ changed }) => changed());
  fields.disabled = busy || (voiceActive && voice.busy());
  save.disabled = reset.disabled = fields.disabled || !dirty;
}

function addDropdown(control, editor, label, editable, selectedValue = () => editor.value) {
  const list = document.createElement("div");
  list.id = `${editor.id}-options`;
  list.className = "dropdown-options";
  list.setAttribute("popover", "auto");
  list.setAttribute("role", "group");
  list.setAttribute("aria-label", `${label.textContent}候选`);

  const toggle = editable ? document.createElement("button") : editor;
  toggle.classList.add(editable ? "dropdown-toggle" : "dropdown-choice");
  toggle.setAttribute("popovertarget", list.id);
  const arrow = document.createElement("span");
  arrow.className = "dropdown-arrow";
  arrow.textContent = "▾";
  arrow.setAttribute("aria-hidden", "true");
  const currentText = editable ? null : document.createElement("span");
  if (editable) {
    toggle.type = "button";
    toggle.setAttribute("aria-label", `选择${label.textContent}`);
    control.append(toggle);
  } else {
    currentText.className = "dropdown-value";
    currentText.id = `${editor.id}-value`;
    toggle.setAttribute("aria-labelledby", `${label.id} ${currentText.id}`);
    toggle.append(currentText);
  }
  toggle.append(arrow);
  control.append(list);

  toggle.addEventListener("keydown", (event) => {
    if (!["ArrowDown", "ArrowUp", "Enter"].includes(event.key)) return;
    event.preventDefault();
    if (!event.repeat) list.showPopover({ source: toggle });
  });
  list.addEventListener("toggle", (event) => {
    if (event.newState !== "open") return;
    const selected = [...list.children].find((option) => option.value === selectedValue());
    for (const option of list.children) {
      if (option === selected) option.setAttribute("aria-current", "true");
      else option.removeAttribute("aria-current");
    }
    (selected || list.firstElementChild)?.focus();
  });
  list.addEventListener("keydown", (event) => {
    if (event.key === "Enter" && event.target instanceof HTMLButtonElement) {
      event.preventDefault();
      if (!event.repeat) event.target.click();
      return;
    }
    if (!["ArrowDown", "ArrowUp"].includes(event.key)) return;
    event.preventDefault();
    const next = event.key === "ArrowDown"
      ? event.target.nextElementSibling || list.firstElementChild
      : event.target.previousElementSibling || list.lastElementChild;
    next?.focus();
  });

  return (options) => {
    if (list.matches(":popover-open")) list.hidePopover();
    toggle.hidden = options.length === 0;
    control.classList.toggle("dropdown", options.length > 0);
    list.replaceChildren();
    for (const [value, text] of options) {
      const option = document.createElement("button");
      option.type = "button";
      option.value = value;
      option.textContent = text;
      option.insertAdjacentHTML("beforeend", dshIcon("check-outline", "icon selected-icon"));
      if (!editable && value === selectedValue()) currentText.textContent = text;
      option.addEventListener("click", () => {
        editor.value = value;
        if (!editable) currentText.textContent = text;
        list.hidePopover();
        editor.focus();
        editor.dispatchEvent(new Event("change", { bubbles: true }));
      });
      list.append(option);
    }
  };
}

function buildEditor(field, value, group, models = settings.models) {
  const { key, kind, label, help, example, default_label: defaultLabel } = field;
  const row = document.createElement("div");
  row.className = "setting-row";
  const detail = document.createElement("div");
  const title = document.createElement("label");
  title.htmlFor = key;
  title.id = `${key}-label`;
  title.textContent = label;
  const description = document.createElement("p");
  description.className = "field-help";
  description.id = `${key}-help`;
  description.textContent = help;
  detail.append(title, description);
  const control = document.createElement("div");
  row.append(detail, control);

  const options = kind === "boolean" ? { true: "开启", false: "关闭" } : field.choices;
  const secret = kind === "secret";
  let clear = false;
  let editor;
  if (options) {
    editor = document.createElement("button");
    editor.type = "button";
    editor.value = value === undefined ? "" : String(value);
  } else {
    const multiline = ["lines", "integer_list"].includes(kind);
    editor = document.createElement(multiline ? "textarea" : "input");
    if (kind === "secret") {
      editor.type = "password";
      editor.autocomplete = "new-password";
    }
    if (["integer", "number"].includes(kind)) editor.inputMode = kind === "integer" ? "numeric" : "decimal";
    if (kind === "shortcut") {
      editor.spellcheck = false;
      const record = document.createElement("button");
      record.type = "button";
      record.textContent = "录入快捷键";
      record.addEventListener("click", () => {
        record.dataset.recording = "true";
        record.textContent = "请按组合键";
        record.focus();
      });
      const stop = () => {
        delete record.dataset.recording;
        record.textContent = "录入快捷键";
      };
      record.addEventListener("blur", stop);
      record.addEventListener("keydown", (event) => {
        if (!record.dataset.recording) return;
        if (event.key === "Escape") { stop(); editor.focus(); return; }
        if (event.isComposing || !(event.metaKey || event.ctrlKey || event.altKey || event.shiftKey)) return;
        const key = /^(?:Key[A-Z]|Digit[0-9]|Space|F(?:[1-9]|1[0-9]|2[0-4]))$/.test(event.code)
          ? event.code.replace(/^(?:Key|Digit)/, "") : null;
        if (!key) return;
        event.preventDefault();
        editor.value = [event.metaKey && "Command", event.ctrlKey && "Control", event.altKey && "Alt",
          event.shiftKey && "Shift", key].filter(Boolean).join("+");
        editor.dispatchEvent(new Event("input", { bubbles: true }));
        stop();
        editor.focus();
      });
      control.append(record);
    }
    if (secret) editor.placeholder = value ? "已配置，输入以替换" : example || "未设置";
    else editor.placeholder = defaultLabel ? `${defaultLabel}（默认）` : example || "未设置";
    if (!secret && value !== undefined) {
      editor.value = kind === "lines" ? value.join("\n") : kind === "integer_list" ? JSON.stringify(value) : String(value);
    }
  }
  editor.id = key;
  editor.name = key;
  editor.setAttribute("aria-describedby", description.id);
  control.append(editor);
  let defaultValue;
  let setModels;
  if (options) {
    const entries = Object.entries(options);
    defaultValue = entries.find(([, text]) => text === defaultLabel)?.[0];
    const choices = [
      ["", defaultLabel ? `${defaultLabel}（默认）` : "使用默认"],
      ...entries.filter(([option]) => option !== defaultValue),
    ];
    if (value !== undefined && !Object.hasOwn(options, value)) {
      choices.push([String(value), `当前值 · ${value}`]);
    }
    const selectedValue = () => editor.value === defaultValue ? "" : editor.value;
    addDropdown(control, editor, title, false, selectedValue)(choices);
  } else if (kind === "model") {
    const setChoices = addDropdown(control, editor, title, true);
    setModels = (models) => setChoices(models.map((model) => [model, model]));
  }
  if (setModels && !["llm_config.model", "fast_llm_config.model", "sub_agent.llm_config.model"].includes(key)) {
    setModels(models);
  }
  if (secret && value) {
    const remove = document.createElement("button");
    remove.type = "button";
    remove.className = "clear-secret";
    remove.textContent = "清除已保存值";
    remove.setAttribute("aria-label", `清除已保存的${label}`);
    remove.addEventListener("click", () => {
      clear = !clear;
      editor.value = "";
      remove.textContent = clear ? "取消清除" : "清除已保存值";
      editor.placeholder = clear ? "保存后清除" : "已配置，输入以替换";
      updateButtons();
    });
    editor.addEventListener("input", () => {
      if (!clear) return;
      clear = false;
      remove.textContent = "清除已保存值";
      editor.placeholder = "已配置，输入以替换";
    });
    control.append(remove);
  }
  const initial = editor.value;
  return {
    row, key, group, editor, secret, defaultValue, setModels,
    setDisabled(disabled) {
      for (const element of control.querySelectorAll("input, textarea, button")) element.disabled = disabled;
    },
    changed: () => !editor.disabled && (clear || editor.value !== initial),
    read() {
      const text = editor.value.trim();
      if (clear || !text) return null;
      if (kind === "boolean") return text === "true";
      if (kind === "lines") return text.split("\n").map((line) => line.trim()).filter(Boolean);
      if (kind === "integer_list") return JSON.parse(text);
      if (kind === "integer" || kind === "number") {
        const number = Number(text);
        if (!Number.isFinite(number) || (kind === "integer" && !Number.isSafeInteger(number)) ||
            (field.minimum !== undefined && number < field.minimum) ||
            (field.maximum !== undefined && number > field.maximum) ||
            (field.positive && number <= 0)) throw new Error("invalid number");
        return number;
      }
      return kind === "secret" ? editor.value : text;
    },
  };
}

function bindMainModelService() {
  const provider = editors.find(({ key }) => key === "llm_config.provider")?.editor;
  if (!provider) return;
  const address = editors.find(({ key }) => key === "llm_config.base_url");
  const secret = editors.find(({ key }) => key === "llm_config.api_key");
  const model = editors.find(({ key }) => key === "llm_config.model");
  const fastModel = editors.find(({ key }) => key === "fast_llm_config.model");
  const subModel = editors.find(({ key }) => key === "sub_agent.llm_config.model");
  const pickers = [model, subModel].filter(Boolean);
  const catalogue = settings.mainModel;
  if (!catalogue) {
    for (const picker of pickers) picker.setModels(settings.models);
    fastModel?.setModels(settings.models);
    return;
  }

  let shownModels;
  let fastModelDraft = fastModel?.editor.value;
  function update() {
    const service = provider.value || catalogue.defaultProvider;
    const managed = service === "li" || service === "openai_agents";
    address.setDisabled(managed);
    secret.setDisabled(managed);
    const endpoint = address.editor.value.trim().replace(/\/+$/, "");
    const candidates = managed ? catalogue.internal : service === "default"
      ? (Object.hasOwn(catalogue.byAddress, endpoint) ? catalogue.byAddress[endpoint] : catalogue.local)
      : [];
    if (candidates !== shownModels) {
      for (const picker of pickers) picker.setModels(candidates);
      fastModel?.setModels(managed ? [] : candidates);
      shownModels = candidates;
    }
    const defaultModel = managed ? catalogue.internalDefaultModel
      : service === "default" ? catalogue.customDefaultModel : null;
    model.editor.placeholder = defaultModel ? `${defaultModel}（默认）` : "输入模型 ID";
    if (fastModel) {
      if (managed) {
        if (!fastModel.editor.disabled) fastModelDraft = fastModel.editor.value;
        fastModel.editor.value = "";
        fastModel.editor.placeholder = "";
      } else {
        if (fastModel.editor.disabled) fastModel.editor.value = fastModelDraft;
        const mainName = model.editor.value.trim() || defaultModel;
        fastModel.editor.placeholder = mainName ? `${mainName}（默认）` : "沿用主模型（默认）";
      }
      fastModel.setDisabled(managed);
    }
  }

  provider.addEventListener("change", update);
  address.editor.addEventListener("input", update);
  model.editor.addEventListener("input", update);
  model.editor.addEventListener("change", update);
  update();
}

function bindSectionSwitch(section) {
  const master = editors.find(({ key }) => key === `${section}.enabled`);
  if (!master) return;
  const dependents = editors.filter(({ group, key }) =>
    group === master.group && key.startsWith(`${section}.`) && key !== master.key);

  function update() {
    const disabled = (master.editor.value || master.defaultValue) === "false";
    for (const item of dependents) item.setDisabled(disabled);
  }

  master.editor.addEventListener("change", update);
  update();
}

function bindDecisionModelService() {
  const provider = editors.find(({ key }) => key === "decision_model_config.provider");
  if (!provider) return;
  const dependents = editors.filter(({ key }) => key.startsWith("decision_model_config.") && key !== provider.key);

  function update() {
    const custom = (provider.editor.value || provider.defaultValue) === "jev";
    for (const item of dependents) item.setDisabled(!custom);
  }

  provider.editor.addEventListener("change", update);
  update();
}

function dictationPolishRow() {
  const row = document.createElement("div");
  row.className = "setting-row";
  row.innerHTML = `
    <div>
      <label for="settings-dictation-polish">转录润色</label>
      <p class="field-help" id="settings-dictation-polish-help">关闭时直接写入识别结果。开启后，录音结束时会润色文字。</p>
    </div>
    <input type="checkbox" switch role="switch" id="settings-dictation-polish"
      aria-describedby="settings-dictation-polish-help">
  `;
  const input = row.querySelector("input");
  input.checked = settings.dictationPolishEnabled === true;
  input.addEventListener("change", async () => {
    busy = true;
    updateButtons();
    try {
      const result = await api.setDictationPolish(input.checked);
      input.checked = settings.dictationPolishEnabled = result.polishEnabled === true;
      announce(input.checked ? "已开启转录润色。" : "已关闭转录润色。");
    } catch {
      input.checked = settings.dictationPolishEnabled === true;
      announce("无法保存转录润色设置，请重试。", true);
    } finally {
      busy = false;
      updateButtons();
    }
  });
  return row;
}

function render() {
  fields.replaceChildren();
  navigation.replaceChildren();
  editors = [];
  const groups = voice ? [...settings.groups, { label: "语音助手", voiceGroup: true }] : settings.groups;
  groups.forEach(({ label, description, fields: groupFields, voiceGroup }, index) => {
    const button = document.createElement("button");
    button.type = "button";
    button.textContent = label;
    button.insertAdjacentHTML("beforeend", dshIcon("chevron-right-outline", "icon group-chevron"));
    button.addEventListener("click", () => selectGroup(index));
    navigation.append(button);

    if (voiceGroup) {
      fields.append(voice.section);
      return;
    }
    const section = document.createElement("section");
    section.className = "setting-group";
    const heading = document.createElement("h2");
    heading.textContent = label;
    section.append(heading);
    if (description) {
      const intro = document.createElement("p");
      intro.className = "group-help";
      intro.textContent = description;
      section.append(intro);
    }
    const rows = document.createElement("div");
    rows.className = "setting-rows";
    for (const field of groupFields) {
      const built = buildEditor(field, settings.values[field.key], index);
      editors.push(built);
      rows.append(built.row);
    }
    const dictationGroup = groupFields.some(({ key }) => key === "dictation.shortcut");
    if (dictationGroup && api.setDictationPolish) rows.append(dictationPolishRow());
    section.append(rows);
    if (dictationGroup && api.requestVoicePermissions) {
      const row = document.createElement("div");
      row.className = "setting-row voice-permissions";
      const detail = document.createElement("div");
      const title = document.createElement("h3");
      title.textContent = "语音输入权限";
      const description = document.createElement("p");
      description.className = "field-help";
      description.textContent = "重新打开辅助功能和麦克风申请引导。暂不开启辅助功能也可录音，文字将复制到剪贴板。";
      detail.append(title, description);
      const request = document.createElement("button");
      request.type = "button";
      request.id = "settings-voice-permissions";
      request.textContent = "设置语音输入权限";
      request.addEventListener("click", async () => {
        request.disabled = true;
        try { await api.requestVoicePermissions(); }
        catch (error) { announce(error.message || "无法打开权限引导，请重试。", true); }
        finally { request.disabled = false; }
      });
      row.append(detail, request);
      section.append(row);
    }
    fields.append(section);
  });
  bindMainModelService();
  bindDecisionModelService();
  bindSectionSwitch("memory");
  bindSectionSwitch("client");
  navigation.hidden = false;
  selectGroup(Math.min(activeGroup, groups.length - 1));
}

async function load() {
  busy = true;
  retry.hidden = true;
  announce("正在读取设置…");
  try {
    const response = await api.read();
    if (response.error) throw new Error(response.error);
    const showVoice = pendingVoice || isVoiceGroup();
    settings = response;
    if (showVoice && voice) activeGroup = settings.groups.length;
    pendingVoice = false;
    render();
    if (!voice?.busy()) announce("");
  } catch (error) {
    if (voice && !settings) {
      settings = { groups: [], values: {}, models: [] };
      render();
    }
    announce(error.message || "无法读取设置。", true);
    retry.hidden = false;
  } finally {
    busy = false;
    updateButtons();
  }
}

form.addEventListener("input", updateButtons);
form.addEventListener("change", updateButtons);
form.addEventListener("submit", async (event) => {
  event.preventDefault();
  if (busy || save.disabled) return;
  if (isVoiceGroup()) {
    void voice.save();
    return;
  }
  const changes = {};
  for (const item of editors) {
    if (!item.changed()) continue;
    try {
      changes[item.key] = item.read();
    } catch {
      selectGroup(item.group);
      item.editor.focus();
      announce(`请检查「${item.editor.labels[0].textContent}」的填写格式。`, true);
      return;
    }
  }
  busy = true;
  updateButtons();
  announce("正在保存…");
  try {
    const response = await api.save(changes);
    if (response.error) throw new Error(response.error);
    for (const { key, secret } of editors) {
      if (!Object.hasOwn(changes, key)) continue;
      const value = changes[key];
      if (value === null) delete settings.values[key];
      else settings.values[key] = secret ? Boolean(value) : value;
    }
    render();
    announce("已保存。部分设置在重启 Siada 服务或重新打开 CLI 后生效。");
  } catch (error) {
    announce(error.message || "无法保存设置。", true);
  } finally {
    busy = false;
    updateButtons();
  }
});
reset.addEventListener("click", () => {
  if (isVoiceGroup()) voice.reset();
  else render();
  announce("已撤销未保存的修改。");
});
retry.addEventListener("click", load);
void load();
