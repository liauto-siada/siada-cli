import { useEffect, useRef, useState } from 'react';
import { getBoundingBox, type DOMElement } from '@jrichman/ink';
import { useKeypress } from './useKeypress.js';

/** Capture the identity and callback at press time, even across roster updates. */
export function useAgentMouseTargets(active = true) {
  const targets = useRef(new Map<string, { node: DOMElement; run: () => void }>());
  const pressed = useRef<{ id: string; run: () => void; x: number; y: number; moved: boolean } | null>(null);
  const [hover, setHover] = useState<string | null>(null);
  useEffect(() => { if (!active) pressed.current = null; }, [active]);
  useKeypress(key => {
    const point = /^\x1b\[<\d+;(\d+);(\d+)[Mm]$/.exec(key.sequence);
    if (!point) return;
    const x = Number(point[1]) - 1, y = Number(point[2]) - 1;
    const hit = [...targets.current].find(([, { node }]) => {
      const box = getBoundingBox(node);
      return x >= box.x && x < box.x + box.width && y >= box.y && y < box.y + box.height;
    });
    if (key.name === 'mousemove') {
      if (pressed.current) pressed.current.moved ||= x !== pressed.current.x || y !== pressed.current.y;
      setHover(hit?.[0] ?? null);
    }
    if (key.name === 'mouseclick') pressed.current = hit ? { id: hit[0], run: hit[1].run, x, y, moved: false } : null;
    if (key.name === 'mouserelease') {
      const action = pressed.current;
      pressed.current = null;
      if (action && !action.moved && x === action.x && y === action.y && action.id === hit?.[0]) action.run();
    }
  }, { isActive: active });
  return {
    hover,
    ref: (id: string, run: () => void) => (node: DOMElement | null) => {
      if (node) targets.current.set(id, { node, run });
      else targets.current.delete(id);
    },
  };
}