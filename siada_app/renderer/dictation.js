import { createAsrStream, createDemoAsrStream } from "./asr-stream.js";
import { createWaveform } from "./dictation-waveform.js";
import { dshIcon } from "./assets/dsh-icons.js";

const backend = document.querySelector("#backend");
const status = document.querySelector("#status");
const liveCaption = document.querySelector("#live-caption");
const record = document.querySelector("#record");
const cancel = document.querySelector("#cancel");
const transcript = document.querySelector("#transcript");
const copy = document.querySelector("#copy");
const saveNoteButton = document.querySelector("#save-note");
const dockStack = document.querySelector("#dock-stack");
const dockSurface = document.querySelector(".dock-surface");
const dockTrigger = document.querySelector("#dock-trigger");
const dockHandle = document.querySelector("#dock-handle");
const dockNoteTrigger = document.querySelector("#dock-note-trigger");
const skydiveTrigger = document.querySelector("#skydive-trigger");
cancel.insertAdjacentHTML("afterbegin", dshIcon("close-outline"));
copy.insertAdjacentHTML("afterbegin", dshIcon("copy-outline"));
saveNoteButton.insertAdjacentHTML("afterbegin", dshIcon("save-outline"));
const dragOverlay = document.querySelector("#drag-overlay");
const dragGhost = document.querySelector("#drag-ghost");
const dropZones = Array.from(document.querySelectorAll(".drop-zone"));
const session = new AbortController();
const bridge = window.siadaDictation;
const isWin32 = bridge?.platform === "win32";
const supportsVoiceAssistant = !isWin32;
if (isWin32 && dockNoteTrigger) {
  dockNoteTrigger.title = "打开悬浮便签（Ctrl+S）";
}
if (!supportsVoiceAssistant && skydiveTrigger) {
  skydiveTrigger.hidden = true;
}
const overlay = new URLSearchParams(location.search).has("overlay") && Boolean(bridge);
const meterBars = document.querySelectorAll(".dictation-meter i");
const dockButtons = supportsVoiceAssistant
  ? [dockTrigger, dockNoteTrigger, skydiveTrigger]
  : [dockTrigger, dockNoteTrigger];
const canRecord = Boolean(navigator.mediaDevices && window.AudioContext && window.AudioWorkletNode);
if (overlay) {
  document.documentElement.classList.add("dictation-overlay");
  dockStack.append(document.querySelector(".controls"));
}

const DRAG_THRESHOLD_PX = 6;
const DOCK_PEEK_DISTANCE = 96;
const DOCK_LIGHT_RADIUS = 64;
const DOCK_RETURN_MS = 220;
const DOCK_EDGES = ["left", "bottom", "right"];
const WORKLET_URL = new URL("./pcm-worklet.js", import.meta.url).toString();
const MAX_RECORDING_DURATION_MS = 25 * 60 * 1000;
const COUNTDOWN_BUFFER_MS = 60 * 1000;
const SLOW_POLISH_HINT_DELAY_MS = 5_000;
// Match Typeless Fn guardrails: 300ms down cooldown and 600ms long-press cancellation.
const FN_COOLDOWN_MS = 300;
const FN_LONG_PRESS_MS = 600;

let state = "connecting";
let serviceConfig = { backend: "stream", streamUrl: null, cluster: "volc.bigasr.sauc.duration", dockEdge: "left", polishEnabled: false };
let dockEdge = "left";
let overlayUi = "handle";
let skydiveListening = false;
let skydiveRequest = null;
let skydiveTimer;
let voiceMenuOpen = false;
let menuCollapseTimer;
let toastResetTimer;
let slowPolishTimer;
let dragSession = null;
let suppressNextClick = false;
let suppressClickTimer;
let recording;
let cancelPendingStart = false;
let cancelPendingOptions = null;
let pendingToggle = false;
let lastFnDownAt = 0;
let fnPressActive = false;
let fnHoldTimer = null;
let inlineSessionId = null;
let dockPointer;
let dockFrame = 0;

function clearFnPressSession() {
  fnPressActive = false;
  if (fnHoldTimer) {
    clearTimeout(fnHoldTimer);
    fnHoldTimer = null;
  }
}

function applyDockEdge(edge) {
  const nextEdge = DOCK_EDGES.includes(edge) ? edge : "left";
  if (nextEdge !== dockEdge) resetDockLighting();
  dockEdge = nextEdge;
  if (overlay) {
    document.documentElement.dataset.dock = dockEdge;
    dockStack.style?.removeProperty("--dock-proximity");
    requestAnimationFrame(updateOverlayHitRegions);
  }
}

function toHitRect(element, pad = 0) {
  const rect = element.getBoundingClientRect();
  if (rect.width <= 0 || rect.height <= 0) return null;
  const x = Math.max(0, rect.x - pad);
  const y = Math.max(0, rect.y - pad);
  const width = Math.min(window.innerWidth, rect.right + pad) - x;
  const height = Math.min(window.innerHeight, rect.bottom + pad) - y;
  return width > 0 && height > 0 ? { x, y, width, height } : null;
}

function hitContains(rect, x, y) {
  return rect && x >= rect.x && x < rect.x + rect.width && y >= rect.y && y < rect.y + rect.height;
}

function dockFalloff(distance, radius) {
  const t = Math.max(0, 1 - distance / radius);
  return t * t * (3 - 2 * t);
}

function clearDockLighting() {
  if (dockStack.dataset.lit === undefined) return;
  delete dockStack.dataset.lit;
  for (const button of dockButtons) button.style.removeProperty("--dock-energy");
}

function resetDockLighting() {
  dockPointer = undefined;
  clearDockLighting();
  if (dockFrame) cancelAnimationFrame(dockFrame);
  dockFrame = 0;
}

function updateDockLighting() {
  dockFrame = 0;
  if (!dockPointer) {
    clearDockLighting();
    return;
  }
  const { x, y } = dockPointer;
  const surface = dockSurface.getBoundingClientRect();
  const buttons = overlayUi === "menu" ? dockButtons : [];
  const energy = buttons.map((button) => {
    const bounds = button.getBoundingClientRect();
    const dx = x - (bounds.left + bounds.width / 2);
    const dy = y - (bounds.top + bounds.height / 2);
    return dockFalloff(Math.hypot(dx, dy), DOCK_LIGHT_RADIUS);
  });
  dockStack.style.setProperty("--dock-light-x", `${x - surface.left}px`);
  dockStack.style.setProperty("--dock-light-y", `${y - surface.top}px`);
  dockStack.dataset.lit = "";
  for (const [index, button] of buttons.entries()) {
    button.style.setProperty("--dock-energy", `${(energy[index] * 100).toFixed(1)}%`);
  }
}

function lightDock(pointer) {
  dockPointer = pointer;
  if (!dockFrame) dockFrame = requestAnimationFrame(updateDockLighting);
}

function selectDockItem(selected) {
  for (const button of dockButtons) {
    if (button === selected) button.dataset.selected = "";
    else delete button.dataset.selected;
  }
}

function applyPolishEnabled(enabled) {
  serviceConfig = { ...serviceConfig, polishEnabled: enabled === true };
}

function applySkydiveState(result) {
  skydiveListening = Boolean(result?.listening);
  const phase = skydiveListening ? (result?.phase || "listening") : "paused";
  skydiveTrigger.dataset.phase = phase;
  skydiveTrigger.setAttribute("aria-pressed", String(skydiveListening));
  const label = skydiveListening ? "Siada · 正在监听（点击暂停）" : "Siada · 开始监听";
  const detail = result?.error || (skydiveListening && result?.micPermission === false ? "请授权 Siada 麦克风访问" : "") || (skydiveListening && result?.connection !== "connected" ? "正在连接…" : "") || (phase === "error" ? result?.detail : "");
  skydiveTrigger.setAttribute("aria-label", detail ? `${label} · ${detail}` : label);
  skydiveTrigger.title = `${detail ? `${label} · ${detail}` : label} · 右键配置 API Key 或退出`;
  if (skydiveListening && overlay && state === "idle" && overlayUi === "handle") setOverlayUi("menu");
}

async function refreshSkydiveState() {
  if (!supportsVoiceAssistant || skydiveRequest || !bridge?.getSkydiveState) return;
  try {
    const result = await bridge.getSkydiveState();
    if (!skydiveRequest) applySkydiveState(result);
  }
  catch { /* The next poll can recover from a temporary native-app restart. */ }
}

async function setSkydiveListening(enabled) {
  if (skydiveRequest) await skydiveRequest;
  if (!bridge?.setSkydiveListening) return false;
  skydiveTrigger.disabled = true;
  skydiveRequest = bridge.setSkydiveListening(enabled);
  try {
    const result = await skydiveRequest;
    applySkydiveState(result);
    if (result?.configurationRequired && state === "idle") show("idle", "请先配置视觉模型与 API Key。");
    else if (result?.error && state === "idle") show("idle", result.error);
    return !result?.error && skydiveListening === enabled;
  } catch {
    if (state === "idle") show("idle", "无法连接 Siada 语音组件，请检查是否已安装。");
    return false;
  } finally {
    skydiveRequest = null;
    skydiveTrigger.disabled = false;
  }
}

function updateOverlayHitRegions() {
  if (!overlay) return;
  let regions = [];
  if (overlayUi === "handle" && dockTrigger) {
    const rect = toHitRect(dockHandle);
    if (rect) regions = [rect];
  } else if (overlayUi === "menu" || overlayUi === "toast") {
    regions = [toHitRect(dockSurface, 2) || toHitRect(dockStack, 9), toHitRect(dockHandle)].filter(Boolean);
  } else if (overlayUi === "active") {
    const buttons = state === "recording" ? [record, cancel] : state === "requesting" ? [cancel] : [];
    regions = buttons.map((button) => toHitRect(button, 2)).filter(Boolean);
  }
  bridge.setHitRegions(regions);
}

function setOverlayUi(nextUi) {
  if (!overlay) return;
  if (overlayUi === "menu" && nextUi !== "menu") {
    resetDockLighting();
    dockStack.style?.removeProperty("--dock-proximity");
  }
  if (overlayUi === "active" && (nextUi !== "active" || !["requesting", "recording"].includes(state))) {
    resetDockLighting();
  }
  overlayUi = nextUi;
  document.documentElement.dataset.ui = nextUi;
  const showTools = nextUi === "menu" || nextUi === "toast";
  dockTrigger.inert = nextUi !== "handle" && !showTools;
  dockNoteTrigger.inert = !showTools;
  skydiveTrigger.inert = !showTools;
  if (dragOverlay) dragOverlay.hidden = nextUi !== "dragging";
  bridge.setVisible(true);
  requestAnimationFrame(updateOverlayHitRegions);
}

function setLiveCaption(text) {
  if (overlay) {
    liveCaption.textContent = "";
    liveCaption.hidden = true;
    return;
  }
  const value = text.trim();
  liveCaption.textContent = value;
  const captionVisible = state === "recording" || state === "polishing" || state === "stopping";
  liveCaption.hidden = !captionVisible || !value;
}

function render() {
  const idle = state === "idle";
  const active = state === "recording";
  const hasText = Boolean(transcript.value.trim());
  record.disabled = (!idle && !active) || !canRecord;
  const finishInDock = active && overlay;
  const recordLabel = active ? "停止录音" : "开始录音";
  const recordIcon = active ? "stop-fill" : "microphone-outline";
  const label = finishInDock ? "结束并提交录音" : recordLabel;
  record.innerHTML = `${dshIcon(finishInDock ? "check-outline" : recordIcon)}<span>${label}</span>`;
  record.setAttribute("aria-label", label);
  record.dataset.recording = String(active);
  cancel.hidden = !active && !(overlay && state === "requesting");
  copy.disabled = !idle || !hasText;
  if (saveNoteButton) saveNoteButton.disabled = !idle || !hasText || !bridge?.saveNote;
  transcript.readOnly = !idle;
  if (state !== "recording" && state !== "polishing" && state !== "stopping") liveCaption.hidden = true;
  if (overlay) requestAnimationFrame(updateOverlayHitRegions);
}

function show(nextState, message, { silent = false } = {}) {
  state = nextState;
  if (inlineSessionId) return;
  status.textContent = message;
  document.documentElement.dataset.state = nextState;
  if (overlay) {
    clearTimeout(toastResetTimer);
    clearTimeout(menuCollapseTimer);
    if (["requesting", "recording", "stopping", "polishing", "pasting"].includes(nextState)) {
      setOverlayUi("active");
    } else if (nextState === "idle") {
      if (silent) {
        setOverlayUi("handle");
      } else {
        setOverlayUi("toast");
        const quickHide = message === "已流式写入。" || message === "已发送粘贴。" || message === "已写入 Siada。" || message === "录音已取消。";
        toastResetTimer = setTimeout(() => {
          if (overlayUi === "toast") setOverlayUi("handle");
        }, quickHide ? 800 : 2800);
      }
    }
  }
  render();
}

function finishInlineSession(id) {
  if (inlineSessionId !== id) return;
  inlineSessionId = null;
  state = "idle";
}

async function loadConfig() {
  if (!bridge?.getConfig) return serviceConfig;
  const config = await bridge.getConfig();
  return config && typeof config === "object" ? config : serviceConfig;
}

function startWaveformLoop(analyser, sampleRate, onLevels = null) {
  const spectrum = new Uint8Array(analyser.frequencyBinCount);
  const update = createWaveform(meterBars.length);
  const binWidth = sampleRate / analyser.fftSize;
  // Match the voice-band bins used with a 16 kHz context.
  const firstBin = Math.round(109.375 / binWidth);
  const lastBin = Math.round(1093.75 / binWidth);
  let frame;
  let lastEmitAt = 0;
  function sample(time) {
    analyser.getByteFrequencyData(spectrum);
    let sum = 0;
    for (let bin = firstBin; bin <= lastBin; bin += 1) sum += spectrum[bin];
    const heights = update(time, sum / ((lastBin - firstBin + 1) * 255));
    if (onLevels) {
      if (time - lastEmitAt >= 50) {
        lastEmitAt = time;
        onLevels(heights);
      }
    } else {
      meterBars.forEach((bar, index) => {
        bar.style.setProperty("--level", `${heights[index]}px`);
      });
    }
    frame = requestAnimationFrame(sample);
  }
  if (!onLevels) meterBars.forEach((bar) => bar.style.removeProperty("--level"));
  frame = requestAnimationFrame(sample);
  return () => cancelAnimationFrame(frame);
}

function releaseAudio(active) {
  clearTimeout(active.timer);
  clearInterval(active.countdownTimer);
  active.countdownTimer = null;
  active.stopWaveform?.();
  active.input?.disconnect();
  active.worklet?.disconnect();
  active.analyser?.disconnect();
  active.muted?.disconnect();
  active.stream?.getTracks().forEach((track) => track.stop());
  if (active.context) void active.context.close().catch(() => {});
}

function flushWorklet(active) {
  if (!active.worklet) return Promise.resolve();
  return new Promise((resolve) => {
    const timer = setTimeout(resolve, 300);
    active.onFlushed = () => {
      clearTimeout(timer);
      resolve();
    };
    active.worklet.port.postMessage({ type: "flush" });
  });
}

async function showDelivery(delivery, text) {
  if (delivery === "streamed" || delivery === "inserted" || delivery === "sent") {
    show("idle", "准备就绪。", { silent: true });
  } else if (delivery === "copied") {
    show("idle", "未能写入输入框，已复制到剪贴板。");
  } else if (delivery === "permission") {
    show("idle", "已复制到剪贴板，请开启辅助功能权限。");
  } else {
    try {
      await bridge.copyText(text);
      show("idle", "未能写入输入框，已复制到剪贴板。");
    } catch {
      show("idle", "无法写入输入框或复制到剪贴板。");
    }
  }
}

async function deliverFinalText(text, timing) {
  text = text.trim();
  transcript.value = text;
  if (!text) {
    show("idle", "未识别到语音内容。");
    return;
  }
  if (!overlay) {
    show("idle", "转录完成。");
    if (timing) {
      console.info("[asr-timing]", JSON.stringify({
        event: "stop_pipeline",
        requestId: timing.requestId,
        flushMs: timing.flushMs,
        asrFinishMs: timing.asrFinishMs,
        pasteMs: 0,
        stopToDeliverMs: Math.round((performance.now() - timing.stopAt) * 10) / 10,
        textLen: text.length,
      }));
    }
    return;
  }
  const polishEnabled = serviceConfig.polishEnabled;
  show(polishEnabled ? "polishing" : "pasting", polishEnabled ? "正在润色…" : "正在写入…");
  setLiveCaption("");
  clearTimeout(slowPolishTimer);
  if (polishEnabled) {
    slowPolishTimer = setTimeout(() => {
      if (state === "polishing") {
        status.textContent = "正在整理较长内容…";
      }
    }, SLOW_POLISH_HINT_DELAY_MS);
  }
  const polishAt = performance.now();
  let result;
  try {
    result = bridge?.polishAndDeliver
      ? await bridge.polishAndDeliver(text).catch(() => ({ delivery: "unavailable", text, polished: false }))
      : { delivery: await bridge.pasteResult(text).catch(() => "unavailable"), text, polished: false };
  } finally {
    clearTimeout(slowPolishTimer);
    slowPolishTimer = null;
  }
  const delivery = result?.delivery || "unavailable";
  if (result?.text) transcript.value = result.text;
  const polishMs = Math.round((performance.now() - polishAt) * 10) / 10;
  if (timing) {
    console.info("[asr-timing]", JSON.stringify({
      event: "stop_pipeline",
      requestId: timing.requestId,
      flushMs: timing.flushMs,
      asrFinishMs: timing.asrFinishMs,
      polishDeliverMs: polishMs,
      polished: Boolean(result?.polished),
      delivery,
      stopToDeliverMs: Math.round((performance.now() - timing.stopAt) * 10) / 10,
      textLen: (result?.text || text).length,
    }));
  }
  await showDelivery(delivery, transcript.value);
}

async function stopRecording(submit, cancelOptions = null) {
  clearFnPressSession();
  const active = recording;
  if (!active || active.stopping) return;
  active.stopping = true;
  recording = undefined;

  if (!submit) {
    active.asr.cancel();
    releaseAudio(active);
    if (active.liveType?.active) {
      await bridge?.endLiveType?.({ cancel: true }).catch(() => {});
    }
    transcript.value = active.previousText;
    setLiveCaption("");
    if (active.inlineId) {
      const id = active.inlineId;
      finishInlineSession(id);
      bridge?.sendInlineEvent?.({ sessionId: id, type: "cancelled" });
      return;
    }
    show("idle", cancelOptions?.message || "录音已取消。", { silent: Boolean(cancelOptions?.silent) });
    return;
  }

  const stopAt = performance.now();
  show("stopping", "正在完成转录…");
  await flushWorklet(active);
  const flushedAt = performance.now();
  releaseAudio(active);

  try {
    const finalResult = await active.asr.finish();
    if (session.signal.aborted) return;
    const finishedAt = performance.now();
    if (active.inlineId) {
      const id = active.inlineId;
      const rawText = (finalResult.text || "").trim();
      const polishEnabled = serviceConfig.polishEnabled;
      try {
        if (!rawText) {
          bridge?.sendInlineEvent?.({ sessionId: id, type: "done", text: "", streamed: false, polished: false });
        } else if (!polishEnabled) {
          bridge?.sendInlineEvent?.({ sessionId: id, type: "done", text: rawText, streamed: true, polished: false });
        } else {
          bridge?.sendInlineEvent?.({ sessionId: id, type: "polishing" });
          const polished = bridge?.polishInlineText
            ? await bridge.polishInlineText(rawText).catch(() => ({ text: rawText, polished: false }))
            : { text: rawText, polished: false };
          bridge?.sendInlineEvent?.({
            sessionId: id,
            type: "done",
            text: (polished?.text || rawText).trim(),
            streamed: false,
            polished: Boolean(polished?.polished),
          });
        }
      } finally {
        finishInlineSession(id);
      }
      return;
    }
    if (active.liveType?.active) {
      const trimmed = (finalResult.text || "").trim();
      transcript.value = trimmed;
      const delivery = await bridge.endLiveType({ finalText: trimmed }).catch(() => "unavailable");
      if (!trimmed) {
        show("idle", "未识别到语音内容。");
      } else {
        await showDelivery(delivery, trimmed);
      }
      return;
    }
    await deliverFinalText(finalResult.text, {
      requestId: active.asr.requestId || "demo",
      stopAt,
      flushMs: Math.round((flushedAt - stopAt) * 10) / 10,
      asrFinishMs: Math.round((finishedAt - flushedAt) * 10) / 10,
    });
  } catch (error) {
    if (active.liveType?.active) {
      await bridge?.endLiveType?.({ cancel: false }).catch(() => {});
    }
    if (session.signal.aborted) return;
    if (active.inlineId) {
      const id = active.inlineId;
      finishInlineSession(id);
      bridge?.sendInlineEvent?.({ sessionId: id, type: "error", message: error.message || "实时转录失败，请重试。" });
      return;
    }
    show("idle", error.message || "实时转录失败，请重试。");
  }
}

async function openMicrophoneStream() {
  if (bridge?.requestMicAccess) {
    const granted = await bridge.requestMicAccess();
    if (!granted) {
      const error = new Error("请在系统设置 → 隐私与安全性 → 麦克风中允许当前 Siada App，然后按 ⌘Q 退出并重新打开。");
      error.name = "SystemMicrophoneAccessDenied";
      throw error;
    }
  }
  try {
    return await navigator.mediaDevices.getUserMedia({
      audio: {
        channelCount: 1,
        echoCancellation: true,
        noiseSuppression: true,
        autoGainControl: true,
      },
    });
  } catch (error) {
    if (error.name === "NotAllowedError" || error.name === "PermissionDeniedError") throw error;
    return navigator.mediaDevices.getUserMedia({ audio: true });
  }
}

async function startRecording(trigger = "button", { inlineId = null } = {}) {
  cancelPendingStart = false;
  cancelPendingOptions = null;
  const startAt = performance.now();
  show("requesting", "正在连接麦克风…");

  const previousText = transcript.value;
  if (!inlineId) {
    transcript.value = "";
    setLiveCaption("");
  }

  const active = {
    inlineId,
    stream: null,
    context: null,
    asr: null,
    previousText,
    stopping: false,
    earlyError: null,
    onFlushed: null,
    startedAt: 0,
    countdownSeconds: null,
    countdownTimer: null,
    latestPartialText: "",
    liveType: { active: false, status: "inactive" },
  };

  const formatRecordingCaption = () => {
    const base = active.latestPartialText.trim();
    if (active.countdownSeconds == null) return base;
    const prefix = `还剩 ${active.countdownSeconds} 秒自动提交`;
    return base ? `[${prefix}] ${base}` : prefix;
  };

  const handlePartial = ({ text }) => {
    if (active !== recording && !active.stopping) return;
    active.latestPartialText = text;
    if (active.inlineId) {
      if (serviceConfig?.polishEnabled === false) {
        bridge?.sendInlineEvent?.({ sessionId: active.inlineId, type: "partial", text });
      }
      return;
    }
    transcript.value = text;
    if (active.liveType?.active) {
      bridge?.updateLiveType?.(text);
    }
    setLiveCaption(formatRecordingCaption());
  };
  const handleError = (error) => {
    if (session.signal.aborted || active.stopping) return;
    if (active !== recording) {
      active.earlyError = error;
      return;
    }
    active.stopping = true;
    recording = undefined;
    releaseAudio(active);
    if (active.liveType?.active) {
      void bridge?.endLiveType?.({ cancel: false }).catch(() => {});
    }
    setLiveCaption("");
    if (active.inlineId) {
      const id = active.inlineId;
      finishInlineSession(id);
      bridge?.sendInlineEvent?.({ sessionId: id, type: "error", message: error.message || "实时转录中断，请重试。" });
      return;
    }
    show("idle", error.message || "实时转录中断，请重试。");
  };

  // Refresh config so runtime changes (e.g. local backend proxy readiness) take effect.
  try {
    serviceConfig = await loadConfig();
    applyPolishEnabled(serviceConfig.polishEnabled);
    updateBackendBadge();
  } catch {}

  // When polish is disabled in overlay mode, stream raw transcript directly into a focused input box.
  const liveTypePromise = !inlineId && overlay && serviceConfig?.polishEnabled === false && bridge?.startLiveType
    ? bridge.startLiveType().catch(() => ({ active: false, status: "unavailable" }))
    : Promise.resolve({ active: false, status: "disabled" });

  let asr;
  let stream;
  let context;
  function stopPendingStart() {
    if (session.signal.aborted || cancelPendingStart || active.earlyError) {
      const cancelOpts = cancelPendingOptions;
      cancelPendingOptions = null;
      clearFnPressSession();
      asr.cancel();
      stream.getTracks().forEach((track) => track.stop());
      if (context) void context.close().catch(() => {});
      if (active.liveType?.active) void bridge?.endLiveType?.({ cancel: true }).catch(() => {});
      if (!session.signal.aborted) {
        transcript.value = previousText;
        if (active.inlineId) {
          const id = active.inlineId;
          finishInlineSession(id);
          if (active.earlyError) {
            bridge?.sendInlineEvent?.({ sessionId: id, type: "error", message: active.earlyError.message || "实时转录中断，请重试。" });
          } else {
            bridge?.sendInlineEvent?.({ sessionId: id, type: "cancelled" });
          }
          return true;
        }
        if (active.earlyError) {
          show("idle", active.earlyError.message || "实时转录中断，请重试。");
        } else {
          show("idle", cancelOpts?.message || "录音已取消。", { silent: Boolean(cancelOpts?.silent) });
        }
      }
      return true;
    }
    return false;
  }

  try {
    if (skydiveListening || skydiveRequest) {
      if (!await setSkydiveListening(false)) {
        throw Object.assign(new Error("请先暂停 Siada 语音助手，再开始实时转录。"), { name: "SkydivePauseFailed" });
      }
    }
    asr = serviceConfig.backend === "stream" && serviceConfig.streamUrl
      ? createAsrStream({
        url: serviceConfig.streamUrl,
        cluster: serviceConfig.cluster,
        onPartial: handlePartial,
        onError: handleError,
      })
      : createDemoAsrStream({ onPartial: handlePartial });
    active.asr = asr;
    [stream, active.liveType] = await Promise.all([openMicrophoneStream(), liveTypePromise]);
    const micReadyAt = performance.now();
    if (stopPendingStart()) return;

    const { sampleRate } = stream.getAudioTracks()[0].getSettings();
    context = new AudioContext(sampleRate ? { sampleRate } : undefined);
    await context.audioWorklet.addModule(WORKLET_URL);
    if (context.state === "suspended") await context.resume();
    const workletReadyAt = performance.now();
    if (stopPendingStart()) return;

    console.info("[asr-timing]", JSON.stringify({
      event: "start_pipeline",
      requestId: asr.requestId || "demo",
      trigger,
      sampleRate: context.sampleRate,
      micMs: Math.round((micReadyAt - startAt) * 10) / 10,
      audioCtxWorkletMs: Math.round((workletReadyAt - micReadyAt) * 10) / 10,
      totalPrepMs: Math.round((workletReadyAt - startAt) * 10) / 10,
    }));

    const input = context.createMediaStreamSource(stream);
    const worklet = new AudioWorkletNode(context, "pcm16-worklet", {
      numberOfInputs: 1,
      numberOfOutputs: 1,
      channelCount: 1,
    });
    const analyser = context.createAnalyser();
    const muted = context.createGain();
    analyser.fftSize = 2048;
    analyser.smoothingTimeConstant = 0.7;
    muted.gain.value = 0;

    worklet.port.onmessage = ({ data }) => {
      if (data?.type === "chunk") {
        asr.sendAudio(data.buffer);
      } else if (data?.type === "flushed") {
        active.onFlushed?.();
        active.onFlushed = null;
      }
    };

    input.connect(worklet).connect(muted).connect(context.destination);
    input.connect(analyser).connect(muted);

    active.stream = stream;
    active.context = context;
    active.input = input;
    active.worklet = worklet;
    active.analyser = analyser;
    active.muted = muted;
    active.stopWaveform = startWaveformLoop(
      analyser,
      context.sampleRate,
      active.inlineId
        ? (levels) => bridge?.sendInlineEvent?.({ sessionId: active.inlineId, type: "levels", levels })
        : null,
    );
    active.startedAt = performance.now();
    active.timer = setTimeout(() => void stopRecording(true), MAX_RECORDING_DURATION_MS);
    active.countdownTimer = setInterval(() => {
      if (active !== recording || active.stopping) return;
      const remainingMs = MAX_RECORDING_DURATION_MS - (performance.now() - active.startedAt);
      if (remainingMs <= 0) {
        void stopRecording(true);
        return;
      }
      if (remainingMs <= COUNTDOWN_BUFFER_MS) {
        const secs = Math.max(1, Math.ceil(remainingMs / 1000));
        if (!active.inlineId && active.countdownSeconds !== secs) {
          active.countdownSeconds = secs;
          status.textContent = `即将达到单次上限，还剩 ${secs} 秒后自动提交。`;
          setLiveCaption(formatRecordingCaption());
        }
      }
    }, 1000);
    recording = active;

    if (active.inlineId) {
      bridge?.sendInlineEvent?.({
        sessionId: active.inlineId,
        type: "recording",
        polishEnabled: serviceConfig.polishEnabled,
      });
    }
    show("recording", "正在实时转录，最长 25 分钟。");
  } catch (error) {
    asr?.cancel();
    stream?.getTracks().forEach((track) => track.stop());
    if (context) void context.close().catch(() => {});
    void liveTypePromise.then((res) => {
      if (res?.active) return bridge?.endLiveType?.({ cancel: true });
    }).catch(() => {});
    if (session.signal.aborted) return;
    transcript.value = previousText;
    let message = asr ? "无法启动麦克风或实时转录，请检查输入设备。" : "无法建立语音识别连接，请重新打开录音。";
    if (["SystemMicrophoneAccessDenied", "SkydivePauseFailed"].includes(error.name)) message = error.message;
    if (error.name === "NotAllowedError" || error.name === "PermissionDeniedError") {
      message = isWin32
        ? "录音窗口访问麦克风被拒绝，请在「Windows 设置 → 隐私和安全性 → 麦克风」中允许 Siada 访问后重试。"
        : "录音窗口访问麦克风被拒绝，请完全退出并重新打开 Siada 后重试。";
    }
    if (active.inlineId) {
      const id = active.inlineId;
      finishInlineSession(id);
      bridge?.sendInlineEvent?.(error.name === "SystemMicrophoneAccessDenied"
        ? { sessionId: id, type: "cancelled" }
        : { sessionId: id, type: "error", message });
      return;
    }
    show("idle", message);
  }
}

function updateBackendBadge() {
  if (serviceConfig.backend === "stream" && serviceConfig.streamUrl) {
    const host = new URL(serviceConfig.streamUrl).host;
    backend.textContent = `实时转录 · ${host}`;
  } else {
    backend.textContent = "本地演示 · 实时转录样例";
  }
}

record.addEventListener("click", () => {
  if (inlineSessionId) return;
  if (state === "recording") void stopRecording(true);
  else if (state === "idle") void startRecording();
});

if (overlay) {
  function pickDropEdge(x, y, width, height) {
    const leftDist = x / Math.max(1, width);
    const rightDist = (width - x) / Math.max(1, width);
    const bottomDist = (height - y) / Math.max(1, height);
    if (bottomDist <= leftDist && bottomDist <= rightDist && bottomDist < 0.42) return "bottom";
    return leftDist <= rightDist ? "left" : "right";
  }

  function updateDragVisual(x, y) {
    if (!dragSession) return;
    if (dragGhost) {
      dragGhost.style.left = `${x}px`;
      dragGhost.style.top = `${y}px`;
    }
    const target = pickDropEdge(x, y, window.innerWidth, window.innerHeight);
    dragSession.targetEdge = target;
    for (const zone of dropZones) {
      zone.classList.toggle("is-active", zone.dataset.edge === target);
    }
  }

  function clearSuppressedClick() {
    suppressNextClick = false;
    clearTimeout(suppressClickTimer);
    suppressClickTimer = undefined;
  }

  function consumeSuppressedClick(event) {
    if (!suppressNextClick) return false;
    clearSuppressedClick();
    event?.preventDefault?.();
    event?.stopPropagation?.();
    return true;
  }

  async function finishDrag(commit) {
    const activeDrag = dragSession;
    if (!activeDrag) return;
    dragSession = null;
    try { activeDrag.captureTarget?.releasePointerCapture?.(activeDrag.pointerId); } catch {}
    if (!activeDrag.started) return;
    suppressNextClick = true;
    clearTimeout(suppressClickTimer);
    // Clear the guard if the browser does not synthesize a click after hiding the dock during drag.
    suppressClickTimer = setTimeout(clearSuppressedClick, 0);
    const nextEdge = commit ? activeDrag.targetEdge : dockEdge;
    const applied = await bridge.endDrag(nextEdge).catch(() => nextEdge);
    applyDockEdge(applied || nextEdge);
    setOverlayUi("handle");
  }

  function cancelMenuCollapse() {
    clearTimeout(menuCollapseTimer);
    menuCollapseTimer = undefined;
    clearTimeout(toastResetTimer);
  }

  function scheduleMenuCollapse(delayMs) {
    if (state !== "idle" || dragSession || skydiveListening || skydiveRequest || voiceMenuOpen) return;
    clearTimeout(menuCollapseTimer);
    menuCollapseTimer = setTimeout(() => {
      menuCollapseTimer = undefined;
      if (overlayUi === "menu" && !dragSession) {
        setOverlayUi("handle");
      }
    }, delayMs ?? DOCK_RETURN_MS);
  }

  bridge?.onDockPointer?.((point) => {
    if (!point) return leaveDock();
    moveDockPointer(point.x, point.y, document.elementFromPoint(point.x, point.y));
  });
  window.addEventListener("mousemove", (event) => {
    if (event.sourceCapabilities?.firesTouchEvents) return;
    moveDockPointer(event.clientX, event.clientY, event.target);
  });
  function moveDockPointer(x, y, target) {
    if (overlayUi === "active") {
      const button = target?.closest?.("button:enabled");
      lightDock(button === record || button === cancel ? { x, y } : undefined);
      return;
    }
    if (state !== "idle" || dragSession || !["handle", "menu", "toast"].includes(overlayUi)) return;
    const handle = toHitRect(dockHandle);
    if (!handle) return;
    const overHandle = hitContains(handle, x, y);
    if (overlayUi === "handle") {
      if (!overHandle) {
        const distance = Math.hypot(Math.max(handle.x - x, x - handle.x - handle.width, 0),
          Math.max(handle.y - y, y - handle.y - handle.height, 0));
        const proximity = dockFalloff(distance, DOCK_PEEK_DISTANCE).toFixed(2);
        if (dockStack.style.getPropertyValue("--dock-proximity") !== proximity) {
          dockStack.style.setProperty("--dock-proximity", proximity);
        }
        return;
      }
      setOverlayUi("menu");
    }
    if (overlayUi === "toast") {
      if (!overHandle && !hitContains(toHitRect(dockSurface, 2) || toHitRect(dockStack, 9), x, y)) return;
      setOverlayUi("menu");
    }
    if (overHandle || hitContains(toHitRect(dockStack, 18), x, y)) {
      cancelMenuCollapse();
      lightDock({ x, y });
    } else if (menuCollapseTimer === undefined) {
      lightDock(undefined);
      scheduleMenuCollapse();
    }
  }

  document.documentElement.addEventListener("mouseleave", leaveDock);
  function leaveDock() {
    dockStack.style.removeProperty("--dock-proximity");
    if (overlayUi === "active") lightDock(undefined);
    if (overlayUi !== "menu" || dragSession) return;
    lightDock(undefined);
    if (menuCollapseTimer === undefined) scheduleMenuCollapse();
  }

  dockStack?.addEventListener("click", (event) => {
    consumeSuppressedClick(event);
  }, true);

  dockNoteTrigger.addEventListener("click", (event) => {
    if (consumeSuppressedClick(event)) return;
    if (state !== "idle" || !["menu", "toast"].includes(overlayUi) || dragSession) return;
    selectDockItem(dockNoteTrigger);
    setOverlayUi("handle");
    void bridge.openNote().catch(console.error);
  });

  skydiveTrigger.addEventListener("click", (event) => {
    if (consumeSuppressedClick(event)) return;
    event.stopPropagation();
    if (state !== "idle" || dragSession || skydiveRequest) return;
    cancelMenuCollapse();
    setOverlayUi("menu");
    void setSkydiveListening(!skydiveListening);
  });

  skydiveTrigger.addEventListener("contextmenu", async (event) => {
    event.preventDefault();
    event.stopPropagation();
    if (state !== "idle" || skydiveRequest || voiceMenuOpen || !bridge?.voiceAssistantMenu) return;
    cancelMenuCollapse();
    voiceMenuOpen = true;
    try {
      const action = await bridge.voiceAssistantMenu();
      if (action === "listen" || action === "pause") {
        await setSkydiveListening(action === "listen");
      } else if (action === "settings" || action === "quit") {
        const result = await bridge.voiceAssistantAction(action);
        applySkydiveState(result);
        if (result?.error) show("idle", result.error);
      }
    } catch {
      show("idle", "无法打开 Siada 语音助手设置。");
    } finally {
      voiceMenuOpen = false;
      scheduleMenuCollapse();
    }
  });

  function beginDockDrag(event) {
    if (event.button !== 0 || state !== "idle" || !["handle", "menu", "toast"].includes(overlayUi)) return;
    if (event.target?.closest?.(".controls") || event.target?.closest?.("button:disabled")) return;
    clearSuppressedClick();
    cancelMenuCollapse();
    // Capture on the pressed button (or dockStack for gaps/glass) so normal clicks still hit the button.
    const captureTarget = event.target?.closest?.("button") || dockStack;
    try { captureTarget?.setPointerCapture?.(event.pointerId); } catch {}
    dragSession = {
      pointerId: event.pointerId,
      captureTarget,
      startX: event.screenX,
      startY: event.screenY,
      started: false,
      targetEdge: dockEdge,
    };
  }

  dockStack?.addEventListener("pointerdown", beginDockDrag);

  window.addEventListener("pointermove", async (event) => {
    if (!dragSession) return;
    if (dragSession.pointerId != null && event.pointerId != null && event.pointerId !== dragSession.pointerId) return;
    if (!dragSession.started) {
      const dist = Math.hypot(event.screenX - dragSession.startX, event.screenY - dragSession.startY);
      if (dist < DRAG_THRESHOLD_PX) return;
      dragSession.started = true;
      setOverlayUi("dragging");
      const initial = await bridge.startDrag().catch(() => null);
      if (!dragSession) return;
      if (initial) updateDragVisual(initial.x, initial.y);
      else updateDragVisual(event.clientX, event.clientY);
      return;
    }
    updateDragVisual(event.clientX, event.clientY);
  });

  window.addEventListener("pointerup", (event) => {
    if (!dragSession) return;
    if (dragSession.pointerId != null && event.pointerId != null && event.pointerId !== dragSession.pointerId) return;
    void finishDrag(true);
  });

  window.addEventListener("pointercancel", (event) => {
    if (!dragSession) return;
    if (dragSession.pointerId != null && event.pointerId != null && event.pointerId !== dragSession.pointerId) return;
    void finishDrag(false);
  });

  window.addEventListener("keydown", (event) => {
    if (event.key === "Escape" && dragSession?.started) {
      void finishDrag(false);
    }
  });

  dockTrigger?.addEventListener("click", async (event) => {
    if (consumeSuppressedClick(event)) return;
    if (state !== "idle") return;
    if (bridge?.requestAccessibility) {
      const outcome = await bridge.requestAccessibility();
      if (!["granted", "ready"].includes(outcome) || state !== "idle") return;
    }
    selectDockItem(dockTrigger);
    void startRecording("button");
  });

  bridge?.onDockChanged?.((edge) => applyDockEdge(edge));
  bridge?.onDockInsetChanged?.((insets) => {
    const bottom = Math.max(0, Math.min(180, Number(insets?.bottom) || 0));
    document.documentElement.style.setProperty("--dock-bottom-inset", `${bottom}px`);
    requestAnimationFrame(updateOverlayHitRegions);
    setTimeout(updateOverlayHitRegions, 240);
  });
  bridge?.onSettingsChanged?.((settings) => {
    if (typeof settings?.polishEnabled === "boolean") {
      applyPolishEnabled(settings.polishEnabled);
    }
    if (typeof settings?.dockEdge === "string") {
      applyDockEdge(settings.dockEdge);
    }
  });
  bridge?.onPolishDelta?.((payload) => {
    if (state !== "polishing" || typeof payload?.text !== "string") return;
    clearTimeout(slowPolishTimer);
    slowPolishTimer = null;
    transcript.value = payload.text;
  });
  window.addEventListener("resize", () => requestAnimationFrame(updateOverlayHitRegions));
}

function cancelRecording(options) {
  clearFnPressSession();
  if (state === "connecting") {
    pendingToggle = false;
  } else if (state === "requesting") {
    cancelPendingStart = true;
    cancelPendingOptions = options;
  } else if (state === "recording") {
    void stopRecording(false, options);
  }
}

function beginFnPressSession() {
  clearFnPressSession();
  fnPressActive = true;
  fnHoldTimer = setTimeout(() => {
    if (!fnPressActive) return;
    cancelRecording({ message: "轻按 Fn 即可开始，无需长按。" });
  }, FN_LONG_PRESS_MS);
}

bridge?.subscribe((action) => {
  // Ignore Fn and global toggle shortcuts while an inline composer recording is active.
  if (inlineSessionId) return;
  if (action === "up") {
    clearFnPressSession();
    return;
  }
  if (action === "wrong-key") {
    if (fnPressActive) cancelRecording({ silent: true });
    return;
  }
  if (action === "down") {
    const now = Date.now();
    if (now - lastFnDownAt < FN_COOLDOWN_MS) return;
    lastFnDownAt = now;
    if (state === "connecting") {
      pendingToggle = !pendingToggle;
      if (pendingToggle) beginFnPressSession();
      else clearFnPressSession();
    } else if (state === "idle") {
      beginFnPressSession();
      void startRecording("fn-tap");
    } else if (state === "requesting") {
      clearFnPressSession();
      cancelPendingStart = true;
    } else if (state === "recording") {
      clearFnPressSession();
      void stopRecording(true);
    }
    return;
  }
  if (action === "toggle") {
    clearFnPressSession();
    if (state === "connecting") pendingToggle = !pendingToggle;
    else if (state === "idle") void startRecording("toggle");
    else if (state === "requesting") cancelPendingStart = true;
    else if (state === "recording") void stopRecording(true);
  }
});

bridge?.onInlineCommand?.(({ action, sessionId } = {}) => {
  if (!sessionId) return;
  if (action === "start") {
    if (state !== "idle" || inlineSessionId) {
      bridge?.sendInlineEvent?.({ sessionId, type: "error", message: "上一段录音正在结束，请稍后重试。" });
      return;
    }
    clearFnPressSession();
    inlineSessionId = sessionId;
    void startRecording("inline", { inlineId: sessionId });
    return;
  }
  if (inlineSessionId !== sessionId) return;
  if (action === "finish") {
    if (state === "recording") void stopRecording(true);
    else if (state === "requesting") {
      cancelPendingStart = true;
      cancelPendingOptions = { silent: true };
    }
  } else if (action === "cancel") {
    if (state === "recording") void stopRecording(false, { silent: true });
    else if (state === "requesting") {
      cancelPendingStart = true;
      cancelPendingOptions = { silent: true };
    }
  }
});

cancel.addEventListener("click", () => {
  if (!inlineSessionId) cancelRecording();
});

copy.addEventListener("click", async () => {
  try {
    if (bridge?.copyText) await bridge.copyText(transcript.value);
    else await navigator.clipboard.writeText(transcript.value);
    status.textContent = "结果已复制。";
  } catch {
    status.textContent = "无法访问剪贴板，可手动复制结果。";
  }
});

saveNoteButton?.addEventListener("click", async () => {
  const text = transcript.value.trim();
  if (!text || !bridge?.saveNote) return;
  saveNoteButton.disabled = true;
  try {
    await bridge.saveNote(text);
    status.textContent = "已保存到随手记。";
  } catch {
    status.textContent = "保存失败，请确认本地 Siada 服务已运行。";
  } finally {
    render();
  }
});

transcript.addEventListener("input", render);

window.addEventListener("pagehide", () => {
  session.abort();
  clearInterval(skydiveTimer);
  resetDockLighting();
  clearTimeout(menuCollapseTimer);
  clearTimeout(toastResetTimer);
  clearTimeout(suppressClickTimer);
  clearFnPressSession();
  if (recording) {
    recording.asr.cancel();
    releaseAudio(recording);
    recording = undefined;
  }
});

try {
  serviceConfig = await loadConfig();
  applyDockEdge(serviceConfig.dockEdge);
  applyPolishEnabled(serviceConfig.polishEnabled);
  updateBackendBadge();
  show("idle", canRecord ? "准备就绪。" : "当前环境无法录音。", { silent: true });
} catch {
  applyDockEdge("left");
  applyPolishEnabled(false);
  show("idle", "无法加载转录配置，请重试。", { silent: overlay });
}
if (overlay && bridge?.getSkydiveState) {
  void refreshSkydiveState();
  skydiveTimer = setInterval(refreshSkydiveState, 1000);
}
if (!record.disabled && pendingToggle) {
  pendingToggle = false;
  void startRecording("toggle");
}
