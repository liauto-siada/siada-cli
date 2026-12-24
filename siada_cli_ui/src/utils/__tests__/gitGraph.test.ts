import { describe, expect, it } from 'vitest';
import {
  buildGitGraph,
  renderGitGraphRow,
  renderWorkingTreeGraph,
  type GitGraphRow,
} from '../gitGraph.js';

const c = (hash: string, ...parents: string[]) => ({ hash, parents });

function art(row: GitGraphRow, laneCount: number): string {
  const value = renderGitGraphRow(row, laneCount);
  return `${value.before}${value.marker}${value.after}`;
}

describe('Git history graph', () => {
  it('keeps a linear history on one continuous lane', () => {
    const graph = buildGitGraph([
      c('a', 'b'),
      c('b', 'c'),
      c('c'),
    ]);

    expect(graph.laneCount).toBe(1);
    expect(graph.rows.map(row => row.lane)).toEqual([0, 0, 0]);
    expect(graph.rows.map(row => art(row, graph.laneCount))).toEqual([
      '⧳ ',
      '⧳ ',
      '⧳ ',
    ]);
  });

  it('renders a merge branch and closes it at the merge base', () => {
    const graph = buildGitGraph([
      c('merge', 'a', 'b'),
      c('b', 'c'),
      c('a', 'c'),
      c('c'),
    ]);

    expect(graph.laneCount).toBe(2);
    expect(graph.rows.map(row => row.lane)).toEqual([0, 1, 0, 0]);
    expect(graph.rows[0].output.map(node => node.id)).toEqual(['a', 'b']);
    expect(graph.rows[1].output.map(node => node.id)).toEqual(['a', 'c']);
    expect(graph.rows[2].output.map(node => node.id)).toEqual(['c', 'c']);

    expect(graph.rows.map(row => art(row, graph.laneCount))).toEqual([
      '⧲─╮ ',
      '│ ⧳ ',
      '⧳ │ ',
      '⧳─╯ ',
    ]);
  });

  it('branches to every parent of an octopus merge', () => {
    const graph = buildGitGraph([
      c('merge', 'a', 'b', 'c'),
      c('b'),
      c('c'),
      c('a'),
    ]);

    expect(graph.laneCount).toBe(3);
    expect(art(graph.rows[0], graph.laneCount)).toBe('⧲─┬─╮ ');
  });

  it('keeps the lane line for a lone root commit', () => {
    const graph = buildGitGraph([c('root')]);
    expect(graph.laneCount).toBe(1);
    expect(art(graph.rows[0], graph.laneCount)).toBe('⧳ ');
  });

  it('keeps the working tree on the first lane', () => {
    expect(renderWorkingTreeGraph(1)).toEqual({
      before: '', marker: '⧲', after: ' ',
    });
    expect(renderWorkingTreeGraph(3)).toEqual({
      before: '', marker: '⧲', after: '     ',
    });
  });

  it('handles an empty history', () => {
    const graph = buildGitGraph([]);
    expect(graph.rows).toEqual([]);
    expect(graph.laneCount).toBe(1);
  });
});
