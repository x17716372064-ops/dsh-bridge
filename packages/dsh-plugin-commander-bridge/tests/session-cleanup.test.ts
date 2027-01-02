import test, { type TestContext } from 'node:test';
import assert from 'node:assert/strict';
import {
  BridgeSessionCleanupService,
  INITIAL_CLEANUP_DELAY_MS,
  NEW_SESSION_PROTECTION_MS,
  type BridgeCleanupResult,
} from '../src/session-cleanup.js';
import {
  DEFAULT_AUTO_CLEANUP_POLICY,
  type AutoCleanupStore,
  type BindingStore,
  type BridgeAutoCleanupPolicy,
} from '../src/config.js';
import type {
  BridgeDeleteSessionResult,
  CleanupSessionMetadata,
  SessionListItem,
} from '../src/session-adapter.js';
import {
  BridgeSessionAdapter,
  SessionBoundError,
  SessionBusyError,
  SessionDeleteUnsupportedError,
  SessionNotFoundError,
} from '../src/session-adapter.js';
import { BridgeModelAdapter } from '../src/model-adapter.js';
import { FakeDshController, type FakeSession } from './fake-controller.js';
import { FakeWorkspaceRegistry } from './fake-workspace-registry.js';

const NOW = 1_800_000_000_000;
const DAY = 86_400_000;
const HOUR = 3_600_000;

function session(
  id: string,
  updated_at: number,
  options: { workspace?: string; status?: 'idle' | 'running'; title?: string } = {},
): SessionListItem {
  return {
    id,
    title: options.title ?? `title-${id}`,
    workspace: options.workspace ?? 'C:/work/one',
    status: options.status ?? 'idle',
    updated_at,
    model: null,
    model_provider: null,
    reasoning_effort: null,
    current_task_preview: '',
  };
}

class MemoryAutoCleanupStore implements AutoCleanupStore {
  policy: BridgeAutoCleanupPolicy;
  readonly managed = new Set<string>();
  readonly archived = new Set<string>();

  constructor(
    options: {
      policy?: Partial<BridgeAutoCleanupPolicy>;
      managed?: readonly string[];
      archived?: readonly string[];
    } = {},
  ) {
    this.policy = { ...DEFAULT_AUTO_CLEANUP_POLICY, ...options.policy };
    for (const id of options.managed ?? []) this.managed.add(id);
    for (const id of options.archived ?? []) this.archived.add(id.trim());
  }

  getPolicy(): BridgeAutoCleanupPolicy {
    return { ...this.policy };
  }

  updatePolicy(patch: Partial<BridgeAutoCleanupPolicy>): BridgeAutoCleanupPolicy {
    this.policy = { ...this.policy, ...patch };
    return this.getPolicy();
  }

  getManagedSessionIds(): readonly string[] {
    return [...this.managed];
  }

  trackManagedSession(sessionId: string): void {
    this.managed.add(sessionId);
  }

  untrackManagedSessions(sessionIds: readonly string[]): void {
    for (const id of sessionIds) this.managed.delete(id);
  }

  getArchivedSessionIds(): readonly string[] {
    return [...this.archived];
  }

  archiveSessions(sessionIds: readonly string[]): readonly string[] {
    for (const id of sessionIds) {
      const trimmed = id.trim();
      if (trimmed !== '') this.archived.add(trimmed);
    }
    return [...this.archived];
  }

  unarchiveSession(sessionId: string): readonly string[] {
    this.archived.delete(sessionId.trim());
    return [...this.archived];
  }
}

class MemoryBindingStore implements BindingStore {
  defaultSessionId: string | null = null;

  get(): { default_workspace: string | null; default_session_id: string | null } {
    return { default_workspace: null, default_session_id: this.defaultSessionId };
  }

  update(patch: { default_workspace?: string | null; default_session_id?: string | null }): {
    default_workspace: string | null;
    default_session_id: string | null;
  } {
    if (patch.default_session_id !== undefined) this.defaultSessionId = patch.default_session_id;
    return this.get();
  }
}

interface Harness {
  readonly service: BridgeSessionCleanupService;
  readonly store: MemoryAutoCleanupStore;
  readonly binding: MemoryBindingStore;
  readonly listCalls: number[];
  readonly deleteCalls: string[];
  readonly warnings: string[];
  readonly setNow: (value: number) => void;
  readonly updateSession: (sessionId: string, patch: Partial<SessionListItem>) => void;
}

interface HarnessOptions {
  readonly sessions?: readonly SessionListItem[];
  readonly managed?: readonly string[];
  readonly archived?: readonly string[];
  readonly policy?: Partial<BridgeAutoCleanupPolicy>;
  readonly boundSessionId?: string | null;
  readonly deleteError?: (sessionId: string) => Error | undefined;
  readonly onList?: () => Promise<void>;
  readonly onDelete?: (
    sessionId: string,
    updateSession: (targetId: string, patch: Partial<SessionListItem>) => void,
  ) => Promise<void> | void;
  readonly initialDelayMs?: number;
  readonly trackedInFlight?: string[];
}

function harness(options: HarnessOptions = {}): Harness {
  const store = new MemoryAutoCleanupStore({
    ...(options.policy === undefined ? {} : { policy: options.policy }),
    managed: options.managed ?? [],
    ...(options.archived === undefined ? {} : { archived: options.archived }),
  });
  const binding = new MemoryBindingStore();
  binding.defaultSessionId = options.boundSessionId ?? null;
  const listCalls: number[] = [];
  const deleteCalls: string[] = [];
  const warnings: string[] = [];
  let sessions = [...(options.sessions ?? [])];
  let currentNow = NOW;
  const updateSession = (targetId: string, patch: Partial<SessionListItem>): void => {
    sessions = sessions.map((item) => (item.id === targetId ? { ...item, ...patch } : item));
  };

  const adapter = {
    async listCleanupMetadata(): Promise<readonly CleanupSessionMetadata[]> {
      listCalls.push(Date.now());
      if (options.onList !== undefined) await options.onList();
      return sessions.map((item) => ({
        id: item.id,
        title: item.title,
        workspace: item.workspace,
        status: item.status,
        updated_at: item.updated_at,
      }));
    },
    async deleteSession(
      sessionId: string,
      assertDeletable: (scopeSessionId: string) => void | Promise<void>,
    ): Promise<BridgeDeleteSessionResult> {
      await assertDeletable(sessionId);
      deleteCalls.push(sessionId);
      await options.onDelete?.(sessionId, updateSession);
      const error = options.deleteError?.(sessionId);
      if (error !== undefined) throw error;
      sessions = sessions.filter((item) => item.id !== sessionId);
      return {
        ok: true,
        session_id: sessionId,
        deleted_session_ids: [sessionId],
        cascade_scope_verified: false,
      };
    },
  };
  const service = new BridgeSessionCleanupService({
    adapter,
    bindingStore: binding,
    cleanupStore: store,
    now: () => currentNow,
    initialDelayMs: options.initialDelayMs ?? INITIAL_CLEANUP_DELAY_MS,
    logger: {
      info: () => undefined,
      warn: (message: string) => {
        warnings.push(message);
      },
    },
  });
  return {
    service,
    store,
    binding,
    listCalls,
    deleteCalls,
    warnings,
    setNow: (value: number) => {
      currentNow = value;
    },
    updateSession,
  };
}

function assertResult(result: BridgeCleanupResult): void {
  assert.equal(result.ok, true);
}

test('cleanup: only managed sessions are ever candidates or deleted', async () => {
  const h = harness({
    sessions: [
      session('managed', NOW - 30 * DAY),
      session('user', NOW - 30 * DAY),
      session('user2', NOW - 30 * DAY),
    ],
    managed: ['managed'],
    policy: { keep_per_workspace: 0, max_age_days: 7 },
  });

  const result = await h.service.runCleanup({ reason: 'test' });
  assertResult(result);
  assert.deepEqual(
    result.candidates.map((candidate) => candidate.session_id),
    ['managed'],
  );
  assert.deepEqual(h.deleteCalls, ['managed']);
  assert.deepEqual(result.deleted_session_ids, ['managed']);
  assert.deepEqual([...h.store.managed], []);
});

test('cleanup: keeps the newest keep_per_workspace sessions even when they are expired', async () => {
  const h = harness({
    sessions: [
      session('oldest', NOW - 20 * DAY),
      session('newest', NOW - 10 * DAY),
      session('middle', NOW - 15 * DAY),
    ],
    managed: ['oldest', 'newest', 'middle'],
    policy: { keep_per_workspace: 2, max_age_days: 7 },
  });

  const result = await h.service.runCleanup({ reason: 'test' });
  assert.deepEqual(
    result.candidates.map((candidate) => candidate.session_id),
    ['oldest'],
  );
  assert.deepEqual(h.deleteCalls, ['oldest']);
  assert.deepEqual([...h.store.managed].sort(), ['middle', 'newest']);
});

test('cleanup: retains recent sessions beyond keep_per_workspace when they are not old enough', async () => {
  const h = harness({
    sessions: [
      session('recent', NOW - DAY),
      session('older-but-not-expired', NOW - 6 * DAY),
    ],
    managed: ['recent', 'older-but-not-expired'],
    policy: { keep_per_workspace: 1, max_age_days: 7 },
  });

  const result = await h.service.runCleanup({ reason: 'test' });
  assert.equal(result.candidates.length, 0);
  assert.equal(result.deleted_session_ids.length, 0);
  assert.equal(h.deleteCalls.length, 0);
  assert.deepEqual([...h.store.managed].sort(), ['older-but-not-expired', 'recent']);
});

test('cleanup: skips the default binding and running sessions beyond keep, but deletes other stale idle sessions', async () => {
  const h = harness({
    sessions: [
      session('newest', NOW - 8 * DAY),
      session('default', NOW - 9 * DAY),
      session('running', NOW - 10 * DAY, { status: 'running' }),
      session('stale', NOW - 11 * DAY),
    ],
    managed: ['newest', 'default', 'running', 'stale'],
    boundSessionId: 'default',
    policy: { keep_per_workspace: 1, max_age_days: 7 },
  });

  const result = await h.service.runCleanup({ reason: 'test' });
  assert.deepEqual(
    result.candidates.map((candidate) => candidate.session_id),
    ['stale'],
  );
  assert.deepEqual(
    result.skipped.map((item) => [item.session_id, item.reason]),
    [
      ['default', 'bound'],
      ['running', 'busy'],
    ],
  );
  assert.deepEqual(h.deleteCalls, ['stale']);
  assert.deepEqual([...h.store.managed].sort(), ['default', 'newest', 'running']);
});

test('cleanup: dry_run reports candidates without deleting or untracking', async () => {
  const h = harness({
    sessions: [session('newest', NOW - 8 * DAY), session('stale', NOW - 9 * DAY)],
    managed: ['newest', 'stale'],
    policy: { keep_per_workspace: 1, max_age_days: 7 },
  });

  const result = await h.service.runCleanup({ dryRun: true, reason: 'test' });
  assert.equal(result.dry_run, true);
  assert.deepEqual(
    result.candidates.map((candidate) => candidate.session_id),
    ['stale'],
  );
  assert.deepEqual(result.deleted_session_ids, []);
  assert.equal(h.deleteCalls.length, 0);
  assert.deepEqual([...h.store.managed].sort(), ['newest', 'stale']);
  assert.equal(h.service.getLastResult(), result);
});

test('cleanup: disabled policy skips automatic sweeps but manual ignoreEnabled runs', async () => {
  const h = harness({
    sessions: [session('newest', NOW - 8 * DAY), session('stale', NOW - 9 * DAY)],
    managed: ['newest', 'stale'],
    policy: { enabled: false, keep_per_workspace: 1, max_age_days: 7 },
  });

  const skipped = await h.service.runCleanup({ reason: 'interval' });
  assert.equal(skipped.skipped_disabled, true);
  assert.equal(skipped.dry_run, false);
  assert.equal(h.listCalls.length, 0);
  assert.equal(h.deleteCalls.length, 0);

  const manual = await h.service.runCleanup({ reason: 'manual', ignoreEnabled: true });
  assert.equal(manual.skipped_disabled, false);
  assert.deepEqual(h.deleteCalls, ['stale']);
  assert.equal(manual.deleted_session_ids.length, 1);
});

test('cleanup: SESSION_DELETE_UNSUPPORTED soft-archives compliant candidates and continues with one warning', async () => {
  const h = harness({
    sessions: [
      session('newest', NOW - 8 * DAY),
      session('a', NOW - 9 * DAY),
      session('b', NOW - 10 * DAY),
    ],
    managed: ['newest', 'a', 'b'],
    policy: { keep_per_workspace: 1, max_age_days: 7 },
    deleteError: (sessionId) =>
      sessionId === 'a' ? new SessionDeleteUnsupportedError(sessionId) : undefined,
  });

  const result = await h.service.runCleanup({ reason: 'test' });
  assert.equal(result.unsupported, true);
  assert.deepEqual(h.deleteCalls, ['a', 'b']);
  assert.deepEqual(result.deleted_session_ids, ['b']);
  assert.deepEqual(result.archived_session_ids, ['a']);
  assert.equal(result.archived_count, 1);
  assert.deepEqual([...h.store.archived], ['a']);
  assert.equal(
    h.warnings.filter((warning) => warning.includes('falling back to soft archive')).length,
    1,
  );
  assert.deepEqual([...h.store.managed].sort(), ['a', 'newest']);

  // Already archived sessions are not re-cleaned or re-counted as active retention.
  h.deleteCalls.length = 0;
  const again = await h.service.runCleanup({ reason: 'test' });
  assert.deepEqual(again.candidates, []);
  assert.deepEqual(again.archived_session_ids, []);
  assert.equal(again.archived_count, 0);
  assert.deepEqual(h.deleteCalls, []);
});

test('cleanup: SESSION_NOT_FOUND removes the managed id, SESSION_BUSY and SESSION_BOUND are kept', async () => {
  const h = harness({
    sessions: [
      session('newest', NOW - 8 * DAY),
      session('missing', NOW - 9 * DAY),
      session('busy', NOW - 10 * DAY),
      session('bound', NOW - 11 * DAY),
      session('stale', NOW - 12 * DAY),
    ],
    managed: ['newest', 'missing', 'busy', 'bound', 'stale'],
    policy: { keep_per_workspace: 1, max_age_days: 7 },
    deleteError: (sessionId) => {
      if (sessionId === 'missing') return new SessionNotFoundError(sessionId);
      if (sessionId === 'busy') return new SessionBusyError(sessionId);
      if (sessionId === 'bound') return new SessionBoundError(sessionId);
      return undefined;
    },
  });

  const result = await h.service.runCleanup({ reason: 'test' });
  assert.deepEqual(
    result.deleted_session_ids,
    ['stale'],
  );
  assert.deepEqual(
    result.skipped.map((item) => [item.session_id, item.reason]),
    [
      ['missing', 'not_found'],
      ['busy', 'busy'],
      ['bound', 'bound'],
    ],
  );
  assert.deepEqual([...h.store.managed].sort(), ['bound', 'busy', 'newest']);
});

test('cleanup: explicit runCleanup calls are serialized and each keeps its own result', async () => {
  let release: (() => void) | undefined;
  let started: (() => void) | undefined;
  const gate = new Promise<void>((resolve) => {
    release = resolve;
  });
  const firstList = new Promise<void>((resolve) => {
    started = resolve;
  });
  let calls = 0;
  const h = harness({
    sessions: [session('newest', NOW - 8 * DAY), session('stale', NOW - 9 * DAY)],
    managed: ['newest', 'stale'],
    policy: { keep_per_workspace: 1, max_age_days: 7 },
    onList: async () => {
      calls += 1;
      if (calls === 1) {
        started?.();
        await gate;
      }
    },
  });

  const first = h.service.runCleanup({ reason: 'manual', ignoreEnabled: true });
  await firstList;
  let secondSettled = false;
  const second = h.service
    .runCleanup({ reason: 'manual2', ignoreEnabled: true, dryRun: true })
    .then((result) => {
      secondSettled = true;
      return result;
    });
  await new Promise<void>((resolve) => setImmediate(resolve));
  assert.equal(secondSettled, false);
  release?.();
  const [a, b] = await Promise.all([first, second]);
  assert.deepEqual(h.deleteCalls, ['stale']);
  assert.notEqual(a, b);
  assert.equal(a.dry_run, false);
  assert.equal(b.dry_run, true);
  assert.deepEqual(a.deleted_session_ids, ['stale']);
  assert.deepEqual(b.deleted_session_ids, []);
  assert.equal(h.listCalls.length, 3);

  // A completed sweep releases the queue for later explicit runs.
  const third = await h.service.runCleanup({ reason: 'manual3', ignoreEnabled: true });
  assert.equal(h.listCalls.length, 4);
  assert.equal(third.deleted_session_ids.length, 0);
});

test('cleanup: concurrent real deletion in workspace A never answers preview for workspace B', async () => {
  let release: (() => void) | undefined;
  let started: (() => void) | undefined;
  const gate = new Promise<void>((resolve) => {
    release = resolve;
  });
  const firstList = new Promise<void>((resolve) => {
    started = resolve;
  });
  let calls = 0;
  const h = harness({
    sessions: [
      session('a', NOW - 30 * DAY, { workspace: 'C:/work/one' }),
      session('b', NOW - 30 * DAY, { workspace: 'C:/work/two' }),
    ],
    managed: ['a', 'b'],
    policy: { keep_per_workspace: 0, max_age_days: 7 },
    onList: async () => {
      calls += 1;
      if (calls === 1) {
        started?.();
        await gate;
      }
    },
  });

  const real = h.service.runCleanup({
    reason: 'manual',
    ignoreEnabled: true,
    dryRun: false,
    workspace: 'C:/work/one',
  });
  await firstList;
  const preview = h.service.runCleanup({
    reason: 'manual',
    ignoreEnabled: true,
    dryRun: true,
    workspace: 'C:/work/two',
  });
  await new Promise<void>((resolve) => setImmediate(resolve));
  release?.();
  const [deleted, shown] = await Promise.all([real, preview]);
  assert.deepEqual(h.deleteCalls, ['a']);
  assert.deepEqual(deleted.deleted_session_ids, ['a']);
  assert.equal(deleted.dry_run, false);
  assert.equal(shown.dry_run, true);
  assert.deepEqual(shown.deleted_session_ids, []);
  assert.deepEqual(shown.candidates.map((candidate) => candidate.session_id), ['b']);
  assert.deepEqual([...h.store.managed], ['b']);
});

test('cleanup: scheduled best-effort sweeps never reject callers when listing fails', async () => {
  const warnings: string[] = [];
  const store = new MemoryAutoCleanupStore({ managed: ['stale'] });
  const service = new BridgeSessionCleanupService({
    adapter: {
      async listCleanupMetadata(): Promise<readonly CleanupSessionMetadata[]> {
        throw new Error('list exploded');
      },
      async deleteSession(): Promise<BridgeDeleteSessionResult> {
        throw new Error('should not be called');
      },
    },
    bindingStore: new MemoryBindingStore(),
    cleanupStore: store,
    logger: { warn: (message: string) => warnings.push(message) },
    now: () => NOW,
  });
  assert.doesNotThrow(() => service.scheduleCleanup('create', 'C:/work/one'));
  await new Promise<void>((resolve) => setImmediate(resolve));
  assert.ok(warnings.some((warning) => warning.includes('auto-cleanup (create) failed')));
});

test('cleanup: disposed service performs no scheduled work', async () => {
  const h = harness({ sessions: [session('stale', NOW - 30 * DAY)], managed: ['stale'] });
  h.service.dispose();
  h.service.scheduleCleanup('create');
  await new Promise<void>((resolve) => setImmediate(resolve));
  assert.equal(h.listCalls.length, 0);
  assert.equal(h.deleteCalls.length, 0);
  // Explicit manual runs remain usable as a read/cleanup API after dispose, but
  // the deletion loop stops immediately; the primary guarantee is no timers.
  assert.equal(h.service.getLastResult(), null);
});

test('cleanup: dispose clears startup and periodic timers, and updatePolicy reschedules the interval', async (t: TestContext) => {
  t.mock.timers.enable({ apis: ['setTimeout', 'setInterval'] });
  const h = harness({
    sessions: [session('stale', NOW - 30 * DAY)],
    managed: ['stale'],
    policy: { interval_minutes: 60 },
  });
  h.service.start();
  t.mock.timers.tick(INITIAL_CLEANUP_DELAY_MS - 1);
  assert.equal(h.listCalls.length, 0);
  t.mock.timers.tick(1);
  await new Promise<void>((resolve) => setImmediate(resolve));
  assert.equal(h.listCalls.length, 1);

  h.service.updatePolicy({ interval_minutes: 5 });
  t.mock.timers.tick(60 * 60_000);
  await new Promise<void>((resolve) => setImmediate(resolve));
  assert.equal(h.listCalls.length, 2);
  t.mock.timers.tick(5 * 60_000);
  await new Promise<void>((resolve) => setImmediate(resolve));
  assert.equal(h.listCalls.length, 3);

  h.service.dispose();
  t.mock.timers.tick(24 * 60 * 60_000);
  await new Promise<void>((resolve) => setImmediate(resolve));
  assert.equal(h.listCalls.length, 3);
});

test('cleanup: ties in updated_at are resolved by ascending id and workspaces are normalized', async () => {
  const h = harness({
    sessions: [
      session('a-old', NOW - 10 * DAY, { workspace: 'C:/work/one' }),
      session('b-new', NOW - 10 * DAY, { workspace: 'c:\\work\\ONE\\' }),
      session('c-other-workspace', NOW - 100 * DAY, { workspace: 'C:/work/two' }),
    ],
    managed: ['a-old', 'b-new', 'c-other-workspace'],
    policy: { keep_per_workspace: 1, max_age_days: 7 },
  });

  const result = await h.service.runCleanup({ reason: 'test' });
  assert.deepEqual(
    result.candidates.map((candidate) => candidate.session_id),
    ['b-new'],
  );
  assert.deepEqual(h.deleteCalls, ['b-new']);
  assert.deepEqual([...h.store.managed].sort(), ['a-old', 'c-other-workspace']);
});

test('cleanup: id tie-break is deterministic code-unit lexicographic order', async () => {
  const h = harness({
    sessions: [
      session('a-session', NOW - 10 * DAY),
      session('B-session', NOW - 10 * DAY),
    ],
    managed: ['a-session', 'B-session'],
    policy: { keep_per_workspace: 1, max_age_days: 7 },
  });

  const result = await h.service.runCleanup({ reason: 'test' });
  assert.deepEqual(result.candidates.map((candidate) => candidate.session_id), ['a-session']);
  assert.deepEqual(h.deleteCalls, ['a-session']);
  assert.deepEqual([...h.store.managed], ['B-session']);
});

test('cleanup: best-effort schedule is skipped while an explicit run is active', async () => {
  let release: (() => void) | undefined;
  let started: (() => void) | undefined;
  const gate = new Promise<void>((resolve) => {
    release = resolve;
  });
  const firstList = new Promise<void>((resolve) => {
    started = resolve;
  });
  let calls = 0;
  const h = harness({
    sessions: [session('newest', NOW - 8 * DAY), session('stale', NOW - 9 * DAY)],
    managed: ['newest', 'stale'],
    policy: { keep_per_workspace: 1, max_age_days: 7 },
    onList: async () => {
      calls += 1;
      if (calls === 1) {
        started?.();
        await gate;
      }
    },
  });
  const run = h.service.runCleanup({ reason: 'manual', ignoreEnabled: true });
  await firstList;
  h.service.scheduleCleanup('create', 'C:/work/one', ['stale']);
  release?.();
  const result = await run;
  await new Promise<void>((resolve) => setImmediate(resolve));
  assert.deepEqual(result.deleted_session_ids, ['stale']);
  assert.deepEqual(h.deleteCalls, ['stale']);
  assert.equal(h.listCalls.length, 2);
});

test('cleanup: dispose during a sweep prevents the native delete that was about to run', async () => {
  let release: (() => void) | undefined;
  let started: (() => void) | undefined;
  const gate = new Promise<void>((resolve) => {
    release = resolve;
  });
  const secondList = new Promise<void>((resolve) => {
    started = resolve;
  });
  let calls = 0;
  const h = harness({
    sessions: [session('newest', NOW - 8 * DAY), session('stale', NOW - 9 * DAY)],
    managed: ['newest', 'stale'],
    policy: { keep_per_workspace: 1, max_age_days: 7 },
    onList: async () => {
      calls += 1;
      if (calls === 2) {
        started?.();
        await gate;
      }
    },
  });
  const run = h.service.runCleanup({ reason: 'manual', ignoreEnabled: true });
  await secondList;
  h.service.dispose();
  release?.();
  const result = await run;
  assert.deepEqual(h.deleteCalls, []);
  assert.deepEqual(result.deleted_session_ids, []);
  assert.ok(result.skipped.some((item) => item.reason === 'disposed'));
  assert.deepEqual([...h.store.managed].sort(), ['newest', 'stale']);
});

test('cleanup: disabling the policy during an automatic sweep prevents the native delete', async () => {
  let release: (() => void) | undefined;
  let started: (() => void) | undefined;
  const gate = new Promise<void>((resolve) => {
    release = resolve;
  });
  const secondList = new Promise<void>((resolve) => {
    started = resolve;
  });
  let calls = 0;
  const h = harness({
    sessions: [session('newest', NOW - 8 * DAY), session('stale', NOW - 9 * DAY)],
    managed: ['newest', 'stale'],
    policy: { enabled: true, keep_per_workspace: 1, max_age_days: 7 },
    onList: async () => {
      calls += 1;
      if (calls === 2) {
        started?.();
        await gate;
      }
    },
  });
  const run = h.service.runCleanup({ reason: 'interval', dryRun: false, ignoreEnabled: false });
  await secondList;
  h.service.updatePolicy({ enabled: false });
  release?.();
  const result = await run;
  assert.deepEqual(h.deleteCalls, []);
  assert.deepEqual(result.deleted_session_ids, []);
  assert.ok(result.skipped.some((item) => item.reason === 'policy_disabled'));
  assert.deepEqual([...h.store.managed].sort(), ['newest', 'stale']);
});

test('cleanup: re-checks updated_at and skips a session changed while an earlier one was being deleted', async () => {
  const h = harness({
    sessions: [
      session('a-first', NOW - 10 * DAY),
      session('b-later', NOW - 20 * DAY),
    ],
    managed: ['a-first', 'b-later'],
    policy: { keep_per_workspace: 0, max_age_days: 7 },
    onDelete: (sessionId, updateSession) => {
      if (sessionId === 'a-first') updateSession('b-later', { updated_at: NOW });
    },
  });
  const result = await h.service.runCleanup({ reason: 'test' });
  assert.deepEqual(h.deleteCalls, ['a-first']);
  assert.deepEqual(result.deleted_session_ids, ['a-first']);
  assert.ok(
    result.skipped.some(
      (item) => item.session_id === 'b-later' && item.reason === 'changed_since_scan',
    ),
  );
  assert.deepEqual([...h.store.managed], ['b-later']);
});

test('cleanup: a bridge-created session is protected for the grace period even with zero retention', async () => {
  const h = harness({
    sessions: [session('fresh', NOW)],
    managed: ['fresh'],
    policy: { keep_per_workspace: 0, max_age_days: 0 },
  });
  h.service.trackSession('fresh', NEW_SESSION_PROTECTION_MS);
  const first = await h.service.runCleanup({
    reason: 'create',
    dryRun: false,
    ignoreEnabled: false,
    excludeSessionIds: ['fresh'],
  });
  assert.equal(first.candidates.length, 0);
  assert.ok(first.skipped.some((item) => item.reason === 'protected_new_session'));
  const second = await h.service.runCleanup({
    reason: 'create',
    dryRun: false,
    ignoreEnabled: false,
  });
  assert.equal(second.candidates.length, 0);
  assert.deepEqual(h.deleteCalls, []);

  h.setNow(NOW + NEW_SESSION_PROTECTION_MS + 1);
  const third = await h.service.runCleanup({
    reason: 'interval',
    dryRun: false,
    ignoreEnabled: false,
  });
  assert.deepEqual(third.deleted_session_ids, ['fresh']);
  assert.deepEqual(h.deleteCalls, ['fresh']);
});

test('cleanup: blank workspaces and invalid timestamps are skipped with explicit reasons', async () => {
  const h = harness({
    sessions: [
      session('blank', NOW - 30 * DAY, { workspace: '' }),
      { ...session('invalid', NOW - 30 * DAY), updated_at: Number.NaN },
    ],
    managed: ['blank', 'invalid'],
    policy: { keep_per_workspace: 0, max_age_days: 0 },
  });
  const result = await h.service.runCleanup({ reason: 'test' });
  assert.deepEqual(result.candidates, []);
  assert.deepEqual(
    result.skipped.map((item) => [item.session_id, item.reason]),
    [
      ['blank', 'missing_workspace'],
      ['invalid', 'invalid_timestamp'],
    ],
  );
  assert.deepEqual(h.deleteCalls, []);
});

test('cleanup: an empty managed set returns before asking DSH for sessions', async () => {
  const h = harness({
    sessions: [session('user', NOW - 30 * DAY)],
    managed: [],
  });
  const result = await h.service.runCleanup({ reason: 'test' });
  assert.equal(h.listCalls.length, 0);
  assert.deepEqual(result.candidates, []);
  assert.deepEqual(result.deleted_session_ids, []);
});

test('cleanup: confirmed_session_ids limits a real cleanup to the intersection with current candidates', async () => {
  const h = harness({
    sessions: [
      session('a', NOW - 20 * DAY),
      session('b', NOW - 30 * DAY),
    ],
    managed: ['a', 'b'],
    policy: { keep_per_workspace: 0, max_age_days: 7 },
  });
  const result = await h.service.runCleanup({
    reason: 'manual',
    ignoreEnabled: true,
    dryRun: false,
    confirmedSessionIds: ['a', 'already-gone'],
  });
  assert.deepEqual(result.candidates.map((candidate) => candidate.session_id), ['a', 'b']);
  assert.deepEqual(result.deleted_session_ids, ['a']);
  assert.deepEqual(h.deleteCalls, ['a']);
  assert.deepEqual([...h.store.managed], ['b']);

  const confirmedNone = await h.service.runCleanup({
    reason: 'manual',
    ignoreEnabled: true,
    dryRun: false,
    confirmedSessionIds: [],
  });
  assert.deepEqual(confirmedNone.deleted_session_ids, []);
  assert.deepEqual(h.deleteCalls, ['a']);
  assert.deepEqual([...h.store.managed], ['b']);
});

test('cleanup: native cascade with an unmanaged child is refused by the whitelist', async (t) => {
  const fake = new FakeDshController();
  const workspaces = new FakeWorkspaceRegistry(fake);
  const adapter = new BridgeSessionAdapter(fake, workspaces, new BridgeModelAdapter(fake));
  t.after(() => {
    adapter.dispose();
    fake.dispose();
  });
  fake.addSession('parent', { cwd: 'C:/work/one', updatedAt: NOW - 10 * DAY });
  fake.addSession('child', { cwd: 'C:/work/one', updatedAt: NOW - 20 * DAY });
  workspaces.deleteScopes.set('parent', ['parent', 'child']);
  const store = new MemoryAutoCleanupStore({
    managed: ['parent'],
    policy: { keep_per_workspace: 0, max_age_days: 7 },
  });
  const service = new BridgeSessionCleanupService({
    adapter,
    bindingStore: new MemoryBindingStore(),
    cleanupStore: store,
    now: () => NOW,
  });
  const result = await service.runCleanup({ reason: 'test' });
  assert.deepEqual(result.deleted_session_ids, []);
  assert.ok(
    result.skipped.some(
      (item) =>
        item.session_id === 'parent' &&
        item.reason === 'cascade_member_ineligible:child:not_managed',
    ),
  );
  assert.equal(fake.sessions.has('parent'), true);
  assert.equal(fake.sessions.has('child'), true);
  assert.deepEqual([...store.managed], ['parent']);
});

test('cleanup: a verified managed cascade deletes and untracks every returned id', async (t) => {
  const fake = new FakeDshController();
  const workspaces = new FakeWorkspaceRegistry(fake);
  const adapter = new BridgeSessionAdapter(fake, workspaces, new BridgeModelAdapter(fake));
  t.after(() => {
    adapter.dispose();
    fake.dispose();
  });
  fake.addSession('parent', { cwd: 'C:/work/one', updatedAt: NOW - 10 * DAY });
  fake.addSession('child', { cwd: 'C:/work/one', updatedAt: NOW - 20 * DAY });
  workspaces.deleteScopes.set('parent', ['parent', 'child']);
  const store = new MemoryAutoCleanupStore({
    managed: ['parent', 'child'],
    policy: { keep_per_workspace: 0, max_age_days: 7 },
  });
  const service = new BridgeSessionCleanupService({
    adapter,
    bindingStore: new MemoryBindingStore(),
    cleanupStore: store,
    now: () => NOW,
  });
  const result = await service.runCleanup({ reason: 'test' });
  assert.deepEqual(result.deleted_session_ids, ['parent', 'child']);
  assert.equal(fake.sessions.has('parent'), false);
  assert.equal(fake.sessions.has('child'), false);
  assert.deepEqual([...store.managed], []);
});

function realHarness(
  t: TestContext,
  options: {
    readonly sessions: readonly {
      readonly id: string;
      readonly updatedAt: number;
      readonly cwd?: string;
      readonly running?: boolean;
    }[];
    readonly managed: readonly string[];
    readonly policy?: Partial<BridgeAutoCleanupPolicy>;
    readonly deleteScopes?: ReadonlyArray<readonly [string, readonly string[]]>;
    readonly boundSessionId?: string | null;
    readonly archived?: readonly string[];
  },
): {
  fake: FakeDshController;
  workspaces: FakeWorkspaceRegistry;
  adapter: BridgeSessionAdapter;
  store: MemoryAutoCleanupStore;
  binding: MemoryBindingStore;
  service: BridgeSessionCleanupService;
} {
  const fake = new FakeDshController();
  const workspaces = new FakeWorkspaceRegistry(fake);
  const adapter = new BridgeSessionAdapter(fake, workspaces, new BridgeModelAdapter(fake));
  t.after(() => {
    adapter.dispose();
    fake.dispose();
  });
  for (const item of options.sessions) {
    fake.addSession(item.id, {
      cwd: item.cwd ?? 'C:/work/one',
      updatedAt: item.updatedAt,
      ...(item.running === undefined ? {} : { running: item.running }),
    });
  }
  for (const [root, scope] of options.deleteScopes ?? []) workspaces.deleteScopes.set(root, scope);
  const store = new MemoryAutoCleanupStore({
    ...(options.policy === undefined ? {} : { policy: options.policy }),
    managed: options.managed,
    ...(options.archived === undefined ? {} : { archived: options.archived }),
  });
  const binding = new MemoryBindingStore();
  binding.defaultSessionId = options.boundSessionId ?? null;
  const service = new BridgeSessionCleanupService({
    adapter,
    bindingStore: binding,
    cleanupStore: store,
    now: () => NOW,
  });
  return { fake, workspaces, adapter, store, binding, service };
}

test('cleanup: soft-archives instead of a real cascade deletion when the host cannot report the delete scope', async (t) => {
  const h = realHarness(t, {
    sessions: [{ id: 'parent', updatedAt: NOW - 10 * DAY }],
    managed: ['parent'],
    policy: { keep_per_workspace: 0, max_age_days: 7 },
  });
  Object.defineProperty(h.workspaces, 'getDeleteScope', { value: undefined, configurable: true });

  const result = await h.service.runCleanup({
    reason: 'manual',
    ignoreEnabled: true,
    dryRun: false,
    confirmedSessionIds: ['parent'],
  });
  assert.deepEqual(result.deleted_session_ids, []);
  assert.deepEqual(result.errors, []);
  assert.deepEqual(result.archived_session_ids, ['parent']);
  assert.equal(result.archived_count, 1);
  assert.deepEqual([...h.store.archived], ['parent']);
  assert.equal(
    result.skipped.some(
      (item) => item.session_id === 'parent' && item.reason === 'cascade_scope_unverified',
    ),
    false,
  );
  assert.equal(h.fake.sessions.has('parent'), true);
  assert.deepEqual([...h.store.managed], ['parent']);
});

test('cleanup: stops after a native delete exceeds the verified scope and untracks every actually deleted id', async (t) => {
  const h = realHarness(t, {
    sessions: [
      { id: 'parent', updatedAt: NOW - 10 * DAY },
      { id: 'child', updatedAt: NOW - 20 * DAY },
      { id: 'intruder', updatedAt: NOW - 15 * DAY },
      { id: 'later', updatedAt: NOW - 30 * DAY },
    ],
    managed: ['parent', 'child', 'intruder', 'later'],
    policy: { keep_per_workspace: 0, max_age_days: 7 },
    deleteScopes: [['parent', ['parent', 'child']]],
  });
  const nativeDelete = h.workspaces.deleteSession.bind(h.workspaces);
  let nativeDeleteCalls = 0;
  h.workspaces.deleteSession = async (sessionId: string) => {
    nativeDeleteCalls += 1;
    const deleted = await nativeDelete(sessionId);
    if (sessionId === 'parent') {
      h.fake.sessions.delete('intruder');
      return [...deleted, 'intruder'];
    }
    return deleted;
  };

  const result = await h.service.runCleanup({
    reason: 'manual',
    ignoreEnabled: true,
    dryRun: false,
    confirmedSessionIds: ['parent', 'child', 'intruder', 'later'],
  });
  assert.equal(nativeDeleteCalls, 1);
  assert.deepEqual(result.deleted_session_ids, ['parent', 'child', 'intruder']);
  assert.equal(result.errors.length, 1);
  const mismatch = result.errors[0];
  assert.equal(mismatch?.session_id, 'parent');
  assert.match(mismatch?.error ?? '', /CASCADE_SCOPE_MISMATCH/);
  assert.match(mismatch?.error ?? '', /unexpected \[intruder\]/);
  assert.deepEqual(mismatch?.unexpected_session_ids, ['intruder']);
  assert.deepEqual(mismatch?.missing_session_ids, []);
  assert.deepEqual([...h.store.managed], ['later']);
  assert.equal(h.fake.sessions.has('parent'), false);
  assert.equal(h.fake.sessions.has('child'), false);
  assert.equal(h.fake.sessions.has('intruder'), false);
  assert.equal(h.fake.sessions.has('later'), true);
});

test('cleanup: stops, records, and untracks when native delete omits the root id and removes another session', async (t) => {
  const h = realHarness(t, {
    sessions: [
      { id: 'a', updatedAt: NOW - 10 * DAY },
      { id: 'b', updatedAt: NOW - 20 * DAY },
      { id: 'c', updatedAt: NOW - 30 * DAY },
    ],
    managed: ['a', 'b', 'c'],
    policy: { keep_per_workspace: 0, max_age_days: 7 },
    deleteScopes: [
      ['a', ['a']],
      ['c', ['c']],
    ],
  });
  let nativeDeleteCalls = 0;
  h.workspaces.deleteSession = async (sessionId: string) => {
    nativeDeleteCalls += 1;
    if (sessionId === 'a') {
      h.fake.sessions.delete('b');
      return ['b'];
    }
    h.fake.sessions.delete(sessionId);
    return [sessionId];
  };

  const result = await h.service.runCleanup({
    reason: 'manual',
    ignoreEnabled: true,
    dryRun: false,
    confirmedSessionIds: ['a', 'c'],
  });
  assert.equal(nativeDeleteCalls, 1);
  assert.deepEqual(result.deleted_session_ids, ['b']);
  assert.deepEqual([...h.store.managed], ['a', 'c']);
  assert.equal(result.errors.length, 1);
  assert.match(result.errors[0]?.error ?? '', /CASCADE_SCOPE_MISMATCH/);
  assert.deepEqual(result.errors[0]?.unexpected_session_ids, ['b']);
  assert.deepEqual(result.errors[0]?.missing_session_ids, ['a']);
  assert.equal(h.fake.sessions.has('a'), true);
  assert.equal(h.fake.sessions.has('b'), false);
  assert.equal(h.fake.sessions.has('c'), true);
});

test('cleanup: stops subsequent deletions when native delete returns an unparseable payload', async (t) => {
  const h = realHarness(t, {
    sessions: [
      { id: 'a', updatedAt: NOW - 10 * DAY },
      { id: 'c', updatedAt: NOW - 30 * DAY },
    ],
    managed: ['a', 'c'],
    policy: { keep_per_workspace: 0, max_age_days: 7 },
    deleteScopes: [
      ['a', ['a']],
      ['c', ['c']],
    ],
  });
  let nativeDeleteCalls = 0;
  h.workspaces.deleteSession = (async () => {
    nativeDeleteCalls += 1;
    return { bad: true };
  }) as unknown as typeof h.workspaces.deleteSession;

  const result = await h.service.runCleanup({
    reason: 'manual',
    ignoreEnabled: true,
    dryRun: false,
    confirmedSessionIds: ['a', 'c'],
  });
  assert.equal(nativeDeleteCalls, 1);
  assert.equal(result.errors.length, 1);
  assert.match(result.errors[0]?.error ?? '', /did not confirm deletion/);
  assert.equal(h.fake.sessions.has('c'), true);
});

test('cleanup: cascade is skipped when only the root A is confirmed but descendant B is not', async (t) => {
  const h = realHarness(t, {
    sessions: [
      { id: 'a', updatedAt: NOW - 10 * DAY },
      { id: 'b', updatedAt: NOW - 20 * DAY },
    ],
    managed: ['a', 'b'],
    policy: { keep_per_workspace: 0, max_age_days: 7 },
    deleteScopes: [['a', ['a', 'b']]],
  });
  const result = await h.service.runCleanup({
    reason: 'manual',
    ignoreEnabled: true,
    dryRun: false,
    confirmedSessionIds: ['a'],
  });
  assert.deepEqual(result.deleted_session_ids, []);
  assert.ok(
    result.skipped.some(
      (item) =>
        item.session_id === 'a' && item.reason === 'cascade_member_ineligible:b:not_confirmed',
    ),
  );
  assert.equal(h.fake.sessions.has('a'), true);
  assert.equal(h.fake.sessions.has('b'), true);
  assert.deepEqual([...h.store.managed].sort(), ['a', 'b']);
});

test('cleanup: cascade is skipped when a descendant B is not expired', async (t) => {
  const h = realHarness(t, {
    sessions: [
      { id: 'a', updatedAt: NOW - 10 * DAY },
      { id: 'b', updatedAt: NOW - DAY },
    ],
    managed: ['a', 'b'],
    policy: { keep_per_workspace: 0, max_age_days: 7 },
    deleteScopes: [['a', ['a', 'b']]],
  });
  const result = await h.service.runCleanup({ reason: 'test' });
  assert.deepEqual(result.deleted_session_ids, []);
  assert.ok(
    result.skipped.some(
      (item) =>
        item.session_id === 'a' && item.reason === 'cascade_member_ineligible:b:not_expired',
    ),
  );
  assert.equal(h.fake.sessions.has('a'), true);
  assert.equal(h.fake.sessions.has('b'), true);
  assert.deepEqual([...h.store.managed].sort(), ['a', 'b']);
});

test('cleanup: cascade is skipped when a descendant B is inside the 60s new-session protection window', async (t) => {
  const h = realHarness(t, {
    sessions: [
      { id: 'a', updatedAt: NOW - 10 * DAY },
      { id: 'b', updatedAt: NOW - 20 * DAY },
    ],
    managed: ['a', 'b'],
    policy: { keep_per_workspace: 0, max_age_days: 7 },
    deleteScopes: [['a', ['a', 'b']]],
  });
  h.service.trackSession('b', NEW_SESSION_PROTECTION_MS);

  const result = await h.service.runCleanup({
    reason: 'create',
    dryRun: false,
    ignoreEnabled: false,
  });
  assert.deepEqual(result.deleted_session_ids, []);
  assert.ok(
    result.skipped.some(
      (item) =>
        item.session_id === 'a' &&
        item.reason === 'cascade_member_ineligible:b:protected_new_session',
    ),
  );
  assert.equal(h.fake.sessions.has('a'), true);
  assert.equal(h.fake.sessions.has('b'), true);
  assert.deepEqual([...h.store.managed].sort(), ['a', 'b']);
});

test('cleanup: cascade is skipped when a descendant B is inside the newest retention ranking', async (t) => {
  const h = realHarness(t, {
    sessions: [
      { id: 'a', updatedAt: NOW - 10 * DAY },
      { id: 'b', updatedAt: NOW - 9 * DAY },
    ],
    managed: ['a', 'b'],
    policy: { keep_per_workspace: 1, max_age_days: 7 },
    deleteScopes: [['a', ['a', 'b']]],
  });
  const result = await h.service.runCleanup({ reason: 'test' });
  assert.deepEqual(result.deleted_session_ids, []);
  assert.ok(
    result.skipped.some(
      (item) =>
        item.session_id === 'a' && item.reason === 'cascade_member_ineligible:b:retained',
    ),
  );
  assert.equal(h.fake.sessions.has('a'), true);
  assert.equal(h.fake.sessions.has('b'), true);
  assert.deepEqual([...h.store.managed].sort(), ['a', 'b']);
});

test("cleanup: re-checks every cascade member's updated_at, workspace and running state immediately before deletion", async (t) => {
  const variants: ReadonlyArray<{
    readonly name: string;
    readonly mutate: (session: FakeSession) => void;
    readonly reason: string;
  }> = [
    {
      name: 'updated_at changed',
      mutate: (session) => {
        session.updatedAt = NOW - 5 * DAY;
      },
      reason: 'changed_since_scan',
    },
    {
      name: 'workspace changed',
      mutate: (session) => {
        session.cwd = 'C:/work/two';
      },
      reason: 'changed_since_scan',
    },
    {
      name: 'running became true',
      mutate: (session) => {
        session.running = true;
      },
      reason: 'busy',
    },
  ];

  for (const variant of variants) {
    await t.test(variant.name, async (t) => {
      const h = realHarness(t, {
        sessions: [
          { id: 'a', updatedAt: NOW - 10 * DAY },
          { id: 'b', updatedAt: NOW - 20 * DAY },
        ],
        managed: ['a', 'b'],
        policy: { keep_per_workspace: 0, max_age_days: 7 },
        deleteScopes: [['a', ['a', 'b']]],
      });
      let heavyListCalls = 0;
      h.adapter.listSessions = async () => {
        heavyListCalls += 1;
        throw new Error('cleanup must not use the heavy session list');
      };
      const originalList = h.adapter.listCleanupMetadata.bind(h.adapter);
      let listCalls = 0;
      h.adapter.listCleanupMetadata = async () => {
        listCalls += 1;
        if (listCalls === 2) variant.mutate(h.fake.session('b'));
        return originalList();
      };

      const result = await h.service.runCleanup({ reason: 'test' });
      assert.equal(heavyListCalls, 0);
      assert.ok(listCalls >= 2);
      assert.deepEqual(result.deleted_session_ids, []);
      assert.equal(result.errors.length, 0);
      assert.ok(
        result.skipped.some(
          (item) =>
            item.session_id === 'a' &&
            item.reason === `cascade_member_ineligible:b:${variant.reason}`,
        ),
      );
      assert.equal(h.fake.sessions.has('a'), true);
      assert.equal(h.fake.sessions.has('b'), true);
      assert.deepEqual([...h.store.managed].sort(), ['a', 'b']);
    });
  }
});

test('cleanup: dry_run never archives even when native deletion is unsupported or cascade scope is unverified', async (t) => {
  const unsupported = harness({
    sessions: [session('newest', NOW - 8 * DAY), session('a', NOW - 9 * DAY)],
    managed: ['newest', 'a'],
    policy: { keep_per_workspace: 1, max_age_days: 7 },
    deleteError: (sessionId) => new SessionDeleteUnsupportedError(sessionId),
  });
  const preview = await unsupported.service.runCleanup({ dryRun: true, reason: 'preview' });
  assert.equal(preview.dry_run, true);
  assert.deepEqual(preview.candidates.map((candidate) => candidate.session_id), ['a']);
  assert.deepEqual(preview.archived_session_ids, []);
  assert.equal(preview.archived_count, 0);
  assert.deepEqual(unsupported.deleteCalls, []);
  assert.deepEqual([...unsupported.store.archived], []);

  const unverified = realHarness(t, {
    sessions: [{ id: 'parent', updatedAt: NOW - 10 * DAY }],
    managed: ['parent'],
    policy: { keep_per_workspace: 0, max_age_days: 7 },
  });
  Object.defineProperty(unverified.workspaces, 'getDeleteScope', { value: undefined, configurable: true });
  const unverifiedPreview = await unverified.service.runCleanup({
    dryRun: true,
    reason: 'preview',
    ignoreEnabled: true,
  });
  assert.deepEqual(unverifiedPreview.candidates.map((candidate) => candidate.session_id), ['parent']);
  assert.deepEqual(unverifiedPreview.archived_session_ids, []);
  assert.equal(unverifiedPreview.archived_count, 0);
  assert.deepEqual([...unverified.store.archived], []);
  assert.equal(unverified.fake.sessions.has('parent'), true);
});

test('cleanup: soft archive never touches running, bound, protected or unmanaged sessions under unsupported deletion', async () => {
  const h = harness({
    sessions: [
      session('newest', NOW - 8 * DAY),
      session('running', NOW - 9 * DAY, { status: 'running' }),
      session('bound', NOW - 10 * DAY),
      session('protected', NOW - 11 * DAY),
      session('unmanaged', NOW - 12 * DAY),
      session('stale', NOW - 13 * DAY),
    ],
    managed: ['newest', 'running', 'bound', 'protected', 'stale'],
    boundSessionId: 'bound',
    policy: { keep_per_workspace: 1, max_age_days: 7 },
    deleteError: (sessionId) => new SessionDeleteUnsupportedError(sessionId),
  });
  const result = await h.service.runCleanup({
    reason: 'test',
    excludeSessionIds: ['protected'],
  });
  assert.equal(result.unsupported, true);
  assert.deepEqual(result.archived_session_ids, ['stale']);
  assert.equal(result.archived_count, 1);
  assert.deepEqual([...h.store.archived], ['stale']);
  assert.deepEqual(
    result.skipped.map((item) => [item.session_id, item.reason]),
    [
      ['running', 'busy'],
      ['bound', 'bound'],
      ['protected', 'protected_new_session'],
    ],
  );
  assert.equal(h.deleteCalls.includes('unmanaged'), false);
  assert.equal(h.deleteCalls.includes('running'), false);
  assert.equal(h.deleteCalls.includes('bound'), false);
  assert.equal(h.deleteCalls.includes('protected'), false);
  for (const id of ['running', 'bound', 'protected', 'unmanaged', 'newest']) {
    assert.equal(h.store.archived.has(id), false, id);
  }
});

test('cleanup: a candidate that becomes busy or bound before fallback is skipped instead of archived', async (t) => {
  const busy = realHarness(t, {
    sessions: [{ id: 'parent', updatedAt: NOW - 10 * DAY }],
    managed: ['parent'],
    policy: { keep_per_workspace: 0, max_age_days: 7 },
  });
  const originalList = busy.adapter.listCleanupMetadata.bind(busy.adapter);
  let listCalls = 0;
  busy.adapter.listCleanupMetadata = async () => {
    listCalls += 1;
    if (listCalls === 2) busy.fake.session('parent').running = true;
    return originalList();
  };
  Object.defineProperty(busy.workspaces, 'getDeleteScope', { value: undefined, configurable: true });
  const busyResult = await busy.service.runCleanup({ reason: 'test' });
  assert.deepEqual(busyResult.archived_session_ids, []);
  assert.equal(busyResult.archived_count, 0);
  assert.ok(busyResult.skipped.some((item) => item.session_id === 'parent' && item.reason === 'busy'));
  assert.deepEqual([...busy.store.archived], []);

  const bound = realHarness(t, {
    sessions: [{ id: 'parent', updatedAt: NOW - 10 * DAY }],
    managed: ['parent'],
    policy: { keep_per_workspace: 0, max_age_days: 7 },
  });
  const boundOriginalList = bound.adapter.listCleanupMetadata.bind(bound.adapter);
  let boundListCalls = 0;
  bound.adapter.listCleanupMetadata = async () => {
    boundListCalls += 1;
    if (boundListCalls === 2) bound.binding.defaultSessionId = 'parent';
    return boundOriginalList();
  };
  Object.defineProperty(bound.workspaces, 'getDeleteScope', { value: undefined, configurable: true });
  const boundResult = await bound.service.runCleanup({ reason: 'test' });
  assert.deepEqual(boundResult.archived_session_ids, []);
  assert.equal(boundResult.archived_count, 0);
  assert.ok(boundResult.skipped.some((item) => item.session_id === 'parent' && item.reason === 'bound'));
  assert.deepEqual([...bound.store.archived], []);
});

test('cleanup: allow_unverified_cascade=true attempts deletion, while archived ids do not consume active retention', async (t) => {
  const h = realHarness(t, {
    sessions: [{ id: 'parent', updatedAt: NOW - 10 * DAY }],
    managed: ['parent'],
    policy: { keep_per_workspace: 0, max_age_days: 7, allow_unverified_cascade: true },
  });
  Object.defineProperty(h.workspaces, 'getDeleteScope', { value: undefined, configurable: true });
  const result = await h.service.runCleanup({ reason: 'test' });
  assert.deepEqual(result.deleted_session_ids, ['parent']);
  assert.deepEqual(result.archived_session_ids, []);
  assert.equal(h.fake.sessions.has('parent'), false);

  const archived = harness({
    sessions: [
      session('archived-newest', NOW - 8 * DAY),
      session('keep-1', NOW - 9 * DAY),
      session('keep-2', NOW - 10 * DAY),
      session('keep-3', NOW - 11 * DAY),
      session('stale', NOW - 12 * DAY),
    ],
    managed: ['archived-newest', 'keep-1', 'keep-2', 'keep-3', 'stale'],
    archived: ['archived-newest'],
    policy: { keep_per_workspace: 3, max_age_days: 0 },
  });
  const plan = await archived.service.runCleanup({ dryRun: true, reason: 'preview' });
  assert.deepEqual(plan.candidates.map((candidate) => candidate.session_id), ['stale']);
  assert.deepEqual(plan.archived_session_ids, []);
});

test('cleanup: default policy cleans over-retention managed sessions without waiting for age', async () => {
  const h = harness({
    sessions: [
      session('one', NOW - HOUR),
      session('two', NOW - 2 * HOUR),
      session('three', NOW - 3 * HOUR),
      session('four', NOW - 4 * HOUR),
    ],
    managed: ['one', 'two', 'three', 'four'],
  });
  const result = await h.service.runCleanup({ reason: 'test' });
  assert.deepEqual(result.policy, DEFAULT_AUTO_CLEANUP_POLICY);
  assert.deepEqual(result.candidates.map((candidate) => candidate.session_id), ['four']);
  assert.deepEqual(result.deleted_session_ids, ['four']);
});
