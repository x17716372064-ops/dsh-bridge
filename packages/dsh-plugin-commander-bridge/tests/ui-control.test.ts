import test, { type TestContext } from 'node:test';
import assert from 'node:assert/strict';
import type { BindingStore, BridgeBinding } from '../src/config.js';
import { InvalidRequestError } from '../src/errors.js';
import { BridgeModelAdapter } from '../src/model-adapter.js';
import { BridgeSessionAdapter, SessionBoundError, SessionBusyError } from '../src/session-adapter.js';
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
    version: '0.4.0',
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
  assert.deepEqual(result, { ok: true, session_id: 'idle', deleted_session_ids: ['idle'] });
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
