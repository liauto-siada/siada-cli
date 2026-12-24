export interface CacheUsage {
  cache_read: number;
  prompt_total: number;
}

export interface AgentCacheUsage extends CacheUsage {
  session_id: string;
  agent_id: string;
}

function parseCacheUsage(value: unknown): CacheUsage | null {
  if (!value || typeof value !== 'object') return null;
  const { cache_read, prompt_total } = value as Partial<CacheUsage>;
  if (typeof cache_read !== 'number' || !Number.isSafeInteger(cache_read) || cache_read < 0 ||
      typeof prompt_total !== 'number' || !Number.isSafeInteger(prompt_total) || prompt_total <= 0 ||
      cache_read > prompt_total) {
    return null;
  }
  return { cache_read, prompt_total };
}

export function mergeCacheUsage(
  previous: Map<string, AgentCacheUsage>, sessionId: string | null, value: unknown,
): Map<string, AgentCacheUsage> {
  const usage = parseCacheUsage(value);
  if (!usage || !sessionId) return previous;
  const { session_id, agent_id } = value as Partial<AgentCacheUsage>;
  if (session_id !== sessionId || typeof agent_id !== 'string' || !agent_id) return previous;
  const current = previous.get(agent_id);
  // Every accepted sample increases prompt_total, so absolute snapshots can be
  // compared without relying on arrival order or per-run identities.
  if (current?.session_id === sessionId && current.prompt_total >= usage.prompt_total) return previous;
  return new Map(previous).set(agent_id, { session_id, agent_id, ...usage });
}

export function cacheHitForAgent(
  usageByAgent: ReadonlyMap<string, AgentCacheUsage> | undefined, sessionId: string | null,
  agentId: string | null, snapshot?: CacheUsage | null,
): number | null {
  const key = agentId ?? sessionId;
  const entry = key ? usageByAgent?.get(key) : undefined;
  const live = entry?.session_id === sessionId ? entry : undefined;
  const saved = parseCacheUsage(snapshot);
  const usage = live && (!saved || live.prompt_total >= saved.prompt_total) ? live : saved;
  return usage ? 100 * usage.cache_read / usage.prompt_total : null;
}