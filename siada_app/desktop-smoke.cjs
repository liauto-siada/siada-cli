const assert = require("node:assert/strict");
const { execFile } = require("node:child_process");
const { randomUUID } = require("node:crypto");
const { once } = require("node:events");
const { mkdir, readFile, writeFile } = require("node:fs/promises");
const path = require("node:path");
const { promisify } = require("node:util");
const { BrowserWindow, clipboard, dialog, Menu, nativeTheme } = require("electron");
const { createNotchPanel, startNotchNote } = require("./notch-chat.cjs");

async function waitFor(check, description) {
  const deadline = Date.now() + 15000;
  while (Date.now() < deadline) {
    const result = await check();
    if (result) return result;
    await new Promise((resolve) => setTimeout(resolve, 100));
  }
  throw new Error(`Timed out waiting for ${description}`);
}

async function click(contents, label) {
  return contents.executeJavaScript(`(() => {
    const button = [...document.querySelectorAll('a, button, [role=tab]')].find((node) =>
      node.getClientRects().length && !node.disabled &&
      [node.innerText.trim(), node.title, node.getAttribute('aria-label')].includes(${JSON.stringify(label)}));
    button?.click();
    return !!button;
  })()`);
}

async function verifyColors(contents, checks) {
  const previousTheme = nativeTheme.themeSource;
  try {
    for (const [theme, expectations] of Object.entries(checks)) {
      nativeTheme.themeSource = theme;
      let differences = [];
      try {
        await waitFor(async () => {
          differences = await contents.executeJavaScript(`(() => {
            if (matchMedia("(prefers-color-scheme: dark)").matches !== ${theme === "dark"}) return ["theme"];
            return ${JSON.stringify(expectations)}.flatMap(([selector, property, color, pseudo]) => {
              const element = document.querySelector(selector);
              if (!element) return [selector + " missing"];
              const style = getComputedStyle(element, pseudo);
              const actual = property.startsWith("--") ? style.getPropertyValue(property).trim() : style[property];
              return actual === color ? [] : [selector + (pseudo || "") + " " + property + ": " + actual + " !== " + color];
            });
          })()`);
          return differences.length === 0;
        }, `${theme} theme colors`);
      } catch (error) {
        throw new Error(`${error.message}\n${differences.join("\n")}`, { cause: error });
      }
    }
  } finally {
    nativeTheme.themeSource = previousTheme;
  }
}

async function verifyLocalWorkspace(contents) {
  const read = (expression) => contents.executeJavaScript(`(() => {
    const account = document.querySelector(".workspace-account");
    const trigger = account.querySelector("button");
    const menu = account.querySelector(".workspace-account-actions");
    return ${expression};
  })()`);
  await waitFor(() => click(contents, "跳过"), "first-run tour without an account");
  await waitFor(() => read(`window.siadaDesktop.onboarding().then(state => state.status === "skipped")`),
    "local tour progress");
  assert(await read(`trigger.getBoundingClientRect().bottom > innerHeight - 26 &&
    !account.querySelector('[data-account-icon="more"]').hidden`));
  assert(await click(contents, "更多"));
  assert.deepEqual(await read(`Array.from(menu.querySelectorAll("button"), (item) => item.textContent)`), ["设置", "新手引导"]);
  assert(await read(`!window.siadaDesktop.account && typeof window.siadaDesktop.openSettings === "function"`));
  assert.deepEqual(await contents.executeJavaScript(`Promise.all([
    ["/api/entries", { content: "Local journal fixture", saveMode: "raw" }],
    ["/api/goals", { title: "Local goal fixture" }],
  ].map(async ([url, data]) => {
    const response = await fetch(url, {
      method: "POST", headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ requestId: crypto.randomUUID(), ...data }),
    });
    return response.status;
  }))`), [201, 201]);
  assert(await read(`!menu.hidden && menu.getBoundingClientRect().bottom < trigger.getBoundingClientRect().top`));
  assert(await click(contents, "设置"));
  assert(await read("menu.hidden"));
  const settings = await waitFor(() => BrowserWindow.getAllWindows().find((candidate) =>
    candidate.webContents.getURL() === "siada-pixel://demo/settings.html"), "settings window from local menu");
  settings.close();
  for (const [label, hash] of [["目标", "#goals"], ["回顾", "#reviews"], ["笔记本", "#topics/tags"],
    ["随手记", "#journal"], ["对话", "#talk"]]) {
    assert(await click(contents, label));
    await waitFor(() => read(`location.hash === ${JSON.stringify(hash)}`), `${label} route`);
    assert(await read(`!document.querySelector(".workspace-sign-in")`));
  }
  assert(await contents.executeJavaScript(`Promise.all(["/api/entries", "/api/goals"].map(
    (url) => fetch(url).then(response => response.ok))).then(results => results.every(Boolean))`));
  assert(await click(contents, "更多"));
  await read(`trigger.dispatchEvent(new KeyboardEvent("keydown", { key: "Escape", bubbles: true }))`);
  assert(await read(`menu.hidden && document.activeElement === trigger`));
  assert(await click(contents, "更多"));
  await read(`document.querySelector(".workspace").dispatchEvent(new PointerEvent("pointerdown", { bubbles: true }))`);
  assert(await read("menu.hidden"));
  const clientId = await contents.executeJavaScript(`window.siadaDesktop.conversationOptions().then(({clientId}) => clientId)`);
  const hasClient = () => contents.executeJavaScript(`(async () => {
    const response = await fetch("/api/acp/clients");
    if (!response.ok) throw new Error("Unable to list ACP clients");
    const {clients} = await response.json();
    return clients.some(({clientId}) => clientId === ${JSON.stringify(clientId)});
  })()`);
  await waitFor(hasClient, "desktop ACP client without sign-in");
  await waitFor(() => click(contents, "Fixture history"), "saved conversation");
  await waitFor(() => read(`document.querySelector("#conversation-feed")?.textContent.includes("Restored fixture answer")`),
    "loaded saved conversation");
  await contents.executeJavaScript(`(() => {
    const input = document.querySelector("#talk-input");
    input.value = "Local draft";
    input.dispatchEvent(new Event("input", { bubbles: true }));
  })()`);
  await waitFor(() => read(`document.querySelector("#talk-input")?.value === "Local draft" &&
    !document.querySelector("[data-draft-send]")?.disabled`), "local draft ready");
  assert(await click(contents, "发送消息"));
  await waitFor(() => read(`[...document.querySelectorAll('#conversation-feed [data-author="user"]')]
      .some((message) => message.textContent.includes("Local draft"))`), "draft sent through ACP");
  assert(await click(contents, "随手记"));
  await waitFor(() => read(`Boolean(document.querySelector("#journal-capture"))`), "local Journal");
  console.log("[pixel] Local workspace verified");
}

async function verifySettings(window, captureTo, oldCLI = false) {
  assert(await click(window.webContents, "更多"));
  assert(await click(window.webContents, "设置"));
  const settingsWindow = await waitFor(() => BrowserWindow.getAllWindows().find((candidate) =>
    candidate.isVisible() && candidate.webContents.getURL() === "siada-pixel://demo/settings.html"), "settings window");
  const contents = settingsWindow.webContents;
  const read = (expression) => contents.executeJavaScript(expression);
  if (oldCLI) {
    await waitFor(() => read(`document.querySelector("#settings-status").textContent.includes("请更新 Siada CLI") &&
      !document.querySelector("#settings-retry").hidden`), "settings CLI version error");
    settingsWindow.close();
    console.log("Desktop settings CLI version error verified");
    return;
  }
  const edit = (key, value) => read(`(() => {
    const field = document.getElementById(${JSON.stringify(key)});
    field.value = ${JSON.stringify(value)};
    field.dispatchEvent(new Event("input", { bubbles: true }));
  })()`);
  const pointerClick = async (expression) => {
    const point = await read(`(() => {
      const element = (${expression});
      element.scrollIntoView({ block: "nearest" });
      const rect = element.getBoundingClientRect();
      return { x: Math.round(rect.x + rect.width / 2), y: Math.round(rect.y + rect.height / 2) };
    })()`);
    contents.sendInputEvent({ type: "mouseDown", button: "left", clickCount: 1, ...point });
    contents.sendInputEvent({ type: "mouseUp", button: "left", clickCount: 1, ...point });
  };
  const press = (keyCode) => {
    contents.sendInputEvent({ type: "keyDown", keyCode });
    contents.sendInputEvent({ type: "keyUp", keyCode });
  };
  const choose = async (key, value) => {
    const trigger = `document.getElementById(${JSON.stringify(key)})`;
    const options = `document.getElementById(${JSON.stringify(`${key}-options`)})`;
    await pointerClick(`document.querySelector(${JSON.stringify(`[popovertarget="${key}-options"] .dropdown-arrow`)})`);
    await waitFor(() => read(`${options}.matches(":popover-open")`), `${key} dropdown opens`);
    await pointerClick(`[...${options}.children].find((option) => option.value === ${JSON.stringify(value)})`);
    await waitFor(() => read(`!${options}.matches(":popover-open") && ${trigger}.value === ${JSON.stringify(value)}`),
      `${key} dropdown applies value`);
  };
  await waitFor(() => read(`document.getElementById("ui.theme")?.value === "dark"`), "saved theme loaded");
  await verifyColors(contents, {
    light: [
      ["body", "backgroundColor", "rgb(255, 255, 255)"],
      ["nav", "backgroundColor", "rgb(245, 249, 248)"],
      ["nav button[aria-current]", "backgroundColor", "rgb(225, 242, 239)"],
      [".setting-group:not([hidden]) .setting-rows", "backgroundColor", "rgb(245, 249, 248)"],
      ["#settings-save", "backgroundColor", "rgb(0, 114, 109)"],
    ],
    dark: [
      ["body", "backgroundColor", "rgb(17, 27, 25)"],
      ["nav", "backgroundColor", "rgb(32, 49, 46)"],
      ["nav button[aria-current]", "backgroundColor", "rgb(36, 69, 65)"],
      [".setting-group:not([hidden]) .setting-rows", "backgroundColor", "rgb(32, 49, 46)"],
      ["#settings-save", "backgroundColor", "rgb(0, 114, 109)"],
    ],
  });
  assert(await read(`document.getElementById("enable_notification").value === "" &&
    document.getElementById("enable_notification-value").textContent === "开启（默认）" &&
    document.getElementById("ui.theme-value").textContent === "深色（默认）" &&
    document.getElementById("ui.theme-options").children.length === 2 &&
    document.getElementById("command_timeout").value === "" &&
    document.getElementById("command_timeout").placeholder === "60（默认）" &&
    document.querySelector("#settings-save").disabled`), "stored and default values display without creating changes");
  assert(await read(`document.querySelectorAll("#settings-navigation button").length > 5 &&
    [...document.querySelectorAll("#settings-navigation button")].every(
      (button) => !["主动任务", "主动任务模型", "飞书消息", "模型代理"].includes(button.textContent.trim())) &&
    !document.querySelector('[id^="proactive."]') &&
    !document.querySelector(".setting-row select") &&
    [...document.querySelectorAll(".setting-row input, .setting-row .dropdown-choice, .setting-row textarea")].every(
      (node) => node.labels.length && document.getElementById(node.getAttribute("aria-describedby")).textContent)`),
    "all settings dropdowns share the same controls");
  assert(await read(`!document.querySelector("#journal-migrate") && !document.getElementById("client.enable_cloud")`));
  assert(await click(contents, "常规"));
  assert(await window.webContents.executeJavaScript(`window.siadaSettings === undefined`));
  settingsWindow.focus();
  contents.focus();
  await read(`document.getElementById("ui.theme").focus()`);
  press("Enter");
  await waitFor(() => read(`document.getElementById("ui.theme-options").matches(":popover-open")`), "keyboard opens the theme dropdown");
  await waitFor(() => read(`document.activeElement.parentElement.id === "ui.theme-options" &&
    document.activeElement.value === ""`), "opened dropdown focuses the selected default");
  await writeFile(path.join(captureTo, "settings-dropdown.png"), (await contents.capturePage()).toPNG());
  press("Down");
  await waitFor(() => read(`document.activeElement.value === "light"`), "Down moves to the next option");
  press("Enter");
  await waitFor(() => read(`document.getElementById("ui.theme").value === "light" &&
    document.getElementById("ui.theme-value").textContent === "浅色"`), "Enter selects the focused option");
  await choose("enable_notification", "false");
  await choose("enable_notification", "");
  assert(await read(`document.getElementById("journal.followup_before_save").value === "" &&
    document.getElementById("journal.followup_before_save-value").textContent === "关闭（默认）"`));
  await choose("journal.followup_before_save", "true");
  assert(await click(contents, "记忆"));
  const memoryEditors = `[...document.querySelectorAll(".setting-row input[id^='memory.'], .setting-row .dropdown-choice[id^='memory.']")].filter((editor) => editor.id !== "memory.enabled")`;
  assert(await read(`${memoryEditors}.length > 0 && ${memoryEditors}.every((editor) => !editor.disabled)`));
  await edit("memory.user_char_limit", "2000");
  await choose("memory.enabled", "false");
  assert(await read(`${memoryEditors}.every((editor) => editor.disabled)`));
  await choose("memory.enabled", "");
  assert(await read(`${memoryEditors}.every((editor) => !editor.disabled) &&
    document.getElementById("memory.user_char_limit").value === "2000"`));
  await choose("memory.enabled", "false");
  assert(await click(contents, "客户端配置"));
  const clientService = `document.getElementById("client.enabled")`;
  const clientPort = `document.getElementById("client.port")`;
  assert(await read(`${clientService}.labels[0].textContent === "客户端服务" &&
    ${clientService}.value === "" && ${clientPort}.disabled &&
    !document.querySelector('.setting-group:not([hidden]) [id="client.enable_cloud"]')`),
    "default-off client service locks the port");
  await choose("client.enabled", "true");
  assert(await read(`!${clientPort}.disabled`));
  await edit("client.port", "70000");
  assert(await click(contents, "保存设置"));
  await waitFor(() => read(`document.querySelector("#settings-status").hasAttribute("data-error")`), "port validation");
  await edit("client.port", "0");
  await choose("client.enabled", "");
  assert(await read(`${clientPort}.disabled`));
  await choose("client.enabled", "true");
  assert(await read(`!${clientPort}.disabled && ${clientPort}.value === "0"`),
    "re-enabling client service restores the port draft");
  assert(await click(contents, "辅助模型"));
  const fast = (field) => `document.getElementById("fast_llm_config.${field}")`;
  const fastModels = `[...${fast("model-options")}.children].map((option) => option.value)`;
  const mainModels = `[...document.getElementById("llm_config.model-options").children].map((option) => option.value)`;
  assert(await read(`${fast("model")}.closest(".setting-group").querySelector(".group-help").textContent.includes("记忆整理") &&
    ${fast("model")}.value === "saved-custom-fast" && !${fast("model")}.disabled &&
    !${fast("provider")} && !${fast("base_url")} && !${fast("api_key")}`),
  "the auxiliary model shares the configured endpoint");
  assert.deepEqual(await read(fastModels), []);
  assert(await read(`${fast("extra_headers")} === null`), "auxiliary request headers are absent from settings");
  const decision = (key) => `document.getElementById("decision_model_config.${key}")`;
  const decisionFields = `[${["enabled", "model", "endpoint", "api_key", "timeout"].map(decision).join(", ")}]`;
  assert.deepEqual(await read(`[...${decision("provider-options")}.children].map((option) => option.textContent)`),
    ["自定义 API（默认）"]);
  assert(await read(`${decisionFields}.every((field) => !field.disabled)`));
  await edit("decision_model_config.endpoint", "https://fixture.example/decisions");
  assert(await read(`${decision("endpoint")}.value === "https://fixture.example/decisions"`));
  assert(await click(contents, "子代理模型"));
  const subPrefix = "sub_agent.llm_config";
  const sub = (key) => `document.getElementById("${subPrefix}.${key}")`;
  const subModels = `[...${sub("model-options")}.children].map((option) => option.value)`;
  assert(await read(`!${sub("provider")} && !${sub("base_url")} && !${sub("api_key")} &&
    ${sub("model")}.placeholder === "沿用上级代理的模型（默认）"`));
  assert.deepEqual(await read(subModels), await read(mainModels));
  await choose(`${subPrefix}.reasoning_effort`, "medium");
  assert(await click(contents, "主模型"));
  const apiAddress = `document.getElementById("llm_config.base_url")`;
  const apiKey = `document.getElementById("llm_config.api_key")`;
  const service = `document.getElementById("llm_config.provider")`;
  const clearKey = `document.querySelector('button[aria-label="清除已保存的API 密钥"]')`;
  assert.deepEqual(await read(`[...document.getElementById("llm_config.provider-options").children]
    .map((option) => option.textContent)`), ["自定义 API（默认）"]);
  assert(await read(`document.getElementById("llm_config.provider-value").textContent === "自定义 API（默认）"`));
  assert.deepEqual(await read(`[...document.getElementById("llm_config.reasoning_effort-options").children]
    .map((option) => option.textContent).slice(1)`), ["low", "medium", "high", "xhigh", "max"]);
  assert(await read(`${service}.closest(".setting-group").querySelector(".dropdown-choice") === ${service} &&
    !${apiAddress}.disabled && !${apiKey}.disabled && !${clearKey}.disabled &&
    ${apiKey}.value === "" && ${apiKey}.placeholder.includes("已配置")`), "API fields are editable without exposing the key");
  const modelList = `document.getElementById("llm_config.model-options")`;
  const modelToggle = `document.querySelector('[popovertarget="llm_config.model-options"]')`;
  const modelInput = `document.getElementById("llm_config.model")`;
  assert(await read(`${modelInput}.value === "old" &&
    ![...${modelList}.children].some((option) => option.textContent.includes("old"))`));
  assert(await read(`${modelToggle}.hidden`));
  await edit("llm_config.base_url", "https://api.deepseek.com/v1/");
  await pointerClick(modelToggle);
  await waitFor(() => read(`${modelList}.matches(":popover-open")`), "unfiltered model picker opens on click");
  assert(await read(`${modelList}.children.length === 1 && ${modelInput}.value === "old"`));
  assert(await read(`(() => {
    const list = ${modelList}.getBoundingClientRect(), toggle = ${modelToggle}.getBoundingClientRect();
    return (list.top >= toggle.bottom || list.bottom <= toggle.top) &&
      list.top >= 0 && list.bottom <= innerHeight && Math.abs(list.right - toggle.right) <= 1;
  })()`), "model picker is anchored beside the button and fits the viewport");
  await writeFile(path.join(captureTo, "settings-models.png"), (await contents.capturePage()).toPNG());
  const selectedModel = await read(`${modelList}.firstElementChild.textContent`);
  await pointerClick(`${modelList}.firstElementChild`);
  await waitFor(() => read(`!${modelList}.matches(":popover-open") &&
    ${modelInput}.value === ${JSON.stringify(selectedModel)}`), "model picker applies selection");
  await pointerClick(modelToggle);
  await waitFor(() => read(`${modelList}.matches(":popover-open")`), "model picker reopens");
  press("Escape");
  await waitFor(() => read(`!${modelList}.matches(":popover-open")`), "Escape closes model picker");
  assert(await read(`!${fast("model")}.disabled && ${fast("model")}.value === "saved-custom-fast"`));
  assert.deepEqual(await read(`[...${modelList}.children].map((option) => option.textContent)`), ["deepseek-fixture"]);
  assert.deepEqual(await read(fastModels), ["deepseek-fixture"]);
  assert.deepEqual(await read(subModels), ["deepseek-fixture"]);
  await edit("llm_config.base_url", "https://api.openai.com/v1");
  assert.deepEqual(await read(`[...${modelList}.children].map((option) => option.textContent)`), ["openai-fixture"]);
  await edit("fast_llm_config.model", "fast-draft");
  assert(await read(`!${fast("model")}.disabled && ${fast("model")}.value === "fast-draft"`));
  assert(await read(`${apiAddress}.value === "https://api.openai.com/v1" &&
    ${modelList}.firstElementChild.textContent === "openai-fixture"`), "custom endpoint draft restored");
  await edit("llm_config.model", "desktop-fixture-model");
  assert(await read(`${fast("model")}.placeholder === "desktop-fixture-model（默认）"`));
  assert(await click(contents, "辅助模型"));
  await choose("fast_llm_config.model", "openai-fixture");
  assert(await click(contents, "子代理模型"));
  await choose(`${subPrefix}.model`, "openai-fixture");
  assert(await click(contents, "主模型"));
  await choose("llm_config.reasoning_effort", "high");
  assert(await click(contents, "清除已保存的API 密钥"));
  assert(await click(contents, "保存设置"));
  await waitFor(() => read(`document.querySelector("#settings-status").textContent.startsWith("已保存")`), "settings saved");
  await writeFile(path.join(captureTo, "settings.png"), (await contents.capturePage()).toPNG());
  settingsWindow.close();
  assert(await click(window.webContents, "更多"));
  assert(await click(window.webContents, "设置"));
  const reopened = await waitFor(() => BrowserWindow.getAllWindows().find((candidate) =>
    candidate.isVisible() && candidate.webContents.getURL() === "siada-pixel://demo/settings.html"), "reopened settings window");
  await waitFor(() => reopened.webContents.executeJavaScript(`document.getElementById("ui.theme")?.value === "light" &&
    document.getElementById("journal.followup_before_save").value === "true" &&
    document.getElementById("llm_config.model")?.value === "desktop-fixture-model" &&
    ${fast("model")}.value === "openai-fixture" && ${sub("model")}.value === "openai-fixture" &&
    ${decision("provider-value")}.textContent === "自定义 API（默认）" &&
    !${decision("endpoint")}.disabled && ${decision("endpoint")}.value === "https://fixture.example/decisions" &&
    ${sub("reasoning_effort-value")}.textContent === "medium" &&
    document.getElementById("llm_config.reasoning_effort-value")?.textContent === "high" &&
    document.getElementById("memory.enabled")?.value === "false" &&
    ${memoryEditors}.every((editor) => editor.disabled) &&
    document.getElementById("memory.user_char_limit")?.value === "1500"`), "reopened settings load saved values");
  reopened.close();
  console.log("Desktop settings form verified");
}

async function verifyAcp(window, captureTo) {
  const contents = window.webContents;
  const modelPicker = `document.querySelector('[data-action="ac-models"]')`;
  const openModelPicker = (name) => contents.executeJavaScript(`(() => {
    const button = ${modelPicker};
    if (button?.innerText.trim() !== ${JSON.stringify(name)} || button.disabled) return false;
    button.click();
    return true;
  })()`);
  const selectModel = (value) => contents.executeJavaScript(`(() => {
    const option = document.querySelector('[data-action="ac-select-model"][data-value="${value}"]');
    if (!option?.getClientRects().length || option.disabled) return false;
    option.click();
    return true;
  })()`);
  await waitFor(() => click(contents, "对话"), "conversation tab");
  await waitFor(() => contents.executeJavaScript(`(() => {
    const sidebar = document.querySelector("#conversation-sessions");
    const newButton = sidebar?.querySelector(".conversation-new-session");
    return newButton && !newButton.disabled &&
      sidebar.querySelector("nav a.active")?.innerText.trim() === "新会话";
  })()`), "new session in the conversation sidebar");
  assert(await contents.executeJavaScript(`(() => {
    const centerY = (selector) => {
      const { top, height } = document.querySelector(selector).getBoundingClientRect();
      return top + height / 2;
    };
    const foldY = centerY(".conversation-sidebar-top button");
    const rail = document.querySelector(".workspace-rail").getBoundingClientRect();
    const wordmark = document.querySelector(".workspace-wordmark").getBoundingClientRect();
    const navigationIcon = document.querySelector(".workspace-rail a[aria-current=page] svg").getBoundingClientRect();
    const headerHeight = document.querySelector(".conversation-room-header").getBoundingClientRect().height;
    return headerHeight === 48 && Math.abs(foldY - 26) < 1 &&
      Math.abs(centerY(".workspace-history button") - headerHeight / 2) < 1 &&
      wordmark.left - rail.left === 13 && wordmark.top - rail.top === headerHeight &&
      navigationIcon.left - rail.left === 10 &&
      centerY(".workspace-rail a[aria-current=page]") < centerY(".conversation-history-header") &&
      [".conversation-room-title h1", ".conversation-connection",
        ".conversation-fullscreen-toggle"].every((selector) => Math.abs(centerY(selector) - foldY) < 1);
  })()`), "main navigation sits below the window controls and the compact conversation header aligns");
  assert(await contents.executeJavaScript(`(() => {
    const header = document.querySelector(".conversation-room-header");
    const title = header.querySelector("h1");
    const originalTitle = title.textContent;
    header.style.inlineSize = "320px";
    title.textContent = "很长的会话标题".repeat(20);
    try {
      const status = header.querySelector(".conversation-connection");
      const fullscreen = header.querySelector(".conversation-fullscreen-toggle");
      const statusBounds = status.getBoundingClientRect();
      const fullscreenBounds = fullscreen.getBoundingClientRect();
      return statusBounds.top === fullscreenBounds.top &&
        statusBounds.height === fullscreenBounds.height &&
        statusBounds.right <= fullscreenBounds.left &&
        fullscreenBounds.right <= header.getBoundingClientRect().right &&
        getComputedStyle(status).borderRadius === getComputedStyle(fullscreen).borderRadius &&
        title.scrollWidth > title.clientWidth;
    } finally {
      title.textContent = originalTitle;
      header.style.removeProperty("inline-size");
    }
  })()`), "a long title leaves the matching header pills on one line");
  assert(await contents.executeJavaScript(`["workspace-back", "workspace-forward"].every((action) => {
    const { backgroundColor, borderTopWidth } = getComputedStyle(document.querySelector("[data-action=" + action + "]"));
    return backgroundColor === "rgba(0, 0, 0, 0)" && borderTopWidth === "0px";
  })`), "conversation arrows have transparent idle surfaces");
  assert(await click(contents, "折叠会话栏"));
  assert(await contents.executeJavaScript(`document.querySelector("#conversation-sessions").hidden &&
    !!document.querySelector(".conversation-navigation [data-action=ac-sessions][aria-expanded=false] svg rect")`));
  assert(await click(contents, "展开会话栏"));
  assert(await contents.executeJavaScript(`!document.querySelector("#conversation-sessions").hidden &&
    !!document.querySelector(".conversation-sidebar-top [aria-expanded=true] svg [fill-opacity]")`));
  console.log("[pixel] Sidebar alignment and collapse controls verified");
  await writeFile(path.join(captureTo, "conversation-sidebar.png"), (await contents.capturePage()).toPNG());
  await contents.executeJavaScript(`(() => {
    const field = document.querySelector("#talk-input");
    field.focus();
    field.value = "/";
    field.dispatchEvent(new Event("input", { bubbles: true }));
  })()`);
  await waitFor(() => contents.executeJavaScript(`(() => {
    const menu = document.querySelector("#conversation-command-list");
    const box = menu.getBoundingClientRect();
    const composer = menu.closest("form").getBoundingClientRect();
    const options = menu.querySelector(".conversation-command-list");
    return !document.querySelector(".conversation-commands") &&
      menu.querySelector('[aria-selected="true"]')?.textContent.includes("/help") &&
      getComputedStyle(options, "::-webkit-scrollbar").width === "6px" &&
      Math.abs(box.width - composer.width) < 1 && Math.abs(box.bottom - composer.top + 4) < 1;
  })()`), "slash suggestions anchored to the composer with a thin scrollbar");
  await writeFile(path.join(captureTo, "conversation-command-menu.png"), (await contents.capturePage()).toPNG());
  contents.sendInputEvent({ type: "keyDown", keyCode: "Down" });
  contents.sendInputEvent({ type: "keyUp", keyCode: "Down" });
  await waitFor(() => contents.executeJavaScript(
    `document.querySelector('#conversation-command-list [aria-selected="true"]')?.textContent.includes("/compact")`,
  ), "next slash suggestion highlighted");
  contents.sendInputEvent({ type: "keyDown", keyCode: "Enter" });
  contents.sendInputEvent({ type: "keyUp", keyCode: "Enter" });
  await waitFor(() => contents.executeJavaScript(`(() => {
    const field = document.querySelector("#talk-input");
    return field.value === "/compact " && document.activeElement === field &&
      document.querySelector("#conversation-command-list").hidden;
  })()`), "slash command selection preserves composer focus");
  await contents.executeJavaScript(`(() => {
    const field = document.querySelector("#talk-input");
    field.value = "";
    field.dispatchEvent(new Event("input", { bubbles: true }));
  })()`);
  console.log("[pixel] Slash command menu verified with native keyboard events");
  await waitFor(() => openModelPicker("Fixture Standard"), "model picker");
  assert(await contents.executeJavaScript(`[
    ".workspace-rail .siada-journal-nav-primary svg", ".workspace-history button svg",
    "[data-action='ac-add-file'] svg", "[data-action='ac-models'] svg",
    "[data-action='ac-select-model'][aria-pressed='true'] svg", ".conversation-mic svg",
    ".conversation-refresh-trigger svg",
  ].every((selector) => {
    const icon = document.querySelector(selector);
    return icon?.getBoundingClientRect().width > 0 && icon.getBBox().width > 0;
  })`), "navigation and conversation icons render");
  assert(await selectModel("fixture-fast"));
  await waitFor(() => openModelPicker("Fixture Fast"), "selected model");
  await waitFor(() => selectModel("fixture-standard"), "standard model option");
  await waitFor(() => contents.executeJavaScript(
    `${modelPicker}?.innerText.trim() === "Fixture Standard"`,
  ), "default fixture model restored");
  await contents.executeJavaScript(`(async () => {
    // A deferred render can replace the editor after compositionend.
    const editor = () => document.querySelector("#talk-input");
    const layout = () => {
      const field = editor();
      return [field.parentElement.hasAttribute("data-stacked"), field.offsetHeight, field.form.offsetHeight];
    };
    const frames = () => new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve)));
    const input = (value, isComposing = false) => {
      const field = editor();
      field.value = value;
      field.dispatchEvent(new InputEvent("input", { bubbles: true, isComposing }));
    };
    const composition = (type) => editor().dispatchEvent(new CompositionEvent(type, { bubbles: true }));
    editor().focus();
    try {
      input("调整");
      const compact = layout();
      const longText = "she zhi ".repeat(80);
      if (compact[0]) throw new Error("Short draft should start in the compact layout");
      for (const [committed, shouldStack] of [["调整设置", false], ["调整设置".repeat(80), true]]) {
        composition("compositionstart");
        input(longText, true);
        await frames();
        if (String(layout()) !== String(compact)) throw new Error("Uncommitted IME text resized the composer");
        input(committed, true);
        composition("compositionend");
        await frames();
        const [stacked, , height] = layout();
        if (editor().value !== committed || stacked !== shouldStack || (height > compact[2]) !== shouldStack) {
          throw new Error("Composer did not reflow for the committed text");
        }
      }
      input("调整");
      if (String(layout()) !== String(compact)) throw new Error("Shortening the draft did not restore the compact layout");
    } finally {
      input("");
    }
  })()`);
  console.log("[pixel] Composer holds its layout until IME text is committed");
  async function enterDraft(prompt, files = false) {
    const editor = `document.querySelector("#talk-input")`;
    await waitFor(() => contents.executeJavaScript(
      `!!(${editor}) && document.querySelector('[data-form="ac-prompt"] button[type="submit"]')?.disabled === false`,
    ), "connected conversation composer");
    await contents.executeJavaScript(`(() => {
      if (${files}) {
        const data = new DataTransfer();
        data.items.add(new File([Uint8Array.of(137, 80, 78, 71)], "picture.png", { type: "image/png" }));
        data.items.add(new File(["Fixture document content"], "notes.txt", { type: "text/plain" }));
        data.items.add(new File(["%PDF-fixture"], "report.pdf", { type: "application/pdf" }));
        (${editor}).dispatchEvent(new ClipboardEvent("paste", {
          clipboardData: data, bubbles: true, cancelable: true,
        }));
      }
      const field = ${editor};
      field.focus();
      if (field instanceof HTMLTextAreaElement) {
        Object.getOwnPropertyDescriptor(HTMLTextAreaElement.prototype, "value").set.call(field, ${JSON.stringify(prompt)});
        field.dispatchEvent(new Event("input", { bubbles: true }));
      } else document.execCommand("insertText", false, ${JSON.stringify(prompt)});
    })()`);
  }
  async function send(prompt, files = false) {
    await enterDraft(prompt, files);
    await waitFor(() => click(contents, "发送消息"), "send button");
  }
  const reply = async (text) => {
    try {
      await waitFor(() => contents.executeJavaScript(
        `[...document.querySelectorAll('[data-author=assistant]')].some(node => node.innerText.includes(${JSON.stringify(text)}))`,
      ), text);
    } catch (error) {
      throw new Error(`${error.message}\n${await contents.executeJavaScript("document.body.innerText.slice(-1800)")}`, { cause: error });
    }
  };
  await send("Default ACP question");
  await reply("Default ACP question [fixture-standard]");
  assert(await contents.executeJavaScript(`(() => {
    const [first, second, ...extra] = document.querySelectorAll(".conversation-progress");
    const thought = first?.querySelector('[data-author="thought"] details');
    const group = first?.querySelector(".conversation-tool-group");
    return first && second && !extra.length && !first.open && !second.open &&
      first.querySelector("summary").textContent.includes("思考 ×1 · 工具 ×3") &&
      first.previousElementSibling.dataset.author === "assistant" &&
      first.nextElementSibling === second.previousElementSibling &&
      first.nextElementSibling.innerText.includes("Fixture second response") &&
      !thought.open && thought.querySelector("summary").textContent.includes("Fixture thought") &&
      !group.open && group.querySelector("summary").textContent.includes("Fixture read ×2 · Fixture search") &&
      [...group.querySelectorAll("[data-tool-id] > summary")].map((row) => row.textContent.trim()).join(",") ===
        "Fixture read,Fixture read,Fixture search" &&
      second.querySelectorAll("[data-tool-id]").length === 1 &&
      second.nextElementSibling.dataset.author === "assistant";
  })()`), "collapsed activity groups respect reply boundaries and count adjacent tools");
  await writeFile(path.join(captureTo, "conversation.png"), (await contents.capturePage()).toPNG());
  assert(await contents.executeJavaScript(`(async () => {
    const progress = document.querySelector(".conversation-progress");
    async function toggle(details) {
      const toggled = new Promise((resolve) => details.addEventListener("toggle", resolve, { once: true }));
      details.querySelector("summary").click();
      await toggled;
    }
    await toggle(progress);
    const thought = progress.querySelector('[data-author="thought"] details');
    const group = progress.querySelector(".conversation-tool-group");
    await toggle(thought);
    await toggle(group);
    const tool = group.querySelector("[data-tool-id]");
    await toggle(tool);
    tool.querySelector("summary").focus();
    function searchHistory(value) {
      const field = document.querySelector('[data-input="ac-history-search"]');
      field.value = value;
      field.dispatchEvent(new Event("input", { bubbles: true }));
    }
    searchHistory("Fixture");
    searchHistory("");
    await new Promise((resolve) => requestAnimationFrame(() => requestAnimationFrame(resolve)));
    const updated = document.querySelector(".conversation-progress");
    const detail = updated.querySelector("[data-tool-id]");
    return updated !== progress && updated.open &&
      updated.querySelector('[data-author="thought"] details').open &&
      updated.querySelector(".conversation-tool-group").open && detail.open &&
      document.activeElement === detail.querySelector("summary") &&
      detail.textContent.includes("notes/today.md") &&
      detail.textContent.includes("Fixture tool result");
  })()`), "expanded thoughts, tool details and keyboard focus survive rerender");
  await writeFile(path.join(captureTo, "conversation-progress-expanded.png"), (await contents.capturePage()).toPNG());
  await contents.executeJavaScript(`document.querySelector(".conversation-progress > summary").click()`);
  console.log("[pixel] Conversation activity grouping and expansion verified");
  assert(await click(contents, "最近"));
  assert(await contents.executeJavaScript(`document.querySelector("#conversation-recent").hidden &&
    document.querySelector(".conversation-new-session").getClientRects().length`));
  assert(await click(contents, "最近"));
  const chooseHistoryView = (value) => contents.executeJavaScript(`(() => {
    const trigger = document.querySelector(".conversation-view-trigger");
    const menu = document.getElementById(trigger.getAttribute("aria-controls"));
    trigger.click();
    if (!menu.matches(":popover-open")) return false;
    menu.querySelector('[data-value="' + ${JSON.stringify(value)} + '"]').click();
    return !document.querySelector("#conversation-view-menu").matches(":popover-open");
  })()`);
  assert(await chooseHistoryView("workspace"));
  assert(await contents.executeJavaScript(`(() => {
    const buttons = [...document.querySelectorAll(".conversation-history-group button")];
    const rows = [...document.querySelectorAll(".conversation-history-group-rows")];
    if (buttons.length < 2 || !rows.every(group => group.hidden)) return false;
    buttons[0].click();
    const groups = document.querySelectorAll(".conversation-history-group-rows");
    const opened = !groups[0].hidden && groups[1].hidden;
    document.querySelector(".conversation-history-group button").click();
    return opened && [...document.querySelectorAll(".conversation-history-group-rows")].every(group => group.hidden);
  })()`));
  assert(await chooseHistoryView("list"));
  console.log("[pixel] Recent and workspace folding verified");
  await send("Fixture file attachments", true);
  await reply("Fixture file attachments [fixture-standard]");
  console.log("[pixel] ACP accepted local PNG, TXT and PDF attachments");
  await send("Fixture code copy");
  await reply("second block");
  const reduceTransparency = await contents.executeJavaScript(
    `matchMedia("(prefers-reduced-transparency: reduce)").matches`,
  );
  await verifyColors(contents, {
    light: [
      [".conversation-history", "backgroundColor", reduceTransparency ? "rgb(245, 249, 248)" : "rgba(0, 0, 0, 0)"],
      [".conversation-history", "backgroundImage", reduceTransparency ? "none" :
        "linear-gradient(90deg, color(srgb 0.960784 0.976471 0.972549 / 0.16), color(srgb 0.960784 0.976471 0.972549 / 0.62) 55%, color(srgb 1 1 1 / 0.94))"],
      [".workspace-shell", "backgroundImage", "none"],
      [".conversation-history", "borderInlineEndColor", "rgb(219, 229, 227)"],
      [".conversation-history nav > a.active", "backgroundColor", reduceTransparency ? "rgb(225, 242, 239)" : "color(srgb 0.882353 0.94902 0.937255 / 0.58)"],
      [".conversation-history nav > a.active", "borderInlineStartColor", "rgb(0, 114, 109)", "::before"],
      [".workspace-rail a[aria-current=page]", "backgroundColor", reduceTransparency ? "rgb(225, 242, 239)" : "color(srgb 0.882353 0.94902 0.937255 / 0.58)"],
    ],
    dark: [
      [".conversation-history", "backgroundColor", reduceTransparency ? "rgb(32, 49, 46)" : "rgba(0, 0, 0, 0)"],
      [".conversation-history", "backgroundImage", reduceTransparency ? "none" :
        "linear-gradient(90deg, color(srgb 0.12549 0.192157 0.180392 / 0.16), color(srgb 0.12549 0.192157 0.180392 / 0.62) 55%, color(srgb 0.0666667 0.105882 0.0980392 / 0.94))"],
      [".workspace-shell", "backgroundImage", "none"],
      [".conversation-history", "borderInlineEndColor", "rgba(255, 255, 255, 0.09)"],
      [".conversation-history nav > a.active", "backgroundColor", reduceTransparency ? "rgb(36, 69, 65)" : "color(srgb 0.466667 0.839216 0.792157 / 0.14)"],
      [".conversation-history nav > a.active", "borderInlineStartColor", "rgb(0, 114, 109)", "::before"],
      [".workspace-rail a[aria-current=page]", "backgroundColor", reduceTransparency ? "rgb(36, 69, 65)" : "color(srgb 0.466667 0.839216 0.792157 / 0.14)"],
    ],
  });
  console.log("[pixel] Sidebar surfaces and selection verified in both themes");
  await verifyColors(contents, {
    light: [
      [".conversation-room", "backgroundColor", "rgb(255, 255, 255)"],
      [".conversation-code pre", "backgroundColor", "rgb(245, 249, 248)"],
      ['[data-author="user"] .conversation-message-main', "backgroundColor", "rgb(225, 242, 239)"],
      ['[data-author="assistant"] .conversation-message-main', "backgroundColor", "rgba(0, 0, 0, 0)"],
    ],
    dark: [
      [".conversation-room", "backgroundColor", "rgb(17, 27, 25)"],
      [".conversation-code pre", "backgroundColor", "rgb(32, 49, 46)"],
      [".conversation-code pre", "color", "rgb(255, 255, 255)"],
      ['[data-author="user"] .conversation-message-main', "backgroundColor", "rgb(36, 69, 65)"],
      ['[data-author="assistant"] .conversation-message-main', "backgroundColor", "rgba(0, 0, 0, 0)"],
    ],
  });
  assert(await contents.executeJavaScript(`(() => {
    const feed = document.querySelector(".conversation-feed");
    const reply = feed.querySelector('[data-author="assistant"] .conversation-message-main').getBoundingClientRect();
    const prompt = feed.querySelector('[data-author="user"] .conversation-message-main').getBoundingClientRect();
    const promptRow = feed.querySelector('[data-author="user"]').getBoundingClientRect();
    const copy = feed.querySelector(".conversation-copy").getBoundingClientRect();
    const padding = parseFloat(getComputedStyle(feed).paddingLeft);
    return promptRow.width > prompt.width && Math.abs(prompt.right - promptRow.right) < 1 &&
      copy.left > reply.right && copy.width > 0 &&
      Math.abs(reply.left - feed.getBoundingClientRect().left - padding) < 1;
  })()`), "user bubbles align right, replies align left and copy sits beside the reply");
  const writeText = clipboard.writeText;
  const copied = [];
  try {
    clipboard.writeText = (text) => copied.push(text);
    for (const [index, code] of [
      'open -n "$HOME/Downloads/Siada.app"\n  printf \'%s\\n\' \'中文 <>&\'',
      "second block",
    ].entries()) {
      const button = `document.querySelectorAll('[data-action="ac-copy-code"]')[${index}]`;
      await contents.executeJavaScript(`${button}.click()`);
      await waitFor(() => contents.executeJavaScript(`${button}.textContent === '已复制'`), "copy confirmation");
      assert.equal(copied[index], code);
    }
    const replyCopy = `document.querySelector('[data-author="assistant"] .conversation-copy')`;
    await contents.executeJavaScript(`${replyCopy}.click()`);
    await waitFor(() => contents.executeJavaScript(`${replyCopy}.title === '已复制'`), "reply copy confirmation");
    assert.equal(copied.at(-1), "Fixture intermediate response");
  } finally {
    clipboard.writeText = writeText;
  }
  await contents.executeJavaScript(`document.querySelector("#conversation-feed").scrollTop = 0`);
  await waitFor(() => contents.executeJavaScript(
    `!document.querySelector(".conversation-feed-region").hasAttribute("data-scrolled") &&
      getComputedStyle(document.querySelector(".conversation-room-header")).backdropFilter === "none"`,
  ), "clear conversation header at the top");
  await contents.executeJavaScript(`document.querySelector("#conversation-feed").scrollTop = 55`);
  await waitFor(() => contents.executeJavaScript(`(() => {
    const region = document.querySelector(".conversation-feed-region");
    if (!region.hasAttribute("data-scrolled")) return false;
    const header = document.querySelector(".conversation-room-header");
    const fade = getComputedStyle(region, "::before");
    if (matchMedia("(prefers-reduced-transparency: reduce), (forced-colors: active)").matches) {
      return fade.content === "none" && getComputedStyle(header).backdropFilter === "none";
    }
    const button = header.querySelector(".conversation-fullscreen-toggle");
    const bounds = button.getBoundingClientRect();
    const fadeTop = region.getBoundingClientRect().top + parseFloat(fade.insetBlockStart);
    return getComputedStyle(header).backdropFilter === "none" &&
      fade.backdropFilter === "none" && fade.blockSize === "40px" &&
      Math.abs(fadeTop - header.getBoundingClientRect().bottom + 8) < 1 &&
      fade.maskImage.startsWith("linear-gradient(") && fade.pointerEvents === "none" &&
      button.contains(document.elementFromPoint(bounds.x + bounds.width / 2, bounds.y + bounds.height / 2));
  })()`), "compact header fade while scrolling");
  console.log("[pixel] Compact conversation header fade verified");
  await writeFile(path.join(captureTo, "conversation-header-scrolled.png"), (await contents.capturePage()).toPNG());
  await contents.executeJavaScript(`document.querySelector("#conversation-feed").scrollTop = 0`);
  await waitFor(() => click(contents, "跳到最新消息"), "jump to newest message");
  assert(await contents.executeJavaScript(`document.querySelector(".conversation-scroll-end").hidden`));
  await send("Fixture consent");
  const permission = () => contents.executeJavaScript(
    `!!document.querySelector(".conversation-permission button") && !!document.querySelector(".conversation-plan")`,
  );
  await waitFor(permission, "permission request");
  const loaded = once(contents, "did-finish-load", { signal: AbortSignal.timeout(15000) });
  contents.reload();
  await loaded;
  window.focus();
  await waitFor(permission, "permission request after reload");
  console.log("[pixel] Restored the pending ACP permission after a renderer reload");
  assert(await click(contents, "允许本次"));
  await reply("Fixture consent confirmed");

  await waitFor(() => contents.executeJavaScript(
    `document.querySelector(".conversation-mic")?.disabled === false &&
      document.querySelector("[data-draft-send]")?.hidden`,
  ), "idle microphone and hidden send button");
  await writeFile(path.join(captureTo, "composer-idle.png"), (await contents.capturePage()).toPNG());
  await enterDraft("Fixture silence");
  await waitFor(() => contents.executeJavaScript(
    `document.querySelector("[data-draft-send]")?.getClientRects().length > 0`,
  ), "send button appears with a draft");
  await writeFile(path.join(captureTo, "composer-draft.png"), (await contents.capturePage()).toPNG());
  contents.sendInputEvent({ type: "keyDown", keyCode: "Enter" });
  contents.sendInputEvent({ type: "keyUp", keyCode: "Enter" });
  const stopSelector = '[aria-label="停止生成"]';
  await waitFor(() => contents.executeJavaScript(
    `!!document.querySelector(${JSON.stringify(stopSelector)} + ":enabled") &&
      !document.querySelector("#talk-input").value && document.querySelector("[data-draft-send]").hidden`,
  ), "active turn replaces send with stop");
  await waitFor(() => contents.executeJavaScript(`(() => {
    const waiting = document.querySelector("#conversation-feed > .conversation-waiting:last-child");
    const label = waiting?.querySelector(".sr-only");
    return label?.textContent === "Siada 正在处理" && getComputedStyle(label).position === "absolute" &&
      waiting.querySelectorAll(".conversation-waiting-dots > span").length === 3;
  })()`), "only the waiting dots are visible after the latest message");
  await writeFile(path.join(captureTo, "conversation-waiting.png"), (await contents.capturePage()).toPNG());
  await enterDraft("Queued first");
  assert(await contents.executeJavaScript(
    `document.querySelector(${JSON.stringify(stopSelector)}).hidden &&
      !document.querySelector("[data-draft-send]").hidden`,
  ), "draft replaces stop with send during generation");
  contents.sendInputEvent({ type: "keyDown", keyCode: "Enter" });
  contents.sendInputEvent({ type: "keyUp", keyCode: "Enter" });
  await enterDraft("Queued second");
  assert(await click(contents, "排队发送"));
  await enterDraft("Remove this");
  assert(await click(contents, "排队发送"));
  await waitFor(() => contents.executeJavaScript(
    `document.querySelectorAll(".conversation-queue li").length === 3`,
  ), "three messages shown in queue");
  await contents.executeJavaScript(`document.querySelectorAll('[data-action="ac-remove-queued"]')[2].click()`);
  await enterDraft(" ");
  await writeFile(path.join(captureTo, "composer-queued.png"), (await contents.capturePage()).toPNG());
  assert(await click(contents, "停止生成"));
  await enterDraft("Queued second");
  await reply("Queued first");
  await reply("Queued second");
  assert(await contents.executeJavaScript(`(() => {
    const messages = [...document.querySelectorAll('[data-author="user"]')].map((row) => row.innerText);
    return messages.indexOf("Queued first") < messages.indexOf("Queued second") &&
      !messages.includes("Remove this") && !document.querySelector(".conversation-queue") &&
      document.querySelector("#talk-input").value === "Queued second";
  })()`), "stop releases the queue in order and preserves even an identical draft");
  await enterDraft("");
  console.log("[pixel] Composer microphone, draft, stop, and FIFO queue verified");

  await waitFor(() => contents.executeJavaScript(`(() => {
    const rail = document.querySelector(".workspace-rail").getBoundingClientRect();
    const history = document.querySelector(".conversation-history").getBoundingClientRect();
    const room = document.querySelector(".conversation-room").getBoundingClientRect();
    return history.width >= 176 && Math.abs(rail.right - history.left) < 1 &&
      Math.abs(history.right - room.left) < 1;
  })()`), "history column beside the main navigation");
  assert(await click(contents, "折叠会话栏"));
  assert(await contents.executeJavaScript(
    `document.querySelector(".conversation-history").hidden &&
      !!document.querySelector(".workspace-rail").getClientRects().length`,
  ));
  assert(await click(contents, "展开会话栏"));
  await waitFor(() => contents.executeJavaScript(
    `!!document.querySelector('.conversation-history nav [aria-current="page"]')`,
  ), "active session in history");
  assert(await contents.executeJavaScript(
    `document.activeElement.matches(".conversation-search-trigger") &&
      !!document.querySelector(".conversation-refresh-trigger")`,
  ));
  const historyText = () => contents.executeJavaScript(`document.querySelector(".conversation-history nav").innerText`);
  assert.match(await historyText(), /Fixture history/);
  assert.match(await historyText(), /Fixture CLI/);
  assert.doesNotMatch(await historyText(), /Fixture (Lark|empty)/);
  const viewPoint = await contents.executeJavaScript(`(() => {
    const trigger = document.querySelector(".conversation-view-trigger");
    const box = trigger.getBoundingClientRect();
    return { x: Math.round(box.x + box.width / 2), y: Math.round(box.y + box.height / 2) };
  })()`);
  contents.sendInputEvent({ type: "mouseDown", button: "left", clickCount: 1, ...viewPoint });
  contents.sendInputEvent({ type: "mouseUp", button: "left", clickCount: 1, ...viewPoint });
  await waitFor(() => contents.executeJavaScript(`(() => {
    const menu = document.querySelector("#conversation-view-menu");
    return menu.matches(":popover-open") &&
      [...menu.querySelectorAll(".conversation-view-label")].map(element => element.textContent).join("/") ===
        "分组方式/排序方式/来源";
  })()`), "three conversation view option groups");
  await writeFile(path.join(captureTo, "conversation-view-options.png"), (await contents.capturePage()).toPNG());
  const workspaceGroups = await contents.executeJavaScript(`(() => {
    document.querySelector('#conversation-view-menu [data-value="workspace"]').click();
    return [...document.querySelectorAll(".conversation-history-group")].map(group => ({
      collapsed: group.querySelector("button").getAttribute("aria-expanded") === "false" &&
        group.querySelector(".conversation-history-group-rows").hidden,
      titles: [...group.querySelectorAll("a strong")].map(row => row.textContent),
    }));
  })()`);
  await writeFile(path.join(captureTo, "conversation-workspace-groups.png"), (await contents.capturePage()).toPNG());
  assert(workspaceGroups.every(group => group.collapsed));
  const cliGroup = workspaceGroups.find(group => group.titles.includes("Fixture CLI"));
  const historyGroup = workspaceGroups.find(group => group.titles.includes("Fixture history"));
  assert(cliGroup && historyGroup && cliGroup !== historyGroup, "fixture sessions appear in distinct workspaces");
  assert(await chooseHistoryView("cli"));
  await contents.executeJavaScript(`document.querySelector(".conversation-history-group button").click()`);
  assert.match(await historyText(), /Fixture CLI/);
  assert.doesNotMatch(await historyText(), /Fixture (history|Lark|empty)/);
  assert(await chooseHistoryView("desktop"));
  assert(await contents.executeJavaScript(`(() => {
    const selector = ".conversation-refresh-trigger";
    document.querySelector(selector).click();
    const refresh = document.querySelector(selector);
    const arrowMoves = refresh.querySelector(".conversation-refresh-arrow").getAnimations().length === 1;
    return refresh.getAttribute("aria-busy") === "true" &&
      arrowMoves === matchMedia("(prefers-reduced-motion: no-preference)").matches;
  })()`), "refresh starts and respects reduced motion");
  await waitFor(() => contents.executeJavaScript(`
    !document.querySelector(".conversation-refresh-trigger").hasAttribute("aria-busy")
  `), "history refresh completes");
  const savedId = () => contents.executeJavaScript(
    `JSON.parse(localStorage.getItem("siada:acp-client")).activeId`,
  );
  // The landing route #talk has no session ID to restore on back navigation.
  await contents.executeJavaScript(`document.querySelector('a[href="#talk/fixture-scroll-00"]').click()`);
  await waitFor(async () => (await savedId()) === "fixture-scroll-00", "first explicit session visit");
  await reply("Restored fixture answer");
  await contents.executeJavaScript(`(() => {
    document.querySelector(".conversation-search-trigger").click();
    const search = document.querySelector(".conversation-session-search");
    if (document.activeElement !== search) throw new Error("Session search did not receive focus");
    Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, "value").set.call(search, "Fixture history");
    search.dispatchEvent(new Event("input", { bubbles: true }));
  })()`);
  await waitFor(() => contents.executeJavaScript(
    `document.querySelectorAll(".conversation-history nav a").length === 1`,
  ), "filtered session history");
  contents.sendInputEvent({ type: "keyDown", keyCode: "Down" });
  contents.sendInputEvent({ type: "keyUp", keyCode: "Down" });
  await waitFor(() => contents.executeJavaScript(`document.activeElement.matches(".conversation-history nav a")`),
    "keyboard selection of a session");
  await contents.executeJavaScript(`document.activeElement.click()`);
  await waitFor(async () => (await savedId()) === "fixture-history", "filtered session selected");
  await reply("Restored fixture answer");
  assert(await contents.executeJavaScript(`document.body.innerText.includes("Restored fixture question")`));

  const activeId = await savedId();
  await waitFor(() => click(contents, "返回上一处"), "back through visited conversations");
  await waitFor(async () => (await savedId()) === "fixture-scroll-00", "previous conversation selected");
  await waitFor(() => click(contents, "前往下一处"), "forward through visited conversations");
  await waitFor(async () => (await savedId()) === activeId, "next conversation selected");
  await reply("Restored fixture answer");
  assert.equal(await savedId(), activeId);
  console.log("[pixel] Recent conversations verified source filtering, sidebar collapse, and visit navigation");
  const reloaded = once(contents, "did-finish-load", { signal: AbortSignal.timeout(15000) });
  contents.reload();
  await reloaded;
  window.focus();
  await reply("Restored fixture answer");
  await send("Reload follow-up");
  await reply("Reload follow-up [fixture-standard]");
  assert.equal(await savedId(), activeId);
  await chooseHistoryView("cli");
  assert(await click(contents, "折叠会话栏"));
  assert(await click(contents, "新对话"));
  await waitFor(async () => (await savedId()) !== activeId, "new conversation selected");
  assert(await click(contents, "展开会话栏"));
  assert.match(await historyText(), /Fixture CLI/);
  assert.doesNotMatch(await historyText(), /Fixture history/);

  window.setSize(822, 560);
  const openWorkspacePicker = () => contents.executeJavaScript(`(() => {
    const trigger = document.querySelector(".conversation-workspace-trigger");
    if (!trigger?.getClientRects().length || trigger.disabled) return false;
    trigger.click();
    return document.querySelector("#conversation-workspace-picker").matches(":popover-open");
  })()`);
  await waitFor(openWorkspacePicker, "workspace picker");
  assert(await contents.executeJavaScript(`(() => {
    const picker = document.querySelector("#conversation-workspace-picker");
    const trigger = picker.previousElementSibling.getBoundingClientRect();
    const menu = picker.getBoundingClientRect();
    const composer = document.querySelector(".conversation-composer").getBoundingClientRect();
    return !document.querySelector(".conversation-status-workspace") &&
      picker.contains(document.activeElement) && Math.abs(menu.left - trigger.left) < 1 &&
      menu.top >= 0 && menu.right <= innerWidth && menu.bottom <= trigger.top && trigger.bottom < composer.top;
  })()`), "workspace picker aligns above the composer at minimum window size");
  await writeFile(path.join(captureTo, "conversation-workspace-picker.png"), (await contents.capturePage()).toPNG());
  const searchedWorkspace = await contents.executeJavaScript(`(() => {
    const picker = document.querySelector("#conversation-workspace-picker");
    const current = picker.querySelector('[aria-pressed="true"]');
    const other = [...picker.querySelectorAll('[data-workspace]')].find((button) => button !== current);
    const field = picker.querySelector("input");
    field.value = current.dataset.workspace;
    field.dispatchEvent(new Event("input", { bubbles: true }));
    const matches = picker.querySelectorAll("li:not([hidden])").length;
    field.value = "";
    field.dispatchEvent(new Event("input", { bubbles: true }));
    return { matches, cwd: other.dataset.workspace };
  })()`);
  assert.equal(searchedWorkspace.matches, 1, "workspace search filters by full directory path");
  const cliWorkspace = searchedWorkspace.cwd;
  const initialId = await savedId();
  await contents.executeJavaScript(`(() => {
    const picker = document.querySelector("#conversation-workspace-picker");
    [...picker.querySelectorAll("[data-workspace]")]
      .find((button) => button.dataset.workspace === ${JSON.stringify(cliWorkspace)}).click();
  })()`);
  const draftWorkspace = () => contents.executeJavaScript(`document.querySelector(".conversation-workspace-trigger")?.title`);
  await waitFor(async () => (await savedId()) !== initialId && (await draftWorkspace()) === cliWorkspace,
    "new ACP conversation in the searched workspace");

  const folder = path.join(captureTo, "Fixture local folder");
  await mkdir(folder, { recursive: true });
  const showOpenDialog = dialog.showOpenDialog;
  try {
    const beforeBrowse = await savedId();
    dialog.showOpenDialog = async (parent, options) => {
      assert.equal(parent, window);
      assert.deepEqual(options.properties, ["openDirectory"]);
      return { canceled: true, filePaths: [] };
    };
    await waitFor(openWorkspacePicker, "workspace picker before cancellation");
    assert(await click(contents, "选择文件夹…"));
    await waitFor(() => contents.executeJavaScript(
      `document.activeElement.matches(".conversation-workspace-trigger:enabled")`,
    ), "focus restored after cancelling the folder picker");
    assert.equal(await savedId(), beforeBrowse);
    assert.equal(await draftWorkspace(), cliWorkspace);

    assert(await contents.executeJavaScript(`(() => {
      const field = document.querySelector("#talk-input");
      field.value = "Unsent workspace draft";
      field.dispatchEvent(new Event("input", { bubbles: true }));
      return document.querySelector(".conversation-workspace-trigger").getClientRects().length > 0;
    })()`), "workspace picker stays visible while drafting the first message");
    dialog.showOpenDialog = async () => ({ canceled: false, filePaths: [folder] });
    await waitFor(openWorkspacePicker, "workspace picker before selecting a new folder");
    assert(await click(contents, "选择文件夹…"));
    await waitFor(async () => (await savedId()) !== beforeBrowse && (await draftWorkspace()) === folder,
      "new ACP conversation in the chosen local folder");
    assert.equal(await contents.executeJavaScript(`document.querySelector("#talk-input").value`), "Unsent workspace draft");
  } finally {
    dialog.showOpenDialog = showOpenDialog;
  }
  const draftStatusQuestion = (value) => contents.executeJavaScript(`(() => {
    const field = document.querySelector("#talk-input");
    field.focus();
    field.value = ${JSON.stringify(value)};
    field.dispatchEvent(new Event("input", { bubbles: true }));
  })()`);
  const pressEnter = () => {
    contents.sendInputEvent({ type: "keyDown", keyCode: "Enter" });
    contents.sendInputEvent({ type: "keyUp", keyCode: "Enter" });
  };
  await draftStatusQuestion("   ");
  pressEnter();
  assert(await contents.executeJavaScript(`document.querySelector(".conversation-workspace-trigger") &&
    !document.querySelector(".conversation-status-workspace") &&
    !document.querySelector('[data-author="user"]')`), "whitespace Enter leaves the workspace picker available");
  await draftStatusQuestion("Fixture conversation status");
  pressEnter();
  await waitFor(() => contents.executeJavaScript(`!document.querySelector(".conversation-workspace-trigger") &&
    document.querySelector(".conversation-status-workspace")?.title === ${JSON.stringify(folder)} &&
    document.querySelector('[data-author="user"]')?.textContent.includes("Fixture conversation status")`),
  "the selected workspace moves from the picker to the status bar after the first message");
  await reply("Fixture conversation status [fixture-standard]");
  await waitFor(() => contents.executeJavaScript(`(() => {
    const composer = document.querySelector(".conversation-composer");
    const footer = composer.nextElementSibling;
    const summary = [...footer.querySelectorAll(".conversation-status-trigger > span")];
    return footer.matches(".conversation-status-bar") &&
      !document.querySelector(".conversation-workspace-trigger") &&
      footer.getBoundingClientRect().top >= composer.getBoundingClientRect().bottom &&
      !footer.querySelector("#conversation-status-details").matches(":popover-open") &&
      ["Ctx 6%", "42 tok/s", "Bal 83.25%", "Hit 76%"]
        .every((label, index) => summary[index]?.innerText.trim() === label);
  })()`), "compact composer status after the first turn");
  await writeFile(path.join(captureTo, "conversation-status-bar.png"), (await contents.capturePage()).toPNG());
  assert(await click(contents, "查看会话用量详情，上下文已达自动压缩阈值的 6%，输出速度 42 tok/s，账户额度 83.25%，缓存命中率 76%"));
  assert(await contents.executeJavaScript(`(() => {
    const details = document.querySelector("#conversation-status-details:popover-open");
    if (!details) return false;
    const trigger = details.previousElementSibling.getBoundingClientRect();
    const panel = details.getBoundingClientRect();
    return panel.left >= 0 && panel.right <= innerWidth && panel.top >= 0 &&
      panel.bottom < trigger.top && Math.abs(panel.right - trigger.right) < 1 &&
      ["Ctx · 上下文占用 6%", "8.2K / 128K tok", "Bal · 账户剩余额度", "83.25%",
        "tok/s · 输出速度", "42 tok/s", "Hit · 缓存命中率", "76%", "380ms"]
        .every((label) => details.innerText.includes(label));
  })()`), "session metrics and their explanations open above the status trigger");
  await writeFile(path.join(captureTo, "conversation-status-details.png"), (await contents.capturePage()).toPNG());
  contents.sendInputEvent({ type: "keyDown", keyCode: "Escape" });
  contents.sendInputEvent({ type: "keyUp", keyCode: "Escape" });
  await waitFor(() => contents.executeJavaScript(`!document.querySelector("#conversation-status-details:popover-open")`),
    "Escape dismisses session metrics");
  console.log("[pixel] Workspace picker and composer status verified");
}

async function verifyJournal(window, captureTo) {
  const contents = window.webContents;
  await waitFor(() => click(contents, "随手记"), "Journal tab");
  const journal = contents;
  try {
    await waitFor(() => journal.executeJavaScript(
      `!!document.querySelector("[data-capture-editor]") && !!document.querySelector(".capture-markdown-tools")`,
    ), "Journal editor and toolbar");
  } catch (error) {
    const body = await journal.executeJavaScript("document.body.innerText.slice(0, 600)");
    throw new Error(`${error.message} in ${journal.getURL()}\n${body}`, { cause: error });
  }
  const journalURL = journal.getURL();
  const reload = Menu.getApplicationMenu().getMenuItemById("reload-main");
  assert(reload, "reload-main menu item");
  await journal.executeJavaScript("window.siadaReloadProbe = true");
  const reloaded = once(journal, "did-finish-load", { signal: AbortSignal.timeout(15000) });
  reload.click();
  await reloaded;
  assert.equal(journal.getURL(), journalURL);
  assert.equal(await journal.executeJavaScript("window.siadaReloadProbe === true"), false);
  await waitFor(() => journal.executeJavaScript('!!document.querySelector("[data-capture-editor]")'),
    "Journal editor after menu reload");
  await waitFor(() => journal.executeJavaScript(
    'document.querySelectorAll(".journal-card[data-entry-id]").length >= 3',
  ), "Journal cards after menu reload");
  assert(await journal.executeJavaScript(`(() => {
    const save = document.querySelector(".journal-composer-save");
    const mic = document.querySelector(".journal-composer-mic");
    return save?.hidden && mic?.getAttribute("aria-label") === "开始录音" && !mic.disabled;
  })()`), "An empty Journal draft shows its microphone");
  assert.match(await journal.executeJavaScript(
    `window.siadaDesktop.voiceInput("start").then(() => "", (error) => error.message)`,
  ), /当前环境无法启动语音录音/, "The Journal renderer reaches the native dictation controller");
  assert(await journal.executeJavaScript(`(() => {
    const editor = document.querySelector("[data-capture-editor]");
    const source = document.querySelector("#journal-capture");
    const radius = getComputedStyle(editor.closest(".journal-composer")).borderTopRightRadius;
    return [editor, source].every((field) =>
      getComputedStyle(field).borderTopRightRadius === radius &&
      getComputedStyle(field, "::-webkit-scrollbar").width === "6px" &&
      getComputedStyle(field, "::-webkit-scrollbar-thumb").backgroundClip === "content-box");
  })()`), "Journal editors share the inset scrollbar and follow the composer corners");
  const sidebars = [
    ["journal", "#journal-sidebar", ".journal-controls"],
    ["goals", "#directory-sidebar", ".fg-list-heading"],
    ["reviews", "#directory-sidebar", ".review-workspace-heading"],
    ["topics/tags", "#directory-sidebar", ".notebook-heading"],
    ["talk", "#conversation-sessions", ".conversation-room-header"],
  ];
  const sidebarLayout = ([route, aside, header]) => journal.executeJavaScript(`(() => {
    if (location.hash !== ${JSON.stringify(`#${route}`)}) return false;
    const rail = document.querySelector(${JSON.stringify(aside)})?.getBoundingClientRect();
    const titlebar = document.querySelector(${JSON.stringify(header)})?.getBoundingClientRect();
    return rail?.width && titlebar?.width && {
      sidebarWidth: rail.width, headerHeight: titlebar.height,
      gap: ${JSON.stringify(route)} === "journal" ? rail.left - titlebar.right : titlebar.left - rail.right,
      fitsWindow: document.documentElement.scrollWidth <= innerWidth + 1,
    };
  })()`);
  const originalSize = window.getContentSize();
  for (const width of [1280, 822]) {
    window.setContentSize(width, 720);
    for (const item of sidebars) {
      const [route, aside] = item;
      await journal.executeJavaScript(`location.hash = ${JSON.stringify(`#${route}`)}; void 0`);
      const toggle = `document.querySelector('[aria-controls="${aside.slice(1)}"]:not([aria-expanded="true"])')`;
      await waitFor(() => journal.executeJavaScript(`!!document.querySelector(${JSON.stringify(aside)})`), route);
      await journal.executeJavaScript(`${toggle}?.click()`);
      const layout = await waitFor(() => sidebarLayout(item), `${route} sidebar at ${width}px`);
      assert.equal(layout.sidebarWidth, 280, route);
      assert.equal(layout.headerHeight, 48, route);
      assert(layout.fitsWindow, route);
      if (width === 1280) assert(Math.abs(layout.gap) <= 1, route);
      await journal.executeJavaScript("new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(() => resolve())))");
      await writeFile(path.join(captureTo, `${route.split("/")[0]}-${width}.png`), (await journal.capturePage()).toPNG());
    }
  }
  window.setContentSize(...originalSize);
  await waitFor(() => click(contents, "随手记"), "return to Journal");
  const download = path.join(captureTo, "bot-document.txt");
  journal.session.once("will-download", (_event, item) => {
    if (item.getFilename() === path.basename(download)) item.setSavePath(download);
    else item.cancel();
  });
  const documentLink = `Array.from(document.querySelectorAll(".journal-card"))
    .find((card) => card.innerText.includes("bot-document.txt"))?.querySelector("a[download]")`;
  await waitFor(() => journal.executeJavaScript(`!!(${documentLink})`), "Journal file attachment");
  await journal.executeJavaScript(`(${documentLink}).click()`, true);
  await waitFor(() => readFile(download, "utf8").then((text) => text === "Original Feishu document").catch(() => false),
    "Journal file download");
  const note = "Shared Journal page fixture";
  await journal.executeJavaScript(`(() => {
    const field = document.querySelector("#journal-capture");
    field.value = ${JSON.stringify(note)};
    field.dispatchEvent(new Event("input", { bubbles: true }));
    if (field.form.querySelector(".journal-composer-save").hidden) throw new Error("Journal save button is hidden");
    field.form.requestSubmit();
  })()`, true);
  try {
    await waitFor(() => journal.executeJavaScript(
      `document.querySelector("#toast")?.textContent === "原话已保存。" &&
        document.querySelector("#journal-capture")?.value === "" &&
        document.querySelector(".journal-composer-save")?.hidden`,
    ), "Journal save through the local page service");
  } catch (error) {
    const state = await journal.executeJavaScript(`({
      draft: document.querySelector("#journal-capture")?.value,
      toast: document.querySelector("#toast")?.textContent,
    })`);
    throw new Error(`${error.message}: ${JSON.stringify(state)}`, { cause: error });
  }
  await waitFor(() => click(contents, "对话"), "conversation tab");
  await waitFor(() => contents.executeJavaScript(`!!document.querySelector("#talk-input") &&
    !document.querySelector("#journal-capture")`), "conversation in the same window");
  console.log("[pixel] Main window Journal editor and attachment download verified");
}

async function verifyNotch({
  window, saveNotchNote, showSiadaFromNote, notchBundle, modelDirectory,
  isolatedSession, origin, protectWindow,
}) {
  await waitFor(() => window.webContents.executeJavaScript(`!document.querySelector(".workspace-sign-in")`),
    "signed-in workspace before opening quick note");
  if (process.platform === "win32") {
    const { ipcMain, screen } = require("electron");
    const { createQuickNoteWindow } = require("./quick-note-window.cjs");
    let toggles = 0;
    const panel = createQuickNoteWindow({
      BrowserWindow,
      ipcMain,
      screen,
      isolatedSession,
      origin,
      userDataDir: path.join(modelDirectory, "quick-note-fixture"),
      saveNote: saveNotchNote,
      toggleDictation: () => ++toggles === 1,
      openSiada: showSiadaFromNote,
      protectWindow,
    });
    try {
      await panel.prepare();
      await panel.open();
      console.log("[pixel] Embedded NotchNotes opened from the Siada bundle");
      const noteWin = BrowserWindow.getAllWindows().find((c) => c.webContents.getURL() === panel.quickNoteURL);
      assert(noteWin, "Windows quick note window opened");
      assert.equal(await noteWin.webContents.executeJavaScript("window.siadaQuickNote.toggleDictation()"), true);
      assert.equal(await noteWin.webContents.executeJavaScript("window.siadaQuickNote.toggleDictation()"), false);
      assert.equal(toggles, 2);
      console.log("[pixel] NotchNotes dictation requests reached the desktop bridge");

      window.hide();
      assert.equal(window.isVisible(), false);
      assert.equal(await noteWin.webContents.executeJavaScript("window.siadaQuickNote.openMainWindow()"), true);
      assert.equal(window.isVisible(), true);
      console.log("[pixel] NotchNotes reopened the main Siada window");

      const note = "  NotchNotes fixture\n中文 🌿  ";
      const requestId = randomUUID();
      await noteWin.webContents.executeJavaScript(
        `window.siadaQuickNote.save(${JSON.stringify(requestId)}, ${JSON.stringify(note)})`,
      );
      console.log("[pixel] NotchNotes saved to Journal");
    } finally {
      panel.dispose();
    }
    return;
  }
  let toggles = 0;
  const bridge = await startNotchNote(saveNotchNote, () => ++toggles === 1, showSiadaFromNote);
  try {
    const requestCommand = (route, args = []) => promisify(execFile)("/usr/bin/curl", [
      "--disable", "--silent", "--fail", "--max-time", "15", "--noproxy", "*",
      "--unix-socket", bridge.socketPath, "--request", "POST", ...args, `http://localhost/${route}`,
    ]);
    await assert.rejects(requestCommand("dictation", ["--data-binary", "unexpected body"]));
    assert.equal(toggles, 0);
    assert.equal((await requestCommand("dictation")).stdout, "accepted");
    await assert.rejects(requestCommand("dictation"));
    assert.equal(toggles, 2);
    console.log("[pixel] NotchNotes dictation requests reached the desktop bridge");

    window.hide();
    assert.equal(window.isVisible(), false);
    assert.equal((await requestCommand("open-app")).stdout, "accepted");
    assert.equal(window.isVisible(), true);
    console.log("[pixel] NotchNotes reopened the main Siada window");

    const panel = createNotchPanel(notchBundle, bridge.socketPath, path.join(modelDirectory, "notch-fixture"));
    await panel.prepare();
    await panel.open();
    console.log("[pixel] Embedded NotchNotes opened from the Siada bundle");
    const note = "  NotchNotes fixture\n中文 🌿  ";
    const requestId = randomUUID();
    const request = () => promisify(execFile)("/usr/bin/curl", [
      "--disable", "--silent", "--fail", "--max-time", "15", "--noproxy", "*", "--unix-socket", bridge.socketPath,
      "--header", "Content-Type: text/plain; charset=utf-8", "--header", `X-Siada-Request-Id: ${requestId}`,
      "--data-binary", note, "http://localhost/note",
    ]);
    assert.deepEqual((await Promise.all([request(), request()])).map(({ stdout }) => stdout), ["saved", "saved"]);
    console.log("[pixel] NotchNotes saved to Journal");
  } finally {
    await bridge.close();
  }
}

async function verifyDictationSettings(window, captureTo) {
  assert(await click(window.webContents, "更多"));
  assert(await click(window.webContents, "设置"));
  const settings = await waitFor(() => BrowserWindow.getAllWindows().find((candidate) =>
    candidate.isVisible() && candidate.webContents.getURL() === "siada-pixel://demo/settings.html"), "settings window");
  const { webContents } = settings;
  await waitFor(() => click(webContents, "语音转录"), "dictation settings");
  const read = (expression) => webContents.executeJavaScript(expression);
  const polish = `document.getElementById("settings-dictation-polish")`;
  const config = path.join(captureTo, "profile", "dictation.json");
  assert(await read(`${polish}.checked === false && ${polish}.labels[0].textContent === "转录润色"`));
  for (const enabled of [true, false]) {
    await read(`${polish}.focus()`);
    webContents.sendInputEvent({ type: "keyDown", keyCode: "Space" });
    webContents.sendInputEvent({ type: "keyUp", keyCode: "Space" });
    const status = enabled ? "已开启转录润色。" : "已关闭转录润色。";
    await waitFor(() => read(`${polish}.checked === ${enabled} &&
      document.querySelector("#settings-status").textContent === ${JSON.stringify(status)}`), status);
    assert.equal(JSON.parse(await readFile(config, "utf8")).polishEnabled, enabled);
  }
  settings.close();
  console.log("Desktop dictation polish settings verified");
}

async function verifyDesktop(options) {
  const { window, captureTo, fixtureOrigin } = options;
  assert.deepEqual(BrowserWindow.getAllWindows(), [window]);
  assert(Menu.getApplicationMenu().getMenuItemById("notch-note"));
  assert(!Menu.getApplicationMenu().items.some(({ submenu }) =>
    submenu?.items.some(({ label }) => /Sidebar/.test(label))));
  await mkdir(captureTo, { recursive: true });
  await waitFor(() => window.webContents.executeJavaScript(
    `location.origin === ${JSON.stringify(fixtureOrigin)} &&
      document.querySelectorAll('.main-nav .siada-journal-nav-secondary').length === 3`,
  ), "shared main window");
  if (process.argv.includes("--verify-dictation-settings")) {
    await verifyDictationSettings(window, captureTo);
    return;
  }
  if (process.argv.includes("--verify-local")) await verifyLocalWorkspace(window.webContents);
  const readNav = (level) => window.webContents.executeJavaScript(`Array.from(
    document.querySelectorAll('.main-nav .siada-journal-nav-${level}'),
    (row) => [row.textContent.trim(), getComputedStyle(row).paddingInlineStart],
  )`);
  assert.deepEqual(await readNav("primary"), [["对话", "5px"], ["随手记", "5px"]]);
  assert.deepEqual(await readNav("secondary"), [["目标", "26px"], ["回顾", "26px"], ["笔记本", "26px"]]);
  assert(await click(window.webContents, "收起随手记导航"));
  assert(await window.webContents.executeJavaScript(`document.querySelector("#journal-nav-children").hidden`));
  assert(await click(window.webContents, "展开随手记导航"));
  assert(await window.webContents.executeJavaScript(`!document.querySelector("#journal-nav-children").hidden`));
  const reduceTransparency = await window.webContents.executeJavaScript(
    `matchMedia("(prefers-reduced-transparency: reduce)").matches`,
  );
  await verifyColors(window.webContents, {
    light: [
      ...(process.platform === "darwin" ? [
        ["html", "backgroundColor", "rgba(0, 0, 0, 0)"],
        ["body", "backgroundColor", "rgba(0, 0, 0, 0)"],
      ] : []),
      [".journal-home > .journal-grid", "backgroundColor", "rgb(255, 255, 255)"],
      ...(process.platform === "darwin" ? [
        [".workspace-rail", "backgroundColor", reduceTransparency ? "rgb(245, 249, 248)" : "color(srgb 0.960784 0.976471 0.972549 / 0.16)"],
      ] : []),
      [".workspace-rail", "backgroundImage", "none"],
      [".workspace-rail .siada-journal-nav-row", "color", "rgb(69, 87, 84)"],
    ],
    dark: [
      [".journal-home > .journal-grid", "backgroundColor", "rgb(17, 27, 25)"],
      ...(process.platform === "darwin" ? [
        [".workspace-rail", "backgroundColor", reduceTransparency ? "rgb(32, 49, 46)" : "color(srgb 0.12549 0.192157 0.180392 / 0.16)"],
      ] : []),
      [".workspace-rail", "backgroundImage", "none"],
      [".workspace-rail .siada-journal-nav-row", "color", "rgb(218, 230, 228)"],
    ],
  });
  if (process.argv.includes("--verify-settings")) await verifySettings(window, captureTo);
  if (process.argv.includes("--verify-settings-old-cli")) await verifySettings(window, captureTo, true);
  await writeFile(path.join(captureTo, "home.png"), (await window.webContents.capturePage()).toPNG());
  if (process.argv.includes("--verify-journal")) {
    await verifyJournal(window, captureTo);
    if (process.platform === "darwin") {
      const tasksMenu = Menu.getApplicationMenu().items.flatMap((item) => item.submenu?.items ?? [])
        .find(({ label }) => label === "Siada 任务进度");
      assert(tasksMenu);
      tasksMenu.click();
      const tasksWindow = await waitFor(() => BrowserWindow.getAllWindows().find((candidate) =>
        candidate !== window && candidate.isVisible() &&
          candidate.webContents.getURL() === "siada-pixel://demo/task-progress.html"), "native task progress window");
      assert(await tasksWindow.webContents.executeJavaScript(
        `(async () => !!document.querySelector("#tasks") && Array.isArray(await window.pixelTasks.list()))()`,
      ));
      tasksWindow.destroy();
    }
  }
  if (process.argv.includes("--verify-notch-note")) await verifyNotch(options);
  if (process.argv.includes("--verify-acp") || process.argv.includes("--verify-model")) await verifyAcp(window, captureTo);
}

module.exports = { verifyDesktop };