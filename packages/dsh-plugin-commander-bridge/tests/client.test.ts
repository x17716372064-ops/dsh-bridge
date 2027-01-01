import test from 'node:test';
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import { createRequire } from 'node:module';
import { runInThisContext } from 'node:vm';

interface ReactModuleLike {
  createElement(type: unknown, props?: Record<string, unknown> | null, ...children: unknown[]): unknown;
}

interface TestInstanceLike {
  readonly props: Record<string, unknown>;
  readonly children: readonly (TestInstanceLike | string)[];
  findByProps(props: Record<string, unknown>): TestInstanceLike;
  findAllByProps(props: Record<string, unknown>): TestInstanceLike[];
}

interface RendererLike {
  readonly root: TestInstanceLike;
  toJSON(): unknown;
  unmount(): void;
}

interface TestRendererLike {
  create(element: unknown): RendererLike;
  act(callback: () => void | Promise<void>): void | Promise<void>;
}

interface LoaderRegistration {
  id: string;
  factory(require: (name: string) => unknown): ClientModuleLike;
}

interface ClientModuleLike {
  name: string;
  inject: readonly string[];
  apply(ctx: ClientContextLike): Promise<void>;
}

interface ClientContextLike {
  remote: {
    $mount(contribution: unknown): Promise<() => Promise<void>>;
    dshBridge: Record<string, (payload?: unknown) => Promise<unknown>>;
  };
  get?(name: string): unknown;
  locale: {
    register(namespace: string, dictionaries: Record<string, Record<string, string>>): () => void;
    bind(namespace: string): (key: string, params?: Record<string, unknown>) => string;
  };
  slots: {
    inject(name: string, callback: () => (() => void) | void): (() => void) | void;
    register(options: SlotOptions, component: SlotComponent): () => void;
  };
  effect(callback: () => (() => void) | void, label?: string): unknown;
}

interface SlotOptions {
  name: string;
  id: string;
  order: number;
  locale: string;
  label?: () => string;
}

interface SlotComponent {
  (props: Record<string, unknown>): unknown;
}

interface Contribution {
  package: string;
  descriptors: Descriptor[];
}

interface Descriptor {
  id: string;
  service: string;
  namespace: string;
  method: string;
  invocation: { kind: string };
  parameters: ParameterDescriptor[];
  result: { mode: string };
}

interface ParameterDescriptor {
  name: string;
  wire: string;
  source: string;
  codec: { mode: string; typeSymbol?: string; create?: () => unknown };
}

interface LocaleRegistration {
  namespace: string;
  dictionaries: Record<string, Record<string, string>>;
}

interface SlotRegistration {
  options: SlotOptions;
  component: SlotComponent;
}

interface EffectRecord {
  label?: string;
  dispose: (() => void) | void;
}

interface ReasoningEffortInfo {
  id: string;
  name: string;
  description?: string;
}

interface ModelInfo {
  id: string;
  name: string;
  provider: string;
  provider_name: string;
  reasoning_efforts: ReasoningEffortInfo[];
  default_reasoning_effort: string | null;
  is_default: boolean;
}

interface SessionInfo {
  id: string;
  title: string;
  workspace: string;
  status: 'idle' | 'running';
  updated_at: number;
  model: string | null;
  model_provider: string | null;
  reasoning_effort: string | null;
  current_task_preview: string;
}

interface WorkspaceInfo {
  path: string;
  name: string;
  session_count: number;
  running_count: number;
  last_updated_at: number;
}

interface BridgeBinding {
  default_workspace: string | null;
  default_session_id: string | null;
}

interface CallRecord {
  method: string;
  payload?: unknown;
}

interface FakeBridge {
  remote: Record<string, (payload?: unknown) => Promise<unknown>>;
  calls: CallRecord[];
  sessions: SessionInfo[];
  binding: { current: BridgeBinding };
  cleanup: {
    policy: {
      enabled: boolean;
      keep_per_workspace: number;
      max_age_days: number;
      interval_minutes: number;
    };
    managed_count: number;
    last_result: unknown;
  };
}

interface SetupOptions {
  includeToken?: boolean;
  strictInject?: boolean;
  remoteReady?: boolean;
}

interface SetupResult {
  module: ClientModuleLike;
  ctx: ClientContextLike;
  fake: FakeBridge;
  mountCalls: Contribution[];
  localeRegistrations: LocaleRegistration[];
  slotRegistrations: SlotRegistration[];
  injectedSlots: string[];
  disposedSlots: string[];
  getCalls: string[];
  effects: EffectRecord[];
  setLocale(locale: 'en' | 'zh'): void;
  remoteGetterReads(): number;
}

interface RenderOptions {
  locale?: 'en' | 'zh';
  passT?: boolean;
}

interface RenderResult {
  renderer: RendererLike;
  t: Translate;
}

interface Translate {
  (key: string, params?: Record<string, unknown>): string;
}

const requireModule = createRequire(import.meta.url) as unknown as (id: string) => unknown;
const ReactModule = requireModule('react') as ReactModuleLike;
const TestRenderer = requireModule('react-test-renderer') as TestRendererLike;
const clientPath = new URL('../../client/index.js', import.meta.url);
const STRICT_INJECT_ERROR = 'cannot get property "remote:dshBridge" without inject';
const actEnvironment = globalThis as { IS_REACT_ACT_ENVIRONMENT?: boolean };
actEnvironment.IS_REACT_ACT_ENVIRONMENT = true;

function loadClientModule(): ClientModuleLike {
  let registration: LoaderRegistration | undefined;
  const globalWithWindow = globalThis as { window?: unknown };
  const previousWindow = globalWithWindow.window;
  globalWithWindow.window = {
    __ModuleLoader__: {
      load(value: LoaderRegistration): void {
        registration = value;
      },
    },
  };
  try {
    runInThisContext(readFileSync(clientPath, 'utf8'), { filename: 'client/index.js' });
  } finally {
    if (previousWindow === undefined) {
      delete globalWithWindow.window;
    } else {
      globalWithWindow.window = previousWindow;
    }
  }
  if (registration === undefined) assert.fail('client module did not register with __ModuleLoader__');
  assert.equal(registration.id, 'dsh-plugin-commander-bridge');
  return registration.factory((name) => {
    if (name === 'react') return ReactModule;
    throw new Error(`Unexpected browser module: ${name}`);
  });
}

function isRecord(value: unknown): value is Record<string, unknown> {
  return typeof value === 'object' && value !== null && !Array.isArray(value);
}

function requireRecord(value: unknown, label: string): Record<string, unknown> {
  if (!isRecord(value)) assert.fail(`${label} must be an object`);
  return value;
}

function stringField(body: Record<string, unknown>, field: string): string {
  const value = body[field];
  if (typeof value !== 'string' || value === '') assert.fail(`"${field}" must be a non-empty string`);
  return value;
}

function remoteError(code: string, message: string): Error {
  return Object.assign(new Error(message), { code });
}

function makeTranslator(dictionary: Record<string, string>): Translate {
  return (key, params) => {
    const template = dictionary[key] ?? key;
    return template.replace(/\{(\w+)\}/g, (match: string, name: string) => (
      params && params[name] !== undefined ? String(params[name]) : match
    ));
  };
}

function findModel(models: readonly ModelInfo[], id: string, provider: string): ModelInfo | undefined {
  return models.find((model) => model.id === id && model.provider === provider);
}

function createFakeBridge(options: SetupOptions = {}): FakeBridge {
  const models: ModelInfo[] = [
    {
      id: 'deepseek-chat',
      name: 'DeepSeek Chat',
      provider: 'deepseek',
      provider_name: 'DeepSeek',
      reasoning_efforts: [{ id: 'high', name: 'High' }],
      default_reasoning_effort: 'high',
      is_default: true,
    },
    {
      id: 'deepseek-reasoner',
      name: 'DeepSeek Reasoner',
      provider: 'deepseek',
      provider_name: 'DeepSeek',
      reasoning_efforts: [],
      default_reasoning_effort: null,
      is_default: false,
    },
  ];
  const sessions: SessionInfo[] = [
    {
      id: 's1',
      title: 'Alpha',
      workspace: 'C:\\work\\a',
      status: 'idle',
      updated_at: 1,
      model: 'deepseek-chat',
      model_provider: 'deepseek',
      reasoning_effort: 'high',
      current_task_preview: 'draft',
    },
    {
      id: 's2',
      title: 'Beta',
      workspace: 'C:\\work\\b',
      status: 'running',
      updated_at: 2,
      model: 'deepseek-reasoner',
      model_provider: 'deepseek',
      reasoning_effort: null,
      current_task_preview: '',
    },
  ];
  const workspaces: WorkspaceInfo[] = [
    { path: 'C:\\work\\a', name: 'a', session_count: 1, running_count: 0, last_updated_at: 1 },
    { path: 'C:\\work\\b', name: 'b', session_count: 1, running_count: 1, last_updated_at: 2 },
  ];
  const binding: { current: BridgeBinding } = {
    current: { default_workspace: 'C:\\work\\a', default_session_id: 's1' },
  };
  const cleanup: FakeBridge['cleanup'] = {
    policy: { enabled: true, keep_per_workspace: 3, max_age_days: 7, interval_minutes: 60 },
    managed_count: 0,
    last_result: null,
  };
  const calls: CallRecord[] = [];

  const remote: Record<string, (payload?: unknown) => Promise<unknown>> = {
    async getState() {
      calls.push({ method: 'getState' });
      const value: Record<string, unknown> = {
        ok: true,
        status: { host: '127.0.0.1', port: 17890, version: '0.4.1', listening: true, error: null },
        binding: { ...binding.current },
        workspaces: workspaces.map((workspace) => ({ ...workspace })),
        sessions: sessions.map((session) => ({ ...session })),
        models: models.map((model) => ({
          ...model,
          reasoning_efforts: model.reasoning_efforts.map((effort) => ({ ...effort })),
        })),
        cleanup: {
          policy: { ...cleanup.policy },
          managed_count: cleanup.managed_count,
          last_result: cleanup.last_result,
        },
      };
      if (options.includeToken) value.token = 'fixture-token-sentinel-never-render';
      return { ok: true, value };
    },
    async updateBinding(payload) {
      calls.push({ method: 'updateBinding', payload });
      const body = requireRecord(payload, 'binding payload');
      if (body.session_id === null) {
        binding.current = { default_workspace: null, default_session_id: null };
        return { ok: true, value: { ...binding.current } };
      }
      if (typeof body.session_id !== 'string') {
        return { ok: false, error: remoteError('dsh-bridge/INVALID_REQUEST', 'bad session') };
      }
      const session = sessions.find((item) => item.id === body.session_id);
      if (!session) {
        return { ok: false, error: remoteError('dsh-bridge/SESSION_NOT_FOUND', 'missing session') };
      }
      if (typeof body.workspace === 'string' && body.workspace.toLowerCase() !== session.workspace.toLowerCase()) {
        return { ok: false, error: remoteError('dsh-bridge/WORKSPACE_MISMATCH', 'wrong workspace') };
      }
      binding.current = { default_workspace: session.workspace, default_session_id: session.id };
      return { ok: true, value: { ...binding.current } };
    },
    async createSession(payload) {
      calls.push({ method: 'createSession', payload });
      const body = requireRecord(payload, 'create payload');
      const workspace = stringField(body, 'workspace');
      const title = stringField(body, 'title');
      let model: ModelInfo | undefined;
      let reasoningEffort: string | null = null;
      if (typeof body.model === 'string') {
        if (typeof body.provider !== 'string') {
          return { ok: false, error: remoteError('dsh-bridge/INVALID_REQUEST', 'provider required') };
        }
        model = findModel(models, body.model, body.provider);
        if (!model) return { ok: false, error: remoteError('dsh-bridge/MODEL_NOT_FOUND', 'missing model') };
        if (typeof body.reasoning_effort === 'string') {
          if (!model.reasoning_efforts.some((effort) => effort.id === body.reasoning_effort)) {
            return { ok: false, error: remoteError('dsh-bridge/REASONING_EFFORT_NOT_SUPPORTED', 'bad reasoning') };
          }
          reasoningEffort = body.reasoning_effort;
        }
      }
      const session: SessionInfo = {
        id: `s${sessions.length + 1}`,
        title,
        workspace,
        status: 'idle',
        updated_at: 10 + sessions.length,
        model: model ? model.id : null,
        model_provider: model ? model.provider : null,
        reasoning_effort: reasoningEffort,
        current_task_preview: '',
      };
      sessions.push(session);
      return {
        ok: true,
        value: {
          ok: true,
          session_id: session.id,
          title: session.title,
          workspace: session.workspace,
          status: 'idle',
          model: session.model,
          model_provider: session.model_provider,
          reasoning_effort: session.reasoning_effort,
        },
      };
    },
    async setSessionModel(payload) {
      calls.push({ method: 'setSessionModel', payload });
      const body = requireRecord(payload, 'model payload');
      const sessionId = stringField(body, 'session_id');
      const session = sessions.find((item) => item.id === sessionId);
      if (!session) return { ok: false, error: remoteError('dsh-bridge/SESSION_NOT_FOUND', 'missing session') };
      if (session.status === 'running') {
        return { ok: false, error: remoteError('dsh-bridge/SESSION_BUSY', 'session is running') };
      }
      if (typeof body.model !== 'string' || typeof body.provider !== 'string') {
        return { ok: false, error: remoteError('dsh-bridge/INVALID_REQUEST', 'model and provider required') };
      }
      const model = findModel(models, body.model, body.provider);
      if (!model) return { ok: false, error: remoteError('dsh-bridge/MODEL_NOT_FOUND', 'missing model') };
      let reasoningEffort: string | null = null;
      if (typeof body.reasoning_effort === 'string') {
        if (!model.reasoning_efforts.some((effort) => effort.id === body.reasoning_effort)) {
          return { ok: false, error: remoteError('dsh-bridge/REASONING_EFFORT_NOT_SUPPORTED', 'bad reasoning') };
        }
        reasoningEffort = body.reasoning_effort;
      }
      session.model = model.id;
      session.model_provider = model.provider;
      session.reasoning_effort = reasoningEffort;
      return {
        ok: true,
        value: {
          ok: true,
          session_id: session.id,
          model: model.id,
          model_provider: model.provider,
          reasoning_effort: reasoningEffort,
        },
      };
    },
    async deleteSession(payload) {
      calls.push({ method: 'deleteSession', payload });
      const body = requireRecord(payload, 'delete payload');
      const sessionId = stringField(body, 'session_id');
      const session = sessions.find((item) => item.id === sessionId);
      if (!session) return { ok: false, error: remoteError('dsh-bridge/SESSION_NOT_FOUND', 'missing session') };
      if (session.status === 'running') {
        return { ok: false, error: remoteError('dsh-bridge/SESSION_BUSY', 'session is running') };
      }
      if (binding.current.default_session_id === sessionId) {
        return { ok: false, error: remoteError('dsh-bridge/SESSION_BOUND', 'session is bound') };
      }
      sessions.splice(sessions.indexOf(session), 1);
      return {
        ok: true,
        value: { ok: true, session_id: sessionId, deleted_session_ids: [sessionId] },
      };
    },
    async updateCleanupPolicy(payload) {
      calls.push({ method: 'updateCleanupPolicy', payload });
      const body = requireRecord(payload, 'cleanup policy payload');
      const next = { ...cleanup.policy };
      if (typeof body.enabled === 'boolean') next.enabled = body.enabled;
      if (typeof body.keep_per_workspace === 'number') next.keep_per_workspace = body.keep_per_workspace;
      if (typeof body.max_age_days === 'number') next.max_age_days = body.max_age_days;
      if (typeof body.interval_minutes === 'number') next.interval_minutes = body.interval_minutes;
      cleanup.policy = next;
      return { ok: true, value: { ...next } };
    },
    async runCleanup(payload) {
      calls.push({ method: 'runCleanup', payload });
      const body = requireRecord(payload, 'cleanup payload');
      if (body.dry_run !== undefined && typeof body.dry_run !== 'boolean') {
        return { ok: false, error: remoteError('dsh-bridge/INVALID_REQUEST', 'dry_run must be boolean') };
      }
      const dryRun = body.dry_run === true;
      const result = {
        ok: true,
        dry_run: dryRun,
        skipped_disabled: false,
        policy: { ...cleanup.policy },
        candidates: dryRun
          ? [{ session_id: 'stale', title: 'Stale', workspace: 'C:\\work\\a', updated_at: 0 }]
          : [],
        deleted_session_ids: dryRun ? [] : ['stale'],
        skipped: [],
        errors: [],
        unsupported: false,
        ran_at: 100,
      };
      cleanup.last_result = result;
      return { ok: true, value: result };
    },
  };

  return { remote, calls, sessions, binding, cleanup };
}

async function act(callback: () => void | Promise<void>): Promise<void> {
  await TestRenderer.act(callback);
}

async function setup(options: SetupOptions = {}): Promise<SetupResult> {
  const fake = createFakeBridge(options);
  const module = loadClientModule();
  const mountCalls: Contribution[] = [];
  const localeRegistrations: LocaleRegistration[] = [];
  const slotRegistrations: SlotRegistration[] = [];
  const injectedSlots: string[] = [];
  const disposedSlots: string[] = [];
  const getCalls: string[] = [];
  const effects: EffectRecord[] = [];
  const activeLocale: { current: 'en' | 'zh' } = { current: 'en' };
  let remoteGetterReads = 0;
  const ctx: ClientContextLike = {
    remote: {
      async $mount(contribution) {
        mountCalls.push(contribution as Contribution);
        return async () => {};
      },
      dshBridge: fake.remote,
    },
    locale: {
      register(namespace, dictionaries) {
        localeRegistrations.push({ namespace, dictionaries });
        return () => {};
      },
      bind(namespace) {
        const registration = localeRegistrations.find((item) => item.namespace === namespace);
        return makeTranslator(registration?.dictionaries[activeLocale.current] ?? {});
      },
    },
    slots: {
      inject(name, callback) {
        injectedSlots.push(name);
        return callback();
      },
      register(slotOptions, component) {
        slotRegistrations.push({ options: slotOptions, component });
        return () => {
          disposedSlots.push(slotOptions.name);
        };
      },
    },
    effect(callback, label) {
      effects.push({ label, dispose: callback() });
      return undefined;
    },
  };
  if (options.strictInject === true) {
    const remoteReady = options.remoteReady !== false;
    Object.defineProperty(ctx.remote, 'dshBridge', {
      configurable: true,
      get() {
        remoteGetterReads += 1;
        throw new Error(STRICT_INJECT_ERROR);
      },
    });
    ctx.get = (name) => {
      getCalls.push(name);
      if (name === 'remote:dshBridge' || name === 'remote.dshBridge') {
        return remoteReady ? fake.remote : undefined;
      }
      return undefined;
    };
  }
  await module.apply(ctx);
  return {
    module, ctx, fake, mountCalls, localeRegistrations, slotRegistrations, injectedSlots, effects,
    disposedSlots, getCalls,
    setLocale(locale) { activeLocale.current = locale; },
    remoteGetterReads: () => remoteGetterReads,
  };
}

function makePanelProps(t: Translate): Record<string, unknown> {
  return {
    subject: { kind: 'bundle', pkg: { name: 'dsh-plugin-commander-bridge' } },
    t,
  };
}

async function renderPanel(app: SetupResult, options: RenderOptions = {}): Promise<RenderResult> {
  const slotRegistration = app.slotRegistrations[0];
  assert.ok(slotRegistration, 'settings slot must be registered');
  const localeRegistration = app.localeRegistrations[0];
  assert.ok(localeRegistration, 'locale dictionaries must be registered');
  const dictionary = localeRegistration.dictionaries[options.locale ?? 'en'];
  assert.ok(dictionary, 'requested locale dictionary must exist');
  const t = makeTranslator(dictionary);
  const props = makePanelProps(t);
  if (options.passT === false) delete props.t;
  let renderer: RendererLike | undefined;
  await act(async () => {
    renderer = TestRenderer.create(ReactModule.createElement(slotRegistration.component, props));
  });
  assert.ok(renderer, 'panel renderer must be created');
  await act(async () => {
    await Promise.resolve();
  });
  return { renderer, t };
}

function textOf(instance: TestInstanceLike): string {
  return instance.children.map((child) => (typeof child === 'string' ? child : textOf(child))).join('');
}

function selectValues(renderer: RendererLike, name: string): string[] {
  const select = renderer.root.findByProps({ name });
  return select.children
    .filter((child): child is TestInstanceLike => typeof child !== 'string')
    .map((child) => String(child.props.value));
}

async function change(renderer: RendererLike, name: string, value: string): Promise<void> {
  const instance = renderer.root.findByProps({ name });
  const handler = instance.props.onChange;
  assert.equal(typeof handler, 'function', `${name} must have an onChange handler`);
  await act(async () => {
    (handler as (event: { target: { value: string } }) => unknown)({ target: { value } });
  });
}

async function toggle(renderer: RendererLike, name: string, checked: boolean): Promise<void> {
  const instance = renderer.root.findByProps({ name });
  const handler = instance.props.onChange;
  assert.equal(typeof handler, 'function', `${name} must have an onChange handler`);
  await act(async () => {
    (handler as (event: { target: { checked: boolean } }) => unknown)({ target: { checked } });
  });
}

async function click(renderer: RendererLike, name: string): Promise<void> {
  const instance = renderer.root.findByProps({ name });
  const handler = instance.props.onClick;
  assert.equal(typeof handler, 'function', `${name} must have an onClick handler`);
  await act(async () => {
    await (handler as () => unknown)();
  });
  await act(async () => {
    await Promise.resolve();
  });
}

function callsOf(app: SetupResult, method: string): CallRecord[] {
  return app.fake.calls.filter((call) => call.method === method);
}

test('client: registers strict Remote descriptors, dictionaries, and the settings slot', async () => {
  const app = await setup();
  assert.equal(app.module.name, 'dsh-plugin-commander-bridge');
  assert.deepEqual(app.module.inject, ['slots', 'locale', 'remote']);

  const contribution = app.mountCalls[0];
  assert.ok(contribution, 'apply must mount a Remote contribution');
  assert.equal(contribution.package, 'dsh-plugin-commander-bridge');
  assert.deepEqual(
    contribution.descriptors.map((descriptor) => descriptor.method),
    [
      'getState',
      'updateBinding',
      'createSession',
      'setSessionModel',
      'deleteSession',
      'updateCleanupPolicy',
      'runCleanup',
    ],
  );
  for (const descriptor of contribution.descriptors) {
    assert.equal(descriptor.service, 'dshBridge');
    assert.equal(descriptor.namespace, 'dshBridge');
    assert.equal(descriptor.invocation.kind, 'direct');
    assert.equal(descriptor.result.mode, 'src-json');
    assert.ok(descriptor.id.includes(descriptor.method));
    for (const parameter of descriptor.parameters) {
      assert.equal(parameter.codec.mode, 'strict');
      assert.equal(parameter.source, 'json');
      assert.equal(parameter.wire, 'value');
    }
  }
  const getState = contribution.descriptors.find((descriptor) => descriptor.method === 'getState');
  assert.ok(getState);
  assert.equal(getState.parameters.length, 0);
  for (const method of [
    'updateBinding',
    'createSession',
    'setSessionModel',
    'deleteSession',
    'updateCleanupPolicy',
    'runCleanup',
  ]) {
    const descriptor: Descriptor | undefined = contribution.descriptors.find((item) => item.method === method);
    assert.ok(descriptor, `${method} descriptor must exist`);
    assert.equal(descriptor.parameters.length, 1);
    const parameter: ParameterDescriptor | undefined = descriptor.parameters[0];
    assert.ok(parameter);
    assert.equal(parameter.name, 'value');
  }

  assert.deepEqual(app.injectedSlots, ['plugins.bundle.settings', 'conversation.view']);
  const slot = app.slotRegistrations[0];
  assert.ok(slot);
  assert.deepEqual(slot.options, {
    name: 'plugins.bundle.settings',
    id: 'dsh-bridge.settings',
    order: 100,
    locale: 'dsh-bridge',
  });

  const locale = app.localeRegistrations[0];
  assert.ok(locale);
  assert.equal(locale.namespace, 'dsh-bridge');
  const zh = locale.dictionaries.zh;
  const en = locale.dictionaries.en;
  assert.ok(zh);
  assert.ok(en);
  assert.deepEqual(Object.keys(zh).sort(), Object.keys(en).sort());
  const referencedKeys = new Set(
    [...readFileSync(clientPath, 'utf8').matchAll(/\bt\('([A-Za-z0-9_]+)'/g)].map((match) => match[1] ?? ''),
  );
  for (const key of referencedKeys) {
    assert.ok(Object.hasOwn(zh, key), `zh dictionary must define used key "${key}"`);
    assert.ok(Object.hasOwn(en, key), `en dictionary must define used key "${key}"`);
  }
  assert.equal(zh.sectionTitle, '桥接设置');
  assert.equal(en.sectionTitle, 'Bridge settings');
  assert.equal(app.effects.length, 3);
  for (const effect of app.effects) {
    assert.equal(typeof effect.dispose, 'function', 'locale and slot effects must return cleanup functions');
  }
});

test('client: renders status, binding, scoped sessions, and only catalog models without exposing a token', async () => {
  const app = await setup({ includeToken: true });
  const { renderer, t } = await renderPanel(app);
  const root = renderer.root.findByProps({ 'data-dsh-bridge-settings': 'true' });
  const status = renderer.root.findByProps({ 'data-bridge-status': 'running' });
  const statusText = textOf(status);
  assert.match(statusText, /Bridge runtime/);
  assert.match(statusText, /Host: 127\.0\.0\.1/);
  assert.match(statusText, /Port: 17890/);
  assert.match(statusText, /Version: 0\.4\.1/);
  assert.match(statusText, /Running/);

  assert.equal(renderer.root.findByProps({ name: 'bridge-workspace' }).props.value, 'C:\\work\\a');
  assert.deepEqual(selectValues(renderer, 'bridge-workspace'), ['C:\\work\\a', 'C:\\work\\b']);
  assert.equal(renderer.root.findByProps({ name: 'bridge-session' }).props.value, 's1');
  assert.deepEqual(selectValues(renderer, 'bridge-session'), ['', 's1']);
  assert.equal(
    renderer.root.findByProps({ name: 'bridge-model' }).props.value,
    JSON.stringify(['deepseek', 'deepseek-chat']),
  );
  assert.deepEqual(selectValues(renderer, 'bridge-model'), [
    '',
    JSON.stringify(['deepseek', 'deepseek-chat']),
    JSON.stringify(['deepseek', 'deepseek-reasoner']),
  ]);
  assert.match(textOf(renderer.root.findByProps({ 'data-bridge-current-model': 'true' })), /DeepSeek Chat/);
  assert.match(textOf(renderer.root.findByProps({ 'data-bridge-binding-summary': 'true' })), /Alpha \(s1\)/);
  assert.match(JSON.stringify(renderer.toJSON()), /data-dsh-bridge-settings/);
  assert.ok(!JSON.stringify(renderer.toJSON()).includes('fixture-token-sentinel-never-render'));
  assert.ok(textOf(root).includes('Bridge settings'));

  const slot = app.slotRegistrations[0];
  assert.ok(slot);
  let unrelated: RendererLike | undefined;
  await act(async () => {
    unrelated = TestRenderer.create(ReactModule.createElement(slot.component, {
      subject: { kind: 'item', id: 'dsh-plugin-commander-bridge' },
      t,
    }));
  });
  assert.ok(unrelated);
  assert.equal(unrelated.toJSON(), null);
});

test('client: saves and clears the persisted binding through the mounted Remote namespace', async () => {
  const app = await setup();
  const { renderer } = await renderPanel(app);
  assert.equal(renderer.root.findByProps({ name: 'bridge-save-binding' }).props.disabled, false);

  await click(renderer, 'bridge-save-binding');
  const updates = callsOf(app, 'updateBinding');
  assert.equal(updates.length, 1);
  assert.deepEqual(updates[0]?.payload, { session_id: 's1', workspace: 'C:\\work\\a' });
  assert.match(textOf(renderer.root.findByProps({ 'data-bridge-notice': 'true' })), /Default binding saved/);

  await click(renderer, 'bridge-clear-binding');
  const clearUpdates = callsOf(app, 'updateBinding');
  assert.equal(clearUpdates.length, 2);
  assert.deepEqual(clearUpdates[1]?.payload, { session_id: null });
  assert.equal(renderer.root.findByProps({ name: 'bridge-session' }).props.value, '');
  assert.equal(renderer.root.findByProps({ name: 'bridge-workspace' }).props.value, 'C:\\work\\a');
  assert.match(textOf(renderer.root.findByProps({ 'data-bridge-binding-summary': 'true' })), /None/);
  assert.equal(renderer.root.findByProps({ name: 'bridge-save-binding' }).props.disabled, true);
});

test('client: creates a named session with an optional catalog model and selects the new session', async () => {
  const app = await setup();
  const { renderer } = await renderPanel(app);
  await change(renderer, 'bridge-create-title', 'Review draft');
  await change(renderer, 'bridge-create-model', JSON.stringify(['deepseek', 'deepseek-chat']));
  assert.equal(renderer.root.findByProps({ name: 'bridge-create-reasoning' }).props.disabled, false);
  await change(renderer, 'bridge-create-reasoning', 'high');
  assert.equal(renderer.root.findByProps({ name: 'bridge-create-session' }).props.disabled, false);

  await click(renderer, 'bridge-create-session');
  const creates = callsOf(app, 'createSession');
  assert.equal(creates.length, 1);
  assert.deepEqual(creates[0]?.payload, {
    workspace: 'C:\\work\\a',
    title: 'Review draft',
    model: 'deepseek-chat',
    provider: 'deepseek',
    reasoning_effort: 'high',
  });
  assert.equal(renderer.root.findByProps({ name: 'bridge-session' }).props.value, 's3');
  assert.equal(renderer.root.findByProps({ name: 'bridge-create-title' }).props.value, '');
  assert.equal(
    renderer.root.findByProps({ name: 'bridge-model' }).props.value,
    JSON.stringify(['deepseek', 'deepseek-chat']),
  );
  assert.equal(renderer.root.findByProps({ name: 'bridge-model-reasoning' }).props.value, 'high');
  assert.match(textOf(renderer.root.findByProps({ 'data-bridge-current-model': 'true' })), /DeepSeek Chat/);
  assert.match(textOf(renderer.root.findByProps({ 'data-bridge-notice': 'true' })), /Created session: Review draft/);
});

test('client: switches models on idle sessions, disables busy sessions, and localizes Remote failures', async () => {
  const app = await setup();
  const { renderer } = await renderPanel(app);
  await change(renderer, 'bridge-model', JSON.stringify(['deepseek', 'deepseek-reasoner']));
  assert.equal(renderer.root.findByProps({ name: 'bridge-model-reasoning' }).props.disabled, true);
  await click(renderer, 'bridge-apply-model');
  const switches = callsOf(app, 'setSessionModel');
  assert.equal(switches.length, 1);
  assert.deepEqual(switches[0]?.payload, {
    session_id: 's1',
    model: 'deepseek-reasoner',
    provider: 'deepseek',
  });
  assert.match(textOf(renderer.root.findByProps({ 'data-bridge-current-model': 'true' })), /DeepSeek Reasoner/);
  assert.match(textOf(renderer.root.findByProps({ 'data-bridge-notice': 'true' })), /updated/);

  const originalSetSessionModel = app.fake.remote.setSessionModel;
  assert.ok(originalSetSessionModel);
  app.fake.remote.setSessionModel = async () => ({
    ok: false,
    error: remoteError('dsh-bridge/SESSION_BUSY', 'session is running'),
  });
  await click(renderer, 'bridge-apply-model');
  assert.match(textOf(renderer.root.findByProps({ role: 'alert' })), /Only idle sessions can switch models/);
  app.fake.remote.setSessionModel = originalSetSessionModel;

  await change(renderer, 'bridge-workspace', 'C:\\work\\b');
  assert.equal(renderer.root.findByProps({ name: 'bridge-session' }).props.value, 's2');
  assert.equal(renderer.root.findByProps({ name: 'bridge-model' }).props.disabled, true);
  assert.equal(renderer.root.findByProps({ name: 'bridge-apply-model' }).props.disabled, true);
  const statuses = renderer.root.findAllByProps({ role: 'status' }).map((instance) => textOf(instance));
  assert.ok(statuses.some((text) => text.includes('This session is running')));
});

test('client: deletes an idle, unbound session only after an explicit second confirmation', async () => {
  const app = await setup({ includeToken: true });
  app.fake.sessions.push({
    id: 's3',
    title: 'Scratch',
    workspace: 'C:\\work\\a',
    status: 'idle',
    updated_at: 3,
    model: 'deepseek-reasoner',
    model_provider: 'deepseek',
    reasoning_effort: null,
    current_task_preview: '',
  });
  const { renderer } = await renderPanel(app);

  assert.equal(renderer.root.findByProps({ name: 'bridge-delete-session' }).props.disabled, true);
  assert.match(
    textOf(renderer.root.findByProps({ 'data-bridge-delete-hint': 'true' })),
    /Only idle, unbound sessions can be deleted/,
  );

  await change(renderer, 'bridge-workspace', 'C:\\work\\b');
  assert.equal(renderer.root.findByProps({ name: 'bridge-session' }).props.value, 's2');
  assert.equal(renderer.root.findByProps({ name: 'bridge-delete-session' }).props.disabled, true);

  await change(renderer, 'bridge-workspace', 'C:\\work\\a');
  await change(renderer, 'bridge-session', 's3');
  assert.equal(renderer.root.findByProps({ name: 'bridge-delete-session' }).props.disabled, false);

  await click(renderer, 'bridge-delete-session');
  assert.equal(callsOf(app, 'deleteSession').length, 0);
  assert.ok(renderer.root.findByProps({ 'data-bridge-delete-confirmation': 'true' }));
  assert.match(
    textOf(renderer.root.findByProps({ 'data-bridge-delete-confirmation': 'true' })),
    /Delete session Scratch \(s3\)\?.*cannot be undone/,
  );

  await click(renderer, 'bridge-cancel-delete-session');
  assert.equal(callsOf(app, 'deleteSession').length, 0);
  assert.equal(renderer.root.findAllByProps({ 'data-bridge-delete-confirmation': 'true' }).length, 0);

  await click(renderer, 'bridge-delete-session');
  await click(renderer, 'bridge-confirm-delete-session');
  const deletes = callsOf(app, 'deleteSession');
  assert.equal(deletes.length, 1);
  assert.deepEqual(deletes[0]?.payload, { session_id: 's3' });
  assert.equal(app.fake.sessions.some((session) => session.id === 's3'), false);
  assert.equal(renderer.root.findByProps({ name: 'bridge-session' }).props.value, '');
  assert.equal(renderer.root.findAllByProps({ 'data-bridge-delete-confirmation': 'true' }).length, 0);
  assert.match(textOf(renderer.root.findByProps({ 'data-bridge-notice': 'true' })), /Deleted session: Scratch/);
  assert.ok(!JSON.stringify(renderer.toJSON()).includes('fixture-token-sentinel-never-render'));
});

test('client: renders, validates, saves, previews, and runs old-session cleanup without exposing a token', async () => {
  const app = await setup({ includeToken: true });
  app.fake.cleanup.policy = {
    enabled: true,
    keep_per_workspace: 2,
    max_age_days: 5,
    interval_minutes: 10,
  };
  app.fake.cleanup.managed_count = 4;
  const { renderer } = await renderPanel(app);

  const section = renderer.root.findByProps({ 'data-bridge-section': 'cleanup' });
  assert.match(textOf(section), /Automatic old-session cleanup/);
  assert.match(textOf(renderer.root.findByProps({ 'data-bridge-cleanup-managed': 'true' })), /Managed sessions: 4/);
  assert.match(
    textOf(renderer.root.findByProps({ 'data-bridge-cleanup-result': 'true' })),
    /No cleanup has run yet/,
  );
  assert.equal(renderer.root.findByProps({ name: 'bridge-cleanup-enabled' }).props.checked, true);
  assert.equal(renderer.root.findByProps({ name: 'bridge-cleanup-keep' }).props.value, '2');
  assert.equal(renderer.root.findByProps({ name: 'bridge-cleanup-max-age' }).props.value, '5');
  assert.equal(renderer.root.findByProps({ name: 'bridge-cleanup-interval' }).props.value, '10');
  assert.equal(renderer.root.findByProps({ name: 'bridge-cleanup-run' }).props.disabled, true);

  await toggle(renderer, 'bridge-cleanup-enabled', false);
  assert.equal(renderer.root.findByProps({ name: 'bridge-cleanup-enabled' }).props.checked, false);

  // Client-side validation prevents malformed policies from reaching Remote.
  await change(renderer, 'bridge-cleanup-keep', '1.5');
  await click(renderer, 'bridge-cleanup-save-policy');
  assert.equal(callsOf(app, 'updateCleanupPolicy').length, 0);
  assert.match(textOf(renderer.root.findByProps({ role: 'alert' })), /Keep count must be an integer/);

  await change(renderer, 'bridge-cleanup-keep', '4');
  await change(renderer, 'bridge-cleanup-max-age', '9');
  await change(renderer, 'bridge-cleanup-interval', '20');
  await click(renderer, 'bridge-cleanup-save-policy');
  const policySaves = callsOf(app, 'updateCleanupPolicy');
  assert.equal(policySaves.length, 1);
  assert.deepEqual(policySaves[0]?.payload, {
    enabled: false,
    keep_per_workspace: 4,
    max_age_days: 9,
    interval_minutes: 20,
  });
  assert.deepEqual(app.fake.cleanup.policy, {
    enabled: false,
    keep_per_workspace: 4,
    max_age_days: 9,
    interval_minutes: 20,
  });
  assert.match(textOf(renderer.root.findByProps({ 'data-bridge-notice': 'true' })), /Cleanup policy saved/);
  assert.equal(renderer.root.findByProps({ name: 'bridge-cleanup-run' }).props.disabled, true);

  // Preview uses dry_run=true; it stays available even with automatic cleanup disabled.
  await click(renderer, 'bridge-cleanup-preview');
  const previews = callsOf(app, 'runCleanup');
  assert.equal(previews.length, 1);
  assert.deepEqual(previews[0]?.payload, { dry_run: true });
  assert.match(textOf(renderer.root.findByProps({ 'data-bridge-notice': 'true' })), /Preview complete: 1 session/);
  assert.match(
    textOf(renderer.root.findByProps({ 'data-bridge-cleanup-result': 'true' })),
    /Preview complete: 1 session/,
  );
  const previewBox = renderer.root.findByProps({ 'data-bridge-cleanup-preview': 'true' });
  assert.match(textOf(previewBox), /Cleanup cannot be undone/);
  assert.match(textOf(previewBox), /Stale/);
  assert.match(textOf(previewBox), /Workspace: C:\\work\\a/);
  assert.match(textOf(previewBox), /Last updated: 1970-01-01 00:00:00 UTC/);
  assert.equal(renderer.root.findByProps({ name: 'bridge-cleanup-run' }).props.disabled, false);

  await click(renderer, 'bridge-cleanup-run');
  const runs = callsOf(app, 'runCleanup');
  assert.equal(runs.length, 2);
  assert.deepEqual(runs[1]?.payload, { dry_run: false, confirmed_session_ids: ['stale'] });
  assert.match(textOf(renderer.root.findByProps({ 'data-bridge-notice': 'true' })), /Cleanup complete: 1 session/);
  assert.match(
    textOf(renderer.root.findByProps({ 'data-bridge-cleanup-result': 'true' })),
    /Cleanup complete: 1 session/,
  );
  assert.equal(renderer.root.findAllByProps({ 'data-bridge-cleanup-preview': 'true' }).length, 0);
  assert.equal(renderer.root.findByProps({ name: 'bridge-cleanup-run' }).props.disabled, true);

  // A successful policy save invalidates the old preview; confirmation must be regenerated.
  await click(renderer, 'bridge-cleanup-preview');
  assert.equal(renderer.root.findByProps({ name: 'bridge-cleanup-run' }).props.disabled, false);
  await change(renderer, 'bridge-cleanup-keep', '6');
  await click(renderer, 'bridge-cleanup-save-policy');
  assert.equal(renderer.root.findAllByProps({ 'data-bridge-cleanup-preview': 'true' }).length, 0);
  assert.equal(renderer.root.findByProps({ name: 'bridge-cleanup-run' }).props.disabled, true);
  assert.equal(callsOf(app, 'runCleanup').length, 3);
  await click(renderer, 'bridge-cleanup-run');
  assert.equal(callsOf(app, 'runCleanup').length, 3);
  assert.match(textOf(renderer.root.findByProps({ role: 'alert' })), /Preview the candidates first/);
  assert.ok(!JSON.stringify(renderer.toJSON()).includes('fixture-token-sentinel-never-render'));
});

test('client: renders Chinese copy and falls back to the registered locale service', async () => {
  const app = await setup();
  const chinese = await renderPanel(app, { locale: 'zh' });
  const chineseText = textOf(chinese.renderer.root.findByProps({ 'data-dsh-bridge-settings': 'true' }));
  assert.match(chineseText, /桥接设置/);
  assert.match(chineseText, /桥接运行状态/);

  const fallback = await renderPanel(app, { locale: 'en', passT: false });
  assert.match(textOf(fallback.renderer.root.findByProps({ 'data-dsh-bridge-settings': 'true' })), /Bridge settings/);
});

test('client: resolves remote:dshBridge through ctx.get under strict Cordis inject guards', async () => {
  const app = await setup({ strictInject: true });
  const { renderer } = await renderPanel(app);
  assert.equal(app.remoteGetterReads(), 0);
  assert.equal(callsOf(app, 'getState').length, 1);
  assert.ok(app.getCalls.includes('remote:dshBridge'));

  await click(renderer, 'bridge-save-binding');
  await change(renderer, 'bridge-create-title', 'Strict session');
  await click(renderer, 'bridge-create-session');
  await change(renderer, 'bridge-model', JSON.stringify(['deepseek', 'deepseek-chat']));
  await click(renderer, 'bridge-apply-model');
  await click(renderer, 'bridge-delete-session');
  await click(renderer, 'bridge-confirm-delete-session');
  await change(renderer, 'bridge-cleanup-keep', '4');
  await click(renderer, 'bridge-cleanup-save-policy');
  await click(renderer, 'bridge-cleanup-preview');
  await click(renderer, 'bridge-cleanup-run');

  for (const method of [
    'getState',
    'updateBinding',
    'createSession',
    'setSessionModel',
    'deleteSession',
    'updateCleanupPolicy',
    'runCleanup',
  ]) {
    assert.ok(callsOf(app, method).length > 0, `${method} must complete through ctx.get`);
  }
  assert.equal(app.remoteGetterReads(), 0, 'ctx.remote.dshBridge must never be read when ctx.get exists');
  assert.ok(!JSON.stringify(renderer.toJSON()).includes('without inject'));
});

test('client: conversation.view renders the bridge panel without a subject and disposes both slots', async () => {
  const app = await setup();
  assert.deepEqual(app.injectedSlots, ['plugins.bundle.settings', 'conversation.view']);
  const settings = app.slotRegistrations.find((item) => item.options.name === 'plugins.bundle.settings');
  const tab = app.slotRegistrations.find((item) => item.options.name === 'conversation.view');
  assert.ok(settings);
  assert.ok(tab);
  assert.deepEqual(settings.options, { name: 'plugins.bundle.settings', id: 'dsh-bridge.settings', order: 100, locale: 'dsh-bridge' });
  const { label, ...tabOptions } = tab.options;
  assert.deepEqual(tabOptions, { name: 'conversation.view', id: 'dsh-bridge', order: 40, locale: 'dsh-bridge' });
  assert.equal(typeof label, 'function');
  const tabLabel = label as () => string;
  assert.equal(tabLabel(), 'Bridge');
  app.setLocale('zh');
  assert.equal(tabLabel(), '桥接');
  app.setLocale('en');
  assert.equal(tabLabel(), 'Bridge');

  let renderer: RendererLike | undefined;
  await act(async () => {
    renderer = TestRenderer.create(ReactModule.createElement(tab.component, {}));
  });
  assert.ok(renderer);
  await act(async () => {
    await Promise.resolve();
  });
  const tabRoot = renderer.root.findByProps({ 'data-dsh-bridge-tab': 'true' });
  assert.deepEqual(tabRoot.props.style, { height: '100%', overflow: 'auto', padding: '16px', boxSizing: 'border-box' });
  const content = tabRoot.children[0];
  assert.ok(content !== undefined && typeof content !== 'string');
  assert.deepEqual(content.props.style, { maxWidth: '960px', margin: '0 auto' });
  assert.match(textOf(renderer.root.findByProps({ 'data-dsh-bridge-settings': 'true' })), /Bridge settings/);
  assert.equal(callsOf(app, 'getState').length, 1);

  await click(renderer, 'bridge-refresh');
  assert.equal(callsOf(app, 'getState').length, 2);
  assert.match(textOf(renderer.root.findByProps({ 'data-bridge-notice': 'true' })), /Bridge settings refreshed/);

  for (const effect of app.effects) {
    if (typeof effect.dispose === 'function') effect.dispose();
  }
  assert.deepEqual(app.disposedSlots, ['plugins.bundle.settings', 'conversation.view']);
});

test('client: shows a readable error when remote:dshBridge is not ready and the legacy getter throws', async () => {
  const app = await setup({ strictInject: true, remoteReady: false });
  const tab = app.slotRegistrations.find((item) => item.options.name === 'conversation.view');
  assert.ok(tab);
  let renderer: RendererLike | undefined;
  await act(async () => {
    renderer = TestRenderer.create(ReactModule.createElement(tab.component, {}));
  });
  assert.ok(renderer);
  await act(async () => {
    await Promise.resolve();
  });
  assert.equal(app.remoteGetterReads(), 0);
  assert.match(
    textOf(renderer.root.findByProps({ role: 'alert' })),
    /Could not load bridge settings: dsh-bridge Remote is not mounted/,
  );
  assert.ok(renderer.root.findByProps({ 'data-dsh-bridge-settings': 'true' }));
  assert.ok(!JSON.stringify(renderer.toJSON()).includes('without inject'));
});
