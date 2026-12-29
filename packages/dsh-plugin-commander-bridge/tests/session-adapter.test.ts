import test, { type TestContext } from 'node:test';
import assert from 'node:assert/strict';
import {
  BridgeSessionAdapter,
  InvalidTitleError,
  MAX_TIMEOUT_SEC,
  SessionBusyError,
  SessionNotFoundError,
  WorkspaceNotFoundError,
  extractAssistantMessageText,
  lastAssistantMessage,
  type BridgeHistoryRecordLike,
} from '../src/session-adapter.js';
import { FakeDshController } from './fake-controller.js';
import { FakeWorkspaceRegistry } from './fake-workspace-registry.js';

function setup(t: TestContext): {
  fake: FakeDshController;
  workspaces: FakeWorkspaceRegistry;
  adapter: BridgeSessionAdapter;
} {
  const fake = new FakeDshController();
  const workspaces = new FakeWorkspaceRegistry(fake);
  const adapter = new BridgeSessionAdapter(fake, workspaces);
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
    { id: 'a', title: 'Alpha task', workspace: 'C:/alpha', status: 'idle', updated_at: 111 },
    { id: 'b', title: '', workspace: 'C:/workspace/sample', status: 'running', updated_at: 222 },
  ]);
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
