const modelFields = [
  { key: "llmSource", label: "模型来源", choices: { custom: "自定义 API", siada: "跟随 Siada CLI" }, default: "custom" },
  { key: "siadaModelOverride", label: "视觉模型", kind: "model", help: "留空时跟随 Siada CLI 当前模型。" },
  { key: "llmBaseURL", label: "视觉模型 API 地址", example: "https://example.com/v1" },
  { key: "llmModel", label: "模型名称", help: "选择支持图片输入的模型。" },
  { key: "llmToken", label: "视觉模型 API Key", kind: "secret" },
  { key: "asrMode", label: "语音识别", choices: { local: "本地识别", siada: "跟随 Siada CLI", http: "自定义 API" }, default: "local" },
  { key: "asrEndpoint", label: "语音识别 API 地址" },
  { key: "asrModel", label: "语音识别模型" },
  { key: "asrToken", label: "语音识别 API Key", kind: "secret" },
];

const behaviorFields = [
  { key: "driveMode", label: "允许控制桌面", kind: "boolean", default: true },
  { key: "routeRepliesToCaptions", label: "将简短回复和转录显示为字幕", kind: "boolean", default: false },
  { key: "letModelSeeOwnWindow", label: "允许模型看到 Siada Voice 窗口", kind: "boolean", default: false },
  { key: "speaker", label: "优先听本次说话人", help: "用第一条清晰指令建立临时声纹。暂停监听后清除。", kind: "boolean", default: false },
];

export function createVoiceSettings({ request, buildEditor, announce, updateButtons }) {
  const section = document.createElement("section");
  section.className = "setting-group voice-settings";
  let snapshot;
  let editors = [];
  let busy = false;
  let models = [];
  const connectionDraft = {};

  function action(label, handler) {
    const button = document.createElement("button");
    button.type = "button";
    button.textContent = label;
    button.addEventListener("click", handler);
    return button;
  }

  function group(label) {
    const heading = document.createElement("h3");
    heading.textContent = label;
    const rows = document.createElement("div");
    rows.className = "setting-rows";
    section.append(heading, rows);
    return rows;
  }

  function row(label, detail, controls) {
    const element = document.createElement("div");
    element.className = "setting-row";
    const text = document.createElement("div");
    const title = document.createElement("strong");
    title.textContent = label;
    const help = document.createElement("p");
    help.className = "field-help";
    help.textContent = detail;
    text.append(title, help);
    element.append(text, controls);
    return element;
  }

  function editor(field, value = snapshot.values[field.key]) {
    const defaultLabel = field.choices?.[field.default] ??
      (field.kind === "boolean" ? (field.default ? "开启" : "关闭") : undefined);
    return buildEditor({ kind: "text", ...field, help: field.help ?? "", default_label: defaultLabel },
      value, undefined, []);
  }

  function connectionEditor(field) {
    const value = connectionDraft[field.key];
    const item = editor(field, field.choices && value === "" ? field.default : value);
    item.editor.addEventListener(field.choices ? "change" : "input", () => {
      connectionDraft[field.key] = item.editor.value;
    });
    return item;
  }

  async function run(type, changes, onSuccess, message) {
    if (busy) return;
    busy = true;
    updateButtons();
    announce(message ?? "正在连接语音助手…");
    try {
      const result = await request(type, changes);
      if (result.error) throw new Error(result.error);
      announce("");
      onSuccess?.(result);
    } catch (error) {
      announce(error.message || "无法连接语音助手，请重试。", true);
    } finally {
      busy = false;
      updateButtons();
    }
  }

  function load() {
    return run("read", undefined, (result) => {
      snapshot = result;
      render();
    });
  }

  function render() {
    const heading = document.createElement("h2");
    heading.textContent = "语音助手";
    section.replaceChildren(heading);
    editors = [];
    if (!snapshot) {
      section.append(action("读取语音助手设置", load));
      return;
    }
    const { values, runtimeReady } = snapshot;
    const runtime = group("模型与语音识别");
    const definitions = [...modelFields, ...behaviorFields];
    editors = definitions.map((field) => editor(field));
    for (const item of editors.slice(0, modelFields.length)) runtime.append(item.row);
    const lookup = Object.fromEntries(editors.map((item) => [item.key, item]));
    const visionStatus = document.createElement("p");
    visionStatus.className = "field-help";
    const visionActions = document.createElement("div");
    visionActions.className = "voice-setting-actions";
    visionActions.append(action("读取模型列表", () => run("models", undefined, (result) => {
      models = result.models;
      lookup.siadaModelOverride.setModels(models);
      announce(models.length ? `已读取 ${models.length} 个视觉模型。` : "当前没有可选视觉模型。");
    })));
    const visionRow = row("Siada CLI 模型", "", visionActions);
    visionRow.firstElementChild.append(visionStatus);
    lookup.siadaModelOverride.row.after(visionRow);
    visionStatus.textContent = [snapshot.model, snapshot.provider, snapshot.modelError].filter(Boolean).join(" · ");
    const asrStatus = lookup.asrMode.row.querySelector(".field-help");
    lookup.siadaModelOverride.setModels(models);
    const refresh = action("刷新状态", () => {
      if (dirty()) {
        announce("请先保存或撤销修改，再刷新设置。");
        return;
      }
      void load();
    });
    runtime.append(row("语音服务", runtimeReady ? "模型与识别设置可用。" : "语音服务尚未连接。连接后刷新状态。",
      refresh));

    function show(item, visible) {
      item.row.hidden = !visible;
      item.setDisabled(!visible || !runtimeReady);
    }
    function updateModes() {
      const follow = (lookup.llmSource.editor.value || "custom") === "siada";
      const asr = lookup.asrMode.editor.value || "local";
      show(lookup.siadaModelOverride, follow);
      visionRow.hidden = !follow || !runtimeReady;
      for (const key of ["llmBaseURL", "llmModel", "llmToken"]) show(lookup[key], !follow);
      for (const key of ["asrEndpoint", "asrModel", "asrToken"]) show(lookup[key], asr === "http");
      asrStatus.textContent = asr === "siada"
        ? [snapshot.asrProvider, snapshot.asrError].filter(Boolean).join(" · ") || "复用 Siada CLI 的识别服务。"
        : "";
      updateButtons();
    }
    lookup.llmSource.setDisabled(!runtimeReady);
    lookup.asrMode.setDisabled(!runtimeReady);
    lookup.llmSource.editor.addEventListener("change", updateModes);
    lookup.asrMode.editor.addEventListener("change", updateModes);

    const behavior = group("使用方式");
    for (const item of editors.slice(modelFields.length)) behavior.append(item.row);
    lookup.speaker.setDisabled(!snapshot.canChangeSpeaker);
    const resetSpeaker = action("重新识别", () => run("resetSpeaker", undefined, () => announce("已请求重新识别说话人。")));
    resetSpeaker.disabled = !snapshot.canResetSpeaker;
    behavior.append(row("说话人识别", snapshot.speakerStatus, resetSpeaker));

    const connection = group("运行连接与设备");
    const address = connectionEditor({ key: "brainWSURL", label: "语音服务地址", help: "WebSocket 地址。修改后点击重新连接。" });
    const reconnect = action("重新连接", () => {
      if (dirty()) {
        announce("请先保存或撤销修改，再重新连接。");
        return;
      }
      void run("reconnect", { brainWSURL: address.editor.value.trim() }, () => {
        snapshot.values.brainWSURL = address.editor.value.trim();
        delete connectionDraft.brainWSURL;
        snapshot.runtimeReady = false;
        snapshot.connection = "connecting";
        render();
        announce("正在重新连接，请稍后刷新状态。");
      });
    });
    const connectionLabels = { offline: "未连接", connecting: "正在连接", connected: "已连接", unreachable: "无法连接" };
    connection.append(address.row, row("连接状态", connectionLabels[snapshot.connection], reconnect));

    const device = connectionEditor({ key: "deviceTarget", label: "控制设备", choices: { auto: "Mac 桌面", android: "Android 手机" }, default: "auto" });
    const serial = connectionEditor({ key: "adbSerial", label: "ADB 序列号", help: "留空时自动选择设备。" });
    const devices = document.createElement("p");
    devices.className = "field-help";
    const updateDevices = (list) => { devices.textContent = list.join("、") || "未检测到 Android 设备。"; };
    updateDevices(snapshot.devices);
    const deviceActions = document.createElement("div");
    deviceActions.className = "voice-setting-actions";
    deviceActions.append(
      action("扫描设备", () => run("scanDevices", undefined, (result) => updateDevices(result.devices))),
      action("打开手机画面", () => run("phoneConsole")),
    );
    const android = row("Android 设备", "", deviceActions);
    android.firstElementChild.append(devices);
    const apply = action("应用设备", () => run("saveDevice", {
      deviceTarget: device.read() ?? "auto", adbSerial: serial.read() ?? "",
    }, (result) => {
      Object.assign(values, { deviceTarget: result.deviceTarget, adbSerial: result.adbSerial });
      delete connectionDraft.deviceTarget;
      delete connectionDraft.adbSerial;
      snapshot.devices = result.devices;
      updateDevices(result.devices);
      announce("已应用控制设备。");
    }, "正在应用设备…"));
    const updateDevice = () => {
      serial.row.hidden = android.hidden = device.read() !== "android";
    };
    device.editor.addEventListener("change", updateDevice);
    updateDevice();
    device.setDisabled(!runtimeReady);
    apply.disabled = !runtimeReady;
    connection.append(device.row, serial.row, android, row("设备设置", "", apply));

    const permissions = group("macOS 权限");
    const permissionRows = [];
    for (const [key, label, detail] of [
      ["screen", "屏幕录制", "用于查看当前屏幕。"],
      ["accessibility", "辅助功能", "用于操作鼠标和键盘。"],
      ["microphone", "麦克风", "用于实时语音识别。"],
    ]) {
      const status = document.createElement("span");
      status.textContent = "已授权";
      const grant = action("去授权…", () => run(key));
      grant.setAttribute("aria-label", `授予${label}权限`);
      const control = document.createElement("div");
      control.append(status, grant);
      permissions.append(row(label, detail, control));
      permissionRows.push(() => {
        grant.hidden = snapshot.permissions[key];
        status.hidden = !snapshot.permissions[key];
      });
    }
    const showPermissions = () => permissionRows.forEach((update) => update());
    showPermissions();
    const permissionActions = document.createElement("div");
    permissionActions.className = "voice-setting-actions";
    permissionActions.append(
      action("刷新权限状态", () => run("permissions", undefined, (result) => {
        snapshot.permissions = result.permissions;
        showPermissions();
      })),
      action("重启语音助手", () => run("restart", undefined, () => announce("已请求重启，请稍后刷新状态。"))),
    );
    permissions.append(row("权限状态", "", permissionActions));

    const shortcuts = group("全局快捷键");
    for (const [keys, detail] of [
      ["⌃Space", "暂停或恢复连续监听"],
      ["⌥Space", "显示或隐藏语音助手悬浮条"],
      ["⌥D", "切换屏幕绘制模式"],
      ["Esc", "清除屏幕标记或停止当前任务"],
      ["Esc × 2", "立即暂停语音和屏幕监听"],
    ]) shortcuts.append(row(detail, "", document.createTextNode(keys)));
    updateModes();
  }

  function dirty() {
    return editors.some((item) => item.changed());
  }

  function save() {
    const changes = {};
    for (const item of editors) {
      if (!item.changed()) continue;
      const value = item.read();
      const field = [...modelFields, ...behaviorFields].find(({ key }) => key === item.key);
      changes[item.key] = item.secret ? (value === null ? { clear: true } : { value }) : value ?? field.default ?? "";
    }
    return run("save", changes, (result) => {
      snapshot = { ...snapshot, ...result };
      render();
      announce("语音助手设置已保存。");
    }, "正在保存语音助手设置…");
  }

  render();
  return { section, ensureLoaded: () => { if (!snapshot) void load(); }, busy: () => busy, dirty, save, reset: render };
}