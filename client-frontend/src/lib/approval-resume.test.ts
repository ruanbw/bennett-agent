import { describe, expect, it } from 'vitest';

import type { PendingApproval } from './chat-message';
import {
  FALLBACK_DEFAULT_PERMISSIONS,
  FALLBACK_PERMISSION_CATALOG,
  FALLBACK_PERMISSION_PRESETS,
  permissionStorageKey,
  readSessionPermissions,
  subscribeSessionPermissions,
  writeSessionPermissions,
  type PermissionStorage,
} from './permissions';
import {
  buildApprovalReasons,
  buildApprovalResumeParams,
  resumeApprovalWithPermissions,
} from './approval-resume';

/**
 * 审批续跑的两条一致性保证：
 *   1. 回执 token 与调用快照必须原样带回（丢了服务端会拒绝续跑）；
 *   2. 「本次会话允许」只在 run 拿到跨标签锁（`onStart`）之后落盘，锁被抢时不写。
 */

const SESSION_ID = 'sess_frontendtest0001';

const approval: PendingApproval = {
  messageId: 'm1',
  serverRunId: 'run_approval_resume1',
  token: 'approval-receipt-1',
  toolCalls: [
    {
      toolCallId: 't1',
      toolName: 'delete_document',
      argsText: '{"id":42}',
      description: '删除一篇文档',
      riskLevel: 'dangerous',
      permissions: ['write'],
      permissionLabels: ['写入文件'],
    },
  ],
};

/** 内存版 PermissionStorage：权限写回是否发生、写回了什么都能直接读出来。 */
function memoryStorage(): PermissionStorage {
  const values = new Map<string, string>();
  return {
    getItem: (key) => values.get(key) ?? null,
    setItem: (key, value) => {
      values.set(key, value);
    },
  };
}

const storage = (): PermissionStorage => memoryStorage();

const options = {
  sessionId: SESSION_ID,
  catalog: FALLBACK_PERMISSION_CATALOG,
  presets: FALLBACK_PERMISSION_PRESETS,
  defaults: FALLBACK_DEFAULT_PERMISSIONS,
};

describe('buildApprovalResumeParams', () => {
  it('把决定、调用快照、授权集合与回执一起带进请求', () => {
    const plan = buildApprovalResumeParams(approval, { t1: true }, ['read', 'write']);

    expect(plan.decisions).toEqual({ t1: true });
    // 服务端要靠这条快照重建「上一次要调用什么」，字段名是线上契约（snake_case）
    expect(plan.toolCalls).toEqual([
      { tool_call_id: 't1', tool_name: 'delete_document', args: '{"id":42}' },
    ]);
    expect(plan.permissions).toEqual(['read', 'write']);
    // 没有回执服务端会失败关闭：续跑必须原样带上它
    expect(plan.approvalToken).toBe('approval-receipt-1');
    // 待审批记录对应的后台 run：续跑要靠它把决定绑到本会话那一条 run 上
    expect(plan.serverRunId).toBe('run_approval_resume1');
  });

  it('老状态没有 token 时是 null，而不是编一个空串', () => {
    const plan = buildApprovalResumeParams({ ...approval, token: undefined }, { t1: false }, []);

    expect(plan.approvalToken).toBeNull();
    expect(plan.decisions).toEqual({ t1: false });
  });

  it('老状态没有 serverRunId 时是 null（不编一个 id 去绑别的 run）', () => {
    const plan = buildApprovalResumeParams({ ...approval, serverRunId: undefined }, { t1: true }, []);

    expect(plan.serverRunId).toBeNull();
  });

  it('拒绝理由只带被拒条目：批准的理由与 trim 后为空的一律不发', () => {
    const plan = buildApprovalResumeParams(
      approval,
      { t1: false, t2: true, t3: false },
      [],
      { t1: '  换个文件再试  ', t2: '批准时写的理由', t3: '   ' },
    );

    expect(plan.approvalReasons).toEqual({ t1: '换个文件再试' });
  });

  it('不给理由时 approvalReasons 是空对象（不编条目）', () => {
    const plan = buildApprovalResumeParams(approval, { t1: false }, []);

    expect(plan.approvalReasons).toEqual({});
  });
});

describe('buildApprovalReasons', () => {
  it('没有理由映射时返回空对象', () => {
    expect(buildApprovalReasons({ t1: false }, undefined)).toEqual({});
    expect(buildApprovalReasons({ t1: false }, null)).toEqual({});
  });

  it('决定缺失的条目不发理由：没表态不等于拒绝（理由是拒绝的附带信息）', () => {
    expect(buildApprovalReasons({}, { t1: '理由' })).toEqual({});
  });
});

describe('resumeApprovalWithPermissions', () => {
  it('「本次会话允许」先并入请求；落盘等到 onStart（拿到锁）之后', async () => {
    const store = storage();
    let seen: string[] = [];
    let startCalled = false;

    const started = await resumeApprovalWithPermissions({
      ...options,
      storage: store,
      grants: ['execute'],
      resume: async (permissions, onStart) => {
        seen = permissions;
        // 请求已经带上新集合：本轮里紧接着的同类调用不会再被拦
        expect(permissions).toEqual(['read', 'execute', 'network']);
        // 但起跑确认之前一个字都不能写：锁可能还在别的标签页手里
        expect(store.getItem(permissionStorageKey(SESSION_ID))).toBeNull();
        onStart();
        startCalled = true;
        expect(
          readSessionPermissions(
            store,
            SESSION_ID,
            FALLBACK_PERMISSION_CATALOG,
            FALLBACK_PERMISSION_PRESETS,
            FALLBACK_DEFAULT_PERMISSIONS,
          ).permissions,
        ).toEqual(['read', 'execute', 'network']);
        return true;
      },
    });

    expect(started).toBe(true);
    expect(startCalled).toBe(true);
    expect(seen).toEqual(['read', 'execute', 'network']);
  });

  it('起跑返回 true 但 onStart 没被调用（另一个标签页占着锁）时，存储保持不变', async () => {
    const store = storage();
    // 点击前是自定义集合（不是默认值）：没落盘就不该有任何变化
    writeSessionPermissions(store, SESSION_ID, { mode: 'custom', permissions: ['read'] });

    const started = await resumeApprovalWithPermissions({
      ...options,
      storage: store,
      grants: ['execute'],
      // 锁被抢：resume 仍算「起跑成功」（executeRun 自己会收尾），但走不到 onStart
      resume: async () => true,
    });

    expect(started).toBe(true);
    expect(
      readSessionPermissions(
        store,
        SESSION_ID,
        FALLBACK_PERMISSION_CATALOG,
        FALLBACK_PERMISSION_PRESETS,
        FALLBACK_DEFAULT_PERMISSIONS,
      ),
    ).toEqual({ mode: 'custom', permissions: ['read'] });
  });

  it('起跑失败（onStart 未被调用）时存储保持不变', async () => {
    const store = storage();
    // 点击前是自定义集合（不是默认值），失败时必须还是它
    writeSessionPermissions(store, SESSION_ID, { mode: 'custom', permissions: ['read'] });

    const started = await resumeApprovalWithPermissions({
      ...options,
      storage: store,
      grants: ['execute'],
      resume: async () => false,
    });

    expect(started).toBe(false);
    expect(
      readSessionPermissions(
        store,
        SESSION_ID,
        FALLBACK_PERMISSION_CATALOG,
        FALLBACK_PERMISSION_PRESETS,
        FALLBACK_DEFAULT_PERMISSIONS,
      ),
    ).toEqual({ mode: 'custom', permissions: ['read'] });
  });

  it('没有「本次会话允许」时不写权限，即使 onStart 被调用', async () => {
    const store = storage();
    let seen: string[] = [];

    const started = await resumeApprovalWithPermissions({
      ...options,
      storage: store,
      grants: [],
      resume: async (permissions, onStart) => {
        seen = permissions;
        onStart();
        return true;
      },
    });

    expect(started).toBe(true);
    expect(seen).toEqual([...FALLBACK_DEFAULT_PERMISSIONS]);
    // 没有授予就没有可写的东西
    expect(store.getItem(permissionStorageKey(SESSION_ID))).toBeNull();
  });

  it('同页写盘时通知权限选择器：订阅在 onStart 那一刻才触发（与落盘同一时机）', async () => {
    const store = storage();
    const heard: string[] = [];
    const unsubscribe = subscribeSessionPermissions((sessionId) => heard.push(sessionId));

    await resumeApprovalWithPermissions({
      ...options,
      storage: store,
      grants: ['execute'],
      resume: async (_permissions, onStart) => {
        // 还没拿到锁：不能提前通知选择器去读一份不存在的授权
        expect(heard).toEqual([]);
        onStart();
        expect(heard).toEqual([SESSION_ID]);
        return true;
      },
    });

    unsubscribe();
  });
});
