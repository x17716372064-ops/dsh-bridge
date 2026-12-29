import type {
  BridgeHistoryRecordLike,
  DshSessionControllerLike,
  SessionProjectionsValueLike,
  SessionEventsPageLike,
  SessionEventsRequestLike,
  SessionListValueLike,
  SessionCreateRequestLike,
  SessionCreateValueLike,
  SessionPromptRequestLike,
  SessionRenameRequestLike,
  SessionRenameValueLike,
  SessionSelectModelRequestLike,
  SessionSelectModelValueLike,
  SessionStateLike,
  SessionWaitRequestLike,
  SessionWaitValueLike,
} from '../src/session-adapter.js';
import type {
  DshModelCatalogLike,
  DshModelControllerLike,
  DshModelSelectionLike,
} from '../src/model-adapter.js';

export const REMOTE_NOT_FOUND = 'session/not-found';
export const REMOTE_BUSY = 'session/agent-busy';

function remoteError(code: string): Error {
  const error = new Error(code) as Error & { code: string };
  error.code = code;
  return error;
}

export function abortError(): Error {
  const error = new Error('This operation was aborted') as Error & { code: string };
  error.name = 'AbortError';
  error.code = 'ABORT_ERR';
  return error;
}

function throwIfAborted(signal: AbortSignal): void {
  if (signal.aborted) throw abortError();
}

function assistantRecord(seq: number, text: string): BridgeHistoryRecordLike {
  return {
    type: 'event',
    event: {
      type: 'assistant/message',
      seq,
      time: Date.now(),
      data: {
        turn: 1,
        step: 1,
        message: {
          id: `assistant-${seq}`,
          role: 'assistant',
          content: [{ type: 'text', text }],
        },
      },
    },
  };
}

function turnEndRecord(seq: number): BridgeHistoryRecordLike {
  return {
    type: 'event',
    event: { type: 'turn/end', seq, time: Date.now(), data: { reason: 'completed' } },
  };
}

function userRecord(seq: number, text: string, sourceKind = 'user'): BridgeHistoryRecordLike {
  return {
    type: 'event',
    event: {
      type: 'user/message',
      seq,
      time: Date.now(),
      data: {
        id: `user-${seq}`,
        role: 'user',
        source: { kind: sourceKind },
        content: text === '' ? [] : [{ type: 'text', text }],
      },
    },
  };
}

export interface FakeSessionOptions {
  readonly title?: string | null;
  readonly cwd?: string;
  readonly running?: boolean;
  readonly updatedAt?: number;
  readonly startDelayMs?: number;
  readonly completeOnPromptWithEmptyTurn?: boolean;
  readonly model?: DshModelSelectionLike | null;
  readonly tokenUsage?: unknown;
}

export interface FakeSession {
  readonly sessionId: string;
  title: string | null;
  cwd: string;
  updatedAt: number;
  cursor: number;
  running: boolean;
  active: boolean;
  pendingInput: string[];
  modelSelection: DshModelSelectionLike | null;
  readonly tokenUsage?: unknown;
  readonly records: BridgeHistoryRecordLike[];
  readonly events: BridgeHistoryRecordLike[];
  readonly startDelayMs: number;
  readonly completeOnPromptWithEmptyTurn: boolean;
}

/**
 * A controllable in-memory stand-in for DSH 0.4.0-rc.2's sessionController.
 * It mirrors the real wait/observeState contracts: event-driven (no polling),
 * newest-first assistant records after afterSeq, and remote error codes.
 */
export class FakeDshController implements DshSessionControllerLike, DshModelControllerLike {
  readonly sessions = new Map<string, FakeSession>();
  readonly promptRequests: SessionPromptRequestLike[] = [];
  readonly createRequests: SessionCreateRequestLike[] = [];
  readonly renameRequests: SessionRenameRequestLike[] = [];
  readonly waitRequests: SessionWaitRequestLike[] = [];
  readonly selectModelRequests: SessionSelectModelRequestLike[] = [];
  readonly workspaceDirectories = new Map<string, string>();
  modelCatalog: DshModelCatalogLike = {
    default: { provider: 'main', model: 'model-a' },
    groups: [
      {
        id: 'main',
        name: 'Main Provider',
        models: [
          {
            id: 'model-a',
            name: 'Alpha',
            reasoning: {
              efforts: [
                { id: 'low', name: 'Low' },
                { id: 'high', name: 'High' },
              ],
              defaultEffort: 'high',
            },
          },
          { id: 'model-b', name: 'Beta' },
        ],
      },
      {
        id: 'alt',
        name: 'Alt Provider',
        models: [{ id: 'model-c', name: 'Gamma' }],
      },
    ],
  };
  private readonly waiters = new Map<string, Set<() => void>>();
  private readonly timers = new Set<NodeJS.Timeout>();
  private createdCounter = 0;

  addSession(sessionId: string, options: FakeSessionOptions = {}): void {
    this.sessions.set(sessionId, {
      sessionId,
      title: options.title === undefined ? `Title ${sessionId}` : options.title,
      cwd: options.cwd ?? 'C:/workspace/sample',
      updatedAt: options.updatedAt ?? 1_700_000_000_000,
      cursor: 0,
      running: options.running ?? false,
      active: true,
      pendingInput: [],
      modelSelection: options.model ?? null,
      ...(options.tokenUsage === undefined ? {} : { tokenUsage: options.tokenUsage }),
      records: [],
      events: [],
      startDelayMs: options.startDelayMs ?? 0,
      completeOnPromptWithEmptyTurn: options.completeOnPromptWithEmptyTurn ?? false,
    });
  }

  session(sessionId: string): FakeSession {
    return this.require(sessionId);
  }

  /** Seed an answer from an older turn; a tracked wait must never return it. */
  seedAssistantRecord(sessionId: string, text: string): number {
    const session = this.require(sessionId);
    session.cursor += 1;
    session.records.push(assistantRecord(session.cursor, text));
    session.updatedAt += 1;
    return session.cursor;
  }

  /** Seed a user-authored task message without starting a turn. */
  seedUserMessage(sessionId: string, text: string, sourceKind = 'user'): number {
    const session = this.require(sessionId);
    session.cursor += 1;
    session.events.push(userRecord(session.cursor, text, sourceKind));
    session.updatedAt += 1;
    return session.cursor;
  }

  /** Finish the running turn with an assistant answer and a turn/end event. */
  complete(sessionId: string, text: string): void {
    const session = this.require(sessionId);
    session.cursor += 1;
    session.records.push(assistantRecord(session.cursor, text));
    session.cursor += 1;
    session.events.push(turnEndRecord(session.cursor));
    session.running = false;
    session.updatedAt = Date.now();
    this.notify(sessionId);
  }

  markInputRequired(sessionId: string, input: readonly string[]): void {
    const session = this.require(sessionId);
    session.pendingInput = [...input];
    this.notify(sessionId);
  }

  clearPendingInput(sessionId: string): void {
    const session = this.require(sessionId);
    session.pendingInput = [];
    this.notify(sessionId);
  }

  dispose(): void {
    for (const timer of this.timers) clearTimeout(timer);
    this.timers.clear();
    for (const set of this.waiters.values()) {
      for (const wake of [...set]) wake();
    }
    this.waiters.clear();
  }

  async create(request: SessionCreateRequestLike): Promise<SessionCreateValueLike> {
    this.createRequests.push(request);
    this.createdCounter += 1;
    const sessionId = request.sessionId ?? `created-${this.createdCounter}`;
    const cwd =
      request.workspaceId !== undefined
        ? (this.workspaceDirectories.get(request.workspaceId) ?? `C:/workspace/${request.workspaceId}`)
        : (request.cwd ?? 'C:/workspace/sample');
    this.addSession(sessionId, { title: null, cwd });
    return { sessionId };
  }

  async rename(request: SessionRenameRequestLike): Promise<SessionRenameValueLike> {
    this.renameRequests.push(request);
    const session = this.require(request.sessionId);
    const title = request.title.replace(/[\u200B-\u200D\uFEFF]/g, '').trim();
    if (title === '') throw remoteError('session/title-invalid');
    session.title = title;
    session.cursor += 1;
    session.updatedAt += 1;
    return { title, seq: session.cursor };
  }

  async list(_request: { readonly cursor?: string }, signal: AbortSignal): Promise<SessionListValueLike> {
    throwIfAborted(signal);
    return {
      items: [...this.sessions.values()].map((session) => ({
        sessionId: session.sessionId,
        running: session.running,
        updatedAt: session.updatedAt,
        cwd: session.cwd,
        projections: {
          values: {
            title: session.title,
            modelSelection: { lastUsed: session.modelSelection, next: session.modelSelection },
            ...(session.tokenUsage === undefined ? {} : { tokenUsage: session.tokenUsage }),
          },
        },
      })),
    };
  }

  async projections(
    request: { readonly sessionId: string },
    signal: AbortSignal,
  ): Promise<SessionProjectionsValueLike | null> {
    throwIfAborted(signal);
    const session = this.sessions.get(request.sessionId);
    if (session === undefined) return null;
    return {
      kind: 'sequenced',
      values: {
        modelSelection: { lastUsed: session.modelSelection, next: session.modelSelection },
        ...(session.tokenUsage === undefined ? {} : { tokenUsage: session.tokenUsage }),
      },
    };
  }

  async catalog(): Promise<DshModelCatalogLike> {
    return this.modelCatalog;
  }

  async selectModel(request: SessionSelectModelRequestLike): Promise<SessionSelectModelValueLike> {
    this.selectModelRequests.push(request);
    const session = this.require(request.sessionId);
    const model = this.findCatalogModel(request.provider, request.model);
    if (model === undefined) throw remoteError('session/model-unavailable');
    if (
      request.reasoningEffort !== undefined &&
      !model.reasoning?.efforts.some((effort) => effort.id === request.reasoningEffort)
    ) {
      throw remoteError('session/model-unavailable');
    }
    session.modelSelection = {
      provider: request.provider,
      model: request.model,
      ...(request.reasoningEffort === undefined ? {} : { reasoningEffort: request.reasoningEffort }),
    };
    session.updatedAt += 1;
    return { selected: session.modelSelection };
  }

  async state(request: { readonly sessionId: string }, signal: AbortSignal): Promise<SessionStateLike> {
    throwIfAborted(signal);
    return this.snapshot(this.require(request.sessionId));
  }

  async prompt(
    request: SessionPromptRequestLike,
    signal: AbortSignal,
  ): Promise<{ readonly accepted: true }> {
    throwIfAborted(signal);
    const session = this.require(request.sessionId);
    this.promptRequests.push(request);
    if (session.running) throw remoteError(REMOTE_BUSY);

    const text = request.content
      .filter((block) => block.type === 'text')
      .map((block) => block.text)
      .join('\n');
    session.cursor += 1;
    session.events.push(userRecord(session.cursor, text));

    if (session.completeOnPromptWithEmptyTurn) {
      // Simulates a turn that ends without any visible assistant text while the
      // waiter is already looking at an idle snapshot (the events check path).
      session.cursor += 1;
      session.events.push(turnEndRecord(session.cursor));
      session.running = false;
      session.updatedAt = Date.now();
      this.notify(session.sessionId);
      return { accepted: true };
    }

    const start = (): void => {
      const current = this.sessions.get(session.sessionId);
      if (current === undefined || current.running) return;
      current.running = true;
      current.updatedAt = Date.now();
      this.notify(current.sessionId);
    };

    if (session.startDelayMs > 0) {
      // Simulates the short maintenance window in which DSH has accepted the
      // prompt but the agent has not flipped to running yet.
      const timer = setTimeout(() => {
        this.timers.delete(timer);
        start();
      }, session.startDelayMs);
      this.timers.add(timer);
    } else {
      start();
    }
    return { accepted: true };
  }

  async wait(request: SessionWaitRequestLike, signal: AbortSignal): Promise<SessionWaitValueLike> {
    throwIfAborted(signal);
    this.waitRequests.push(request);
    const afterSeq = request.afterSeq ?? -1;
    const maxMessages = request.maxMessages;
    const deadline = Date.now() + (request.timeoutMs ?? 30_000);
    for (;;) {
      throwIfAborted(signal);
      const session = this.require(request.sessionId);
      const records = this.recordsAfter(session, afterSeq, maxMessages);
      const state = this.snapshot(session);
      if (session.pendingInput.length > 0) {
        return { reason: 'input-required', state, output: { records, truncated: false } };
      }
      if (!session.running) {
        return { reason: 'idle', state, output: { records, truncated: false } };
      }
      const remaining = deadline - Date.now();
      if (remaining <= 0) {
        return { reason: 'timeout', state, output: { records, truncated: false } };
      }
      const outcome = await this.nextChange(request.sessionId, signal, remaining);
      if (outcome === 'timeout') {
        return { reason: 'timeout', state: this.snapshot(this.require(request.sessionId)), output: { records, truncated: false } };
      }
    }
  }

  async *observeState(
    request: { readonly sessionId: string },
    signal: AbortSignal,
  ): AsyncGenerator<SessionStateLike> {
    for (;;) {
      throwIfAborted(signal);
      const session = this.require(request.sessionId);
      yield this.snapshot(session);
      // Wake on the next state transition (or abort), never by polling.
      await this.nextChange(request.sessionId, signal);
    }
  }

  async events(request: SessionEventsRequestLike, signal: AbortSignal): Promise<SessionEventsPageLike> {
    throwIfAborted(signal);
    const session = this.require(request.address.sessionId);
    const limit = Math.max(1, request.maxMessages ?? 100);
    let records = [...session.events].sort((left, right) => left.event.seq - right.event.seq);
    if (request.throughSeq !== undefined) {
      records = records.filter((record) => record.event.seq <= (request.throughSeq ?? 0));
    }
    if (request.beforeSeq !== undefined) {
      records = records.filter((record) => record.event.seq < (request.beforeSeq ?? 0));
    }
    return {
      records: records.slice(-limit),
      hasMore: records.length > limit,
      cursor: session.cursor,
    };
  }

  private require(sessionId: string): FakeSession {
    const session = this.sessions.get(sessionId);
    if (session === undefined) throw remoteError(REMOTE_NOT_FOUND);
    return session;
  }

  private findCatalogModel(
    provider: string,
    model: string,
  ): { readonly reasoning?: { readonly efforts: readonly { readonly id: string }[] } } | undefined {
    const group = this.modelCatalog.groups.find((candidate) => candidate.id === provider);
    return group?.models.find((candidate) => candidate.id === model);
  }

  private snapshot(session: FakeSession): SessionStateLike {
    return {
      cursor: session.cursor,
      active: session.active,
      running: session.running,
      pendingInput: [...session.pendingInput],
    };
  }

  private recordsAfter(
    session: FakeSession,
    afterSeq: number,
    maxMessages: number | undefined,
  ): BridgeHistoryRecordLike[] {
    const records = session.records
      .filter((record) => record.event.seq > afterSeq)
      .sort((left, right) => right.event.seq - left.event.seq);
    return maxMessages === undefined ? records : records.slice(0, Math.max(0, maxMessages));
  }

  private notify(sessionId: string): void {
    const set = this.waiters.get(sessionId);
    if (set === undefined) return;
    for (const wake of [...set]) wake();
  }

  private nextChange(sessionId: string, signal: AbortSignal, timeoutMs?: number): Promise<'changed' | 'timeout'> {
    return new Promise<'changed' | 'timeout'>((resolve, reject) => {
      if (signal.aborted) {
        reject(abortError());
        return;
      }
      let timer: NodeJS.Timeout | undefined;
      let set = this.waiters.get(sessionId);
      if (set === undefined) {
        set = new Set();
        this.waiters.set(sessionId, set);
      }
      const wake = (): void => {
        cleanup();
        resolve('changed');
      };
      const onAbort = (): void => {
        cleanup();
        reject(abortError());
      };
      const cleanup = (): void => {
        if (timer !== undefined) clearTimeout(timer);
        set?.delete(wake);
        signal.removeEventListener('abort', onAbort);
      };
      set.add(wake);
      signal.addEventListener('abort', onAbort, { once: true });
      if (timeoutMs !== undefined) {
        timer = setTimeout(() => {
          cleanup();
          resolve('timeout');
        }, Math.max(0, timeoutMs));
      }
    });
  }
}
