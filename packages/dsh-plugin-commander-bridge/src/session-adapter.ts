import { randomUUID } from 'node:crypto';
import { normalizeWorkspacePath } from './workspace.js';

/** Hard upper bound for a single /wait call, in seconds (24 hours). */
export const MAX_TIMEOUT_SEC = 86_400;

/** How many assistant records /wait asks DSH to return for the summary. */
const MAX_WAIT_MESSAGES = 8;

/** Page size used only to confirm that a turn ended during an idle race. */
const EVENTS_PAGE_MESSAGES = 20;

const NO_SIGNAL: AbortSignal = new AbortController().signal;

// ---------------------------------------------------------------------------
// The subset of the DSH 0.4.0-rc.2 `sessionController` Cordis remote API that
// this bridge calls. The shapes below intentionally mirror the verified
// `dsh-api-session-controller` request/value contracts. They are structural so
// this open-source package does not depend on a private DSH package path.
// ---------------------------------------------------------------------------

export interface SessionStateLike {
  readonly cursor: number;
  readonly active: boolean;
  readonly running: boolean;
  readonly pendingInput: readonly string[];
}

export interface SessionSummaryLike {
  readonly sessionId: string;
  readonly running: boolean;
  readonly updatedAt: number;
  readonly cwd?: string;
  readonly projections?: {
    readonly values?: {
      readonly title?: string | null;
    };
  };
}

export interface SessionListValueLike {
  readonly items: readonly SessionSummaryLike[];
}

export interface BridgeEventLike {
  readonly type: string;
  readonly seq: number;
  readonly time?: number;
  readonly data?: unknown;
  readonly surfaceOp?: unknown;
}

export interface BridgeHistoryRecordLike {
  readonly type: string;
  readonly event: BridgeEventLike;
}

export interface SessionWaitValueLike {
  readonly reason: 'idle' | 'input-required' | 'timeout';
  readonly state: SessionStateLike;
  readonly output: {
    readonly records: readonly BridgeHistoryRecordLike[];
    readonly truncated?: boolean;
  };
}

export interface SessionWaitRequestLike {
  readonly sessionId: string;
  readonly timeoutMs?: number;
  readonly afterSeq?: number;
  readonly maxMessages?: number;
}

export interface SessionPromptRequestLike {
  readonly requestId: string;
  readonly sessionId: string;
  readonly mode: 'queue' | 'steer';
  readonly content: readonly { readonly type: 'text'; readonly text: string }[];
}

export interface SessionCreateRequestLike {
  readonly workspaceId?: string;
  readonly cwd?: string;
  readonly sessionId?: string;
  readonly agentPreset?: string;
}

export interface SessionCreateValueLike {
  readonly sessionId: string;
  readonly agentPreset?: string;
}

export interface SessionRenameRequestLike {
  readonly sessionId: string;
  readonly title: string;
}

export interface SessionRenameValueLike {
  readonly title: string;
  readonly seq: number;
}

/** Structural subset of DSH's durable Workspace entity. */
export interface DshWorkspaceLike {
  readonly id: string;
  readonly defaultEnvironmentId?: string;
}

/** Structural subset of DSH's workspaceRegistry service used by the bridge. */
export interface DshWorkspaceRegistryLike {
  create(path: string, title?: string): Promise<DshWorkspaceLike>;
  /** The real registry exposes the main directory of each workspace environment. */
  readonly environments?: {
    mainDirectory(id: string): string;
  };
}

export interface SessionEventsRequestLike {
  readonly address: { readonly kind: 'session'; readonly sessionId: string };
  readonly throughSeq?: number;
  readonly beforeSeq?: number;
  readonly maxMessages?: number;
}

export interface SessionEventsPageLike {
  readonly records: readonly BridgeHistoryRecordLike[];
  readonly hasMore?: boolean;
  readonly cursor?: number;
}

export interface DshSessionControllerLike {
  create(request: SessionCreateRequestLike): Promise<SessionCreateValueLike>;
  rename(request: SessionRenameRequestLike): Promise<SessionRenameValueLike>;
  list(request: { readonly cursor?: string }, signal: AbortSignal): Promise<SessionListValueLike>;
  state(request: { readonly sessionId: string }, signal: AbortSignal): Promise<SessionStateLike>;
  prompt(request: SessionPromptRequestLike, signal: AbortSignal): Promise<{ readonly accepted: true }>;
  wait(request: SessionWaitRequestLike, signal: AbortSignal): Promise<SessionWaitValueLike>;
  observeState(request: { readonly sessionId: string }, signal: AbortSignal): AsyncIterable<SessionStateLike>;
  /** Present on DSH 0.4.0-rc.2; optional so tests can use a smaller fake. */
  events?(request: SessionEventsRequestLike, signal: AbortSignal): Promise<SessionEventsPageLike>;
}

export interface BridgeLogger {
  info?(message: string): void;
  warn?(message: string): void;
  error?(message: string): void;
}

export interface SessionListItem {
  readonly id: string;
  readonly title: string;
  readonly workspace: string;
  readonly status: 'idle' | 'running';
  readonly updated_at: number;
}

export interface BridgeSendResult {
  readonly ok: true;
  readonly session_id: string;
  readonly turn_id: string;
  readonly status: 'running';
}

export interface BridgeCreateSessionResult {
  readonly ok: true;
  readonly session_id: string;
  readonly title: string;
  readonly workspace: string;
  readonly status: 'idle';
}

export interface BridgeWaitResult {
  readonly ok: true;
  readonly session_id: string;
  readonly status: 'idle' | 'running';
  readonly completed: boolean;
  readonly elapsed_sec: number;
  readonly last_assistant_message?: string;
  readonly timed_out?: boolean;
  readonly input_required?: boolean;
  readonly pending_input?: readonly string[];
}

export class BridgeError extends Error {
  constructor(
    readonly code: string,
    message: string,
  ) {
    super(message);
    this.name = 'BridgeError';
  }
}

export class SessionNotFoundError extends BridgeError {
  constructor(sessionId: string) {
    super('SESSION_NOT_FOUND', `Session "${sessionId}" was not found`);
    this.name = 'SessionNotFoundError';
  }
}

export class SessionBusyError extends BridgeError {
  constructor(sessionId: string) {
    super('SESSION_BUSY', `Session "${sessionId}" is already running`);
    this.name = 'SessionBusyError';
  }
}

export class WorkspaceNotFoundError extends BridgeError {
  constructor(workspace: string) {
    super('WORKSPACE_NOT_FOUND', `Workspace directory "${workspace}" is not accessible`);
    this.name = 'WorkspaceNotFoundError';
  }
}

export class InvalidTitleError extends BridgeError {
  constructor(readonly created?: { readonly session_id: string; readonly workspace: string }) {
    super('INVALID_TITLE', 'Session title must contain visible characters');
    this.name = 'InvalidTitleError';
  }
}

interface ActiveTurn {
  readonly requestId: string;
  readonly startedAt: number;
  readonly ready: Promise<void>;
  readonly markReady: () => void;
  baselineSeq: number | null;
}

function isRecord(value: unknown): value is Record<string, unknown> {
  return typeof value === 'object' && value !== null && !Array.isArray(value);
}

function errorCode(error: unknown): string | undefined {
  if (!isRecord(error)) return undefined;
  return typeof error.code === 'string' ? error.code : undefined;
}

function elapsedSeconds(startedAt: number): number {
  return Number(((Date.now() - startedAt) / 1000).toFixed(3));
}

/** Runtime capability check for the Cordis service resolved by `inject`. */
export function isDshSessionControllerLike(value: unknown): value is DshSessionControllerLike {
  if (!isRecord(value)) return false;
  return (
    typeof value.create === 'function' &&
    typeof value.rename === 'function' &&
    typeof value.list === 'function' &&
    typeof value.state === 'function' &&
    typeof value.prompt === 'function' &&
    typeof value.wait === 'function' &&
    typeof value.observeState === 'function'
  );
}

export function isDshWorkspaceRegistryLike(value: unknown): value is DshWorkspaceRegistryLike {
  return isRecord(value) && typeof value.create === 'function';
}

/**
 * Extract visible text from a DSH `assistant/message` history record.
 * Event data: `{ turn, step, message: { role: 'assistant', content: ContentBlock[] } }`.
 */
export function extractAssistantMessageText(record: BridgeHistoryRecordLike): string {
  if (record.event.type !== 'assistant/message') return '';
  const data = record.event.data;
  if (!isRecord(data)) return '';
  const message = data.message;
  if (!isRecord(message) || message.role !== 'assistant') return '';
  const content = message.content;
  if (!Array.isArray(content)) return '';
  const parts: string[] = [];
  for (const block of content) {
    if (isRecord(block) && block.type === 'text' && typeof block.text === 'string') {
      parts.push(block.text);
    }
  }
  return parts.join('\n').trim();
}

/** DSH returns `assistant/message` records newest-first; pick the latest text. */
export function lastAssistantMessage(records: readonly BridgeHistoryRecordLike[]): string {
  for (const record of records) {
    const text = extractAssistantMessageText(record);
    if (text !== '') return text;
  }
  return '';
}

/**
 * Sends prompts to DSH sessions and waits for their turns to complete.
 *
 * Concurrency model: a successful /send occupies an in-memory active-turn slot
 * until a /wait observes completion. This prevents two Antigravity callers (or
 * a retry after timeout) from injecting a second prompt into a session that is
 * still running. The slot is released on prompt failure; it is intentionally
 * kept on wait timeout or input-required until a later wait observes the end.
 */
export class BridgeSessionAdapter {
  private readonly active = new Map<string, ActiveTurn>();

  constructor(
    private readonly controller: DshSessionControllerLike,
    private readonly workspaces: DshWorkspaceRegistryLike,
  ) {}

  isBusy(sessionId: string): boolean {
    return this.active.has(sessionId);
  }

  dispose(): void {
    this.active.clear();
  }

  private mapError(error: unknown, sessionId: string): unknown {
    if (error instanceof BridgeError) return error;
    const code = errorCode(error);
    if (code === 'session/not-found') return new SessionNotFoundError(sessionId);
    if (code === 'session/agent-busy') return new SessionBusyError(sessionId);
    if (code === 'session/title-invalid') return new InvalidTitleError();
    return error;
  }

  async listSessions(signal: AbortSignal = NO_SIGNAL): Promise<readonly SessionListItem[]> {
    try {
      const value = await this.controller.list({}, signal);
      return value.items.map((item) => ({
        id: item.sessionId,
        title: item.projections?.values?.title ?? '',
        workspace: item.cwd ?? '',
        status: item.running ? 'running' : 'idle',
        updated_at: item.updatedAt,
      }));
    } catch (error: unknown) {
      throw this.mapError(error, '');
    }
  }

  /** Return one session's public row, or undefined when it does not exist. */
  async findSession(sessionId: string, signal: AbortSignal = NO_SIGNAL): Promise<SessionListItem | undefined> {
    const sessions = await this.listSessions(signal);
    return sessions.find((session) => session.id === sessionId);
  }

  /**
   * Create an ordinary Session inside a registered project and optionally set
   * its user-visible title. `workspaceRegistry.create` returns the existing
   * workspace for a known directory, or registers an existing directory on
   * first use; `sessionController.create({ workspaceId })` then attaches the
   * new Session to that workspace (unlike create({ cwd })).
   */
  async createSession(workspace: string, title?: string): Promise<BridgeCreateSessionResult> {
    let workspaceEntity: DshWorkspaceLike;
    try {
      workspaceEntity = await this.workspaces.create(workspace);
    } catch {
      throw new WorkspaceNotFoundError(workspace);
    }

    let canonicalWorkspace = normalizeWorkspacePath(workspace);
    const environmentId = workspaceEntity.defaultEnvironmentId;
    if (environmentId !== undefined && this.workspaces.environments !== undefined) {
      try {
        canonicalWorkspace = normalizeWorkspacePath(this.workspaces.environments.mainDirectory(environmentId));
      } catch {
        // The Session is attached by workspaceId; only the returned display
        // path is less canonical if the environment lookup is unavailable.
      }
    }

    let created: SessionCreateValueLike;
    try {
      created = await this.controller.create({ workspaceId: workspaceEntity.id });
    } catch (error: unknown) {
      throw this.mapError(error, '');
    }

    let acceptedTitle = '';
    if (title !== undefined) {
      try {
        acceptedTitle = (await this.controller.rename({ sessionId: created.sessionId, title })).title;
      } catch (error: unknown) {
        const mapped = this.mapError(error, created.sessionId);
        if (mapped instanceof InvalidTitleError) {
          // The session already exists at this point. Surface its id so callers
          // can bind or inspect it instead of creating a duplicate session.
          throw new InvalidTitleError({ session_id: created.sessionId, workspace: canonicalWorkspace });
        }
        throw mapped;
      }
    }
    return {
      ok: true,
      session_id: created.sessionId,
      title: acceptedTitle,
      workspace: canonicalWorkspace,
      status: 'idle',
    };
  }

  /**
   * Reserve a turn, record DSH's cursor baseline, and enqueue the prompt.
   * The returned turn_id is the requestId generated here (or supplied by the
   * caller); DSH 0.4.0-rc.2 prompt only returns `{ accepted: true }`.
   */
  async sendPrompt(sessionId: string, prompt: string, requestId?: string): Promise<BridgeSendResult> {
    if (this.active.has(sessionId)) throw new SessionBusyError(sessionId);

    const turnId = requestId ?? randomUUID();
    let resolveReady: (() => void) | undefined;
    const ready = new Promise<void>((resolve) => {
      resolveReady = resolve;
    });
    const markReady = (): void => {
      if (resolveReady !== undefined) {
        const release = resolveReady;
        resolveReady = undefined;
        release();
      }
    };
    const turn: ActiveTurn = {
      requestId: turnId,
      startedAt: Date.now(),
      ready,
      markReady,
      baselineSeq: null,
    };
    // The reservation is synchronous, so a concurrent send sees it before its
    // own first await and is rejected with 409 SESSION_BUSY.
    this.active.set(sessionId, turn);

    let keep = false;
    try {
      const state = await this.controller.state({ sessionId }, NO_SIGNAL);
      if (state.running) throw new SessionBusyError(sessionId);
      turn.baselineSeq = state.cursor;
      turn.markReady();
      const accepted = await this.controller.prompt(
        {
          requestId: turnId,
          sessionId,
          mode: 'queue',
          content: [{ type: 'text', text: prompt }],
        },
        NO_SIGNAL,
      );
      if (accepted.accepted !== true) {
        throw new BridgeError('PROMPT_REJECTED', `Session "${sessionId}" did not accept the prompt`);
      }
      keep = true;
      return { ok: true, session_id: sessionId, turn_id: turnId, status: 'running' };
    } catch (error: unknown) {
      throw this.mapError(error, sessionId);
    } finally {
      if (!keep) {
        if (this.active.get(sessionId) === turn) this.active.delete(sessionId);
        turn.markReady();
      }
    }
  }

  /**
   * Wait for the session to become idle. For a tracked turn the wait starts at
   * the cursor captured before prompting, so records from earlier turns are
   * never mistaken for this turn's answer. Untracked waits (for example a
   * session started from the desktop UI) use DSH's default cursor.
   */
  async waitForSession(sessionId: string, timeoutSec: number, signal?: AbortSignal): Promise<BridgeWaitResult> {
    if (!Number.isFinite(timeoutSec) || timeoutSec <= 0 || timeoutSec > MAX_TIMEOUT_SEC) {
      throw new RangeError(`timeout_sec must be greater than 0 and at most ${MAX_TIMEOUT_SEC}`);
    }
    const startedAt = Date.now();
    const deadline = startedAt + timeoutSec * 1000;

    let turn = this.active.get(sessionId);
    if (turn !== undefined && turn.baselineSeq === null) {
      if (signal?.aborted === true) signal.throwIfAborted();
      await turn.ready;
      if (signal?.aborted === true) signal.throwIfAborted();
      turn = this.active.get(sessionId);
    }

    try {
      if (turn !== undefined && turn.baselineSeq !== null) {
        return await this.waitTracked(sessionId, turn, deadline, startedAt, signal);
      }
      return await this.waitUntracked(sessionId, deadline, startedAt, signal);
    } catch (error: unknown) {
      throw this.mapError(error, sessionId);
    }
  }

  private async waitUntracked(
    sessionId: string,
    deadline: number,
    startedAt: number,
    signal: AbortSignal | undefined,
  ): Promise<BridgeWaitResult> {
    const remaining = Math.floor(deadline - Date.now());
    if (remaining <= 0) return this.timeoutResult(sessionId, startedAt);
    const outcome = await this.controller.wait(
      {
        sessionId,
        timeoutMs: remaining,
        maxMessages: MAX_WAIT_MESSAGES,
      },
      signal ?? NO_SIGNAL,
    );
    if (outcome.reason === 'timeout') return this.timeoutResult(sessionId, startedAt);
    if (outcome.reason === 'input-required') {
      return this.inputRequiredResult(sessionId, outcome.state.pendingInput, startedAt);
    }
    return {
      ok: true,
      session_id: sessionId,
      status: 'idle',
      completed: true,
      elapsed_sec: elapsedSeconds(startedAt),
      last_assistant_message: lastAssistantMessage(outcome.output.records),
    };
  }

  private async waitTracked(
    sessionId: string,
    turn: ActiveTurn,
    deadline: number,
    startedAt: number,
    signal: AbortSignal | undefined,
  ): Promise<BridgeWaitResult> {
    const baseline = turn.baselineSeq ?? 0;
    let sawRunning = false;

    for (;;) {
      const remaining = Math.floor(deadline - Date.now());
      if (remaining <= 0) return this.timeoutResult(sessionId, startedAt);

      const current = await this.controller.state({ sessionId }, signal ?? NO_SIGNAL);
      if (current.running) sawRunning = true;

      const outcome = await this.controller.wait(
        {
          sessionId,
          timeoutMs: remaining,
          afterSeq: baseline,
          maxMessages: MAX_WAIT_MESSAGES,
        },
        signal ?? NO_SIGNAL,
      );
      if (outcome.reason === 'timeout') return this.timeoutResult(sessionId, startedAt);
      if (outcome.reason === 'input-required') {
        return this.inputRequiredResult(sessionId, outcome.state.pendingInput, startedAt);
      }

      const records = outcome.output.records;
      // DSH's wait can report idle before a just-enqueued prompt has started
      // (the agent's maintenance phase). Require evidence that our turn really
      // ran: visible assistant records, an observed running state, or a
      // turn/end event after the pre-prompt cursor.
      let completed = records.length > 0 || sawRunning;
      if (!completed) completed = await this.hasTurnEndedAfter(sessionId, baseline, outcome.state, signal);
      if (completed) {
        if (this.active.get(sessionId) === turn) this.active.delete(sessionId);
        return {
          ok: true,
          session_id: sessionId,
          status: 'idle',
          completed: true,
          elapsed_sec: elapsedSeconds(startedAt),
          last_assistant_message: lastAssistantMessage(records),
        };
      }

      const activity = await this.waitForActivity(sessionId, outcome.state.cursor, deadline, signal);
      if (activity === 'timeout') return this.timeoutResult(sessionId, startedAt);
    }
  }

  private async hasTurnEndedAfter(
    sessionId: string,
    baseline: number,
    state: SessionStateLike,
    signal: AbortSignal | undefined,
  ): Promise<boolean> {
    if (this.controller.events === undefined) return false;
    const page = await this.controller.events(
      {
        address: { kind: 'session', sessionId },
        throughSeq: state.cursor,
        maxMessages: EVENTS_PAGE_MESSAGES,
      },
      signal ?? NO_SIGNAL,
    );
    return page.records.some((record) => record.event.type === 'turn/end' && record.event.seq > baseline);
  }

  /**
   * Event-driven wait for the prompt to leave maintenance and begin running
   * (or for the cursor to advance). No polling and no artificial sleep.
   */
  private async waitForActivity(
    sessionId: string,
    cursor: number,
    deadline: number,
    signal: AbortSignal | undefined,
  ): Promise<'activity' | 'timeout'> {
    const remaining = Math.floor(deadline - Date.now());
    if (remaining <= 0) return 'timeout';
    const timeoutSignal = AbortSignal.timeout(remaining);
    const combined = signal === undefined ? timeoutSignal : AbortSignal.any([signal, timeoutSignal]);
    const iterator = this.controller.observeState({ sessionId }, combined)[Symbol.asyncIterator]();
    try {
      for (;;) {
        const next = await iterator.next();
        if (next.done === true) return 'timeout';
        if (next.value.running || next.value.cursor > cursor) return 'activity';
      }
    } catch (error: unknown) {
      if (signal?.aborted === true) throw error;
      if (timeoutSignal.aborted) return 'timeout';
      throw error;
    } finally {
      try {
        await iterator.return?.();
      } catch {
        // Observation cleanup is best-effort; the underlying listener already
        // removed itself if the signal aborted the generator.
      }
    }
  }

  private timeoutResult(sessionId: string, startedAt: number): BridgeWaitResult {
    return {
      ok: true,
      session_id: sessionId,
      status: 'running',
      completed: false,
      timed_out: true,
      elapsed_sec: elapsedSeconds(startedAt),
    };
  }

  private inputRequiredResult(sessionId: string, pendingInput: readonly string[], startedAt: number): BridgeWaitResult {
    return {
      ok: true,
      session_id: sessionId,
      status: 'running',
      completed: false,
      timed_out: false,
      input_required: true,
      pending_input: [...pendingInput],
      elapsed_sec: elapsedSeconds(startedAt),
    };
  }
}
