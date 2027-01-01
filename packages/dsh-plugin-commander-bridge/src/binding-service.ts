import type { BindingStore, BridgeBinding } from './config.js';
import { BridgeError } from './errors.js';
import { parseBindingUpdate } from './input-validation.js';
import { SessionBusyError, SessionNotFoundError, type SessionListItem } from './session-adapter.js';
import { normalizeWorkspacePath, sameWorkspace } from './workspace.js';

/** The bridge never persists a default workspace that disagrees with its default session. */
export class WorkspaceMismatchError extends BridgeError {
  constructor() {
    super('WORKSPACE_MISMATCH', 'The workspace does not match the target session');
    this.name = 'WorkspaceMismatchError';
  }
}

export interface BindingSessionLookup {
  findSession(sessionId: string, signal?: AbortSignal): Promise<SessionListItem | undefined>;
  isDeleting?(sessionId: string): boolean;
  /**
   * Reserve a binding attempt before the existence check. The returned
   * function releases the reservation after the binding is persisted (or the
   * attempt fails). Adapters implement this so deletion cannot interleave with
   * a binding update that is still awaiting session metadata.
   */
  reserveBinding?(sessionId: string): () => void;
}

/**
 * Validate and persist a binding update from either the HTTP API or the DSH
 * settings panel. The bound workspace is always derived from the live DSH
 * session, so stale UI state cannot point the bridge at the wrong project.
 */
export async function updateBridgeBinding(
  lookup: BindingSessionLookup,
  store: BindingStore,
  value: unknown,
): Promise<BridgeBinding> {
  const body = parseBindingUpdate(value);
  if (body.sessionId === null) {
    return store.update({ default_session_id: null, default_workspace: null });
  }
  const release = lookup.reserveBinding?.(body.sessionId);
  try {
    if (lookup.reserveBinding === undefined && lookup.isDeleting?.(body.sessionId) === true) {
      throw new SessionBusyError(body.sessionId);
    }
    const session = await lookup.findSession(body.sessionId);
    if (session === undefined) throw new SessionNotFoundError(body.sessionId);
    if (lookup.isDeleting?.(body.sessionId) === true) {
      throw new SessionBusyError(body.sessionId);
    }

    const sessionWorkspace = session.workspace.trim() === '' ? null : normalizeWorkspacePath(session.workspace);
    let workspace = sessionWorkspace;
    if (body.workspace !== undefined) {
      if (sessionWorkspace !== null && !sameWorkspace(body.workspace, sessionWorkspace)) {
        throw new WorkspaceMismatchError();
      }
      workspace = normalizeWorkspacePath(body.workspace);
    }
    return store.update({ default_session_id: body.sessionId, default_workspace: workspace });
  } finally {
    release?.();
  }
}
