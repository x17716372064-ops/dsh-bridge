import type { BridgeAutoCleanupPolicy, BridgeDefaultModel, BridgeDefaultModelPatch } from './config.js';
import {
  InvalidRequestError,
  ModelAmbiguousError,
  ModelNotFoundError,
  ReasoningEffortNotSupportedError,
} from './errors.js';
import type { BridgeModelInfo, ModelSelectionInput } from './model-adapter.js';

/**
 * Request-independent validation shared by the loopback HTTP API and the native
 * DSH client Remote. The UI is not trusted more than an HTTP caller: both
 * paths must reject malformed or missing values before reaching DSH.
 */
export interface CreateSessionInput {
  readonly workspace: string;
  readonly title?: string;
  readonly selection?: ModelSelectionInput;
  /** Caller-supplied effort without a model; only usable with a configured default model. */
  readonly requestedReasoningEffort?: string;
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

/**
 * Parse a `PUT /default-model` body or the equivalent UI/Remote argument.
 * `{ default_model: null }` clears the setting; otherwise `default_model` must
 * be an object carrying a non-empty `model`. In `adaptive` mode any supplied
 * `reasoning_effort` must be null; `fixed` mode accepts an optional non-empty
 * effort string.
 */
export function parseDefaultModelPatch(value: unknown): BridgeDefaultModelPatch {
  if (!isRecord(value)) throw new InvalidRequestError('Request body must be a JSON object');
  if (!('default_model' in value)) {
    throw new InvalidRequestError('"default_model" is required (an object or null)');
  }
  const raw = value.default_model;
  if (raw === null) return null;
  if (!isRecord(raw)) {
    throw new InvalidRequestError('"default_model" must be a JSON object or null');
  }
  const source = raw;
  const model = source.model;
  if (typeof model !== 'string' || model.trim() === '') {
    throw new InvalidRequestError('"default_model.model" must be a non-empty string');
  }
  let provider: string | null = null;
  if (source.provider !== undefined && source.provider !== null) {
    if (typeof source.provider !== 'string' || source.provider.trim() === '') {
      throw new InvalidRequestError('"default_model.provider" must be a non-empty string or null');
    }
    provider = source.provider;
  }
  const rawMode = source.reasoning_mode === undefined ? 'adaptive' : source.reasoning_mode;
  if (rawMode !== 'adaptive' && rawMode !== 'fixed') {
    throw new InvalidRequestError('"default_model.reasoning_mode" must be "adaptive" or "fixed"');
  }
  let reasoningEffort: string | null = null;
  if (source.reasoning_effort !== undefined && source.reasoning_effort !== null) {
    if (typeof source.reasoning_effort !== 'string' || source.reasoning_effort.trim() === '') {
      throw new InvalidRequestError('"default_model.reasoning_effort" must be a non-empty string or null');
    }
    if (rawMode === 'adaptive') {
      throw new InvalidRequestError('"default_model.reasoning_effort" must be null when reasoning_mode is "adaptive"');
    }
    reasoningEffort = source.reasoning_effort;
  }
  return { model, provider, reasoning_mode: rawMode, reasoning_effort: reasoningEffort };
}

export function parseCreateSessionBody(value: unknown): CreateSessionInput {
  if (!isRecord(value)) throw new InvalidRequestError('Request body must be a JSON object');
  const workspace = requireNonEmptyString(value, 'workspace');
  const hasModel = value.model !== undefined && value.model !== null;
  const selection = hasModel ? parseOptionalModelSelection(value) : undefined;
  const title = value.title;
  let requestedReasoningEffort: string | undefined;
  if (selection === undefined) {
    // Without an explicit model only a reasoning effort may ride along; it is
    // resolved against the configured default model by the caller.
    if (value.provider !== undefined && value.provider !== null) {
      throw new InvalidRequestError('"model" is required when provider is provided');
    }
    const rawEffort = value.reasoning_effort;
    if (rawEffort !== undefined && rawEffort !== null) {
      if (typeof rawEffort !== 'string' || rawEffort.trim() === '') {
        throw new InvalidRequestError('"reasoning_effort" must be a non-empty string when provided');
      }
      requestedReasoningEffort = rawEffort;
    }
  }
  let resolvedTitle: string | undefined;
  if (title !== undefined) {
    if (typeof title !== 'string' || title.trim() === '') {
      throw new InvalidRequestError('"title" must be a non-empty string when provided');
    }
    resolvedTitle = title;
  }
  return {
    workspace,
    ...(resolvedTitle === undefined ? {} : { title: resolvedTitle }),
    ...(selection === undefined ? {} : { selection }),
    ...(requestedReasoningEffort === undefined ? {} : { requestedReasoningEffort }),
  };
}

/**
 * Combine a caller's explicit session selection with the persisted default
 * model. An explicit model always wins untouched. When the caller omitted the
 * model, the default model's model/provider are applied; adaptive mode keeps
 * only the caller's reasoning effort (none when omitted), fixed mode falls
 * back to the configured effort when the caller did not pass one.
 */
export function resolveSessionSelection(
  input: Pick<CreateSessionInput, 'selection' | 'requestedReasoningEffort'>,
  defaultModel: BridgeDefaultModel | null,
): ModelSelectionInput | undefined {
  if (input.selection !== undefined) return input.selection;
  const effort = input.requestedReasoningEffort;
  if (defaultModel === null) {
    // Without a default model there is nothing to attach a lone effort to.
    if (effort !== undefined) {
      throw new InvalidRequestError('"model" is required when provider or reasoning_effort is provided');
    }
    return undefined;
  }
  const effectiveEffort =
    defaultModel.reasoning_mode === 'adaptive'
      ? effort
      : (effort ?? defaultModel.reasoning_effort ?? undefined);
  return {
    model: defaultModel.model,
    ...(defaultModel.provider === null ? {} : { provider: defaultModel.provider }),
    ...(effectiveEffort === undefined ? {} : { reasoning_effort: effectiveEffort }),
  };
}

/**
 * Validate a parsed default-model patch against the live DSH catalog. The
 * provider disambiguates duplicate model ids: unlike a per-session choice,
 * the persisted global default never falls back to the catalog default, so a
 * model offered by several providers without an explicit provider is rejected
 * as ambiguous. A fixed reasoning effort must be offered by the chosen model.
 * Returns the canonical value to persist or throws a structured BridgeError
 * without touching any storage.
 */
export function resolveDefaultModelAgainstCatalog(
  patch: Exclude<BridgeDefaultModelPatch, null>,
  models: readonly BridgeModelInfo[],
): BridgeDefaultModel {
  const candidates = models.filter(
    (model) => model.id === patch.model && (patch.provider === null || model.provider === patch.provider),
  );
  if (candidates.length === 0) throw new ModelNotFoundError(patch.model);
  if (candidates.length > 1) throw new ModelAmbiguousError(patch.model);
  const selected = candidates[0];
  if (selected === undefined) throw new ModelNotFoundError(patch.model);
  const effort = patch.reasoning_mode === 'fixed' ? patch.reasoning_effort : null;
  if (effort !== null && !selected.reasoning_efforts.some((choice) => choice.id === effort)) {
    throw new ReasoningEffortNotSupportedError(selected.id, effort);
  }
  return {
    model: selected.id,
    provider: selected.provider,
    reasoning_mode: patch.reasoning_mode,
    reasoning_effort: effort,
  };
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
    allow_unverified_cascade?: boolean;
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
  if ('allow_unverified_cascade' in value && value.allow_unverified_cascade !== undefined) {
    if (typeof value.allow_unverified_cascade !== 'boolean') {
      throw new InvalidRequestError('"allow_unverified_cascade" must be a boolean');
    }
    patch.allow_unverified_cascade = value.allow_unverified_cascade;
  }
  return patch;
}
