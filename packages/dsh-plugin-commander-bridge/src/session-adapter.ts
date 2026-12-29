import { randomUUID } from 'node:crypto';
import { BridgeError, ModelNotFoundError } from './errors.js';
import {
  readModelSelectionProjection,
  type BridgeModelAdapter,
  type BridgeModelInfo,
  type DshModelSelectionLike,
  type ModelSelectionInput,
  type ResolvedModelSelection,
} from './model-adapter.js';
import { normalizeWorkspacePath } from './workspace.js';

export { BridgeError } from './errors.js';

/** Hard upper bound for a single /wait call, in seconds (24 hours). */
export const MAX_TIMEOUT_SEC = 86_400;

/** How many assistant records /wait asks DSH to return for the summary. */
const MAX_WAIT_MESSAGES = 8;

/** Page size used only to confirm that a turn ended during an idle race. */
const EVENTS_PAGE_MESSAGES = 20;

const NO_SIGNAL: AbortSignal = new AbortController().signal;
const USER_TASK_PREVIEW_MAX_LENGTH = 120;
const TASK_PREVIEW_PAGE_MESSAGES = 100;
const TASK_PREVIEW_MAX_PAGES = 10;

// ---------------------------------------------------------------------------
// The subset of the DSH `sessionController` Cordis remote API that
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
      readonly modelSelection?: unknown;
      readonly tokenUsage?: unknown;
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

export interface SessionSelectModelRequestLike {
  readonly sessionId: string;
  readonly provider: string;
  readonly model: string;
  readonly reasoningEffort?: string;
}

export interface SessionSelectModelValueLike {
  readonly selected?: {
    readonly provider?: string;
    readonly model?: string;
    readonly reasoningEffort?: string;
  };
}

export interface SessionProjectionsValueLike {
  readonly kind?: string;
  readonly values?: {
    readonly modelSelection?: unknown;
    readonly tokenUsage?: unknown;
  };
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
  /**
   * Stop, release and erase a stored session (and its owned subagent tree).
   * Present on newer DSH releases; optional so older hosts still load and can
   * report SESSION_DELETE_UNSUPPORTED instead of pretending deletion worked.
   */
  deleteSession?(sessionId: string): Promise<readonly string[]>;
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
  selectModel(request: SessionSelectModelRequestLike): Promise<SessionSelectModelValueLike>;
  /** Present on DSH 0.4.0-rc.2; optional so tests can use a smaller fake. */
  events?(request: SessionEventsRequestLike, signal: AbortSignal): Promise<SessionEventsPageLike>;
  /** Exact projection baseline used only when the list summary omits modelSelection. */
  projections?(
    request: { readonly sessionId: string },
    signal: AbortSignal,
  ): Promise<SessionProjectionsValueLike | null>;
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
  readonly model: string | null;
  readonly model_provider: string | null;
  readonly reasoning_effort: string | null;
  readonly current_task_preview: string;
  /**
   * Cumulative provider-reported token totals carried by DSH's native
   * `tokenUsage` list projection. Omitted when the native row does not carry
   * a valid projection; the bridge never fabricates zeros or asks for an
   * extra projection read.
   */
  readonly token_usage?: SessionTokenUsage;
}

export interface SessionTokenUsage {
  readonly uncached_input_tokens: number;
  readonly output_tokens: number;
  readonly cache_read_tokens: number;
  readonly cache_write_tokens: number;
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
  readonly model: string | null;
  readonly model_provider: string | null;
  readonly reasoning_effort: string | null;
}

export interface BridgeSetSessionModelResult {
  readonly ok: true;
  readonly session_id: string;
  readonly model: string;
  readonly model_provider: string;
  readonly reasoning_effort: string | null;
}

export interface BridgeDeleteSessionResult {
  readonly ok: true;
  readonly session_id: string;
  readonly deleted_session_ids: readonly string[];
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

export class SessionBoundError extends BridgeError {
  constructor(sessionId: string) {
    super('SESSION_BOUND', `Session "${sessionId}" is the current default binding and cannot be deleted`);
    this.name = 'SessionBoundError';
  }
}

export class SessionDeleteUnsupportedError extends BridgeError {
  constructor(sessionId: string) {
    super('SESSION_DELETE_UNSUPPORTED', `Session "${sessionId}" cannot be deleted by this DSH runtime`);
    this.name = 'SessionDeleteUnsupportedError';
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

function errorName(error: unknown): string | undefined {
  if (!isRecord(error)) return undefined;
  return typeof error.name === 'string' ? error.name : undefined;
}

function isStringArray(value: unknown): value is readonly string[] {
  return Array.isArray(value) && value.every((item: unknown) => typeof item === 'string');
}

function isNonNegativeSafeInteger(value: unknown): value is number {
  return typeof value === 'number' && Number.isSafeInteger(value) && value >= 0;
}

/** Read DSH's cumulative token projection without inventing missing buckets. */
function readTokenUsage(value: unknown): SessionTokenUsage | undefined {
  if (!isRecord(value)) return undefined;
  const { uncachedInputTokens, outputTokens, cacheReadTokens, cacheWriteTokens } = value;
  if (
    !isNonNegativeSafeInteger(uncachedInputTokens) ||
    !isNonNegativeSafeInteger(outputTokens) ||
    !isNonNegativeSafeInteger(cacheReadTokens) ||
    !isNonNegativeSafeInteger(cacheWriteTokens)
  ) {
    return undefined;
  }
  return {
    uncached_input_tokens: uncachedInputTokens,
    output_tokens: outputTokens,
    cache_read_tokens: cacheReadTokens,
    cache_write_tokens: cacheWriteTokens,
  };
}

/**
 * Return the text of a human-authored DSH user message, or undefined for any
 * other event/synthetic message. An empty string means it was a human message
 * without text blocks (so preview scanning must not continue to an older turn).
 */
export function extractUserTaskText(record: BridgeHistoryRecordLike): string | undefined {
  if (record.event.type !== 'user/message') return undefined;
  const data = record.event.data;
  if (!isRecord(data)) return undefined;
  const source = data.source;
  if (!isRecord(source) || source.kind !== 'user') return undefined;
  const content = data.content;
  if (!Array.isArray(content)) return '';
  const parts: string[] = [];
  for (const block of content) {
    if (isRecord(block) && block.type === 'text' && typeof block.text === 'string') parts.push(block.text);
  }
  return parts.join('\n');
}

/** First non-empty line, whitespace-collapsed, with a code-point-safe cap. */
export function firstLineTaskPreview(text: string): string {
  const line =
    text
      .split(/\r?\n/)
      .map((candidate) => candidate.replace(/\s+/g, ' ').trim())
      .find((candidate) => candidate !== '') ?? '';
  const characters = [...line];
  if (characters.length <= USER_TASK_PREVIEW_MAX_LENGTH) return line;
  return `${characters.slice(0, USER_TASK_PREVIEW_MAX_LENGTH - 1).join('').trimEnd()}…`;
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
    typeof value.observeState === 'function' &&
    typeof value.selectModel === 'function'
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
  private readonly switchingModels = new Set<string>();
  private readonly deleting = new Set<string>();

  constructor(
    private readonly controller: DshSessionControllerLike,
    private readonly workspaces: DshWorkspaceRegistryLike,
    private readonly models: BridgeModelAdapter,
    private readonly options: { readonly logger?: BridgeLogger } = {},
  ) {}

  isBusy(sessionId: string): boolean {
    return this.active.has(sessionId) || this.switchingModels.has(sessionId) || this.deleting.has(sessionId);
  }

  /** True while a deletion is in flight; binding must not target such a session. */
  isDeleting(sessionId: string): boolean {
    return this.deleting.has(sessionId);
  }

  dispose(): void {
    this.active.clear();
    this.switchingModels.clear();
    this.deleting.clear();
  }

  /** Desensitized view of DSH's current native model catalog. */
  async listModels(): Promise<readonly BridgeModelInfo[]> {
    return await this.models.listModels();
  }

  private mapError(error: unknown, sessionId: string): unknown {
    if (error instanceof BridgeError) return error;
    const code = errorCode(error);
    if (code === 'session/not-found') return new SessionNotFoundError(sessionId);
    if (code === 'session/agent-busy') return new SessionBusyError(sessionId);
    if (code === 'session/title-invalid') return new InvalidTitleError();
    return error;
  }

  private mapDeleteError(error: unknown, sessionId: string): unknown {
    if (error instanceof BridgeError) return error;
    const code = errorCode(error);
    const name = errorName(error);
    if (code === 'session/not-found' || name === 'WorkspaceUnknownSessionError') {
      return new SessionNotFoundError(sessionId);
    }
    if (
      name === 'SessionAlreadyOwnedError' ||
      name === 'WorkspaceSessionReleaseTimeoutError'
    ) {
      return new SessionBusyError(sessionId);
    }
    if (
      name === 'WorkspaceSessionDeleteUnsupportedError' ||
      name === 'WorkspaceSessionDeleteOriginError'
    ) {
      return new SessionDeleteUnsupportedError(sessionId);
    }
    return this.mapError(error, sessionId);
  }

  async listSessions(signal: AbortSignal = NO_SIGNAL): Promise<readonly SessionListItem[]> {
    try {
      const value = await this.controller.list({}, signal);
      let fallbackDefault: Promise<DshModelSelectionLike | undefined> | undefined;
      const defaultSelection = (): Promise<DshModelSelectionLike | undefined> => {
        fallbackDefault ??= this.defaultModelSelection();
        return fallbackDefault;
      };
      return await Promise.all(
        value.items.map(async (item) => {
          const recorded = await this.currentSelectionFor(item, signal);
          const selection = recorded ?? (await defaultSelection());
          const currentTaskPreview = await this.currentTaskPreviewFor(item.sessionId, signal);
          const tokenUsage = readTokenUsage(item.projections?.values?.tokenUsage);
          return {
            id: item.sessionId,
            title: item.projections?.values?.title ?? '',
            workspace: item.cwd ?? '',
            status: item.running ? 'running' : 'idle',
            updated_at: item.updatedAt,
            model: selection?.model ?? null,
            model_provider: selection?.provider ?? null,
            reasoning_effort: selection?.reasoningEffort ?? null,
            current_task_preview: currentTaskPreview,
            ...(tokenUsage === undefined ? {} : { token_usage: tokenUsage }),
          };
        }),
      );
    } catch (error: unknown) {
      throw this.mapError(error, '');
    }
  }

  /**
   * Read the current model route from DSH's own `modelSelection` projection.
   * The list summary normally carries it; exact projections are a fallback for
   * older or migration-cached sessions whose summary omitted the key.
   */
  private async currentSelectionFor(
    item: SessionSummaryLike,
    signal: AbortSignal,
  ): Promise<DshModelSelectionLike | undefined> {
    const values = item.projections?.values;
    if (values !== undefined && Object.hasOwn(values, 'modelSelection')) {
      return readModelSelectionProjection(values.modelSelection);
    }
    if (this.controller.projections === undefined) return undefined;
    try {
      const baseline = await this.controller.projections({ sessionId: item.sessionId }, signal);
      return readModelSelectionProjection(baseline?.values?.modelSelection);
    } catch (error: unknown) {
      if (signal.aborted) throw error;
      const message = error instanceof Error ? error.message : String(error);
      this.options.logger?.warn?.(`dsh-bridge: model projection unavailable for ${item.sessionId}: ${message}`);
      return undefined;
    }
  }

  /**
   * Find the newest human-authored user message without activating the session.
   * DSH event pages are chronological; scan from the end and page backwards
   * when a turn produced more records than one page. A preview failure must
   * not fail the session list.
   */
  private async currentTaskPreviewFor(sessionId: string, signal: AbortSignal): Promise<string> {
    if (this.controller.events === undefined) return '';
    let beforeSeq: number | undefined;
    let throughSeq: number | undefined;
    try {
      for (let page = 0; page < TASK_PREVIEW_MAX_PAGES; page += 1) {
        const result = await this.controller.events(
          {
            address: { kind: 'session', sessionId },
            ...(beforeSeq === undefined ? {} : { beforeSeq }),
            ...(throughSeq === undefined ? {} : { throughSeq }),
            maxMessages: TASK_PREVIEW_PAGE_MESSAGES,
          },
          signal,
        );
        // DSH event pages are chronological (oldest -> newest). Scan from the
        // end so the newest human prompt wins, then page backwards if needed.
        for (let index = result.records.length - 1; index >= 0; index -= 1) {
          const record = result.records[index];
          if (record === undefined) continue;
          const text = extractUserTaskText(record);
          if (text !== undefined) return firstLineTaskPreview(text);
        }
        if (result.hasMore !== true || result.records.length === 0) break;
        const oldest = result.records[0];
        if (oldest === undefined) break;
        const oldestSeq = oldest.event.seq;
        if (beforeSeq !== undefined && oldestSeq >= beforeSeq) break;
        beforeSeq = oldestSeq;
        throughSeq = result.cursor;
      }
    } catch (error: unknown) {
      if (signal.aborted) throw error;
      const message = error instanceof Error ? error.message : String(error);
      this.options.logger?.warn?.(`dsh-bridge: task preview unavailable for ${sessionId}: ${message}`);
    }
    return '';
  }

  /**
   * Effective model for a session without a recorded selection: DSH falls back
   * to the catalog default for unconfigured sessions, so the public list does
   * the same instead of reporting a misleading null.
   */
  private async defaultModelSelection(): Promise<DshModelSelectionLike | undefined> {
    try {
      const models = await this.models.listModels();
      const selected = models.find((model) => model.is_default);
      return selected === undefined ? undefined : { provider: selected.provider, model: selected.id };
    } catch (error: unknown) {
      const message = error instanceof Error ? error.message : String(error);
      this.options.logger?.warn?.(`dsh-bridge: default model unavailable: ${message}`);
      return undefined;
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
  async createSession(
    workspace: string,
    title?: string,
    selection?: ModelSelectionInput,
  ): Promise<BridgeCreateSessionResult> {
    let resolvedSelection: ResolvedModelSelection | undefined;
    if (selection !== undefined) {
      try {
        resolvedSelection = await this.models.resolveSelection(selection);
      } catch (error: unknown) {
        throw this.mapError(error, '');
      }
    }
    const reportedSelection = resolvedSelection ?? (await this.defaultModelSelection());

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

    let selectedModel: string | null = null;
    let selectedProvider: string | null = null;
    let selectedEffort: string | null = null;
    if (resolvedSelection !== undefined) {
      try {
        await this.controller.selectModel({
          sessionId: created.sessionId,
          provider: resolvedSelection.provider,
          model: resolvedSelection.model,
          ...(resolvedSelection.reasoningEffort === undefined
            ? {}
            : { reasoningEffort: resolvedSelection.reasoningEffort }),
        });
      } catch (error: unknown) {
        if (errorCode(error) === 'session/model-unavailable') {
          throw new ModelNotFoundError(resolvedSelection.model);
        }
        throw this.mapError(error, created.sessionId);
      }
      selectedModel = resolvedSelection.model;
      selectedProvider = resolvedSelection.provider;
      selectedEffort = resolvedSelection.reasoningEffort ?? null;
    } else {
      selectedModel = reportedSelection?.model ?? null;
      selectedProvider = reportedSelection?.provider ?? null;
    }
    return {
      ok: true,
      session_id: created.sessionId,
      title: acceptedTitle,
      workspace: canonicalWorkspace,
      status: 'idle',
      model: selectedModel,
      model_provider: selectedProvider,
      reasoning_effort: selectedEffort,
    };
  }

  /**
   * Change a session's model only while it is idle. The bridge's local active
   * turn and model-switch reservations close the in-process races; DSH state
   * is checked again immediately before the native selectModel call.
   */
  async setSessionModel(
    sessionId: string,
    selection: ModelSelectionInput,
  ): Promise<BridgeSetSessionModelResult> {
    if (this.isBusy(sessionId)) {
      throw new SessionBusyError(sessionId);
    }
    this.switchingModels.add(sessionId);
    try {
      try {
        const state = await this.controller.state({ sessionId }, NO_SIGNAL);
        if (state.running) throw new SessionBusyError(sessionId);
      } catch (error: unknown) {
        throw this.mapError(error, sessionId);
      }

      let resolved: ResolvedModelSelection;
      try {
        resolved = await this.models.resolveSelection(selection);
      } catch (error: unknown) {
        throw this.mapError(error, sessionId);
      }

      try {
        const state = await this.controller.state({ sessionId }, NO_SIGNAL);
        if (state.running) throw new SessionBusyError(sessionId);
        await this.controller.selectModel({
          sessionId,
          provider: resolved.provider,
          model: resolved.model,
          ...(resolved.reasoningEffort === undefined
            ? {}
            : { reasoningEffort: resolved.reasoningEffort }),
        });
      } catch (error: unknown) {
        if (errorCode(error) === 'session/model-unavailable') throw new ModelNotFoundError(selection.model);
        throw this.mapError(error, sessionId);
      }

      return {
        ok: true,
        session_id: sessionId,
        model: resolved.model,
        model_provider: resolved.provider,
        reasoning_effort: resolved.reasoningEffort ?? null,
      };
    } finally {
      this.switchingModels.delete(sessionId);
    }
  }

  /**
   * Delete an idle, non-bound session through DSH's native workspace deletion.
   * The binding guard is supplied by the caller and re-checked after every
   * await, while the local reservation blocks sends and model switches. Never
   * reports success unless DSH confirms the root session was removed.
   */
  async deleteSession(
    sessionId: string,
    assertDeletable: () => void = () => undefined,
  ): Promise<BridgeDeleteSessionResult> {
    if (this.isBusy(sessionId)) throw new SessionBusyError(sessionId);
    this.deleting.add(sessionId);
    try {
      try {
        const state = await this.controller.state({ sessionId }, NO_SIGNAL);
        if (state.running) throw new SessionBusyError(sessionId);
      } catch (error: unknown) {
        throw this.mapError(error, sessionId);
      }
      assertDeletable();

      const nativeDelete = this.workspaces.deleteSession;
      if (typeof nativeDelete !== 'function') throw new SessionDeleteUnsupportedError(sessionId);

      let deleted: unknown;
      try {
        deleted = await nativeDelete.call(this.workspaces, sessionId);
      } catch (error: unknown) {
        throw this.mapDeleteError(error, sessionId);
      }
      if (!isStringArray(deleted) || !deleted.includes(sessionId)) {
        throw new BridgeError(
          'SESSION_DELETE_FAILED',
          `DSH did not confirm deletion of session "${sessionId}"`,
        );
      }
      return { ok: true, session_id: sessionId, deleted_session_ids: deleted };
    } finally {
      this.deleting.delete(sessionId);
    }
  }

  /**
   * Reserve a turn, record DSH's cursor baseline, and enqueue the prompt.
   * The returned turn_id is the requestId generated here (or supplied by the
   * caller); DSH 0.4.0-rc.2 prompt only returns `{ accepted: true }`.
   */
  async sendPrompt(sessionId: string, prompt: string, requestId?: string): Promise<BridgeSendResult> {
    if (this.isBusy(sessionId)) {
      throw new SessionBusyError(sessionId);
    }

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
