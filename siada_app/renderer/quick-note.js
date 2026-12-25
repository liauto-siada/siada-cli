(() => {
  const bridge = window.siadaQuickNote;
  const shell = document.getElementById("note-shell");
  const editor = document.getElementById("note-editor");
  const draftSelect = document.getElementById("draft-select");
  const statusEl = document.getElementById("note-status");
  const micBtn = document.getElementById("note-mic");
  const sendBtn = document.getElementById("note-send");

  const MAX_NOTE_LENGTH = 10_000;
  const MAX_DRAFTS = 50;
  const newDraftBtn = document.getElementById("new-draft");

  let drafts = [];
  let activeId = null;
  let saveTimer = null;
  let saving = false;
  let initialized = false;
  let dirty = false;
  let composing = false;
  let requestingDictation = false;
  let dictationSession = null;
  let pendingSaveKey = null;
  let pendingSaveRequestId = null;

  function makeDraft() {
    return { id: crypto.randomUUID(), content: "", updatedAt: new Date().toISOString() };
  }

  function currentDraft() {
    return drafts.find((d) => d.id === activeId) || drafts[0];
  }

  function draftTitle(draft, index) {
    const firstLine = (draft.content || "").trim().split(/\r?\n/)[0] || "";
    return firstLine ? firstLine.slice(0, 24) : `新建便签 ${index + 1}`;
  }

  function renderDraftPicker() {
    draftSelect.innerHTML = "";
    drafts.forEach((draft, index) => {
      const option = document.createElement("option");
      option.value = draft.id;
      option.textContent = draftTitle(draft, index);
      option.selected = draft.id === activeId;
      draftSelect.appendChild(option);
    });
  }

  function syncButtons() {
    const isDictating = Boolean(dictationSession);
    const hasText = Boolean(editor.value.trim());
    editor.disabled = !initialized;
    draftSelect.disabled = !initialized || saving || isDictating;
    if (newDraftBtn) newDraftBtn.disabled = !initialized || saving || isDictating || !hasText;
    sendBtn.disabled = !initialized || saving || isDictating || !hasText;
    micBtn.hidden = !isDictating && hasText;
    micBtn.textContent = isDictating ? "停止" : "语音";
    micBtn.title = isDictating ? "停止语音输入" : "语音输入";
  }

  function persistDraftsNow() {
    clearTimeout(saveTimer);
    saveTimer = null;
    if (!initialized || !dirty) return;
    dirty = false;
    void bridge?.writeDrafts?.(drafts).catch(() => { dirty = true; });
  }

  function schedulePersist() {
    dirty = true;
    clearTimeout(saveTimer);
    saveTimer = setTimeout(persistDraftsNow, 300);
  }

  function selectDraft(id) {
    activeId = id;
    const draft = currentDraft();
    editor.value = draft ? draft.content : "";
    renderDraftPicker();
    syncButtons();
  }

  function applyFormat(kind) {
    if (!initialized || dictationSession) return;
    const start = editor.selectionStart;
    const end = editor.selectionEnd;
    const selected = editor.value.slice(start, end);
    const map = {
      bold: `**${selected || "粗体"}**`,
      italic: `*${selected || "斜体"}*`,
      heading: `\n## ${selected || "标题"}\n`,
      list: `\n- ${selected || "列表项"}`,
      code: `\n\`\`\`\n${selected || ""}\n\`\`\`\n`,
    };
    const replacement = map[kind];
    if (!replacement) return;
    editor.setRangeText(replacement, start, end, "end");
    editor.dispatchEvent(new Event("input"));
    editor.focus();
  }

  async function saveToJournal() {
    const raw = editor.value;
    const text = raw.trim();
    const savedId = activeId;
    if (!initialized || !text || saving || dictationSession || !savedId) return;
    const key = `${savedId}\0${text}`;
    const requestId = pendingSaveKey === key && pendingSaveRequestId
      ? pendingSaveRequestId
      : crypto.randomUUID();
    pendingSaveKey = key;
    pendingSaveRequestId = requestId;
    saving = true;
    syncButtons();
    statusEl.textContent = "正在保存到随手记…";
    try {
      await bridge.save(requestId, text);
      pendingSaveKey = null;
      pendingSaveRequestId = null;
      const savedDraft = drafts.find((d) => d.id === savedId);
      if (savedDraft && savedDraft.content === raw) {
        drafts = drafts.filter((d) => d.id !== savedId);
        if (activeId === savedId) {
          const next = makeDraft();
          drafts.unshift(next);
          if (drafts.length > MAX_DRAFTS) drafts = drafts.slice(0, MAX_DRAFTS);
          selectDraft(next.id);
        } else {
          if (!drafts.length) drafts.push(makeDraft());
          renderDraftPicker();
        }
        dirty = true;
      }
      persistDraftsNow();
      statusEl.textContent = "已保存到随手记";
    } catch (error) {
      statusEl.textContent = error?.message || "保存失败，草稿已保留";
    } finally {
      saving = false;
      syncButtons();
    }
  }

  editor.addEventListener("input", () => {
    const draft = currentDraft();
    if (draft) {
      draft.content = editor.value;
      draft.updatedAt = new Date().toISOString();
      renderDraftPicker();
      schedulePersist();
    }
    syncButtons();
  });

  window.addEventListener("keydown", (event) => {
    if (event.isComposing) return;
    if ((event.ctrlKey || event.metaKey) && !event.shiftKey && !event.altKey && event.key === "Enter") {
      event.preventDefault();
      void saveToJournal();
    } else if (event.key === "Escape") {
      event.preventDefault();
      persistDraftsNow();
      void bridge?.close?.().catch(() => {});
    }
  });

  editor.addEventListener("compositionstart", () => { composing = true; });
  editor.addEventListener("compositionend", () => { composing = false; });

  window.addEventListener("beforeunload", persistDraftsNow);

  draftSelect.addEventListener("change", () => {
    if (dictationSession || saving) return;
    selectDraft(draftSelect.value);
  });
  newDraftBtn.addEventListener("click", () => {
    if (!initialized || saving || dictationSession || !editor.value.trim()) return;
    const next = makeDraft();
    drafts.unshift(next);
    if (drafts.length > MAX_DRAFTS) drafts = drafts.slice(0, MAX_DRAFTS);
    dirty = true;
    selectDraft(next.id);
    persistDraftsNow();
    editor.focus();
  });
  document.getElementById("open-main").addEventListener("click", () => {
    persistDraftsNow();
    void bridge?.openMainWindow?.()
      .then((opened) => { if (opened) return bridge?.close?.(); })
      .catch(() => {});
  });
  document.getElementById("close-note").addEventListener("click", () => {
    persistDraftsNow();
    void bridge?.close?.().catch(() => {});
  });
  document.querySelectorAll(".note-toolbar button").forEach((btn) => {
    btn.addEventListener("click", () => applyFormat(btn.dataset.fmt));
  });
  micBtn.addEventListener("click", () => {
    if (requestingDictation) return;
    requestingDictation = true;
    void bridge?.toggleDictation?.()
      .then((started) => {
        if (started === false) statusEl.textContent = "无法启动语音输入";
      })
      .catch(() => {
        statusEl.textContent = "无法启动语音输入";
      })
      .finally(() => {
        requestingDictation = false;
      });
  });
  sendBtn.addEventListener("click", () => void saveToJournal());

  bridge?.onFocusChanged?.((focused) => {
    shell.classList.toggle("is-blurred", !focused);
    if (focused && initialized) {
      editor.focus();
    } else if (!focused) {
      persistDraftsNow();
    }
  });

  bridge?.onDictationUpdate?.(({ sessionId, phase, text }) => {
    if (phase === "begin") {
      if (!initialized || saving || composing) return false;
      dictationSession = {
        id: sessionId,
        draftId: activeId,
        original: editor.value,
        expectedValue: editor.value,
        start: editor.selectionStart,
        end: editor.selectionEnd,
      };
      syncButtons();
      return true;
    }
    if (!dictationSession || dictationSession.id !== sessionId) return false;
    if (phase === "update" && typeof text === "string") {
      if (composing || activeId !== dictationSession.draftId || editor.value !== dictationSession.expectedValue) {
        dictationSession = null;
        syncButtons();
        return false;
      }
      const before = dictationSession.original.slice(0, dictationSession.start);
      const after = dictationSession.original.slice(dictationSession.end);
      const available = Math.max(0, MAX_NOTE_LENGTH - before.length - after.length);
      const clipped = text.slice(0, available);
      const nextValue = `${before}${clipped}${after}`;
      editor.value = nextValue;
      dictationSession.expectedValue = nextValue;
      const caret = before.length + clipped.length;
      editor.setSelectionRange(caret, caret);
      editor.dispatchEvent(new Event("input"));
      return true;
    }
    if (phase === "cancel") {
      if (activeId === dictationSession.draftId && editor.value === dictationSession.expectedValue) {
        editor.value = dictationSession.original;
        editor.setSelectionRange(dictationSession.start, dictationSession.end);
        editor.dispatchEvent(new Event("input"));
      }
      dictationSession = null;
      syncButtons();
      return true;
    }
    if (phase === "finish") {
      const matched = activeId === dictationSession.draftId && editor.value === dictationSession.expectedValue;
      dictationSession = null;
      syncButtons();
      persistDraftsNow();
      return matched;
    }
    return false;
  });

  syncButtons();
  (async () => {
    const loaded = await bridge?.readDrafts?.().catch(() => []);
    drafts = Array.isArray(loaded) && loaded.length ? loaded.slice(0, MAX_DRAFTS) : [makeDraft()];
    initialized = true;
    selectDraft(drafts[0].id);
    editor.focus();
  })();
})();
