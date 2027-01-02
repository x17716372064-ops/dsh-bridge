import type { Context } from '@deepseek-ai/cordis';
import {
  Config,
  FileAutoCleanupStore,
  FileBindingStore,
  FileDefaultModelStore,
  loadOrCreateConfig,
  type BridgePluginConfig,
} from './config.js';
import { BridgeModelAdapter, isDshModelControllerLike } from './model-adapter.js';
import { BridgeRemoteService } from './remote-service.js';
import {
  BridgeSessionAdapter,
  isDshSessionControllerLike,
  isDshWorkspaceRegistryLike,
  type BridgeLogger,
} from './session-adapter.js';
import { BridgeServer } from './server.js';
import { BridgeSessionCleanupService } from './session-cleanup.js';
import { BridgeControl, type BridgeRuntimeStatus } from './ui-control.js';
import { BRIDGE_VERSION } from './version.js';

export const name = 'dsh-bridge';
export { Config };

/**
 * Wait for the official DSH session controller and workspace registry services
 * before apply() runs. A profile without them keeps this plugin pending instead
 * of permanently failing to start. The workspace registry is required so new
 * sessions are attached to the chosen project (create({ cwd }) alone does not
 * attach a session to a workspace).
 */
export const inject = ['sessionController', 'workspaceRegistry', 'modelController'];

export interface BridgePluginContext {
  readonly sessionController?: unknown;
  readonly workspaceRegistry?: unknown;
  readonly modelController?: unknown;
  readonly logger?: BridgeLogger;
  effect(callback: () => (() => void) | void, label?: string): unknown;
}

function describeError(error: unknown): string {
  return error instanceof Error ? error.message : String(error);
}

/**
 * Cordis plugin entry.
 *
 * Startup is intentionally synchronous from Cordis' perspective: the config
 * file is loaded/created now, and the loopback HTTP listener starts on the
 * next tick. A bind failure (for example, the port is already in use) is
 * logged without the token; the plugin remains loaded, and reloading the
 * profile retries it. The effect disposer aborts all in-flight waits and
 * closes the server, so disabling the plugin leaves no listener or timers.
 */
export function apply(ctx: BridgePluginContext, config: BridgePluginConfig = {}): void {
  if (!isDshSessionControllerLike(ctx.sessionController)) {
    throw new Error(
      'dsh-bridge requires the DSH sessionController service (inject: ["sessionController", "workspaceRegistry"])',
    );
  }
  if (!isDshWorkspaceRegistryLike(ctx.workspaceRegistry)) {
    throw new Error(
      'dsh-bridge requires the DSH workspaceRegistry service (inject: ["sessionController", "workspaceRegistry"])',
    );
  }
  if (!isDshModelControllerLike(ctx.modelController)) {
    throw new Error(
      'dsh-bridge requires the DSH modelController service (inject: ["sessionController", "workspaceRegistry", "modelController"])',
    );
  }
  const controller = ctx.sessionController;
  const workspaces = ctx.workspaceRegistry;
  const modelAdapter = new BridgeModelAdapter(ctx.modelController);
  const settings = loadOrCreateConfig({ config });

  const adapter = new BridgeSessionAdapter(controller, workspaces, modelAdapter, { logger: ctx.logger });
  const bindingStore = new FileBindingStore({
    configPath: settings.configPath,
    fallbackSessionId: settings.defaultSessionId,
  });
  const cleanupStore = new FileAutoCleanupStore({ configPath: settings.configPath });
  const defaultModelStore = new FileDefaultModelStore({ configPath: settings.configPath });
  const cleanupService = new BridgeSessionCleanupService({
    adapter,
    bindingStore,
    cleanupStore,
    logger: ctx.logger,
  });
  const server = new BridgeServer({
    port: settings.port,
    token: settings.token,
    adapter,
    bindingStore,
    defaultModelStore,
    cleanupService,
    cleanupStore,
    logger: ctx.logger,
  });
  const runtimeStatus: BridgeRuntimeStatus = { listening: false, error: null };
  const control = new BridgeControl({
    adapter,
    bindingStore,
    defaultModelStore,
    cleanupService,
    cleanupStore,
    port: settings.port,
    version: BRIDGE_VERSION,
    status: runtimeStatus,
  });
  // `apply` receives the live Cordis Context from DSH. Keep the structural
  // bridge-facing context narrow for unit tests, and cross to Cordis only at
  // the point where the Remote service registers itself.
  new BridgeRemoteService(ctx as unknown as Context, control);

  ctx.effect(
    () => {
      let disposed = false;
      cleanupService.start();
      void server.start().then(
        () => {
          if (disposed) {
            void server.stop();
            return;
          }
          runtimeStatus.listening = true;
          runtimeStatus.error = null;
        },
        (error: unknown) => {
          if (!disposed) {
            runtimeStatus.listening = false;
            runtimeStatus.error = describeError(error);
            ctx.logger?.error?.(`dsh-bridge failed to start on 127.0.0.1:${settings.port}: ${describeError(error)}`);
          }
        },
      );
      return () => {
        disposed = true;
        runtimeStatus.listening = false;
        cleanupService.dispose();
        adapter.dispose();
        void server.stop();
      };
    },
    'dsh-bridge: loopback HTTP API',
  );
}
