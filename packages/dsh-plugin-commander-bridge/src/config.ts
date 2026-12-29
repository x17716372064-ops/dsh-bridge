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

/** Storage abstraction used by the HTTP binding endpoints. */
export interface BindingStore {
  get(): BridgeBinding;
  update(patch: Partial<BridgeBinding>): BridgeBinding;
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
    renameSync(temporary, configPath);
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
