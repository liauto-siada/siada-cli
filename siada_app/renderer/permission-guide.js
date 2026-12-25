const api = window.siadaPermissionGuide;
const element = (id) => document.getElementById(id);
let permissions = { accessibility: false, microphone: "not-determined", mode: "setup", shortcut: "Fn" };
let skippedAccessibility = false;
let busy = false;

function render() {
  const microphoneOnly = permissions.mode === "microphone";
  const accessibilityDone = permissions.accessibility || skippedAccessibility || microphoneOnly;
  const microphoneDone = permissions.microphone === "granted";
  const ready = accessibilityDone && microphoneDone;
  element("accessibility-card").hidden = microphoneOnly;
  element("accessibility-detail").hidden = accessibilityDone;
  element("accessibility-check").hidden = !permissions.accessibility;
  element("accessibility-skipped").hidden = !skippedAccessibility || permissions.accessibility;
  element("microphone-detail").hidden = !accessibilityDone || microphoneDone;
  element("microphone-check").hidden = !microphoneDone;
  element("accessibility-preview").hidden = accessibilityDone;
  element("microphone-preview").hidden = !accessibilityDone || ready;
  element("ready-preview").hidden = !ready;
  element("continue").hidden = !ready;
  element("progress").style.width = ready ? "100%" : "50%";
  element("permissions-step").classList.toggle("current", !ready);
  element("ready-step").classList.toggle("current", ready);
  element(ready ? "ready-step" : "permissions-step").setAttribute("aria-current", "step");
  element(ready ? "permissions-step" : "ready-step").removeAttribute("aria-current");
  element("guide-title").textContent = microphoneOnly ? "让 Siada 听见您的声音" : "在您的计算机上设置 Siada";
  element("guide-intro").textContent = microphoneOnly ? "开启麦克风，即可开始这次语音输入。" : "让说出的话，出现在您想输入的地方。";
  element("accessibility-description").textContent = permissions.shortcut === "Fn"
    ? "开启辅助功能后，转录文字可自动写入当前输入框，并支持 Fn 快捷键。"
    : "开启辅助功能后，转录文字可自动写入当前输入框。";
  const denied = permissions.microphone === "denied";
  const restricted = permissions.microphone === "restricted";
  element("allow-microphone").textContent = denied ? "打开系统设置" : "允许";
  element("microphone-description").textContent = restricted ? "此 Mac 限制了麦克风访问，请联系管理员调整权限。"
    : denied ? "请在「隐私与安全性 → 麦克风」中开启 Siada，然后退出并重新打开应用。" : "Siada 仅在您主动开始录音时访问麦克风。";
  for (const button of document.querySelectorAll("button")) button.disabled = busy;
  if (restricted) element("allow-microphone").disabled = true;
  const shortcutAvailable = permissions.shortcut !== "Fn" || permissions.accessibility;
  element("shortcut-preview").hidden = element("shortcut-description").hidden = !shortcutAvailable;
  element("shortcut-preview").textContent = permissions.shortcut;
  element("shortcut-description").textContent = `也可以轻按 ${permissions.shortcut}，开始或结束录音。`;
}

async function perform(action) {
  if (busy) return;
  busy = true;
  element("guide-status").textContent = "";
  element("guide-status").removeAttribute("data-error");
  render();
  try {
    const status = await action();
    if (status) permissions = { ...permissions, ...status };
  } catch (error) {
    element("guide-status").textContent = error.message || "权限申请失败，请重试。";
    element("guide-status").setAttribute("data-error", "");
  } finally {
    busy = false;
    render();
  }
}

element("allow-accessibility").addEventListener("click", () => void perform(async () => {
  const status = await api.allowAccessibility();
  if (status && !status.accessibility) skippedAccessibility = true;
  return status;
}));
element("skip-accessibility").addEventListener("click", () => {
  skippedAccessibility = true;
  render();
  element("allow-microphone").focus();
});
element("allow-microphone").addEventListener("click", () => void perform(api.allowMicrophone));
element("skip-microphone").addEventListener("click", () => void perform(api.close));
element("continue").addEventListener("click", () => void perform(api.finish));
window.addEventListener("focus", () => void perform(api.status));
window.addEventListener("keydown", (event) => { if (event.key === "Escape" && !busy) void perform(api.close); });
void perform(api.status);
