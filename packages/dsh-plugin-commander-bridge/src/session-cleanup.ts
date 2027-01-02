import type { AutoCleanupStore, BindingStore, BridgeAutoCleanupPolicy } from './config.js';
import {
  BridgeError,
  SessionDeleteScopeMismatchError,
  SessionDeleteScopeUnverifiedError,
  SessionBoundError,
  SessionBusyError,
  SessionDeleteUnsupportedError,
  SessionNotFoundError,
  type BridgeLogger,
  type BridgeSessionAdapter,
  type CleanupSessionMetadata,
} from './session-adapter.js';
import { sameWorkspace, workspaceKey } from './workspace.js';

export const INITIAL_CLEANUP_DELAY_MS = 15_000;
/** Newly created bridge sessions cannot be auto-deleted for this long. */
export const NEW_SESSION_PROTECTION_MS = 60_000;
const MS_PER_DAY = 86_400_000;
const MS_PER_MINUTE = 60_000;

export interface BridgeCleanupCandidate {
  readonly session_id: string;
  readonly title: string;
  readonly workspace: string;
  readonly updated_at: number;
}

export interface BridgeCleanupSkippedItem {
  readonly session_id: string;
  readonly reason: string;
}

export interface BridgeCleanupErrorItem {
  readonly session_id: string;
  readonly error: string;
  /** Present when a native delete removed ids outside the pre-delete scope. */
  readonly unexpected_session_ids?: readonly string[];
  /** Present when the native delete reported fewer ids than the verified scope. */
  readonly missing_session_ids?: readonly string[];
}

export interface BridgeCleanupResult {
  readonly ok: true;
  readonly dry_run: boolean;
  readonly skipped_disabled: boolean;
  readonly policy: BridgeAutoCleanupPolicy;
  readonly candidates: readonly BridgeCleanupCandidate[];
  readonly deleted_session_ids: readonly string[];
  /** Ids soft-archived during this run because native deletion was unavailable. */
  readonly archived_session_ids: readonly string[];
  readonly archived_count: number;
  readonly skipped: readonly BridgeCleanupSkippedItem[];
  readonly errors: readonly BridgeCleanupErrorItem[];
  readonly unsupported: boolean;
  readonly ran_at: number;
}

export interface BridgeCleanupStatus {
  readonly policy: BridgeAutoCleanupPolicy;
  readonly managed_count: number;
  readonly last_result: BridgeCleanupResult | null;
}

export interface RunCleanupOptions {
  readonly dryRun?: boolean;
  readonly workspace?: string;
  readonly ignoreEnabled?: boolean;
  readonly reason?: string;
  /**
   * When supplied on a real manual run, only these confirmed ids are deleted.
   * The effective deletion set is this set intersected with the current
   * qualified candidate set.
   */
  readonly confirmedSessionIds?: readonly string[];
  /** Ids protected for this sweep only (for example a just-created session). */
  readonly excludeSessionIds?: readonly string[];
}

export interface BridgeSessionCleanupServiceOptions {
  readonly adapter: Pick<BridgeSessionAdapter, 'listCleanupMetadata' | 'deleteSession'>;
  readonly bindingStore: BindingStore;
  readonly cleanupStore: AutoCleanupStore;
  readonly logger?: BridgeLogger;
  readonly now?: () => number;
  readonly initialDelayMs?: number;
}

/** A scope member (root or cascaded descendant) is no longer cleanup-eligible. */
class CleanupScopeMemberIneligibleError extends Error {
  constructor(
    readonly scopeSessionId: string,
    readonly reason: string,
  ) {
    super(`Scope member "${scopeSessionId}" is not eligible for cleanup: ${reason}`);
    this.name = 'CleanupScopeMemberIneligibleError';
  }
}

interface CleanupGuardContext {
  readonly generation: number;
  readonly ignoreEnabled: boolean | undefined;
  readonly workspace?: string;
  readonly excludeSessionIds: ReadonlySet<string>;
  readonly confirmedSet: ReadonlySet<string> | undefined;
  /** Scan-time metadata for every session, used to detect mid-run changes. */
  readonly scanSessions: ReadonlyMap<string, CleanupSessionMetadata>;
}

class CleanupAbortedError extends Error {
  constructor(readonly reason: 'disposed' | 'policy_disabled') {
    super(reason);
    this.name = 'CleanupAbortedError';
  }
}

function describeError(error: unknown): string {
  return error instanceof Error ? error.message : String(error);
}

/**
 * Automatically deletes stale, idle, unbound DSH sessions that were created or
 * explicitly bound through dsh-bridge. User-created sessions that are not in
 * `managed_session_ids` are never touched.
 *
 * Deletion happens only when a workspace has more than `keep_per_workspace`
 * managed sessions AND the older session has been idle for at least
 * `max_age_days`. Explicit runs are serialized so a preview and a real cleanup
 * never reuse each other's result; best-effort timer/create/bind triggers may
 * skip when a sweep is already queued or running.
 */
export class BridgeSessionCleanupService {
  private readonly adapter: Pick<BridgeSessionAdapter, 'listCleanupMetadata' | 'deleteSession'>;
  private readonly bindingStore: BindingStore;
  private readonly cleanupStore: AutoCleanupStore;
  private readonly logger: BridgeLogger | undefined;
  private readonly now: () => number;
  private readonly initialDelayMs: number;

  private lastResult: BridgeCleanupResult | null = null;
  private initialTimer: ReturnType<typeof setTimeout> | null = null;
  private intervalTimer: ReturnType<typeof setInterval> | null = null;
  private disposed = false;
  private generation = 0;
  private queueTail: Promise<void> = Promise.resolve();
  private pendingRuns = 0;
  private activeRuns = 0;
  private readonly protectedUntil = new Map<string, number>();

  constructor(options: BridgeSessionCleanupServiceOptions) {
    this.adapter = options.adapter;
    this.bindingStore = options.bindingStore;
    this.cleanupStore = options.cleanupStore;
    this.logger = options.logger;
    this.now = options.now ?? (() => Date.now());
    this.initialDelayMs = options.initialDelayMs ?? INITIAL_CLEANUP_DELAY_MS;
  }

  getStatus(): BridgeCleanupStatus {
    return {
      policy: this.cleanupStore.getPolicy(),
      managed_count: this.cleanupStore.getManagedSessionIds().length,
      last_result: this.lastResult,
    };
  }

  getLastResult(): BridgeCleanupResult | null {
    return this.lastResult;
  }

  /** Soft-archived session ids, read from the shared persistent store. */
  getArchivedSessionIds(): readonly string[] {
    return this.cleanupStore.getArchivedSessionIds();
  }

  /** Remove an id from the soft archive (idempotent). */
  unarchiveSession(sessionId: string): readonly string[] {
    return this.cleanupStore.unarchiveSession(sessionId);
  }

  /**
   * Persist a managed id. `protectMs` protects a just-created session from
   * automatic cleanup for the supplied duration, even when keep is zero.
   */
  trackSession(sessionId: string, protectMs = 0): void {
    try {
      this.cleanupStore.trackManagedSession(sessionId);
    } catch (error: unknown) {
      this.logger?.warn?.(`dsh-bridge: failed to track managed session ${sessionId}: ${describeError(error)}`);
    }
    if (protectMs > 0) this.protectedUntil.set(sessionId, this.now() + protectMs);
  }

  untrackSession(sessionId: string): void {
    this.untrackSessionList([sessionId]);
  }

  /** Remove every id returned by a native delete (including cascaded descendants). */
  untrackSessions(sessionIds: readonly string[]): void {
    this.untrackSessionList(sessionIds);
  }

  /**
   * Persist a validated policy patch. Changing the interval re-arms the
   * periodic sweep immediately so the new cadence takes effect without a
   * plugin reload.
   */
  updatePolicy(patch: Partial<BridgeAutoCleanupPolicy>): BridgeAutoCleanupPolicy {
    const policy = this.cleanupStore.updatePolicy(patch);
    if (patch.interval_minutes !== undefined) this.reschedule();
    return policy;
  }

  start(): void {
    if (this.disposed) return;
    this.clearTimers();
    this.initialTimer = setTimeout(() => {
      this.initialTimer = null;
      this.scheduleCleanup('startup');
    }, this.initialDelayMs);
    this.initialTimer.unref?.();
    this.armInterval();
  }

  reschedule(): void {
    if (this.disposed) return;
    if (this.intervalTimer !== null) {
      clearInterval(this.intervalTimer);
      this.intervalTimer = null;
    }
    this.armInterval();
  }

  dispose(): void {
    this.disposed = true;
    this.generation += 1;
    this.clearTimers();
    this.protectedUntil.clear();
  }

  /**
   * Fire-and-forget cleanup trigger used after session create/bind and by the
   * periodic sweep timer. It never waits for queued work and never propagates
   * errors to callers. Auto sweeps explicitly opt into real deletion and the
   * enabled policy check.
   */
  scheduleCleanup(reason: string, workspace?: string, excludeSessionIds?: readonly string[]): void {
    if (this.disposed || this.activeRuns > 0 || this.pendingRuns > 0) return;
    void this.runCleanup({
      reason,
      dryRun: false,
      ignoreEnabled: false,
      ...(workspace === undefined ? {} : { workspace }),
      ...(excludeSessionIds === undefined || excludeSessionIds.length === 0
        ? {}
        : { excludeSessionIds }),
    }).catch((error: unknown) => {
      this.logger?.warn?.(`dsh-bridge: auto-cleanup (${reason}) failed: ${describeError(error)}`);
    });
  }

  /**
   * Serialize explicit runs. Each caller waits for the previous run, then
   * executes with its own parameters and receives its own result; a real
   * deletion in workspace A can never be returned to a preview in workspace B.
   */
  async runCleanup(options: RunCleanupOptions = {}): Promise<BridgeCleanupResult> {
    this.pendingRuns += 1;
    const previous = this.queueTail;
    let release!: () => void;
    this.queueTail = new Promise<void>((resolve) => {
      release = resolve;
    });
    await previous;
    this.pendingRuns -= 1;
    this.activeRuns += 1;
    try {
      return await this.executeCleanup(options);
    } finally {
      this.activeRuns -= 1;
      release();
    }
  }

  private armInterval(): void {
    let intervalMinutes = 60;
    try {
      intervalMinutes = this.cleanupStore.getPolicy().interval_minutes;
    } catch (error: unknown) {
      this.logger?.warn?.(`dsh-bridge: failed to read cleanup policy for timer: ${describeError(error)}`);
    }
    this.intervalTimer = setInterval(() => {
      this.scheduleCleanup('interval');
    }, intervalMinutes * MS_PER_MINUTE);
    this.intervalTimer.unref?.();
  }

  private clearTimers(): void {
    if (this.initialTimer !== null) {
      clearTimeout(this.initialTimer);
      this.initialTimer = null;
    }
    if (this.intervalTimer !== null) {
      clearInterval(this.intervalTimer);
      this.intervalTimer = null;
    }
  }

  private isProtected(sessionId: string, now: number): boolean {
    const until = this.protectedUntil.get(sessionId);
    return until !== undefined && until > now;
  }

  /**
   * Pure candidate selection. Used both for the initial scan and again right
   * before every native delete so retention eligibility is re-checked from
   * fresh metadata and the latest policy.
   */
  private planCandidates(input: {
    readonly sessions: readonly CleanupSessionMetadata[];
    readonly managedIds: readonly string[];
    readonly archivedSessionIds: readonly string[];
    readonly policy: BridgeAutoCleanupPolicy;
    readonly boundSessionId: string | null;
    readonly now: number;
    readonly workspace?: string;
    readonly excludeSessionIds: ReadonlySet<string>;
  }): { candidates: BridgeCleanupCandidate[]; skipped: BridgeCleanupSkippedItem[] } {
    const managedSet = new Set(input.managedIds);
    const archivedSet = new Set(input.archivedSessionIds);
    const groups = new Map<string, CleanupSessionMetadata[]>();
    const skipped: BridgeCleanupSkippedItem[] = [];

    for (const session of input.sessions) {
      if (!managedSet.has(session.id)) continue;
      // Archived sessions are hidden from active retention and never re-cleaned.
      if (archivedSet.has(session.id)) continue;
      if (input.workspace !== undefined && !sameWorkspace(session.workspace, input.workspace)) {
        continue;
      }
      if (session.workspace.trim() === '') {
        skipped.push({ session_id: session.id, reason: 'missing_workspace' });
        continue;
      }
      if (!Number.isFinite(session.updated_at)) {
        skipped.push({ session_id: session.id, reason: 'invalid_timestamp' });
        continue;
      }
      const key = workspaceKey(session.workspace);
      const bucket = groups.get(key);
      if (bucket === undefined) {
        groups.set(key, [session]);
      } else {
        bucket.push(session);
      }
    }

    const maxAgeMs = input.policy.max_age_days * MS_PER_DAY;
    const candidates: BridgeCleanupCandidate[] = [];

    for (const bucket of groups.values()) {
      bucket.sort((a, b) => {
        if (b.updated_at !== a.updated_at) return b.updated_at - a.updated_at;
        return a.id < b.id ? -1 : a.id > b.id ? 1 : 0;
      });
      for (let index = input.policy.keep_per_workspace; index < bucket.length; index += 1) {
        const session = bucket[index];
        if (session === undefined) continue;
        if (input.excludeSessionIds.has(session.id) || this.isProtected(session.id, input.now)) {
          skipped.push({ session_id: session.id, reason: 'protected_new_session' });
          continue;
        }
        if (input.boundSessionId !== null && session.id === input.boundSessionId) {
          skipped.push({ session_id: session.id, reason: 'bound' });
          continue;
        }
        if (session.status !== 'idle') {
          skipped.push({ session_id: session.id, reason: 'busy' });
          continue;
        }
        if (input.now - session.updated_at < maxAgeMs) {
          continue;
        }
        candidates.push({
          session_id: session.id,
          title: session.title,
          workspace: session.workspace,
          updated_at: session.updated_at,
        });
      }
    }
    return { candidates, skipped };
  }

  private assertRunActive(generation: number, ignoreEnabled: boolean | undefined): void {
    if (this.disposed || this.generation !== generation) {
      throw new CleanupAbortedError('disposed');
    }
    if (ignoreEnabled !== true && this.cleanupStore.getPolicy().enabled !== true) {
      throw new CleanupAbortedError('policy_disabled');
    }
  }

  /**
   * Why `scopeSessionId` may no longer be deleted, or undefined when it still
   * satisfies every cleanup qualification. The same rules apply to the root
   * and to every cascaded descendant: a root's deletion scope is never allowed
   * to carry along a member that the scan would not have selected.
   */
  private scopeMemberIneligibleReason(
    scopeSessionId: string,
    freshSessions: readonly CleanupSessionMetadata[],
    latestPlan: { readonly candidates: readonly BridgeCleanupCandidate[] },
    context: CleanupGuardContext,
    latestPolicy: BridgeAutoCleanupPolicy,
    latestManagedIds: readonly string[],
    latestArchivedIds: readonly string[],
    boundSessionId: string | null,
    now: number,
  ): string | undefined {
    const fresh = freshSessions.find((session) => session.id === scopeSessionId);
    if (fresh === undefined) return 'not_found';
    const scanned = context.scanSessions.get(scopeSessionId);
    if (scanned === undefined) return 'changed_since_scan';
    if (fresh.updated_at !== scanned.updated_at || !sameWorkspace(fresh.workspace, scanned.workspace)) {
      return 'changed_since_scan';
    }
    if (!latestManagedIds.includes(scopeSessionId)) return 'not_managed';
    if (latestArchivedIds.includes(scopeSessionId)) return 'archived';
    if (fresh.workspace.trim() === '') return 'missing_workspace';
    if (!Number.isFinite(fresh.updated_at)) return 'invalid_timestamp';
    if (context.workspace !== undefined && !sameWorkspace(fresh.workspace, context.workspace)) {
      return 'workspace_mismatch';
    }
    if (boundSessionId === scopeSessionId) return 'bound';
    if (context.excludeSessionIds.has(scopeSessionId) || this.isProtected(scopeSessionId, now)) {
      return 'protected_new_session';
    }
    if (fresh.status !== 'idle') return 'busy';
    if (context.confirmedSet !== undefined && !context.confirmedSet.has(scopeSessionId)) {
      return 'not_confirmed';
    }
    if (now - fresh.updated_at < latestPolicy.max_age_days * MS_PER_DAY) return 'not_expired';
    if (!latestPlan.candidates.some((entry) => entry.session_id === scopeSessionId)) return 'retained';
    return undefined;
  }

  /**
   * Re-check every member of the delete scope against a fresh lightweight
   * listing before the irreversible native call. Throws
   * CleanupScopeMemberIneligibleError naming the first ineligible member.
   */
  private async assertScopeStillDeletable(
    scopeSessionIds: readonly string[],
    context: CleanupGuardContext,
  ): Promise<void> {
    this.assertRunActive(context.generation, context.ignoreEnabled);
    const freshSessions = await this.adapter.listCleanupMetadata();
    this.assertRunActive(context.generation, context.ignoreEnabled);
    const latestPolicy = this.cleanupStore.getPolicy();
    const latestManagedIds = this.cleanupStore.getManagedSessionIds();
    const latestArchivedIds = this.cleanupStore.getArchivedSessionIds();
    const boundSessionId = this.bindingStore.get().default_session_id;
    const now = this.now();
    const latestPlan = this.planCandidates({
      sessions: freshSessions,
      managedIds: latestManagedIds,
      archivedSessionIds: latestArchivedIds,
      policy: latestPolicy,
      boundSessionId,
      now,
      ...(context.workspace === undefined ? {} : { workspace: context.workspace }),
      excludeSessionIds: context.excludeSessionIds,
    });
    for (const scopeSessionId of new Set(scopeSessionIds)) {
      const reason = this.scopeMemberIneligibleReason(
        scopeSessionId,
        freshSessions,
        latestPlan,
        context,
        latestPolicy,
        latestManagedIds,
        latestArchivedIds,
        boundSessionId,
        now,
      );
      if (reason !== undefined) {
        throw new CleanupScopeMemberIneligibleError(scopeSessionId, reason);
      }
    }
  }

  private async executeCleanup(options: RunCleanupOptions): Promise<BridgeCleanupResult> {
    const ranAt = this.now();
    const dryRun = options.dryRun === true;
    const policy = this.cleanupStore.getPolicy();

    if (this.disposed) {
      const result: BridgeCleanupResult = {
        ok: true,
        dry_run: dryRun,
        skipped_disabled: false,
        policy,
        candidates: [],
        deleted_session_ids: [],
        archived_session_ids: [],
        archived_count: 0,
        skipped: [],
        errors: [],
        unsupported: false,
        ran_at: ranAt,
      };
      this.lastResult = result;
      return result;
    }

    if (!dryRun && options.ignoreEnabled !== true && !policy.enabled) {
      const result: BridgeCleanupResult = {
        ok: true,
        dry_run: false,
        skipped_disabled: true,
        policy,
        candidates: [],
        deleted_session_ids: [],
        archived_session_ids: [],
        archived_count: 0,
        skipped: [],
        errors: [],
        unsupported: false,
        ran_at: ranAt,
      };
      this.lastResult = result;
      return result;
    }

    const managedIds = this.cleanupStore.getManagedSessionIds();
    if (managedIds.length === 0) {
      const result: BridgeCleanupResult = {
        ok: true,
        dry_run: dryRun,
        skipped_disabled: false,
        policy,
        candidates: [],
        deleted_session_ids: [],
        archived_session_ids: [],
        archived_count: 0,
        skipped: [],
        errors: [],
        unsupported: false,
        ran_at: ranAt,
      };
      this.lastResult = result;
      return result;
    }

    const sessions = await this.adapter.listCleanupMetadata();
    const boundSessionId = this.bindingStore.get().default_session_id;
    const archivedIdsAtScan = this.cleanupStore.getArchivedSessionIds();

    // On full sweeps, drop stale managed ids that no longer exist in DSH.
    if (options.workspace === undefined && !dryRun) {
      const liveIds = new Set(sessions.map((session) => session.id));
      const missingIds = managedIds.filter((id) => !liveIds.has(id));
      if (missingIds.length > 0) this.untrackSessionList(missingIds);
    }

    const scanNow = this.now();
    for (const [sessionId, until] of this.protectedUntil) {
      if (until <= scanNow) this.protectedUntil.delete(sessionId);
    }
    const excludeSessionIds = new Set(options.excludeSessionIds ?? []);
    const plan = this.planCandidates({
      sessions,
      managedIds: this.cleanupStore.getManagedSessionIds(),
      archivedSessionIds: archivedIdsAtScan,
      policy,
      boundSessionId,
      now: scanNow,
      ...(options.workspace === undefined ? {} : { workspace: options.workspace }),
      excludeSessionIds,
    });
    const candidates = plan.candidates;
    const skipped: BridgeCleanupSkippedItem[] = [...plan.skipped];

    const confirmedSet =
      options.confirmedSessionIds === undefined ? undefined : new Set(options.confirmedSessionIds);
    const targets =
      confirmedSet === undefined
        ? candidates
        : candidates.filter((candidate) => confirmedSet.has(candidate.session_id));

    const deletedIds: string[] = [];
    const archivedIds: string[] = [];
    const errors: BridgeCleanupErrorItem[] = [];
    const untrackedIds: string[] = [];
    let unsupported = false;
    const generation = this.generation;
    const guardContext: CleanupGuardContext = {
      generation,
      ignoreEnabled: options.ignoreEnabled,
      ...(options.workspace === undefined ? {} : { workspace: options.workspace }),
      excludeSessionIds,
      confirmedSet,
      scanSessions: new Map(sessions.map((session) => [session.id, session])),
    };

    if (!dryRun) {
      let unsupportedLogged = false;
      /**
       * Soft-archive fallback for a candidate whose native deletion could not
       * run safely. Re-validates against fresh metadata so a session that
       * became running, bound, protected, unmanaged or retained is never
       * archived. Synchronous persistence follows the final await with no
       * interleaving await, closing the bind/run race window.
       */
      const archiveFallback = async (sessionId: string, reason: string): Promise<boolean> => {
        try {
          await this.assertScopeStillDeletable([sessionId], guardContext);
        } catch (error: unknown) {
          if (error instanceof CleanupAbortedError) {
            skipped.push({ session_id: sessionId, reason: error.reason });
            return false;
          }
          if (error instanceof CleanupScopeMemberIneligibleError) {
            if (error.reason === 'not_found') untrackedIds.push(error.scopeSessionId);
            skipped.push({ session_id: sessionId, reason: error.reason });
            return true;
          }
          const message = describeError(error);
          errors.push({ session_id: sessionId, error: message });
          this.logger?.warn?.(`dsh-bridge: cleanup failed to re-validate ${sessionId} for soft archive: ${message}`);
          return true;
        }
        try {
          const archived = this.cleanupStore.archiveSessions([sessionId]);
          if (!archived.includes(sessionId)) {
            const message = 'archived_session_ids did not retain the candidate';
            errors.push({ session_id: sessionId, error: message });
            this.logger?.warn?.(`dsh-bridge: cleanup could not soft-archive ${sessionId}: ${message}`);
            return true;
          }
          if (!archivedIds.includes(sessionId)) archivedIds.push(sessionId);
          this.logger?.warn?.(
            `dsh-bridge: auto-cleanup soft-archived ${sessionId} (${reason}) instead of deleting it`,
          );
        } catch (error: unknown) {
          const message = describeError(error);
          errors.push({ session_id: sessionId, error: message });
          this.logger?.warn?.(`dsh-bridge: cleanup failed to soft-archive ${sessionId}: ${message}`);
        }
        return true;
      };
      for (const candidate of targets) {
        if (this.disposed) break;
        const sessionId = candidate.session_id;
        try {
          const outcome = await this.adapter.deleteSession(
            sessionId,
            async (scopeSessionId, scopeSessionIds) => {
              const checkedIds =
                scopeSessionIds !== undefined && scopeSessionIds.length > 0
                  ? scopeSessionIds
                  : [scopeSessionId];
              await this.assertScopeStillDeletable(checkedIds, guardContext);
            },
            { requireVerifiedScope: this.cleanupStore.getPolicy().allow_unverified_cascade !== true },
          );
          for (const removedId of outcome.deleted_session_ids) {
            if (!deletedIds.includes(removedId)) deletedIds.push(removedId);
            untrackedIds.push(removedId);
          }
        } catch (error: unknown) {
          if (error instanceof CleanupAbortedError) {
            skipped.push({ session_id: sessionId, reason: error.reason });
            break;
          }
          if (error instanceof CleanupScopeMemberIneligibleError) {
            if (error.reason === 'not_found') untrackedIds.push(error.scopeSessionId);
            skipped.push({
              session_id: sessionId,
              reason:
                error.scopeSessionId === sessionId
                  ? error.reason
                  : `cascade_member_ineligible:${error.scopeSessionId}:${error.reason}`,
            });
            continue;
          }
          if (error instanceof SessionDeleteScopeUnverifiedError) {
            if (this.cleanupStore.getPolicy().allow_unverified_cascade !== true) {
              if (!(await archiveFallback(sessionId, 'cascade_scope_unverified'))) break;
              continue;
            }
            skipped.push({ session_id: sessionId, reason: 'cascade_scope_unverified' });
            this.logger?.warn?.(
              `dsh-bridge: auto-cleanup skipped ${sessionId} because the host cannot verify its cascade scope`,
            );
            continue;
          }
          if (error instanceof SessionDeleteScopeMismatchError) {
            for (const removedId of error.deletedSessionIds) {
              if (!deletedIds.includes(removedId)) deletedIds.push(removedId);
              untrackedIds.push(removedId);
            }
            const message = `CASCADE_SCOPE_MISMATCH: ${error.message}`;
            errors.push({
              session_id: sessionId,
              error: message,
              unexpected_session_ids: error.unexpectedSessionIds,
              missing_session_ids: error.missingSessionIds,
            });
            this.logger?.warn?.(
              `dsh-bridge: cleanup stopped after a native delete removed sessions outside the verified scope: ${message}`,
            );
            break;
          }
          if (error instanceof SessionDeleteUnsupportedError) {
            unsupported = true;
            if (!unsupportedLogged) {
              unsupportedLogged = true;
              this.logger?.warn?.(
                `dsh-bridge: auto-cleanup falling back to soft archive because this DSH runtime does not support session deletion`,
              );
            }
            if (!(await archiveFallback(sessionId, 'SESSION_DELETE_UNSUPPORTED'))) break;
            continue;
          }
          if (error instanceof SessionNotFoundError) {
            if (error.sessionId === sessionId) {
              skipped.push({ session_id: sessionId, reason: 'not_found' });
              untrackedIds.push(sessionId);
            } else {
              skipped.push({ session_id: sessionId, reason: 'changed_since_scan' });
              untrackedIds.push(error.sessionId);
            }
            continue;
          }
          if (error instanceof SessionBusyError) {
            skipped.push({ session_id: sessionId, reason: 'busy' });
            continue;
          }
          if (error instanceof SessionBoundError) {
            skipped.push({ session_id: sessionId, reason: 'bound' });
            continue;
          }
          const message = describeError(error);
          errors.push({ session_id: sessionId, error: message });
          this.logger?.warn?.(`dsh-bridge: auto-cleanup failed to delete session ${sessionId}: ${message}`);
          if (error instanceof BridgeError && error.code === 'SESSION_DELETE_FAILED') {
            break;
          }
        }
      }
      if (untrackedIds.length > 0) this.untrackSessionList(untrackedIds);
    }

    const result: BridgeCleanupResult = {
      ok: true,
      dry_run: dryRun,
      skipped_disabled: false,
      policy,
      candidates,
      deleted_session_ids: deletedIds,
      archived_session_ids: archivedIds,
      archived_count: archivedIds.length,
      skipped,
      errors,
      unsupported,
      ran_at: ranAt,
    };
    this.lastResult = result;
    if (!dryRun && (deletedIds.length > 0 || errors.length > 0)) {
      this.logger?.info?.(
        `dsh-bridge: auto-cleanup (${options.reason ?? 'manual'}) deleted=${deletedIds.length} skipped=${skipped.length} errors=${errors.length}`,
      );
    }
    return result;
  }

  private untrackSessionList(sessionIds: readonly string[]): void {
    const uniqueIds = [...new Set(sessionIds)];
    for (const sessionId of uniqueIds) this.protectedUntil.delete(sessionId);
    try {
      this.cleanupStore.untrackManagedSessions(uniqueIds);
    } catch (error: unknown) {
      this.logger?.warn?.(`dsh-bridge: failed to untrack sessions: ${describeError(error)}`);
    }
  }
}
