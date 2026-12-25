const TARGET_SAMPLE_RATE = 16000;
// 200 ms at 16 kHz mono 16-bit PCM = 3,200 samples = 6,400 bytes (<= 16,000 bytes).
const CHUNK_SAMPLES = 3200;

class Pcm16WorkletProcessor extends AudioWorkletProcessor {
  constructor() {
    super();
    this.ratio = sampleRate / TARGET_SAMPLE_RATE;
    this.pending = new Int16Array(CHUNK_SAMPLES);
    this.pendingLength = 0;
    this.phase = 0;
    this.sum = 0;
    this.count = 0;
    this.active = true;

    this.port.onmessage = ({ data }) => {
      if (data?.type === "flush") {
        this.emitPending();
        this.active = false;
        this.port.postMessage({ type: "flushed" });
      }
    };
  }

  emitPending() {
    if (!this.pendingLength) return;
    const buffer = new ArrayBuffer(this.pendingLength * 2);
    const view = new DataView(buffer);
    for (let i = 0; i < this.pendingLength; i += 1) {
      view.setInt16(i * 2, this.pending[i], true);
    }
    this.pendingLength = 0;
    this.port.postMessage({ type: "chunk", buffer }, [buffer]);
  }

  pushSample(value) {
    const clamped = Math.max(-1, Math.min(1, value));
    this.pending[this.pendingLength] = clamped < 0
      ? Math.round(clamped * 0x8000)
      : Math.round(clamped * 0x7fff);
    this.pendingLength += 1;
    if (this.pendingLength >= CHUNK_SAMPLES) {
      this.emitPending();
    }
  }

  process(inputs) {
    if (!this.active) return false;
    const channels = inputs[0];
    if (!channels || !channels.length) return true;
    const input = channels[0];
    if (!input || !input.length) return true;

    if (this.ratio === 1) {
      for (let i = 0; i < input.length; i += 1) {
        this.pushSample(input[i]);
      }
      return true;
    }

    for (let i = 0; i < input.length; i += 1) {
      this.sum += input[i];
      this.count += 1;
      this.phase += 1;
      if (this.phase >= this.ratio) {
        this.pushSample(this.sum / this.count);
        this.phase -= this.ratio;
        this.sum = 0;
        this.count = 0;
      }
    }
    return true;
  }
}

registerProcessor("pcm16-worklet", Pcm16WorkletProcessor);
