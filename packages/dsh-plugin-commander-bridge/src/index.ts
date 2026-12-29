import { Config, FileBindingStore, loadOrCreateConfig, type BridgePluginConfig } from './config.js';
import {
  BridgeSessionAdapter,
  isDshSessionControllerLike,
  isDshWorkspaceRegistryLike,
  type BridgeLogger,
} from './session-adapter.js';
import { BridgeServer } from './server.js';

export const name = 'dsh-bridge';
export { Config };

/**
 * Wait for the official DSH session controller and workspace registry services
 * before apply() runs. A profile without them keeps this plugin pending instead
 * of permanently failing to start. The workspace registry is required so new
 * sessions are attached to the chosen project (create({ cwd }) alone does not
 * attach a session to a workspace).
 */
export const inject = ['sessionController', 'workspaceRegistry'];

export interface BridgePluginContext {
  readonly sessionController?: unknown;
  readonly workspaceRegistry?: unknown;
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
  const controller = ctx.sessionController;
  const workspaces = ctx.workspaceRegistry;
  const settings = loadOrCreateConfig({ config });

  ctx.effect(
    () => {
      const adapter = new BridgeSessionAdapter(controller, workspaces);
      const bindingStore = new FileBindingStore({
        configPath: settings.configPath,
        fallbackSessionId: settings.defaultSessionId,
      });
      const server = new BridgeServer({
        port: settings.port,
        token: settings.token,
        adapter,
        bindingStore,
        logger: ctx.logger,
      });
      let disposed = false;
      void server.start().then(
        () => {
          if (disposed) void server.stop();
        },
        (error: unknown) => {
          if (!disposed) {
            ctx.logger?.error?.(`dsh-bridge failed to start on 127.0.0.1:${settings.port}: ${describeError(error)}`);
          }
        },
      );
      return () => {
        disposed = true;
        adapter.dispose();
        void server.stop();
      };
    },
    'dsh-bridge: loopback HTTP API',
  );
}
