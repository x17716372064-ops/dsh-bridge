import { updateBridgeBinding } from './binding-service.js';
import {
  DEFAULT_AUTO_CLEANUP_POLICY,
  type AutoCleanupStore,
  type BindingStore,
  type BridgeAutoCleanupPolicy,
  type BridgeBinding,
  type BridgeDefaultModel,
  type DefaultModelStore,
} from './config.js';
import { InvalidRequestError } from './errors.js';
import {
  parseCleanupPolicyPatch,
  parseCleanupRequestBody,
  parseCreateSessionBody,
  parseDefaultModelPatch,
  parseDeleteSessionBody,
  parseSetSessionModelBody,
  resolveDefaultModelAgainstCatalog,
  resolveSessionSelection,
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
  /** Optional only for isolated control tests; when absent default_model is always null. */
  readonly defaultModelStore?: DefaultModelStore;
  /** Optional only for isolated control tests; the plugin always wires it. */
  readonly cleanupService?: BridgeSessionCleanupService;
  /** Optional only for isolated control tests; the plugin always wires it. */
  readonly cleanupStore?: Pick<AutoCleanupStore, 'getArchivedSessionIds' | 'unarchiveSession'>;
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
  readonly default_model: BridgeDefaultModel | null;
  readonly workspaces: readonly WorkspaceSummary[];
  readonly sessions: readonly SessionListItem[];
  readonly models: readonly BridgeModelInfo[];
  readonly cleanup: BridgeCleanupStatus;
  readonly archived_session_ids: readonly string[];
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
      default_model: this.runtime.defaultModelStore?.get() ?? null,
      workspaces: aggregateWorkspaces(sessions),
      sessions,
      models,
      cleanup,
      archived_session_ids: [...(this.archiveStore()?.getArchivedSessionIds() ?? [])],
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

  /**
   * Validate and persist the global default model through the same parser and
   * live catalog check as `PUT /default-model`. Returns the stored value, or
   * null after clearing. Invalid input never changes the persisted setting.
   */
  async setDefaultModel(value: unknown): Promise<BridgeDefaultModel | null> {
    const store = this.runtime.defaultModelStore;
    if (store === undefined) {
      throw new InvalidRequestError('Default model storage is not configured for this bridge');
    }
    const patch = parseDefaultModelPatch(value);
    if (patch === null) return store.update(null);
    const models = await this.runtime.adapter.listModels();
    return store.update(resolveDefaultModelAgainstCatalog(patch, models));
  }

  async createSession(value: unknown): Promise<BridgeCreateSessionResult> {
    const input = parseCreateSessionBody(value);
    if (input.title === undefined) throw new InvalidRequestError('"title" is required when creating a named session');
    const selection = resolveSessionSelection(input, this.runtime.defaultModelStore?.get() ?? null);
    const created = await this.runtime.adapter.createSession(input.workspace, input.title, selection);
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

  /**
   * Remove a session id from the soft archive (idempotent). Returns the
   * remaining archived ids so callers can refresh without another round-trip.
   */
  async unarchiveSession(value: unknown): Promise<readonly string[]> {
    const sessionId = typeof value === 'string' ? value.trim() : '';
    if (sessionId === '') throw new InvalidRequestError('"session_id" must be a non-empty string');
    const store = this.archiveStore();
    if (store === undefined) {
      throw new InvalidRequestError('Auto cleanup is not configured for this bridge');
    }
    return [...store.unarchiveSession(sessionId)];
  }

  private archiveStore():
    | Pick<AutoCleanupStore, 'getArchivedSessionIds' | 'unarchiveSession'>
    | undefined {
    return this.runtime.cleanupStore ?? this.runtime.cleanupService;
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
