import { InvalidRequestError } from './errors.js';
import type { ModelSelectionInput } from './model-adapter.js';

/**
 * Request-independent validation shared by the loopback HTTP API and the native
 * DSH client Remote. The UI is not trusted more than an HTTP caller: both
 * paths must reject malformed or missing values before reaching DSH.
 */
export interface CreateSessionInput {
  readonly workspace: string;
  readonly title?: string;
  readonly selection?: ModelSelectionInput;
}

export interface SetSessionModelInput {
  readonly sessionId: string;
  readonly selection: ModelSelectionInput;
}

export interface DeleteSessionInput {
  readonly sessionId: string;
}

export interface BindingUpdateInput {
  readonly sessionId: string | null;
  readonly workspace?: string;
}

function isRecord(value: unknown): value is Record<string, unknown> {
  return typeof value === 'object' && value !== null && !Array.isArray(value);
}

function optionalNonEmptyString(body: Record<string, unknown>, field: string): string | undefined {
  const value = body[field];
  if (value === undefined || value === null) return undefined;
  if (typeof value !== 'string' || value.trim() === '') {
    throw new InvalidRequestError(`"${field}" must be a non-empty string when provided`);
  }
  return value;
}

function requireNonEmptyString(body: Record<string, unknown>, field: string): string {
  const value = body[field];
  if (typeof value !== 'string' || value.trim() === '') {
    throw new InvalidRequestError(`"${field}" must be a non-empty string`);
  }
  return value;
}

export function parseOptionalModelSelection(body: Record<string, unknown>): ModelSelectionInput | undefined {
  const model = optionalNonEmptyString(body, 'model');
  const provider = optionalNonEmptyString(body, 'provider');
  const reasoningEffort = optionalNonEmptyString(body, 'reasoning_effort');
  if (model === undefined) {
    if (provider !== undefined || reasoningEffort !== undefined) {
      throw new InvalidRequestError('"model" is required when provider or reasoning_effort is provided');
    }
    return undefined;
  }
  return {
    model,
    ...(provider === undefined ? {} : { provider }),
    ...(reasoningEffort === undefined ? {} : { reasoning_effort: reasoningEffort }),
  };
}

export function parseRequiredModelSelection(value: unknown): ModelSelectionInput {
  if (!isRecord(value)) throw new InvalidRequestError('Request body must be a JSON object');
  const selection = parseOptionalModelSelection(value);
  if (selection === undefined) throw new InvalidRequestError('"model" is required');
  return selection;
}

export function parseCreateSessionBody(value: unknown): CreateSessionInput {
  if (!isRecord(value)) throw new InvalidRequestError('Request body must be a JSON object');
  const workspace = requireNonEmptyString(value, 'workspace');
  const selection = parseOptionalModelSelection(value);
  const title = value.title;
  if (title === undefined) return { workspace, ...(selection === undefined ? {} : { selection }) };
  if (typeof title !== 'string' || title.trim() === '') {
    throw new InvalidRequestError('"title" must be a non-empty string when provided');
  }
  return { workspace, title, ...(selection === undefined ? {} : { selection }) };
}

export function parseSetSessionModelBody(value: unknown): SetSessionModelInput {
  if (!isRecord(value)) throw new InvalidRequestError('Request body must be a JSON object');
  return {
    sessionId: requireNonEmptyString(value, 'session_id'),
    selection: parseRequiredModelSelection(value),
  };
}

export function parseDeleteSessionBody(value: unknown): DeleteSessionInput {
  if (!isRecord(value)) throw new InvalidRequestError('Request body must be a JSON object');
  return {
    sessionId: requireNonEmptyString(value, 'session_id'),
  };
}

export function parseBindingUpdate(value: unknown): BindingUpdateInput {
  if (!isRecord(value)) throw new InvalidRequestError('Request body must be a JSON object');
  if (!('session_id' in value)) {
    throw new InvalidRequestError('"session_id" is required (a non-empty string or null)');
  }
  const rawSessionId = value.session_id;
  const rawWorkspace = value.workspace;
  if (
    rawWorkspace !== undefined &&
    rawWorkspace !== null &&
    (typeof rawWorkspace !== 'string' || rawWorkspace.trim() === '')
  ) {
    throw new InvalidRequestError('"workspace" must be a non-empty string when provided');
  }
  if (rawSessionId === null) {
    if (rawWorkspace !== undefined && rawWorkspace !== null) {
      throw new InvalidRequestError('"workspace" requires a non-empty "session_id"');
    }
    return { sessionId: null };
  }
  if (typeof rawSessionId !== 'string' || rawSessionId.trim() === '') {
    throw new InvalidRequestError('"session_id" must be a non-empty string or null');
  }
  const sessionId = rawSessionId.trim();
  if (rawWorkspace === undefined || rawWorkspace === null) return { sessionId };
  return { sessionId, workspace: rawWorkspace };
}
