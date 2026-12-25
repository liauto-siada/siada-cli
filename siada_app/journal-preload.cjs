const { contextBridge, ipcRenderer, webUtils } = require("electron");

const { localImageReferences } = require("../siada_ui/public/markdown.js");
let markdownDocument;
document.addEventListener("change", event => {
  if (!event.isTrusted || !event.target.matches?.('input[data-input="capture-markdown-file"]')) return;
  const file = event.target.files?.[0];
  markdownDocument = file && file.size <= 512 * 1024 && /\.md$/i.test(file.name) ? file : undefined;
}, true);

if (process.isMainFrame) contextBridge.exposeInMainWorld("siadaDesktop", {
  conversationOptions: () => ipcRenderer.invoke("siada-desktop:conversation"),
  openSettings: () => ipcRenderer.invoke("siada-desktop:open-settings"),
  onboarding: (state) => ipcRenderer.invoke("siada-desktop:onboarding", state),
  copyCode: (text) => ipcRenderer.invoke("siada-desktop:copy-code", text),
  chooseWorkspace: () => ipcRenderer.invoke("siada-desktop:choose-workspace"),
  ...(process.platform === "darwin" || process.platform === "win32" ? {
    previewAttachment: (name, bytes) => ipcRenderer.invoke("siada-desktop:preview-attachment", name, bytes),
    attachmentThumbnail: (name, bytes) => ipcRenderer.invoke("siada-desktop:preview-attachment", name, bytes, true),
  } : {}),
  fileAction: (reference, action, anchor) => ipcRenderer.invoke("siada-desktop:file-action", reference, action, anchor),
  voiceInput: (action) => ipcRenderer.invoke("siada-desktop:dictation", action),
  onVoiceEvent: (callback) => {
    const handler = (_event, payload) => callback(payload);
    ipcRenderer.on("siada-dictation:inline-event", handler);
    return () => ipcRenderer.removeListener("siada-dictation:inline-event", handler);
  },
  voiceAssistant: (action) => ipcRenderer.invoke("siada-desktop:voice-assistant", action),
  dictationSettings: () => ipcRenderer.invoke("siada-desktop:dictation-settings"),
  updateDictationSettings: (patch) => ipcRenderer.invoke("siada-desktop:update-dictation-settings", patch),
  markdownImages: async () => {
    const selected = markdownDocument;
    markdownDocument = undefined;
    if (!selected) return { images: [], refs: [] };
    const content = new TextDecoder('utf-8', { fatal: true }).decode(await selected.arrayBuffer()).replace(/\r\n?/g, '\n');
    const refs = [...localImageReferences(content).keys()];
    return ipcRenderer.invoke("siada-desktop:markdown-images", webUtils.getPathForFile(selected), refs);
  },
});
ipcRenderer.on("siada-note:captured", () => window.dispatchEvent(new Event("siada-note:captured")));

function insertDictatedText(text) {
  const active = document.activeElement;
  if (!active) return false;
  if (active.matches?.("[data-capture-editor]") || active.closest?.("[data-capture-editor]")) {
    const form = active.closest(captureSelector);
    if (form) {
      form.dispatchEvent(new CustomEvent("siada-capture-insert-text", {
        bubbles: true,
        detail: { text, append: false },
      }));
      return true;
    }
  }
  if ((active.tagName === "TEXTAREA" || (active.tagName === "INPUT" && !["button", "checkbox", "radio", "submit", "file"].includes(active.type)))
    && !active.readOnly && !active.disabled) {
    const start = typeof active.selectionStart === "number" ? active.selectionStart : active.value.length;
    const end = typeof active.selectionEnd === "number" ? active.selectionEnd : start;
    if (!document.execCommand("insertText", false, text)) {
      active.setRangeText(text, start, end, "end");
      active.dispatchEvent(new Event("input", { bubbles: true }));
    }
    return true;
  }
  if (active.isContentEditable) {
    return document.execCommand("insertText", false, text);
  }
  return false;
}

let composerDictation;
function updateComposerDictation({ sessionId, phase, text }) {
  const field = document.activeElement;
  const focused = document.hasFocus() && field?.matches("textarea#talk-input") &&
    !field.disabled && !field.readOnly;
  if (phase === "begin") {
    composerDictation = focused ? {
      id: sessionId, url: location.href, value: field.value, original: field.value,
      start: field.selectionStart, end: field.selectionEnd, originalEnd: field.selectionEnd, wrote: false,
    } : null;
    return Boolean(composerDictation);
  }
  const active = composerDictation;
  if (!active || active.id !== sessionId) return false;
  if (phase !== "update") composerDictation = null;
  if (!focused || active.url !== location.href || field.value !== active.value ||
      field.selectionStart !== (active.wrote ? active.end : active.start) || field.selectionEnd !== active.end) {
    composerDictation = null;
    return false;
  }
  if (phase === "finish" || (phase === "cancel" && !active.wrote)) return true;
  const replacement = phase === "cancel" ? active.original.slice(active.start, active.originalEnd) : text;
  if (typeof replacement !== "string" ||
      (field.maxLength >= 0 && field.value.length - (active.end - active.start) + replacement.length > field.maxLength)) {
    return false;
  }
  field.setRangeText(replacement, active.start, active.end, "end");
  active.value = field.value;
  active.end = field.selectionEnd;
  active.wrote = true;
  if (phase === "cancel") field.setSelectionRange(active.start, active.originalEnd);
  field.dispatchEvent(new Event("input", { bubbles: true }));
  return true;
}

ipcRenderer.on("siada-dictation:insert", (_event, payload) => {
  const requestId = payload?.requestId;
  const text = payload?.text;
  if (typeof requestId !== "string") return;
  const inserted = payload.sessionId ? updateComposerDictation(payload) : typeof text === "string" && insertDictatedText(text);
  ipcRenderer.send(`siada-dictation:insert-ack:${requestId}`, inserted);
});

function insertNoteText(field, text, editing, start, end) {
  const previous = field.value;
  const separator = !editing && previous && !previous.endsWith("\n") ? "\n" : "";
  const room = field.maxLength - (previous.length - (end - start));
  const chunk = text.replace(/\r\n?/g, "\n").slice(0, Math.max(0, room - separator.length)).replace(/[\uD800-\uDBFF]$/, "");
  field.focus({ preventScroll: true });
  if (!chunk) return;
  field.setSelectionRange(start, end);
  if (!document.execCommand("insertText", false, separator + chunk)) {
    field.setRangeText(separator + chunk, start, end, "end");
    field.dispatchEvent(new Event("input", { bubbles: true }));
  }
}

function droppedNoteText(data, files) {
  const paths = files.map((file) => webUtils.getPathForFile(file));
  if (paths.some(Boolean)) return paths.map((path, i) => path || files[i].name).join("\n");

  const urls = data.getData("text/uri-list").split(/\r?\n/).filter((url) => url && !url.startsWith("#"));
  if (urls.length) return urls.join("\n");
  const text = data.getData("text/plain");
  if (text) return text;
  const html = data.getData("text/html");
  if (html) {
    // Keep the fragment inert; only readable text and source addresses enter the note.
    const template = document.createElement("template");
    template.innerHTML = html;
    const fragment = template.content;
    fragment.querySelectorAll("style, script").forEach((item) => item.remove());
    fragment.querySelectorAll("br").forEach((item) => item.replaceWith("\n"));
    const parts = [fragment.textContent.trim()];
    for (const item of fragment.querySelectorAll("a[href], img[src]")) {
      const url = item.getAttribute(item.matches("a") ? "href" : "src");
      if (url && !parts.includes(url)) parts.push(url);
    }
    if (parts.some(Boolean)) return parts.filter(Boolean).join("\n");
  }
  if (files.length) return files.map((file) => file.name).join("\n");
  for (const type of data.types) {
    if (["text/html", "text/uri-list", "text/plain", "Files"].includes(type)) continue;
    const value = data.getData(type);
    if (value.trim() && !value.includes("\0")) return value;
  }
  return "";
}

const captureSelector = 'form[data-form="capture"]';
let draggedFrom;
let dropTarget;
let dragExpiry;
function clearDropTarget() {
  clearTimeout(dragExpiry);
  if (dropTarget) delete dropTarget.dataset.noteDrag;
  dropTarget = null;
}
document.addEventListener("dragstart", (event) => { draggedFrom = event.target; });
document.addEventListener("dragend", () => { draggedFrom = null; clearDropTarget(); });
window.addEventListener("hashchange", () => { draggedFrom = null; clearDropTarget(); });

function receiveDrag(event) {
  const form = event.target.closest?.(captureSelector);
  if (!form || draggedFrom === form.elements.content || draggedFrom?.closest?.("[data-capture-editor]")?.closest("form") === form) return;
  event.preventDefault();
  event.dataTransfer.dropEffect = "copy";
  if (dropTarget !== form) {
    clearDropTarget();
    dropTarget = form;
    form.dataset.noteDrag = "松开加入随手记";
  }
  // External sources can cancel without delivering dragend to the destination.
  clearTimeout(dragExpiry);
  dragExpiry = setTimeout(clearDropTarget, 1500);
}
document.addEventListener("dragenter", receiveDrag);
document.addEventListener("dragover", receiveDrag);
document.addEventListener("dragleave", (event) => {
  if (dropTarget?.contains(event.target) && !dropTarget.contains(event.relatedTarget)) clearDropTarget();
});
document.addEventListener("drop", (event) => {
  clearDropTarget();
  const form = event.target.closest?.(captureSelector);
  if (!form || draggedFrom === form.elements.content || draggedFrom?.closest?.("[data-capture-editor]")?.closest("form") === form) return;
  event.preventDefault();
  if (!event.isTrusted) return;
  const files = Array.from(event.dataTransfer.files);
  const textFiles = form.querySelector('[data-input="capture-images"]')
    ? files.filter(file => !file.type.startsWith("image/")) : files;
  if (files.length && !textFiles.length) return;
  const text = droppedNoteText(event.dataTransfer, textFiles);
  const field = form.elements.content;
  const rich = form.querySelector("[data-capture-editor]");
  if (rich && text && text.length <= field.maxLength) {
    const append = document.activeElement !== rich;
    const separator = append && field.value ? "\n\n" : "";
    form.dispatchEvent(new CustomEvent("siada-capture-insert-text", {
      bubbles: true, detail: { text: separator + text, append },
    }));
    return;
  }
  const editing = document.activeElement === field;
  const start = editing ? field.selectionStart : field.value.length;
  const end = editing ? field.selectionEnd : start;
  const separatorLength = !editing && field.value && !field.value.endsWith("\n") ? 1 : 0;
  if (!text || text.replace(/\r\n?/g, "\n").length + separatorLength > field.maxLength - field.value.length + end - start) {
    const message = text ? `加入后超过 ${field.maxLength} 字，请分段拖入` : "来源应用没有提供可记录的内容";
    form.dataset.dropNotice = message;
    setTimeout(() => { if (form.dataset.dropNotice === message) delete form.dataset.dropNotice; }, 3000);
    return;
  }
  delete form.dataset.dropNotice;
  insertNoteText(field, text, editing, start, end);
});
