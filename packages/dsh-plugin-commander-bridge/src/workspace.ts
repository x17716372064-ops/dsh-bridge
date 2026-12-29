import { posix, win32 } from 'node:path';
import type { SessionListItem } from './session-adapter.js';

/** Aggregated project row returned by GET /workspaces. */
export interface WorkspaceSummary {
  readonly path: string;
  readonly name: string;
  readonly session_count: number;
  readonly running_count: number;
  readonly last_updated_at: number;
}

interface WorkspaceAccumulator {
  readonly path: string;
  readonly name: string;
  session_count: number;
  running_count: number;
  last_updated_at: number;
}

function isWindowsPath(value: string): boolean {
  return /^[A-Za-z]:/.test(value) || value.startsWith('\\\\') || value.startsWith('//') || value.includes('\\');
}

/**
 * Canonicalize a workspace path for grouping and comparisons. Windows paths
 * use win32 normalization (forward slashes become backslashes, duplicate and
 * trailing separators are removed, and the drive letter is uppercased). POSIX
 * paths use posix normalization. Empty input stays empty and is ignored by the
 * aggregation route.
 */
export function normalizeWorkspacePath(raw: string): string {
  const trimmed = raw.trim();
  if (trimmed === '') return '';
  if (isWindowsPath(trimmed)) {
    let normalized = win32.normalize(trimmed.replace(/\//g, '\\'));
    const root = win32.parse(normalized).root;
    while (normalized.length > root.length && normalized.endsWith('\\')) {
      normalized = normalized.slice(0, -1);
    }
    if (/^[a-z]:/.test(normalized)) {
      normalized = `${normalized.charAt(0).toUpperCase()}${normalized.slice(1)}`;
    }
    return normalized;
  }
  let normalized = posix.normalize(trimmed);
  while (normalized.length > 1 && normalized.endsWith('/')) {
    normalized = normalized.slice(0, -1);
  }
  return normalized;
}

/**
 * Comparison key. Windows filesystem paths are case-insensitive, so only
 * Windows paths are lowercased; POSIX paths remain case-sensitive.
 */
export function workspaceKey(raw: string): string {
  const normalized = normalizeWorkspacePath(raw);
  return isWindowsPath(normalized) ? normalized.toLowerCase() : normalized;
}

export function workspaceName(normalizedPath: string): string {
  if (normalizedPath === '') return '';
  const base = isWindowsPath(normalizedPath) ? win32.basename(normalizedPath) : posix.basename(normalizedPath);
  return base === '' ? normalizedPath : base;
}

export function sameWorkspace(left: string, right: string): boolean {
  const leftKey = workspaceKey(left);
  const rightKey = workspaceKey(right);
  return leftKey !== '' && leftKey === rightKey;
}

export function aggregateWorkspaces(sessions: readonly SessionListItem[]): readonly WorkspaceSummary[] {
  const groups = new Map<string, WorkspaceAccumulator>();
  for (const session of sessions) {
    const path = normalizeWorkspacePath(session.workspace);
    if (path === '') continue;
    const key = isWindowsPath(path) ? path.toLowerCase() : path;
    const existing = groups.get(key);
    if (existing === undefined) {
      groups.set(key, {
        path,
        name: workspaceName(path),
        session_count: 1,
        running_count: session.status === 'running' ? 1 : 0,
        last_updated_at: session.updated_at,
      });
      continue;
    }
    existing.session_count += 1;
    if (session.status === 'running') existing.running_count += 1;
    if (session.updated_at > existing.last_updated_at) existing.last_updated_at = session.updated_at;
  }
  return [...groups.values()]
    .map(({ path, name, session_count, running_count, last_updated_at }) => ({
      path,
      name,
      session_count,
      running_count,
      last_updated_at,
    }))
    .sort((left, right) => right.last_updated_at - left.last_updated_at || left.path.localeCompare(right.path));
}

export function filterSessionsByWorkspace(
  sessions: readonly SessionListItem[],
  workspace: string,
): readonly SessionListItem[] {
  const key = workspaceKey(workspace);
  if (key === '') return [];
  return sessions.filter((session) => session.workspace.trim() !== '' && workspaceKey(session.workspace) === key);
}
