import { updateBridgeBinding } from './binding-service.js';
import {
  DEFAULT_AUTO_CLEANUP_POLICY,
  type BindingStore,
  type BridgeAutoCleanupPolicy,
  type BridgeBinding,
} from './config.js';
import { InvalidRequestError } from './errors.js';
import {
  parseCleanupPolicyPatch,
  parseCleanupRequestBody,
  parseCreateSessionBody,
  parseDeleteSessionBody,
  parseSetSessionModelBody,
} from './input-validation.js';
import type { BridgeModelInfo } from './model-adapter.js';
import type {
  BridgeCreateSessionResult,
  BridgeDeleteSessionResult,
  BridgeSessionAdapter,
  BridgeSetSessionModelResult,
  SessionListItem,
} from './session-adapter.js';
import { SessionBoundError } from './session-adapter.js';
import {
  NEW_SESSION_PROTECTION_MS,
  type BridgeCleanupResult,
  type BridgeCleanupStatus,
  type BridgeSessionCleanupService,
} from './session-cleanup.js';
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
  /** Optional only for isolated control tests; the plugin always wires it. */
  readonly cleanupService?: BridgeSessionCleanupService;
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
  readonly cleanup: BridgeCleanupStatus;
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
    const [sessions, models, binding, cleanup] = await Promise.all([
      this.runtime.adapter.listSessions(),
      this.runtime.adapter.listModels(),
      Promise.resolve(this.runtime.bindingStore.get()),
      Promise.resolve(this.cleanupStatus()),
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
      cleanup,
    };
  }

  async updateBinding(value: unknown): Promise<BridgeBinding> {
    const runtime = this.runtime;
    const binding = await updateBridgeBinding(runtime.adapter, runtime.bindingStore, value);
    if (binding.default_session_id !== null) {
      runtime.cleanupService?.trackSession(binding.default_session_id);
      runtime.cleanupService?.scheduleCleanup(
        'ui-bind',
        binding.default_workspace === null ? undefined : binding.default_workspace,
      );
    }
    return binding;
  }

  async createSession(value: unknown): Promise<BridgeCreateSessionResult> {
    const input = parseCreateSessionBody(value);
    if (input.title === undefined) throw new InvalidRequestError('"title" is required when creating a named session');
    const created = await this.runtime.adapter.createSession(input.workspace, input.title, input.selection);
    this.runtime.cleanupService?.trackSession(created.session_id, NEW_SESSION_PROTECTION_MS);
    this.runtime.cleanupService?.scheduleCleanup('ui-create', created.workspace, [created.session_id]);
    return created;
  }

  async setSessionModel(value: unknown): Promise<BridgeSetSessionModelResult> {
    const input = parseSetSessionModelBody(value);
    return await this.runtime.adapter.setSessionModel(input.sessionId, input.selection);
  }

  async deleteSession(value: unknown): Promise<BridgeDeleteSessionResult> {
    const input = parseDeleteSessionBody(value);
    const runtime = this.runtime;
    const deleted = await runtime.adapter.deleteSession(input.sessionId, (scopeSessionId) => {
      if (runtime.bindingStore.get().default_session_id === scopeSessionId) {
        throw new SessionBoundError(scopeSessionId);
      }
    });
    this.runtime.cleanupService?.untrackSessions(deleted.deleted_session_ids);
    return deleted;
  }

  async updateCleanupPolicy(value: unknown): Promise<BridgeAutoCleanupPolicy> {
    const patch = parseCleanupPolicyPatch(value);
    return await this.requireCleanupService().updatePolicy(patch);
  }

  async runCleanup(value: unknown): Promise<BridgeCleanupResult> {
    const input = parseCleanupRequestBody(value);
    return await this.requireCleanupService().runCleanup({
      reason: 'manual',
      ignoreEnabled: true,
      dryRun: input.dryRun,
      ...(input.workspace === undefined ? {} : { workspace: input.workspace }),
      ...(input.confirmedSessionIds === undefined
        ? {}
        : { confirmedSessionIds: input.confirmedSessionIds }),
    });
  }

  private cleanupStatus(): BridgeCleanupStatus {
    const service = this.runtime.cleanupService;
    if (service !== undefined) return service.getStatus();
    return {
      policy: { ...DEFAULT_AUTO_CLEANUP_POLICY },
      managed_count: 0,
      last_result: null,
    };
  }

  private requireCleanupService(): BridgeSessionCleanupService {
    const service = this.runtime.cleanupService;
    if (service === undefined) {
      throw new InvalidRequestError('Auto cleanup is not configured for this bridge');
    }
    return service;
  }
}
