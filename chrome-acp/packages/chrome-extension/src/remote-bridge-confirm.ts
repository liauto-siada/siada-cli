const params = new URLSearchParams(window.location.search);
const approvalId = params.get("id") || "";

const originEl = document.getElementById("origin-text");
const serverEl = document.getElementById("server-text");
const contentEl = document.getElementById("content");
const errorEl = document.getElementById("error-box");
const denyBtn = document.getElementById("deny-btn") as HTMLButtonElement | null;
const allowBtn = document.getElementById("allow-btn") as HTMLButtonElement | null;

function showError(msg: string): void {
  if (contentEl) contentEl.style.display = "none";
  if (errorEl) {
    errorEl.textContent = msg;
    errorEl.style.display = "block";
  }
}

async function submitDecision(approved: boolean): Promise<void> {
  if (denyBtn) denyBtn.disabled = true;
  if (allowBtn) allowBtn.disabled = true;
  try {
    await chrome.runtime.sendMessage({
      type: "remote_bridge_approval_decision",
      approvalId,
      approved,
    });
  } finally {
    window.close();
  }
}

async function init(): Promise<void> {
  if (!approvalId) {
    showError("无效的授权请求，请关闭窗口后重试。");
    return;
  }
  const resp = (await chrome.runtime.sendMessage({
    type: "remote_bridge_approval_get",
    approvalId,
  })) as { ok?: boolean; origin?: string; serverUrl?: string; error?: string } | undefined;

  if (!resp?.ok || !resp.origin || !resp.serverUrl) {
    showError(resp?.error || "授权请求已过期或不存在，请重新发起连接。");
    return;
  }

  if (originEl) originEl.textContent = resp.origin;
  if (serverEl) serverEl.textContent = resp.serverUrl;

  denyBtn?.addEventListener("click", () => void submitDecision(false));
  allowBtn?.addEventListener("click", () => void submitDecision(true));
}

void init();
