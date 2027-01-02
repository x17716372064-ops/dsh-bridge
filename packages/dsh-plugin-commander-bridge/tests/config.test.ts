import test, { type TestContext } from 'node:test';
import assert from 'node:assert/strict';
import { mkdtempSync, readdirSync, readFileSync, rmSync, writeFileSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join, resolve } from 'node:path';
import {
  Config,
  DEFAULT_AUTO_CLEANUP_POLICY,
  DEFAULT_PORT,
  FileAutoCleanupStore,
  FileBindingStore,
  FileDefaultModelStore,
  defaultConfigPath,
  loadOrCreateConfig,
} from '../src/config.js';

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

test('config: legacy stored max_age_days=7 is honored while missing fields use the new defaults', (t) => {
  const configPath = tempConfigPath(t);
  writeFileSync(
    configPath,
    JSON.stringify({
      host: '127.0.0.1',
      port: DEFAULT_PORT,
      token: '9'.repeat(64),
      auto_cleanup: { enabled: true, keep_per_workspace: 2, max_age_days: 7, interval_minutes: 30 },
      user_note: 'keep me',
    }),
    'utf8',
  );
  const store = new FileAutoCleanupStore({ configPath });
  assert.deepEqual(store.getPolicy(), {
    enabled: true,
    keep_per_workspace: 2,
    max_age_days: 7,
    interval_minutes: 30,
    allow_unverified_cascade: false,
  });
  assert.deepEqual(store.getArchivedSessionIds(), []);
});

test('config: malformed archived_session_ids or allow_unverified_cascade is rejected without rewriting the file', (t) => {
  const configPath = tempConfigPath(t);
  loadOrCreateConfig({ config: { configPath }, env: {} });
  const store = new FileAutoCleanupStore({ configPath });
  const bindingStore = new FileBindingStore({ configPath });
  const modelStore = new FileDefaultModelStore({ configPath });

  for (const [field, value, pattern] of [
    ['archived_session_ids', 'session-one', /archived_session_ids/],
    ['archived_session_ids', [42], /archived_session_ids/],
    ['archived_session_ids', { id: 'x' }, /archived_session_ids/],
    ['archived_session_ids', [null], /archived_session_ids/],
  ] as const) {
    const stored = JSON.parse(readFileSync(configPath, 'utf8')) as Record<string, unknown>;
    stored[field] = value;
    const original = JSON.stringify(stored);
    writeFileSync(configPath, original, 'utf8');
    assert.throws(() => store.getArchivedSessionIds(), pattern);
    assert.throws(() => store.archiveSessions(['new-session']), pattern);
    assert.throws(() => store.unarchiveSession('session-one'), pattern);
    assert.throws(() => store.getPolicy(), pattern);
    assert.throws(() => store.updatePolicy({ enabled: false }), pattern);
    assert.throws(() => bindingStore.update({ default_session_id: null }), pattern);
    assert.throws(() => modelStore.update(null), pattern);
    assert.throws(() => loadOrCreateConfig({ config: { configPath }, env: {} }), pattern);
    assert.equal(readFileSync(configPath, 'utf8'), original);
  }

  for (const value of ['yes', 1, null]) {
    const stored: Record<string, unknown> = {
      host: '127.0.0.1',
      port: DEFAULT_PORT,
      token: '8'.repeat(64),
      auto_cleanup: { ...DEFAULT_AUTO_CLEANUP_POLICY, allow_unverified_cascade: value },
    };
    const original = JSON.stringify(stored);
    writeFileSync(configPath, original, 'utf8');
    assert.throws(() => store.getPolicy(), /allow_unverified_cascade/);
    assert.throws(() => store.updatePolicy({ enabled: false }), /allow_unverified_cascade/);
    assert.throws(() => bindingStore.update({ default_session_id: null }), /allow_unverified_cascade/);
    assert.throws(() => modelStore.update(null), /allow_unverified_cascade/);
    assert.throws(() => store.archiveSessions(['new-session']), /allow_unverified_cascade/);
    assert.equal(readFileSync(configPath, 'utf8'), original);
  }

  // Invalid policy patches are rejected before touching the file.
  const valid = readFileSync(configPath, 'utf8');
  assert.throws(() => store.updatePolicy({ allow_unverified_cascade: 'true' as never }), /boolean/);
  assert.equal(readFileSync(configPath, 'utf8'), valid);
});

test('config: archived_session_ids is trimmed, deduplicated, idempotent, and writes preserve every field', (t) => {
  const configPath = tempConfigPath(t);
  const original = {
    host: '127.0.0.1',
    port: DEFAULT_PORT,
    token: '7'.repeat(64),
    default_workspace: 'C:\\work\\one',
    default_session_id: 'bound',
    default_model: { model: 'model-a', provider: 'main', reasoning_mode: 'adaptive', reasoning_effort: null },
    auto_cleanup: { enabled: false, keep_per_workspace: 4, max_age_days: 7, interval_minutes: 20, future_field: 'keep' },
    managed_session_ids: ['bound', 'stale'],
    archived_session_ids: [' existing ', 'existing', '   '],
    user_note: 'keep me',
    nested: { untouched: true },
  };
  writeFileSync(configPath, JSON.stringify(original), 'utf8');
  const store = new FileAutoCleanupStore({ configPath });
  assert.deepEqual(store.getArchivedSessionIds(), ['existing']);

  assert.deepEqual(store.archiveSessions([' stale ', 'stale', 'second']), ['existing', 'stale', 'second']);
  const afterArchive = readFileSync(configPath, 'utf8');
  const storedAfterArchive = JSON.parse(afterArchive) as Record<string, unknown>;
  assert.deepEqual(storedAfterArchive.archived_session_ids, ['existing', 'stale', 'second']);
  for (const key of ['token', 'host', 'port', 'default_workspace', 'default_session_id', 'default_model', 'auto_cleanup', 'managed_session_ids', 'user_note', 'nested']) {
    assert.deepEqual(storedAfterArchive[key], original[key as keyof typeof original], key);
  }
  assert.equal((storedAfterArchive.auto_cleanup as Record<string, unknown>).future_field, 'keep');

  // Idempotent add/remove never rewrites the file.
  store.archiveSessions(['stale', 'existing']);
  assert.equal(readFileSync(configPath, 'utf8'), afterArchive);
  assert.deepEqual(store.unarchiveSession(' not-archived '), ['existing', 'stale', 'second']);
  assert.equal(readFileSync(configPath, 'utf8'), afterArchive);
  assert.deepEqual(store.unarchiveSession('stale'), ['existing', 'second']);
  const afterRemove = readFileSync(configPath, 'utf8');
  store.unarchiveSession('stale');
  assert.equal(readFileSync(configPath, 'utf8'), afterRemove);

  // Policy updates and managed-id writes preserve the archive and token.
  store.updatePolicy({ keep_per_workspace: 1, allow_unverified_cascade: true });
  store.trackManagedSession('new-managed');
  const final = JSON.parse(readFileSync(configPath, 'utf8')) as Record<string, unknown>;
  assert.equal(final.token, original.token);
  assert.deepEqual(final.archived_session_ids, ['existing', 'second']);
  assert.equal((final.auto_cleanup as Record<string, unknown>).allow_unverified_cascade, true);
  assert.deepEqual(final.managed_session_ids, ['bound', 'stale', 'new-managed']);
  assert.deepEqual(final.nested, { untouched: true });
  assert.deepEqual(readdirSync(resolve(configPath, '..')), ['commander-bridge.json']);
});

test('config: exports a native Schemastery schema including optional defaultSessionId', () => {
  assert.equal(Reflect.get(Config, Symbol.for('schemastery')), true);
  const valid = Config['~standard'].validate({ defaultSessionId: 'session-one', port: 17890 });
  assert.equal('issues' in valid ? valid.issues : undefined, undefined);
  const invalid = Config['~standard'].validate({ defaultSessionId: 123 });
  assert.ok('issues' in invalid && Array.isArray(invalid.issues) && invalid.issues.length > 0);
});

test('config: auto cleanup policy defaults are enabled with keep=3, age=0 days, interval=60 minutes, verified cascade only', (t) => {
  const configPath = tempConfigPath(t);
  loadOrCreateConfig({ config: { configPath }, env: {} });
  const store = new FileAutoCleanupStore({ configPath });
  assert.deepEqual(DEFAULT_AUTO_CLEANUP_POLICY, {
    enabled: true,
    keep_per_workspace: 3,
    max_age_days: 0,
    interval_minutes: 60,
    allow_unverified_cascade: false,
  });
  assert.deepEqual(store.getPolicy(), DEFAULT_AUTO_CLEANUP_POLICY);
  assert.deepEqual(store.getManagedSessionIds(), []);

  // Missing policy file (before the first load) also reads defaults.
  const missing = new FileAutoCleanupStore({
    configPath: join(resolve(configPath, '..'), 'missing.json'),
  });
  assert.deepEqual(missing.getPolicy(), DEFAULT_AUTO_CLEANUP_POLICY);
  assert.throws(() => missing.updatePolicy({ enabled: true }), /refusing to update/);
});

test('config: auto cleanup reads partial stored policies and rejects every invalid field', (t) => {
  const configPath = tempConfigPath(t);
  loadOrCreateConfig({ config: { configPath }, env: {} });
  const store = new FileAutoCleanupStore({ configPath });

  store.updatePolicy({ keep_per_workspace: 5 });
  assert.deepEqual(store.getPolicy(), { ...DEFAULT_AUTO_CLEANUP_POLICY, keep_per_workspace: 5 });
  store.updatePolicy({ enabled: false, max_age_days: 0, interval_minutes: 5 });
  assert.deepEqual(store.getPolicy(), {
    enabled: false,
    keep_per_workspace: 5,
    max_age_days: 0,
    interval_minutes: 5,
    allow_unverified_cascade: false,
  });

  const before = readFileSync(configPath, 'utf8');
  for (const patch of [
    { enabled: 'yes' },
    { keep_per_workspace: -1 },
    { keep_per_workspace: 1001 },
    { keep_per_workspace: 1.5 },
    { max_age_days: 3651 },
    { interval_minutes: 4 },
    { interval_minutes: 10081 },
  ]) {
    assert.throws(() => store.updatePolicy(patch as never), /must be|integer/i);
  }
  assert.equal(readFileSync(configPath, 'utf8'), before);

  for (const [field, value, pattern] of [
    ['enabled', 'yes', /enabled/],
    ['keep_per_workspace', 1001, /keep_per_workspace/],
    ['max_age_days', -1, /max_age_days/],
    ['interval_minutes', 1, /interval_minutes/],
    ['keep_per_workspace', '3', /keep_per_workspace/],
  ] as const) {
    const stored = JSON.parse(before) as Record<string, unknown>;
    stored.auto_cleanup = { ...DEFAULT_AUTO_CLEANUP_POLICY, [field]: value };
    writeFileSync(configPath, JSON.stringify(stored), 'utf8');
    assert.throws(() => store.getPolicy(), pattern);
    assert.throws(() => store.updatePolicy({ enabled: true }), pattern);
  }

  const badShape = JSON.parse(before) as Record<string, unknown>;
  badShape.auto_cleanup = [];
  writeFileSync(configPath, JSON.stringify(badShape), 'utf8');
  assert.throws(() => store.getPolicy(), /must be a JSON object/);
});

test('config: managed session ids are trimmed, deduplicated, idempotently tracked/untracked, and persisted', (t) => {
  const configPath = tempConfigPath(t);
  loadOrCreateConfig({ config: { configPath }, env: {} });
  const store = new FileAutoCleanupStore({ configPath });

  store.trackManagedSession(' session-one ');
  store.trackManagedSession('session-one');
  store.trackManagedSession('session-two');
  store.trackManagedSession('   ');
  assert.deepEqual(store.getManagedSessionIds(), ['session-one', 'session-two']);
  const afterTrack = readFileSync(configPath, 'utf8');

  store.trackManagedSession('session-one');
  assert.equal(readFileSync(configPath, 'utf8'), afterTrack);

  store.untrackManagedSessions(['session-one', 'session-one', 'not-managed']);
  assert.deepEqual(store.getManagedSessionIds(), ['session-two']);
  const afterUntrack = readFileSync(configPath, 'utf8');
  store.untrackManagedSessions(['not-managed', ' ']);
  assert.equal(readFileSync(configPath, 'utf8'), afterUntrack);

  const restarted = new FileAutoCleanupStore({ configPath });
  assert.deepEqual(restarted.getManagedSessionIds(), ['session-two']);
  assert.deepEqual(store.getPolicy(), DEFAULT_AUTO_CLEANUP_POLICY);
  const stored = JSON.parse(readFileSync(configPath, 'utf8')) as Record<string, unknown>;
  assert.match(String(stored.token), /^[0-9a-f]{64}$/);
  assert.equal(stored.host, '127.0.0.1');
  assert.equal(stored.port, DEFAULT_PORT);
});

test('config: malformed managed_session_ids are rejected without rewriting the file', (t) => {
  const configPath = tempConfigPath(t);
  loadOrCreateConfig({ config: { configPath }, env: {} });
  const store = new FileAutoCleanupStore({ configPath });
  for (const value of ['session-one', 5, { id: 'session-one' }]) {
    const stored = JSON.parse(readFileSync(configPath, 'utf8')) as Record<string, unknown>;
    stored.managed_session_ids = value;
    const original = JSON.stringify(stored);
    writeFileSync(configPath, original, 'utf8');
    assert.throws(() => store.getManagedSessionIds(), /managed_session_ids/);
    assert.throws(() => store.trackManagedSession('new-session'), /managed_session_ids/);
    assert.equal(readFileSync(configPath, 'utf8'), original);
  }

  // Individual non-string or blank entries in an array are ignored (safe:
  // skipping an allowlist entry can never cause a deletion).
  const stored = JSON.parse(readFileSync(configPath, 'utf8')) as Record<string, unknown>;
  stored.managed_session_ids = [' one ', 'one', 5, null, '   ', 'two'];
  writeFileSync(configPath, JSON.stringify(stored), 'utf8');
  assert.deepEqual(store.getManagedSessionIds(), ['one', 'two']);
});

test('config: cleanup storage preserves unknown fields across policy and managed-id writes', (t) => {
  const configPath = tempConfigPath(t);
  const original = {
    host: '127.0.0.1',
    port: DEFAULT_PORT,
    token: 'e'.repeat(64),
    user_note: 'keep me',
    nested: { untouched: true },
    auto_cleanup: { enabled: false, keep_per_workspace: 2, future_field: 'keep too' },
    managed_session_ids: [' existing '],
  };
  writeFileSync(configPath, JSON.stringify(original), 'utf8');
  const store = new FileAutoCleanupStore({ configPath });
  assert.deepEqual(store.getPolicy(), {
    enabled: false,
    keep_per_workspace: 2,
    max_age_days: 0,
    interval_minutes: 60,
    allow_unverified_cascade: false,
  });
  assert.deepEqual(store.getManagedSessionIds(), ['existing']);

  store.updatePolicy({ max_age_days: 14 });
  store.trackManagedSession('added');
  const after = JSON.parse(readFileSync(configPath, 'utf8')) as Record<string, unknown>;
  assert.equal(after.user_note, 'keep me');
  assert.deepEqual(after.nested, { untouched: true });
  assert.equal((after.auto_cleanup as Record<string, unknown>).future_field, 'keep too');
  assert.equal((after.auto_cleanup as Record<string, unknown>).enabled, false);
  assert.equal((after.auto_cleanup as Record<string, unknown>).max_age_days, 14);
  assert.deepEqual(after.managed_session_ids, ['existing', 'added']);
  assert.equal(after.token, original.token);
  assert.equal(after.port, DEFAULT_PORT);

  // Every persisted state is valid JSON and no atomic-write temporary remains.
  const files = readdirSync(resolve(configPath, '..'));
  assert.deepEqual(files, ['commander-bridge.json']);
});

test('config: legacy file without default_model reads null and writes preserve every other field', (t) => {
  const configPath = tempConfigPath(t);
  const legacy = {
    host: '127.0.0.1',
    port: DEFAULT_PORT,
    token: 'f'.repeat(64),
    default_workspace: 'C:\\work\\legacy',
    default_session_id: 'legacy-session',
    auto_cleanup: { enabled: false, keep_per_workspace: 5, max_age_days: 3, interval_minutes: 15 },
    managed_session_ids: ['legacy-session', 'other'],
    user_note: 'keep me',
  };
  writeFileSync(configPath, JSON.stringify(legacy), 'utf8');
  const store = new FileDefaultModelStore({ configPath });
  assert.equal(store.get(), null);

  // Loading a legacy config must not inject default_model or rewrite unrelated fields.
  loadOrCreateConfig({ config: { configPath }, env: {} });
  assert.deepEqual(JSON.parse(readFileSync(configPath, 'utf8')), legacy);

  const saved = store.update({
    model: 'model-a',
    provider: 'main',
    reasoning_mode: 'fixed',
    reasoning_effort: 'high',
  });
  assert.deepEqual(saved, {
    model: 'model-a',
    provider: 'main',
    reasoning_mode: 'fixed',
    reasoning_effort: 'high',
  });
  assert.deepEqual(store.get(), saved);
  const after = JSON.parse(readFileSync(configPath, 'utf8')) as Record<string, unknown>;
  assert.deepEqual({ ...after, default_model: undefined }, { ...legacy, default_model: undefined });
  assert.deepEqual(after.default_model, saved);
  assert.equal(after.token, legacy.token);
  assert.deepEqual(new FileBindingStore({ configPath }).get(), {
    default_workspace: 'C:\\work\\legacy',
    default_session_id: 'legacy-session',
  });
  assert.deepEqual(new FileAutoCleanupStore({ configPath }).getPolicy(), {
    ...legacy.auto_cleanup,
    allow_unverified_cascade: false,
  });
  assert.deepEqual(new FileAutoCleanupStore({ configPath }).getManagedSessionIds(), legacy.managed_session_ids);

  assert.equal(store.update(null), null);
  assert.equal(store.get(), null);
  const cleared = JSON.parse(readFileSync(configPath, 'utf8')) as Record<string, unknown>;
  assert.equal(cleared.default_model, null);
  assert.equal(cleared.default_workspace, legacy.default_workspace);
  assert.equal(cleared.token, legacy.token);
  assert.deepEqual(readdirSync(resolve(configPath, '..')), ['commander-bridge.json']);
});

test('config: FileDefaultModelStore rejects malformed stored default_model without rewriting the file', (t) => {
  const configPath = tempConfigPath(t);
  loadOrCreateConfig({ config: { configPath }, env: {} });
  const store = new FileDefaultModelStore({ configPath });
  for (const [value, pattern] of [
    ['model-a', /default_model/],
    [{}, /default_model\.model/],
    [{ model: '   ' }, /default_model\.model/],
    [{ model: 'model-a', reasoning_mode: 'turbo' }, /reasoning_mode/],
    [{ model: 'model-a', provider: 7 }, /default_model\.provider/],
    [{ model: 'model-a', reasoning_mode: 'fixed', reasoning_effort: 3 }, /reasoning_effort/],
    // Adaptive mode leaves the effort to callers, so a stored non-empty effort is corrupt, not normalized.
    [{ model: 'model-a', reasoning_mode: 'adaptive', reasoning_effort: 'high' }, /reasoning_effort.*adaptive/],
    [{ model: 'model-a', reasoning_effort: 'high' }, /reasoning_effort.*adaptive/],
  ] as const) {
    const stored = JSON.parse(readFileSync(configPath, 'utf8')) as Record<string, unknown>;
    stored.default_model = value;
    const original = JSON.stringify(stored);
    writeFileSync(configPath, original, 'utf8');
    assert.throws(() => store.get(), pattern);
    assert.throws(
      () => store.update({ model: 'model-a', provider: null, reasoning_mode: 'adaptive', reasoning_effort: null }),
      pattern,
    );
    assert.equal(readFileSync(configPath, 'utf8'), original);
  }
  const missing = new FileDefaultModelStore({ configPath: join(resolve(configPath, '..'), 'missing.json') });
  assert.equal(missing.get(), null);
  assert.throws(() => missing.update(null), /refusing to update/);
});
