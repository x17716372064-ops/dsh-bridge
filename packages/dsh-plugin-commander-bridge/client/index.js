// Browser half of dsh-bridge. DSH loads this file through `dsh.client`; the
// factory stays side-effect free until `apply(ctx)` mounts the plugin.
window.__ModuleLoader__.load({
  id: 'dsh-plugin-commander-bridge',
  factory(require) {
    const React = require('react');
    const { useCallback, useEffect, useRef, useState } = React;
    const h = React.createElement;

    const PACKAGE_NAME = 'dsh-plugin-commander-bridge';
    const REMOTE_NAMESPACE = 'dshBridge';
    const LOCALE_NAMESPACE = 'dsh-bridge';
    const SLOT_NAME = 'plugins.bundle.settings';
    const TAB_SLOT_NAME = 'conversation.view';

    const messages = {
      zh: {
        sectionTitle: '桥接设置',
        tabLabel: '桥接',
        sectionDescription: '通过 DSH 同源插件通道配置默认绑定与会话模型；这里与回环桥接共用同一份配置。',
        refresh: '刷新',
        refreshing: '正在刷新…',
        refreshed: '桥接设置已刷新。',
        loading: '正在读取桥接设置…',
        loadUnavailable: '桥接设置暂不可用。',
        loadFailed: '无法读取桥接设置：{message}',
        actionFailed: '操作失败：{message}',
        statusTitle: '桥接运行状态',
        statusRunning: '运行中',
        statusStopped: '未监听',
        statusUnknown: '未知',
        hostLabel: '监听地址',
        portLabel: '端口',
        versionLabel: '版本',
        startupError: '监听启动错误：{message}',
        projectTitle: '项目与会话',
        projectDescription: '选择用于默认绑定与模型切换的项目和会话。',
        workspaceLabel: '默认项目',
        workspacePlaceholder: '请选择项目',
        noWorkspace: '暂无可选项目',
        workspaceOption: '{name} — {path}',
        sessionLabel: '会话（默认绑定 / 模型切换）',
        sessionPlaceholder: '请选择会话',
        noSession: '该项目下暂无会话',
        sessionRunning: '运行中',
        sessionIdle: '空闲',
        saveBinding: '保存绑定',
        savingBinding: '正在保存…',
        clearBinding: '解除绑定',
        clearingBinding: '正在解除…',
        bindingSummary: '当前生效的绑定：项目 {workspace}；会话 {session}',
        none: '无',
        sessionMissing: '{id}（已不存在）',
        bindingRequiresSession: '请先选择项目和会话，再保存默认绑定。',
        bindingSaved: '默认绑定已保存。',
        bindingCleared: '默认绑定已解除。',
        busySession: '会话正在运行，仅空闲会话可切换模型。',
        createTitle: '新建命名会话',
        createDescription: '在选定的默认项目中新建一个命名会话。',
        titleLabel: '会话名称',
        titlePlaceholder: '例如：代码审查',
        createModelLabel: '新会话模型（可选）',
        createModelPlaceholder: '使用 DSH 默认模型',
        reasoningLabel: '思考档位',
        reasoningDefault: '模型默认',
        reasoningNone: '该模型无可用思考档位',
        create: '新建会话',
        creating: '正在创建…',
        created: '已创建会话：{title}。',
        createRequiresWorkspace: '请先选择项目。',
        createRequiresTitle: '请输入会话名称。',
        modelTitle: '会话模型与思考档位',
        modelDescription: '仅列出 DSH 当前模型目录中的模型；切换只对空闲会话生效，并通过 DSH 会话控制器应用。',
        modelLabel: '模型',
        modelPlaceholder: '选择 DSH 模型',
        applyModel: '应用模型设置',
        switchingModel: '正在切换…',
        modelRequires: '请选择一个空闲会话和 DSH 当前可用的模型。',
        modelSaved: '会话模型与思考档位已更新。',
        currentModel: '当前模型：{model}',
        modelUnknown: '当前模型不在 DSH 模型目录中：{model}',
        modelUnset: '当前未记录模型（跟随 DSH 默认）。',
        noModels: 'DSH 当前没有可用模型。',
        defaultModelTag: '（默认）',
        selectSessionForModel: '选择一个会话以查看并更改其模型。',
        modelNotFound: '该模型不在 DSH 当前模型目录中。',
        sessionNotFound: '该会话已不存在，请刷新后重试。',
        deleteSession: '删除会话',
        deletingSession: '正在删除…',
        confirmDelete: '确认删除会话',
        cancel: '取消',
        deleteHint: '仅空闲且未绑定的会话可以删除。',
        deleteConfirm: '确认删除会话 {session}？这会终止其子代理并移除历史记录，且无法撤销。',
        deleteBusySession: '会话正在运行，无法删除；请等待当前轮次结束。',
        deleteBoundSession: '当前绑定的会话不可删除；请先解除绑定或改绑其他会话。',
        deleteUnsupported: '当前 DSH 运行时不支持删除会话。',
        deleteRequiresSession: '请先选择一个会话。',
        deleteNeedsConfirmation: '删除会话需要二次确认。',
        sessionDeleted: '已删除会话：{title}。',
      },
      en: {
        sectionTitle: 'Bridge settings',
        tabLabel: 'Bridge',
        sectionDescription: 'Configure the default binding and session model through DSH’s same-origin plugin channel; the loopback bridge shares this configuration.',
        refresh: 'Refresh',
        refreshing: 'Refreshing…',
        refreshed: 'Bridge settings refreshed.',
        loading: 'Loading bridge settings…',
        loadUnavailable: 'Bridge settings are not available yet.',
        loadFailed: 'Could not load bridge settings: {message}',
        actionFailed: 'Action failed: {message}',
        statusTitle: 'Bridge runtime',
        statusRunning: 'Running',
        statusStopped: 'Not listening',
        statusUnknown: 'Unknown',
        hostLabel: 'Host',
        portLabel: 'Port',
        versionLabel: 'Version',
        startupError: 'Listener error: {message}',
        projectTitle: 'Project and session',
        projectDescription: 'Choose the project and session used for the default binding and model changes.',
        workspaceLabel: 'Default project',
        workspacePlaceholder: 'Select a project',
        noWorkspace: 'No projects available',
        workspaceOption: '{name} — {path}',
        sessionLabel: 'Session (default binding / model switch)',
        sessionPlaceholder: 'Select a session',
        noSession: 'No sessions in this project',
        sessionRunning: 'Running',
        sessionIdle: 'Idle',
        saveBinding: 'Save binding',
        savingBinding: 'Saving…',
        clearBinding: 'Unbind',
        clearingBinding: 'Unbinding…',
        bindingSummary: 'Current binding: project {workspace}; session {session}',
        none: 'None',
        sessionMissing: '{id} (not found)',
        bindingRequiresSession: 'Select a project and session before saving the binding.',
        bindingSaved: 'Default binding saved.',
        bindingCleared: 'Default binding cleared.',
        busySession: 'This session is running. Only idle sessions can switch models.',
        createTitle: 'Create a named session',
        createDescription: 'Create a new named session under the selected default project.',
        titleLabel: 'Session name',
        titlePlaceholder: 'For example: Code review',
        createModelLabel: 'Model (optional)',
        createModelPlaceholder: 'Use the DSH default model',
        reasoningLabel: 'Reasoning effort',
        reasoningDefault: 'Model default',
        reasoningNone: 'No reasoning options',
        create: 'Create session',
        creating: 'Creating…',
        created: 'Created session: {title}.',
        createRequiresWorkspace: 'Select a project first.',
        createRequiresTitle: 'Enter a session name.',
        modelTitle: 'Session model and reasoning',
        modelDescription: 'Only models from DSH’s current catalog are listed. Switching applies to idle sessions through DSH’s session controller.',
        modelLabel: 'Model',
        modelPlaceholder: 'Select a DSH model',
        applyModel: 'Apply model settings',
        switchingModel: 'Switching…',
        modelRequires: 'Select an idle session and an available DSH model.',
        modelSaved: 'Session model and reasoning settings updated.',
        currentModel: 'Current model: {model}',
        modelUnknown: 'Current model is not in the DSH catalog: {model}',
        modelUnset: 'No model recorded (follows the DSH default).',
        noModels: 'DSH has no available models.',
        defaultModelTag: ' (default)',
        selectSessionForModel: 'Select a session to view and change its model.',
        modelNotFound: 'That model is not in the current DSH catalog.',
        sessionNotFound: 'That session no longer exists. Refresh and try again.',
        deleteSession: 'Delete session',
        deletingSession: 'Deleting…',
        confirmDelete: 'Confirm deletion',
        cancel: 'Cancel',
        deleteHint: 'Only idle, unbound sessions can be deleted.',
        deleteConfirm: 'Delete session {session}? This stops its subagents and removes its history. It cannot be undone.',
        deleteBusySession: 'This session is running and cannot be deleted. Wait for the current turn to finish.',
        deleteBoundSession: 'The currently bound session cannot be deleted. Unbind it or bind another session first.',
        deleteUnsupported: 'This DSH runtime does not support session deletion.',
        deleteRequiresSession: 'Select a session first.',
        deleteNeedsConfirmation: 'Deleting a session requires an explicit confirmation.',
        sessionDeleted: 'Deleted session: {title}.',
      },
    };

    const styles = {
      card: {
        display: 'grid',
        gap: '14px',
        padding: '16px',
        border: '1px solid var(--dsw-alias-border-l2, rgba(128, 128, 128, 0.25))',
        borderRadius: '12px',
        background: 'var(--dsw-alias-bg-layer-1, transparent)',
        color: 'inherit',
        fontSize: '13px',
        lineHeight: 1.5,
      },
      header: {
        display: 'flex',
        justifyContent: 'space-between',
        alignItems: 'flex-start',
        gap: '12px',
        flexWrap: 'wrap',
      },
      headerText: { flex: '1 1 260px', minWidth: 0, display: 'grid', gap: '8px' },
      title: { margin: 0, fontSize: '16px', fontWeight: 600 },
      description: { margin: 0, color: 'var(--dsw-alias-label-secondary, currentColor)', opacity: 0.8 },
      statusBox: {
        display: 'flex',
        flexWrap: 'wrap',
        alignItems: 'center',
        gap: '6px 14px',
        padding: '8px 10px',
        border: '1px solid var(--dsw-alias-border-l2, rgba(128, 128, 128, 0.25))',
        borderRadius: '8px',
        background: 'var(--dsw-alias-bg-layer-2, transparent)',
        fontSize: '12px',
      },
      statusTitle: { fontWeight: 600 },
      statusItem: { whiteSpace: 'nowrap' },
      badge: {
        display: 'inline-flex',
        alignItems: 'center',
        padding: '1px 8px',
        border: '1px solid currentColor',
        borderRadius: '999px',
        fontSize: '12px',
        fontWeight: 500,
      },
      badgeOk: { color: 'var(--dsw-alias-state-success-primary, #15803d)' },
      badgeOff: { color: 'var(--dsw-alias-label-secondary, #6b7280)' },
      section: {
        display: 'grid',
        gap: '10px',
        paddingTop: '12px',
        borderTop: '1px solid var(--dsw-alias-border-l2, rgba(128, 128, 128, 0.18))',
      },
      heading: { margin: 0, fontSize: '14px', fontWeight: 600 },
      grid: {
        display: 'grid',
        gap: '10px',
        gridTemplateColumns: 'repeat(auto-fit, minmax(220px, 1fr))',
        alignItems: 'end',
      },
      field: { display: 'grid', gap: '4px', minWidth: 0 },
      label: { fontWeight: 500 },
      control: {
        width: '100%',
        boxSizing: 'border-box',
        minHeight: '32px',
        padding: '4px 8px',
        border: '1px solid var(--dsw-alias-border-l1, rgba(128, 128, 128, 0.35))',
        borderRadius: '6px',
        background: 'var(--dsw-alias-bg-layer-2, transparent)',
        color: 'inherit',
        font: 'inherit',
      },
      disabled: { opacity: 0.55, cursor: 'not-allowed' },
      actions: { display: 'flex', flexWrap: 'wrap', alignItems: 'center', gap: '8px' },
      button: {
        minHeight: '32px',
        padding: '4px 12px',
        border: '1px solid var(--dsw-alias-border-l1, rgba(128, 128, 128, 0.35))',
        borderRadius: '6px',
        background: 'var(--dsw-alias-bg-layer-2, transparent)',
        color: 'inherit',
        font: 'inherit',
        cursor: 'pointer',
      },
      primaryButton: {
        minHeight: '32px',
        padding: '4px 12px',
        border: '1px solid transparent',
        borderRadius: '6px',
        background: 'var(--dsw-alias-brand-primary, #2563eb)',
        color: '#ffffff',
        font: 'inherit',
        fontWeight: 600,
        cursor: 'pointer',
      },
      error: { margin: 0, color: 'var(--dsw-alias-state-error-primary, #c62828)' },
      notice: { margin: 0, color: 'var(--dsw-alias-state-success-primary, #15803d)' },
      hint: { margin: 0, color: 'var(--dsw-alias-label-secondary, currentColor)', opacity: 0.85, fontSize: '12px' },
      warning: { margin: 0, color: 'var(--dsw-alias-state-warn-primary, #b45309)' },
      tabScroll: { height: '100%', overflow: 'auto', padding: '16px', boxSizing: 'border-box' },
      tabContent: { maxWidth: '960px', margin: '0 auto' },
      confirmation: {
        display: 'grid',
        gap: '8px',
        padding: '10px',
        border: '1px solid var(--dsw-alias-state-warn-primary, #b45309)',
        borderRadius: '8px',
      },
    };

    function buttonStyle(primary, disabled) {
      return Object.assign({}, primary ? styles.primaryButton : styles.button, disabled ? styles.disabled : null);
    }

    function controlStyle(disabled) {
      return Object.assign({}, styles.control, disabled ? styles.disabled : null);
    }

    function isWindowsPath(value) {
      return /^[A-Za-z]:/.test(value) || value.startsWith('\\\\') || value.startsWith('//') || value.includes('\\');
    }

    function workspaceKey(raw) {
      const value = typeof raw === 'string' ? raw.trim().replace(/\\/g, '/').replace(/\/+$/, '') : '';
      return isWindowsPath(value) ? value.toLowerCase() : value;
    }

    function sessionsInWorkspace(sessions, workspace) {
      const key = workspaceKey(workspace);
      if (key === '' || !Array.isArray(sessions)) return [];
      return sessions.filter((session) => (
        session
        && typeof session.workspace === 'string'
        && workspaceKey(session.workspace) === key
      ));
    }

    function encodeModelKey(model) {
      return JSON.stringify([String(model.provider), String(model.id)]);
    }

    function findModel(models, key) {
      if (!Array.isArray(models) || typeof key !== 'string' || key === '') return undefined;
      return models.find((model) => encodeModelKey(model) === key);
    }

    function findSessionModel(models, session) {
      if (!Array.isArray(models) || !session || typeof session.model !== 'string' || session.model === '') return undefined;
      const provider = typeof session.model_provider === 'string' ? session.model_provider : '';
      const exact = models.find((model) => (
        model.id === session.model && (provider === '' ? model.provider === '' : model.provider === provider)
      ));
      if (exact || provider !== '') return exact;
      const matches = models.filter((model) => model.id === session.model);
      return matches.length === 1 ? matches[0] : undefined;
    }

    function deriveSelections(view, preference) {
      const pref = preference || {};
      const workspaces = Array.isArray(view.workspaces) ? view.workspaces : [];
      const sessions = Array.isArray(view.sessions) ? view.sessions : [];
      const models = Array.isArray(view.models) ? view.models : [];
      const binding = view.binding || {};

      let workspace = '';
      if (typeof pref.workspace === 'string') {
        const preferred = workspaces.find((item) => workspaceKey(item.path) === workspaceKey(pref.workspace));
        if (preferred) workspace = preferred.path;
      }
      if (workspace === '' && typeof binding.default_workspace === 'string') {
        const bound = workspaces.find((item) => workspaceKey(item.path) === workspaceKey(binding.default_workspace));
        if (bound) workspace = bound.path;
      }
      if (workspace === '' && workspaces.length > 0) workspace = workspaces[0].path;

      const scoped = sessionsInWorkspace(sessions, workspace);
      let sessionId = '';
      if (typeof pref.sessionId === 'string') {
        sessionId = pref.sessionId;
      } else if (typeof binding.default_session_id === 'string' && scoped.some((session) => session.id === binding.default_session_id)) {
        sessionId = binding.default_session_id;
      } else if (scoped.length > 0) {
        sessionId = scoped[0].id;
      }
      const session = scoped.find((item) => item.id === sessionId);

      let modelKey = '';
      if (typeof pref.modelKey === 'string') {
        modelKey = pref.modelKey;
      } else if (session) {
        const current = findSessionModel(models, session);
        modelKey = current ? encodeModelKey(current) : '';
      }
      const model = findModel(models, modelKey);
      if (!model) modelKey = '';

      let reasoningEffort = '';
      if (model) {
        const desired = typeof pref.reasoningEffort === 'string'
          ? pref.reasoningEffort
          : (session && typeof session.reasoning_effort === 'string' ? session.reasoning_effort : '');
        if (desired !== '' && model.reasoning_efforts.some((effort) => effort.id === desired)) {
          reasoningEffort = desired;
        }
      }

      return { workspace, sessionId, modelKey, reasoningEffort };
    }

    function modelDisplay(model) {
      if (!model) return '';
      const idSuffix = model.name === model.id ? '' : ` (${model.id})`;
      return `${model.name}${idSuffix} · ${model.provider_name}`;
    }

    function sessionShort(session) {
      if (!session || !session.id) return '';
      return session.title && session.title !== session.id ? `${session.title} (${session.id})` : session.id;
    }

    function sessionLabel(session, t) {
      const title = session.title && session.title !== session.id ? `${session.title} · ` : '';
      const status = session.status === 'running' ? t('sessionRunning') : t('sessionIdle');
      return `${title}${session.id} · ${status}`;
    }

    function messageFromError(error) {
      if (error && typeof error === 'object' && typeof error.message === 'string') return error.message;
      return String(error);
    }

    function localizeError(error, t, busyKey) {
      const code = error && typeof error === 'object' && typeof error.code === 'string' ? error.code : '';
      if (code === 'dsh-bridge/SESSION_BUSY') return t(busyKey || 'busySession');
      if (code === 'dsh-bridge/SESSION_BOUND') return t('deleteBoundSession');
      if (code === 'dsh-bridge/SESSION_DELETE_UNSUPPORTED') return t('deleteUnsupported');
      if (code === 'dsh-bridge/MODEL_NOT_FOUND' || code === 'dsh-bridge/MODEL_AMBIGUOUS') return t('modelNotFound');
      if (code === 'dsh-bridge/SESSION_NOT_FOUND') return t('sessionNotFound');
      return messageFromError(error);
    }

    function resolveRemoteNamespace(ctx) {
      if (typeof ctx.get === 'function') {
        return ctx.get(`remote:${REMOTE_NAMESPACE}`) ?? ctx.get(`remote.${REMOTE_NAMESPACE}`);
      }
      try {
        return ctx.remote && ctx.remote[REMOTE_NAMESPACE];
      } catch (error) {
        return undefined;
      }
    }

    async function callRemote(ctx, method, payload) {
      const namespace = resolveRemoteNamespace(ctx);
      if (!namespace || typeof namespace[method] !== 'function') {
        throw new Error('dsh-bridge Remote is not mounted');
      }
      const result = payload === undefined ? await namespace[method]() : await namespace[method](payload);
      if (!result || result.ok !== true) {
        const failure = result && result.error;
        if (failure instanceof Error) throw failure;
        throw new Error(failure && typeof failure.message === 'string' ? failure.message : 'Remote call failed');
      }
      return result.value;
    }

    function strictUnknownCodec() {
      return {
        mode: 'strict',
        typeSymbol: 'dsh-bridge/unknown',
        create() {
          return {
            parse(value) {
              return value;
            },
          };
        },
      };
    }

    function createContribution() {
      const valueParameter = () => ({
        name: 'value',
        wire: 'value',
        source: 'json',
        codec: strictUnknownCodec(),
      });
      const method = (name) => ({
        id: `${PACKAGE_NAME}#${REMOTE_NAMESPACE}/${name}`,
        service: REMOTE_NAMESPACE,
        namespace: REMOTE_NAMESPACE,
        method: name,
        invocation: { kind: 'direct' },
        parameters: [],
        result: { mode: 'src-json' },
      });
      return {
        package: PACKAGE_NAME,
        descriptors: [
          method('getState'),
          Object.assign(method('updateBinding'), { parameters: [valueParameter()] }),
          Object.assign(method('createSession'), { parameters: [valueParameter()] }),
          Object.assign(method('setSessionModel'), { parameters: [valueParameter()] }),
          Object.assign(method('deleteSession'), { parameters: [valueParameter()] }),
        ],
      };
    }

    function BridgeSettingsPanel({ ctx, t }) {
      const [view, setView] = useState(null);
      const [workspace, setWorkspace] = useState('');
      const [sessionId, setSessionId] = useState('');
      const [modelKey, setModelKey] = useState('');
      const [reasoningEffort, setReasoningEffort] = useState('');
      const [newModelKey, setNewModelKey] = useState('');
      const [newReasoningEffort, setNewReasoningEffort] = useState('');
      const [title, setTitle] = useState('');
      const [busy, setBusy] = useState(null);
      const [loading, setLoading] = useState(true);
      const [error, setError] = useState(null);
      const [notice, setNotice] = useState(null);
      const [pendingDeleteId, setPendingDeleteId] = useState(null);
      const lock = useRef(false);

      const applyView = useCallback((next, preference) => {
        const selection = deriveSelections(next, preference || {});
        setView(next);
        setWorkspace(selection.workspace);
        setSessionId(selection.sessionId);
        setModelKey(selection.modelKey);
        setReasoningEffort(selection.reasoningEffort);
        setPendingDeleteId(null);
      }, []);

      useEffect(() => {
        let active = true;
        (async () => {
          try {
            const next = await callRemote(ctx, 'getState');
            if (!active) return;
            applyView(next, {});
          } catch (failure) {
            if (active) setError(t('loadFailed', { message: localizeError(failure, t) }));
          } finally {
            if (active) setLoading(false);
          }
        })();
        return () => {
          active = false;
        };
      }, [applyView, ctx, t]);

      useEffect(() => {
        if (!view) return;
        const model = findModel(view.models, newModelKey);
        if (newModelKey !== '' && !model) {
          setNewModelKey('');
          if (newReasoningEffort !== '') setNewReasoningEffort('');
          return;
        }
        if (model && newReasoningEffort !== '' && !model.reasoning_efforts.some((effort) => effort.id === newReasoningEffort)) {
          setNewReasoningEffort('');
        }
      }, [newModelKey, newReasoningEffort, view]);

      const runTask = async (kind, task) => {
        if (lock.current) return;
        lock.current = true;
        setBusy(kind);
        setError(null);
        setNotice(null);
        try {
          const message = await task();
          if (typeof message === 'string' && message !== '') setNotice(message);
        } catch (failure) {
          setError(t('actionFailed', {
            message: localizeError(failure, t, kind === 'delete' ? 'deleteBusySession' : undefined),
          }));
        } finally {
          lock.current = false;
          setBusy(null);
        }
      };

      const refresh = () => runTask('refresh', async () => {
        const next = await callRemote(ctx, 'getState');
        applyView(next, {});
        return t('refreshed');
      });

      const saveBinding = () => runTask('binding', async () => {
        if (workspace === '' || sessionId === '') throw new Error(t('bindingRequiresSession'));
        await callRemote(ctx, 'updateBinding', { session_id: sessionId, workspace });
        const next = await callRemote(ctx, 'getState');
        applyView(next, {});
        return t('bindingSaved');
      });

      const clearBinding = () => runTask('clearBinding', async () => {
        await callRemote(ctx, 'updateBinding', { session_id: null });
        const next = await callRemote(ctx, 'getState');
        applyView(next, { workspace, sessionId: '' });
        return t('bindingCleared');
      });

      const createSession = () => runTask('create', async () => {
        const trimmed = title.trim();
        if (workspace === '') throw new Error(t('createRequiresWorkspace'));
        if (trimmed === '') throw new Error(t('createRequiresTitle'));
        const chosenModel = findModel(view && view.models, newModelKey);
        const payload = { workspace, title: trimmed };
        if (chosenModel) {
          payload.model = chosenModel.id;
          payload.provider = chosenModel.provider;
          if (newReasoningEffort !== '' && chosenModel.reasoning_efforts.some((effort) => effort.id === newReasoningEffort)) {
            payload.reasoning_effort = newReasoningEffort;
          }
        }
        const created = await callRemote(ctx, 'createSession', payload);
        setTitle('');
        setNewModelKey('');
        setNewReasoningEffort('');
        const next = await callRemote(ctx, 'getState');
        applyView(next, { workspace: created.workspace, sessionId: created.session_id });
        return t('created', { title: created.title || trimmed });
      });

      const applyModel = () => runTask('model', async () => {
        const nextSession = view && view.sessions.find((item) => item.id === sessionId);
        const chosenModel = findModel(view && view.models, modelKey);
        if (!nextSession || !chosenModel) throw new Error(t('modelRequires'));
        if (nextSession.status === 'running') throw new Error(t('busySession'));
        const payload = {
          session_id: nextSession.id,
          model: chosenModel.id,
          provider: chosenModel.provider,
        };
        if (reasoningEffort !== '' && chosenModel.reasoning_efforts.some((effort) => effort.id === reasoningEffort)) {
          payload.reasoning_effort = reasoningEffort;
        }
        await callRemote(ctx, 'setSessionModel', payload);
        const next = await callRemote(ctx, 'getState');
        applyView(next, { workspace, sessionId: nextSession.id, modelKey, reasoningEffort });
        return t('modelSaved');
      });

      if (!view) {
        return h(
          'div',
          { style: styles.card, 'data-dsh-bridge-settings': 'true' },
          h(
            'div',
            { style: styles.header },
            h(
              'div',
              { style: styles.headerText },
              h('h3', { style: styles.title }, t('sectionTitle')),
              h('p', { style: styles.description }, t('sectionDescription')),
            ),
            h(
              'button',
              {
                type: 'button',
                name: 'bridge-refresh',
                style: buttonStyle(false, loading || busy !== null),
                disabled: loading || busy !== null,
                onClick: refresh,
              },
              busy === 'refresh' ? t('refreshing') : t('refresh'),
            ),
          ),
          error ? h('p', { role: 'alert', style: styles.error }, error) : null,
          h('p', { style: styles.hint }, loading ? t('loading') : t('loadUnavailable')),
        );
      }

      const workspaces = Array.isArray(view.workspaces) ? view.workspaces : [];
      const sessions = Array.isArray(view.sessions) ? view.sessions : [];
      const models = Array.isArray(view.models) ? view.models : [];
      const binding = view.binding || {};
      const status = view.status || null;
      const scopedSessions = sessionsInWorkspace(sessions, workspace);
      const selectedSession = scopedSessions.find((session) => session.id === sessionId);
      const selectedModel = findModel(models, modelKey);
      const newModel = findModel(models, newModelKey);
      const locked = loading || busy !== null;
      const hasBinding = Boolean(binding.default_session_id || binding.default_workspace);
      const boundSession = binding.default_session_id
        ? sessions.find((session) => session.id === binding.default_session_id)
        : undefined;
      const bindingSessionText = binding.default_session_id
        ? (boundSession ? sessionShort(boundSession) : t('sessionMissing', { id: binding.default_session_id }))
        : t('none');
      const statusText = !status
        ? t('statusUnknown')
        : (status.listening ? t('statusRunning') : t('statusStopped'));
      const currentModel = selectedSession ? findSessionModel(models, selectedSession) : undefined;
      let currentModelText = t('selectSessionForModel');
      if (selectedSession) {
        if (selectedSession.model) {
          currentModelText = currentModel
            ? t('currentModel', { model: modelDisplay(currentModel) })
            : t('modelUnknown', { model: selectedSession.model });
        } else {
          currentModelText = t('modelUnset');
        }
      }
      const sessionBusy = Boolean(selectedSession && selectedSession.status === 'running');
      const modelControlsDisabled = locked || !selectedSession || sessionBusy || models.length === 0;
      const reasoningControlsDisabled = modelControlsDisabled || !selectedModel || selectedModel.reasoning_efforts.length === 0;
      const applyDisabled = locked || !selectedSession || sessionBusy || !selectedModel;
      const createDisabled = locked || workspace === '' || title.trim() === '';
      const canDeleteSelected = Boolean(
        selectedSession &&
        selectedSession.status !== 'running' &&
        binding.default_session_id !== selectedSession.id,
      );
      const deleteDisabled = locked || !canDeleteSelected;
      const confirmingDelete = Boolean(
        selectedSession &&
        pendingDeleteId === selectedSession.id &&
        canDeleteSelected,
      );

      const requestDeleteSession = () => {
        if (!canDeleteSelected || !selectedSession) return;
        setPendingDeleteId(selectedSession.id);
        setError(null);
        setNotice(null);
      };

      const confirmDeleteSession = () => runTask('delete', async () => {
        const target = selectedSession;
        if (!target) throw new Error(t('deleteRequiresSession'));
        if (!canDeleteSelected) {
          throw new Error(target.status === 'running' ? t('deleteBusySession') : t('deleteBoundSession'));
        }
        if (pendingDeleteId !== target.id) throw new Error(t('deleteNeedsConfirmation'));
        await callRemote(ctx, 'deleteSession', { session_id: target.id });
        const next = await callRemote(ctx, 'getState');
        applyView(next, { workspace: target.workspace, sessionId: '' });
        return t('sessionDeleted', { title: target.title || target.id });
      });

      return h(
        'div',
        { style: styles.card, 'data-dsh-bridge-settings': 'true' },
        h(
          'div',
          { style: styles.header },
          h(
            'div',
            { style: styles.headerText },
            h('h3', { style: styles.title }, t('sectionTitle')),
            h('p', { style: styles.description }, t('sectionDescription')),
            h(
              'div',
              { style: styles.statusBox, 'data-bridge-status': status && status.listening ? 'running' : 'stopped' },
              h('span', { style: styles.statusTitle }, t('statusTitle')),
              h('span', { style: styles.statusItem }, `${t('hostLabel')}: ${status ? status.host : '—'}`),
              h('span', { style: styles.statusItem }, `${t('portLabel')}: ${status ? status.port : '—'}`),
              h('span', { style: styles.statusItem }, `${t('versionLabel')}: ${status ? status.version : '—'}`),
              h(
                'span',
                { style: Object.assign({}, styles.badge, status && status.listening ? styles.badgeOk : styles.badgeOff) },
                statusText,
              ),
            ),
          ),
          h(
            'button',
            {
              type: 'button',
              name: 'bridge-refresh',
              style: buttonStyle(false, locked),
              disabled: locked,
              onClick: refresh,
            },
            busy === 'refresh' ? t('refreshing') : t('refresh'),
          ),
        ),
        error ? h('p', { role: 'alert', style: styles.error }, error) : null,
        notice ? h('p', { role: 'status', style: styles.notice, 'data-bridge-notice': 'true' }, notice) : null,
        status && status.error
          ? h('p', { role: 'alert', style: styles.error }, t('startupError', { message: status.error }))
          : null,
        h(
          'section',
          { style: styles.section, 'data-bridge-section': 'project' },
          h('h4', { style: styles.heading }, t('projectTitle')),
          h('p', { style: styles.description }, t('projectDescription')),
          h(
            'div',
            { style: styles.grid },
            h(
              'label',
              { style: styles.field },
              h('span', { style: styles.label }, t('workspaceLabel')),
              h(
                'select',
                {
                  name: 'bridge-workspace',
                  'aria-label': t('workspaceLabel'),
                  value: workspace,
                  style: controlStyle(locked || workspaces.length === 0),
                  disabled: locked || workspaces.length === 0,
                  onChange: (event) => applyView(view, { workspace: event.target.value }),
                },
                workspaces.length === 0
                  ? h('option', { value: '' }, t('noWorkspace'))
                  : [
                    workspace === '' ? h('option', { key: '__placeholder', value: '' }, t('workspacePlaceholder')) : null,
                    ...workspaces.map((item) => h(
                      'option',
                      { key: item.path, value: item.path },
                      t('workspaceOption', { name: item.name, path: item.path }),
                    )),
                  ],
              ),
            ),
            h(
              'label',
              { style: styles.field },
              h('span', { style: styles.label }, t('sessionLabel')),
              h(
                'select',
                {
                  name: 'bridge-session',
                  'aria-label': t('sessionLabel'),
                  value: sessionId,
                  style: controlStyle(locked || workspace === '' || scopedSessions.length === 0),
                  disabled: locked || workspace === '' || scopedSessions.length === 0,
                  onChange: (event) => applyView(view, { workspace, sessionId: event.target.value }),
                },
                [
                  h('option', { key: '__placeholder', value: '' }, scopedSessions.length > 0 ? t('sessionPlaceholder') : t('noSession')),
                  ...scopedSessions.map((session) => h(
                    'option',
                    { key: session.id, value: session.id },
                    sessionLabel(session, t),
                  )),
                ],
              ),
            ),
          ),
          h(
            'div',
            { style: styles.actions },
            h(
              'button',
              {
                type: 'button',
                name: 'bridge-save-binding',
                style: buttonStyle(true, locked || workspace === '' || sessionId === ''),
                disabled: locked || workspace === '' || sessionId === '',
                onClick: saveBinding,
              },
              busy === 'binding' ? t('savingBinding') : t('saveBinding'),
            ),
            h(
              'button',
              {
                type: 'button',
                name: 'bridge-clear-binding',
                style: buttonStyle(false, locked || !hasBinding),
                disabled: locked || !hasBinding,
                onClick: clearBinding,
              },
              busy === 'clearBinding' ? t('clearingBinding') : t('clearBinding'),
            ),
            h(
              'button',
              {
                type: 'button',
                name: 'bridge-delete-session',
                style: buttonStyle(false, deleteDisabled),
                disabled: deleteDisabled,
                onClick: requestDeleteSession,
              },
              busy === 'delete' ? t('deletingSession') : t('deleteSession'),
            ),
          ),
          h(
            'p',
            { style: styles.hint, 'data-bridge-binding-summary': 'true' },
            t('bindingSummary', {
              workspace: binding.default_workspace || t('none'),
              session: bindingSessionText,
            }),
          ),
          h(
            'p',
            { style: styles.hint, 'data-bridge-delete-hint': 'true' },
            t('deleteHint'),
          ),
          sessionBusy
            ? h('p', { role: 'status', style: styles.warning }, t('busySession'))
            : null,
          confirmingDelete
            ? h(
              'div',
              {
                style: styles.confirmation,
                role: 'group',
                'data-bridge-delete-confirmation': 'true',
              },
              h(
                'p',
                { style: styles.warning },
                t('deleteConfirm', { session: sessionShort(selectedSession) }),
              ),
              h(
                'div',
                { style: styles.actions },
                h(
                  'button',
                  {
                    type: 'button',
                    name: 'bridge-confirm-delete-session',
                    style: buttonStyle(true, locked),
                    disabled: locked,
                    onClick: confirmDeleteSession,
                  },
                  busy === 'delete' ? t('deletingSession') : t('confirmDelete'),
                ),
                h(
                  'button',
                  {
                    type: 'button',
                    name: 'bridge-cancel-delete-session',
                    style: buttonStyle(false, locked),
                    disabled: locked,
                    onClick: () => setPendingDeleteId(null),
                  },
                  t('cancel'),
                ),
              ),
            )
            : null,
        ),
        h(
          'section',
          { style: styles.section, 'data-bridge-section': 'create' },
          h('h4', { style: styles.heading }, t('createTitle')),
          h('p', { style: styles.description }, t('createDescription')),
          h(
            'div',
            { style: styles.grid },
            h(
              'label',
              { style: styles.field },
              h('span', { style: styles.label }, t('titleLabel')),
              h('input', {
                type: 'text',
                name: 'bridge-create-title',
                'aria-label': t('titleLabel'),
                value: title,
                placeholder: t('titlePlaceholder'),
                autoComplete: 'off',
                style: controlStyle(locked),
                disabled: locked,
                onChange: (event) => setTitle(event.target.value),
              }),
            ),
            h(
              'label',
              { style: styles.field },
              h('span', { style: styles.label }, t('createModelLabel')),
              h(
                'select',
                {
                  name: 'bridge-create-model',
                  'aria-label': t('createModelLabel'),
                  value: newModelKey,
                  style: controlStyle(locked),
                  disabled: locked,
                  onChange: (event) => {
                    setNewModelKey(event.target.value);
                    setNewReasoningEffort('');
                  },
                },
                [
                  h('option', { key: '__default', value: '' }, t('createModelPlaceholder')),
                  ...models.map((item) => h(
                    'option',
                    { key: encodeModelKey(item), value: encodeModelKey(item) },
                    `${modelDisplay(item)}${item.is_default ? t('defaultModelTag') : ''}`,
                  )),
                ],
              ),
            ),
            h(
              'label',
              { style: styles.field },
              h('span', { style: styles.label }, t('reasoningLabel')),
              h(
                'select',
                {
                  name: 'bridge-create-reasoning',
                  'aria-label': t('reasoningLabel'),
                  value: newReasoningEffort,
                  style: controlStyle(locked || !newModel || newModel.reasoning_efforts.length === 0),
                  disabled: locked || !newModel || newModel.reasoning_efforts.length === 0,
                  onChange: (event) => setNewReasoningEffort(event.target.value),
                },
                [
                  h('option', { key: '__default', value: '' }, newModel && newModel.reasoning_efforts.length > 0 ? t('reasoningDefault') : t('reasoningNone')),
                  ...(newModel ? newModel.reasoning_efforts.map((effort) => h(
                    'option',
                    { key: effort.id, value: effort.id, title: effort.description },
                    effort.name,
                  )) : []),
                ],
              ),
            ),
          ),
          h(
            'div',
            { style: styles.actions },
            h(
              'button',
              {
                type: 'button',
                name: 'bridge-create-session',
                style: buttonStyle(true, createDisabled),
                disabled: createDisabled,
                onClick: createSession,
              },
              busy === 'create' ? t('creating') : t('create'),
            ),
          ),
          models.length === 0 ? h('p', { style: styles.hint }, t('noModels')) : null,
        ),
        h(
          'section',
          { style: styles.section, 'data-bridge-section': 'model' },
          h('h4', { style: styles.heading }, t('modelTitle')),
          h('p', { style: styles.description }, t('modelDescription')),
          h('p', { style: styles.hint, 'data-bridge-current-model': 'true' }, currentModelText),
          h(
            'div',
            { style: styles.grid },
            h(
              'label',
              { style: styles.field },
              h('span', { style: styles.label }, t('modelLabel')),
              h(
                'select',
                {
                  name: 'bridge-model',
                  'aria-label': t('modelLabel'),
                  value: modelKey,
                  style: controlStyle(modelControlsDisabled),
                  disabled: modelControlsDisabled,
                  onChange: (event) => {
                    setModelKey(event.target.value);
                    setReasoningEffort('');
                  },
                },
                [
                  h('option', { key: '__placeholder', value: '' }, models.length > 0 ? t('modelPlaceholder') : t('noModels')),
                  ...models.map((item) => h(
                    'option',
                    { key: encodeModelKey(item), value: encodeModelKey(item) },
                    `${modelDisplay(item)}${item.is_default ? t('defaultModelTag') : ''}`,
                  )),
                ],
              ),
            ),
            h(
              'label',
              { style: styles.field },
              h('span', { style: styles.label }, t('reasoningLabel')),
              h(
                'select',
                {
                  name: 'bridge-model-reasoning',
                  'aria-label': t('reasoningLabel'),
                  value: reasoningEffort,
                  style: controlStyle(reasoningControlsDisabled),
                  disabled: reasoningControlsDisabled,
                  onChange: (event) => setReasoningEffort(event.target.value),
                },
                [
                  h('option', { key: '__default', value: '' }, selectedModel && selectedModel.reasoning_efforts.length > 0 ? t('reasoningDefault') : t('reasoningNone')),
                  ...(selectedModel ? selectedModel.reasoning_efforts.map((effort) => h(
                    'option',
                    { key: effort.id, value: effort.id, title: effort.description },
                    effort.name,
                  )) : []),
                ],
              ),
            ),
          ),
          h(
            'div',
            { style: styles.actions },
            h(
              'button',
              {
                type: 'button',
                name: 'bridge-apply-model',
                style: buttonStyle(true, applyDisabled),
                disabled: applyDisabled,
                onClick: applyModel,
              },
              busy === 'model' ? t('switchingModel') : t('applyModel'),
            ),
          ),
        ),
      );
    }

    function createSlotComponent(ctx) {
      return function BridgeSettingsSlot(props) {
        const subject = props && props.subject;
        if (!subject || subject.kind !== 'bundle' || !subject.pkg || subject.pkg.name !== PACKAGE_NAME) {
          return null;
        }
        const t = typeof props.t === 'function' ? props.t : ctx.locale.bind(LOCALE_NAMESPACE);
        return h(BridgeSettingsPanel, { ctx, t });
      };
    }

    function createTabComponent(ctx) {
      return function BridgeTab(props) {
        const t = props && typeof props.t === 'function' ? props.t : ctx.locale.bind(LOCALE_NAMESPACE);
        return h(
          'div',
          { style: styles.tabScroll, 'data-dsh-bridge-tab': 'true' },
          h(
            'div',
            { style: styles.tabContent },
            h(BridgeSettingsPanel, { ctx, t }),
          ),
        );
      };
    }

    async function apply(ctx) {
      await ctx.remote.$mount(createContribution());
      ctx.effect(
        () => ctx.locale.register(LOCALE_NAMESPACE, messages),
        'dsh-bridge: client dictionaries',
      );
      ctx.effect(
        () => ctx.slots.inject(SLOT_NAME, () => ctx.slots.register({
          name: SLOT_NAME,
          id: 'dsh-bridge.settings',
          order: 100,
          locale: LOCALE_NAMESPACE,
        }, createSlotComponent(ctx))),
        'dsh-bridge: plugin settings panel',
      );
      ctx.effect(
        () => ctx.slots.inject(TAB_SLOT_NAME, () => ctx.slots.register({
          name: TAB_SLOT_NAME,
          id: 'dsh-bridge',
          order: 40,
          locale: LOCALE_NAMESPACE,
          label: () => ctx.locale.bind(LOCALE_NAMESPACE)('tabLabel'),
        }, createTabComponent(ctx))),
        'dsh-bridge: conversation view tab',
      );
    }

    return {
      name: PACKAGE_NAME,
      inject: ['slots', 'locale', 'remote'],
      apply,
    };
  },
});
