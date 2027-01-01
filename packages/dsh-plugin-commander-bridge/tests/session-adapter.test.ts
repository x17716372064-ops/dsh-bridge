import test, { type TestContext } from 'node:test';
import assert from 'node:assert/strict';
import {
  BridgeError,
  BridgeSessionAdapter,
  InvalidTitleError,
  MAX_TIMEOUT_SEC,
  SessionBoundError,
  SessionBusyError,
  SessionDeleteScopeMismatchError,
  SessionDeleteScopeUnverifiedError,
  SessionDeleteUnsupportedError,
  SessionNotFoundError,
  WorkspaceNotFoundError,
  extractAssistantMessageText,
  lastAssistantMessage,
  type BridgeHistoryRecordLike,
} from '../src/session-adapter.js';
import { FakeDshController } from './fake-controller.js';
import { FakeWorkspaceRegistry } from './fake-workspace-registry.js';
import { BridgeModelAdapter } from '../src/model-adapter.js';
import { ModelNotFoundError, ReasoningEffortNotSupportedError } from '../src/errors.js';
import { updateBridgeBinding } from '../src/binding-service.js';
import type { BindingStore } from '../src/config.js';

function setup(t: TestContext): {
  fake: FakeDshController;
  workspaces: FakeWorkspaceRegistry;
  adapter: BridgeSessionAdapter;
} {
  const fake = new FakeDshController();
  const workspaces = new FakeWorkspaceRegistry(fake);
  const adapter = new BridgeSessionAdapter(fake, workspaces, new BridgeModelAdapter(fake));
  t.after(() => {
    adapter.dispose();
    fake.dispose();
  });
  return { fake, workspaces, adapter };
}

function assistantRecord(seq: number, content: readonly unknown[], role = 'assistant'): BridgeHistoryRecordLike {
  return {
    type: 'event',
    event: {
      type: 'assistant/message',
      seq,
      data: { message: { role, content } },
    },
  };
}

test('adapter: listSessions maps DSH summaries to the public shape', async (t) => {
  const { fake, adapter } = setup(t);
  fake.addSession('a', { title: 'Alpha task', cwd: 'C:/alpha', updatedAt: 111 });
  fake.addSession('b', { title: null, updatedAt: 222, running: true });
  const sessions = await adapter.listSessions();
  assert.deepEqual(sessions, [
    {
      id: 'a',
      title: 'Alpha task',
      workspace: 'C:/alpha',
      status: 'idle',
      updated_at: 111,
      model: 'model-a',
      model_provider: 'main',
      reasoning_effort: null,
      current_task_preview: '',
    },
    {
      id: 'b',
      title: '',
      workspace: 'C:/workspace/sample',
      status: 'running',
      updated_at: 222,
      model: 'model-a',
      model_provider: 'main',
      reasoning_effort: null,
      current_task_preview: '',
    },
  ]);
});

test('adapter: passes through native tokenUsage totals and omits missing or invalid projections', async (t) => {
  const { fake, adapter } = setup(t);
  fake.addSession('valid', {
    cwd: 'C:/work/sample',
    tokenUsage: {
      uncachedInputTokens: 10,
      outputTokens: 20,
      cacheReadTokens: 30,
      cacheWriteTokens: 40,
    },
  });
  fake.addSession('missing', { cwd: 'C:/work/sample' });
  fake.addSession('invalid', {
    cwd: 'C:/work/sample',
    tokenUsage: {
      uncachedInputTokens: -1,
      outputTokens: 20,
      cacheReadTokens: 30,
      cacheWriteTokens: 40,
    },
  });
  let projectionReads = 0;
  const originalProjections = fake.projections.bind(fake);
  fake.projections = async (request, signal) => {
    projectionReads += 1;
    return await originalProjections(request, signal);
  };

  const sessions = await adapter.listSessions();
  assert.deepEqual(sessions.find((session) => session.id === 'valid')?.token_usage, {
    uncached_input_tokens: 10,
    output_tokens: 20,
    cache_read_tokens: 30,
    cache_write_tokens: 40,
  });
  const missing = sessions.find((session) => session.id === 'missing');
  assert.ok(missing);
  assert.equal('token_usage' in missing, false);
  const invalid = sessions.find((session) => session.id === 'invalid');
  assert.ok(invalid);
  assert.equal('token_usage' in invalid, false);
  assert.equal(projectionReads, 0, 'token usage must come only from the list summary');
});

test('adapter: creates a session inside a workspace, attaches it by workspaceId, and sets its title', async (t) => {
  const { fake, workspaces, adapter } = setup(t);
  const result = await adapter.createSession('C:/work/new', '  New Task  ');
  assert.equal(result.ok, true);
  assert.equal(result.session_id, 'created-1');
  assert.equal(result.title, 'New Task');
  assert.equal(result.workspace, 'C:\\work\\new');
  assert.equal(result.status, 'idle');

  const workspace = await workspaces.create('C:/work/new');
  assert.equal(fake.createRequests.length, 1);
  assert.equal(fake.createRequests[0]?.workspaceId, workspace.id);
  assert.deepEqual(fake.renameRequests, [{ sessionId: 'created-1', title: '  New Task  ' }]);
  assert.equal(fake.session('created-1').cwd, 'C:\\work\\new');
  assert.equal(fake.session('created-1').title, 'New Task');
});

test('adapter: createSession without a title leaves the new session title unset', async (t) => {
  const { fake, adapter } = setup(t);
  const result = await adapter.createSession('C:/work/plain');
  assert.equal(result.ok, true);
  assert.equal(result.session_id, 'created-1');
  assert.equal(result.title, '');
  assert.equal(result.workspace, 'C:\\work\\plain');
  assert.equal(fake.renameRequests.length, 0);
  assert.equal(fake.session('created-1').title, null);
  assert.equal(result.model, 'model-a');
  assert.equal(result.model_provider, 'main');
  assert.equal(result.reasoning_effort, null);
});

test('adapter: createSession reports the already-created session when its title is rejected', async (t) => {
  const { fake, adapter } = setup(t);
  await assert.rejects(
    () => adapter.createSession('C:/work/bad-title', '\u200B'),
    (error: unknown) => {
      assert.ok(error instanceof InvalidTitleError);
      assert.equal(error.code, 'INVALID_TITLE');
      assert.deepEqual(error.created, {
        session_id: 'created-1',
        workspace: 'C:\\work\\bad-title',
      });
      return true;
    },
  );
  assert.equal(fake.createRequests.length, 1);
  assert.equal(fake.session('created-1').title, null);
});

test('adapter: createSession maps an inaccessible workspace to WORKSPACE_NOT_FOUND', async (t) => {
  const { fake, workspaces, adapter } = setup(t);
  workspaces.rejectPaths.add('C:/missing');
  await assert.rejects(
    () => adapter.createSession('C:/missing', 'Never created'),
    (error: unknown) => error instanceof WorkspaceNotFoundError && error.code === 'WORKSPACE_NOT_FOUND',
  );
  assert.equal(fake.createRequests.length, 0);
});

test('adapter: extracts latest non-empty assistant text from content blocks', () => {
  const modern = assistantRecord(5, [{ type: 'text', text: 'NEW' }, { type: 'image', data: 'ignored' }, { type: 'text', text: 'LINE 2' }]);
  const older = assistantRecord(4, [{ type: 'text', text: 'OLD' }]);
  const nonAssistant = assistantRecord(6, [{ type: 'text', text: 'USER' }], 'user');
  const malformed: BridgeHistoryRecordLike = { type: 'event', event: { type: 'assistant/message', seq: 7, data: null } };
  const whitespace = assistantRecord(8, [{ type: 'text', text: '   ' }]);

  assert.equal(extractAssistantMessageText(modern), 'NEW\nLINE 2');
  assert.equal(extractAssistantMessageText(nonAssistant), '');
  assert.equal(extractAssistantMessageText(malformed), '');
  assert.equal(lastAssistantMessage([whitespace, nonAssistant, modern, older]), 'NEW\nLINE 2');
  assert.equal(lastAssistantMessage([whitespace, malformed]), '');
});

test('adapter: send then wait returns only the new turn answer after the recorded baseline', async (t) => {
  const { fake, adapter } = setup(t);
  fake.addSession('s1');
  fake.seedAssistantRecord('s1', 'OLD ANSWER');
  const baseline = fake.session('s1').cursor;

  const sent = await adapter.sendPrompt('s1', 'DO THE WORK', 'req-1');
  assert.deepEqual(sent, { ok: true, session_id: 's1', turn_id: 'req-1', status: 'running' });
  assert.equal(adapter.isBusy('s1'), true);
  assert.equal(fake.session('s1').running, true);
  const prompt = fake.promptRequests[0];
  assert.ok(prompt);
  assert.equal(prompt.requestId, 'req-1');
  assert.equal(prompt.mode, 'queue');
  assert.deepEqual(prompt.content, [{ type: 'text', text: 'DO THE WORK' }]);

  const waiting = adapter.waitForSession('s1', 2);
  await new Promise((resolve) => setTimeout(resolve, 15));
  fake.complete('s1', 'NEW ANSWER');
  const result = await waiting;
  assert.equal(result.ok, true);
  assert.equal(result.session_id, 's1');
  assert.equal(result.status, 'idle');
  assert.equal(result.completed, true);
  assert.equal(result.last_assistant_message, 'NEW ANSWER');
  assert.equal(typeof result.elapsed_sec, 'number');
  assert.ok(result.elapsed_sec >= 0);
  assert.equal(fake.waitRequests.at(-1)?.afterSeq, baseline);
  assert.equal(adapter.isBusy('s1'), false);
});

test('adapter: generates a turn_id when request_id is omitted', async (t) => {
  const { fake, adapter } = setup(t);
  fake.addSession('s1');
  const sent = await adapter.sendPrompt('s1', 'hello');
  assert.match(sent.turn_id, /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/);
  assert.equal(fake.promptRequests[0]?.requestId, sent.turn_id);
  fake.complete('s1', 'done');
  const result = await adapter.waitForSession('s1', 1);
  assert.equal(result.completed, true);
});

test('adapter: concurrent send to the same session is SESSION_BUSY', async (t) => {
  const { fake, adapter } = setup(t);
  fake.addSession('s1');
  const first = adapter.sendPrompt('s1', 'FIRST');
  const second = adapter.sendPrompt('s1', 'SECOND');
  const results = await Promise.allSettled([first, second]);
  assert.equal(results[0]?.status, 'fulfilled');
  assert.equal(results[1]?.status, 'rejected');
  if (results[1]?.status === 'rejected') {
    assert.ok(results[1].reason instanceof SessionBusyError);
    assert.equal((results[1].reason as SessionBusyError).code, 'SESSION_BUSY');
  }
  assert.equal(fake.promptRequests.length, 1);
  fake.complete('s1', 'DONE');
  assert.equal((await adapter.waitForSession('s1', 1)).completed, true);
});

test('adapter: a session that is already running rejects send and releases the reservation', async (t) => {
  const { fake, adapter } = setup(t);
  fake.addSession('busy', { running: true });
  await assert.rejects(
    () => adapter.sendPrompt('busy', 'nope'),
    (error: unknown) => error instanceof SessionBusyError && error.code === 'SESSION_BUSY',
  );
  assert.equal(adapter.isBusy('busy'), false);
  assert.equal(fake.promptRequests.length, 0);
});

test('adapter: missing sessions map DSH session/not-found to SESSION_NOT_FOUND', async (t) => {
  const { adapter } = setup(t);
  await assert.rejects(
    () => adapter.sendPrompt('missing', 'nope'),
    (error: unknown) => error instanceof SessionNotFoundError && error.code === 'SESSION_NOT_FOUND',
  );
  assert.equal(adapter.isBusy('missing'), false);
  await assert.rejects(
    () => adapter.waitForSession('missing', 1),
    (error: unknown) => error instanceof SessionNotFoundError && error.code === 'SESSION_NOT_FOUND',
  );
});

test('adapter: timeout returns running/timed_out and keeps the session locked until completion', async (t) => {
  const { fake, adapter } = setup(t);
  fake.addSession('s1');
  await adapter.sendPrompt('s1', 'FIRST');
  await assert.rejects(
    () => adapter.sendPrompt('s1', 'SECOND'),
    (error: unknown) => error instanceof SessionBusyError,
  );

  const timedOut = await adapter.waitForSession('s1', 0.05);
  assert.equal(timedOut.ok, true);
  assert.equal(timedOut.session_id, 's1');
  assert.equal(timedOut.status, 'running');
  assert.equal(timedOut.completed, false);
  assert.equal(timedOut.timed_out, true);
  assert.equal(adapter.isBusy('s1'), true);
  await assert.rejects(
    () => adapter.sendPrompt('s1', 'THIRD'),
    (error: unknown) => error instanceof SessionBusyError,
  );

  fake.complete('s1', 'DONE');
  const finished = await adapter.waitForSession('s1', 1);
  assert.equal(finished.completed, true);
  assert.equal(finished.last_assistant_message, 'DONE');
  assert.equal(adapter.isBusy('s1'), false);

  const next = await adapter.sendPrompt('s1', 'FOURTH');
  assert.equal(next.status, 'running');
  assert.equal(fake.promptRequests.length, 2);
});

test('adapter: input-required is reported without pretending completion', async (t) => {
  const { fake, adapter } = setup(t);
  fake.addSession('s1');
  await adapter.sendPrompt('s1', 'NEEDS APPROVAL');
  fake.markInputRequired('s1', ['approval']);
  const blocked = await adapter.waitForSession('s1', 2);
  assert.equal(blocked.ok, true);
  assert.equal(blocked.status, 'running');
  assert.equal(blocked.completed, false);
  assert.equal(blocked.timed_out, false);
  assert.equal(blocked.input_required, true);
  assert.deepEqual(blocked.pending_input, ['approval']);
  assert.equal(adapter.isBusy('s1'), true);

  fake.clearPendingInput('s1');
  fake.complete('s1', 'APPROVED AND DONE');
  const finished = await adapter.waitForSession('s1', 1);
  assert.equal(finished.completed, true);
  assert.equal(finished.last_assistant_message, 'APPROVED AND DONE');
  assert.equal(adapter.isBusy('s1'), false);
});

test('adapter: waits for a just-enqueued prompt that is still in maintenance (idle before running)', async (t) => {
  const { fake, adapter } = setup(t);
  fake.addSession('slow', { startDelayMs: 30 });
  await adapter.sendPrompt('slow', 'WAKE UP');
  // The fake has not flipped to running yet, so the first wait sees idle with
  // no records. observeState must wake the adapter when the turn starts.
  const completion = new Promise<void>((resolve) => setTimeout(resolve, 120));
  void completion.then(() => fake.complete('slow', 'AFTER MAINTENANCE'));
  const result = await adapter.waitForSession('slow', 2);
  assert.equal(result.completed, true);
  assert.equal(result.status, 'idle');
  assert.equal(result.last_assistant_message, 'AFTER MAINTENANCE');
  assert.equal(adapter.isBusy('slow'), false);
});

test('adapter: detects a turn/end after baseline even when no assistant records are returned', async (t) => {
  const { fake, adapter } = setup(t);
  fake.addSession('empty', { completeOnPromptWithEmptyTurn: true });
  await adapter.sendPrompt('empty', 'SILENT TURN');
  const result = await adapter.waitForSession('empty', 2);
  assert.equal(result.completed, true);
  assert.equal(result.status, 'idle');
  assert.equal(result.last_assistant_message, '');
  assert.equal(adapter.isBusy('empty'), false);
  assert.ok(fake.session('empty').events.some((record) => record.event.type === 'turn/end'));
});

test('adapter: aborting a wait stops it without releasing any lock or hanging', async (t) => {
  const { fake, adapter } = setup(t);
  fake.addSession('running', { running: true });
  const controller = new AbortController();
  const pending = adapter.waitForSession('running', 10, controller.signal);
  const abortTimer = setTimeout(() => controller.abort(), 20);
  try {
    await assert.rejects(
      pending,
      (error: unknown) => error instanceof Error && error.name === 'AbortError',
    );
  } finally {
    clearTimeout(abortTimer);
  }
});

test('adapter: rejects invalid timeout_sec values', async (t) => {
  const { fake, adapter } = setup(t);
  fake.addSession('s1');
  await assert.rejects(() => adapter.waitForSession('s1', 0), RangeError);
  await assert.rejects(() => adapter.waitForSession('s1', -1), RangeError);
  await assert.rejects(() => adapter.waitForSession('s1', MAX_TIMEOUT_SEC + 1), RangeError);
  await assert.rejects(() => adapter.waitForSession('s1', Number.NaN), RangeError);
});

test('adapter: listSessions reports selected model, reasoning effort, and newest human task preview', async (t) => {
  const { fake, adapter } = setup(t);
  const model = { provider: 'main', model: 'model-a', reasoningEffort: 'low' } as const;
  fake.addSession('s', { model });
  fake.seedUserMessage('s', '  first   task  \nsecond line');
  fake.seedUserMessage('s', 'synthetic prompt', 'automation');

  const [listed] = await adapter.listSessions();
  assert.equal(listed?.model, 'model-a');
  assert.equal(listed?.model_provider, 'main');
  assert.equal(listed?.reasoning_effort, 'low');
  assert.equal(listed?.current_task_preview, 'first task');
});

test('adapter: listSessions pages backwards through chronological events for a human task', async (t) => {
  const { fake, adapter } = setup(t);
  fake.addSession('s');
  fake.seedUserMessage('s', 'older human task');
  for (let index = 0; index < 101; index += 1) {
    fake.seedUserMessage('s', `synthetic ${index}`, 'automation');
  }

  const [listed] = await adapter.listSessions();
  assert.equal(listed?.current_task_preview, 'older human task');
});

test('adapter: task preview is single-line and safely truncated', async (t) => {
  const { fake, adapter } = setup(t);
  fake.addSession('s');
  fake.seedUserMessage('s', `${'x'.repeat(130)}\nsecond line`);

  const [listed] = await adapter.listSessions();
  assert.equal(listed?.current_task_preview, `${'x'.repeat(119)}…`);
});

test('adapter: listSessions falls back to exact projections when the summary omits modelSelection', async (t) => {
  const { fake, adapter } = setup(t);
  fake.addSession('s', { model: { provider: 'alt', model: 'model-c', reasoningEffort: 'high' } });
  const originalList = fake.list.bind(fake);
  fake.list = async (request, signal) => {
    const page = await originalList(request, signal);
    return {
      items: page.items.map((item) => ({
        ...item,
        projections: { values: { title: item.projections?.values?.title } },
      })),
    };
  };

  const [listed] = await adapter.listSessions();
  assert.equal(listed?.model, 'model-c');
  assert.equal(listed?.model_provider, 'alt');
  assert.equal(listed?.reasoning_effort, 'high');
});

test('adapter: setSessionModel switches an idle session and validates catalog membership', async (t) => {
  const { fake, adapter } = setup(t);
  fake.addSession('s');
  const changed = await adapter.setSessionModel('s', { model: 'model-a', reasoning_effort: 'low' });
  assert.deepEqual(changed, {
    ok: true,
    session_id: 's',
    model: 'model-a',
    model_provider: 'main',
    reasoning_effort: 'low',
  });
  assert.deepEqual(fake.selectModelRequests, [
    { sessionId: 's', provider: 'main', model: 'model-a', reasoningEffort: 'low' },
  ]);

  await assert.rejects(
    () => adapter.setSessionModel('s', { model: 'does-not-exist' }),
    (error: unknown) => error instanceof ModelNotFoundError && error.code === 'MODEL_NOT_FOUND',
  );
  await assert.rejects(
    () => adapter.setSessionModel('s', { model: 'model-a', reasoning_effort: 'impossible' }),
    (error: unknown) =>
      error instanceof ReasoningEffortNotSupportedError && error.code === 'REASONING_EFFORT_NOT_SUPPORTED',
  );
  assert.equal(fake.selectModelRequests.length, 1);
});

test('adapter: setSessionModel refuses a running session before touching the catalog', async (t) => {
  const { fake, adapter } = setup(t);
  fake.addSession('busy', { running: true });
  await assert.rejects(
    () => adapter.setSessionModel('busy', { model: 'model-a' }),
    (error: unknown) => error instanceof SessionBusyError && error.code === 'SESSION_BUSY',
  );
  assert.equal(fake.selectModelRequests.length, 0);
});

test('adapter: createSession applies a validated model and rejects an unknown one before creating', async (t) => {
  const { fake, adapter } = setup(t);
  const created = await adapter.createSession('C:/work/model', 'Model task', {
    model: 'model-a',
    reasoning_effort: 'low',
  });
  assert.equal(created.model, 'model-a');
  assert.equal(created.model_provider, 'main');
  assert.equal(created.reasoning_effort, 'low');
  assert.deepEqual(fake.selectModelRequests, [
    { sessionId: 'created-1', provider: 'main', model: 'model-a', reasoningEffort: 'low' },
  ]);

  await assert.rejects(
    () => adapter.createSession('C:/work/model', 'Should not exist', { model: 'invented-model' }),
    (error: unknown) => error instanceof ModelNotFoundError && error.code === 'MODEL_NOT_FOUND',
  );
  assert.equal(fake.createRequests.length, 1);
});

test('adapter: a model switch in flight reserves the session against concurrent prompts', async (t) => {
  const { fake, adapter } = setup(t);
  fake.addSession('s');
  const originalSelect = fake.selectModel.bind(fake);
  let releaseSelect = (): void => {};
  let markStarted = (): void => {};
  const gate = new Promise<void>((resolve) => {
    releaseSelect = resolve;
  });
  const started = new Promise<void>((resolve) => {
    markStarted = resolve;
  });
  fake.selectModel = async (request) => {
    markStarted();
    await gate;
    return await originalSelect(request);
  };

  const pending = adapter.setSessionModel('s', { model: 'model-b' });
  await started;
  await assert.rejects(
    () => adapter.sendPrompt('s', 'must not race the switch'),
    (error: unknown) => error instanceof SessionBusyError && error.code === 'SESSION_BUSY',
  );
  releaseSelect();
  const result = await pending;
  assert.equal(result.model, 'model-b');
  assert.equal(fake.promptRequests.length, 0);
});

test('adapter: deleteSession removes an idle session through the native workspace delete', async (t) => {
  const { fake, adapter } = setup(t);
  fake.addSession('trash');
  const result = await adapter.deleteSession('trash');
  assert.deepEqual(result, {
    ok: true,
    session_id: 'trash',
    deleted_session_ids: ['trash'],
    cascade_scope_verified: true,
  });
  assert.equal(fake.sessions.has('trash'), false);
});

test('adapter: deleteSession refuses a cascade scope with an unmanaged, bound, or running child', async (t) => {
  const { fake, workspaces, adapter } = setup(t);
  fake.addSession('parent');
  fake.addSession('child');
  workspaces.deleteScopes.set('parent', ['parent', 'child']);

  const managed = new Set(['parent']);
  await assert.rejects(
    () =>
      adapter.deleteSession('parent', (scopeId) => {
        if (!managed.has(scopeId)) throw new SessionBoundError(scopeId);
      }),
    (error: unknown) => error instanceof SessionBoundError && error.sessionId === 'child',
  );
  assert.equal(fake.sessions.has('parent'), true);
  assert.equal(fake.sessions.has('child'), true);

  managed.add('child');
  const bound = 'child';
  await assert.rejects(
    () =>
      adapter.deleteSession('parent', (scopeId) => {
        if (!managed.has(scopeId) || scopeId === bound) throw new SessionBoundError(scopeId);
      }),
    (error: unknown) => error instanceof SessionBoundError && error.sessionId === 'child',
  );
  assert.equal(fake.sessions.has('parent'), true);
  assert.equal(fake.sessions.has('child'), true);

  fake.session('child').running = true;
  await assert.rejects(
    () => adapter.deleteSession('parent'),
    (error: unknown) => error instanceof SessionBusyError && error.sessionId === 'child',
  );
  assert.equal(fake.sessions.has('parent'), true);
  assert.equal(fake.sessions.has('child'), true);
});

test('adapter: deleteSession allows a verified managed cascade and reports unverified scopes honestly', async (t) => {
  const { fake, workspaces, adapter } = setup(t);
  fake.addSession('parent');
  fake.addSession('child');
  workspaces.deleteScopes.set('parent', ['parent', 'child']);
  const checked: string[] = [];
  const result = await adapter.deleteSession('parent', (scopeId) => {
    checked.push(scopeId);
  });
  assert.deepEqual(result, {
    ok: true,
    session_id: 'parent',
    deleted_session_ids: ['parent', 'child'],
    cascade_scope_verified: true,
  });
  assert.deepEqual(checked, ['child', 'parent', 'child']);
  assert.equal(fake.sessions.has('parent'), false);
  assert.equal(fake.sessions.has('child'), false);

  Object.defineProperty(workspaces, 'getDeleteScope', { value: undefined, configurable: true });
  fake.addSession('legacy');
  const legacy = await adapter.deleteSession('legacy');
  assert.equal(legacy.cascade_scope_verified, false);
  assert.deepEqual(legacy.deleted_session_ids, ['legacy']);
});

test('adapter: deleteSession rejects running, missing, bound, and unsupported deletions without removing sessions', async (t) => {
  const { fake, workspaces, adapter } = setup(t);
  fake.addSession('busy', { running: true });
  await assert.rejects(
    () => adapter.deleteSession('busy'),
    (error: unknown) => error instanceof SessionBusyError && error.code === 'SESSION_BUSY',
  );
  assert.equal(fake.sessions.has('busy'), true);

  await assert.rejects(
    () => adapter.deleteSession('missing'),
    (error: unknown) => error instanceof SessionNotFoundError && error.code === 'SESSION_NOT_FOUND',
  );

  fake.addSession('bound');
  await assert.rejects(
    () => adapter.deleteSession('bound', () => {
      throw new SessionBoundError('bound');
    }),
    (error: unknown) => error instanceof SessionBoundError && error.code === 'SESSION_BOUND',
  );
  assert.equal(fake.sessions.has('bound'), true);

  fake.addSession('no-native-delete');
  Object.defineProperty(workspaces, 'deleteSession', { value: undefined, configurable: true });
  await assert.rejects(
    () => adapter.deleteSession('no-native-delete'),
    (error: unknown) =>
      error instanceof SessionDeleteUnsupportedError && error.code === 'SESSION_DELETE_UNSUPPORTED',
  );
  assert.equal(fake.sessions.has('no-native-delete'), true);
});

test('adapter: deleteSession maps native errors and refuses an unconfirmed deletion', async (t) => {
  const { fake, workspaces, adapter } = setup(t);
  fake.addSession('s');
  workspaces.deleteSession = async () => {
    const error = new Error('Session deletion is disabled') as Error & { name: string };
    error.name = 'WorkspaceSessionDeleteUnsupportedError';
    throw error;
  };
  await assert.rejects(
    () => adapter.deleteSession('s'),
    (error: unknown) =>
      error instanceof SessionDeleteUnsupportedError && error.code === 'SESSION_DELETE_UNSUPPORTED',
  );

  workspaces.deleteSession = async () => [];
  await assert.rejects(
    () => adapter.deleteSession('s'),
    (error: unknown) => {
      assert.ok(error instanceof SessionDeleteScopeMismatchError);
      assert.deepEqual(error.expectedSessionIds, ['s']);
      assert.deepEqual(error.deletedSessionIds, []);
      assert.deepEqual(error.unexpectedSessionIds, []);
      assert.deepEqual(error.missingSessionIds, ['s']);
      return true;
    },
  );
  assert.equal(fake.sessions.has('s'), true);

  workspaces.deleteSession = async () => ['other'];
  await assert.rejects(
    () => adapter.deleteSession('s'),
    (error: unknown) => {
      assert.ok(error instanceof SessionDeleteScopeMismatchError);
      assert.deepEqual(error.expectedSessionIds, ['s']);
      assert.deepEqual(error.deletedSessionIds, ['other']);
      assert.deepEqual(error.unexpectedSessionIds, ['other']);
      assert.deepEqual(error.missingSessionIds, ['s']);
      return true;
    },
  );

  workspaces.deleteSession = (async () => ({ invalid: true })) as unknown as typeof workspaces.deleteSession;
  await assert.rejects(
    () => adapter.deleteSession('s'),
    (error: unknown) => error instanceof BridgeError && error.code === 'SESSION_DELETE_FAILED',
  );
});

test('adapter: listCleanupMetadata reads only the list summary and never model projections or history', async (t) => {
  const { fake, adapter } = setup(t);
  fake.addSession('a', { title: 'Alpha task', cwd: 'C:/alpha', updatedAt: 111 });
  fake.addSession('b', { title: null, cwd: 'C:/beta', updatedAt: 222, running: true });
  fake.projections = async () => {
    throw new Error('projections must not be read while listing cleanup metadata');
  };
  fake.events = async () => {
    throw new Error('history events must not be read while listing cleanup metadata');
  };
  const fullListCalls: number[] = [];
  adapter.listSessions = async () => {
    fullListCalls.push(1);
    return [];
  };

  const metadata = await adapter.listCleanupMetadata();
  assert.deepEqual(metadata, [
    { id: 'a', title: 'Alpha task', workspace: 'C:/alpha', status: 'idle', updated_at: 111 },
    { id: 'b', title: '', workspace: 'C:/beta', status: 'running', updated_at: 222 },
  ]);
  assert.deepEqual(Object.keys(metadata[0] ?? {}).sort(), [
    'id',
    'status',
    'title',
    'updated_at',
    'workspace',
  ]);
  assert.deepEqual(fullListCalls, []);
});

test('adapter: deleteSession refuses an unverified cascade scope when verification is required', async (t) => {
  const { fake, workspaces, adapter } = setup(t);
  fake.addSession('legacy');
  Object.defineProperty(workspaces, 'getDeleteScope', { value: undefined, configurable: true });

  await assert.rejects(
    () => adapter.deleteSession('legacy', undefined, { requireVerifiedScope: true }),
    (error: unknown) =>
      error instanceof SessionDeleteScopeUnverifiedError &&
      error.code === 'CASCADE_SCOPE_UNVERIFIED',
  );
  assert.equal(fake.sessions.has('legacy'), true);

  // The default single-session/manual path remains backward compatible.
  const result = await adapter.deleteSession('legacy');
  assert.equal(result.cascade_scope_verified, false);
  assert.deepEqual(result.deleted_session_ids, ['legacy']);
  assert.equal(fake.sessions.has('legacy'), false);
});

test('adapter: deleteSession reports a native delete scope mismatch (extra or missing ids) and exposes actual deletions', async (t) => {
  const { fake, workspaces, adapter } = setup(t);
  fake.addSession('parent');
  fake.addSession('child');
  fake.addSession('intruder');
  workspaces.deleteScopes.set('parent', ['parent', 'child']);
  const nativeDelete = workspaces.deleteSession.bind(workspaces);
  workspaces.deleteSession = async (sessionId: string) => {
    const deleted = await nativeDelete(sessionId);
    fake.sessions.delete('intruder');
    return [...deleted, 'intruder'];
  };

  await assert.rejects(
    () => adapter.deleteSession('parent'),
    (error: unknown) => {
      assert.ok(error instanceof SessionDeleteScopeMismatchError);
      assert.equal(error.code, 'CASCADE_SCOPE_MISMATCH');
      assert.deepEqual(error.expectedSessionIds, ['parent', 'child']);
      assert.deepEqual(error.deletedSessionIds, ['parent', 'child', 'intruder']);
      assert.deepEqual(error.unexpectedSessionIds, ['intruder']);
      assert.deepEqual(error.missingSessionIds, []);
      return true;
    },
  );
  assert.equal(fake.sessions.has('parent'), false);
  assert.equal(fake.sessions.has('child'), false);
  assert.equal(fake.sessions.has('intruder'), false);

  fake.addSession('parent2');
  fake.addSession('child2');
  workspaces.deleteScopes.set('parent2', ['parent2', 'child2']);
  workspaces.deleteSession = async () => ['parent2'];
  await assert.rejects(
    () => adapter.deleteSession('parent2'),
    (error: unknown) => {
      assert.ok(error instanceof SessionDeleteScopeMismatchError);
      assert.deepEqual(error.expectedSessionIds, ['parent2', 'child2']);
      assert.deepEqual(error.deletedSessionIds, ['parent2']);
      assert.deepEqual(error.unexpectedSessionIds, []);
      assert.deepEqual(error.missingSessionIds, ['child2']);
      return true;
    },
  );
});

test('adapter: a paused native delete reserves the whole cascade scope against binding updates', async (t) => {
  const { fake, workspaces, adapter } = setup(t);
  fake.addSession('parent');
  fake.addSession('child');
  workspaces.deleteScopes.set('parent', ['parent', 'child']);
  let releaseNative: (() => void) | undefined;
  let nativeStarted: (() => void) | undefined;
  const nativeGate = new Promise<void>((resolve) => {
    releaseNative = resolve;
  });
  const started = new Promise<void>((resolve) => {
    nativeStarted = resolve;
  });
  const nativeDelete = workspaces.deleteSession.bind(workspaces);
  workspaces.deleteSession = async (sessionId: string) => {
    nativeStarted?.();
    await nativeGate;
    return nativeDelete(sessionId);
  };

  let settled = false;
  const pending = adapter.deleteSession('parent').then((result) => {
    settled = true;
    return result;
  });
  await started;

  const binding: BindingStore = {
    get: () => ({ default_workspace: null, default_session_id: null }),
    update: (patch) => ({
      default_workspace: patch.default_workspace ?? null,
      default_session_id: patch.default_session_id ?? null,
    }),
  };
  await assert.rejects(
    () => updateBridgeBinding(adapter, binding, { session_id: 'child' }),
    (error: unknown) =>
      error instanceof SessionBusyError &&
      error.code === 'SESSION_BUSY' &&
      error.sessionId === 'child',
  );
  assert.equal(settled, false);
  assert.equal(adapter.isDeleting('child'), true);

  releaseNative?.();
  const result = await pending;
  assert.deepEqual(result.deleted_session_ids, ['parent', 'child']);
  assert.equal(adapter.isDeleting('parent'), false);
  assert.equal(adapter.isDeleting('child'), false);
});
