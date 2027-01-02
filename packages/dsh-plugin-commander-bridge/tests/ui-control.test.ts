import test, { type TestContext } from 'node:test';
import assert from 'node:assert/strict';
import { mkdtempSync, rmSync, writeFileSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import {
  FileAutoCleanupStore,
  FileDefaultModelStore,
  type BindingStore,
  type BridgeBinding,
} from '../src/config.js';
import { InvalidRequestError } from '../src/errors.js';
import { BridgeModelAdapter } from '../src/model-adapter.js';
import { BridgeSessionAdapter, SessionBoundError, SessionBusyError } from '../src/session-adapter.js';
import { BridgeSessionCleanupService } from '../src/session-cleanup.js';
import { BridgeControl } from '../src/ui-control.js';
import { FakeDshController } from './fake-controller.js';
import { FakeWorkspaceRegistry } from './fake-workspace-registry.js';

function setup(
  t: TestContext,
  boundSessionId: string | null,
): { fake: FakeDshController; control: BridgeControl; binding: BindingStore } {
  const fake = new FakeDshController();
  fake.addSession('idle', { title: 'Idle', cwd: 'C:/work/sample' });
  fake.addSession('busy', { title: 'Busy', cwd: 'C:/work/sample', running: true });
  fake.addSession('bound', { title: 'Bound', cwd: 'C:/work/sample' });
  const workspaces = new FakeWorkspaceRegistry(fake);
  const adapter = new BridgeSessionAdapter(fake, workspaces, new BridgeModelAdapter(fake));
  let current: BridgeBinding = {
    default_workspace: boundSessionId === null ? null : 'C:/work/sample',
    default_session_id: boundSessionId,
  };
  const binding: BindingStore = {
    get: () => ({ ...current }),
    update: (patch) => {
      current = { ...current, ...patch };
      return { ...current };
    },
  };
  const control = new BridgeControl({
    adapter,
    bindingStore: binding,
    port: 17890,
    version: '0.4.1',
    status: { listening: true, error: null },
  });
  t.after(() => {
    adapter.dispose();
    fake.dispose();
  });
  return { fake, control, binding };
}

test('ui control: deleteSession removes an idle, unbound session and keeps the binding', async (t) => {
  const { fake, control, binding } = setup(t, 'bound');
  const before = binding.get();
  const result = await control.deleteSession({ session_id: 'idle' });
  assert.deepEqual(result, {
    ok: true,
    session_id: 'idle',
    deleted_session_ids: ['idle'],
    cascade_scope_verified: true,
  });
  assert.equal(fake.sessions.has('idle'), false);
  assert.equal(fake.sessions.has('bound'), true);
  assert.deepEqual(binding.get(), before);
});

test('ui control: deleteSession rejects running and bound sessions without deleting them', async (t) => {
  const { fake, control } = setup(t, 'bound');

  await assert.rejects(
    () => control.deleteSession({ session_id: 'busy' }),
    (error: unknown) => error instanceof SessionBusyError && error.code === 'SESSION_BUSY',
  );
  assert.equal(fake.sessions.has('busy'), true);

  await assert.rejects(
    () => control.deleteSession({ session_id: 'bound' }),
    (error: unknown) => error instanceof SessionBoundError && error.code === 'SESSION_BOUND',
  );
  assert.equal(fake.sessions.has('bound'), true);

  await assert.rejects(
    () => control.deleteSession({ session_id: '  ' }),
    (error: unknown) => error instanceof InvalidRequestError && error.code === 'INVALID_REQUEST',
  );
  assert.equal(fake.sessions.size, 3);
});

function setupCleanup(t: TestContext): {
  fake: FakeDshController;
  control: BridgeControl;
  cleanupService: BridgeSessionCleanupService;
  cleanupStore: FileAutoCleanupStore;
  configPath: string;
  adapter: BridgeSessionAdapter;
} {
  const fake = new FakeDshController();
  fake.addSession('idle', { title: 'Idle', cwd: 'C:/work/sample', updatedAt: 1_700_000_000_000 });
  fake.addSession('bound', { title: 'Bound', cwd: 'C:/work/sample', updatedAt: 1_700_000_000_000 });
  const workspaces = new FakeWorkspaceRegistry(fake);
  const adapter = new BridgeSessionAdapter(fake, workspaces, new BridgeModelAdapter(fake));
  const directory = mkdtempSync(join(tmpdir(), 'dsh-bridge-ui-cleanup-'));
  const configPath = join(directory, 'commander-bridge.json');
  writeFileSync(
    configPath,
    JSON.stringify({ host: '127.0.0.1', port: 17890, token: 'c'.repeat(64) }),
    'utf8',
  );
  let current: BridgeBinding = { default_workspace: null, default_session_id: null };
  const bindingStore: BindingStore = {
    get: () => ({ ...current }),
    update: (patch) => {
      current = { ...current, ...patch };
      return { ...current };
    },
  };
  const cleanupStore = new FileAutoCleanupStore({ configPath });
  const cleanupService = new BridgeSessionCleanupService({ adapter, bindingStore, cleanupStore });
  const control = new BridgeControl({
    adapter,
    bindingStore,
    cleanupService,
    cleanupStore,
    port: 17890,
    version: '0.4.1',
    status: { listening: true, error: null },
  });
  t.after(() => {
    cleanupService.dispose();
    adapter.dispose();
    fake.dispose();
    rmSync(directory, { recursive: true, force: true });
  });
  return { fake, control, cleanupService, cleanupStore, configPath, adapter };
}

test('ui control: getState exposes cleanup status and updateCleanupPolicy validates and persists', async (t) => {
  const { control, cleanupStore } = setupCleanup(t);
  cleanupStore.updatePolicy({
    enabled: false,
    keep_per_workspace: 5,
    max_age_days: 3,
    interval_minutes: 15,
  });
  const initial = await control.getState();
  assert.deepEqual(initial.cleanup, {
    policy: { enabled: false, keep_per_workspace: 5, max_age_days: 3, interval_minutes: 15, allow_unverified_cascade: false },
    managed_count: 0,
    last_result: null,
  });

  const updated = await control.updateCleanupPolicy({
    enabled: true,
    keep_per_workspace: 2,
    max_age_days: 9,
    interval_minutes: 30,
    allow_unverified_cascade: false,
  });
  assert.deepEqual(updated, {
    enabled: true,
    keep_per_workspace: 2,
    max_age_days: 9,
    interval_minutes: 30,
    allow_unverified_cascade: false,
  });
  assert.deepEqual(cleanupStore.getPolicy(), updated);
  assert.deepEqual((await control.getState()).cleanup.policy, updated);

  const partial = await control.updateCleanupPolicy({ keep_per_workspace: 0 });
  assert.deepEqual(partial, {
    enabled: true,
    keep_per_workspace: 0,
    max_age_days: 9,
    interval_minutes: 30,
    allow_unverified_cascade: false,
  });
  for (const value of [
    null,
    [],
    { enabled: 'yes' },
    { keep_per_workspace: -1 },
    { keep_per_workspace: 1.5 },
    { max_age_days: 3651 },
    { interval_minutes: 4 },
  ]) {
    await assert.rejects(
      () => control.updateCleanupPolicy(value),
      (error: unknown) => error instanceof InvalidRequestError && error.code === 'INVALID_REQUEST',
    );
  }
  assert.deepEqual(cleanupStore.getPolicy(), partial);
});

test('ui control: createSession and updateBinding add managed ids and deleteSession removes them', async (t) => {
  const { control, cleanupStore } = setupCleanup(t);
  cleanupStore.updatePolicy({ enabled: false });

  const created = await control.createSession({ workspace: 'C:/work/sample', title: 'Managed UI' });
  assert.deepEqual(cleanupStore.getManagedSessionIds(), [created.session_id]);

  const binding = await control.updateBinding({ session_id: 'bound' });
  assert.equal(binding.default_session_id, 'bound');
  assert.deepEqual([...cleanupStore.getManagedSessionIds()].sort(), ['bound', created.session_id]);
  assert.equal((await control.getState()).cleanup.managed_count, 2);

  cleanupStore.trackManagedSession('idle');
  assert.equal((await control.getState()).cleanup.managed_count, 3);
  await control.deleteSession({ session_id: 'idle' });
  assert.deepEqual([...cleanupStore.getManagedSessionIds()].sort(), ['bound', created.session_id]);
  assert.equal((await control.getState()).cleanup.managed_count, 2);
});

test('ui control: runCleanup previews with dry_run and actual cleanup ignores a disabled policy', async (t) => {
  const { fake, control, cleanupStore } = setupCleanup(t);
  fake.addSession('stale', {
    title: 'Stale',
    cwd: 'C:/work/cleanup',
    updatedAt: 1_700_000_000_000,
  });
  cleanupStore.trackManagedSession('stale');
  cleanupStore.updatePolicy({ enabled: false, keep_per_workspace: 0, max_age_days: 7 });

  const preview = await control.runCleanup({ dry_run: true, workspace: 'C:/work/cleanup' });
  assert.equal(preview.dry_run, true);
  assert.equal(preview.skipped_disabled, false);
  assert.deepEqual(preview.candidates.map((candidate) => candidate.session_id), ['stale']);
  assert.deepEqual(preview.deleted_session_ids, []);
  assert.equal(fake.sessions.has('stale'), true);
  assert.deepEqual((await control.getState()).cleanup.last_result, preview);

  const run = await control.runCleanup({ dry_run: false, confirmed_session_ids: ['stale'] });
  assert.equal(run.dry_run, false);
  assert.equal(run.skipped_disabled, false);
  assert.deepEqual(run.deleted_session_ids, ['stale']);
  assert.equal(fake.sessions.has('stale'), false);
  assert.deepEqual(cleanupStore.getManagedSessionIds(), []);

  for (const value of [
    null,
    [],
    { dry_run: 'yes' },
    { workspace: '' },
    { workspace: 3 },
    { dryRun: true },
    { confirmed_session_ids: 'stale' },
    { dry_run: false },
    { dry_run: false, confirmed_session_ids: null },
  ]) {
    await assert.rejects(
      () => control.runCleanup(value),
      (error: unknown) => error instanceof InvalidRequestError && error.code === 'INVALID_REQUEST',
    );
  }
  // An omitted or empty manual request is always a preview, never a deletion.
  const defaulted = await control.runCleanup(undefined);
  assert.equal(defaulted.dry_run, true);
  const empty = await control.runCleanup({});
  assert.equal(empty.dry_run, true);
});

test('ui control: updating the interval via control reschedules the cleanup timer immediately', async (t: TestContext) => {
  t.mock.timers.enable({ apis: ['setTimeout', 'setInterval'] });
  const { control, cleanupService, cleanupStore, adapter } = setupCleanup(t);
  cleanupStore.trackManagedSession('idle');
  let listCalls = 0;
  const originalList = adapter.listCleanupMetadata.bind(adapter);
  adapter.listCleanupMetadata = async () => {
    listCalls += 1;
    return await originalList();
  };
  cleanupService.start();

  t.mock.timers.tick(15_000);
  await new Promise<void>((resolve) => setImmediate(resolve));
  assert.equal(listCalls, 1, 'startup sweep should run after the 15s initial delay');

  await control.updateCleanupPolicy({ interval_minutes: 90 });
  // The old 60-minute interval must have been cleared by reschedule().
  t.mock.timers.tick(60 * 60_000);
  await new Promise<void>((resolve) => setImmediate(resolve));
  assert.equal(listCalls, 1);

  t.mock.timers.tick(30 * 60_000 + 15_000);
  await new Promise<void>((resolve) => setImmediate(resolve));
  assert.equal(listCalls, 2, 'the new 90-minute cadence should take effect');
});

test('ui control: cleanup falls back to defaults and rejects mutations when no service is wired', async (t) => {
  const { control } = setup(t, null);
  const state = await control.getState();
  assert.deepEqual(state.cleanup, {
    policy: { enabled: true, keep_per_workspace: 3, max_age_days: 0, interval_minutes: 60, allow_unverified_cascade: false },
    managed_count: 0,
    last_result: null,
  });
  await assert.rejects(
    () => control.updateCleanupPolicy({ enabled: false }),
    (error: unknown) => error instanceof InvalidRequestError && error.code === 'INVALID_REQUEST',
  );
  await assert.rejects(
    () => control.runCleanup({ dry_run: true }),
    (error: unknown) => error instanceof InvalidRequestError && error.code === 'INVALID_REQUEST',
  );
});

test('ui control: getState exposes default_model and setDefaultModel shares catalog validation', async (t) => {
  const { fake, control, configPath } = setupCleanup(t);
  const store = new FileDefaultModelStore({ configPath });
  assert.equal(store.get(), null);
  assert.equal((await control.getState()).default_model, null);

  // The setup control has no store wired: setDefaultModel fails explicitly instead of silently ignoring.
  await assert.rejects(
    () => control.setDefaultModel({ default_model: { model: 'model-a' } }),
    (error: unknown) => error instanceof InvalidRequestError && error.code === 'INVALID_REQUEST',
  );

  // Wire a real file-backed store and use the same fake catalog.
  const wiredAdapter = new BridgeSessionAdapter(fake, new FakeWorkspaceRegistry(fake), new BridgeModelAdapter(fake));
  const wired = new BridgeControl({
    adapter: wiredAdapter,
    bindingStore: { get: () => ({ default_workspace: null, default_session_id: null }), update: (patch) => patch as BridgeBinding },
    defaultModelStore: store,
    port: 17890,
    version: '0.4.1',
    status: { listening: true, error: null },
  });
  t.after(() => wiredAdapter.dispose());

  // Invalid inputs never change the persisted value.
  for (const [value, code] of [
    [null, 'INVALID_REQUEST'],
    [[], 'INVALID_REQUEST'],
    [{}, 'INVALID_REQUEST'],
    [{ default_model: { model: '' } }, 'INVALID_REQUEST'],
    [{ default_model: { model: 'model-a', reasoning_mode: 'turbo' } }, 'INVALID_REQUEST'],
    [{ default_model: { model: 'model-a', reasoning_mode: 'adaptive', reasoning_effort: 'low' } }, 'INVALID_REQUEST'],
    [{ default_model: { model: 'invented' } }, 'MODEL_NOT_FOUND'],
    [{ default_model: { model: 'model-a', reasoning_mode: 'fixed', reasoning_effort: 'max' } }, 'REASONING_EFFORT_NOT_SUPPORTED'],
  ] as const) {
    await assert.rejects(
      () => wired.setDefaultModel(value),
      (error: unknown) => error instanceof Error && (error as { code?: string }).code === code,
      JSON.stringify(value),
    );
    assert.equal(store.get(), null, JSON.stringify(value));
  }

  const saved = await wired.setDefaultModel({
    default_model: { model: 'model-a', provider: 'main', reasoning_mode: 'adaptive' },
  });
  assert.deepEqual(saved, { model: 'model-a', provider: 'main', reasoning_mode: 'adaptive', reasoning_effort: null });
  assert.deepEqual((await wired.getState()).default_model, saved);
  assert.deepEqual(store.get(), saved);
  assert.equal((await wired.getState()).binding.default_session_id, null);

  // UI createSession without an explicit model also honors the default model.
  const created = await wired.createSession({ workspace: 'C:/work/sample', title: 'UI default', reasoning_effort: 'low' });
  assert.equal(created.model, 'model-a');
  assert.equal(created.model_provider, 'main');
  assert.equal(created.reasoning_effort, 'low');

  const cleared = await wired.setDefaultModel({ default_model: null });
  assert.equal(cleared, null);
  assert.equal((await wired.getState()).default_model, null);
  assert.equal(store.get(), null);
});

test('ui control: getState exposes archived_session_ids and unarchiveSession is idempotent', async (t) => {
  const { control, cleanupStore, fake } = setupCleanup(t);
  assert.deepEqual((await control.getState()).archived_session_ids, []);
  cleanupStore.archiveSessions(['idle', ' idle ', 'missing']);
  assert.deepEqual((await control.getState()).archived_session_ids, ['idle', 'missing']);
  assert.equal(fake.sessions.has('idle'), true);

  assert.deepEqual(await control.unarchiveSession(' idle '), ['missing']);
  assert.deepEqual((await control.getState()).archived_session_ids, ['missing']);
  // Repeating the restore is idempotent and preserves the file.
  const before = cleanupStore.getArchivedSessionIds();
  assert.deepEqual(await control.unarchiveSession('idle'), before);
  assert.deepEqual(await control.unarchiveSession('missing'), []);
  assert.deepEqual((await control.getState()).archived_session_ids, []);

  for (const value of [null, 42, '', '   ', {}]) {
    await assert.rejects(
      () => control.unarchiveSession(value),
      (error: unknown) => error instanceof InvalidRequestError && error.code === 'INVALID_REQUEST',
    );
  }
});

test('ui control: unarchiveSession rejects a missing cleanup store explicitly', async (t) => {
  const { control } = setup(t, null);
  await assert.rejects(
    () => control.unarchiveSession('idle'),
    (error: unknown) => error instanceof InvalidRequestError && error.code === 'INVALID_REQUEST',
  );
});
