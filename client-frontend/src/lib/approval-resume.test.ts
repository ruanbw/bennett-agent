import { describe, expect, it } from 'vitest';

import type { PendingApproval } from './chat-message';
import {
  FALLBACK_DEFAULT_PERMISSIONS,
  FALLBACK_PERMISSION_CATALOG,
  FALLBACK_PERMISSION_PRESETS,
  permissionStorageKey,
  readSessionPermissions,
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
 *   2. 「本次会话允许」在起跑失败时必须写回旧值（否则提示与实际授权相反）。
 */

const SESSION_ID = 'sess_frontendtest0001';

const approval: PendingApproval = {
  messageId: 'm1',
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
  });

  it('老状态没有 token 时是 null，而不是编一个空串', () => {
    const plan = buildApprovalResumeParams({ ...approval, token: undefined }, { t1: false }, []);

    expect(plan.approvalToken).toBeNull();
    expect(plan.decisions).toEqual({ t1: false });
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
  it('「本次会话允许」先写进会话权限，再带着新集合续跑', async () => {
    const store = storage();
    let seen: string[] = [];
    const started = await resumeApprovalWithPermissions({
      ...options,
      storage: store,
      grants: ['execute'],
      resume: async (permissions) => {
        seen = permissions;
        // 起跑时权限已经生效：否则这一个调用会执行，同一轮里紧接着的同类调用又弹审批框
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
    expect(seen).toEqual(['read', 'execute', 'network']);
  });

  it('起跑失败时把权限写回点击前的选择', async () => {
    const store = storage();
    // 点击前是自定义集合（不是默认值），写回必须还原到它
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

  it('没有「本次会话允许」时不写权限，只用当前集合续跑', async () => {
    const store = storage();
    let seen: string[] = [];

    const started = await resumeApprovalWithPermissions({
      ...options,
      storage: store,
      grants: [],
      resume: async (permissions) => {
        seen = permissions;
        return true;
      },
    });

    expect(started).toBe(true);
    expect(seen).toEqual([...FALLBACK_DEFAULT_PERMISSIONS]);
    // 没有授予就没有可回滚的写入
    expect(store.getItem(permissionStorageKey(SESSION_ID))).toBeNull();
  });
});
