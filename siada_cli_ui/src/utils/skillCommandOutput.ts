// Saved transcripts can still contain the old reload checkmark and tool marker.
const SKILL_COMMAND_HEADING = /^(?:[▶►]\s*TOOL\s*USE\s*)?(?:✓ )?(Skills \(\d+\):|Skills reloaded \(\d+ loaded(?:, \d+ errors)?\)|No skills found\.)(?:\r?\n|$)/i;

export function parseSkillCommandOutput(content: string): { heading: string; body: string } | null {
  const text = content.trim();
  const match = text.match(SKILL_COMMAND_HEADING);
  return match ? { heading: match[1], body: text.slice(match[0].length) } : null;
}