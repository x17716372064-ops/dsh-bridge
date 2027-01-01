import { win32, posix } from 'node:path';
import { normalizeWorkspacePath, workspaceKey } from '../src/workspace.js';
import type { DshWorkspaceLike, DshWorkspaceRegistryLike } from '../src/session-adapter.js';
import type { FakeDshController } from './fake-controller.js';

interface FakeWorkspace extends DshWorkspaceLike {
  readonly path: string;
}

function isWindowsPath(value: string): boolean {
  return /^[A-Za-z]:/.test(value) || value.startsWith('\\\\') || value.startsWith('//') || value.includes('\\');
}

function baseName(path: string): string {
  const base = isWindowsPath(path) ? win32.basename(path) : posix.basename(path);
  return base === '' ? path : base;
}

/**
 * Controllable in-memory stand-in for DSH's workspaceRegistry. It records the
 * canonical directory for every workspace and feeds that directory to the fake
 * session controller so create({ workspaceId }) produces a session whose cwd
 * matches the workspace.
 */
export class FakeWorkspaceRegistry implements DshWorkspaceRegistryLike {
  readonly workspaces = new Map<string, FakeWorkspace>();
  readonly rejectPaths = new Set<string>();
  /** Optional native cascade scope per root id; defaults to just the root. */
  readonly deleteScopes = new Map<string, readonly string[]>();
  readonly environments = {
    mainDirectory: (id: string): string => {
      const workspace = this.workspaces.get(id);
      if (workspace === undefined) throw new Error(`Unknown environment ${id}`);
      return workspace.path;
    },
  };
  private counter = 0;

  constructor(private readonly controller?: FakeDshController) {}

  async create(path: string, title?: string): Promise<DshWorkspaceLike> {
    if (this.rejectPaths.has(path)) {
      throw Object.assign(new Error(`Directory not found: ${path}`), { code: 'ENOENT' });
    }
    const normalized = normalizeWorkspacePath(path);
    const key = workspaceKey(normalized);
    for (const existing of this.workspaces.values()) {
      if (workspaceKey(existing.path) === key) return existing;
    }
    this.counter += 1;
    const id = `workspace-${this.counter}`;
    const environmentId = `environment-${this.counter}`;
    const workspace: FakeWorkspace = {
      id,
      defaultEnvironmentId: environmentId,
      path: normalized,
    };
    void title;
    this.workspaces.set(id, workspace);
    this.controller?.workspaceDirectories.set(id, normalized);
    return workspace;
  }

  async deleteSession(sessionId: string): Promise<readonly string[]> {
    const sessions = this.controller?.sessions;
    if (sessions === undefined || !sessions.has(sessionId)) {
      const error = new Error(`Unknown session: ${sessionId}`) as Error & { name: string };
      error.name = 'WorkspaceUnknownSessionError';
      throw error;
    }
    const scope = this.deleteScopes.get(sessionId) ?? [sessionId];
    for (const id of scope) {
      if (!sessions.has(id)) {
        const error = new Error(`Unknown session: ${id}`) as Error & { name: string };
        error.name = 'WorkspaceUnknownSessionError';
        throw error;
      }
    }
    for (const id of scope) sessions.delete(id);
    return scope;
  }

  async getDeleteScope(sessionId: string): Promise<readonly string[]> {
    const sessions = this.controller?.sessions;
    if (sessions === undefined || !sessions.has(sessionId)) {
      const error = new Error(`Unknown session: ${sessionId}`) as Error & { name: string };
      error.name = 'WorkspaceUnknownSessionError';
      throw error;
    }
    return this.deleteScopes.get(sessionId) ?? [sessionId];
  }
}
