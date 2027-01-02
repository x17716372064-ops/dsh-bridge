import test, { type TestContext } from 'node:test';
import assert from 'node:assert/strict';
import { request as httpRequest, type IncomingHttpHeaders, type OutgoingHttpHeaders } from 'node:http';
import { mkdtempSync, readFileSync, rmSync, writeFileSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { BridgeServer } from '../src/server.js';
import { BridgeSessionAdapter } from '../src/session-adapter.js';
import { BridgeModelAdapter } from '../src/model-adapter.js';
import { FileAutoCleanupStore, FileBindingStore, FileDefaultModelStore } from '../src/config.js';
import { BridgeSessionCleanupService } from '../src/session-cleanup.js';
import { FakeDshController } from './fake-controller.js';
import { FakeWorkspaceRegistry } from './fake-workspace-registry.js';

const TOKEN = 'c'.repeat(64);

interface TestResponse {
  readonly status: number;
  readonly headers: IncomingHttpHeaders;
  readonly raw: string;
  readonly body: Record<string, unknown>;
}

interface RawRequestOptions {
  readonly method?: string;
  readonly headers?: OutgoingHttpHeaders;
  readonly body?: string;
}

async function rawRequest(port: number, path: string, options: RawRequestOptions = {}): Promise<TestResponse> {
  return await new Promise<TestResponse>((resolve, reject) => {
    const request = httpRequest(
      { host: '127.0.0.1', port, path, method: options.method ?? 'GET', headers: options.headers },
      (response) => {
        const chunks: Buffer[] = [];
        response.on('data', (chunk: Buffer) => chunks.push(chunk));
        response.on('end', () => {
          const raw = Buffer.concat(chunks).toString('utf8');
          let body: Record<string, unknown> = {};
          if (raw !== '') {
            try {
              const parsed: unknown = JSON.parse(raw);
              if (typeof parsed === 'object' && parsed !== null && !Array.isArray(parsed)) {
                body = parsed as Record<string, unknown>;
              }
            } catch {
              // Keep body empty; tests can inspect raw.
            }
          }
          resolve({ status: response.statusCode ?? 0, headers: response.headers, raw, body });
        });
      },
    );
    request.on('error', reject);
    if (options.body !== undefined) request.write(options.body);
    request.end();
  });
}

interface ApiOptions {
  readonly body?: unknown;
  readonly token?: string | null;
  readonly headers?: OutgoingHttpHeaders;
}

async function api(port: number, method: string, path: string, options: ApiOptions = {}): Promise<TestResponse> {
  const headers: OutgoingHttpHeaders = { ...(options.headers ?? {}) };
  if (options.token !== null) headers.Authorization = `Bearer ${options.token ?? TOKEN}`;
  let body: string | undefined;
  if (options.body !== undefined) {
    body = typeof options.body === 'string' ? options.body : JSON.stringify(options.body);
    const hasContentType = Object.keys(headers).some((key) => key.toLowerCase() === 'content-type');
    if (!hasContentType) headers['Content-Type'] = 'application/json';
  }
  return await rawRequest(port, path, { method, headers, body });
}

interface StartedServer {
  readonly adapter: BridgeSessionAdapter;
  readonly server: BridgeServer;
  readonly port: number;
  readonly fake: FakeDshController;
  readonly workspaces: FakeWorkspaceRegistry;
  readonly bindingStore: FileBindingStore;
  readonly defaultModelStore: FileDefaultModelStore;
  readonly configPath: string;
  readonly cleanupStore: FileAutoCleanupStore | undefined;
  readonly cleanupService: BridgeSessionCleanupService | undefined;
}

async function startServer(
  t: TestContext,
  fake: FakeDshController,
  options: { readonly token?: string; readonly maxBodyBytes?: number; readonly withCleanup?: boolean } = {},
): Promise<StartedServer> {
  const workspaces = new FakeWorkspaceRegistry(fake);
  const adapter = new BridgeSessionAdapter(fake, workspaces, new BridgeModelAdapter(fake));
  const directory = mkdtempSync(join(tmpdir(), 'dsh-bridge-server-'));
  const configPath = join(directory, 'commander-bridge.json');
  writeFileSync(
    configPath,
    JSON.stringify({ host: '127.0.0.1', port: 17890, token: TOKEN }),
    'utf8',
  );
  const bindingStore = new FileBindingStore({ configPath });
  const defaultModelStore = new FileDefaultModelStore({ configPath });
  const cleanupStore = options.withCleanup === true ? new FileAutoCleanupStore({ configPath }) : undefined;
  const cleanupService =
    cleanupStore === undefined
      ? undefined
      : new BridgeSessionCleanupService({ adapter, bindingStore, cleanupStore });
  const server = new BridgeServer({
    port: 0,
    token: options.token ?? TOKEN,
    adapter,
    bindingStore,
    defaultModelStore,
    maxBodyBytes: options.maxBodyBytes,
    ...(cleanupStore === undefined ? {} : { cleanupStore }),
    ...(cleanupService === undefined ? {} : { cleanupService }),
  });
  const { port } = await server.start();
  t.after(async () => {
    cleanupService?.dispose();
    await server.stop();
    adapter.dispose();
    fake.dispose();
    rmSync(directory, { recursive: true, force: true });
  });
  return { adapter, server, port, fake, workspaces, bindingStore, defaultModelStore, configPath, cleanupStore, cleanupService };
}

test('server: every endpoint requires a Bearer token and never echoes it', async (t) => {
  const fake = new FakeDshController();
  const { port } = await startServer(t, fake);

  const missing = await api(port, 'GET', '/health', { token: null });
  assert.equal(missing.status, 401);
  assert.equal(missing.body.error, 'UNAUTHORIZED');
  assert.equal(missing.headers['www-authenticate'], 'Bearer');
  assert.equal(missing.raw.includes(TOKEN), false);

  const wrong = await api(port, 'GET', '/sessions', { token: 'd'.repeat(64) });
  assert.equal(wrong.status, 401);

  const queryToken = await rawRequest(port, `/health?token=${TOKEN}`);
  assert.equal(queryToken.status, 401);

  const ok = await api(port, 'GET', '/health');
  assert.equal(ok.status, 200);
  assert.equal(ok.body.ok, true);
  assert.equal(typeof ok.body.version, 'string');
  assert.equal(typeof ok.body.pid, 'number');
  assert.equal(typeof ok.body.uptime_sec, 'number');
  assert.equal(ok.raw.includes(TOKEN), false);
  assert.equal(ok.headers['access-control-allow-origin'], undefined);
});

test('server: rejects Origin headers and non-loopback Host headers with 403', async (t) => {
  const fake = new FakeDshController();
  const { port } = await startServer(t, fake);

  const withOrigin = await api(port, 'GET', '/health', { headers: { Origin: 'http://evil.example' } });
  assert.equal(withOrigin.status, 403);
  assert.equal(withOrigin.body.error, 'FORBIDDEN');

  const originWithoutAuth = await api(port, 'GET', '/health', {
    token: null,
    headers: { Origin: 'http://evil.example' },
  });
  assert.equal(originWithoutAuth.status, 403);

  const evilHost = await api(port, 'GET', '/health', { headers: { Host: `evil.example:${port}` } });
  assert.equal(evilHost.status, 403);

  const wrongPort = await api(port, 'GET', '/health', { headers: { Host: `127.0.0.1:${port + 1}` } });
  assert.equal(wrongPort.status, 403);

  const localhost = await api(port, 'GET', '/health', { headers: { Host: `localhost:${port}` } });
  assert.equal(localhost.status, 200);
});

test('server: GET /sessions lists id, title, workspace, status, updated_at', async (t) => {
  const fake = new FakeDshController();
  fake.addSession('idle', { title: 'Idle task', cwd: 'C:/work/one', updatedAt: 123 });
  fake.addSession('busy', { title: null, updatedAt: 456, running: true });
  const { port } = await startServer(t, fake);

  const response = await api(port, 'GET', '/sessions');
  assert.equal(response.status, 200);
  assert.equal(response.body.ok, true);
  assert.deepEqual(response.body.sessions, [
    {
      id: 'idle',
      title: 'Idle task',
      workspace: 'C:/work/one',
      status: 'idle',
      updated_at: 123,
      model: 'model-a',
      model_provider: 'main',
      reasoning_effort: null,
      current_task_preview: '',
    },
    {
      id: 'busy',
      title: '',
      workspace: 'C:/workspace/sample',
      status: 'running',
      updated_at: 456,
      model: 'model-a',
      model_provider: 'main',
      reasoning_effort: null,
      current_task_preview: '',
    },
  ]);
  assert.equal(response.raw.includes(TOKEN), false);
});

test('server: GET /workspaces aggregates projects with normalized Windows paths and filters sessions', async (t) => {
  const fake = new FakeDshController();
  fake.addSession('a', { cwd: 'C:/work/one', updatedAt: 100 });
  fake.addSession('b', { cwd: 'c:\\work\\one\\', updatedAt: 300, running: true });
  fake.addSession('c', { cwd: 'C:\\work\\two', updatedAt: 200 });
  fake.addSession('no-project', { cwd: '', updatedAt: 999 });
  const { port } = await startServer(t, fake);

  const workspaces = await api(port, 'GET', '/workspaces');
  assert.equal(workspaces.status, 200);
  assert.deepEqual(workspaces.body, {
    ok: true,
    workspaces: [
      {
        path: 'C:\\work\\one',
        name: 'one',
        session_count: 2,
        running_count: 1,
        last_updated_at: 300,
      },
      {
        path: 'C:\\work\\two',
        name: 'two',
        session_count: 1,
        running_count: 0,
        last_updated_at: 200,
      },
    ],
  });

  const filtered = await api(port, 'GET', `/sessions?workspace=${encodeURIComponent('c:/work/ONE/')}`);
  assert.equal(filtered.status, 200);
  assert.deepEqual((filtered.body.sessions as { id: string }[]).map((session) => session.id), ['a', 'b']);

  const all = await api(port, 'GET', '/sessions');
  assert.equal((all.body.sessions as unknown[]).length, 4);
  const blank = await api(port, 'GET', '/sessions?workspace=');
  assert.equal(blank.status, 400);
  assert.equal(blank.body.error, 'INVALID_REQUEST');

  const badWorkspaceMethod = await api(port, 'POST', '/workspaces');
  assert.equal(badWorkspaceMethod.status, 405);
  assert.equal(badWorkspaceMethod.headers.allow, 'GET');
});

test('server: POST /sessions creates a named session in the chosen project', async (t) => {
  const fake = new FakeDshController();
  const { port, workspaces } = await startServer(t, fake);

  const created = await api(port, 'POST', '/sessions', {
    body: { workspace: 'C:/work/new', title: '  Planned work  ' },
  });
  assert.equal(created.status, 200);
  const sessionId = created.body.session_id;
  assert.equal(typeof sessionId, 'string');
  assert.equal(created.body.ok, true);
  assert.equal(created.body.title, 'Planned work');
  assert.equal(created.body.workspace, 'C:\\work\\new');
  assert.equal(created.body.status, 'idle');
  assert.equal(fake.createRequests.length, 1);

  const workspace = await workspaces.create('C:/work/new');
  assert.equal(fake.createRequests[0]?.workspaceId, workspace.id);
  assert.deepEqual(fake.renameRequests, [
    { sessionId: typeof sessionId === 'string' ? sessionId : '', title: '  Planned work  ' },
  ]);

  const listed = await api(port, 'GET', `/sessions?workspace=${encodeURIComponent('c:/WORK/new')}`);
  assert.equal(listed.status, 200);
  assert.deepEqual(
    (listed.body.sessions as { id: string; title: string; status: string }[]).map((session) => ({
      id: session.id,
      title: session.title,
      status: session.status,
    })),
    [{ id: sessionId, title: 'Planned work', status: 'idle' }],
  );

  const untitled = await api(port, 'POST', '/sessions', { body: { workspace: 'C:/work/plain' } });
  assert.equal(untitled.status, 200);
  assert.equal(untitled.body.title, '');
  assert.equal(fake.renameRequests.length, 1);

  workspaces.rejectPaths.add('C:/work/missing');
  const missing = await api(port, 'POST', '/sessions', { body: { workspace: 'C:/work/missing' } });
  assert.equal(missing.status, 404);
  assert.equal(missing.body.error, 'WORKSPACE_NOT_FOUND');

  for (const body of [
    {},
    { workspace: '   ' },
    { workspace: 42 },
    { workspace: 'C:/work/new', title: '' },
    { workspace: 'C:/work/new', title: '   ' },
    { workspace: 'C:/work/new', title: 7 },
    ['not', 'an', 'object'],
  ]) {
    const response = await api(port, 'POST', '/sessions', { body });
    assert.equal(response.status, 400, JSON.stringify(body));
    assert.equal(response.body.error, 'INVALID_REQUEST', JSON.stringify(body));
  }

  const badMethod = await api(port, 'PUT', '/sessions');
  assert.equal(badMethod.status, 405);
  assert.equal(badMethod.headers.allow, 'GET, POST');
});

test('server: POST /sessions reports the created session when DSH rejects its title', async (t) => {
  const fake = new FakeDshController();
  const { port } = await startServer(t, fake);

  const response = await api(port, 'POST', '/sessions', {
    body: { workspace: 'C:/work/bad-title', title: '\u200B' },
  });
  assert.equal(response.status, 400);
  assert.equal(response.body.error, 'INVALID_TITLE');
  assert.equal(response.body.session_created, true);
  assert.equal(response.body.session_id, 'created-1');
  assert.equal(response.body.workspace, 'C:\\work\\bad-title');
  assert.equal(fake.createRequests.length, 1);
  assert.equal(fake.session('created-1').title, null);
});

test('server: GET/PUT /binding persists the manual default and validates the target session', async (t) => {
  const fake = new FakeDshController();
  fake.addSession('s1', { cwd: 'C:/work/one', title: 'Target' });
  fake.addSession('s2', { cwd: 'C:/work/two', title: 'Other' });
  const { port, configPath } = await startServer(t, fake);

  const initial = await api(port, 'GET', '/binding');
  assert.equal(initial.status, 200);
  assert.deepEqual(initial.body, {
    ok: true,
    default_workspace: null,
    default_session_id: null,
    default_model: null,
  });

  const bound = await api(port, 'PUT', '/binding', { body: { session_id: 's1' } });
  assert.equal(bound.status, 200);
  assert.deepEqual(bound.body, {
    ok: true,
    default_workspace: 'C:\\work\\one',
    default_session_id: 's1',
  });
  assert.deepEqual(JSON.parse(readFileSync(configPath, 'utf8')), {
    host: '127.0.0.1',
    port: 17890,
    token: TOKEN,
    default_workspace: 'C:\\work\\one',
    default_session_id: 's1',
  });

  const reread = await api(port, 'GET', '/binding');
  assert.deepEqual(reread.body, { ...bound.body, default_model: null });
  const restartedStore = new FileBindingStore({ configPath });
  assert.deepEqual(restartedStore.get(), {
    default_workspace: 'C:\\work\\one',
    default_session_id: 's1',
  });

  const explicitWorkspace = await api(port, 'PUT', '/binding', {
    body: { session_id: 's1', workspace: 'c:/work/ONE/' },
  });
  assert.equal(explicitWorkspace.status, 200);
  assert.equal(explicitWorkspace.body.default_workspace, 'C:\\work\\ONE');

  const mismatch = await api(port, 'PUT', '/binding', {
    body: { session_id: 's1', workspace: 'C:/work/two' },
  });
  assert.equal(mismatch.status, 400);
  assert.equal(mismatch.body.error, 'WORKSPACE_MISMATCH');
  assert.equal((await api(port, 'GET', '/binding')).body.default_session_id, 's1');

  const missing = await api(port, 'PUT', '/binding', { body: { session_id: 'missing' } });
  assert.equal(missing.status, 404);
  assert.equal(missing.body.error, 'SESSION_NOT_FOUND');

  const cleared = await api(port, 'PUT', '/binding', { body: { session_id: null } });
  assert.equal(cleared.status, 200);
  assert.deepEqual(cleared.body, {
    ok: true,
    default_workspace: null,
    default_session_id: null,
  });
  const storedAfterClear = JSON.parse(readFileSync(configPath, 'utf8')) as Record<string, unknown>;
  assert.equal(storedAfterClear.default_workspace, null);
  assert.equal(storedAfterClear.default_session_id, null);
  assert.equal(storedAfterClear.token, TOKEN);

  for (const body of [
    {},
    { session_id: 42 },
    { session_id: '   ' },
    { session_id: null, workspace: 'C:/work/one' },
    { session_id: 's1', workspace: '' },
    { session_id: 's1', workspace: 9 },
    ['not', 'an', 'object'],
  ]) {
    const response = await api(port, 'PUT', '/binding', { body });
    assert.equal(response.status, 400, JSON.stringify(body));
    assert.equal(response.body.error, 'INVALID_REQUEST', JSON.stringify(body));
  }

  const badMethod = await api(port, 'POST', '/binding');
  assert.equal(badMethod.status, 405);
  assert.equal(badMethod.headers.allow, 'GET, PUT');
});

test('server: send returns turn_id, a second send gets 409, then wait returns the new final message', async (t) => {
  const fake = new FakeDshController();
  fake.addSession('s1');
  fake.seedAssistantRecord('s1', 'OLD ANSWER');
  const { port } = await startServer(t, fake);

  const sent = await api(port, 'POST', '/sessions/s1/send', {
    body: { prompt: 'do it', request_id: 'req-1' },
  });
  assert.equal(sent.status, 200);
  assert.deepEqual(sent.body, { ok: true, session_id: 's1', turn_id: 'req-1', status: 'running' });
  assert.equal(fake.session('s1').running, true);
  assert.equal(fake.promptRequests[0]?.requestId, 'req-1');

  const busy = await api(port, 'POST', '/sessions/s1/send', { body: { prompt: 'again' } });
  assert.equal(busy.status, 409);
  assert.deepEqual(busy.body, { ok: false, error: 'SESSION_BUSY' });
  assert.equal(fake.promptRequests.length, 1);

  const completion = setTimeout(() => fake.complete('s1', 'ALL DONE'), 20);
  let waited: TestResponse;
  try {
    waited = await api(port, 'GET', '/sessions/s1/wait?timeout_sec=2');
  } finally {
    clearTimeout(completion);
  }
  assert.equal(waited.status, 200);
  assert.equal(waited.body.ok, true);
  assert.equal(waited.body.session_id, 's1');
  assert.equal(waited.body.status, 'idle');
  assert.equal(waited.body.completed, true);
  assert.equal(waited.body.last_assistant_message, 'ALL DONE');
  assert.equal(typeof waited.body.elapsed_sec, 'number');
  assert.equal(waited.raw.includes(TOKEN), false);

  const next = await api(port, 'POST', '/sessions/s1/send', { body: { prompt: 'next turn' } });
  assert.equal(next.status, 200);
  assert.match(String(next.body.turn_id), /^[0-9a-f-]{36}$/);
  assert.equal(fake.promptRequests[1]?.requestId, next.body.turn_id);
});

test('server: wait timeout is reported and keeps the session locked; 404s and invalid timeouts are explicit', async (t) => {
  const fake = new FakeDshController();
  fake.addSession('s1');
  const { port } = await startServer(t, fake);

  const sent = await api(port, 'POST', '/sessions/s1/send', { body: { prompt: 'long job' } });
  assert.equal(sent.status, 200);
  const timedOut = await api(port, 'GET', '/sessions/s1/wait?timeout_sec=0.05');
  assert.equal(timedOut.status, 200);
  assert.equal(timedOut.body.ok, true);
  assert.equal(timedOut.body.session_id, 's1');
  assert.equal(timedOut.body.status, 'running');
  assert.equal(timedOut.body.completed, false);
  assert.equal(timedOut.body.timed_out, true);
  assert.equal(typeof timedOut.body.elapsed_sec, 'number');

  const stillBusy = await api(port, 'POST', '/sessions/s1/send', { body: { prompt: 'collision' } });
  assert.equal(stillBusy.status, 409);
  assert.equal(stillBusy.body.error, 'SESSION_BUSY');

  fake.complete('s1', 'FINISHED');
  const finished = await api(port, 'GET', '/sessions/s1/wait?timeout_sec=1');
  assert.equal(finished.status, 200);
  assert.equal(finished.body.completed, true);
  assert.equal(finished.body.last_assistant_message, 'FINISHED');

  const missingSend = await api(port, 'POST', '/sessions/nope/send', { body: { prompt: 'hello' } });
  assert.equal(missingSend.status, 404);
  assert.deepEqual(missingSend.body, { ok: false, error: 'SESSION_NOT_FOUND' });

  const missingWait = await api(port, 'GET', '/sessions/nope/wait?timeout_sec=1');
  assert.equal(missingWait.status, 404);
  assert.deepEqual(missingWait.body, { ok: false, error: 'SESSION_NOT_FOUND' });

  for (const value of ['0', '-1', 'abc', '86401', '']) {
    const response = await api(port, 'GET', `/sessions/s1/wait?timeout_sec=${encodeURIComponent(value)}`);
    assert.equal(response.status, 400, `timeout_sec=${value}`);
    assert.equal(response.body.error, 'INVALID_TIMEOUT', `timeout_sec=${value}`);
  }
});

test('server: input-required is surfaced as an incomplete running result', async (t) => {
  const fake = new FakeDshController();
  fake.addSession('s1');
  const { port } = await startServer(t, fake);

  assert.equal((await api(port, 'POST', '/sessions/s1/send', { body: { prompt: 'needs approval' } })).status, 200);
  fake.markInputRequired('s1', ['approval']);
  const blocked = await api(port, 'GET', '/sessions/s1/wait?timeout_sec=2');
  assert.equal(blocked.status, 200);
  assert.equal(blocked.body.completed, false);
  assert.equal(blocked.body.status, 'running');
  assert.equal(blocked.body.input_required, true);
  assert.equal(blocked.body.timed_out, false);
  assert.deepEqual(blocked.body.pending_input, ['approval']);

  fake.clearPendingInput('s1');
  fake.complete('s1', 'DONE');
  const finished = await api(port, 'GET', '/sessions/s1/wait?timeout_sec=1');
  assert.equal(finished.body.completed, true);
  assert.equal(finished.body.last_assistant_message, 'DONE');
});

test('server: validates JSON, content type, prompt, request_id, methods and unknown routes', async (t) => {
  const fake = new FakeDshController();
  fake.addSession('s1');
  const { port } = await startServer(t, fake);

  const invalidJson = await api(port, 'POST', '/sessions/s1/send', { body: '{' });
  assert.equal(invalidJson.status, 400);
  assert.equal(invalidJson.body.error, 'INVALID_JSON');

  const wrongType = await api(port, 'POST', '/sessions/s1/send', {
    body: '{"prompt":"x"}',
    headers: { 'Content-Type': 'text/plain' },
  });
  assert.equal(wrongType.status, 415);
  assert.equal(wrongType.body.error, 'UNSUPPORTED_MEDIA_TYPE');

  for (const body of [
    { request_id: 'r' },
    { prompt: '   ' },
    { prompt: 42 },
    { prompt: 'x', request_id: 42 },
    { prompt: 'x', request_id: '   ' },
    { prompt: 'x', request_id: 'r'.repeat(129) },
    ['not', 'an', 'object'],
  ]) {
    const response = await api(port, 'POST', '/sessions/s1/send', { body });
    assert.equal(response.status, 400, JSON.stringify(body));
    assert.equal(response.body.error, 'INVALID_REQUEST', JSON.stringify(body));
  }
  assert.equal(fake.promptRequests.length, 0);

  const badSendMethod = await api(port, 'GET', '/sessions/s1/send');
  assert.equal(badSendMethod.status, 405);
  assert.equal(badSendMethod.headers.allow, 'POST');
  assert.equal(badSendMethod.body.error, 'METHOD_NOT_ALLOWED');

  const badHealthMethod = await api(port, 'POST', '/health');
  assert.equal(badHealthMethod.status, 405);
  assert.equal(badHealthMethod.headers.allow, 'GET');

  const unknown = await api(port, 'GET', '/nope');
  assert.equal(unknown.status, 404);
  assert.equal(unknown.body.error, 'NOT_FOUND');
});

test('server: oversized bodies are rejected with 413 before reaching the adapter', async (t) => {
  const fake = new FakeDshController();
  fake.addSession('s1');
  const { port } = await startServer(t, fake, { maxBodyBytes: 32 });
  const response = await api(port, 'POST', '/sessions/s1/send', { body: { prompt: 'x'.repeat(100) } });
  assert.equal(response.status, 413);
  assert.equal(response.body.error, 'PAYLOAD_TOO_LARGE');
  assert.equal(fake.promptRequests.length, 0);
});

test('server: percent-encoded session ids are decoded exactly once', async (t) => {
  const fake = new FakeDshController();
  fake.addSession('team/one two');
  const { port } = await startServer(t, fake);
  const encoded = encodeURIComponent('team/one two');

  const sent = await api(port, 'POST', `/sessions/${encoded}/send`, { body: { prompt: 'hello' } });
  assert.equal(sent.status, 200);
  assert.equal(sent.body.session_id, 'team/one two');
  fake.complete('team/one two', 'ENCODED OK');
  const waited = await api(port, 'GET', `/sessions/${encoded}/wait?timeout_sec=1`);
  assert.equal(waited.status, 200);
  assert.equal(waited.body.completed, true);
  assert.equal(waited.body.last_assistant_message, 'ENCODED OK');
});

test('server: stopping the server aborts pending waits instead of hanging', async () => {
  const fake = new FakeDshController();
  const workspaces = new FakeWorkspaceRegistry(fake);
  const adapter = new BridgeSessionAdapter(fake, workspaces, new BridgeModelAdapter(fake));
  const directory = mkdtempSync(join(tmpdir(), 'dsh-bridge-server-'));
  const configPath = join(directory, 'commander-bridge.json');
  writeFileSync(configPath, JSON.stringify({ host: '127.0.0.1', port: 17890, token: TOKEN }), 'utf8');
  const server = new BridgeServer({
    port: 0,
    token: TOKEN,
    adapter,
    bindingStore: new FileBindingStore({ configPath }),
  });
  const { port } = await server.start();
  try {
    fake.addSession('running', { running: true });
    const pending = rawRequest(port, '/sessions/running/wait?timeout_sec=30', {
      headers: { Authorization: `Bearer ${TOKEN}` },
    });
    await new Promise((resolve) => setTimeout(resolve, 30));
    await server.stop();
    let timeoutHandle: NodeJS.Timeout | undefined;
    const timeout = new Promise<string>((resolve) => {
      timeoutHandle = setTimeout(() => resolve('hung'), 500);
    });
    try {
      const outcome = await Promise.race([
        pending.then(
          (response) => `status:${response.status}`,
          (error: unknown) => `error:${error instanceof Error ? error.message : String(error)}`,
        ),
        timeout,
      ]);
      assert.notEqual(outcome, 'hung');
    } finally {
      if (timeoutHandle !== undefined) clearTimeout(timeoutHandle);
    }
  } finally {
    await server.stop();
    adapter.dispose();
    fake.dispose();
    rmSync(directory, { recursive: true, force: true });
  }
});

test('server: GET /models returns only sanitized DSH catalog metadata', async (t) => {
  const fake = new FakeDshController();
  const { port } = await startServer(t, fake);

  const response = await api(port, 'GET', '/models');
  assert.equal(response.status, 200);
  assert.equal(response.body.ok, true);
  const models = response.body.models;
  assert.ok(Array.isArray(models));
  assert.equal(models.length, 3);
  assert.deepEqual(models[0], {
    id: 'model-a',
    name: 'Alpha',
    provider: 'main',
    provider_name: 'Main Provider',
    reasoning_efforts: [
      { id: 'low', name: 'Low' },
      { id: 'high', name: 'High' },
    ],
    default_reasoning_effort: 'high',
    is_default: true,
  });
  assert.equal(response.raw.includes(TOKEN), false);
  assert.equal(response.raw.includes('description'), false);

  const badMethod = await api(port, 'POST', '/models');
  assert.equal(badMethod.status, 405);
  assert.equal(badMethod.headers.allow, 'GET');

  const health = await api(port, 'GET', '/health');
  assert.equal(health.status, 200);
  assert.equal(health.body.port, port);
});

test('server: PUT /sessions/:id/model switches only idle sessions to catalog models', async (t) => {
  const fake = new FakeDshController();
  fake.addSession('idle');
  const { port } = await startServer(t, fake);

  const changed = await api(port, 'PUT', '/sessions/idle/model', {
    body: { model: 'model-a', reasoning_effort: 'low' },
  });
  assert.equal(changed.status, 200);
  assert.deepEqual(changed.body, {
    ok: true,
    session_id: 'idle',
    model: 'model-a',
    model_provider: 'main',
    reasoning_effort: 'low',
  });
  assert.deepEqual(fake.selectModelRequests, [
    { sessionId: 'idle', provider: 'main', model: 'model-a', reasoningEffort: 'low' },
  ]);

  const listed = await api(port, 'GET', '/sessions');
  assert.deepEqual(listed.body.sessions, [
    {
      id: 'idle',
      title: 'Title idle',
      workspace: 'C:/workspace/sample',
      status: 'idle',
      updated_at: 1_700_000_000_001,
      model: 'model-a',
      model_provider: 'main',
      reasoning_effort: 'low',
      current_task_preview: '',
    },
  ]);

  fake.addSession('busy', { running: true });
  const busy = await api(port, 'PUT', '/sessions/busy/model', { body: { model: 'model-b' } });
  assert.equal(busy.status, 409);
  assert.deepEqual(busy.body, { ok: false, error: 'SESSION_BUSY' });

  const unknownModel = await api(port, 'PUT', '/sessions/idle/model', { body: { model: 'invented' } });
  assert.equal(unknownModel.status, 404);
  assert.deepEqual(unknownModel.body, { ok: false, error: 'MODEL_NOT_FOUND' });

  const missing = await api(port, 'PUT', '/sessions/missing/model', { body: { model: 'model-a' } });
  assert.equal(missing.status, 404);
  assert.deepEqual(missing.body, { ok: false, error: 'SESSION_NOT_FOUND' });

  const badEffort = await api(port, 'PUT', '/sessions/idle/model', {
    body: { model: 'model-a', reasoning_effort: 'impossible' },
  });
  assert.equal(badEffort.status, 400);
  assert.deepEqual(badEffort.body, { ok: false, error: 'REASONING_EFFORT_NOT_SUPPORTED' });
  assert.equal(fake.selectModelRequests.length, 1);

  for (const body of [{}, { model: '' }, { model: 42 }, { reasoning_effort: 'low' }, { model: 'model-a', provider: 5 }]) {
    const response = await api(port, 'PUT', '/sessions/idle/model', { body });
    assert.equal(response.status, 400, JSON.stringify(body));
    assert.equal(response.body.error, 'INVALID_REQUEST', JSON.stringify(body));
  }

  const badMethod = await api(port, 'GET', '/sessions/idle/model');
  assert.equal(badMethod.status, 405);
  assert.equal(badMethod.headers.allow, 'PUT');
});

test('server: DELETE /sessions/:id removes an idle non-bound session', async (t) => {
  const fake = new FakeDshController();
  fake.addSession('keep');
  fake.addSession('trash');
  const { port, bindingStore } = await startServer(t, fake);

  const bound = await api(port, 'PUT', '/binding', { body: { session_id: 'keep' } });
  assert.equal(bound.status, 200);

  const unauthorized = await api(port, 'DELETE', '/sessions/trash', { token: null });
  assert.equal(unauthorized.status, 401);
  assert.equal(fake.sessions.has('trash'), true);

  const deleted = await api(port, 'DELETE', '/sessions/trash');
  assert.equal(deleted.status, 200);
  assert.deepEqual(deleted.body, {
    ok: true,
    session_id: 'trash',
    deleted_session_ids: ['trash'],
    cascade_scope_verified: true,
  });
  assert.equal(fake.sessions.has('trash'), false);
  assert.equal(bindingStore.get().default_session_id, 'keep');
});

test('server: DELETE /sessions/:id refuses running, bound, and missing sessions', async (t) => {
  const fake = new FakeDshController();
  fake.addSession('keep');
  fake.addSession('busy', { running: true });
  const { port } = await startServer(t, fake);

  const bound = await api(port, 'PUT', '/binding', { body: { session_id: 'keep' } });
  assert.equal(bound.status, 200);

  const boundDelete = await api(port, 'DELETE', '/sessions/keep');
  assert.equal(boundDelete.status, 409);
  assert.deepEqual(boundDelete.body, { ok: false, error: 'SESSION_BOUND' });
  assert.equal(fake.sessions.has('keep'), true);

  const busyDelete = await api(port, 'DELETE', '/sessions/busy');
  assert.equal(busyDelete.status, 409);
  assert.deepEqual(busyDelete.body, { ok: false, error: 'SESSION_BUSY' });
  assert.equal(fake.sessions.has('busy'), true);

  const missingDelete = await api(port, 'DELETE', '/sessions/missing');
  assert.equal(missingDelete.status, 404);
  assert.deepEqual(missingDelete.body, { ok: false, error: 'SESSION_NOT_FOUND' });

  const badMethod = await api(port, 'GET', '/sessions/busy');
  assert.equal(badMethod.status, 405);
  assert.equal(badMethod.headers.allow, 'DELETE');
});

test('server: DELETE /sessions/:id reports unsupported native deletion without removing the session', async (t) => {
  const fake = new FakeDshController();
  fake.addSession('target');
  const { port, workspaces } = await startServer(t, fake);
  Object.defineProperty(workspaces, 'deleteSession', { value: undefined, configurable: true });

  const response = await api(port, 'DELETE', '/sessions/target');
  assert.equal(response.status, 501);
  assert.deepEqual(response.body, { ok: false, error: 'SESSION_DELETE_UNSUPPORTED' });
  assert.equal(fake.sessions.has('target'), true);
});

test('server: POST /sessions accepts a catalog model and rejects unknown models before creation', async (t) => {
  const fake = new FakeDshController();
  const { port } = await startServer(t, fake);

  const created = await api(port, 'POST', '/sessions', {
    body: { workspace: 'C:/work/model', title: 'Model task', model: 'model-a', reasoning_effort: 'low' },
  });
  assert.equal(created.status, 200);
  assert.deepEqual(created.body, {
    ok: true,
    session_id: 'created-1',
    title: 'Model task',
    workspace: 'C:\\work\\model',
    status: 'idle',
    model: 'model-a',
    model_provider: 'main',
    reasoning_effort: 'low',
  });
  assert.deepEqual(fake.selectModelRequests, [
    { sessionId: 'created-1', provider: 'main', model: 'model-a', reasoningEffort: 'low' },
  ]);

  const unknown = await api(port, 'POST', '/sessions', {
    body: { workspace: 'C:/work/model', title: 'No session', model: 'invented' },
  });
  assert.equal(unknown.status, 404);
  assert.deepEqual(unknown.body, { ok: false, error: 'MODEL_NOT_FOUND' });
  assert.equal(fake.createRequests.length, 1);

  for (const body of [
    { workspace: 'C:/work/model', reasoning_effort: 'low' },
    { workspace: 'C:/work/model', model: '' },
    { workspace: 'C:/work/model', model: 42 },
    { workspace: 'C:/work/model', model: 'model-a', provider: 7 },
  ]) {
    const response = await api(port, 'POST', '/sessions', { body });
    assert.equal(response.status, 400, JSON.stringify(body));
    assert.equal(response.body.error, 'INVALID_REQUEST', JSON.stringify(body));
  }
});

test('server: GET /sessions exposes the newest human task preview after a prompt', async (t) => {
  const fake = new FakeDshController();
  fake.addSession('work');
  const { port } = await startServer(t, fake);

  const sent = await api(port, 'POST', '/sessions/work/send', {
    body: { prompt: '  Plan the release   checklist  \nMore detail on the next line' },
  });
  assert.equal(sent.status, 200);

  const listed = await api(port, 'GET', '/sessions');
  const sessions = listed.body.sessions;
  assert.ok(Array.isArray(sessions));
  const row = sessions[0];
  assert.equal(typeof row, 'object');
  assert.deepEqual(
    (row as { current_task_preview: string }).current_task_preview,
    'Plan the release checklist',
  );
});

async function waitFor(predicate: () => boolean, timeoutMs = 2000): Promise<void> {
  const started = Date.now();
  while (!predicate()) {
    if (Date.now() - started > timeoutMs) throw new Error('timed out waiting for cleanup sweep');
    await new Promise<void>((resolve) => setTimeout(resolve, 5));
  }
}

test('server: POST /sessions protects a just-created session even under zero retention', async (t) => {
  const fake = new FakeDshController();
  const { port, cleanupStore, cleanupService } = await startServer(t, fake, { withCleanup: true });
  assert.ok(cleanupStore && cleanupService);
  // Aggressive policy makes the newly created (old fixture timestamp) session eligible.
  cleanupStore.updatePolicy({ keep_per_workspace: 0, max_age_days: 0 });

  const created = await api(port, 'POST', '/sessions', { body: { workspace: 'C:/work/cleanup', title: 'Auto' } });
  assert.equal(created.status, 200);
  const sessionId = String(created.body.session_id);
  assert.match(created.raw, new RegExp(sessionId));

  await waitFor(() => cleanupService.getLastResult() !== null);
  const result = cleanupService.getLastResult();
  assert.ok(result);
  assert.equal(result.dry_run, false);
  assert.deepEqual(result.deleted_session_ids, []);
  assert.equal(fake.sessions.has(sessionId), true);
  assert.equal(cleanupStore.getManagedSessionIds().includes(sessionId), true);
  assert.ok(
    result.skipped.some(
      (item) => item.session_id === sessionId && item.reason === 'protected_new_session',
    ),
  );
});

test('server: PUT /binding tracks the bound session and cleanup respects the default binding', async (t) => {
  const fake = new FakeDshController();
  fake.addSession('bound', { title: 'Bound', cwd: 'C:/work/cleanup', updatedAt: 1_700_000_000_000 });
  const { port, cleanupStore, cleanupService } = await startServer(t, fake, { withCleanup: true });
  assert.ok(cleanupStore && cleanupService);
  cleanupStore.updatePolicy({ keep_per_workspace: 0, max_age_days: 0 });

  const bound = await api(port, 'PUT', '/binding', { body: { session_id: 'bound' } });
  assert.equal(bound.status, 200);
  assert.equal(bound.body.default_session_id, 'bound');

  await waitFor(() => cleanupService.getLastResult() !== null);
  const result = cleanupService.getLastResult();
  assert.ok(result);
  assert.deepEqual(result.candidates, []);
  assert.deepEqual(result.skipped, [{ session_id: 'bound', reason: 'bound' }]);
  assert.equal(fake.sessions.has('bound'), true);
  assert.ok(cleanupStore.getManagedSessionIds().includes('bound'));
  assert.equal((await api(port, 'GET', '/binding')).body.default_session_id, 'bound');
});

test('server: GET/PUT /sessions/cleanup/policy read, validate, and persist the policy', async (t) => {
  const fake = new FakeDshController();
  const { port, cleanupStore } = await startServer(t, fake, { withCleanup: true });
  assert.ok(cleanupStore);

  const initial = await api(port, 'GET', '/sessions/cleanup/policy');
  assert.equal(initial.status, 200);
  assert.deepEqual(initial.body, {
    ok: true,
    policy: { enabled: true, keep_per_workspace: 3, max_age_days: 0, interval_minutes: 60, allow_unverified_cascade: false },
  });
  assert.equal(initial.raw.includes(TOKEN), false);

  const updated = await api(port, 'PUT', '/sessions/cleanup/policy', {
    body: { enabled: false, keep_per_workspace: 5, max_age_days: 14, interval_minutes: 30 },
  });
  assert.equal(updated.status, 200);
  assert.deepEqual(updated.body, {
    ok: true,
    policy: { enabled: false, keep_per_workspace: 5, max_age_days: 14, interval_minutes: 30, allow_unverified_cascade: false },
  });
  assert.deepEqual(cleanupStore.getPolicy(), updated.body.policy);
  assert.deepEqual((await api(port, 'GET', '/sessions/cleanup/policy')).body, updated.body);

  const partial = await api(port, 'PUT', '/sessions/cleanup/policy', { body: { keep_per_workspace: 0 } });
  assert.equal(partial.status, 200);
  assert.deepEqual(partial.body, {
    ok: true,
    policy: { enabled: false, keep_per_workspace: 0, max_age_days: 14, interval_minutes: 30, allow_unverified_cascade: false },
  });

  for (const body of [
    { enabled: 'yes' },
    { keep_per_workspace: -1 },
    { keep_per_workspace: 1001 },
    { keep_per_workspace: 1.5 },
    { max_age_days: 3651 },
    { interval_minutes: 4 },
    { interval_minutes: 10081 },
  ]) {
    const response = await api(port, 'PUT', '/sessions/cleanup/policy', { body });
    assert.equal(response.status, 400, JSON.stringify(body));
    assert.equal(response.body.error, 'INVALID_REQUEST', JSON.stringify(body));
  }
  assert.deepEqual(cleanupStore.getPolicy(), {
    enabled: false,
    keep_per_workspace: 0,
    max_age_days: 14,
    interval_minutes: 30,
    allow_unverified_cascade: false,
  });

  for (const body of ['[]', 'null', '"text"']) {
    const response = await api(port, 'PUT', '/sessions/cleanup/policy', { body });
    assert.equal(response.status, 400, body);
    assert.equal(response.body.error, 'INVALID_REQUEST', body);
  }
  const malformed = await api(port, 'PUT', '/sessions/cleanup/policy', { body: '{ bad json' });
  assert.equal(malformed.status, 400);
  assert.equal(malformed.body.error, 'INVALID_JSON');
  const badMethod = await api(port, 'POST', '/sessions/cleanup/policy');
  assert.equal(badMethod.status, 405);
  assert.equal(badMethod.headers.allow, 'GET, PUT');
});

test('server: cleanup routes require loopback, Origin and Bearer authentication', async (t) => {
  const fake = new FakeDshController();
  const { port } = await startServer(t, fake, { withCleanup: true });

  for (const [method, path, body] of [
    ['GET', '/sessions/cleanup/policy', undefined],
    ['PUT', '/sessions/cleanup/policy', { enabled: false }],
    ['POST', '/sessions/cleanup', { dry_run: true }],
  ] as const) {
    const missing = await api(port, method, path, { body, token: null });
    assert.equal(missing.status, 401, `${method} ${path}`);
    assert.equal(missing.body.error, 'UNAUTHORIZED');
    assert.equal(missing.raw.includes(TOKEN), false);

    const wrong = await api(port, method, path, { body, token: 'd'.repeat(64) });
    assert.equal(wrong.status, 401, `${method} ${path}`);

    const evilOrigin = await api(port, method, path, {
      body,
      headers: { Origin: 'http://evil.example' },
    });
    assert.equal(evilOrigin.status, 403, `${method} ${path}`);
    assert.equal(evilOrigin.body.error, 'FORBIDDEN');

    const evilHost = await api(port, method, path, {
      body,
      headers: { Host: `evil.example:${port}` },
    });
    assert.equal(evilHost.status, 403, `${method} ${path}`);
  }
});

test('server: POST /sessions/cleanup validates input and runs dry-run or manual cleanup ignoring enabled', async (t) => {
  const fake = new FakeDshController();
  fake.addSession('stale', { title: 'Stale', cwd: 'C:/work/cleanup', updatedAt: 1_700_000_000_000 });
  fake.addSession('confirm-other', {
    title: 'Confirm other',
    cwd: 'C:/work/cleanup',
    updatedAt: 1_700_000_000_001,
  });
  fake.addSession('other-workspace', { cwd: 'C:/work/other', updatedAt: 1_700_000_000_000 });
  const { port, cleanupStore, cleanupService } = await startServer(t, fake, { withCleanup: true });
  assert.ok(cleanupStore && cleanupService);
  cleanupStore.trackManagedSession('stale');
  cleanupStore.trackManagedSession('confirm-other');
  cleanupStore.trackManagedSession('other-workspace');
  cleanupStore.updatePolicy({ enabled: false, keep_per_workspace: 0, max_age_days: 7 });

  const preview = await api(port, 'POST', '/sessions/cleanup', {
    body: { dry_run: true, workspace: 'c:/WORK/cleanup/' },
  });
  assert.equal(preview.status, 200);
  assert.equal(preview.body.ok, true);
  assert.equal(preview.body.dry_run, true);
  assert.equal(preview.body.skipped_disabled, false);
  assert.deepEqual(
    (preview.body.candidates as { session_id: string }[]).map((candidate) => candidate.session_id),
    ['confirm-other', 'stale'],
  );
  assert.deepEqual(preview.body.deleted_session_ids, []);
  assert.equal(fake.sessions.has('stale'), true);
  assert.equal(cleanupService.getLastResult()?.dry_run, true);

  const defaultPreview = await api(port, 'POST', '/sessions/cleanup', { body: {} });
  assert.equal(defaultPreview.status, 200);
  assert.equal(defaultPreview.body.dry_run, true);
  assert.deepEqual(defaultPreview.body.deleted_session_ids, []);
  assert.equal(fake.sessions.has('stale'), true);
  assert.equal(fake.sessions.has('confirm-other'), true);

  const run = await api(port, 'POST', '/sessions/cleanup', {
    body: {
      dry_run: false,
      workspace: 'C:/work/cleanup',
      confirmed_session_ids: ['stale'],
    },
  });
  assert.equal(run.status, 200);
  assert.equal(run.body.dry_run, false);
  assert.equal(run.body.skipped_disabled, false);
  assert.deepEqual(run.body.deleted_session_ids, ['stale']);
  assert.equal(fake.sessions.has('stale'), false);
  assert.equal(fake.sessions.has('confirm-other'), true);
  assert.equal(fake.sessions.has('other-workspace'), true);
  assert.deepEqual([...cleanupStore.getManagedSessionIds()].sort(), ['confirm-other', 'other-workspace']);
  assert.equal(cleanupService.getLastResult()?.dry_run, false);

  const emptyRun = await api(port, 'POST', '/sessions/cleanup', {
    body: {
      dry_run: false,
      workspace: 'C:/work/cleanup',
      confirmed_session_ids: [],
    },
  });
  assert.equal(emptyRun.status, 200);
  assert.equal(emptyRun.body.dry_run, false);
  assert.deepEqual(emptyRun.body.deleted_session_ids, []);
  assert.equal(fake.sessions.has('confirm-other'), true);

  const badMethod = await api(port, 'GET', '/sessions/cleanup');
  assert.equal(badMethod.status, 405);
  assert.equal(badMethod.headers.allow, 'POST');

  for (const body of [
    null,
    { dry_run: 'yes' },
    { dryRun: true },
    { dry_run: true, extra: 1 },
    { workspace: '' },
    { workspace: '   ' },
    { workspace: 42 },
    { confirmed_session_ids: 'stale' },
    { confirmed_session_ids: [42] },
    { dry_run: false },
    { dry_run: false, confirmed_session_ids: null },
    [],
  ]) {
    const response = await api(port, 'POST', '/sessions/cleanup', { body });
    assert.equal(response.status, 400, JSON.stringify(body));
    assert.equal(response.body.error, 'INVALID_REQUEST', JSON.stringify(body));
  }
});

test('server: POST /sessions/cleanup treats an absent body as defaults and reports unavailable service', async (t) => {
  const fake = new FakeDshController();
  const { port } = await startServer(t, fake);
  const unavailablePolicy = await api(port, 'GET', '/sessions/cleanup/policy');
  assert.equal(unavailablePolicy.status, 503);
  assert.deepEqual(unavailablePolicy.body, { ok: false, error: 'CLEANUP_UNAVAILABLE' });
  const unavailableCleanup = await api(port, 'POST', '/sessions/cleanup', { body: {} });
  assert.equal(unavailableCleanup.status, 503);
  assert.deepEqual(unavailableCleanup.body, { ok: false, error: 'CLEANUP_UNAVAILABLE' });
});

test('server: DELETE /sessions/:id untracks a managed session only after success', async (t) => {
  const fake = new FakeDshController();
  fake.addSession('managed', { cwd: 'C:/work/cleanup' });
  fake.addSession('bound', { cwd: 'C:/work/cleanup' });
  const { port, cleanupStore, cleanupService } = await startServer(t, fake, { withCleanup: true });
  assert.ok(cleanupStore && cleanupService);
  cleanupStore.trackManagedSession('managed');
  cleanupStore.trackManagedSession('bound');
  // Disable auto sweeps while we test manual deletion semantics.
  cleanupStore.updatePolicy({ enabled: false });
  await api(port, 'PUT', '/binding', { body: { session_id: 'bound' } });
  cleanupService.dispose();

  const deleted = await api(port, 'DELETE', '/sessions/managed');
  assert.equal(deleted.status, 200);
  assert.deepEqual(cleanupStore.getManagedSessionIds(), ['bound']);

  const refused = await api(port, 'DELETE', '/sessions/bound');
  assert.equal(refused.status, 409);
  assert.equal(refused.body.error, 'SESSION_BOUND');
  assert.deepEqual(cleanupStore.getManagedSessionIds(), ['bound']);
});

test('server: PUT /default-model validates against the live catalog, persists, and clears with null', async (t) => {
  const fake = new FakeDshController();
  fake.addSession('bound', { cwd: 'C:/work/one' });
  const { port, configPath } = await startServer(t, fake);
  // A second provider exposes the same model id, making it ambiguous without a provider.
  const baseGroups = fake.modelCatalog.groups;
  fake.modelCatalog = {
    ...fake.modelCatalog,
    groups: [...baseGroups, { id: 'mirror', name: 'Mirror', models: [{ id: 'model-a', name: 'Alpha mirror' }] }],
  };

  const adaptive = await api(port, 'PUT', '/default-model', {
    body: { default_model: { model: 'model-a', provider: 'main' } },
  });
  assert.equal(adaptive.status, 200);
  assert.deepEqual(adaptive.body, {
    ok: true,
    default_model: { model: 'model-a', provider: 'main', reasoning_mode: 'adaptive', reasoning_effort: null },
  });
  assert.deepEqual((await api(port, 'GET', '/binding')).body.default_model, adaptive.body.default_model);
  assert.deepEqual(JSON.parse(readFileSync(configPath, 'utf8')).default_model, adaptive.body.default_model);

  // Fixed mode accepts a catalog effort and rejects one the chosen model does not offer.
  const fixed = await api(port, 'PUT', '/default-model', {
    body: { default_model: { model: 'model-a', provider: 'main', reasoning_mode: 'fixed', reasoning_effort: 'low' } },
  });
  assert.equal(fixed.status, 200);
  assert.deepEqual(fixed.body.default_model, {
    model: 'model-a',
    provider: 'main',
    reasoning_mode: 'fixed',
    reasoning_effort: 'low',
  });
  const persisted = readFileSync(configPath, 'utf8');
  const badEffort = await api(port, 'PUT', '/default-model', {
    body: { default_model: { model: 'model-a', provider: 'main', reasoning_mode: 'fixed', reasoning_effort: 'max' } },
  });
  assert.equal(badEffort.status, 400);
  assert.equal(badEffort.body.error, 'REASONING_EFFORT_NOT_SUPPORTED');
  // Adaptive mode must not carry an effort.
  const adaptiveEffort = await api(port, 'PUT', '/default-model', {
    body: { default_model: { model: 'model-a', provider: 'main', reasoning_mode: 'adaptive', reasoning_effort: 'low' } },
  });
  assert.equal(adaptiveEffort.status, 400);
  assert.equal(adaptiveEffort.body.error, 'INVALID_REQUEST');
  // Unknown model and ambiguous duplicate id are rejected without touching the file.
  for (const [body, status, error] of [
    [{ default_model: { model: 'invented' } }, 404, 'MODEL_NOT_FOUND'],
    [{ default_model: { model: 'model-a' } }, 400, 'MODEL_AMBIGUOUS'],
    [{ default_model: { model: 'model-a', provider: 'ghost' } }, 404, 'MODEL_NOT_FOUND'],
    [{ default_model: { model: '' } }, 400, 'INVALID_REQUEST'],
    [{ default_model: { model: 42 } }, 400, 'INVALID_REQUEST'],
    [{ default_model: { model: 'model-a', reasoning_mode: 'turbo' } }, 400, 'INVALID_REQUEST'],
    [{ default_model: { model: 'model-a', reasoning_mode: 7 } }, 400, 'INVALID_REQUEST'],
    [{ default_model: { model: 'model-a', provider: 7 } }, 400, 'INVALID_REQUEST'],
    [{ default_model: 'model-a' }, 400, 'INVALID_REQUEST'],
    [{}, 400, 'INVALID_REQUEST'],
  ] as const) {
    const response = await api(port, 'PUT', '/default-model', { body });
    assert.equal(response.status, status, JSON.stringify(body));
    assert.equal(response.body.error, error, JSON.stringify(body));
    assert.equal(readFileSync(configPath, 'utf8'), persisted, JSON.stringify(body));
  }
  // A unique id still requires no provider; removing the duplicate makes it unambiguous.
  fake.modelCatalog = { ...fake.modelCatalog, groups: [...baseGroups] };
  const unique = await api(port, 'PUT', '/default-model', { body: { default_model: { model: 'model-a' } } });
  assert.equal(unique.status, 200);
  assert.equal((unique.body.default_model as { provider: string }).provider, 'main');

  // Auth, Origin and loopback rules still apply to the new route.
  const unauth = await api(port, 'PUT', '/default-model', { token: null, body: { default_model: null } });
  assert.equal(unauth.status, 401);
  const origin = await api(port, 'PUT', '/default-model', {
    headers: { Origin: 'http://evil.example' },
    body: { default_model: null },
  });
  assert.equal(origin.status, 403);
  const kept = (await api(port, 'GET', '/binding')).body.default_model as { model: string };
  assert.equal(kept.model, 'model-a');
  const badMethod = await api(port, 'GET', '/default-model');
  assert.equal(badMethod.status, 405);
  assert.equal(badMethod.headers.allow, 'PUT');

  const cleared = await api(port, 'PUT', '/default-model', { body: { default_model: null } });
  assert.equal(cleared.status, 200);
  assert.deepEqual(cleared.body, { ok: true, default_model: null });
  assert.equal((await api(port, 'GET', '/binding')).body.default_model, null);
  assert.equal(JSON.parse(readFileSync(configPath, 'utf8')).default_model, null);
});

test('server: POST /sessions applies default_model unless the caller passes an explicit model', async (t) => {
  const fake = new FakeDshController();
  const { port } = await startServer(t, fake);

  // No default configured: an effort without a model is still rejected and nothing is created.
  const noDefault = await api(port, 'POST', '/sessions', {
    body: { workspace: 'C:/work/m', title: 'No default', reasoning_effort: 'low' },
  });
  assert.equal(noDefault.status, 400);
  assert.equal(noDefault.body.error, 'INVALID_REQUEST');
  assert.equal(fake.createRequests.length, 0);

  const adaptive = await api(port, 'PUT', '/default-model', {
    body: { default_model: { model: 'model-a', provider: 'main', reasoning_mode: 'adaptive' } },
  });
  assert.equal(adaptive.status, 200);

  // Omitted model + caller effort: default model/provider applied with the caller's adaptive effort.
  const withEffort = await api(port, 'POST', '/sessions', {
    body: { workspace: 'C:/work/m', title: 'Adaptive effort', reasoning_effort: 'low' },
  });
  assert.equal(withEffort.status, 200);
  assert.equal(withEffort.body.model, 'model-a');
  assert.equal(withEffort.body.model_provider, 'main');
  assert.equal(withEffort.body.reasoning_effort, 'low');
  assert.deepEqual(fake.selectModelRequests.at(-1), {
    sessionId: 'created-1',
    provider: 'main',
    model: 'model-a',
    reasoningEffort: 'low',
  });

  // Omitted model and omitted effort: the default model applies with no effort forced.
  const withoutEffort = await api(port, 'POST', '/sessions', {
    body: { workspace: 'C:/work/m', title: 'Adaptive bare' },
  });
  assert.equal(withoutEffort.status, 200);
  assert.equal(withoutEffort.body.model, 'model-a');
  assert.equal(withoutEffort.body.model_provider, 'main');
  assert.equal(withoutEffort.body.reasoning_effort, null);
  assert.deepEqual(fake.selectModelRequests.at(-1), {
    sessionId: 'created-2',
    provider: 'main',
    model: 'model-a',
  });

  // An explicit model always wins, including its own provider, and is not overridden by the default.
  const explicit = await api(port, 'POST', '/sessions', {
    body: { workspace: 'C:/work/m', title: 'Explicit', model: 'model-c', provider: 'alt' },
  });
  assert.equal(explicit.status, 200);
  assert.equal(explicit.body.model, 'model-c');
  assert.equal(explicit.body.model_provider, 'alt');
  assert.equal(explicit.body.reasoning_effort, null);
  assert.deepEqual(fake.selectModelRequests.at(-1), {
    sessionId: 'created-3',
    provider: 'alt',
    model: 'model-c',
  });

  // Fixed mode: caller effort overrides, omitted effort falls back to the configured one.
  await api(port, 'PUT', '/default-model', {
    body: { default_model: { model: 'model-a', provider: 'main', reasoning_mode: 'fixed', reasoning_effort: 'high' } },
  });
  const fixedFallback = await api(port, 'POST', '/sessions', {
    body: { workspace: 'C:/work/m', title: 'Fixed fallback' },
  });
  assert.equal(fixedFallback.status, 200);
  assert.equal(fixedFallback.body.model, 'model-a');
  assert.equal(fixedFallback.body.reasoning_effort, 'high');
  const fixedCaller = await api(port, 'POST', '/sessions', {
    body: { workspace: 'C:/work/m', title: 'Fixed caller', reasoning_effort: 'low' },
  });
  assert.equal(fixedCaller.status, 200);
  assert.equal(fixedCaller.body.reasoning_effort, 'low');
  // A caller effort the fixed model does not offer is still rejected by catalog resolution.
  const fixedBad = await api(port, 'POST', '/sessions', {
    body: { workspace: 'C:/work/m', title: 'Fixed bad', reasoning_effort: 'max' },
  });
  assert.equal(fixedBad.status, 400);
  assert.equal(fixedBad.body.error, 'REASONING_EFFORT_NOT_SUPPORTED');
  // A provider without a model is never silently accepted with a default model present.
  const providerOnly = await api(port, 'POST', '/sessions', {
    body: { workspace: 'C:/work/m', title: 'Provider only', provider: 'alt' },
  });
  assert.equal(providerOnly.status, 400);
  assert.equal(providerOnly.body.error, 'INVALID_REQUEST');

  // Clearing restores the old no-default behavior.
  await api(port, 'PUT', '/default-model', { body: { default_model: null } });
  const plain = await api(port, 'POST', '/sessions', { body: { workspace: 'C:/work/m', title: 'Plain' } });
  assert.equal(plain.status, 200);
  assert.equal(plain.body.reasoning_effort, null);
  // Only the five successful default/explicit selections above reached DSH; rejected or cleared requests never did.
  assert.equal(fake.selectModelRequests.length, 5);
});

test('server: GET /sessions hides archived sessions by default and include_archived=true marks them', async (t) => {
  const fake = new FakeDshController();
  fake.addSession('active', { title: 'Active', cwd: 'C:/work/one', updatedAt: 200 });
  fake.addSession('archived', { title: 'Archived', cwd: 'C:/work/one', updatedAt: 100 });
  fake.addSession('other', { title: 'Other', cwd: 'C:/work/two', updatedAt: 300 });
  const { port, cleanupStore } = await startServer(t, fake, { withCleanup: true });
  assert.ok(cleanupStore);
  cleanupStore.archiveSessions([' archived ']);

  const hidden = await api(port, 'GET', '/sessions');
  assert.equal(hidden.status, 200);
  assert.deepEqual((hidden.body.sessions as { id: string }[]).map((item) => item.id), ['active', 'other']);
  assert.equal((hidden.body.sessions as { archived?: boolean }[]).some((item) => 'archived' in item), false);
  assert.equal(hidden.raw.includes(TOKEN), false);

  const filtered = await api(port, 'GET', '/sessions?workspace=C:/work/one');
  assert.deepEqual((filtered.body.sessions as { id: string }[]).map((item) => item.id), ['active']);

  const all = await api(port, 'GET', '/sessions?include_archived=true');
  assert.equal(all.status, 200);
  const allSessions = all.body.sessions as { id: string; archived: boolean }[];
  assert.deepEqual(allSessions.map((item) => [item.id, item.archived]), [
    ['active', false],
    ['archived', true],
    ['other', false],
  ]);
  const allFiltered = await api(port, 'GET', '/sessions?include_archived=true&workspace=C:/work/one');
  assert.deepEqual(
    (allFiltered.body.sessions as { id: string; archived: boolean }[]).map((item) => [item.id, item.archived]),
    [
      ['active', false],
      ['archived', true],
    ],
  );
  const explicitFalse = await api(port, 'GET', '/sessions?include_archived=false');
  assert.deepEqual((explicitFalse.body.sessions as { id: string }[]).map((item) => item.id), ['active', 'other']);
  for (const value of ['yes', '1', '']) {
    const bad = await api(port, 'GET', `/sessions?include_archived=${value}`);
    assert.equal(bad.status, 400, value);
    assert.equal(bad.body.error, 'INVALID_REQUEST', value);
  }

  // Workspaces aggregate only the visible (non-archived) sessions.
  const workspaces = await api(port, 'GET', '/workspaces');
  const one = (workspaces.body.workspaces as { path: string; session_count: number }[]).find(
    (item) => item.path === 'C:\\work\\one',
  );
  assert.equal(one?.session_count, 1);
});

test('server: POST /sessions/:id/unarchive restores idempotently and enforces loopback, Origin and Bearer auth', async (t) => {
  const fake = new FakeDshController();
  fake.addSession('active', { cwd: 'C:/work/one', updatedAt: 200 });
  fake.addSession('archived', { cwd: 'C:/work/one', updatedAt: 100 });
  const { port, cleanupStore } = await startServer(t, fake, { withCleanup: true });
  assert.ok(cleanupStore);
  cleanupStore.archiveSessions(['archived']);

  const missing = await api(port, 'POST', '/sessions/archived/unarchive', { token: null });
  assert.equal(missing.status, 401);
  assert.equal(missing.body.error, 'UNAUTHORIZED');
  const wrong = await api(port, 'POST', '/sessions/archived/unarchive', { token: 'd'.repeat(64) });
  assert.equal(wrong.status, 401);
  const evilOrigin = await api(port, 'POST', '/sessions/archived/unarchive', {
    headers: { Origin: 'http://evil.example' },
  });
  assert.equal(evilOrigin.status, 403);
  const evilHost = await api(port, 'POST', '/sessions/archived/unarchive', {
    headers: { Host: `evil.example:${port}` },
  });
  assert.equal(evilHost.status, 403);
  assert.deepEqual(cleanupStore.getArchivedSessionIds(), ['archived']);
  assert.equal((await api(port, 'GET', '/sessions/archived/unarchive')).status, 405);
  assert.equal((await api(port, 'GET', '/sessions/archived/unarchive')).headers.allow, 'POST');

  const restored = await api(port, 'POST', '/sessions/archived/unarchive');
  assert.equal(restored.status, 200);
  assert.deepEqual(restored.body, {
    ok: true,
    session_id: 'archived',
    archived: false,
    archived_session_ids: [],
  });
  assert.equal(restored.raw.includes(TOKEN), false);
  assert.deepEqual(cleanupStore.getArchivedSessionIds(), []);
  const listed = await api(port, 'GET', '/sessions');
  assert.deepEqual((listed.body.sessions as { id: string }[]).map((item) => item.id), ['active', 'archived']);

  // Repeating the restore (or restoring an unknown id) is idempotent.
  const again = await api(port, 'POST', '/sessions/archived/unarchive');
  assert.equal(again.status, 200);
  assert.deepEqual(again.body.archived_session_ids, []);
  const unknown = await api(port, 'POST', '/sessions/never-archived/unarchive');
  assert.equal(unknown.status, 200);
  assert.deepEqual(unknown.body.archived_session_ids, []);
});

test('server: PUT /sessions/cleanup/policy validates allow_unverified_cascade and preserves it', async (t) => {
  const fake = new FakeDshController();
  const { port, cleanupStore } = await startServer(t, fake, { withCleanup: true });
  assert.ok(cleanupStore);
  const bad = await api(port, 'PUT', '/sessions/cleanup/policy', { body: { allow_unverified_cascade: 'true' } });
  assert.equal(bad.status, 400);
  assert.equal(bad.body.error, 'INVALID_REQUEST');
  assert.equal(cleanupStore.getPolicy().allow_unverified_cascade, false);

  const enabled = await api(port, 'PUT', '/sessions/cleanup/policy', {
    body: { allow_unverified_cascade: true },
  });
  assert.equal(enabled.status, 200);
  assert.equal((enabled.body.policy as { allow_unverified_cascade: boolean }).allow_unverified_cascade, true);
  const partial = await api(port, 'PUT', '/sessions/cleanup/policy', { body: { keep_per_workspace: 2 } });
  assert.equal((partial.body.policy as { allow_unverified_cascade: boolean }).allow_unverified_cascade, true);
  assert.equal((partial.body.policy as { max_age_days: number }).max_age_days, 0);
  assert.equal((partial.body.policy as { keep_per_workspace: number }).keep_per_workspace, 2);
});
