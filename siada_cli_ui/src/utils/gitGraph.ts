export interface GitGraphNode {
  id: string;
  color: number;
}

/** The minimal commit shape needed to build the history graph. */
export interface GitGraphCommit {
  hash: string;
  parents: readonly string[];
}

export interface GitGraphRow {
  hash: string;
  parents: string[];
  /** Lane index of the commit circle. */
  lane: number;
  /** Lanes entering this row from the row above. */
  input: GitGraphNode[];
  /** Lanes leaving this row toward the row below. */
  output: GitGraphNode[];
}

export interface GitGraph {
  rows: GitGraphRow[];
  laneCount: number;
}

export interface GitGraphArt {
  before: string;
  marker: string;
  after: string;
}

const MAX_COLORS = 8;

/**
 * Build swimlanes in the same way as VS Code's Source Control graph:
 * the current lane becomes the first parent, and every additional parent
 * opens a new lane. Lanes are ordered top-to-bottom, newest-first.
 */
export function buildGitGraph(commits: readonly GitGraphCommit[]): GitGraph {
  const rows: GitGraphRow[] = [];
  let input: GitGraphNode[] = [];
  let laneCount = 1;
  let nextColor = 0;
  const allocateColor = () => {
    const color = nextColor % MAX_COLORS;
    nextColor += 1;
    return color;
  };

  for (const commit of commits) {
    const inputIndex = input.findIndex(node => node.id === commit.hash);
    const lane = inputIndex >= 0 ? inputIndex : input.length;
    const output: GitGraphNode[] = [];
    let firstParentAdded = false;

    if (commit.parents.length > 0) {
      for (const node of input) {
        if (node.id === commit.hash) {
          if (!firstParentAdded) {
            output.push({ id: commit.parents[0], color: node.color });
            firstParentAdded = true;
          }
          continue;
        }
        output.push({ ...node });
      }
      for (let index = firstParentAdded ? 1 : 0; index < commit.parents.length; index += 1) {
        output.push({ id: commit.parents[index], color: allocateColor() });
      }
    } else {
      // A root closes its own lane but unrelated lanes must keep flowing.
      for (const node of input) {
        if (node.id !== commit.hash) output.push({ ...node });
      }
    }

    laneCount = Math.max(laneCount, lane + 1, input.length, output.length);
    rows.push({
      hash: commit.hash,
      parents: [...commit.parents],
      lane,
      input: input.map(node => ({ ...node })),
      output,
    });
    input = output;
  }

  return { rows, laneCount };
}

/**
 * Render one row as terminal graph characters. A lane occupies two cells:
 * the node/line column and a connector gutter to its right. The node glyph
 * (`⧳` for commits, `⧲` for merge/working-tree nodes) contains the vertical
 * stroke, so the dot is centered on the line instead of sitting beside it.
 */
export function renderGitGraphRow(row: GitGraphRow, laneCount: number): GitGraphArt {
  const width = Math.max(1, laneCount) * 2;
  const cells = Array.from({ length: width }, () => ' ');
  const markerColumn = row.lane * 2;

  const setLine = (column: number) => {
    if (column < 0 || column >= width || column === markerColumn) return;
    const current = cells[column];
    if (current === ' ' || current === '─') cells[column] = '│';
    else if (current === '│' || current === '┼') cells[column] = '┼';
  };
  const setHorizontal = (column: number) => {
    if (column < 0 || column >= width || column === markerColumn) return;
    const current = cells[column];
    if (current === ' ') cells[column] = '─';
    else if (current === '│') cells[column] = '┼';
  };
  const setCorner = (column: number, character: string) => {
    if (column < 0 || column >= width || column === markerColumn) return;
    cells[column] = character;
  };

  // The node glyph itself contains the vertical stroke, so it occupies the
  // lane column and reads as a dot centered on the line. No separate line is
  // drawn in that column.

  // Mark the first-parent output lane as used even though it did not come
  // from an input lane.
  const matched = new Array(row.output.length).fill(false);
  if (row.output[row.lane]) matched[row.lane] = true;

  for (let index = 0; index < row.input.length; index += 1) {
    const node = row.input[index];
    if (node.id === row.hash) continue;

    // Removing the commit lane keeps every other lane in place when the
    // commit has parents; a root removes the lane entirely, shifting the
    // lanes below it one position to the left.
    let outputIndex = index;
    if (index > row.lane) {
      outputIndex = row.parents.length > 0 ? index : index - 1;
    }
    if (outputIndex >= row.output.length || row.output[outputIndex].id !== node.id) {
      outputIndex = row.output.findIndex(
        (candidate, candidateIndex) => candidateIndex !== row.lane &&
          !matched[candidateIndex] && candidate.id === node.id,
      );
      if (outputIndex < 0) outputIndex = index;
    }
    if (outputIndex < row.output.length && row.output[outputIndex].id === node.id) {
      matched[outputIndex] = true;
    }

    if (outputIndex === index || outputIndex === row.lane) {
      setLine(index * 2);
      continue;
    }

    const start = index * 2;
    const end = outputIndex * 2;
    if (index < outputIndex) {
      setCorner(start, '╰');
      for (let column = start + 1; column < end; column += 1) setHorizontal(column);
      setCorner(end, '╭');
    } else {
      setCorner(start, '╯');
      for (let column = end + 1; column < start; column += 1) setHorizontal(column);
      setCorner(end, '╮');
    }
  }

  // Merge lanes: the same commit appearing more than once in the input
  // means an additional branch closes at this row.
  for (let index = 0; index < row.input.length; index += 1) {
    if (index === row.lane || row.input[index].id !== row.hash) continue;
    if (index > row.lane) {
      setCorner(index * 2, '╯');
      for (let column = row.lane * 2 + 1; column < index * 2; column += 1) {
        setHorizontal(column);
      }
    } else {
      setCorner(index * 2, '╰');
      for (let column = index * 2 + 1; column < row.lane * 2; column += 1) {
        setHorizontal(column);
      }
    }
  }

  // New parent lanes open by branching to the right of the commit.
  const newLanes: number[] = [];
  for (let index = 0; index < row.output.length; index += 1) {
    if (index === row.lane || matched[index]) continue;
    if (index > row.lane) newLanes.push(index);
  }
  if (newLanes.length > 0) {
    const farthest = newLanes[newLanes.length - 1];
    for (const laneIndex of newLanes) {
      setCorner(laneIndex * 2, laneIndex === farthest ? '╮' : '┬');
    }
    for (let column = row.lane * 2 + 1; column < farthest * 2; column += 1) {
      if (cells[column] === '┬' || cells[column] === '╮') continue;
      setHorizontal(column);
    }
  }

  const marker = row.parents.length > 1 ? '⧲' : '⧳';
  return {
    before: cells.slice(0, markerColumn).join(''),
    marker,
    after: cells.slice(markerColumn + 1).join(''),
  };
}

/** The pinned working-tree row is always the first lane. */
export function renderWorkingTreeGraph(laneCount: number): GitGraphArt {
  const width = Math.max(1, laneCount) * 2;
  return {
    before: '',
    marker: '⧲',
    after: ' '.repeat(Math.max(0, width - 1)),
  };
}
