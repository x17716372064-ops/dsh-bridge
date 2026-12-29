import { createServer, type IncomingMessage, type Server, type ServerResponse } from 'node:http';
import { timingSafeEqual } from 'node:crypto';
import {
  BridgeError,
  InvalidTitleError,
  MAX_TIMEOUT_SEC,
  SessionBusyError,
  SessionNotFoundError,
  WorkspaceNotFoundError,
  type BridgeLogger,
  type BridgeSessionAdapter,
} from './session-adapter.js';
import type { BindingStore } from './config.js';
import { BRIDGE_VERSION } from './version.js';
import { aggregateWorkspaces, filterSessionsByWorkspace, normalizeWorkspacePath, sameWorkspace } from './workspace.js';

export const DEFAULT_WAIT_TIMEOUT_SEC = 3600;
const DEFAULT_MAX_BODY_BYTES = 1024 * 1024;
const LOOPBACK_HOSTS: ReadonlySet<string> = new Set(['127.0.0.1', 'localhost']);

export interface BridgeServerOptions {
  /** 0 binds an ephemeral port (useful in tests); production uses the configured port. */
  readonly port: number;
  readonly token: string;
  readonly adapter: BridgeSessionAdapter;
  readonly bindingStore: BindingStore;
  readonly logger?: BridgeLogger;
  readonly version?: string;
  readonly maxBodyBytes?: number;
}

interface ParsedSendBody {
  readonly prompt: string;
  readonly requestId?: string;
}

interface ParsedCreateSessionBody {
  readonly workspace: string;
  readonly title?: string;
}

interface ParsedBindingBody {
  readonly sessionId: string | null;
  readonly workspace?: string;
}

class HttpError extends Error {
  constructor(
    readonly status: number,
    readonly code: string,
    message: string,
  ) {
    super(message);
    this.name = 'HttpError';
  }
}

function isRecord(value: unknown): value is Record<string, unknown> {
  return typeof value === 'object' && value !== null && !Array.isArray(value);
}

function isAbortError(error: unknown): boolean {
  return isRecord(error) && (error.name === 'AbortError' || error.code === 'ABORT_ERR');
}

function isLoopbackAddress(address: string | undefined): boolean {
  return address === '127.0.0.1' || address === '::1' || address === '::ffff:127.0.0.1';
}

/**
 * Defend against DNS rebinding: the Host header must name loopback and carry
 * the exact port we are listening on. `localhost` is accepted because the
 * socket is bound to 127.0.0.1 regardless of the hostname used by the client.
 */
function isLoopbackHostHeader(hostHeader: string | undefined, port: number | undefined): boolean {
  if (hostHeader === undefined || port === undefined) return false;
  let url: URL;
  try {
    url = new URL(`http://${hostHeader}`);
  } catch {
    return false;
  }
  if (url.username !== '' || url.password !== '' || url.pathname !== '/' || url.search !== '' || url.hash !== '') {
    return false;
  }
  const expectedPort = port === 80 ? '' : String(port);
  return url.port === expectedPort && LOOPBACK_HOSTS.has(url.hostname);
}

function parseSendBody(body: unknown): ParsedSendBody {
  if (!isRecord(body)) throw new HttpError(400, 'INVALID_REQUEST', 'Request body must be a JSON object');
  const prompt = body.prompt;
  if (typeof prompt !== 'string' || prompt.trim() === '') {
    throw new HttpError(400, 'INVALID_REQUEST', '"prompt" must be a non-empty string');
  }
  const requestId = body.request_id;
  if (requestId === undefined) return { prompt };
  if (typeof requestId !== 'string' || requestId.trim() === '' || requestId.length > 128) {
    throw new HttpError(400, 'INVALID_REQUEST', '"request_id" must be a non-empty string of at most 128 characters');
  }
  return { prompt, requestId };
}

function parseCreateSessionBody(body: unknown): ParsedCreateSessionBody {
  if (!isRecord(body)) throw new HttpError(400, 'INVALID_REQUEST', 'Request body must be a JSON object');
  const workspace = body.workspace;
  if (typeof workspace !== 'string' || workspace.trim() === '') {
    throw new HttpError(400, 'INVALID_REQUEST', '"workspace" must be a non-empty string');
  }
  const title = body.title;
  if (title === undefined) return { workspace };
  if (typeof title !== 'string' || title.trim() === '') {
    throw new HttpError(400, 'INVALID_REQUEST', '"title" must be a non-empty string when provided');
  }
  return { workspace, title };
}

function parseBindingBody(body: unknown): ParsedBindingBody {
  if (!isRecord(body)) throw new HttpError(400, 'INVALID_REQUEST', 'Request body must be a JSON object');
  if (!('session_id' in body)) {
    throw new HttpError(400, 'INVALID_REQUEST', '"session_id" is required (a non-empty string or null)');
  }
  const rawSessionId = body.session_id;
  const rawWorkspace = body.workspace;
  if (
    rawWorkspace !== undefined &&
    rawWorkspace !== null &&
    (typeof rawWorkspace !== 'string' || rawWorkspace.trim() === '')
  ) {
    throw new HttpError(400, 'INVALID_REQUEST', '"workspace" must be a non-empty string when provided');
  }
  if (rawSessionId === null) {
    if (rawWorkspace !== undefined && rawWorkspace !== null) {
      throw new HttpError(400, 'INVALID_REQUEST', '"workspace" requires a non-empty "session_id"');
    }
    return { sessionId: null };
  }
  if (typeof rawSessionId !== 'string' || rawSessionId.trim() === '') {
    throw new HttpError(400, 'INVALID_REQUEST', '"session_id" must be a non-empty string or null');
  }
  const sessionId = rawSessionId.trim();
  if (rawWorkspace === undefined || rawWorkspace === null) return { sessionId };
  return { sessionId, workspace: rawWorkspace };
}

function parseTimeoutSec(raw: string | null): number {
  if (raw === null) return DEFAULT_WAIT_TIMEOUT_SEC;
  const value = Number(raw);
  if (!Number.isFinite(value) || value <= 0 || value > MAX_TIMEOUT_SEC) {
    throw new HttpError(400, 'INVALID_TIMEOUT', `timeout_sec must be greater than 0 and at most ${MAX_TIMEOUT_SEC}`);
  }
  return value;
}

function decodeSessionId(raw: string | undefined): string {
  if (raw === undefined || raw === '') throw new HttpError(400, 'INVALID_REQUEST', 'Session id is required');
  try {
    const decoded = decodeURIComponent(raw);
    if (decoded === '') throw new HttpError(400, 'INVALID_REQUEST', 'Session id is required');
    return decoded;
  } catch (error: unknown) {
    if (error instanceof HttpError) throw error;
    throw new HttpError(400, 'INVALID_REQUEST', 'Session id is not valid percent-encoding');
  }
}

/**
 * The bridge's loopback-only REST server.
 *
 * Security layers, in order: loopback peer + loopback Host (403), no Origin
 * header (403), constant-time Bearer token check (401). No CORS headers are
 * ever emitted. The token is never written to logs or responses.
 */
export class BridgeServer {
  private readonly adapter: BridgeSessionAdapter;
  private readonly token: string;
  private readonly logger: BridgeLogger | undefined;
  private readonly version: string;
  private readonly maxBodyBytes: number;
  private readonly bindingStore: BindingStore;
  private readonly requestedPort: number;
  private readonly waitControllers = new Set<AbortController>();
  private server: Server | undefined;
  private boundPort = 0;
  private stopping = false;

  constructor(options: BridgeServerOptions) {
    if (!Number.isInteger(options.port) || options.port < 0 || options.port > 65535) {
      throw new RangeError('port must be an integer between 0 and 65535');
    }
    if (typeof options.token !== 'string' || options.token.length === 0) {
      throw new Error('A non-empty Bearer token is required');
    }
    this.requestedPort = options.port;
    this.token = options.token;
    this.adapter = options.adapter;
    this.bindingStore = options.bindingStore;
    this.logger = options.logger;
    this.version = options.version ?? BRIDGE_VERSION;
    this.maxBodyBytes = options.maxBodyBytes ?? DEFAULT_MAX_BODY_BYTES;
  }

  /** Bound port; 0 until start() resolves. */
  get port(): number {
    return this.boundPort;
  }

  async start(): Promise<{ readonly host: '127.0.0.1'; readonly port: number }> {
    if (this.server !== undefined) throw new Error('Bridge server is already started');
    this.stopping = false;
    const server = createServer((request, response) => {
      void this.handleRequest(request, response);
    });
    server.on('clientError', (_error, socket) => {
      if (socket.writable) socket.end('HTTP/1.1 400 Bad Request\r\nConnection: close\r\n\r\n');
    });
    this.server = server;
    try {
      await new Promise<void>((resolve, reject) => {
        const onError = (error: Error): void => {
          server.off('listening', onListening);
          reject(error);
        };
        const onListening = (): void => {
          server.off('error', onError);
          resolve();
        };
        server.once('error', onError);
        server.once('listening', onListening);
        // Only IPv4 loopback. There is deliberately no configurable bind host.
        server.listen(this.requestedPort, '127.0.0.1');
      });
    } catch (error: unknown) {
      this.server = undefined;
      server.close(() => undefined);
      throw error;
    }
    const address = server.address();
    if (address === null || typeof address === 'string') {
      await this.stop();
      throw new Error('Bridge server did not bind to a TCP port');
    }
    this.boundPort = address.port;
    this.logger?.info?.(`dsh-bridge listening on http://127.0.0.1:${this.boundPort}`);
    return { host: '127.0.0.1', port: this.boundPort };
  }

  async stop(): Promise<void> {
    const server = this.server;
    if (server === undefined) return;
    this.stopping = true;
    this.server = undefined;
    this.boundPort = 0;
    for (const controller of this.waitControllers) controller.abort();
    this.waitControllers.clear();
    await new Promise<void>((resolve) => {
      server.close(() => resolve());
      server.closeAllConnections();
    });
  }

  private isAuthorized(request: IncomingMessage): boolean {
    const header = request.headers.authorization;
    if (typeof header !== 'string') return false;
    const match = /^[Bb]earer[ \t]+(\S+)$/.exec(header);
    const provided = match?.[1];
    if (provided === undefined) return false;
    const providedBytes = Buffer.from(provided, 'utf8');
    const expectedBytes = Buffer.from(this.token, 'utf8');
    if (providedBytes.length !== expectedBytes.length) {
      // Perform a same-length comparison so the failure path has no early exit
      // on a matching prefix and does not leak token contents through timing.
      const padded = Buffer.alloc(expectedBytes.length);
      providedBytes.copy(padded, 0, 0, Math.min(providedBytes.length, expectedBytes.length));
      timingSafeEqual(padded, expectedBytes);
      return false;
    }
    return timingSafeEqual(providedBytes, expectedBytes);
  }

  private sendJson(response: ServerResponse, status: number, body: unknown): void {
    if (response.writableEnded || response.destroyed) return;
    const payload = Buffer.from(JSON.stringify(body), 'utf8');
    response.statusCode = status;
    response.setHeader('Content-Type', 'application/json; charset=utf-8');
    response.setHeader('Content-Length', String(payload.length));
    response.setHeader('Cache-Control', 'no-store');
    response.setHeader('X-Content-Type-Options', 'nosniff');
    response.end(payload);
  }

  private methodNotAllowed(response: ServerResponse, allowed: string): void {
    response.setHeader('Allow', allowed);
    this.sendJson(response, 405, { ok: false, error: 'METHOD_NOT_ALLOWED' });
  }

  private async readJsonBody(request: IncomingMessage): Promise<unknown> {
    const contentType = request.headers['content-type'];
    if (typeof contentType !== 'string' || !/^application\/json(?:\s*;|$)/i.test(contentType)) {
      throw new HttpError(415, 'UNSUPPORTED_MEDIA_TYPE', 'Content-Type must be application/json');
    }
    const chunks: Buffer[] = [];
    let total = 0;
    let tooLarge = false;
    for await (const chunk of request) {
      const buffer = Buffer.isBuffer(chunk) ? chunk : Buffer.from(chunk as string);
      total += buffer.length;
      if (total > this.maxBodyBytes) {
        // Stop retaining data but drain the request so the 413 response can be
        // written cleanly instead of resetting the connection mid-upload.
        tooLarge = true;
        chunks.length = 0;
      } else if (!tooLarge) {
        chunks.push(buffer);
      }
    }
    if (tooLarge) throw new HttpError(413, 'PAYLOAD_TOO_LARGE', 'Request body is too large');
    const raw = Buffer.concat(chunks).toString('utf8');
    if (raw.trim() === '') throw new HttpError(400, 'INVALID_JSON', 'Request body must be a JSON object');
    try {
      return JSON.parse(raw) as unknown;
    } catch {
      throw new HttpError(400, 'INVALID_JSON', 'Request body is not valid JSON');
    }
  }

  private async handleRequest(request: IncomingMessage, response: ServerResponse): Promise<void> {
    try {
      if (!isLoopbackAddress(request.socket.remoteAddress) || !isLoopbackHostHeader(request.headers.host, request.socket.localPort)) {
        this.sendJson(response, 403, { ok: false, error: 'FORBIDDEN' });
        return;
      }
      if (request.headers.origin !== undefined) {
        this.sendJson(response, 403, { ok: false, error: 'FORBIDDEN' });
        return;
      }
      if (!this.isAuthorized(request)) {
        response.setHeader('WWW-Authenticate', 'Bearer');
        this.sendJson(response, 401, { ok: false, error: 'UNAUTHORIZED' });
        return;
      }

      const method = request.method ?? '';
      const url = new URL(request.url ?? '/', 'http://127.0.0.1');
      const pathname = url.pathname;

      if (pathname === '/health') {
        if (method !== 'GET') {
          this.methodNotAllowed(response, 'GET');
          return;
        }
        this.sendJson(response, 200, {
          ok: true,
          version: this.version,
          pid: process.pid,
          uptime_sec: Math.max(0, Math.round(process.uptime())),
        });
        return;
      }

      if (pathname === '/sessions') {
        if (method === 'GET') {
          const workspace = url.searchParams.get('workspace');
          const sessions = await this.adapter.listSessions();
          if (workspace === null) {
            this.sendJson(response, 200, { ok: true, sessions });
            return;
          }
          if (workspace.trim() === '') {
            throw new HttpError(400, 'INVALID_REQUEST', '"workspace" must be a non-empty string');
          }
          this.sendJson(response, 200, { ok: true, sessions: filterSessionsByWorkspace(sessions, workspace) });
          return;
        }
        if (method === 'POST') {
          const body = parseCreateSessionBody(await this.readJsonBody(request));
          const result = await this.adapter.createSession(body.workspace, body.title);
          this.sendJson(response, 200, result);
          return;
        }
        this.methodNotAllowed(response, 'GET, POST');
        return;
      }

      if (pathname === '/workspaces') {
        if (method !== 'GET') {
          this.methodNotAllowed(response, 'GET');
          return;
        }
        this.sendJson(response, 200, {
          ok: true,
          workspaces: aggregateWorkspaces(await this.adapter.listSessions()),
        });
        return;
      }

      if (pathname === '/binding') {
        if (method === 'GET') {
          this.sendJson(response, 200, { ok: true, ...this.bindingStore.get() });
          return;
        }
        if (method === 'PUT') {
          const body = parseBindingBody(await this.readJsonBody(request));
          this.sendJson(response, 200, await this.updateBinding(body));
          return;
        }
        this.methodNotAllowed(response, 'GET, PUT');
        return;
      }

      const sendMatch = /^\/sessions\/([^/]+)\/send$/.exec(pathname);
      if (sendMatch !== null) {
        if (method !== 'POST') {
          this.methodNotAllowed(response, 'POST');
          return;
        }
        const sessionId = decodeSessionId(sendMatch[1]);
        const body = parseSendBody(await this.readJsonBody(request));
        const result = await this.adapter.sendPrompt(sessionId, body.prompt, body.requestId);
        this.sendJson(response, 200, result);
        return;
      }

      const waitMatch = /^\/sessions\/([^/]+)\/wait$/.exec(pathname);
      if (waitMatch !== null) {
        if (method !== 'GET') {
          this.methodNotAllowed(response, 'GET');
          return;
        }
        const sessionId = decodeSessionId(waitMatch[1]);
        const timeoutSec = parseTimeoutSec(url.searchParams.get('timeout_sec'));
        const controller = new AbortController();
        this.waitControllers.add(controller);
        const onClose = (): void => {
          if (!response.writableEnded) controller.abort();
        };
        response.once('close', onClose);
        try {
          const result = await this.adapter.waitForSession(sessionId, timeoutSec, controller.signal);
          this.sendJson(response, 200, result);
        } finally {
          response.off('close', onClose);
          this.waitControllers.delete(controller);
        }
        return;
      }

      this.sendJson(response, 404, { ok: false, error: 'NOT_FOUND' });
    } catch (error: unknown) {
      this.handleError(error, response);
    }
  }

  private handleError(error: unknown, response: ServerResponse): void {
    if (response.writableEnded || response.destroyed) return;
    if (error instanceof HttpError) {
      this.sendJson(response, error.status, { ok: false, error: error.code });
      return;
    }
    if (error instanceof SessionNotFoundError) {
      this.sendJson(response, 404, { ok: false, error: 'SESSION_NOT_FOUND' });
      return;
    }
    if (error instanceof SessionBusyError) {
      this.sendJson(response, 409, { ok: false, error: 'SESSION_BUSY' });
      return;
    }
    if (error instanceof WorkspaceNotFoundError) {
      this.sendJson(response, 404, { ok: false, error: 'WORKSPACE_NOT_FOUND' });
      return;
    }
    if (error instanceof InvalidTitleError) {
      const payload: Record<string, unknown> = { ok: false, error: 'INVALID_TITLE' };
      if (error.created !== undefined) {
        payload.session_created = true;
        payload.session_id = error.created.session_id;
        payload.workspace = error.created.workspace;
      }
      this.sendJson(response, 400, payload);
      return;
    }
    if (error instanceof BridgeError) {
      this.logger?.error?.(`dsh-bridge: ${error.code}: ${error.message}`);
      this.sendJson(response, 500, { ok: false, error: 'INTERNAL_ERROR' });
      return;
    }
    if (isAbortError(error)) {
      if (this.stopping) {
        this.sendJson(response, 503, { ok: false, error: 'SHUTTING_DOWN' });
      }
      return;
    }
    const message = error instanceof Error ? error.message : String(error);
    this.logger?.error?.(`dsh-bridge request failed: ${message}`);
    this.sendJson(response, 500, { ok: false, error: 'INTERNAL_ERROR' });
  }

  private async updateBinding(body: ParsedBindingBody): Promise<Record<string, unknown>> {
    if (body.sessionId === null) {
      return { ok: true, ...this.bindingStore.update({ default_session_id: null, default_workspace: null }) };
    }
    const session = await this.adapter.findSession(body.sessionId);
    if (session === undefined) throw new SessionNotFoundError(body.sessionId);

    const sessionWorkspace = session.workspace.trim() === '' ? null : normalizeWorkspacePath(session.workspace);
    let workspace = sessionWorkspace;
    if (body.workspace !== undefined) {
      if (sessionWorkspace !== null && !sameWorkspace(body.workspace, sessionWorkspace)) {
        throw new HttpError(400, 'WORKSPACE_MISMATCH', 'The workspace does not match the target session');
      }
      workspace = normalizeWorkspacePath(body.workspace);
    }
    return {
      ok: true,
      ...this.bindingStore.update({ default_session_id: body.sessionId, default_workspace: workspace }),
    };
  }
}
