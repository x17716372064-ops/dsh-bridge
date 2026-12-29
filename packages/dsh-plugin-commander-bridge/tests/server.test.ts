import test, { type TestContext } from 'node:test';
import assert from 'node:assert/strict';
import { request as httpRequest, type IncomingHttpHeaders, type OutgoingHttpHeaders } from 'node:http';
import { BridgeServer } from '../src/server.js';
import { BridgeSessionAdapter } from '../src/session-adapter.js';
import { FakeDshController } from './fake-controller.js';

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
}

async function startServer(
  t: TestContext,
  fake: FakeDshController,
  options: { readonly token?: string; readonly maxBodyBytes?: number } = {},
): Promise<StartedServer> {
  const adapter = new BridgeSessionAdapter(fake);
  const server = new BridgeServer({
    port: 0,
    token: options.token ?? TOKEN,
    adapter,
    maxBodyBytes: options.maxBodyBytes,
  });
  const { port } = await server.start();
  t.after(async () => {
    await server.stop();
    adapter.dispose();
    fake.dispose();
  });
  return { adapter, server, port };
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
    { id: 'idle', title: 'Idle task', workspace: 'C:/work/one', status: 'idle', updated_at: 123 },
    { id: 'busy', title: '', workspace: 'C:/workspace/sample', status: 'running', updated_at: 456 },
  ]);
  assert.equal(response.raw.includes(TOKEN), false);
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
  const adapter = new BridgeSessionAdapter(fake);
  const server = new BridgeServer({ port: 0, token: TOKEN, adapter });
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
  }
});
