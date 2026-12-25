const validId = (value) => Number.isSafeInteger(value) && value > 0;
const createPath = '/api/entries';
const imageCreatePath = '/api/entries/with-images';
export const recordingImages = (message) => (Array.isArray(message?.images) ? message.images.filter(
  (url) => typeof url === 'string' && /^\/api\/(?:recording-images\/[0-9a-f-]{36}\/(?:[1-9]|[12][0-9]|3[0-2])\.(png|jpg|webp)|entries\/[1-9][0-9]*\/images\/[0-9a-f-]{36})$/.test(url),
) : []);
const validTime = (value) => {
  if (value === null) return true;
  if (typeof value !== 'string' || !/^\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}$/.test(value)) return false;
  const date = new Date(value.replace(' ', 'T'));
  if (!Number.isFinite(date.getTime())) return false;
  const fields = [date.getFullYear(), date.getMonth() + 1, date.getDate(),
    date.getHours(), date.getMinutes(), date.getSeconds()];
  return fields.every((part, index) => part === Number(value.match(/\d+/g)[index]));
};

export function entryFromResponse(detail) {
  const entry = detail.entry;
  if (!entry || !validId(entry.id) || !['raw', 'organized'].includes(entry.record_type)
    || typeof entry.content !== 'string' || !entry.content.length
    || !Array.isArray(entry.tags) || !entry.tags.every((tag) => typeof tag === 'string' && tag.trim())
    || !validTime(entry.occurred_time) || !validTime(entry.create_time)
    || entry.create_time === null || typeof entry.important !== 'boolean'
    || typeof entry.important_meaning !== 'string'
    || (entry.record_type === 'organized' ? typeof entry.recording_session_path !== 'string'
      : entry.recording_session_path !== null)) throw new Error('记录响应格式无效。');
  const result = {
    id: String(entry.id), content: entry.content, recordType: entry.record_type,
    occurredAt: entry.occurred_time?.replace(' ', 'T') ?? null,
    recordedAt: entry.create_time.replace(' ', 'T'), important: entry.important,
    whyImportant: entry.important_meaning, kind: '随记', category: '', source: '随手记',
    derived: { summary: '', tags: entry.tags }, sources: detail.sources || [],
    images: recordingImages({ images: detail.images ?? entry.images }),
    markdownImport: detail.markdownImport,
    recordingPath: entry.recording_session_path, formal: true,
    goalId: detail.goal ? String(detail.goal.id) : null, linkedGoal: detail.goal || null,
    linkedTopic: detail.topic || null, linkedReview: detail.review || null,
    linkedTodos: detail.linked_todos,
    applicationReferences: detail.application_references || [],
    attachment: detail.attachment || null,
    applicationGenerationStatus: detail.application_generation_status,
  };
  if (detail.recording) applyRecording(result, detail.recording);
  if (detail.recording_history) result.recordingHistory = [{ messages: archivedMessages(entry.id, detail.recording_history) }];
  return result;
}

export function archivedMessages(entryId, messages) {
  return messages.map((message) => ({
    id: `${entryId}:snapshot:${message.sequence}`, role: message.role,
    text: typeof message.content === 'string' ? message.content : message.content.summary,
    content: message.role === 'assistant' ? message.content : undefined,
    images: recordingImages(message),
    createdAt: message.created_at.replace(' ', 'T'),
  }));
}

export function pendingRecordingFromResponse(snapshot) {
  const first = snapshot.messages?.[0];
  if (first?.role !== 'user' || typeof first.content !== 'string'
    || typeof first.created_at !== 'string' || !validTime(first.created_at)) {
    throw new Error('整理输入响应格式无效。');
  }
  const metadata = snapshot.entryMetadata || {};
  const entry = {
    id: `recording:${snapshot.recordingRunId}`, content: first.content,
    recordedAt: first.created_at.replace(' ', 'T'), occurredAt: null,
    important: metadata.important || false, whyImportant: metadata.important_meaning || '',
    kind: '随记', category: '', source: '随手记', sources: [],
    derived: { summary: '', tags: [] }, formal: true, pendingRecording: true,
    images: recordingImages(first),
  };
  applyRecording(entry, snapshot);
  return entry;
}

export function applyRecording(entry, snapshot) {
  // Completed file snapshots survive daemon restarts without a live run.
  const archived = snapshot?.recordingRunId === null && snapshot.status === 'complete'
    && entry.recordType === 'organized' && typeof entry.recordingPath === 'string';
  if (!snapshot || (!archived && typeof snapshot.recordingRunId !== 'string')
    || !Number.isInteger(snapshot.inputSequence) || !Array.isArray(snapshot.messages)
    || !['checking', 'summarizing', 'awaiting', 'complete', 'error'].includes(snapshot.status)) {
    throw new Error('整理状态响应格式无效。');
  }
  if (entry.recording?.id === snapshot.recordingRunId
    && entry.recording.revision > snapshot.inputSequence) return false;
  const messages = snapshot.messages.map((message) => {
    if (!['user', 'assistant'].includes(message.role) || typeof message.content !== 'string') {
      throw new Error('整理消息格式无效。');
    }
    return { id: `${archived ? `${entry.id}:snapshot` : snapshot.recordingRunId}:${message.sequence}`, role: message.role,
      text: message.content, content: message.role === 'assistant' ? message.content : undefined,
      images: recordingImages(message),
      createdAt: message.created_at.replace(' ', 'T') };
  });
  const pendingQuestion = snapshot.question?.prompt || null;
  if (pendingQuestion && typeof pendingQuestion !== 'string') throw new Error('整理问题无效。');
  const previous = entry.recording;
  entry.recording = {
    id: snapshot.recordingRunId, revision: snapshot.inputSequence, messages,
    status: snapshot.status === 'summarizing' ? 'checking' : snapshot.status,
    hasQuestions: messages.some((message) => message.role === 'assistant'),
    pendingQuestion, interactionId: snapshot.question?.interactionId,
    phase: snapshot.phase, draft: previous?.draft || '',
    result: snapshot.result, ready: previous?.ready || false,
    paused: previous?.paused || false, error: snapshot.error,
  };
  return true;
}

export function createJournalClient({ fetchImpl = globalThis.fetch, EventSourceImpl = globalThis.EventSource } = {}) {
  const subscriptions = new Map();
  const pendingCommands = new Map();
  async function recover(path, method, body, error, onChecking) {
    if (body?.requestId) {
      const receiptPath = `/api/requests/${encodeURIComponent(body.requestId)}`;
      let receipt = await request(receiptPath).catch(() => null);
      if (!receipt && body.saveMode === 'raw' && error.name === 'TimeoutError') {
        onChecking?.();
        const deadline = Date.now() + 60000;
        while (!receipt && Date.now() < deadline) {
          await new Promise(resolve => setTimeout(resolve, 2000));
          receipt = await request(receiptPath).catch(() => null);
        }
        if (!receipt) throw new Error('暂未确认保存结果。请先刷新列表核对记录。');
      }
      if (receipt) {
        if (method === 'POST' && [createPath, imageCreatePath].includes(path)) return receipt;
        if (receipt.runId) return { ...receipt, ...await request(`/api/recording-runs/${receipt.runId}`) };
      }
    }
    throw error;
  }
  async function request(path, method = 'GET', body, onChecking) {
    let upload;
    if (method === 'POST' && path === imageCreatePath && body?.images?.length) {
      const { images, ...metadata } = body;
      upload = new FormData();
      upload.append('metadata', JSON.stringify(metadata));
      for (const image of images) {
        const comma = image.indexOf(',');
        const encoded = image.slice(comma + 1);
        let bytes;
        if (Uint8Array.fromBase64) bytes = Uint8Array.fromBase64(encoded);
        else {
          const binary = atob(encoded);
          bytes = new Uint8Array(binary.length);
          for (let i = 0; i < binary.length; i++) bytes[i] = binary.charCodeAt(i);
        }
        upload.append('images', new Blob([bytes], { type: image.slice(5, image.indexOf(';')) }), 'image');
      }
    }
    let response;
    try {
      response = await fetchImpl(path, {
        method, headers: body === undefined || upload ? {} : { 'Content-Type': 'application/json' },
        body: upload ?? (body === undefined ? undefined : JSON.stringify(body)),
        credentials: 'same-origin', cache: 'no-store', redirect: 'error',
        signal: AbortSignal.timeout(method === 'GET' ? 15000 : 45000),
      });
    } catch (error) {
      // A lost write response is checked by its stable identity before retrying.
      return recover(path, method, body, error, onChecking);
    }
    let result;
    try { result = await response.json(); }
    catch (error) { return recover(path, method, body, error); }
    if (!response.ok) {
      const error = new Error(result.message || `请求失败（${response.status}）。`);
      error.code = result.code;
      if (response.status >= 500) return recover(path, method, body, error);
      throw error;
    }
    return result;
  }
  return {
    request,
    async list(query = {}) {
      const params = new URLSearchParams(Object.entries(query).filter(([, value]) => value !== undefined && value !== ''));
      const result = await request(`/api/entries?${params}`);
      if (!Array.isArray(result.items) || !Number.isInteger(result.total)) throw new Error('记录列表格式无效。');
      return { ...result, entries: result.items.map(entryFromResponse),
        pendingEntries: (result.pendingRecordings || []).filter((run) => run.status !== 'complete')
          .map(pendingRecordingFromResponse) };
    },
    async detail(id) {
      if (String(id).startsWith('recording:')) {
        const snapshot = await request(`/api/recording-runs/${encodeURIComponent(id.slice(10))}`);
        if (snapshot.result?.entry) return this.detail(snapshot.result.entry.id);
        return pendingRecordingFromResponse(snapshot);
      }
      return entryFromResponse(await request(`/api/entries/${id}`));
    },
    async create(body, onChecking) {
      const receipt = await request(body.images?.length ? imageCreatePath : createPath, 'POST', body, onChecking);
      const runId = receipt.recordingRunId || receipt.runId;
      if (receipt.entry) {
        const entry = entryFromResponse(receipt);
        return { entry, recordingId: body.images?.length && runId ? entry.id : null };
      }
      if ((receipt.needsQuestion === true || (body.images?.length && receipt.needsQuestion === false))
        && typeof runId === 'string' && runId) {
        return { entry: null, recordingId: `recording:${runId}` };
      }
      throw new Error('记录保存响应格式无效。');
    },
    async edit(id, changes) { return entryFromResponse(await request(`/api/entries/${id}`, 'PATCH', changes)); },
    async resave(id, changes) {
      const result = await request(`/api/entries/${id}/resave`, 'POST', changes);
      return { ...entryFromResponse(result), productionStatus: result.production_status };
    },
    async meaning(id, important, text) {
      return entryFromResponse(await request(`/api/entries/${id}/meaning`, 'PUT',
        { important, important_meaning: text }));
    },
    async command(entry, action, answer) {
      const recording = entry.recording;
      const payload = { requestId: crypto.randomUUID(), inputSequence: recording.revision,
        ...(action === 'answers' ? { interactionId: recording.interactionId, answer } : {}) };
      const pendingKey = `journal-command:${entry.id}`;
      let previous = pendingCommands.get(pendingKey);
      try { previous ||= JSON.parse(localStorage.getItem(pendingKey)); } catch {}
      const stable = previous?.action === action && previous.payload.answer === payload.answer
        ? previous.payload : payload;
      pendingCommands.set(pendingKey, { action, payload: stable });
      try { localStorage.setItem(pendingKey, JSON.stringify({ action, payload: stable })); } catch {}
      const result = await request(`/api/recording-runs/${recording.id}/${action}`, 'POST', stable);
      if (result.code) {
        applyRecording(entry, result);
        pendingCommands.delete(pendingKey);
        try { localStorage.removeItem(pendingKey); } catch {}
        return result;
      }
      applyRecording(entry, result);
      pendingCommands.delete(pendingKey);
      try { localStorage.removeItem(pendingKey); } catch {}
      return result;
    },
    subscribe(entry, onUpdate, onError, onQuestionPreview = () => {}) {
      this.unsubscribe(entry.id);
      const runId = entry.recording.id;
      entry.recording.ready = false;
      const source = new EventSourceImpl(`/api/events?recordingRunId=${encodeURIComponent(runId)}`);
      subscriptions.set(entry.id, source);
      let chain = Promise.resolve();
      source.onmessage = (event) => {
        chain = chain.then(async () => {
          if (subscriptions.get(entry.id) !== source) return;
          const data = JSON.parse(event.data);
          if (data.type === 'subscription.ready') {
            entry.recording.ready = true;
            onUpdate(entry);
          } else if (data.type === 'recording.question_preview') {
            const recording = entry.recording;
            if (data.runId === runId && recording.id === runId
              && data.inputSequence === recording.revision && recording.status === 'checking'
              && recording.phase === 'question' && typeof data.text === 'string') {
              onQuestionPreview(data.text);
            }
          } else if (data.type === 'recording.snapshot' || data.type === 'recording.updated'
            || data.type === 'run.updated' || data.type === 'run.input_required') {
            const snapshot = data.type === 'recording.snapshot' ? data.run
              : await request(`/api/recording-runs/${runId}`);
            if (subscriptions.get(entry.id) !== source) return;
            applyRecording(entry, snapshot);
            const result = snapshot.result?.entry;
            if (snapshot.status === 'complete' && result && (entry.pendingRecording
              || (entry.id === String(result.id) && entry.recordType !== result.record_type))) {
              const completed = await this.detail(result.id);
              if (subscriptions.get(entry.id) !== source) return;
              completed.recording = entry.recording;
              onUpdate(completed);
            } else onUpdate(entry);
            if (snapshot.status === 'complete') this.unsubscribe(entry.id);
          } else if (data.type === 'subscription.reset' || data.type === 'subscription.closed') {
            this.unsubscribe(entry.id);
            onQuestionPreview('');
            onError(new Error('整理连接已关闭，请重新打开。'));
          }
        }).catch(onError);
      };
      source.onerror = () => {
        if (subscriptions.get(entry.id) !== source) return;
        entry.recording.ready = false;
        onQuestionPreview('');
        onError(new Error('整理连接中断，正在重新连接。'));
      };
    },
    unsubscribe(id) { subscriptions.get(id)?.close(); subscriptions.delete(id); },
    close() { for (const id of subscriptions.keys()) this.unsubscribe(id); },
  };
}