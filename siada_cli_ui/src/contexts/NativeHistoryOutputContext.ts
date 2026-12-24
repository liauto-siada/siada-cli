import { createContext } from 'react';

/** Immutable terminal output must include every diagram column without controls. */
export const NativeHistoryOutputContext = createContext(false);