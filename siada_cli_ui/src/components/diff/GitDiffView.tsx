import React, { useEffect, useMemo, useRef, useState } from 'react';
import { Box, Text, getBoundingBox, type DOMElement } from '@jrichman/ink';
import { useKeypress } from '../../hooks/useKeypress.js';
import { useMouseTracking } from '../../hooks/useMouseTracking.js';
import type { DiffFileSummary, DiffViewState } from '../../hooks/useAcp/types.js';
import { gitDiffLines, middleTruncate, sliceByWidth } from '../../utils/gitDiff.js';
import { buildGitGraph, renderGitGraphRow, renderWorkingTreeGraph } from '../../utils/gitGraph.js';
import { colors } from '../../utils/colors.js';
import { sanitizeTerminalText } from '../../utils/programStatus.js';
import { useThemeVersion } from '../../themes/index.js';
import stringWidth from '../../utils/terminalWidth.js';

type PatchTone = 'meta' | 'hunk' | 'add' | 'remove' | 'context';

type DisplayRow =
  | { kind: 'file'; file: DiffFileSummary; fileIndex: number }
  | { kind: 'patch'; file: DiffFileSummary; text: string; tone: PatchTone }
  | { kind: 'note'; file: DiffFileSummary; text: string; tone: 'muted' | 'error' };

const STATUS_COLORS: Record<DiffFileSummary['status'], string> = {
  M: colors.warning,
  A: colors.success,
  D: colors.error,
  R: colors.info,
};

const PATCH_COLORS: Record<PatchTone, string | undefined> = {
  meta: colors.content.tertiary,
  hunk: colors.info,
  add: colors.diff.addedSign,
  remove: colors.diff.removedSign,
  context: colors.content.secondary,
};

function patchTone(kind: string): PatchTone {
  if (kind === 'header') return 'meta';
  if (kind === 'hunk') return 'hunk';
  if (kind === 'add') return 'add';
  if (kind === 'remove') return 'remove';
  return 'context';
}

function fileSummary(files: DiffFileSummary[]): string {
  if (files.length === 0) return '0 files';
  const additions = files.reduce((total, file) => total + file.additions, 0);
  const deletions = files.reduce((total, file) => total + file.deletions, 0);
  const added = files.filter(file => file.status === 'A').length;
  const binary = files.filter(file => file.binary).length;
  return [
    `${files.length} ${files.length === 1 ? 'file' : 'files'}`,
    `+${additions} −${deletions}`,
    added > 0 ? `${added} new` : '',
    binary > 0 ? `${binary} binary` : '',
  ].filter(Boolean).join(' · ');
}

function commitRefs(refs: string): string {
  if (!refs) return '';
  const names = refs.split(',').map(ref => ref.trim()).filter(Boolean).map(ref =>
    ref.startsWith('HEAD -> ') ? ref.slice('HEAD -> '.length)
      : ref === 'HEAD' ? 'HEAD' : ref);
  return [...new Set(names)].join(' · ');
}

function relativeTime(seconds: number): string {
  if (!Number.isFinite(seconds) || seconds <= 0) return '';
  const elapsed = Math.max(0, Math.floor(Date.now() / 1000) - seconds);
  if (elapsed < 60) return 'now';
  if (elapsed < 3600) return `${Math.floor(elapsed / 60)}m`;
  if (elapsed < 86400) return `${Math.floor(elapsed / 3600)}h`;
  if (elapsed < 86400 * 30) return `${Math.floor(elapsed / 86400)}d`;
  if (elapsed < 86400 * 365) return `${Math.floor(elapsed / (86400 * 30))}mo`;
  return `${Math.floor(elapsed / (86400 * 365))}y`;
}

export function GitDiffView({ view, width, height, onClose, onToggleFile, onToggleAll,
  onSelectCommit, onShowWorkingTree,
  docked = false, focused = true, onFocus, onBlur }: {
  view: DiffViewState;
  width: number;
  height: number;
  onClose: () => void;
  onToggleFile: (path: string) => void;
  onToggleAll: (expand: boolean) => void;
  onSelectCommit: (commit: string) => void;
  onShowWorkingTree: () => void;
  docked?: boolean;
  focused?: boolean;
  onFocus?: () => void;
  onBlur?: () => void;
}) {
  useThemeVersion();
  useMouseTracking();
  const [selected, setSelected] = useState(0);
  const [scrollTop, setScrollTop] = useState(0);
  const [scrollLeft, setScrollLeft] = useState(0);
  const [hovered, setHovered] = useState<string | null>(null);
  const [section, setSection] = useState<'files' | 'history'>('files');
  const [selectedCommit, setSelectedCommit] = useState(0);
  const [historyScrollTop, setHistoryScrollTop] = useState(0);
  const [historyCollapsed, setHistoryCollapsed] = useState(false);
  const rootRef = useRef<DOMElement | null>(null);
  const scrollbarRef = useRef<DOMElement | null>(null);
  const historyBoxRef = useRef<DOMElement | null>(null);
  const historyToggleRef = useRef<DOMElement | null>(null);
  const workingTreeRowRef = useRef<DOMElement | null>(null);
  const historyRowRefs = useRef(new Map<string, DOMElement>());
  const rowRefs = useRef(new Map<string, DOMElement>());
  const closeRef = useRef<DOMElement | null>(null);
  const toggleAllRef = useRef<DOMElement | null>(null);
  const pressed = useRef<{ path: string; x: number; y: number; moved: boolean } | null>(null);
  const draggingBar = useRef(false);
  const commits = view.commits ?? null;
  const hasHistory = Array.isArray(commits) && commits.length > 0;
  const scope = view.scope ?? 'working';
  const commitFiles = view.commitFiles ?? {};
  const scopeFilesState = scope === 'working' ? null : commitFiles[scope];
  const scopeLoading = scope !== 'working'
    && (scopeFilesState === undefined || scopeFilesState === 'loading');
  const scopeError = scope !== 'working' && scopeFilesState
    && typeof scopeFilesState === 'object' && !Array.isArray(scopeFilesState)
    ? scopeFilesState.error : null;
  const files = scope === 'working' ? view.files
    : (Array.isArray(scopeFilesState) ? scopeFilesState : null);
  const allExpanded = Boolean(files?.length
    && files.every(file => view.expanded.includes(`${scope}:${file.path}`)));
  const scopeCommit = commits?.find(commit => commit.hash === scope) ?? null;
  const graph = useMemo(() => buildGitGraph(commits ?? []), [commits]);
  const graphRows = useMemo(
    () => new Map(graph.rows.map(row => [row.hash, row])),
    [graph],
  );

  const countsWidth = useMemo(() => {
    let widest = 0;
    for (const file of files ?? []) {
      const label = file.binary ? 'bin'
        : [file.additions > 0 ? `+${file.additions}` : '',
          file.deletions > 0 ? `−${file.deletions}` : ''].filter(Boolean).join(' ');
      widest = Math.max(widest, stringWidth(label));
    }
    return widest;
  }, [files]);
  const pathBudget = Math.max(6, width - 5 - countsWidth);
  const patchWidth = Math.max(4, width - 3);

  const rows = useMemo<DisplayRow[]>(() => {
    if (!files) return [];
    const display: DisplayRow[] = [];
    files.forEach((file, fileIndex) => {
      display.push({ kind: 'file', file, fileIndex });
      const key = `${scope}:${file.path}`;
      if (!view.expanded.includes(key)) return;
      if (file.binary) {
        display.push({ kind: 'note', file, text: 'Binary file — no text diff.', tone: 'muted' });
        return;
      }
      const patch = view.patches[key];
      if (!patch || patch.loading) {
        display.push({ kind: 'note', file, text: 'Loading diff…', tone: 'muted' });
        return;
      }
      if (patch.error) {
        display.push({
          kind: 'note', file, tone: 'error',
          text: patch.content || 'Unable to read this file.',
        });
        return;
      }
      if (!patch.content.trim()) {
        display.push({ kind: 'note', file, text: 'No text changes.', tone: 'muted' });
        return;
      }
      for (const row of gitDiffLines(patch.content)) {
        display.push({ kind: 'patch', file, text: row.text, tone: patchTone(row.kind) });
      }
    });
    return display;
  }, [files, scope, view.expanded, view.patches]);

  const legacy = commits === null && view.files === null;
  const legacyText = view.content === null ? 'Reading Git diff…'
    : view.content || 'No changes detected.';
  const legacyRows = useMemo(
    () => (legacy ? gitDiffLines(legacyText) : []),
    [legacy, legacyText],
  );

  const maximumLineWidth = useMemo(() => {
    let widest = 0;
    if (legacy) {
      for (const row of legacyRows) widest = Math.max(widest, stringWidth(row.text));
    } else {
      for (const row of rows) {
        if (row.kind === 'patch') widest = Math.max(widest, stringWidth(`  ${row.text}`));
      }
    }
    return widest;
  }, [legacy, legacyRows, rows]);
  const maxHorizontal = Math.max(0, maximumLineWidth - patchWidth);
  const horizontal = Math.min(scrollLeft, maxHorizontal);
  const desiredHistoryHeight = hasHistory
    ? Math.max(5, Math.min(
        Math.floor(height * 0.4),
        Math.max(5, height - 10),
        (commits?.length ?? 0) + 3,
      ))
    : 0;
  // Leave at least one row for the diff body. On very short panes the history
  // section shrinks instead of pushing the footer or the body off-screen.
  const availableHistoryHeight = Math.max(
    0, height - 4 - (maxHorizontal > 0 ? 1 : 0),
  );
  const expandedHistoryHeight = Math.min(desiredHistoryHeight, availableHistoryHeight);
  const historyBlockHeight = historyCollapsed
    ? Math.min(expandedHistoryHeight, 2)
    : expandedHistoryHeight;
  const historyRows = historyCollapsed ? 0 : Math.max(1, expandedHistoryHeight - 3);
  const pageHeight = Math.max(
    1, height - 3 - (maxHorizontal > 0 ? 1 : 0) - historyBlockHeight,
  );

  const maximum = Math.max(0, rows.length - pageHeight);
  const offset = Math.min(scrollTop, maximum);
  const legacyMaximum = Math.max(0, legacyRows.length - pageHeight);
  const legacyOffset = Math.min(scrollTop, legacyMaximum);
  const historyMaximum = commits ? Math.max(0, commits.length - historyRows) : 0;
  const historyOffset = Math.min(historyScrollTop, historyMaximum);
  const selectedPath = files?.[selected]?.path;
  const selectedRow = useMemo(() => {
    if (!files) return 0;
    const index = rows.findIndex(row => row.kind === 'file' && row.file.path === selectedPath);
    return index < 0 ? 0 : index;
  }, [rows, files, selectedPath]);

  useEffect(() => {
    setSelected(0);
    setScrollTop(0);
    setScrollLeft(0);
    setSection('files');
    setSelectedCommit(0);
    setHistoryScrollTop(0);
  }, [view.requestId]);

  useEffect(() => {
    setSelected(0);
    setScrollTop(0);
    setScrollLeft(0);
  }, [scope]);

  useEffect(() => {
    if (!commits) return;
    if (scope === 'working') {
      setSelectedCommit(0);
      return;
    }
    const index = commits.findIndex(commit => commit.hash === scope);
    if (index >= 0) setSelectedCommit(index + 1);
  }, [scope, commits]);

  useEffect(() => {
    if (!hasHistory && section === 'history') setSection('files');
  }, [hasHistory, section]);

  useEffect(() => {
    if (!files) return;
    setScrollTop(previous => {
      const top = Math.min(previous, Math.max(0, rows.length - pageHeight));
      if (selectedRow < top) return selectedRow;
      if (selectedRow >= top + pageHeight) return Math.max(0, selectedRow - pageHeight + 1);
      return previous;
    });
  }, [selectedRow, pageHeight, rows.length, files]);

  useEffect(() => {
    if (!commits || selectedCommit <= 0) return;
    setHistoryScrollTop(previous => {
      const cursor = selectedCommit - 1;
      const top = Math.min(previous, Math.max(0, commits.length - historyRows));
      if (cursor < top) return cursor;
      if (cursor >= top + historyRows) return Math.max(0, cursor - historyRows + 1);
      return previous;
    });
  }, [selectedCommit, historyRows, commits]);

  const scrollBy = (delta: number) => {
    const limit = legacy ? legacyMaximum : maximum;
    setScrollTop(previous => Math.max(0, Math.min(previous + delta, limit)));
  };
  const scrollHorizontally = (delta: number) => {
    setScrollLeft(previous => Math.max(0, Math.min(previous + delta, maxHorizontal)));
  };
  const scrollHistoryBy = (delta: number) => {
    setHistoryScrollTop(previous => Math.max(0, Math.min(previous + delta, historyMaximum)));
  };
  const setHistoryOpen = (open: boolean) => {
    if (!hasHistory) return;
    setHistoryCollapsed(!open);
    setSection(open ? 'history' : 'files');
  };

  const barTrackWidth = Math.max(4, width - 2);
  const barThumbWidth = maxHorizontal > 0
    ? Math.max(1, Math.min(barTrackWidth,
        Math.round(barTrackWidth * patchWidth / Math.max(patchWidth, maximumLineWidth))))
    : 0;
  const barThumbStart = maxHorizontal > 0
    ? Math.round((barTrackWidth - barThumbWidth) * (horizontal / maxHorizontal))
    : 0;

  const hitFile = (x: number, y: number): string | null => {
    for (const [path, node] of rowRefs.current) {
      const box = getBoundingBox(node);
      if (x >= box.x && x < box.x + box.width && y >= box.y && y < box.y + box.height) {
        return path;
      }
    }
    return null;
  };

  const hitPane = (x: number, y: number): boolean => {
    const node = rootRef.current;
    if (!node) return false;
    const box = getBoundingBox(node);
    return x >= box.x && x < box.x + box.width && y >= box.y && y < box.y + box.height;
  };

  const hitClose = (x: number, y: number): boolean => {
    if (!docked || !closeRef.current) return false;
    const box = getBoundingBox(closeRef.current);
    return x >= box.x && x < box.x + box.width && y >= box.y && y < box.y + box.height;
  };

  const hitScrollbar = (x: number, y: number): boolean => {
    if (maxHorizontal <= 0 || !scrollbarRef.current) return false;
    const box = getBoundingBox(scrollbarRef.current);
    return x >= box.x && x < box.x + box.width && y >= box.y && y < box.y + box.height;
  };

  const insideBox = (node: DOMElement | null, x: number, y: number): boolean => {
    if (!node) return false;
    const box = getBoundingBox(node);
    return x >= box.x && x < box.x + box.width && y >= box.y && y < box.y + box.height;
  };

  const hitHistoryBox = (x: number, y: number): boolean =>
    insideBox(hasHistory ? historyBoxRef.current : null, x, y);

  const hitHistoryToggle = (x: number, y: number): boolean =>
    insideBox(hasHistory && !historyCollapsed ? historyToggleRef.current : null, x, y);

  const hitWorkingTreeRow = (x: number, y: number): boolean =>
    insideBox(workingTreeRowRef.current, x, y);

  const hitHistoryRow = (x: number, y: number): string | null => {
    for (const [hash, node] of historyRowRefs.current) {
      if (insideBox(node, x, y)) return hash;
    }
    return null;
  };

  const scrollFromBarX = (x: number) => {
    if (!scrollbarRef.current || maxHorizontal <= 0) return;
    const box = getBoundingBox(scrollbarRef.current);
    const trackStart = box.x + 1;
    const movable = Math.max(1, barTrackWidth - barThumbWidth);
    const ratio = (x - trackStart - barThumbWidth / 2) / movable;
    setScrollLeft(Math.round(Math.max(0, Math.min(1, ratio)) * maxHorizontal));
  };

  useKeypress(key => {
    const isMouse = ['mousemove', 'mouseclick', 'mouserelease', 'wheelup', 'wheeldown'].includes(key.name);
    if (docked && !focused && !isMouse) return;

    const point = /^\x1b\[<(\d+);(\d+);(\d+)[Mm]$/.exec(key.sequence);
    if (point) {
      const x = Number(point[2]) - 1;
      const y = Number(point[3]) - 1;
      // Wheel belongs to whichever pane owns focus; the pane never steals a
      // scroll aimed at the conversation.
      if (key.name === 'wheelup' || key.name === 'wheeldown') {
        if (!focused) return;
        const delta = key.name === 'wheelup' ? -3 : 3;
        if (!historyCollapsed && hitHistoryBox(x, y)) scrollHistoryBy(delta);
        else scrollBy(delta);
        return;
      }
      const inside = hitPane(x, y);
      if (key.name === 'mousemove') {
        if (draggingBar.current) {
          scrollFromBarX(x);
          return;
        }
        if (pressed.current) {
          pressed.current.moved ||= x !== pressed.current.x || y !== pressed.current.y;
        } else {
          setHovered(inside ? hitFile(x, y) : null);
        }
        return;
      }
      if (key.name === 'mouseclick') {
        if (!inside) return;
        onFocus?.();
        if (hitScrollbar(x, y)) {
          draggingBar.current = true;
          pressed.current = null;
          scrollFromBarX(x);
          return;
        }
        if (hitClose(x, y)) { onClose(); return; }
        if (insideBox(toggleAllRef.current, x, y)) {
          pressed.current = null;
          setSection('files');
          onToggleAll(!allExpanded);
          return;
        }
        if (historyCollapsed && hitHistoryBox(x, y)) {
          setHistoryOpen(true);
          return;
        }
        if (hitHistoryToggle(x, y)) {
          setHistoryOpen(false);
          return;
        }
        if (hitWorkingTreeRow(x, y)) {
          setSelectedCommit(0);
          setSection('history');
          onShowWorkingTree();
          return;
        }
        const commitHash = hitHistoryRow(x, y);
        if (commitHash && commits) {
          const index = commits.findIndex(commit => commit.hash === commitHash);
          if (index >= 0) setSelectedCommit(index + 1);
          setSection('history');
          onSelectCommit(commitHash);
          return;
        }
        if (hitHistoryBox(x, y)) { setSection('history'); return; }
        const path = hitFile(x, y);
        if (path && files) {
          setSection('files');
          const index = files.findIndex(file => file.path === path);
          if (index >= 0) setSelected(index);
          pressed.current = { path, x, y, moved: false };
        } else {
          pressed.current = null;
        }
        return;
      }
      if (key.name === 'mouserelease') {
        if (draggingBar.current) {
          draggingBar.current = false;
          return;
        }
        const action = pressed.current;
        pressed.current = null;
        if (action && inside && !action.moved && hitFile(x, y) === action.path) {
          onToggleFile(action.path);
        }
        return;
      }
      return;
    }

    if (key.name === 'tab') {
      if (!hasHistory) return;
      if (historyCollapsed) {
        setHistoryOpen(true);
        return;
      }
      setSection(previous => previous === 'files' ? 'history' : 'files');
      return;
    }
    if (key.name === 'h' && !key.ctrl && !key.cmd) {
      if (hasHistory) setHistoryOpen(historyCollapsed);
      return;
    }
    if (key.name === 'w' && !key.ctrl && !key.cmd) {
      onShowWorkingTree();
      setSelectedCommit(0);
      setSection('files');
      return;
    }
    if (key.name === 'escape') {
      if (section === 'history') { setSection('files'); return; }
      if (docked) onBlur?.();
      else onClose();
      return;
    }
    if (key.name === 'q' && !key.ctrl && !key.cmd) { onClose(); return; }
    if (key.ctrl && key.name === 'c') {
      if (docked) onBlur?.();
      else onClose();
      return;
    }

    if (section === 'history') {
      if (!commits || commits.length === 0) return;
      const current = Math.max(0, Math.min(selectedCommit, commits.length));
      if (key.name === 'up' || key.name === 'k') {
        setSelectedCommit(Math.max(0, current - 1));
      } else if (key.name === 'down' || key.name === 'j') {
        setSelectedCommit(Math.min(commits.length, current + 1));
      } else if (key.name === 'return' || key.name === 'space') {
        if (current === 0) {
          onShowWorkingTree();
        } else {
          const commit = commits[current - 1];
          if (commit) onSelectCommit(commit.hash);
        }
      } else if (key.name === 'pageup') {
        setSelectedCommit(Math.max(0, current - historyRows));
      } else if (key.name === 'pagedown') {
        setSelectedCommit(Math.min(commits.length, current + historyRows));
      } else if (key.name === 'home') {
        setSelectedCommit(0);
      } else if (key.name === 'end') {
        setSelectedCommit(commits.length);
      }
      return;
    }

    if (!files) {
      if (!legacy) return;
      if (key.name === 'up' || key.name === 'k') scrollBy(-1);
      else if (key.name === 'down' || key.name === 'j') scrollBy(1);
      else if (key.name === 'pageup') scrollBy(-pageHeight);
      else if (key.name === 'pagedown') scrollBy(pageHeight);
      else if (key.name === 'left') scrollHorizontally(key.shift ? -20 : -4);
      else if (key.name === 'right') scrollHorizontally(key.shift ? 20 : 4);
      else if (key.name === 'home') { setScrollTop(0); setScrollLeft(0); }
      else if (key.name === 'end') setScrollTop(legacyMaximum);
      return;
    }

    const file = files[selected];
    if (key.name === 'up' || key.name === 'k') {
      setSelected(previous => Math.max(0, previous - 1));
    } else if (key.name === 'down' || key.name === 'j') {
      setSelected(previous => Math.min(files.length - 1, previous + 1));
    } else if (key.name === 'return' || key.name === 'space') {
      if (file) onToggleFile(file.path);
    } else if (key.name === 'right') {
      scrollHorizontally(key.shift ? 20 : 4);
    } else if (key.name === 'left') {
      scrollHorizontally(key.shift ? -20 : -4);
    } else if (key.name === 'a') {
      onToggleAll(true);
    } else if (key.name === 'z') {
      onToggleAll(false);
    } else if (key.name === 'pageup') {
      scrollBy(-pageHeight);
    } else if (key.name === 'pagedown') {
      scrollBy(pageHeight);
    } else if (key.name === 'home') {
      setScrollTop(0);
      setScrollLeft(0);
    } else if (key.name === 'end') {
      setScrollTop(maximum);
    }
  });

  const historyHint = hasHistory
    ? ` · Tab history · ${historyCollapsed ? 'h show' : 'h hide'}`
    : '';
  const historyToggleHint = historyCollapsed ? 'h show' : 'h hide';
  const footer = legacy
    ? '↑↓ scroll · ←→ horizontal · PgUp/PgDn page · Esc return'
    : section === 'history'
      ? `↑↓ select · Enter show · Tab files · ${historyToggleHint} · w working tree · q close${docked && !focused ? ' · click to focus' : ''}`
      : `↑↓ select · Enter expand${historyHint} · ←→ scroll · w working tree · a all · z collapse · q close${docked && !focused ? ' · click to focus' : ''}`;

  const registerRow = (path: string) => (node: DOMElement | null) => {
    if (node) rowRefs.current.set(path, node);
    else rowRefs.current.delete(path);
  };

  const renderFileRow = (row: Extract<DisplayRow, { kind: 'file' }>) => {
    const { file, fileIndex } = row;
    const display = middleTruncate(file.path, pathBudget);
    const slash = display.lastIndexOf('/');
    const directory = slash >= 0 ? display.slice(0, slash + 1) : '';
    const name = slash >= 0 ? display.slice(slash + 1) : display;
    const counts = file.binary ? null : (
      <>
        {file.additions > 0 && <Text color={colors.diff.addedSign}>+{file.additions}</Text>}
        {file.deletions > 0 && (
          <Text color={colors.diff.removedSign}>
            {file.additions > 0 ? ' ' : ''}−{file.deletions}
          </Text>
        )}
      </>
    );
    const active = fileIndex === selected;
    return <Box key={`file-${file.path}`} ref={registerRow(file.path)} height={1} flexShrink={0}
      paddingX={1} flexDirection="row"
      backgroundColor={active || hovered === file.path ? colors.content.surface : undefined}>
      <Box width={2}><Text bold color={STATUS_COLORS[file.status]}>{file.status}</Text></Box>
      <Box flexGrow={1} flexShrink={1} overflow="hidden">
        <Text wrap="truncate-end">
          <Text color={colors.content.secondary}>{directory}</Text>
          <Text bold>{name}</Text>
        </Text>
      </Box>
      <Box flexShrink={0} paddingLeft={1}>
        {file.binary ? <Text color={colors.content.tertiary}>bin</Text> : counts}
      </Box>
    </Box>;
  };

  const renderBody = () => {
    if (legacy) {
      const tone = view.error ? colors.error : undefined;
      return legacyRows.slice(legacyOffset, legacyOffset + pageHeight).map((row, index) => (
        <Box key={`legacy-${index}`} height={1} flexShrink={0} paddingX={1}>
          <Text color={tone ?? PATCH_COLORS[patchTone(row.kind)]} wrap="truncate-end">
            {sliceByWidth(row.text || ' ', horizontal, Math.max(1, width - 2))}
          </Text>
        </Box>
      ));
    }
    if (files === null) {
      const text = scopeLoading ? 'Loading commit…'
        : scopeError ?? (scope === 'working' ? 'Reading Git diff…' : 'No files in this commit.');
      return <Box height={1} flexShrink={0} paddingX={1}>
        <Text color={scopeError ? colors.error : colors.content.tertiary}
          wrap="truncate-end">{text}</Text>
      </Box>;
    }
    if (files.length === 0) {
      return <Box height={1} flexShrink={0} paddingX={1}>
        <Text color={colors.content.tertiary} wrap="truncate-end">
          {scope === 'working' ? 'No changes detected.' : 'No files changed in this commit.'}
        </Text>
      </Box>;
    }
    return rows.slice(offset, offset + pageHeight).map((row, index) => {
      if (row.kind === 'file') return renderFileRow(row);
      if (row.kind === 'note') {
        return <Box key={`note-${row.file.path}-${offset + index}`} height={1} flexShrink={0}
          paddingLeft={3}>
          <Text color={row.tone === 'error' ? colors.error : colors.content.tertiary}
            wrap="truncate-end">{row.text}</Text>
        </Box>;
      }
      return <Box key={`patch-${row.file.path}-${offset + index}`} height={1} flexShrink={0}
        paddingLeft={3}>
        <Text color={PATCH_COLORS[row.tone]}
          backgroundColor={row.tone === 'add' ? colors.diff.addedBg
            : row.tone === 'remove' ? colors.diff.removedBg : undefined}
          wrap="truncate-end">{sliceByWidth(`  ${row.text}`, horizontal, patchWidth)}</Text>
      </Box>;
    });
  };

  const registerHistoryRow = (hash: string) => (node: DOMElement | null) => {
    if (node) historyRowRefs.current.set(hash, node);
    else historyRowRefs.current.delete(hash);
  };

  const renderHistory = () => {
    if (!commits || !hasHistory || historyBlockHeight <= 0) return null;
    if (historyCollapsed) {
      const scopeLabel = scope === 'working'
        ? `Working tree${view.files
          ? ` · ${view.files.length} ${view.files.length === 1 ? 'file' : 'files'}` : ''}`
        : scopeCommit
          ? `${scopeCommit.shortHash} · ${sanitizeTerminalText(scopeCommit.subject)}`
          : 'Commit';
      return <Box ref={historyBoxRef} height={historyBlockHeight} flexShrink={0}
        flexDirection="column" overflow="hidden">
        {historyBlockHeight >= 2 ? <Box height={1} flexShrink={0} paddingX={1}>
          <Text color={colors.content.border} wrap="truncate-end">
            {'─'.repeat(Math.max(0, width - 2))}
          </Text>
        </Box> : null}
        <Box height={1} flexShrink={0} paddingX={1} flexDirection="row">
          <Box flexShrink={0}>
            <Text bold color={colors.content.secondary}>▸ History</Text>
          </Box>
          <Box flexShrink={0}>
            <Text color={colors.content.tertiary}> · {commits.length} commits</Text>
          </Box>
          <Box flexGrow={1} flexShrink={1} overflow="hidden" paddingLeft={1}>
            <Text color={colors.content.tertiary} wrap="truncate-end">{scopeLabel}</Text>
          </Box>
          <Box flexShrink={0} paddingLeft={1}>
            <Text color={colors.content.tertiary}>h show</Text>
          </Box>
        </Box>
      </Box>;
    }
    const visible = commits.slice(historyOffset, historyOffset + historyRows);
    const graphColor = section === 'history' ? colors.info : colors.content.tertiary;
    const graphWidth = graph.laneCount * 2 + 1;
    const workingArt = renderWorkingTreeGraph(graph.laneCount);
    return <Box ref={historyBoxRef} height={historyBlockHeight} flexShrink={0}
      flexDirection="column" overflow="hidden">
      <Box height={1} flexShrink={0} paddingX={1}>
        <Text color={colors.content.border} wrap="truncate-end">
          {'─'.repeat(Math.max(0, width - 2))}
        </Text>
      </Box>
      <Box paddingX={1} height={1} flexShrink={0} flexDirection="row">
        <Box ref={historyToggleRef} flexShrink={0}>
          <Text bold color={section === 'history' ? colors.info : colors.content.secondary}
            wrap="truncate-end">
            ▾ History <Text color={colors.content.tertiary}>· {commits.length} commits</Text>
          </Text>
        </Box>
        <Box flexGrow={1} flexShrink={1} />
      </Box>
      <Box ref={workingTreeRowRef} height={1} flexShrink={0} paddingX={1} flexDirection="row"
        backgroundColor={section === 'history' && selectedCommit === 0
          ? colors.content.surface : undefined}>
        <Box width={graphWidth} flexShrink={0} flexDirection="row">
          <Text color={graphColor}>{workingArt.before}</Text>
          <Text color={scope === 'working' ? colors.info : graphColor}>
            {workingArt.marker}
          </Text>
          <Text color={graphColor}>{workingArt.after}</Text>
        </Box>
        <Box flexGrow={1} flexShrink={1} overflow="hidden">
          <Text bold={scope === 'working'} color={scope === 'working' ? colors.info : undefined}
            wrap="truncate-end">Working tree</Text>
        </Box>
        {view.files && <Box flexShrink={0} paddingLeft={1}>
          <Text color={colors.content.tertiary}>
            {view.files.length} {view.files.length === 1 ? 'file' : 'files'}
          </Text>
        </Box>}
      </Box>
      {visible.length === 0
        ? <Box height={1} flexShrink={0} paddingX={1}>
          <Text color={colors.content.tertiary}>No commits yet.</Text>
        </Box>
        : visible.map((commit, index) => {
          const position = historyOffset + index;
          const current = section === 'history' && position + 1 === selectedCommit;
          const opened = commit.hash === scope;
          const refs = commitRefs(commit.refs);
          const model = graphRows.get(commit.hash);
          const art = model
            ? renderGitGraphRow(model, graph.laneCount)
            : {
                before: '│',
                marker: '●',
                after: ' '.repeat(Math.max(0, graph.laneCount * 2 - 2)),
              };
          return <Box key={commit.hash} ref={registerHistoryRow(commit.hash)} height={1}
            flexShrink={0} paddingX={1} flexDirection="row"
            backgroundColor={current ? colors.content.surface : undefined}>
            <Box width={graphWidth} flexShrink={0} flexDirection="row">
              <Text color={graphColor}>{art.before}</Text>
              <Text color={opened ? colors.info : graphColor}>{art.marker}</Text>
              <Text color={graphColor}>{art.after}</Text>
            </Box>
            <Box width={9} flexShrink={0} overflow="hidden">
              <Text color={colors.content.tertiary} wrap="truncate-end">
                {commit.shortHash}
              </Text>
            </Box>
            <Box flexGrow={1} flexShrink={1} overflow="hidden">
              <Text wrap="truncate-end">
                {sanitizeTerminalText(commit.subject)}
                {refs ? <Text color={colors.info}> {sanitizeTerminalText(refs)}</Text> : null}
              </Text>
            </Box>
            {width >= 84 && <Box width={16} flexShrink={0} paddingLeft={1} overflow="hidden">
              <Text color={colors.content.tertiary} wrap="truncate-end">
                {sanitizeTerminalText(commit.author)} · {relativeTime(commit.authorTime)}
              </Text>
            </Box>}
          </Box>;
        })}
    </Box>;
  };

  const summary = legacy ? ''
    : scope === 'working' ? (files ? fileSummary(files) : '')
      : scopeCommit
        ? `${scopeCommit.shortHash} · ${sanitizeTerminalText(scopeCommit.subject)}`
        : 'Commit';
  const summaryStats = scope !== 'working' && files ? fileSummary(files) : '';

  return <Box ref={rootRef} width={width} height={height} flexDirection="column" overflow="hidden">
    <Box paddingX={1} height={1} flexShrink={0} flexDirection="row">
      <Box flexGrow={1} flexShrink={1} overflow="hidden">
        <Text bold wrap="truncate-end">
          Diff · <Text color={colors.content.secondary}>{sanitizeTerminalText(view.workingDir)}</Text>
        </Text>
      </Box>
      {files && files.length > 0 && <Box ref={toggleAllRef} flexShrink={0} paddingLeft={1}>
        <Text color={colors.info}>
          {allExpanded ? 'Collapse all (z)' : 'Expand all (a)'}
        </Text>
      </Box>}
      {docked && <Box ref={closeRef} paddingLeft={1}><Text color={colors.content.tertiary}>×</Text></Box>}
    </Box>
    <Box paddingX={1} height={1} flexShrink={0} flexDirection="row">
      <Box flexGrow={1} flexShrink={1} overflow="hidden">
        <Text color={colors.content.tertiary} wrap="truncate-end">{summary}</Text>
      </Box>
      {summaryStats && width >= 72 && <Box flexShrink={0} paddingLeft={1} overflow="hidden">
        <Text color={colors.content.tertiary} wrap="truncate-end">{summaryStats}</Text>
      </Box>}
    </Box>
    <Box height={pageHeight} flexShrink={0} flexDirection="column" overflow="hidden">
      {renderBody()}
    </Box>
    {maxHorizontal > 0 && <Box ref={scrollbarRef} paddingX={1} height={1} flexShrink={0}
      flexDirection="row">
      <Text color={colors.content.tertiary}>{'─'.repeat(barThumbStart)}</Text>
      <Text color={colors.info}>{'━'.repeat(barThumbWidth)}</Text>
      <Text color={colors.content.tertiary}>
        {'─'.repeat(Math.max(0, barTrackWidth - barThumbStart - barThumbWidth))}
      </Text>
    </Box>}
    {renderHistory()}
    <Box paddingX={1} height={1} flexShrink={0}>
      <Text color={colors.content.tertiary} wrap="truncate-end">{footer}</Text>
    </Box>
  </Box>;
}
