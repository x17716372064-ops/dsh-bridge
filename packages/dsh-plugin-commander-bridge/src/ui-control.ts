import { updateBridgeBinding } from './binding-service.js';
import type { BindingStore, BridgeBinding } from './config.js';
import { InvalidRequestError } from './errors.js';
import { parseCreateSessionBody, parseDeleteSessionBody, parseSetSessionModelBody } from './input-validation.js';
import type { BridgeModelInfo } from './model-adapter.js';
import type {
  BridgeCreateSessionResult,
  BridgeDeleteSessionResult,
  BridgeSessionAdapter,
  BridgeSetSessionModelResult,
  SessionListItem,
} from './session-adapter.js';
import { SessionBoundError } from './session-adapter.js';
import { aggregateWorkspaces, type WorkspaceSummary } from './workspace.js';

export interface BridgeRuntimeStatus {
  listening: boolean;
  error: string | null;
}

export interface BridgeControlRuntime {
  readonly adapter: Pick<
    BridgeSessionAdapter,
    'listModels' | 'listSessions' | 'findSession' | 'createSession' | 'setSessionModel' | 'deleteSession'
  >;
  readonly bindingStore: BindingStore;
  readonly port: number;
  readonly version: string;
  readonly status: BridgeRuntimeStatus;
}

export interface BridgeUiStatus {
  readonly host: '127.0.0.1';
  readonly port: number;
  readonly version: string;
  readonly listening: boolean;
  readonly error: string | null;
}

export interface BridgeUiState {
  readonly ok: true;
  readonly status: BridgeUiStatus;
  readonly binding: BridgeBinding;
  readonly workspaces: readonly WorkspaceSummary[];
  readonly sessions: readonly SessionListItem[];
  readonly models: readonly BridgeModelInfo[];
}

/**
 * Host-side operations for the DSH settings panel. The browser never receives
 * the bridge token or an arbitrary URL: every method returns only the data the
 * panel renders and delegates model/session changes to the same DSH adapters
 * used by the authenticated loopback HTTP API.
 */
export class BridgeControl {
  constructor(private readonly runtime: BridgeControlRuntime) {}

  async getState(): Promise<BridgeUiState> {
    const [sessions, models, binding] = await Promise.all([
      this.runtime.adapter.listSessions(),
      this.runtime.adapter.listModels(),
      Promise.resolve(this.runtime.bindingStore.get()),
    ]);
    return {
      ok: true,
      status: {
        host: '127.0.0.1',
        port: this.runtime.port,
        version: this.runtime.version,
        listening: this.runtime.status.listening,
        error: this.runtime.status.error,
      },
      binding,
      workspaces: aggregateWorkspaces(sessions),
      sessions,
      models,
    };
  }

  async updateBinding(value: unknown): Promise<BridgeBinding> {
    const runtime = this.runtime;
    return await updateBridgeBinding(runtime.adapter, runtime.bindingStore, value);
  }

  async createSession(value: unknown): Promise<BridgeCreateSessionResult> {
    const input = parseCreateSessionBody(value);
    if (input.title === undefined) throw new InvalidRequestError('"title" is required when creating a named session');
    return await this.runtime.adapter.createSession(input.workspace, input.title, input.selection);
  }

  async setSessionModel(value: unknown): Promise<BridgeSetSessionModelResult> {
    const input = parseSetSessionModelBody(value);
    return await this.runtime.adapter.setSessionModel(input.sessionId, input.selection);
  }

  async deleteSession(value: unknown): Promise<BridgeDeleteSessionResult> {
    const input = parseDeleteSessionBody(value);
    const runtime = this.runtime;
    return await runtime.adapter.deleteSession(input.sessionId, () => {
      if (runtime.bindingStore.get().default_session_id === input.sessionId) {
        throw new SessionBoundError(input.sessionId);
      }
    });
  }
}
