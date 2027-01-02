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
        cleanupTitle: '旧会话自动清理',
        cleanupDescription: '仅自动清理经桥接创建或显式绑定的 DSH 会话；按工作区保留最近的会话，并在同时超过数量与空闲时间限制后删除旧会话。',
        cleanupEnabled: '启用自动清理',
        cleanupKeep: '每个工作区保留数量',
        cleanupMaxAge: '最大空闲天数',
        cleanupInterval: '巡检间隔（分钟）',
        cleanupHint: '保留数量与最大空闲天数需同时超出才会删除；默认绑定和运行中的会话始终跳过。预览与立即清理按手动方式执行，不受“启用自动清理”开关影响。',
        saveCleanupPolicy: '保存清理策略',
        savingCleanupPolicy: '正在保存策略…',
        cleanupPolicySaved: '旧会话自动清理策略已保存。',
        cleanupPolicyInvalid: '保留数量须为 0–1000 的整数，最大空闲天数须为 0–3650 的整数，巡检间隔须为 5–10080 分钟的整数。',
        previewCleanup: '预览待清理',
        previewingCleanup: '正在预览…',
        runCleanup: '立即清理',
        cleaningUp: '正在清理…',
        cleanupManaged: '托管会话数：{count}',
        cleanupNeverRun: '尚未执行过清理。',
        cleanupSkippedDisabled: '未执行：自动清理已关闭。',
        cleanupPreviewDone: '预览完成：{count} 个会话会被清理。',
        cleanupRunDone: '清理完成：已删除 {count} 个会话。',
        cleanupSkippedCount: '跳过 {count} 个。',
        cleanupErrorCount: '{count} 个删除失败。',
        cleanupLastResult: '上次结果：{summary}',
        cleanupPreviewHeading: '待清理候选（尚未删除）',
        cleanupPreviewEmpty: '当前没有符合清理条件的托管会话。',
        cleanupNeedsPreview: '请先点击“预览待清理”，确认候选后再执行清理。',
        cleanupConfirm: '确认清理所列会话',
        cleanupPreviewWarning: '清理后不可恢复。请确认以下会话不再需要；实际删除只会针对本次预览列出的会话。',
        cleanupCandidateTime: '最近更新：{time}',
        cleanupCandidateWorkspace: '工作区：{workspace}',
        cleanupCandidateUntitled: '未命名会话',
        defaultModelTitle: '桥接默认模型（推理档位自适应）',
        defaultModelDescription: '设置新建 DSH 会话时桥接自动套用的全局默认模型；仅列出 DSH 实时模型目录中的模型。调用方显式传入模型时始终以调用方为准。',
        defaultModelCurrent: '当前默认模型：{model}',
        defaultModelUnset: '未配置默认模型（新建会话沿用调用方的模型与档位）。',
        defaultModelMissing: '{model}（不在当前 DSH 模型目录中）',
        defaultModelModelLabel: '默认模型 / 渠道',
        defaultModelModelPlaceholder: '请选择 DSH 实时目录中的模型',
        defaultModelProviderSuffix: ' · 渠道 {provider}',
        defaultModelModeLabel: '推理档位模式',
        defaultModelModeAdaptive: 'adaptive（自适应，推荐）：按任务难度动态选档，不提交固定档位',
        defaultModelModeFixed: 'fixed（固定档位）：未显式传档位时回退到下方固定档位',
        defaultModelEffortLabel: '固定推理档位',
        defaultModelEffortNone: '该模型无可用推理档位',
        defaultModelEffortPlaceholder: '请选择该模型支持的档位',
        defaultModelSave: '保存默认模型',
        defaultModelSaving: '正在保存默认模型…',
        defaultModelSaved: '桥接默认模型已保存：{model}（{mode}）。',
        defaultModelSavedFixed: '桥接默认模型已保存：{model}（固定档位 {effort}）。',
        defaultModelCleared: '桥接默认模型已清除，新建会话将沿用调用方的模型与档位。',
        defaultModelClear: '清除默认',
        defaultModelClearing: '正在清除默认模型…',
        defaultModelNoCatalog: 'DSH 模型目录暂不可用：仅可查看当前默认模型或清除默认；恢复后请刷新再保存。',
        defaultModelRequires: '请选择一个当前 DSH 模型目录中的模型。',
        defaultModelFixedEffortUnsupported: '所选模型不支持该固定档位，请重新选择可用档位。',
        reasoningNotSupported: '所选模型不支持该推理档位，请重新选择。',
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
        cleanupTitle: 'Automatic old-session cleanup',
        cleanupDescription: 'Only DSH sessions created or explicitly bound through the bridge are cleaned up. Per workspace, newer sessions are kept; older idle sessions are deleted only after both the count and idle-age limits are exceeded.',
        cleanupEnabled: 'Enable automatic cleanup',
        cleanupKeep: 'Sessions kept per workspace',
        cleanupMaxAge: 'Maximum idle age (days)',
        cleanupInterval: 'Sweep interval (minutes)',
        cleanupHint: 'A session is deleted only when both the count and idle-age limits are exceeded. The default-bound session and running sessions are always skipped. Preview and cleanup now run manually even when automatic cleanup is disabled.',
        saveCleanupPolicy: 'Save cleanup policy',
        savingCleanupPolicy: 'Saving policy…',
        cleanupPolicySaved: 'Cleanup policy saved.',
        cleanupPolicyInvalid: 'Keep count must be an integer from 0 to 1000, maximum idle age from 0 to 3650 days, and interval from 5 to 10080 minutes.',
        previewCleanup: 'Preview cleanup',
        previewingCleanup: 'Previewing…',
        runCleanup: 'Clean up now',
        cleaningUp: 'Cleaning up…',
        cleanupManaged: 'Managed sessions: {count}',
        cleanupNeverRun: 'No cleanup has run yet.',
        cleanupSkippedDisabled: 'Not run: automatic cleanup is disabled.',
        cleanupPreviewDone: 'Preview complete: {count} session(s) would be cleaned up.',
        cleanupRunDone: 'Cleanup complete: {count} session(s) deleted.',
        cleanupSkippedCount: '{count} skipped.',
        cleanupErrorCount: '{count} deletion error(s).',
        cleanupLastResult: 'Last result: {summary}',
        cleanupPreviewHeading: 'Candidates to clean up (not deleted yet)',
        cleanupPreviewEmpty: 'No managed sessions currently match the cleanup criteria.',
        cleanupNeedsPreview: 'Preview the candidates first, then confirm the cleanup.',
        cleanupConfirm: 'Confirm cleanup of listed sessions',
        cleanupPreviewWarning: 'Cleanup cannot be undone. Confirm these sessions are no longer needed; only sessions listed in this preview can be deleted.',
        cleanupCandidateTime: 'Last updated: {time}',
        cleanupCandidateWorkspace: 'Workspace: {workspace}',
        cleanupCandidateUntitled: 'Untitled session',
        defaultModelTitle: 'Bridge default model (adaptive reasoning)',
        defaultModelDescription: 'Global default model the bridge applies to new DSH sessions when the caller does not pass one. Only models from DSH’s live catalog are listed; an explicit caller model always wins.',
        defaultModelCurrent: 'Current default model: {model}',
        defaultModelUnset: 'No default model configured (new sessions follow the caller’s model and effort).',
        defaultModelMissing: '{model} (not in the current DSH catalog)',
        defaultModelModelLabel: 'Default model / provider',
        defaultModelModelPlaceholder: 'Select a model from the live DSH catalog',
        defaultModelProviderSuffix: ' · provider {provider}',
        defaultModelModeLabel: 'Reasoning effort mode',
        defaultModelModeAdaptive: 'adaptive (recommended): pick the effort per task difficulty, submit no fixed effort',
        defaultModelModeFixed: 'fixed: fall back to the fixed effort below when the caller omits one',
        defaultModelEffortLabel: 'Fixed reasoning effort',
        defaultModelEffortNone: 'This model has no reasoning options',
        defaultModelEffortPlaceholder: 'Select an effort supported by this model',
        defaultModelSave: 'Save default model',
        defaultModelSaving: 'Saving default model…',
        defaultModelSaved: 'Bridge default model saved: {model} ({mode}).',
        defaultModelSavedFixed: 'Bridge default model saved: {model} (fixed effort {effort}).',
        defaultModelCleared: 'Bridge default model cleared; new sessions follow the caller’s model and effort.',
        defaultModelClear: 'Clear default',
        defaultModelClearing: 'Clearing default model…',
        defaultModelNoCatalog: 'The DSH model catalog is temporarily unavailable: you can still view or clear the current default; refresh and save once it returns.',
        defaultModelRequires: 'Select a model from the current DSH catalog.',
        defaultModelFixedEffortUnsupported: 'The selected model does not support that fixed effort. Pick an available one.',
        reasoningNotSupported: 'The selected model does not support that reasoning effort.',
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
      candidateList: {
        display: 'grid',
        gap: '6px',
        margin: 0,
        padding: '8px 10px 8px 26px',
        border: '1px solid var(--dsw-alias-border-l2, rgba(128, 128, 128, 0.25))',
        borderRadius: '8px',
        background: 'var(--dsw-alias-bg-layer-2, transparent)',
      },
      candidateItem: { display: 'grid', gap: '2px', minWidth: 0 },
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
      if (code === 'dsh-bridge/REASONING_EFFORT_NOT_SUPPORTED') return t('reasoningNotSupported');
      if (code === 'dsh-bridge/SESSION_NOT_FOUND') return t('sessionNotFound');
      return messageFromError(error);
    }

    /**
     * Find the catalog entry a stored default model points at. Matches by id
     * and provider; a stored entry with an empty provider only matches a
     * uniquely offered model id. A saved value that is not in the live catalog
     * returns undefined so the card can still show it and allow clearing.
     */
    function findDefaultModel(models, saved) {
      if (!Array.isArray(models) || !saved || typeof saved.model !== 'string' || saved.model === '') return undefined;
      const provider = typeof saved.provider === 'string' ? saved.provider : '';
      if (provider !== '') return models.find((model) => model.id === saved.model && model.provider === provider);
      const matches = models.filter((model) => model.id === saved.model);
      return matches.length === 1 ? matches[0] : undefined;
    }

    function defaultModelLabel(saved, t) {
      const id = saved.model;
      const provider = typeof saved.provider === 'string' && saved.provider !== '' ? saved.provider : '';
      return provider === '' ? id : `${id}${t('defaultModelProviderSuffix', { provider })}`;
    }

    function savedDefaultMode(saved) {
      return saved && saved.reasoning_mode === 'fixed' ? 'fixed' : 'adaptive';
    }

    function supportedEffortIds(model) {
      return model && Array.isArray(model.reasoning_efforts)
        ? model.reasoning_efforts.map((effort) => effort.id)
        : [];
    }

    function pickEffort(model, preferred) {
      const ids = supportedEffortIds(model);
      if (ids.length === 0) return '';
      if (typeof preferred === 'string' && preferred !== '' && ids.includes(preferred)) return preferred;
      return ids[0];
    }

    // Derive the editable default-model draft from the single source of truth
    // (state.default_model) plus the live catalog. A saved value missing from
    // the catalog stays visible via savedDefaultModel but is not selectable.
    function deriveDefaultModelDraft(view) {
      const models = view && Array.isArray(view.models) ? view.models : [];
      const saved = view && view.default_model && typeof view.default_model.model === 'string'
        ? view.default_model
        : null;
      const matched = saved ? findDefaultModel(models, saved) : undefined;
      const mode = saved ? savedDefaultMode(saved) : 'adaptive';
      return {
        modelKey: matched ? encodeModelKey(matched) : '',
        mode,
        effort: mode === 'fixed' && matched ? pickEffort(matched, saved ? saved.reasoning_effort : '') : '',
      };
    }

    function buildDefaultModelPayload(model, mode, effort) {
      if (!model) return null;
      if (mode === 'fixed') {
        if (typeof effort !== 'string' || effort === '' || !supportedEffortIds(model).includes(effort)) return null;
        return {
          model: model.id,
          provider: model.provider,
          reasoning_mode: 'fixed',
          reasoning_effort: effort,
        };
      }
      // Adaptive mode deliberately leaves reasoning_effort out entirely.
      return { model: model.id, provider: model.provider, reasoning_mode: 'adaptive' };
    }

    function cleanupResultSummary(result, t) {
      if (!result) return t('cleanupNeverRun');
      if (result.skipped_disabled) return t('cleanupSkippedDisabled');
      const candidates = Array.isArray(result.candidates) ? result.candidates.length : 0;
      const deleted = Array.isArray(result.deleted_session_ids) ? result.deleted_session_ids.length : 0;
      const skipped = Array.isArray(result.skipped) ? result.skipped.length : 0;
      const errors = Array.isArray(result.errors) ? result.errors.length : 0;
      const parts = [
        result.dry_run
          ? t('cleanupPreviewDone', { count: candidates })
          : t('cleanupRunDone', { count: deleted }),
      ];
      if (skipped > 0) parts.push(t('cleanupSkippedCount', { count: skipped }));
      if (errors > 0) parts.push(t('cleanupErrorCount', { count: errors }));
      if (result.unsupported) parts.push(t('deleteUnsupported'));
      return parts.join(' ');
    }

    function cleanupInteger(raw, min, max) {
      const text = String(raw).trim();
      if (!/^-?\d+$/.test(text)) return null;
      const value = Number(text);
      if (!Number.isSafeInteger(value) || value < min || value > max) return null;
      return value;
    }

    function formatCleanupTime(value) {
      if (typeof value !== 'number' || !Number.isFinite(value)) return '—';
      const date = new Date(value);
      if (Number.isNaN(date.getTime())) return '—';
      return date.toISOString().replace('T', ' ').replace(/\.\d{3}Z$/, ' UTC');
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
        // Preserve the structured error code so localizeError can map it to a
        // localized message; plain {code, message} failures arrive without Error prototype.
        const message = failure && typeof failure.message === 'string' ? failure.message : 'Remote call failed';
        const code = failure && typeof failure.code === 'string' ? failure.code : undefined;
        throw Object.assign(new Error(message), code === undefined ? {} : { code });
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
          Object.assign(method('setDefaultModel'), { parameters: [valueParameter()] }),
          Object.assign(method('createSession'), { parameters: [valueParameter()] }),
          Object.assign(method('setSessionModel'), { parameters: [valueParameter()] }),
          Object.assign(method('deleteSession'), { parameters: [valueParameter()] }),
          Object.assign(method('updateCleanupPolicy'), { parameters: [valueParameter()] }),
          Object.assign(method('runCleanup'), { parameters: [valueParameter()] }),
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
      const [cleanupEnabled, setCleanupEnabled] = useState(true);
      const [cleanupKeep, setCleanupKeep] = useState('3');
      const [cleanupMaxAge, setCleanupMaxAge] = useState('7');
      const [cleanupInterval, setCleanupInterval] = useState('60');
      const [cleanupPreview, setCleanupPreview] = useState(null);
      const [defaultModelKey, setDefaultModelKey] = useState('');
      const [defaultModelMode, setDefaultModelMode] = useState('adaptive');
      const [defaultModelEffort, setDefaultModelEffort] = useState('');
      const lock = useRef(false);
      const mountedRef = useRef(true);

      useEffect(() => {
        mountedRef.current = true;
        return () => {
          mountedRef.current = false;
        };
      }, []);

      const applyView = useCallback((next, preference) => {
        if (!mountedRef.current) return;
        const selection = deriveSelections(next, preference || {});
        const cleanupPolicy = next && next.cleanup && next.cleanup.policy ? next.cleanup.policy : {};
        const defaultModel = next && next.default_model && typeof next.default_model.model === 'string'
          ? next.default_model
          : null;
        const defaultDraft = deriveDefaultModelDraft(next);
        setView(next);
        setWorkspace(selection.workspace);
        setSessionId(selection.sessionId);
        setModelKey(selection.modelKey);
        setReasoningEffort(selection.reasoningEffort);
        setPendingDeleteId(null);
        setCleanupEnabled(cleanupPolicy.enabled !== false);
        setCleanupKeep(String(typeof cleanupPolicy.keep_per_workspace === 'number' ? cleanupPolicy.keep_per_workspace : 3));
        setCleanupMaxAge(String(typeof cleanupPolicy.max_age_days === 'number' ? cleanupPolicy.max_age_days : 7));
        setCleanupInterval(String(typeof cleanupPolicy.interval_minutes === 'number' ? cleanupPolicy.interval_minutes : 60));
        // Any view change can alter the candidate set; a stale preview must never authorize deletion.
        setCleanupPreview(null);
        setDefaultModelKey(defaultDraft.modelKey);
        setDefaultModelMode(defaultDraft.mode);
        setDefaultModelEffort(defaultDraft.effort);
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
        if (!view || !mountedRef.current) return;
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
        if (!mountedRef.current) return;
        lock.current = true;
        setBusy(kind);
        setError(null);
        setNotice(null);
        try {
          const message = await task();
          // The panel may have unmounted while awaiting; never update state after unmount.
          if (mountedRef.current && typeof message === 'string' && message !== '') setNotice(message);
        } catch (failure) {
          if (mountedRef.current) {
            setError(t('actionFailed', {
              message: localizeError(failure, t, kind === 'delete' ? 'deleteBusySession' : undefined),
            }));
          }
        } finally {
          lock.current = false;
          if (mountedRef.current) setBusy(null);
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
      const cleanupPreviewCandidates = cleanupPreview && cleanupPreview.dry_run === true && Array.isArray(cleanupPreview.candidates)
        ? cleanupPreview.candidates.filter((candidate) => candidate && typeof candidate.session_id === 'string')
        : [];
      const cleanupRunDisabled = locked || cleanupPreviewCandidates.length === 0;

      // Default-model card: rendering is driven only by state.default_model and state.models.
      const defaultModel = view.default_model && typeof view.default_model.model === 'string'
        ? view.default_model
        : null;
      const selectedDefault = findModel(models, defaultModelKey);
      const defaultModelInCatalog = Boolean(defaultModel && findDefaultModel(models, defaultModel));
      let defaultModelText = t('defaultModelUnset');
      if (defaultModel) {
        const label = defaultModelLabel(defaultModel, t);
        defaultModelText = defaultModelInCatalog
          ? t('defaultModelCurrent', { model: label })
          : t('defaultModelCurrent', { model: t('defaultModelMissing', { model: label }) });
      }
      const catalogUnavailable = models.length === 0;
      const defaultControlsDisabled = locked || catalogUnavailable;
      const selectedDefaultEfforts = supportedEffortIds(selectedDefault);
      const fixedEffortDisabled = defaultControlsDisabled || defaultModelMode !== 'fixed' || selectedDefaultEfforts.length === 0;
      const defaultModelDraft = buildDefaultModelPayload(selectedDefault, defaultModelMode, defaultModelEffort);
      const saveDefaultDisabled = defaultControlsDisabled || !defaultModelDraft;
      const canClearDefault = defaultModel !== null;
      const clearDefaultDisabled = locked || !canClearDefault;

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

      const saveCleanupPolicy = () => runTask('cleanupPolicy', async () => {
        const keep = cleanupInteger(cleanupKeep, 0, 1000);
        const maxAge = cleanupInteger(cleanupMaxAge, 0, 3650);
        const interval = cleanupInteger(cleanupInterval, 5, 10080);
        if (keep === null || maxAge === null || interval === null) throw new Error(t('cleanupPolicyInvalid'));
        await callRemote(ctx, 'updateCleanupPolicy', {
          enabled: cleanupEnabled,
          keep_per_workspace: keep,
          max_age_days: maxAge,
          interval_minutes: interval,
        });
        const next = await callRemote(ctx, 'getState');
        applyView(next, { workspace, sessionId });
        setCleanupPreview(null);
        return t('cleanupPolicySaved');
      });

      const previewCleanup = () => runTask('cleanupPreview', async () => {
        const result = await callRemote(ctx, 'runCleanup', { dry_run: true });
        const next = await callRemote(ctx, 'getState');
        applyView(next, { workspace, sessionId });
        setCleanupPreview(result && result.dry_run === true ? result : null);
        return cleanupResultSummary(result, t);
      });

      const runCleanupNow = () => runTask('cleanupRun', async () => {
        const preview = cleanupPreview;
        if (!preview || preview.dry_run !== true) throw new Error(t('cleanupNeedsPreview'));
        const confirmedIds = (Array.isArray(preview.candidates) ? preview.candidates : [])
          .map((candidate) => candidate && typeof candidate.session_id === 'string' ? candidate.session_id : '')
          .filter((id) => id !== '');
        if (confirmedIds.length === 0) throw new Error(t('cleanupPreviewEmpty'));
        const result = await callRemote(ctx, 'runCleanup', {
          dry_run: false,
          confirmed_session_ids: confirmedIds,
        });
        const next = await callRemote(ctx, 'getState');
        applyView(next, { workspace, sessionId });
        setCleanupPreview(null);
        return cleanupResultSummary(result, t);
      });

      const saveDefaultModel = () => runTask('defaultModelSave', async () => {
        const chosenModel = findModel(view && view.models, defaultModelKey);
        if (!chosenModel) throw new Error(t('defaultModelRequires'));
        const payload = buildDefaultModelPayload(chosenModel, defaultModelMode, defaultModelEffort);
        if (!payload) throw new Error(t('defaultModelFixedEffortUnsupported'));
        await callRemote(ctx, 'setDefaultModel', { default_model: payload });
        const next = await callRemote(ctx, 'getState');
        applyView(next, { workspace, sessionId });
        const stored = next && next.default_model ? next.default_model : null;
        const shown = stored ? defaultModelLabel(stored, t) : modelDisplay(chosenModel);
        if (payload.reasoning_mode === 'fixed') {
          return t('defaultModelSavedFixed', { model: shown, effort: payload.reasoning_effort });
        }
        return t('defaultModelSaved', { model: shown, mode: payload.reasoning_mode });
      });

      const clearDefaultModel = () => runTask('defaultModelClear', async () => {
        await callRemote(ctx, 'setDefaultModel', null);
        const next = await callRemote(ctx, 'getState');
        applyView(next, { workspace, sessionId });
        return t('defaultModelCleared');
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
        h(
          'section',
          { style: styles.section, 'data-bridge-section': 'cleanup' },
          h('h4', { style: styles.heading }, t('cleanupTitle')),
          h('p', { style: styles.description }, t('cleanupDescription')),
          h(
            'label',
            { style: styles.field },
            h(
              'span',
              { style: styles.label },
              h('input', {
                type: 'checkbox',
                name: 'bridge-cleanup-enabled',
                'aria-label': t('cleanupEnabled'),
                checked: cleanupEnabled,
                disabled: locked,
                onChange: (event) => setCleanupEnabled(event.target.checked),
              }),
              ` ${t('cleanupEnabled')}`,
            ),
          ),
          h(
            'div',
            { style: styles.grid },
            h(
              'label',
              { style: styles.field },
              h('span', { style: styles.label }, t('cleanupKeep')),
              h('input', {
                type: 'number',
                name: 'bridge-cleanup-keep',
                'aria-label': t('cleanupKeep'),
                min: 0,
                max: 1000,
                step: 1,
                value: cleanupKeep,
                style: controlStyle(locked),
                disabled: locked,
                onChange: (event) => setCleanupKeep(event.target.value),
              }),
            ),
            h(
              'label',
              { style: styles.field },
              h('span', { style: styles.label }, t('cleanupMaxAge')),
              h('input', {
                type: 'number',
                name: 'bridge-cleanup-max-age',
                'aria-label': t('cleanupMaxAge'),
                min: 0,
                max: 3650,
                step: 1,
                value: cleanupMaxAge,
                style: controlStyle(locked),
                disabled: locked,
                onChange: (event) => setCleanupMaxAge(event.target.value),
              }),
            ),
            h(
              'label',
              { style: styles.field },
              h('span', { style: styles.label }, t('cleanupInterval')),
              h('input', {
                type: 'number',
                name: 'bridge-cleanup-interval',
                'aria-label': t('cleanupInterval'),
                min: 5,
                max: 10080,
                step: 1,
                value: cleanupInterval,
                style: controlStyle(locked),
                disabled: locked,
                onChange: (event) => setCleanupInterval(event.target.value),
              }),
            ),
          ),
          h(
            'div',
            { style: styles.actions },
            h(
              'button',
              {
                type: 'button',
                name: 'bridge-cleanup-save-policy',
                style: buttonStyle(true, locked),
                disabled: locked,
                onClick: saveCleanupPolicy,
              },
              busy === 'cleanupPolicy' ? t('savingCleanupPolicy') : t('saveCleanupPolicy'),
            ),
            h(
              'button',
              {
                type: 'button',
                name: 'bridge-cleanup-preview',
                style: buttonStyle(false, locked),
                disabled: locked,
                onClick: previewCleanup,
              },
              busy === 'cleanupPreview' ? t('previewingCleanup') : t('previewCleanup'),
            ),
            h(
              'button',
              {
                type: 'button',
                name: 'bridge-cleanup-run',
                style: buttonStyle(true, cleanupRunDisabled),
                disabled: cleanupRunDisabled,
                onClick: runCleanupNow,
              },
              busy === 'cleanupRun' ? t('cleaningUp') : t('cleanupConfirm'),
            ),
          ),
          h('p', { style: styles.hint }, t('cleanupHint')),
          cleanupPreview
            ? h(
              'div',
              { style: styles.confirmation, 'data-bridge-cleanup-preview': 'true' },
              h('p', { style: styles.warning }, t('cleanupPreviewWarning')),
              h('p', { style: styles.label }, t('cleanupPreviewHeading')),
              cleanupPreviewCandidates.length > 0
                ? h(
                  'ul',
                  { style: styles.candidateList },
                  cleanupPreviewCandidates.map((candidate) => h(
                    'li',
                    {
                      key: candidate.session_id,
                      style: styles.candidateItem,
                      'data-bridge-cleanup-candidate': candidate.session_id,
                    },
                    h('strong', null, candidate.title || t('cleanupCandidateUntitled')),
                    h('span', { style: styles.hint }, t('cleanupCandidateWorkspace', {
                      workspace: candidate.workspace || '',
                    })),
                    h('span', { style: styles.hint }, t('cleanupCandidateTime', {
                      time: formatCleanupTime(candidate.updated_at),
                    })),
                  )),
                )
                : h('p', { style: styles.hint }, t('cleanupPreviewEmpty')),
            )
            : null,
          h(
            'p',
            { style: styles.hint, 'data-bridge-cleanup-managed': 'true' },
            t('cleanupManaged', {
              count: view.cleanup && typeof view.cleanup.managed_count === 'number' ? view.cleanup.managed_count : 0,
            }),
          ),
          h(
            'p',
            { style: styles.hint, 'data-bridge-cleanup-result': 'true' },
            t('cleanupLastResult', {
              summary: cleanupResultSummary(view.cleanup ? view.cleanup.last_result : null, t),
            }),
          ),
        ),
        h(
          'section',
          { style: styles.section, 'data-bridge-section': 'default-model' },
          h('h4', { style: styles.heading }, t('defaultModelTitle')),
          h('p', { style: styles.description }, t('defaultModelDescription')),
          h(
            'p',
            { style: styles.hint, 'data-bridge-default-model-current': 'true' },
            defaultModelText,
          ),
          catalogUnavailable
            ? h('p', { role: 'status', style: styles.warning, 'data-bridge-default-model-warning': 'true' }, t('defaultModelNoCatalog'))
            : null,
          h(
            'div',
            { style: styles.grid },
            h(
              'label',
              { style: styles.field },
              h('span', { style: styles.label }, t('defaultModelModelLabel')),
              h(
                'select',
                {
                  name: 'bridge-default-model',
                  'aria-label': t('defaultModelModelLabel'),
                  value: defaultModelKey,
                  style: controlStyle(defaultControlsDisabled),
                  disabled: defaultControlsDisabled,
                  onChange: (event) => {
                    const nextKey = event.target.value;
                    const nextModel = findModel(models, nextKey);
                    setDefaultModelKey(nextKey);
                    // Never keep a fixed effort the newly chosen model does not offer.
                    setDefaultModelEffort((previous) => (
                      defaultModelMode === 'fixed' ? pickEffort(nextModel, previous) : ''
                    ));
                  },
                },
                [
                  h(
                    'option',
                    { key: '__placeholder', value: '' },
                    catalogUnavailable ? t('noModels') : t('defaultModelModelPlaceholder'),
                  ),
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
              h('span', { style: styles.label }, t('defaultModelModeLabel')),
              h(
                'select',
                {
                  name: 'bridge-default-model-mode',
                  'aria-label': t('defaultModelModeLabel'),
                  value: defaultModelMode,
                  style: controlStyle(defaultControlsDisabled),
                  disabled: defaultControlsDisabled,
                  onChange: (event) => {
                    const nextMode = event.target.value === 'fixed' ? 'fixed' : 'adaptive';
                    setDefaultModelMode(nextMode);
                    setDefaultModelEffort(nextMode === 'fixed' ? pickEffort(selectedDefault, '') : '');
                  },
                },
                [
                  h('option', { key: 'adaptive', value: 'adaptive' }, t('defaultModelModeAdaptive')),
                  h('option', { key: 'fixed', value: 'fixed' }, t('defaultModelModeFixed')),
                ],
              ),
            ),
            h(
              'label',
              { style: styles.field },
              h('span', { style: styles.label }, t('defaultModelEffortLabel')),
              h(
                'select',
                {
                  name: 'bridge-default-model-effort',
                  'aria-label': t('defaultModelEffortLabel'),
                  value: defaultModelMode === 'fixed' ? defaultModelEffort : '',
                  style: controlStyle(fixedEffortDisabled),
                  disabled: fixedEffortDisabled,
                  onChange: (event) => setDefaultModelEffort(event.target.value),
                },
                [
                  h(
                    'option',
                    { key: '__placeholder', value: '' },
                    defaultModelMode !== 'fixed'
                      ? t('defaultModelModeAdaptive')
                      : (selectedDefaultEfforts.length === 0
                        ? t('defaultModelEffortNone')
                        : t('defaultModelEffortPlaceholder')),
                  ),
                  ...(defaultModelMode === 'fixed' && selectedDefault
                    ? selectedDefault.reasoning_efforts.map((effort) => h(
                      'option',
                      { key: effort.id, value: effort.id, title: effort.description },
                      effort.name,
                    ))
                    : []),
                ],
              ),
            ),
            h(
              'p',
              { style: styles.hint, 'data-bridge-default-model-saved': 'true' },
              defaultModel
                ? `${defaultModelLabel(defaultModel, t)} · ${savedDefaultMode(defaultModel)}${defaultModel.reasoning_effort ? ` · ${defaultModel.reasoning_effort}` : ''}`
                : '',
            ),
          ),
          h(
            'div',
            { style: styles.actions },
            h(
              'button',
              {
                type: 'button',
                name: 'bridge-default-model-save',
                style: buttonStyle(true, saveDefaultDisabled),
                disabled: saveDefaultDisabled,
                onClick: saveDefaultModel,
              },
              busy === 'defaultModelSave' ? t('defaultModelSaving') : t('defaultModelSave'),
            ),
            h(
              'button',
              {
                type: 'button',
                name: 'bridge-default-model-clear',
                style: buttonStyle(false, clearDefaultDisabled),
                disabled: clearDefaultDisabled,
                onClick: clearDefaultModel,
              },
              busy === 'defaultModelClear' ? t('defaultModelClearing') : t('defaultModelClear'),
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
