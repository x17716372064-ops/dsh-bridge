import test, { type TestContext } from 'node:test';
import assert from 'node:assert/strict';
import { mkdtempSync, readFileSync, rmSync, writeFileSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join, resolve } from 'node:path';
import { DEFAULT_PORT, defaultConfigPath, loadOrCreateConfig } from '../src/config.js';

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
