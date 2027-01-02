import { randomBytes } from 'node:crypto';
import { chmodSync, existsSync, mkdirSync, readFileSync, renameSync, unlinkSync, writeFileSync } from 'node:fs';
import { homedir } from 'node:os';
import { dirname, join, resolve } from 'node:path';
import z from '@deepseek-ai/schemastery';

export const DEFAULT_PORT = 17890;
export const LOOPBACK_HOST = '127.0.0.1';
export const DEFAULT_CONFIG_FILENAME = 'commander-bridge.json';

/** User-editable portion of the Cordis plugin config. */
export interface BridgePluginConfig {
  /** Optional override for the loopback port (1-65535). Default 17890. */
  readonly port?: number;
  /** Optional override for the config file location. Default ~/.dsh/commander-bridge.json. */
  readonly configPath?: string;
  /** Optional default session used when no manual binding exists in the config file. */
  readonly defaultSessionId?: string;
}

/**
 * Native DSH/Cordis config schema. DSH's config inspector only projects native
 * Schemastery graphs, so the optional fields are declared here rather than
 * being accepted only by loadOrCreateConfig's runtime checks.
 */
export const Config = z.object({
  port: z.number().step(1).min(1).max(65535).description('Loopback bridge port (1-65535). Default 17890.'),
  configPath: z.string().description('Optional bridge config path. Default: ~/.dsh/commander-bridge.json.'),
  defaultSessionId: z.string().description(
    'Optional fallback DSH session id used when commander-bridge.json has no default_session_id binding.',
  ),
});

/** Resolved bridge runtime configuration. The host is always loopback. */
export interface BridgeConfig {
  readonly host: typeof LOOPBACK_HOST;
  readonly port: number;
  readonly token: string;
  readonly configPath: string;
  /** Fallback session id from Cordis config; a manual file binding takes precedence. */
  readonly defaultSessionId?: string;
}

/** Persistent default session/project binding stored in commander-bridge.json. */
export interface BridgeBinding {
  readonly default_workspace: string | null;
  readonly default_session_id: string | null;
}

/** Policy controlling automatic cleanup of bridge-managed stale DSH sessions. */
export interface BridgeAutoCleanupPolicy {
  readonly enabled: boolean;
  readonly keep_per_workspace: number;
  readonly max_age_days: number;
  readonly interval_minutes: number;
  /** Opt-in to native deletion when DSH cannot report the cascade scope. */
  readonly allow_unverified_cascade: boolean;
}

export const DEFAULT_AUTO_CLEANUP_POLICY: BridgeAutoCleanupPolicy = {
  enabled: true,
  keep_per_workspace: 3,
  max_age_days: 0,
  interval_minutes: 60,
  allow_unverified_cascade: false,
};

/** Reasoning mode of the persisted global default model. */
export type DefaultModelReasoningMode = 'adaptive' | 'fixed';

/**
 * Optional global default model stored in commander-bridge.json.
 * `adaptive` leaves the reasoning effort to the caller per task difficulty;
 * `fixed` lets the bridge fall back to `reasoning_effort` when a caller omits it.
 */
export interface BridgeDefaultModel {
  readonly model: string;
  readonly provider: string | null;
  readonly reasoning_mode: DefaultModelReasoningMode;
  readonly reasoning_effort: string | null;
}

/** Patch accepted by the default-model store. `null` clears the setting. */
export type BridgeDefaultModelPatch = BridgeDefaultModel | null;

/** Storage abstraction used by the HTTP binding endpoints. */
export interface BindingStore {
  get(): BridgeBinding;
  update(patch: Partial<BridgeBinding>): BridgeBinding;
}

/** Storage abstraction for the optional global default model. */
export interface DefaultModelStore {
  get(): BridgeDefaultModel | null;
  update(patch: BridgeDefaultModelPatch): BridgeDefaultModel | null;
}

/** Storage abstraction for auto-cleanup policy and bridge-managed session ids. */
export interface AutoCleanupStore {
  getPolicy(): BridgeAutoCleanupPolicy;
  updatePolicy(patch: Partial<BridgeAutoCleanupPolicy>): BridgeAutoCleanupPolicy;
  getManagedSessionIds(): readonly string[];
  trackManagedSession(sessionId: string): void;
  untrackManagedSessions(sessionIds: readonly string[]): void;
  getArchivedSessionIds(): readonly string[];
  archiveSessions(sessionIds: readonly string[]): readonly string[];
  unarchiveSession(sessionId: string): readonly string[];
}

export interface FileBindingStoreOptions {
  readonly configPath: string;
  /** Used only when the file has no default_session_id key at all. */
  readonly fallbackSessionId?: string;
}

function isRecord(value: unknown): value is Record<string, unknown> {
  return typeof value === 'object' && value !== null && !Array.isArray(value);
}

function parsePort(raw: unknown, label: string): number {
  const value = typeof raw === 'string' ? Number(raw.trim()) : raw;
  if (typeof value !== 'number' || !Number.isInteger(value) || value < 1 || value > 65535) {
    throw new Error(`${label} must be an integer between 1 and 65535`);
  }
  return value;
}

function optionalPort(raw: unknown, label: string): number | undefined {
  if (raw === undefined || raw === null || (typeof raw === 'string' && raw.trim() === '')) return undefined;
  return parsePort(raw, label);
}

function optionalPluginSessionId(raw: unknown): string | undefined {
  if (raw === undefined || raw === null) return undefined;
  if (typeof raw !== 'string') throw new Error('Cordis config "defaultSessionId" must be a string');
  const trimmed = raw.trim();
  return trimmed === '' ? undefined : trimmed;
}

export function defaultConfigPath(env: NodeJS.ProcessEnv = process.env): string {
  const override = env.DSH_BRIDGE_CONFIG;
  if (override !== undefined && override.trim() !== '') return resolve(override.trim());
  return join(homedir(), '.dsh', DEFAULT_CONFIG_FILENAME);
}

function readExisting(configPath: string): Record<string, unknown> | undefined {
  if (!existsSync(configPath)) return undefined;
  let parsed: unknown;
  try {
    parsed = JSON.parse(readFileSync(configPath, 'utf8')) as unknown;
  } catch {
    // A malformed file may be a deliberate edit or another program's file. Never
    // silently replace it: a regenerated token would break the paired client.
    throw new Error(`Bridge config at ${configPath} is not valid JSON; refusing to overwrite it`);
  }
  if (!isRecord(parsed)) {
    throw new Error(`Bridge config at ${configPath} must contain a JSON object; refusing to overwrite it`);
  }
  return parsed;
}

function waitBeforeAtomicRetry(milliseconds: number): void {
  // Config mutations are synchronous, so use a short blocking wait. Windows can
  // briefly hold the destination during antivirus/indexer scans; retrying the
  // atomic rename avoids spurious policy/tracking write failures.
  Atomics.wait(new Int32Array(new SharedArrayBuffer(4)), 0, 0, milliseconds);
}

function writeConfigAtomically(configPath: string, content: string): void {
  const directory = dirname(configPath);
  mkdirSync(directory, { recursive: true });
  const temporary = `${configPath}.${process.pid}.${randomBytes(6).toString('hex')}.tmp`;
  try {
    writeFileSync(temporary, content, { encoding: 'utf8', mode: 0o600 });
    try {
      chmodSync(temporary, 0o600);
    } catch {
      // Windows does not implement POSIX mode bits. The file is still created
      // under the user's profile directory, and the 0600 mode applies on POSIX.
    }
    for (let attempt = 0; ; attempt += 1) {
      try {
        renameSync(temporary, configPath);
        break;
      } catch (error: unknown) {
        const code = (error as NodeJS.ErrnoException | undefined)?.code;
        const retryable = code === 'EPERM' || code === 'EBUSY' || code === 'EACCES';
        if (!retryable || attempt >= 5) throw error;
        waitBeforeAtomicRetry(10 * 2 ** attempt);
      }
    }
  } catch (error: unknown) {
    try {
      unlinkSync(temporary);
    } catch {
      // Removal of the temporary file is best-effort.
    }
    throw error;
  }
}

interface StoredBindingFields {
  readonly workspace: string | null | undefined;
  readonly sessionId: string | null | undefined;
}

function storedBindingField(
  stored: Record<string, unknown>,
  key: 'default_workspace' | 'default_session_id',
): string | null | undefined {
  if (!(key in stored)) return undefined;
  const raw = stored[key];
  if (raw === null) return null;
  if (typeof raw !== 'string') {
    throw new Error(`Stored config "${key}" must be a string or null`);
  }
  const trimmed = raw.trim();
  return trimmed === '' ? null : trimmed;
}

function readBindingFields(stored: Record<string, unknown>): StoredBindingFields {
  return {
    workspace: storedBindingField(stored, 'default_workspace'),
    sessionId: storedBindingField(stored, 'default_session_id'),
  };
}

function storedOptionalString(
  stored: Record<string, unknown>,
  key: string,
  label: string,
): string | null {
  if (!(key in stored) || stored[key] === null || stored[key] === undefined) return null;
  const raw = stored[key];
  if (typeof raw !== 'string') {
    throw new Error(`Stored config "${label}" must be a string or null`);
  }
  const trimmed = raw.trim();
  return trimmed === '' ? null : trimmed;
}

/**
 * Read the optional `default_model` object. A missing or null field is a
 * legacy config with no default model and reads as null without rewriting.
 * A stored adaptive entry carrying a non-empty reasoning effort is corrupt
 * (adaptive leaves the effort to each caller) and is rejected, never silently
 * normalized, so a later write cannot overwrite the file.
 */
function readDefaultModel(stored: Record<string, unknown> | undefined): BridgeDefaultModel | null {
  if (stored === undefined || !('default_model' in stored)) return null;
  const raw = stored.default_model;
  if (raw === null || raw === undefined) return null;
  if (!isRecord(raw)) {
    throw new Error('Stored config "default_model" must be a JSON object or null');
  }
  const model = typeof raw.model === 'string' ? raw.model.trim() : '';
  if (model === '') {
    throw new Error('Stored config "default_model.model" must be a non-empty string');
  }
  const mode = raw.reasoning_mode === undefined ? 'adaptive' : raw.reasoning_mode;
  if (mode !== 'adaptive' && mode !== 'fixed') {
    throw new Error('Stored config "default_model.reasoning_mode" must be "adaptive" or "fixed"');
  }
  const provider = storedOptionalString(raw, 'provider', 'default_model.provider');
  const reasoningEffort = storedOptionalString(raw, 'reasoning_effort', 'default_model.reasoning_effort');
  if (mode === 'adaptive' && reasoningEffort !== null) {
    throw new Error('Stored config "default_model.reasoning_effort" must be null when reasoning_mode is "adaptive"');
  }
  return {
    model,
    provider,
    reasoning_mode: mode,
    reasoning_effort: reasoningEffort,
  };
}

/**
 * Load ~/.dsh/commander-bridge.json, creating it (and a 256-bit random token)
 * when absent. Precedence for the port: Cordis config, DSH_BRIDGE_PORT, the
 * existing file, then 17890. The listener host cannot be configured away from
 * loopback. The token is never logged or returned in HTTP responses.
 *
 * Unknown fields and the persistent binding fields are preserved on rewrite.
 * The Cordis-only defaultSessionId is a fallback and is not copied into the
 * file; a manual binding in the file takes precedence over it.
 */
export function loadOrCreateConfig(
  options: { readonly config?: BridgePluginConfig; readonly env?: NodeJS.ProcessEnv } = {},
): BridgeConfig {
  const env = options.env ?? process.env;
  const rawConfig: unknown = options.config ?? {};
  if (!isRecord(rawConfig)) throw new Error('Cordis plugin config for dsh-bridge must be an object');
  const rawConfigPath = rawConfig.configPath;
  if (rawConfigPath !== undefined && typeof rawConfigPath !== 'string') {
    throw new Error('Cordis config "configPath" must be a string');
  }
  const pluginDefaultSessionId = optionalPluginSessionId(rawConfig.defaultSessionId);
  const configPath = rawConfigPath !== undefined ? resolve(rawConfigPath) : defaultConfigPath(env);
  const existing = readExisting(configPath);
  const existingBinding = existing === undefined ? undefined : readBindingFields(existing);
  if (existing !== undefined) {
    // Refuse to canonicalize a file whose cleanup/archive fields are corrupt.
    readAutoCleanupPolicy(existing);
    readManagedSessionIds(existing);
    readArchivedSessionIds(existing);
  }

  const port =
    optionalPort(rawConfig.port, 'Cordis config "port"') ??
    optionalPort(env.DSH_BRIDGE_PORT, 'Environment variable DSH_BRIDGE_PORT') ??
    (existing !== undefined && existing.port !== undefined && existing.port !== null
      ? parsePort(existing.port, 'Stored config "port"')
      : DEFAULT_PORT);

  // Only reuse a token that still looks like a strong random value. A missing,
  // short, or malformed token is regenerated rather than honored.
  const existingToken = typeof existing?.token === 'string' ? existing.token : undefined;
  const token = existingToken !== undefined && existingToken.length >= 32 ? existingToken : randomBytes(32).toString('hex');

  const canonical: Record<string, unknown> = existing === undefined ? {} : { ...existing };
  canonical.host = LOOPBACK_HOST;
  canonical.port = port;
  canonical.token = token;
  if (existingBinding?.workspace !== undefined) canonical.default_workspace = existingBinding.workspace;
  if (existingBinding?.sessionId !== undefined) canonical.default_session_id = existingBinding.sessionId;
  const serialized = `${JSON.stringify(canonical, null, 2)}\n`;
  let needsWrite = existing === undefined;
  if (!needsWrite) {
    let current = '';
    try {
      current = readFileSync(configPath, 'utf8');
    } catch {
      needsWrite = true;
    }
    needsWrite = needsWrite || current !== serialized;
  }
  if (needsWrite) writeConfigAtomically(configPath, serialized);

  const base: BridgeConfig = { host: LOOPBACK_HOST, port, token, configPath };
  return pluginDefaultSessionId === undefined ? base : { ...base, defaultSessionId: pluginDefaultSessionId };
}

/**
 * File-backed manual binding. `get()` reads the current file so external edits
 * and every PUT are visible without caching. `update()` merges the patch into
 * the current JSON object and atomically replaces the file, preserving the
 * token, port, host, and any unrelated fields.
 *
 * An explicit `null` (or an empty string) in the file means "unbound" and also
 * suppresses the Cordis defaultSessionId fallback. Only a missing key falls
 * back to the plugin config.
 */
export class FileBindingStore implements BindingStore {
  private readonly configPath: string;
  private readonly fallbackSessionId: string | undefined;

  constructor(options: FileBindingStoreOptions) {
    this.configPath = resolve(options.configPath);
    const fallback = options.fallbackSessionId?.trim();
    this.fallbackSessionId = fallback === undefined || fallback === '' ? undefined : fallback;
  }

  private effective(existing: Record<string, unknown> | undefined): BridgeBinding {
    const fields = existing === undefined ? undefined : readBindingFields(existing);
    const workspace = fields?.workspace ?? null;
    const session =
      fields?.sessionId !== undefined ? fields.sessionId : (this.fallbackSessionId ?? null);
    return { default_workspace: workspace, default_session_id: session };
  }

  get(): BridgeBinding {
    return this.effective(readExisting(this.configPath));
  }

  update(patch: Partial<BridgeBinding>): BridgeBinding {
    const existing = readExisting(this.configPath);
    if (existing === undefined) {
      throw new Error(`Bridge config at ${this.configPath} is missing; refusing to update binding`);
    }
    readAutoCleanupPolicy(existing);
    readManagedSessionIds(existing);
    readArchivedSessionIds(existing);
    const current = this.effective(existing);
    const next: BridgeBinding = {
      default_workspace: patch.default_workspace !== undefined ? patch.default_workspace : current.default_workspace,
      default_session_id: patch.default_session_id !== undefined ? patch.default_session_id : current.default_session_id,
    };
    const stored: Record<string, unknown> = {
      ...existing,
      default_workspace: next.default_workspace,
      default_session_id: next.default_session_id,
    };
    writeConfigAtomically(this.configPath, `${JSON.stringify(stored, null, 2)}\n`);
    return next;
  }
}

/**
 * File-backed global default model. Reads the file on every call so external
 * edits are visible, and writes by merging into the current JSON object so
 * the token, bindings, cleanup policy, managed ids and unknown fields survive.
 */
export class FileDefaultModelStore implements DefaultModelStore {
  private readonly configPath: string;

  constructor(options: { readonly configPath: string }) {
    this.configPath = resolve(options.configPath);
  }

  get(): BridgeDefaultModel | null {
    return readDefaultModel(readExisting(this.configPath));
  }

  update(patch: BridgeDefaultModelPatch): BridgeDefaultModel | null {
    const existing = readExisting(this.configPath);
    if (existing === undefined) {
      throw new Error(`Bridge config at ${this.configPath} is missing; refusing to update default_model`);
    }
    // Validate any stored value before overwriting so a corrupted file is
    // reported instead of being silently replaced by a later write.
    readDefaultModel(existing);
    readAutoCleanupPolicy(existing);
    readManagedSessionIds(existing);
    readArchivedSessionIds(existing);
    const next = patch === null ? null : readDefaultModel({ default_model: patch });
    const stored: Record<string, unknown> = {
      ...existing,
      default_model: next,
    };
    writeConfigAtomically(this.configPath, `${JSON.stringify(stored, null, 2)}\n`);
    return next;
  }
}

function parseBoundedInt(raw: unknown, label: string, min: number, max: number): number {
  if (typeof raw !== 'number' || !Number.isInteger(raw) || raw < min || raw > max) {
    throw new Error(`${label} must be an integer between ${min} and ${max}`);
  }
  return raw;
}

function readAutoCleanupPolicy(stored: Record<string, unknown> | undefined): BridgeAutoCleanupPolicy {
  // Validate every known persisted field before any writer can normalize the
  // file, even when auto_cleanup itself is absent.
  readArchivedSessionIds(stored);
  if (stored === undefined || !('auto_cleanup' in stored) || stored.auto_cleanup === undefined || stored.auto_cleanup === null) {
    return { ...DEFAULT_AUTO_CLEANUP_POLICY };
  }
  const raw = stored.auto_cleanup;
  if (!isRecord(raw)) {
    throw new Error('Stored config "auto_cleanup" must be a JSON object');
  }
  const enabled =
    raw.enabled === undefined ? DEFAULT_AUTO_CLEANUP_POLICY.enabled : raw.enabled;
  if (typeof enabled !== 'boolean') {
    throw new Error('Stored config "auto_cleanup.enabled" must be a boolean');
  }
  const allow_unverified_cascade =
    raw.allow_unverified_cascade === undefined
      ? DEFAULT_AUTO_CLEANUP_POLICY.allow_unverified_cascade
      : raw.allow_unverified_cascade;
  if (typeof allow_unverified_cascade !== 'boolean') {
    throw new Error('Stored config "auto_cleanup.allow_unverified_cascade" must be a boolean');
  }
  const keep_per_workspace =
    raw.keep_per_workspace === undefined
      ? DEFAULT_AUTO_CLEANUP_POLICY.keep_per_workspace
      : parseBoundedInt(raw.keep_per_workspace, 'Stored config "auto_cleanup.keep_per_workspace"', 0, 1000);
  const max_age_days =
    raw.max_age_days === undefined
      ? DEFAULT_AUTO_CLEANUP_POLICY.max_age_days
      : parseBoundedInt(raw.max_age_days, 'Stored config "auto_cleanup.max_age_days"', 0, 3650);
  const interval_minutes =
    raw.interval_minutes === undefined
      ? DEFAULT_AUTO_CLEANUP_POLICY.interval_minutes
      : parseBoundedInt(raw.interval_minutes, 'Stored config "auto_cleanup.interval_minutes"', 5, 10080);
  return { enabled, keep_per_workspace, max_age_days, interval_minutes, allow_unverified_cascade };
}

function readManagedSessionIds(stored: Record<string, unknown> | undefined): string[] {
  if (stored === undefined || !('managed_session_ids' in stored) || stored.managed_session_ids === undefined || stored.managed_session_ids === null) {
    return [];
  }
  const raw = stored.managed_session_ids;
  if (!Array.isArray(raw)) {
    throw new Error('Stored config "managed_session_ids" must be an array of strings');
  }
  const seen = new Set<string>();
  const result: string[] = [];
  for (const item of raw) {
    if (typeof item !== 'string') continue;
    const trimmed = item.trim();
    if (trimmed === '' || seen.has(trimmed)) continue;
    seen.add(trimmed);
    result.push(trimmed);
  }
  return result;
}

function readArchivedSessionIds(stored: Record<string, unknown> | undefined): string[] {
  if (stored === undefined || !('archived_session_ids' in stored) || stored.archived_session_ids === undefined || stored.archived_session_ids === null) {
    return [];
  }
  const raw = stored.archived_session_ids;
  if (!Array.isArray(raw)) {
    throw new Error('Stored config "archived_session_ids" must be an array of strings');
  }
  const seen = new Set<string>();
  const result: string[] = [];
  for (const item of raw) {
    if (typeof item !== 'string') {
      throw new Error('Stored config "archived_session_ids" must be an array of strings');
    }
    const trimmed = item.trim();
    if (trimmed === '' || seen.has(trimmed)) continue;
    seen.add(trimmed);
    result.push(trimmed);
  }
  return result;
}

/**
 * File-backed storage for automatic session cleanup settings and the allowlist
 * of DSH session ids created or explicitly bound through dsh-bridge.
 * Never deletes unmanaged user-created sessions.
 */
export class FileAutoCleanupStore implements AutoCleanupStore {
  private readonly configPath: string;

  constructor(options: { readonly configPath: string }) {
    this.configPath = resolve(options.configPath);
  }

  getPolicy(): BridgeAutoCleanupPolicy {
    const existing = readExisting(this.configPath);
    return readAutoCleanupPolicy(existing);
  }

  updatePolicy(patch: Partial<BridgeAutoCleanupPolicy>): BridgeAutoCleanupPolicy {
    if (patch.enabled !== undefined && typeof patch.enabled !== 'boolean') {
      throw new Error('Stored config "auto_cleanup.enabled" must be a boolean');
    }
    if (patch.keep_per_workspace !== undefined) {
      parseBoundedInt(patch.keep_per_workspace, 'Stored config "auto_cleanup.keep_per_workspace"', 0, 1000);
    }
    if (patch.max_age_days !== undefined) {
      parseBoundedInt(patch.max_age_days, 'Stored config "auto_cleanup.max_age_days"', 0, 3650);
    }
    if (patch.interval_minutes !== undefined) {
      parseBoundedInt(patch.interval_minutes, 'Stored config "auto_cleanup.interval_minutes"', 5, 10080);
    }
    if (patch.allow_unverified_cascade !== undefined && typeof patch.allow_unverified_cascade !== 'boolean') {
      throw new Error('Stored config "auto_cleanup.allow_unverified_cascade" must be a boolean');
    }
    const existing = readExisting(this.configPath);
    if (existing === undefined) {
      throw new Error(`Bridge config at ${this.configPath} is missing; refusing to update auto_cleanup`);
    }
    const current = readAutoCleanupPolicy(existing);
    readArchivedSessionIds(existing);
    const next: BridgeAutoCleanupPolicy = {
      enabled: patch.enabled !== undefined ? patch.enabled : current.enabled,
      keep_per_workspace:
        patch.keep_per_workspace !== undefined ? patch.keep_per_workspace : current.keep_per_workspace,
      max_age_days: patch.max_age_days !== undefined ? patch.max_age_days : current.max_age_days,
      interval_minutes:
        patch.interval_minutes !== undefined ? patch.interval_minutes : current.interval_minutes,
      allow_unverified_cascade:
        patch.allow_unverified_cascade !== undefined
          ? patch.allow_unverified_cascade
          : current.allow_unverified_cascade,
    };
    const stored: Record<string, unknown> = {
      ...existing,
      // Keep forward-compatible keys inside the policy object too; only the
      // validated fields are normalized and written back.
      auto_cleanup: {
        ...(isRecord(existing.auto_cleanup) ? existing.auto_cleanup : {}),
        ...next,
      },
    };
    writeConfigAtomically(this.configPath, `${JSON.stringify(stored, null, 2)}\n`);
    return next;
  }

  getManagedSessionIds(): readonly string[] {
    return readManagedSessionIds(readExisting(this.configPath));
  }

  trackManagedSession(sessionId: string): void {
    const trimmed = sessionId.trim();
    if (trimmed === '') return;
    const existing = readExisting(this.configPath);
    if (existing === undefined) return;
    readArchivedSessionIds(existing);
    const current = readManagedSessionIds(existing);
    if (current.includes(trimmed)) return;
    const stored: Record<string, unknown> = {
      ...existing,
      managed_session_ids: [...current, trimmed],
    };
    writeConfigAtomically(this.configPath, `${JSON.stringify(stored, null, 2)}\n`);
  }

  untrackManagedSessions(sessionIds: readonly string[]): void {
    if (sessionIds.length === 0) return;
    const remove = new Set(sessionIds.map((id) => id.trim()).filter((id) => id !== ''));
    if (remove.size === 0) return;
    const existing = readExisting(this.configPath);
    if (existing === undefined) return;
    readArchivedSessionIds(existing);
    const current = readManagedSessionIds(existing);
    const next = current.filter((id) => !remove.has(id));
    if (next.length === current.length) return;
    const stored: Record<string, unknown> = {
      ...existing,
      managed_session_ids: next,
    };
    writeConfigAtomically(this.configPath, `${JSON.stringify(stored, null, 2)}\n`);
  }

  getArchivedSessionIds(): readonly string[] {
    return readArchivedSessionIds(readExisting(this.configPath));
  }

  /** Soft-archive ids (trimmed, deduplicated, idempotent); returns the full archived list. */
  archiveSessions(sessionIds: readonly string[]): readonly string[] {
    const add = sessionIds.map((id) => id.trim()).filter((id) => id !== '');
    const existing = readExisting(this.configPath);
    readAutoCleanupPolicy(existing);
    const current = readArchivedSessionIds(existing);
    if (existing === undefined || add.length === 0) return current;
    const next = [...current];
    for (const id of add) {
      if (!next.includes(id)) next.push(id);
    }
    if (next.length === current.length) return current;
    const stored: Record<string, unknown> = { ...existing, archived_session_ids: next };
    writeConfigAtomically(this.configPath, `${JSON.stringify(stored, null, 2)}\n`);
    return next;
  }

  /** Remove an id from the archive (idempotent); returns the remaining archived list. */
  unarchiveSession(sessionId: string): readonly string[] {
    const target = sessionId.trim();
    const existing = readExisting(this.configPath);
    readAutoCleanupPolicy(existing);
    const current = readArchivedSessionIds(existing);
    if (existing === undefined || target === '') return current;
    const next = current.filter((id) => id !== target);
    if (next.length === current.length) return current;
    const stored: Record<string, unknown> = { ...existing, archived_session_ids: next };
    writeConfigAtomically(this.configPath, `${JSON.stringify(stored, null, 2)}\n`);
    return next;
  }
}
