import test, { type TestContext } from 'node:test';
import assert from 'node:assert/strict';
import { mkdtempSync, readFileSync, rmSync, writeFileSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join, resolve } from 'node:path';
import { Config, DEFAULT_PORT, FileBindingStore, defaultConfigPath, loadOrCreateConfig } from '../src/config.js';

function tempConfigPath(t: TestContext): string {
  const directory = mkdtempSync(join(tmpdir(), 'dsh-bridge-config-'));
  t.after(() => rmSync(directory, { recursive: true, force: true }));
  return join(directory, 'commander-bridge.json');
}

test('config: creates a strong random token and reuses it idempotently', (t) => {
  const configPath = tempConfigPath(t);
  const env: NodeJS.ProcessEnv = {};
  const first = loadOrCreateConfig({ config: { configPath }, env });
  assert.equal(first.host, '127.0.0.1');
  assert.equal(first.port, DEFAULT_PORT);
  assert.equal(first.configPath, configPath);
  assert.match(first.token, /^[0-9a-f]{64}$/);

  const stored = JSON.parse(readFileSync(configPath, 'utf8')) as Record<string, unknown>;
  assert.deepEqual(stored, { host: '127.0.0.1', port: DEFAULT_PORT, token: first.token });

  const second = loadOrCreateConfig({ config: { configPath }, env });
  assert.equal(second.token, first.token);
  assert.equal(second.port, DEFAULT_PORT);
});

test('config: port precedence is Cordis config > DSH_BRIDGE_PORT > file > 17890', (t) => {
  const configPath = tempConfigPath(t);

  const fromEnv = loadOrCreateConfig({ config: { configPath }, env: { DSH_BRIDGE_PORT: '18001' } });
  assert.equal(fromEnv.port, 18001);
  assert.equal((JSON.parse(readFileSync(configPath, 'utf8')) as { port: number }).port, 18001);

  writeFileSync(
    configPath,
    JSON.stringify({ host: '0.0.0.0', port: 18003, token: 'a'.repeat(64) }),
    'utf8',
  );
  const fromFile = loadOrCreateConfig({ config: { configPath }, env: {} });
  assert.equal(fromFile.port, 18003);
  assert.equal(fromFile.host, '127.0.0.1');
  const rewritten = JSON.parse(readFileSync(configPath, 'utf8')) as { host: string; port: number; token: string };
  assert.deepEqual(rewritten, { host: '127.0.0.1', port: 18003, token: 'a'.repeat(64) });

  const fromPlugin = loadOrCreateConfig({
    config: { configPath, port: 18002 },
    env: { DSH_BRIDGE_PORT: '18001' },
  });
  assert.equal(fromPlugin.port, 18002);
});

test('config: DSH_BRIDGE_CONFIG overrides the default location', (t) => {
  const configPath = tempConfigPath(t);
  const env: NodeJS.ProcessEnv = { DSH_BRIDGE_CONFIG: configPath };
  assert.equal(defaultConfigPath(env), resolve(configPath));
  const loaded = loadOrCreateConfig({ env });
  assert.equal(loaded.configPath, configPath);
  assert.equal(loaded.host, '127.0.0.1');
});

test('config: invalid ports are rejected without rewriting the file', (t) => {
  const configPath = tempConfigPath(t);
  const original = JSON.stringify({ host: '127.0.0.1', port: 17890, token: 'b'.repeat(64) });
  writeFileSync(configPath, original, 'utf8');

  assert.throws(() => loadOrCreateConfig({ config: { configPath }, env: { DSH_BRIDGE_PORT: '70000' } }), /DSH_BRIDGE_PORT/);
  assert.throws(() => loadOrCreateConfig({ config: { configPath, port: 0 }, env: {} }), /Cordis config "port"/);
  assert.throws(() => loadOrCreateConfig({ config: { configPath }, env: { DSH_BRIDGE_PORT: 'not-a-port' } }), /DSH_BRIDGE_PORT/);
  assert.equal(readFileSync(configPath, 'utf8'), original);
});

test('config: a malformed file is never silently overwritten', (t) => {
  const configPath = tempConfigPath(t);
  writeFileSync(configPath, '{ this is not json', 'utf8');
  assert.throws(() => loadOrCreateConfig({ config: { configPath }, env: {} }), /refusing to overwrite/);
  assert.equal(readFileSync(configPath, 'utf8'), '{ this is not json');
});

test('config: a short or missing token is regenerated', (t) => {
  const configPath = tempConfigPath(t);
  writeFileSync(configPath, JSON.stringify({ host: '127.0.0.1', port: 17890, token: 'too-short' }), 'utf8');
  const loaded = loadOrCreateConfig({ config: { configPath }, env: {} });
  assert.equal(loaded.port, 17890);
  assert.notEqual(loaded.token, 'too-short');
  assert.match(loaded.token, /^[0-9a-f]{64}$/);
  const stored = JSON.parse(readFileSync(configPath, 'utf8')) as { token: string };
  assert.equal(stored.token, loaded.token);
});

test('config: preserves persistent bindings and unknown fields when canonicalizing host/port/token', (t) => {
  const configPath = tempConfigPath(t);
  const original = {
    host: '0.0.0.0',
    port: 18003,
    token: 'a'.repeat(64),
    default_workspace: 'C:\\work\\one',
    default_session_id: 'session-one',
    user_note: 'keep me',
  };
  writeFileSync(configPath, JSON.stringify(original), 'utf8');

  const loaded = loadOrCreateConfig({ config: { configPath }, env: {} });
  assert.equal(loaded.host, '127.0.0.1');
  assert.equal(loaded.port, 18003);
  assert.equal(loaded.token, original.token);
  assert.deepEqual(JSON.parse(readFileSync(configPath, 'utf8')), {
    ...original,
    host: '127.0.0.1',
  });
});

test('config: defaultSessionId from Cordis config is a fallback and is not copied into the file', (t) => {
  const configPath = tempConfigPath(t);
  const loaded = loadOrCreateConfig({
    config: { configPath, defaultSessionId: '  configured-session  ' },
    env: {},
  });
  assert.equal(loaded.defaultSessionId, 'configured-session');
  assert.deepEqual(JSON.parse(readFileSync(configPath, 'utf8')), {
    host: '127.0.0.1',
    port: DEFAULT_PORT,
    token: loaded.token,
  });
  assert.throws(
    () => loadOrCreateConfig({ config: { configPath, defaultSessionId: 42 as unknown as string }, env: {} }),
    /defaultSessionId/,
  );
});

test('config: FileBindingStore reads fallback values, persists manual binding, and honors an explicit clear', (t) => {
  const configPath = tempConfigPath(t);
  loadOrCreateConfig({ config: { configPath }, env: {} });

  const fallback = new FileBindingStore({ configPath, fallbackSessionId: 'configured-session' });
  assert.deepEqual(fallback.get(), {
    default_workspace: null,
    default_session_id: 'configured-session',
  });

  const manual = fallback.update({
    default_workspace: 'C:\\work\\one',
    default_session_id: 'manual-session',
  });
  assert.deepEqual(manual, {
    default_workspace: 'C:\\work\\one',
    default_session_id: 'manual-session',
  });
  const restarted = new FileBindingStore({ configPath, fallbackSessionId: 'configured-session' });
  assert.deepEqual(restarted.get(), manual);

  const cleared = restarted.update({ default_workspace: null, default_session_id: null });
  assert.deepEqual(cleared, { default_workspace: null, default_session_id: null });
  assert.deepEqual(restarted.get(), cleared);
  const storedAfterClear = JSON.parse(readFileSync(configPath, 'utf8')) as Record<string, unknown>;
  assert.deepEqual(storedAfterClear, {
    host: '127.0.0.1',
    port: DEFAULT_PORT,
    token: storedAfterClear.token,
    default_workspace: null,
    default_session_id: null,
  });
  assert.match(String(storedAfterClear.token), /^[0-9a-f]{64}$/);
});

test('config: malformed stored binding values are rejected without overwriting the file', (t) => {
  const configPath = tempConfigPath(t);
  const original = JSON.stringify({
    host: '127.0.0.1',
    port: DEFAULT_PORT,
    token: 'c'.repeat(64),
    default_session_id: 7,
  });
  writeFileSync(configPath, original, 'utf8');
  assert.throws(() => loadOrCreateConfig({ config: { configPath }, env: {} }), /default_session_id/);
  assert.throws(() => new FileBindingStore({ configPath }).get(), /default_session_id/);
  assert.equal(readFileSync(configPath, 'utf8'), original);
});

test('config: exports a native Schemastery schema including optional defaultSessionId', () => {
  assert.equal(Reflect.get(Config, Symbol.for('schemastery')), true);
  const valid = Config['~standard'].validate({ defaultSessionId: 'session-one', port: 17890 });
  assert.equal('issues' in valid ? valid.issues : undefined, undefined);
  const invalid = Config['~standard'].validate({ defaultSessionId: 123 });
  assert.ok('issues' in invalid && Array.isArray(invalid.issues) && invalid.issues.length > 0);
});
