import test from 'node:test';
import assert from 'node:assert/strict';
import {
  aggregateWorkspaces,
  filterSessionsByWorkspace,
  normalizeWorkspacePath,
  sameWorkspace,
  workspaceKey,
} from '../src/workspace.js';
import type { SessionListItem } from '../src/session-adapter.js';

function session(overrides: Partial<SessionListItem> & Pick<SessionListItem, 'id'>): SessionListItem {
  return {
    id: overrides.id,
    title: overrides.title ?? 'Task',
    workspace: overrides.workspace ?? 'C:/workspace/sample',
    status: overrides.status ?? 'idle',
    updated_at: overrides.updated_at ?? 1,
    model: overrides.model ?? null,
    model_provider: overrides.model_provider ?? null,
    reasoning_effort: overrides.reasoning_effort ?? null,
    current_task_preview: overrides.current_task_preview ?? '',
  };
}

test('workspace: normalizes Windows separators, dots, trailing slashes, and drive case', () => {
  assert.equal(normalizeWorkspacePath('C:/Work/One/'), 'C:\\Work\\One');
  assert.equal(normalizeWorkspacePath('c:\\work\\one\\'), 'C:\\work\\one');
  assert.equal(normalizeWorkspacePath('C:\\Work\\One\\.'), 'C:\\Work\\One');
  assert.equal(normalizeWorkspacePath('C:\\'), 'C:\\');
  assert.equal(normalizeWorkspacePath('C:/'), 'C:\\');
  assert.equal(normalizeWorkspacePath('C:/Work/One/..'), 'C:\\Work');
});

test('workspace: keeps POSIX normalization case-sensitive', () => {
  assert.equal(normalizeWorkspacePath('/home/User/Project/'), '/home/User/Project');
  assert.equal(normalizeWorkspacePath('/home/user/../user/Project'), '/home/user/Project');
  assert.equal(normalizeWorkspacePath('/'), '/');
  assert.notEqual(workspaceKey('/home/User/Project'), workspaceKey('/home/user/project'));
  assert.equal(workspaceKey('C:/Work/One'), workspaceKey('c:\\work\\one\\'));
  assert.equal(sameWorkspace('C:/Work/One', 'c:\\work\\one\\'), true);
  assert.equal(sameWorkspace('C:/work/one', 'C:/work/two'), false);
  assert.equal(sameWorkspace('', ''), false);
});

test('workspace: aggregates sessions by normalized project path with counts and recency', () => {
  const sessions: SessionListItem[] = [
    session({ id: 'a', workspace: 'C:/work/one', status: 'idle', updated_at: 100 }),
    session({ id: 'b', workspace: 'c:\\work\\one\\', status: 'running', updated_at: 300 }),
    session({ id: 'c', workspace: 'C:\\work\\two', status: 'idle', updated_at: 200 }),
    session({ id: 'd', workspace: 'C:\\work\\two\\.', status: 'running', updated_at: 250 }),
    session({ id: 'none', workspace: '', updated_at: 999 }),
  ];
  assert.deepEqual(aggregateWorkspaces(sessions), [
    {
      path: 'C:\\work\\one',
      name: 'one',
      session_count: 2,
      running_count: 1,
      last_updated_at: 300,
    },
    {
      path: 'C:\\work\\two',
      name: 'two',
      session_count: 2,
      running_count: 1,
      last_updated_at: 250,
    },
  ]);
});

test('workspace: filters sessions by exact normalized project and ignores empty workspaces', () => {
  const sessions: SessionListItem[] = [
    session({ id: 'a', workspace: 'C:/work/one' }),
    session({ id: 'b', workspace: 'c:\\work\\one\\' }),
    session({ id: 'c', workspace: 'C:/work/two' }),
    session({ id: 'empty', workspace: '' }),
  ];
  assert.deepEqual(
    filterSessionsByWorkspace(sessions, 'C:/WORK/ONE/').map((item) => item.id),
    ['a', 'b'],
  );
  assert.deepEqual(filterSessionsByWorkspace(sessions, 'C:/work/other'), []);
  assert.deepEqual(filterSessionsByWorkspace(sessions, ''), []);
});
