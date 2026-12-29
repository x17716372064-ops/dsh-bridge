import { randomBytes } from 'node:crypto';
import { chmodSync, existsSync, mkdirSync, readFileSync, renameSync, unlinkSync, writeFileSync } from 'node:fs';
import { homedir } from 'node:os';
import { dirname, join, resolve } from 'node:path';

export const DEFAULT_PORT = 17890;
export const LOOPBACK_HOST = '127.0.0.1';
export const DEFAULT_CONFIG_FILENAME = 'commander-bridge.json';

/** User-editable portion of the Cordis plugin config. */
export interface BridgePluginConfig {
  /** Optional override for the loopback port (1-65535). Default 17890. */
  readonly port?: number;
  /** Optional override for the config file location. Default ~/.dsh/commander-bridge.json. */
  readonly configPath?: string;
}

/** Resolved bridge runtime configuration. The host is always loopback. */
export interface BridgeConfig {
  readonly host: typeof LOOPBACK_HOST;
  readonly port: number;
  readonly token: string;
  readonly configPath: string;
}

interface StoredConfig {
  readonly host?: unknown;
  readonly port?: unknown;
  readonly token?: unknown;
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

export function defaultConfigPath(env: NodeJS.ProcessEnv = process.env): string {
  const override = env.DSH_BRIDGE_CONFIG;
  if (override !== undefined && override.trim() !== '') return resolve(override.trim());
  return join(homedir(), '.dsh', DEFAULT_CONFIG_FILENAME);
}

function readExisting(configPath: string): StoredConfig | undefined {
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

/**
 * Load ~/.dsh/commander-bridge.json, creating it (and a 256-bit random token)
 * when absent. Precedence for the port: Cordis config, DSH_BRIDGE_PORT, the
 * existing file, then 17890. The listener host cannot be configured away from
 * loopback. The token is never logged or returned in HTTP responses.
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
  const configPath = rawConfigPath !== undefined ? resolve(rawConfigPath) : defaultConfigPath(env);
  const existing = readExisting(configPath);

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

  const canonical = { host: LOOPBACK_HOST, port, token } as const;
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

  return { host: LOOPBACK_HOST, port, token, configPath };
}
