import type { Context } from '@deepseek-ai/cordis';
import { Remote, RemoteError, TypertRemoteService } from '@deepseek-ai/dsh-typert-protocol';
import type { RemoteErrorCode } from '@deepseek-ai/dsh-typert-protocol/types';
import type { BridgeAutoCleanupPolicy, BridgeBinding, BridgeDefaultModel } from './config.js';
import { BridgeError } from './errors.js';
import type {
  BridgeCreateSessionResult,
  BridgeDeleteSessionResult,
  BridgeSetSessionModelResult,
} from './session-adapter.js';
import type { BridgeCleanupResult } from './session-cleanup.js';
import type { BridgeControl, BridgeUiState } from './ui-control.js';

declare module '@deepseek-ai/dsh-typert-protocol/types' {
  interface RemoteErrorDetailsMap {
    'dsh-bridge/INVALID_REQUEST': Record<string, never>;
    'dsh-bridge/MODEL_NOT_FOUND': Record<string, never>;
    'dsh-bridge/MODEL_AMBIGUOUS': Record<string, never>;
    'dsh-bridge/MODEL_CATALOG_UNAVAILABLE': Record<string, never>;
    'dsh-bridge/REASONING_EFFORT_NOT_SUPPORTED': Record<string, never>;
    'dsh-bridge/SESSION_NOT_FOUND': Record<string, never>;
    'dsh-bridge/SESSION_BUSY': Record<string, never>;
    'dsh-bridge/SESSION_BOUND': Record<string, never>;
    'dsh-bridge/SESSION_DELETE_UNSUPPORTED': Record<string, never>;
    'dsh-bridge/WORKSPACE_NOT_FOUND': Record<string, never>;
    'dsh-bridge/WORKSPACE_MISMATCH': Record<string, never>;
    'dsh-bridge/INVALID_TITLE': Record<string, never>;
    'dsh-bridge/INTERNAL_ERROR': Record<string, never>;
  }
}

function asRemoteError(error: unknown): unknown {
  if (!(error instanceof BridgeError)) return error;
  const code = `dsh-bridge/${error.code}`;
  switch (code) {
    case 'dsh-bridge/INVALID_REQUEST':
    case 'dsh-bridge/MODEL_NOT_FOUND':
    case 'dsh-bridge/MODEL_AMBIGUOUS':
    case 'dsh-bridge/MODEL_CATALOG_UNAVAILABLE':
    case 'dsh-bridge/REASONING_EFFORT_NOT_SUPPORTED':
    case 'dsh-bridge/SESSION_NOT_FOUND':
    case 'dsh-bridge/SESSION_BUSY':
    case 'dsh-bridge/SESSION_BOUND':
    case 'dsh-bridge/SESSION_DELETE_UNSUPPORTED':
    case 'dsh-bridge/WORKSPACE_NOT_FOUND':
    case 'dsh-bridge/WORKSPACE_MISMATCH':
    case 'dsh-bridge/INVALID_TITLE':
      return new RemoteError(code as RemoteErrorCode, error.message, {});
    default:
      return new RemoteError('dsh-bridge/INTERNAL_ERROR', error.message, {});
  }
}

async function translate<T>(action: () => Promise<T>): Promise<T> {
  try {
    return await action();
  } catch (error: unknown) {
    throw asRemoteError(error);
  }
}

/**
 * Same-process Typert Remote exposed to the DSH Web client. The namespace is
 * `dshBridge`; the client mounts only these purpose-built methods. None of
 * them accepts a token, URL, header, or arbitrary session-controller request.
 */
export class BridgeRemoteService extends TypertRemoteService {
  constructor(context: Context, private readonly control: BridgeControl) {
    super(context, 'dshBridge');
  }

  @Remote
  async getState(): Promise<BridgeUiState> {
    return await translate(() => this.control.getState());
  }

  @Remote
  async updateBinding(value: unknown): Promise<BridgeBinding> {
    return await translate(() => this.control.updateBinding(value));
  }

  @Remote
  async setDefaultModel(value: unknown): Promise<BridgeDefaultModel | null> {
    return await translate(() => this.control.setDefaultModel(value));
  }

  @Remote
  async createSession(value: unknown): Promise<BridgeCreateSessionResult> {
    return await translate(() => this.control.createSession(value));
  }

  @Remote
  async setSessionModel(value: unknown): Promise<BridgeSetSessionModelResult> {
    return await translate(() => this.control.setSessionModel(value));
  }

  @Remote
  async deleteSession(value: unknown): Promise<BridgeDeleteSessionResult> {
    return await translate(() => this.control.deleteSession(value));
  }

  @Remote
  async updateCleanupPolicy(value: unknown): Promise<BridgeAutoCleanupPolicy> {
    return await translate(() => this.control.updateCleanupPolicy(value));
  }

  @Remote
  async runCleanup(value: unknown): Promise<BridgeCleanupResult> {
    return await translate(() => this.control.runCleanup(value));
  }

  @Remote
  async unarchiveSession(value: unknown): Promise<readonly string[]> {
    return await translate(() => this.control.unarchiveSession(value));
  }
}
