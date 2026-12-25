import sample from '../public/datasets/sample.json' with { type: 'json' };
import { materializeDataset } from '../public/data-source.js';
import { loadState, storageKey } from '../public/state.js';

export function createInitialState(now = new Date()) {
  return loadState(materializeDataset(sample, now), { fresh: true });
}

export function sampleDataset() {
  return structuredClone(sample);
}

export function useStorage(t, initialState) {
  const storage = new Map(initialState ? [[storageKey(initialState), JSON.stringify(initialState)]] : []);
  const original = Object.getOwnPropertyDescriptor(globalThis, 'localStorage');
  Object.defineProperty(globalThis, 'localStorage', {
    configurable: true,
    value: {
      getItem: (key) => storage.get(key) ?? null,
      setItem: (key, value) => storage.set(key, value),
      removeItem: (key) => storage.delete(key),
    },
  });
  t.after(() => {
    if (original) Object.defineProperty(globalThis, 'localStorage', original);
    else delete globalThis.localStorage;
  });
  return storage;
}