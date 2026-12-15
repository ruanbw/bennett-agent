import { describe, expect, it } from 'vitest';

import {
  FALLBACK_DEFAULT_PERMISSIONS,
  FALLBACK_PERMISSION_CATALOG,
  FALLBACK_PERMISSION_PRESETS,
  STEP_UP_CONFIRM_LABEL,
  STEP_UP_DIALOG_DESCRIPTION,
  STEP_UP_DIALOG_TITLE,
  STEP_UP_PERMISSION_KEYS,
  addSessionPermissions,
  defaultSelection,
  inferMode,
  matchingPreset,
  mergeSessionPermissions,
  newlyAddedStepUpKeys,
  normalizeCatalog,
  normalizePresets,
  permissionLabel,
  permissionLabels,
  permissionStorageKey,
  readSessionPermissions,
  requiresStepUp,
  sanitizePermissionList,
  selectionForPreset,
  selectionLabel,
  selectionRequiresStepUp,
  subscribeSessionPermissions,
  togglePermission,
  toggleRequiresStepUp,
  writeSessionPermissions,
  type PermissionStorage,
  type PermissionSelection,
} from './permissions';

function memoryStorage(initial: Record<string, string> = {}): PermissionStorage & { data: Record<string, string> } {
  const data = { ...initial };
  return {
    data,
    getItem: (key) => (key in data ? data[key] : null),
    setItem: (key, value) => {
      data[key] = value;
    },
  };
}

describe('权限目录兜底', () => {
  it('服务端目录不可用时退回内置目录，键名与后端一致', () => {
    const catalog = normalizeCatalog(undefined);
    expect(catalog.map((option) => option.key)).toEqual([
      'read',
      'write',
      'execute',
      'network',
      'external',
      'manage',
      'dangerous',
    ]);
  });

  it('服务端返回空数组也按「拿不到」处理，不让选择器变成空白', () => {
    expect(normalizeCatalog([])).toEqual(FALLBACK_PERMISSION_CATALOG);
  });

  it('预设只保留目录里存在的权限键', () => {
    const catalog = normalizeCatalog([
      { key: 'read', label: '读取', description: '', risk: 'low' },
      { key: 'execute', label: '执行', description: '', risk: 'medium' },
    ]);
    const presets = normalizePresets(
      [
        {
          key: 'ask',
          label: '每次询问',
          description: '',
          permissions: ['read', 'execute', 'future'],
        },
      ],
      catalog,
    );
    expect(presets[0].permissions).toEqual(['read', 'execute']);
  });
});

describe('权限写入的订阅（同页权限选择器同步）', () => {
  it('审批授予 execute 后订阅者重读得到新档位，下一次切换不会按旧 selection 覆盖授权', () => {
    const storage = memoryStorage();
    // 选择器的本地 state 初始是「每次询问」
    let selector = readSessionPermissions(storage, 'sess_a');
    expect(selector.mode).toBe('ask');

    const heard: string[] = [];
    const unsubscribe = subscribeSessionPermissions((sessionId) => {
      if (sessionId !== 'sess_a') return;
      heard.push(sessionId);
      selector = readSessionPermissions(storage, 'sess_a');
    });

    // 审批卡「本次会话允许」在 run 起跑时调用的就是 writeSessionPermissions。
    writeSessionPermissions(storage, 'sess_a', mergeSessionPermissions(selector, ['execute']));

    expect(heard).toEqual(['sess_a']);
    // 订阅者重读之后：不再是「每次询问」，而是含 execute 的自定义集合
    expect(selector.permissions).toEqual(['read', 'execute', 'network']);
    expect(selectionLabel(selector, FALLBACK_PERMISSION_PRESETS)).toBe('自定义（3）');

    // 用户接着勾「写入文件」：按刷新后的 selection 计算，execute 不会被冲掉
    writeSessionPermissions(
      storage,
      'sess_a',
      togglePermission(selector, 'write', FALLBACK_PERMISSION_PRESETS),
    );
    expect(readSessionPermissions(storage, 'sess_a').permissions).toEqual([
      'read',
      'write',
      'execute',
      'network',
    ]);

    unsubscribe();
  });

  it('只通知被写入的会话；退订后不再收到通知', () => {
    const storage = memoryStorage();
    const heard: string[] = [];
    const unsubscribe = subscribeSessionPermissions((sessionId) => heard.push(sessionId));

    writeSessionPermissions(storage, 'sess_a', defaultSelection());
    writeSessionPermissions(storage, 'sess_b', defaultSelection());
    unsubscribe();
    writeSessionPermissions(storage, 'sess_a', defaultSelection());

    expect(heard).toEqual(['sess_a', 'sess_b']);
  });
});

describe('选择与预设', () => {
  it('默认是只读 + 联网', () => {
    expect(defaultSelection().permissions).toEqual([...FALLBACK_DEFAULT_PERMISSIONS]);
    expect(defaultSelection().mode).toBe('ask');
  });

  it('能识别当前权限集合对应的预设', () => {
    const standard = selectionForPreset('standard', FALLBACK_PERMISSION_PRESETS);
    expect(matchingPreset(standard.permissions, FALLBACK_PERMISSION_PRESETS)?.key).toBe('standard');
    expect(inferMode(standard.permissions, FALLBACK_PERMISSION_PRESETS)).toBe('standard');
  });

  it('手动勾选切换到自定义模式，并按目录顺序维护集合', () => {
    const initial = defaultSelection();
    const next = togglePermission(initial, 'execute', FALLBACK_PERMISSION_PRESETS);
    expect(next.mode).toBe('custom');
    expect(next.permissions).toEqual(['read', 'execute', 'network']);
    // 再取消刚好回到某个预设的集合时，模式也跟着回到该预设（显示与实际一致）
    const back = togglePermission(next, 'execute', FALLBACK_PERMISSION_PRESETS);
    expect(back.mode).toBe('ask');
    expect(back.permissions).toEqual(['read', 'network']);
  });

  it('取消全部权限也是合法状态（每个调用都要问）', () => {
    let selection: PermissionSelection = defaultSelection();
    for (const key of selection.permissions) {
      selection = togglePermission(selection, key, FALLBACK_PERMISSION_PRESETS);
    }
    expect(selection.permissions).toEqual([]);
    expect(selection.mode).toBe('custom');
  });

  it('触发器文案：预设名或自定义（数量）', () => {
    expect(selectionLabel(defaultSelection(), FALLBACK_PERMISSION_PRESETS)).toBe('每次询问');
    const custom = togglePermission(defaultSelection(), 'execute', FALLBACK_PERMISSION_PRESETS);
    expect(selectionLabel(custom, FALLBACK_PERMISSION_PRESETS)).toBe('自定义（3）');
  });

  it('权限名按目录翻译，未知键原样返回', () => {
    expect(permissionLabel('execute', FALLBACK_PERMISSION_CATALOG)).toBe('执行命令');
    expect(permissionLabels(['read', 'future'], FALLBACK_PERMISSION_CATALOG)).toEqual(['读取数据', 'future']);
  });
});

describe('会话级持久化', () => {
  it('没有存储时返回默认值', () => {
    expect(readSessionPermissions(null, 'sess_a')).toEqual(defaultSelection());
  });

  it('写入后可读回同一个选择', () => {
    const storage = memoryStorage();
    const selection: PermissionSelection = { mode: 'custom', permissions: ['read', 'execute'] };
    writeSessionPermissions(storage, 'sess_a', selection);
    expect(readSessionPermissions(storage, 'sess_a')).toEqual(selection);
  });

  it('不同会话互不影响', () => {
    const storage = memoryStorage();
    writeSessionPermissions(storage, 'sess_a', { mode: 'standard', permissions: ['read', 'write', 'network'] });
    expect(readSessionPermissions(storage, 'sess_b')).toEqual(defaultSelection());
  });

  it('坏 JSON / 未知权限键都退回安全一侧，不抛错', () => {
    const storage = memoryStorage({ 'bennett.permissions.v1.sess_a': '{broken' });
    expect(readSessionPermissions(storage, 'sess_a')).toEqual(defaultSelection());

    storage.data['bennett.permissions.v1.sess_a'] = JSON.stringify({
      mode: 'auto',
      permissions: ['read', 'future_permission'],
    });
    const selection = readSessionPermissions(storage, 'sess_a');
    expect(selection.permissions).toEqual(['read']);
    expect(selection.mode).toBe('custom');
  });

  it('审批卡「本次会话允许」把权限并进当前选择', () => {
    const storage = memoryStorage();
    const after = addSessionPermissions(storage, 'sess_a', ['execute']);
    expect(after.permissions).toEqual(['read', 'execute', 'network']);
    expect(readSessionPermissions(storage, 'sess_a').permissions).toEqual(['read', 'execute', 'network']);
  });

  it('纯合并只算不写：落盘时机由调用方决定', () => {
    const storage = memoryStorage();
    const merged = mergeSessionPermissions(
      { mode: 'custom', permissions: ['read'] },
      ['execute', 'read'],
    );

    expect(merged.permissions).toEqual(['read', 'execute']);
    expect(merged.mode).toBe('custom');
    // 合并本身不碰存储：审批续跑要等到 run 拿到跨标签锁才写
    expect(storage.getItem(permissionStorageKey('sess_a'))).toBeNull();
  });

  it('sanitize 会去重并按目录顺序排列', () => {
    expect(sanitizePermissionList(['execute', 'read', 'execute'], FALLBACK_PERMISSION_CATALOG)).toEqual([
      'read',
      'execute',
    ]);
  });
});

describe('step-up 拦截判定', () => {
  // 七个权限键逐项：只有 execute / manage / dangerous 需要重新验证密码。
  it.each([
    ['read', false],
    ['write', false],
    ['execute', true],
    ['network', false],
    ['external', false],
    ['manage', true],
    ['dangerous', true],
  ])('requiresStepUp(%s) === %s', (key, expected) => {
    expect(requiresStepUp(key)).toBe(expected);
  });

  it('step-up 键集合恰好是 execute / manage / dangerous，未知键不拦截', () => {
    expect(STEP_UP_PERMISSION_KEYS).toEqual(['execute', 'manage', 'dangerous']);
    expect(requiresStepUp('future_permission')).toBe(false);
    expect(requiresStepUp('')).toBe(false);
  });

  it('由关到开高权限键拦截：逐项开关的触发点', () => {
    expect(toggleRequiresStepUp(['read', 'network'], 'execute')).toBe(true);
    expect(toggleRequiresStepUp(['read', 'network'], 'manage')).toBe(true);
    expect(toggleRequiresStepUp(['read', 'network'], 'dangerous')).toBe(true);
    expect(toggleRequiresStepUp(['read', 'network'], 'write')).toBe(false);
    expect(toggleRequiresStepUp(['read', 'network'], 'external')).toBe(false);
  });

  it('已经开着的开关重复触发不拦截（由开到关不是再开一次）', () => {
    expect(toggleRequiresStepUp(['read', 'execute', 'network'], 'execute')).toBe(false);
    expect(toggleRequiresStepUp(['manage'], 'manage')).toBe(false);
    expect(toggleRequiresStepUp(['dangerous'], 'dangerous')).toBe(false);
  });

  it('预设展开新增高权限键要拦截：auto 含 execute，从 ask/standard 切过去都被拦', () => {
    const ask = selectionForPreset('ask', FALLBACK_PERMISSION_PRESETS);
    const standard = selectionForPreset('standard', FALLBACK_PERMISSION_PRESETS);
    const auto = selectionForPreset('auto', FALLBACK_PERMISSION_PRESETS);
    expect(auto.permissions).toContain('execute');
    expect(selectionRequiresStepUp(ask.permissions, auto.permissions)).toBe(true);
    expect(selectionRequiresStepUp(standard.permissions, auto.permissions)).toBe(true);
    expect(newlyAddedStepUpKeys(standard.permissions, auto.permissions)).toEqual(['execute']);
  });

  it('预设不新增高权限键时不拦截：execute 已开时切 auto、以及 ask/standard 之间互切', () => {
    const withExecute = togglePermission(defaultSelection(), 'execute', FALLBACK_PERMISSION_PRESETS);
    const auto = selectionForPreset('auto', FALLBACK_PERMISSION_PRESETS);
    expect(selectionRequiresStepUp(withExecute.permissions, auto.permissions)).toBe(false);

    const ask = selectionForPreset('ask', FALLBACK_PERMISSION_PRESETS);
    const standard = selectionForPreset('standard', FALLBACK_PERMISSION_PRESETS);
    expect(selectionRequiresStepUp(ask.permissions, standard.permissions)).toBe(false);
    expect(selectionRequiresStepUp(standard.permissions, ask.permissions)).toBe(false);
  });

  it('由开到关、或只增普通权限都不拦截；同时新增多个高权限键逐个列出', () => {
    expect(selectionRequiresStepUp(['read', 'execute', 'manage'], ['read'])).toBe(false);
    expect(selectionRequiresStepUp(['read'], ['read', 'write', 'network'])).toBe(false);
    expect(newlyAddedStepUpKeys(['read'], ['read', 'manage', 'execute', 'dangerous'])).toEqual([
      'manage',
      'execute',
      'dangerous',
    ]);
    // next 里重复键不重复列
    expect(newlyAddedStepUpKeys([], ['execute', 'execute'])).toEqual(['execute']);
  });

  it('对话框文案说清对象与约 5 分钟有效期', () => {
    expect(STEP_UP_DIALOG_TITLE).toContain('验证密码');
    expect(STEP_UP_DIALOG_DESCRIPTION).toContain('执行命令');
    expect(STEP_UP_DIALOG_DESCRIPTION).toContain('环境管理');
    expect(STEP_UP_DIALOG_DESCRIPTION).toContain('高风险操作');
    expect(STEP_UP_DIALOG_DESCRIPTION).toContain('重新验证当前密码');
    expect(STEP_UP_DIALOG_DESCRIPTION).toContain('5 分钟');
    expect(STEP_UP_CONFIRM_LABEL).toBe('验证并开启');
  });
});
