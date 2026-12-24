import { getBoundingBox, type DOMElement } from '@jrichman/ink';

interface Point { x: number; y: number }
const controls = new WeakMap<NodeJS.WriteStream, Map<DOMElement, ((direction: number) => void) | undefined>>();

/** Share control hit targets with chat selection, scoped to the rendering terminal. */
export function registerMermaidControls(
  stdout: NodeJS.WriteStream, node: DOMElement, onMove?: (direction: number) => void,
): () => void {
  let nodes = controls.get(stdout);
  if (!nodes) { nodes = new Map(); controls.set(stdout, nodes); }
  nodes.set(node, onMove);
  return () => {
    nodes.delete(node);
    if (!nodes.size) controls.delete(stdout);
  };
}

export function isVisibleMermaidTarget(stdout: NodeJS.WriteStream, node: DOMElement | null, point: Point): boolean {
  const { x, y } = point;
  if (!node || x < 0 || x >= (stdout.columns ?? 80) || y < 0 || y >= (stdout.rows ?? 24)) return false;
  const bounds = getBoundingBox(node);
  if (x < bounds.x || x >= bounds.x + bounds.width || y < bounds.y || y >= bounds.y + bounds.height) return false;
  for (let parent = node.parentNode; parent; parent = parent.parentNode) {
    const clip = getBoundingBox(parent);
    if ((parent.style.overflowY === 'scroll' || parent.style.overflowY === 'hidden') &&
      (y < clip.y || y >= clip.y + clip.height)) return false;
    if ((parent.style.overflowX === 'scroll' || parent.style.overflowX === 'hidden') &&
      (x < clip.x || x >= clip.x + clip.width)) return false;
  }
  return true;
}

export function isMermaidControlAt(stdout: NodeJS.WriteStream, point: Point): boolean {
  for (const node of controls.get(stdout)?.keys() ?? []) {
    if (isVisibleMermaidTarget(stdout, node, point)) return true;
  }
  return false;
}

/** Route keyboard movement to the first visible diagram, never to a clipped one. */
export function isFirstVisibleMermaidControl(stdout: NodeJS.WriteStream, target: DOMElement | null): boolean {
  const nodes = [...controls.get(stdout)?.keys() ?? []].filter(node => {
    const bounds = getBoundingBox(node);
    return isVisibleMermaidTarget(stdout, node, { x: Math.max(0, bounds.x), y: bounds.y });
  }).sort((left, right) => getBoundingBox(left).y - getBoundingBox(right).y);
  return Boolean(target && nodes[0] === target);
}

export function moveVisibleMermaid(stdout: NodeJS.WriteStream, direction: number): boolean {
  for (const [node, move] of controls.get(stdout) ?? []) {
    if (move && isFirstVisibleMermaidControl(stdout, node)) { move(direction); return true; }
  }
  return false;
}