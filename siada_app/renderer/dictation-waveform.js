const restHeight = 2;
const maximumHeight = 18;
const analysisInterval = 50;
const pulseDelay = 80;

export function createWaveform(barCount, random = Math.random) {
  const center = (barCount - 1) / 2;
  const bars = Array.from({ length: barCount }, (_, index) => {
    const distance = Math.abs(index - center);
    return { height: restHeight, distance, release: 260 - 75 * distance / Math.max(1, center) };
  });
  const input = [];
  let pending = [];
  let lastFrame;
  let nextAnalysis = 0;
  let noiseFloor = 0;
  let strength = 0;

  function schedulePulse(time, height) {
    for (const [index, bar] of bars.entries()) {
      // Center bars lead the pulse. Each side gets a small independent delay.
      const steps = Math.floor(bar.distance);
      const delay = steps === 0 ? 0 : steps * (12 + 4 * random()) + 10 * random();
      const envelope = 1 - 0.7 * (bar.distance / Math.max(1, center)) ** 1.55;
      const peak = restHeight + (height - restHeight) * envelope * (0.95 + 0.1 * random());
      pending.push({ index, time: time + pulseDelay + delay, height: Math.min(maximumHeight, peak) });
    }
  }

  function analyze(time) {
    const average = input.reduce((sum, value) => sum + value, 0) / input.length;
    const followRate = average <= noiseFloor + 0.01 ? 0.06 : 0.002;
    noiseFloor = Math.min(0.35, noiseFloor + (average - noiseFloor) * followRate);
    const voice = Math.max(0, average - noiseFloor - 0.006);
    let target = 0;
    if (voice >= 0.1) target = 0.55 + 0.4 * ((voice - 0.1) / 0.9) ** 0.25;
    else if (voice >= 0.03) target = 0.36 + 0.42 * (voice - 0.03) / 0.07;
    strength += (target - strength) * 0.85;

    // Avoid pulsing against a steady noise floor and let stronger syllables set the pace.
    if (voice > 0.07 && random() < Math.min(0.8, voice * 2)) {
      const height = restHeight + (maximumHeight - restHeight) * strength;
      schedulePulse(time, height);
    }
  }

  return (time, volume) => {
    const elapsed = lastFrame === undefined ? 0 : time - lastFrame;
    lastFrame = time;
    input.push(volume);
    if (input.length > 3) input.shift();
    for (const bar of bars) {
      bar.height = restHeight + (bar.height - restHeight) * Math.exp(-elapsed / bar.release);
    }
    if (time >= nextAnalysis) {
      nextAnalysis = time + analysisInterval;
      analyze(time);
    }
    pending = pending.filter((pulse) => {
      if (pulse.time > time) return true;
      const bar = bars[pulse.index];
      bar.height = Math.max(bar.height, pulse.height);
      return false;
    });
    return bars.map((bar) => Math.round(bar.height * 2) / 2);
  };
}
