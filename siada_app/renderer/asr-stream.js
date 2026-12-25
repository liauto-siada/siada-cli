export const MAX_ASR_CHUNK_BYTES = 16_000;
const BASE_FINISH_TIMEOUT_MS = 10_000;
const MAX_FINISH_TIMEOUT_MS = 25_000;
const MAX_PENDING_CHUNKS = 120;
const MAX_RECONNECTS = 10;
const BASE_RECONNECT_DELAY_MS = 300;
const MAX_RECONNECT_DELAY_MS = 2_000;

export function computeFinishTimeoutMs(durationMs) {
  const safeMs = Math.max(0, Number.isFinite(durationMs) ? durationMs : 0);
  return Math.min(MAX_FINISH_TIMEOUT_MS, BASE_FINISH_TIMEOUT_MS + Math.ceil(safeMs / 60_000) * 1_000);
}

export function joinTranscriptSegments(prefix, next) {
  const left = (prefix || "").trim();
  const right = (next || "").trim();
  if (!left) return right;
  if (!right) return left;
  if (/[A-Za-z0-9]$/.test(left) && /^[A-Za-z0-9]/.test(right)) {
    return `${left} ${right}`;
  }
  return `${left}${right}`;
}

export function buildAsrStreamUrl(baseUrl, { cluster = "volc.bigasr.sauc.duration", format = "pcm", requestId } = {}) {
  const url = new URL(baseUrl);
  if (!url.searchParams.has("cluster") && cluster) url.searchParams.set("cluster", cluster);
  if (!url.searchParams.has("format") && format) url.searchParams.set("format", format);
  if (!url.searchParams.has("BCS-APIHub-RequestId")) {
    const id = requestId || (globalThis.crypto?.randomUUID?.() ?? `${Date.now()}-${Math.random().toString(16).slice(2)}`);
    url.searchParams.set("BCS-APIHub-RequestId", id);
  }
  return {
    url: url.toString(),
    requestId: url.searchParams.get("BCS-APIHub-RequestId"),
    cluster: url.searchParams.get("cluster"),
    host: url.host,
  };
}

function nowMs() {
  return globalThis.performance ? performance.now() : Date.now();
}

function msSince(start, end = nowMs()) {
  return start == null ? null : Math.round((end - start) * 10) / 10;
}

function logTiming(event, fields) {
  console.info("[asr-timing]", JSON.stringify({ event, ...fields }));
}

function closeErrorMessage(code, reason) {
  if (code === 1008) return "握手期间音频缓冲超限（1008），请重试。";
  if (code === 1011) return "语音识别上游连接失败或超时（1011），请重试。";
  return reason ? `语音识别连接中断（${code}：${reason}）。` : `语音识别连接中断（${code}），请重试。`;
}

export function createAsrStream({
  url,
  cluster,
  onPartial,
  onError,
  WebSocketImpl = globalThis.WebSocket,
  maxReconnects = MAX_RECONNECTS,
  reconnectDelayMs = BASE_RECONNECT_DELAY_MS,
}) {
  const initialTarget = buildAsrStreamUrl(url, { cluster, format: "pcm" });
  const createdAt = nowMs();

  const pending = [];
  let ws = null;
  let activeTarget = initialTarget;
  let closed = false;
  let cancelled = false;
  let endRequested = false;
  let endSent = false;
  let committedText = "";
  let committedUtterances = [];
  let committedDuration = 0;
  let segmentText = "";
  let segmentUtterances = [];
  let segmentDuration = 0;
  let reconnectCount = 0;
  let reconnectTimer = null;
  let finishTimer = null;
  let resolveFinish;
  let rejectFinish;
  let fatalError;

  let openAt = null;
  let firstChunkAt = null;
  let firstMessageAt = null;
  let firstTextAt = null;
  let fileEndRequestedAt = null;
  let fileEndSentAt = null;
  let chunksSent = 0;
  let bytesSent = 0;
  let messagesReceived = 0;

  const finishPromise = new Promise((resolve, reject) => {
    resolveFinish = resolve;
    rejectFinish = reject;
  });
  // Avoid unhandled rejections when an error happens before finish() is awaited.
  finishPromise.catch(() => {});

  function combinedText() {
    return joinTranscriptSegments(committedText, segmentText);
  }

  function combinedUtterances() {
    return segmentUtterances.length
      ? [...committedUtterances, ...segmentUtterances]
      : committedUtterances;
  }

  function combinedDuration() {
    return committedDuration + segmentDuration;
  }

  function commitCurrentSegment() {
    if (segmentText.trim()) {
      committedText = joinTranscriptSegments(committedText, segmentText);
    }
    if (segmentUtterances.length) {
      committedUtterances = [...committedUtterances, ...segmentUtterances];
    }
    committedDuration += segmentDuration;
    segmentText = "";
    segmentUtterances = [];
    segmentDuration = 0;
  }

  function fail(message) {
    if (fatalError || cancelled) return;
    fatalError = new Error(message);
    clearTimeout(finishTimer);
    clearTimeout(reconnectTimer);
    reconnectTimer = null;
    logTiming("ws_fail", {
      requestId: activeTarget.requestId,
      message,
      sinceWsInitMs: msSince(createdAt),
      wsConnectMs: openAt == null ? null : msSince(createdAt, openAt),
      chunksSent,
      bytesSent,
      reconnectCount,
    });
    onError?.(fatalError);
    rejectFinish(fatalError);
    if (ws && (ws.readyState === WebSocketImpl.OPEN || ws.readyState === WebSocketImpl.CONNECTING)) {
      try { ws.close(1000, "client error"); } catch {}
    }
  }

  function sendChunkBytes(bytes) {
    for (let offset = 0; offset < bytes.byteLength; offset += MAX_ASR_CHUNK_BYTES) {
      const slice = bytes.subarray(offset, Math.min(offset + MAX_ASR_CHUNK_BYTES, bytes.byteLength));
      ws.send(slice);
      chunksSent += 1;
      bytesSent += slice.byteLength;
    }
  }

  function flushQueue() {
    if (!ws || ws.readyState !== WebSocketImpl.OPEN || cancelled) return;
    while (pending.length) {
      sendChunkBytes(pending.shift());
    }
    if (endRequested && !endSent) {
      endSent = true;
      fileEndSentAt = nowMs();
      ws.send("FILE_END");
      logTiming("file_end_sent", {
        requestId: activeTarget.requestId,
        sinceWsInitMs: msSince(createdAt, fileEndSentAt),
        queueWaitMs: msSince(fileEndRequestedAt, fileEndSentAt),
        chunksSent,
        bytesSent,
        reconnectCount,
      });
    }
  }

  function canReconnect(code) {
    if (cancelled || endRequested || fatalError) return false;
    if (code === 1008) return false;
    return reconnectCount < maxReconnects;
  }

  function connectSocket(target) {
    activeTarget = target;
    closed = false;
    let socketHadError = false;
    logTiming("ws_init", {
      requestId: target.requestId,
      host: target.host,
      cluster: target.cluster,
      reconnectCount,
    });
    const socket = new WebSocketImpl(target.url);
    socket.binaryType = "arraybuffer";
    ws = socket;

    socket.addEventListener("open", () => {
      if (ws !== socket) return;
      if (openAt == null) openAt = nowMs();
      logTiming("ws_open", {
        requestId: target.requestId,
        wsConnectMs: msSince(createdAt),
        queuedChunks: pending.length,
        reconnectCount,
      });
      if (cancelled) {
        try { socket.close(1000, "cancelled"); } catch {}
        return;
      }
      flushQueue();
    });

    socket.addEventListener("message", (event) => {
      if (ws !== socket || cancelled || typeof event.data !== "string") return;
      const msgAt = nowMs();
      messagesReceived += 1;
      let payload;
      try {
        payload = JSON.parse(event.data);
      } catch {
        return;
      }
      if (payload?.success === false) {
        fail(payload.msg ? `语音识别失败：${payload.msg}` : "语音识别服务返回错误。");
        return;
      }
      if (typeof payload?.audio_info?.duration === "number") {
        segmentDuration = payload.audio_info.duration;
      }
      if (firstMessageAt == null) {
        firstMessageAt = msgAt;
        logTiming("first_msg", {
          requestId: target.requestId,
          sinceWsInitMs: msSince(createdAt, msgAt),
          sinceWsOpenMs: msSince(openAt, msgAt),
          sinceFirstChunkMs: msSince(firstChunkAt, msgAt),
          audioDurationMs: combinedDuration(),
          textLen: typeof payload?.result?.text === "string" ? payload.result.text.length : 0,
        });
      }
      if (payload?.result && typeof payload.result.text === "string") {
        segmentText = payload.result.text;
        const fullText = combinedText();
        if (firstTextAt == null && fullText.trim()) {
          firstTextAt = msgAt;
          logTiming("first_text", {
            requestId: target.requestId,
            sinceWsInitMs: msSince(createdAt, msgAt),
            sinceWsOpenMs: msSince(openAt, msgAt),
            sinceFirstChunkMs: msSince(firstChunkAt, msgAt),
            audioDurationMs: combinedDuration(),
            textLen: fullText.length,
          });
        }
        if (Array.isArray(payload.result.utterances)) {
          segmentUtterances = payload.result.utterances;
        }
        onPartial?.({
          text: fullText,
          utterances: combinedUtterances(),
          duration: combinedDuration(),
        });
      }
    });

    socket.addEventListener("error", () => {
      if (ws !== socket || cancelled || closed) return;
      socketHadError = true;
      // Let close handler decide whether to seamlessly reconnect during a long session.
      if (!canReconnect(1006)) {
        fail("无法连接实时语音识别服务，请检查服务地址和网络。");
      }
    });

    socket.addEventListener("close", (event) => {
      if (ws !== socket) return;
      closed = true;
      const closedAt = nowMs();
      clearTimeout(finishTimer);
      logTiming("ws_close", {
        requestId: target.requestId,
        code: event.code,
        totalMs: msSince(createdAt, closedAt),
        wsConnectMs: openAt == null ? null : msSince(createdAt, openAt),
        firstMsgMs: firstMessageAt == null ? null : msSince(createdAt, firstMessageAt),
        firstTextMs: firstTextAt == null ? null : msSince(createdAt, firstTextAt),
        fileEndToCloseMs: fileEndSentAt == null ? null : msSince(fileEndSentAt, closedAt),
        chunksSent,
        bytesSent,
        messagesReceived,
        reconnectCount,
        finalTextLen: combinedText().length,
      });
      if (cancelled || fatalError) return;
      if (endRequested) {
        const finalText = combinedText();
        if (event.code === 1000 || (endSent && finalText)) {
          resolveFinish({
            text: finalText,
            utterances: combinedUtterances(),
            duration: combinedDuration(),
          });
        } else {
          fail(closeErrorMessage(event.code, event.reason));
        }
        return;
      }
      // Mid-session disconnect (e.g. upstream duration limit or transient drop): preserve transcript and resume.
      if (canReconnect(event.code) && (committedText || segmentText || openAt != null)) {
        commitCurrentSegment();
        reconnectCount += 1;
        const delay = Math.min(MAX_RECONNECT_DELAY_MS, reconnectDelayMs * (2 ** (reconnectCount - 1)));
        logTiming("ws_reconnect", {
          requestId: target.requestId,
          code: event.code,
          reconnectCount,
          delayMs: delay,
          committedChars: committedText.length,
        });
        reconnectTimer = setTimeout(() => {
          reconnectTimer = null;
          if (cancelled || fatalError) return;
          if (endRequested) {
            resolveFinish({
              text: combinedText(),
              utterances: combinedUtterances(),
              duration: combinedDuration(),
            });
            return;
          }
          const nextTarget = buildAsrStreamUrl(url, { cluster, format: "pcm" });
          connectSocket(nextTarget);
        }, delay);
        return;
      }
      if (event.code === 1000 && !socketHadError) {
        resolveFinish({
          text: combinedText(),
          utterances: combinedUtterances(),
          duration: combinedDuration(),
        });
      } else {
        fail(socketHadError && openAt == null
          ? "无法连接实时语音识别服务，请检查服务地址和网络。"
          : closeErrorMessage(event.code, event.reason));
      }
    });
  }

  connectSocket(initialTarget);

  return {
    get requestId() {
      return activeTarget.requestId;
    },

    sendAudio(buffer) {
      if (cancelled || endRequested || fatalError) return;
      const bytes = buffer instanceof Uint8Array ? buffer : new Uint8Array(buffer);
      if (!bytes.byteLength) return;
      if (firstChunkAt == null) {
        firstChunkAt = nowMs();
        logTiming("first_chunk", {
          requestId: activeTarget.requestId,
          bytes: bytes.byteLength,
          sinceWsInitMs: msSince(createdAt, firstChunkAt),
          wsOpen: Boolean(ws && ws.readyState === WebSocketImpl.OPEN),
        });
      }
      if (ws && ws.readyState === WebSocketImpl.OPEN) {
        sendChunkBytes(bytes);
      } else if ((ws && ws.readyState === WebSocketImpl.CONNECTING) || reconnectTimer != null) {
        for (let offset = 0; offset < bytes.byteLength; offset += MAX_ASR_CHUNK_BYTES) {
          if (pending.length >= MAX_PENDING_CHUNKS) break;
          pending.push(bytes.slice(offset, Math.min(offset + MAX_ASR_CHUNK_BYTES, bytes.byteLength)));
        }
      }
    },

    finish() {
      if (cancelled) return Promise.resolve({ text: "", utterances: [], duration: 0 });
      if (fatalError) return Promise.reject(fatalError);
      endRequested = true;
      fileEndRequestedAt = nowMs();
      if (reconnectTimer != null) {
        clearTimeout(reconnectTimer);
        reconnectTimer = null;
        resolveFinish({
          text: combinedText(),
          utterances: combinedUtterances(),
          duration: combinedDuration(),
        });
        return finishPromise;
      }
      flushQueue();
      if (closed) {
        resolveFinish({
          text: combinedText(),
          utterances: combinedUtterances(),
          duration: combinedDuration(),
        });
      } else if (!finishTimer) {
        const timeoutMs = computeFinishTimeoutMs(combinedDuration());
        finishTimer = setTimeout(() => {
          if (!closed && !cancelled && !fatalError) {
            logTiming("finish_timeout", { requestId: activeTarget.requestId, timeoutMs });
            try { ws?.close(1000, "timeout"); } catch {}
            resolveFinish({
              text: combinedText(),
              utterances: combinedUtterances(),
              duration: combinedDuration(),
            });
          }
        }, timeoutMs);
      }
      return finishPromise;
    },

    cancel() {
      cancelled = true;
      clearTimeout(finishTimer);
      clearTimeout(reconnectTimer);
      reconnectTimer = null;
      pending.length = 0;
      if (ws && (ws.readyState === WebSocketImpl.OPEN || ws.readyState === WebSocketImpl.CONNECTING)) {
        try { ws.close(1000, "cancelled"); } catch {}
      }
    },
  };
}

export function createDemoAsrStream({ onPartial }) {
  const segments = ["这是本地演示", "这是本地演示的实时", "这是本地演示的实时语音转录结果。"];
  let index = 0;
  let cancelled = false;
  let latestText = "";
  let receivedBytes = 0;
  let timer;

  function emitNext() {
    if (cancelled || index >= segments.length) return;
    latestText = segments[index];
    index += 1;
    onPartial?.({
      text: latestText,
      utterances: [{ definite: index === segments.length, text: latestText }],
      duration: Math.round((receivedBytes / 32000) * 1000),
    });
  }

  return {
    sendAudio(buffer) {
      if (cancelled) return;
      receivedBytes += buffer.byteLength;
      if (!timer && receivedBytes > 0) {
        emitNext();
        timer = setInterval(() => {
          emitNext();
          if (index >= segments.length) clearInterval(timer);
        }, 350);
      }
    },

    async finish() {
      clearInterval(timer);
      if (cancelled) return { text: "", utterances: [], duration: 0 };
      if (receivedBytes === 0) return { text: "", utterances: [], duration: 0 };
      latestText = segments[segments.length - 1];
      onPartial?.({
        text: latestText,
        utterances: [{ definite: true, text: latestText }],
        duration: Math.round((receivedBytes / 32000) * 1000),
      });
      return {
        text: latestText,
        utterances: [{ definite: true, text: latestText }],
        duration: Math.round((receivedBytes / 32000) * 1000),
      };
    },

    cancel() {
      cancelled = true;
      clearInterval(timer);
    },
  };
}
