import { loadOrCreateConfig, type BridgePluginConfig } from './config.js';
import {
  BridgeSessionAdapter,
  isDshSessionControllerLike,
  type BridgeLogger,
} from './session-adapter.js';
import { BridgeServer } from './server.js';

export const name = 'dsh-bridge';

/**
 * Wait for the official DSH session controller service before apply() runs.
 * A profile without that service will keep this plugin pending instead of
 * permanently failing to start.
 */
export const inject = ['sessionController'];

export interface BridgePluginContext {
  readonly sessionController?: unknown;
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
    throw new Error('dsh-bridge requires the DSH sessionController service (inject: ["sessionController"])');
  }
  const controller = ctx.sessionController;
  const settings = loadOrCreateConfig({ config });

  ctx.effect(
    () => {
      const adapter = new BridgeSessionAdapter(controller);
      const server = new BridgeServer({
        port: settings.port,
        token: settings.token,
        adapter,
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
