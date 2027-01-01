import type { BridgeAutoCleanupPolicy } from './config.js';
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

export interface CleanupRequestInput {
  readonly dryRun: boolean;
  readonly workspace?: string;
  readonly confirmedSessionIds?: readonly string[];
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

function parseOptionalBoundedInt(
  body: Record<string, unknown>,
  field: string,
  min: number,
  max: number,
): number | undefined {
  if (!(field in body) || body[field] === undefined) return undefined;
  const raw = body[field];
  if (typeof raw !== 'number' || !Number.isInteger(raw) || raw < min || raw > max) {
    throw new InvalidRequestError(`"${field}" must be an integer between ${min} and ${max}`);
  }
  return raw;
}

export function parseCleanupRequestBody(value: unknown): CleanupRequestInput {
  if (value === undefined) return { dryRun: true };
  if (value === null) throw new InvalidRequestError('Request body must be a JSON object');
  if (!isRecord(value)) throw new InvalidRequestError('Request body must be a JSON object');
  for (const key of Object.keys(value)) {
    if (key !== 'dry_run' && key !== 'workspace' && key !== 'confirmed_session_ids') {
      throw new InvalidRequestError(`Unknown cleanup request field "${key}"`);
    }
  }
  let dryRun = true;
  if ('dry_run' in value && value.dry_run !== undefined) {
    if (typeof value.dry_run !== 'boolean') {
      throw new InvalidRequestError('"dry_run" must be a boolean when provided');
    }
    dryRun = value.dry_run;
  }
  const workspace = optionalNonEmptyString(value, 'workspace');
  let confirmedSessionIds: readonly string[] | undefined;
  if ('confirmed_session_ids' in value && value.confirmed_session_ids !== undefined) {
    const raw = value.confirmed_session_ids;
    if (!Array.isArray(raw)) {
      throw new InvalidRequestError('"confirmed_session_ids" must be an array of session ids');
    }
    const ids: string[] = [];
    for (const item of raw) {
      if (typeof item !== 'string' || item.trim() === '') {
        throw new InvalidRequestError('"confirmed_session_ids" must contain only non-empty strings');
      }
      if (!ids.includes(item)) ids.push(item);
    }
    confirmedSessionIds = ids;
  }
  if (!dryRun && confirmedSessionIds === undefined) {
    throw new InvalidRequestError(
      '"confirmed_session_ids" is required when "dry_run" is false (use [] to confirm an empty cleanup)',
    );
  }
  return {
    dryRun,
    ...(workspace === undefined ? {} : { workspace }),
    ...(confirmedSessionIds === undefined ? {} : { confirmedSessionIds }),
  };
}

export function parseCleanupPolicyPatch(value: unknown): Partial<BridgeAutoCleanupPolicy> {
  if (!isRecord(value)) throw new InvalidRequestError('Request body must be a JSON object');
  const patch: {
    enabled?: boolean;
    keep_per_workspace?: number;
    max_age_days?: number;
    interval_minutes?: number;
  } = {};
  if ('enabled' in value && value.enabled !== undefined) {
    if (typeof value.enabled !== 'boolean') {
      throw new InvalidRequestError('"enabled" must be a boolean');
    }
    patch.enabled = value.enabled;
  }
  const keep = parseOptionalBoundedInt(value, 'keep_per_workspace', 0, 1000);
  if (keep !== undefined) patch.keep_per_workspace = keep;
  const maxAge = parseOptionalBoundedInt(value, 'max_age_days', 0, 3650);
  if (maxAge !== undefined) patch.max_age_days = maxAge;
  const interval = parseOptionalBoundedInt(value, 'interval_minutes', 5, 10080);
  if (interval !== undefined) patch.interval_minutes = interval;
  return patch;
}
