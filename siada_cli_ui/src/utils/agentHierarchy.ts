import stringWidth from 'string-width';
import type { ManagedAgentView } from '../hooks/useManagedAgents.js';

export function agentCaption(agent: ManagedAgentView): string {
  let name = agent.displayName ?? (stringWidth(agent.title) > 32 ? 'Agent' : agent.title);
  if (agent.number) {
    name = name.replace(/^(?:(?:#\s*)?\(?\d+(?:\.\d+)*\)?[.)、:-]?\s+)+/, '') || 'Agent';
  }
  return `${agent.number ? `${agent.number} ` : ''}${name}`;
}

/** Numeric path order keeps 2 before 10 and a parent before its descendants. */
export function compareAgentOrder(left: ManagedAgentView, right: ManagedAgentView): number {
  const root = Number(Boolean(left.parentId)) - Number(Boolean(right.parentId));
  if (root) return root;
  if (left.number && right.number) {
    const a = left.number.split('.').map(Number), b = right.number.split('.').map(Number);
    for (let index = 0; index < Math.min(a.length, b.length); index++) {
      if (a[index] !== b[index]) return a[index] - b[index];
    }
    if (a.length !== b.length) return a.length - b.length;
  }
  return left.agent_id.localeCompare(right.agent_id);
}

/** Use terminal cells, including CJK characters, rather than UTF-16 length. */
export function agentLabel(text: string, width: number): string {
  const clean = text.replace(/[\x00-\x1f\x7f]/g, ' ');
  if (width <= 0) return '';
  if (stringWidth(clean) <= width) return clean;
  let result = '';
  for (const { segment } of new Intl.Segmenter().segment(clean)) {
    if (stringWidth(result + segment) > width - 1) break;
    result += segment;
  }
  return result + '…';
}

export function agentPath(agents: ManagedAgentView[], id: string): ManagedAgentView[] {
  const byId = new Map(agents.map(agent => [agent.agent_id, agent]));
  const path: ManagedAgentView[] = [];
  const seen = new Set<string>();
  let node = byId.get(id);
  while (node && !seen.has(node.agent_id)) {
    seen.add(node.agent_id);
    path.unshift(node);
    node = node.parentId ? byId.get(node.parentId) : undefined;
  }
  return path;
}

export function agentChildren(agents: ManagedAgentView[], id: string): ManagedAgentView[] {
  return agents.filter(agent => agent.parentId === id).sort(compareAgentOrder);
}

export function agentTreeRows(agents: ManagedAgentView[], id: string): Array<{ agent: ManagedAgentView; prefix: string }> {
  const rows: Array<{ agent: ManagedAgentView; prefix: string }> = [];
  const seen = new Set<string>();
  const visit = (parent: string, indent: string) => {
    const children = agentChildren(agents, parent);
    children.forEach((agent, index) => {
      if (seen.has(agent.agent_id)) return;
      seen.add(agent.agent_id);
      const last = index === children.length - 1;
      rows.push({ agent, prefix: indent + (last ? '└─ ' : '├─ ') });
      visit(agent.agent_id, indent + (last ? '   ' : '│  '));
    });
  };
  visit(id, '');
  return rows;
}

export function agentStatusSymbol(status: string): string {
  const symbols: Record<string, string> = {
    idle: '○', completed: '✓', failed: '!', cancelled: '■', stopped: '■', closed: '×',
  };
  return symbols[status] ?? '●';
}