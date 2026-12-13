/**
 * 「我的电脑」展示模型与面板结构的契约。
 *
 * 这里锁的三类东西都是「改样式/改分支时最容易丢、但直接决定用户能不能看懂」的：
 *
 * 1. **状态优先级**：探测失败不能沿用上一次的成功状态（否则用户会去等一个不存在的机器）；
 * 2. **未知状态与「没有机器」必须区分**：后端新增一档时，一台真实存在的机器不能被显示
 *    成「从未创建」；
 * 3. **产物必须可下载、且过期链接不能点**：预签名 URL 有时效，点开才发现 403 是最差的
 *    体验。
 *
 * 面板内容单独测 `SandboxPanelContent`：它挂在 Base UI 的 Portal 上，而
 * `renderToStaticMarkup` 不渲染 portal（仓库跑在 node 环境、没有 jsdom）。
 */

import { createElement } from 'react';
import { renderToStaticMarkup } from 'react-dom/server';
import { describe, expect, it, vi } from 'vitest';

import { SandboxPanelContent, SandboxStatus } from './SandboxStatus';
import { mergeSandboxProbe } from './use-sandbox-status';
import {
  SANDBOX_LABEL,
  artifactExpired,
  artifactsExpired,
  describeArtifactCount,
  describeArtifactExpiry,
  describeCommandCount,
  describeCommandDuration,
  describeCommandExitCode,
  describeCommandTime,
  describeFileCount,
  describeFileEmpty,
  describeFileModified,
  describeFileSize,
  describeSandboxStatus,
  formatSandboxFilePath,
  isSandboxMachineActive,
  truncateCommand,
} from './view';
import type { SandboxArtifact, SandboxCommand, SandboxFile } from '../../lib/sandbox';

const NOW = Date.parse('2026-10-28T10:00:00Z');

const artifact = (overrides: Partial<SandboxArtifact> = {}): SandboxArtifact => ({
  name: 'workspace.tar.gz',
  size_bytes: 12_345,
  download_url: 'https://storage.example/sbx/workspace.tar.gz?sig=x',
  expires_at: new Date(NOW + 10 * 60_000).toISOString(),
  ...overrides,
});

const command = (overrides: Partial<SandboxCommand> = {}): SandboxCommand => ({
  seq: 1,
  command: 'ls -la',
  exit_code: 0,
  duration_ms: 250,
  output_bytes: 10,
  output_head: 'total 0',
  truncated: false,
  // 无时区后缀按本地时刻解析：格式化断言不依赖测试机时区
  created_at: '2026-10-28T10:05:00',
  ...overrides,
});

const status = (state: string) => ({ state, expires_at: null, artifact_uri: null });

const file = (overrides: Partial<SandboxFile> = {}): SandboxFile => ({
  path: 'data/report.csv',
  size_bytes: 2048,
  modified_at: '2026-10-28T10:05:00',
  ...overrides,
});

/** 渲染面板内容（弹层里的那一块）。 */
function renderPanel({
  view = describeSandboxStatus(status('ready')),
  artifacts = [] as SandboxArtifact[],
  commands = [] as SandboxCommand[],
  commandsTotal,
  files = [] as SandboxFile[],
  filesTruncated = false,
  fileDownloadUrl,
  exporting = false,
  onExportNow,
  loading = false,
  onRefresh,
}: {
  view?: ReturnType<typeof describeSandboxStatus>;
  artifacts?: SandboxArtifact[];
  commands?: SandboxCommand[];
  commandsTotal?: number;
  files?: SandboxFile[];
  filesTruncated?: boolean;
  fileDownloadUrl?: (path: string) => string;
  exporting?: boolean;
  onExportNow?: () => void;
  loading?: boolean;
  onRefresh?: () => void;
} = {}) {
  return renderToStaticMarkup(
    createElement(SandboxPanelContent, {
      view,
      artifacts,
      commands,
      commandsTotal,
      files,
      filesTruncated,
      fileDownloadUrl:
        fileDownloadUrl ?? ((path: string) => `/api/sandbox/files/download?session_id=sess_x&path=${encodeURIComponent(path)}`),
      exporting,
      onExportNow,
      now: NOW,
      loading,
      onRefresh,
    })
  );
}

describe('describeSandboxStatus：七态 + 未知', () => {
  it('已就绪 / 正在启动 / 已暂停 / 正在回收 / 已回收 / 启动失败 / 回收失败都有中文', () => {
    expect(describeSandboxStatus(status('ready')).stateLabel).toBe('已就绪');
    expect(describeSandboxStatus(status('provisioning')).stateLabel).toBe('正在启动');
    expect(describeSandboxStatus(status('paused')).stateLabel).toBe('已暂停');
    expect(describeSandboxStatus(status('destroying')).stateLabel).toBe('正在回收');
    expect(describeSandboxStatus(status('destroyed')).stateLabel).toBe('已回收');
    expect(describeSandboxStatus(status('failed')).stateLabel).toBe('启动失败');
    expect(describeSandboxStatus(status('destroy_failed')).stateLabel).toBe('回收失败');
  });

  it('过渡态才呼吸（启动中、回收中），其余静止', () => {
    expect(describeSandboxStatus(status('provisioning')).pulsing).toBe(true);
    expect(describeSandboxStatus(status('destroying')).pulsing).toBe(true);
    expect(describeSandboxStatus(status('ready')).pulsing).toBe(false);
    expect(describeSandboxStatus(status('destroyed')).pulsing).toBe(false);
  });

  it('色调区分正常 / 注意 / 出错', () => {
    expect(describeSandboxStatus(status('ready')).tone).toBe('ok');
    expect(describeSandboxStatus(status('provisioning')).tone).toBe('busy');
    expect(describeSandboxStatus(status('paused')).tone).toBe('warning');
    expect(describeSandboxStatus(status('destroy_failed')).tone).toBe('warning');
    expect(describeSandboxStatus(status('failed')).tone).toBe('error');
    expect(describeSandboxStatus(status('destroyed')).tone).toBe('muted');
  });

  it('未知状态如实带出原始值，绝不显示成「从未创建」', () => {
    const view = describeSandboxStatus(status('migrating'));

    expect(view.stateLabel).toContain('migrating');
    expect(view.stateLabel).toContain('状态未知');
    // 「还没有启动」是「没有机器」的说法，不能拿来描述一台存在的机器
    expect(view.stateLabel).not.toBe('还没有启动');
  });

  it('null（404 或还没建）说「还没有启动」，不说「已回收」', () => {
    const view = describeSandboxStatus(null);

    expect(view.stateLabel).toBe('还没有启动');
    expect(view.stateLabel).not.toBe('已回收');
    expect(view.description).toContain('自动创建');
  });

  it('探测失败优先于任何状态：不能挂着上一轮的「已就绪」骗人', () => {
    const view = describeSandboxStatus(status('ready'), true);

    expect(view.stateLabel).toBe('暂时查不到');
    expect(view.tone).toBe('warning');
    expect(view.stateLabel).not.toBe('已就绪');
  });

  it('名字统一叫「我的电脑」，不是「本会话的电脑」（机器跨会话共用）', () => {
    expect(SANDBOX_LABEL).toBe('我的电脑');
    expect(describeSandboxStatus(status('ready')).label).toBe('我的电脑');
    expect(describeSandboxStatus(null).label).toBe('我的电脑');
    expect(describeSandboxStatus(null).description).not.toContain('本会话');
  });

  it('标题带上状态短语，用户不必点开才知道机器怎么样', () => {
    expect(describeSandboxStatus(status('ready')).title).toBe('我的电脑 · 已就绪');
    expect(describeSandboxStatus(status('failed')).title).toBe('我的电脑 · 启动失败');
  });
});

describe('describeArtifactCount', () => {
  it('有产物报数量，没有说「暂无」', () => {
    expect(describeArtifactCount([artifact(), artifact()])).toBe('2 个文件');
    expect(describeArtifactCount([])).toBe('暂无文件');
  });
});

describe('describeArtifactExpiry', () => {
  it('按剩余时间说清还有多久失效', () => {
    expect(describeArtifactExpiry(new Date(NOW + 5 * 60_000).toISOString(), NOW)).toBe(
      '下载链接 5 分钟后失效'
    );
    expect(describeArtifactExpiry(new Date(NOW + 90 * 60_000).toISOString(), NOW)).toBe(
      '下载链接 1 小时后失效'
    );
    expect(describeArtifactExpiry(new Date(NOW + 30_000).toISOString(), NOW)).toBe(
      '下载链接 1 分钟内失效'
    );
  });

  it('已过期时直接说「失效，请刷新」，而不是显示负数分钟', () => {
    const text = describeArtifactExpiry(new Date(NOW - 60_000).toISOString(), NOW);

    expect(text).toContain('已失效');
    expect(text).toContain('刷新');
  });

  it('没有时刻 / 时刻解析不了时不编一句话出来', () => {
    expect(describeArtifactExpiry('', NOW)).toBe('');
    expect(describeArtifactExpiry('not-a-date', NOW)).toBe('');
  });
});

describe('artifactExpired / artifactsExpired', () => {
  it('单个链接按时刻判定', () => {
    expect(artifactExpired(new Date(NOW + 1000).toISOString(), NOW)).toBe(false);
    expect(artifactExpired(new Date(NOW - 1000).toISOString(), NOW)).toBe(true);
    expect(artifactExpired('', NOW)).toBe(false);
  });

  it('全部过期才算整块过期：还有能下的就不该说全失效', () => {
    const expired = artifact({ expires_at: new Date(NOW - 60_000).toISOString() });
    const live = artifact({ name: 'b.tar', expires_at: new Date(NOW + 60_000).toISOString() });

    expect(artifactsExpired([expired, live], NOW)).toBe(false);
    expect(artifactsExpired([expired], NOW)).toBe(true);
    // 空列表没有可点的东西，谈不上过期
    expect(artifactsExpired([], NOW)).toBe(false);
  });
});

describe('SandboxStatus 触发器', () => {
  it('有可读名称（不是只有一个图标），且说明当前状态', () => {
    const html = renderToStaticMarkup(
      createElement(SandboxStatus, {
        status: status('ready'),
        artifacts: [],
        failed: false,
      })
    );

    expect(html).toContain('aria-label=');
    expect(html).toContain('我的电脑');
    expect(html).toContain('已就绪');
  });

  it('探测失败时触发器说「暂时查不到」', () => {
    const html = renderToStaticMarkup(
      createElement(SandboxStatus, { status: status('ready'), artifacts: [], failed: true })
    );

    expect(html).toContain('暂时查不到');
  });
});

describe('SandboxPanelContent 面板结构', () => {
  it('面板标题写明状态，并列出产物与大小', () => {
    const html = renderPanel({ artifacts: [artifact()] });

    expect(html).toContain('我的电脑 · 已就绪');
    expect(html).toContain('workspace.tar.gz');
    // 12_345 字节 = 12.1 KB
    expect(html).toContain('12.1 KB');
    expect(html).toContain('1 个文件');
  });

  it('每个产物都有下载链接，指向上游预签名 URL（前端不拼路径）', () => {
    const html = renderPanel({ artifacts: [artifact()] });

    // 直接指给浏览器，不在前端做二次拼装
    expect(html).toContain('https://storage.example/sbx/workspace.tar.gz?sig=x');
    expect(html).toContain('download=');
    expect(html).toContain('aria-label="下载 workspace.tar.gz"');
  });

  it('外链带 rel=noopener noreferrer（目标域不是本站）', () => {
    expect(renderPanel({ artifacts: [artifact()] })).toContain('rel="noopener noreferrer"');
  });

  it('没有产物时说清「还没有」，而不是给一张空表', () => {
    const html = renderPanel({ artifacts: [] });

    expect(html).toContain('暂无文件');
    expect(html).toContain('还没有产出文件');
  });

  it('过期链接不让点（aria-disabled + 指针事件关闭），并明说已失效', () => {
    const html = renderPanel({
      artifacts: [artifact({ expires_at: new Date(NOW - 60_000).toISOString() })],
    });

    expect(html).toContain('aria-disabled="true"');
    expect(html).toContain('pointer-events-none');
    expect(html).toContain('链接已失效');
  });

  it('探测失败时面板说「暂时查不到」，不显示「已就绪」', () => {
    const html = renderPanel({ view: describeSandboxStatus(status('ready'), true) });

    expect(html).toContain('暂时查不到');
    expect(html).not.toContain('我的电脑 · 已就绪');
  });

  it('有一个可点的刷新入口（产物链接过期后的唯一恢复方式）', () => {
    expect(renderPanel({ artifacts: [artifact()], onRefresh: vi.fn() })).toContain('刷新');
  });

  it('说清机器跨会话共用、闲置会回收（这是用户最需要知道的两条）', () => {
    const html = renderPanel();

    expect(html).toContain('所有对话之间共用');
    expect(html).toContain('自动回收');
  });

  it('多次产物时数量与列表条数一致', () => {
    const html = renderPanel({
      artifacts: [
        artifact(),
        artifact({ name: 'report.csv', download_url: 'https://x/report.csv', size_bytes: 2048 }),
      ],
    });

    expect(html).toContain('2 个文件');
    expect(html.match(/aria-label="下载 /g)).toHaveLength(2);
  });
});

describe('命令历史纯函数', () => {
  it('退出码：null/undefined 说未知，0 说成功，非零原样带码', () => {
    expect(describeCommandExitCode(null)).toBe('退出码未知');
    expect(describeCommandExitCode(undefined)).toBe('退出码未知');
    expect(describeCommandExitCode(Number.NaN)).toBe('退出码未知');
    expect(describeCommandExitCode(0)).toBe('退出码 0（成功）');
    expect(describeCommandExitCode(1)).toBe('退出码 1');
    expect(describeCommandExitCode(-1)).toBe('退出码 -1');
  });

  it('耗时：毫秒原样、秒带必要小数、分钟以上拆分，null/负数说未知', () => {
    expect(describeCommandDuration(null)).toBe('耗时未知');
    expect(describeCommandDuration(undefined)).toBe('耗时未知');
    expect(describeCommandDuration(-5)).toBe('耗时未知');
    expect(describeCommandDuration(0)).toBe('0 毫秒');
    expect(describeCommandDuration(999)).toBe('999 毫秒');
    expect(describeCommandDuration(1000)).toBe('1 秒');
    expect(describeCommandDuration(1500)).toBe('1.5 秒');
    expect(describeCommandDuration(60_000)).toBe('1 分钟');
    expect(describeCommandDuration(65_000)).toBe('1 分 5 秒');
  });

  it('时间：本地「月日 时:分」，解析不了返回空串而不是编时刻', () => {
    expect(describeCommandTime('2026-10-28T10:05:00')).toBe('10月28日 10:05');
    expect(describeCommandTime('')).toBe('');
    expect(describeCommandTime('not-a-date')).toBe('');
  });

  it('长命令压成一行并截断，短命令原样', () => {
    expect(truncateCommand('ls -la')).toBe('ls -la');
    expect(truncateCommand('echo a\n  echo   b')).toBe('echo a echo b');

    const long = `echo ${'x'.repeat(200)}`;
    const truncated = truncateCommand(long, 20);

    expect(truncated).toHaveLength(20);
    expect(truncated.endsWith('…')).toBe(true);
    expect(truncated).not.toContain('x'.repeat(30));
  });

  it('数量提示：优先服务端总数，没有总数时用已加载条数', () => {
    expect(describeCommandCount([command(), command()])).toBe('2 条命令');
    expect(describeCommandCount([command()], 42)).toBe('42 条命令');
    expect(describeCommandCount([])).toBe('暂无命令');
    expect(describeCommandCount([], 0)).toBe('暂无命令');
  });
});

describe('SandboxPanelContent 命令区块', () => {
  it('列出命令、退出码、耗时与时间，并用总数提示（本页只是其中一页）', () => {
    const html = renderPanel({ commands: [command()], commandsTotal: 42 });

    expect(html).toContain('最近命令');
    expect(html).toContain('42 条命令');
    expect(html).toContain('ls -la');
    expect(html).toContain('退出码 0（成功）');
    expect(html).toContain('250 毫秒');
    expect(html).toContain('10月28日 10:05');
  });

  it('长命令在区块里截断展示，全文留在 title 上供悬浮查看', () => {
    const longCommand = `echo ${'x'.repeat(200)}`;
    const html = renderPanel({ commands: [command({ command: longCommand })] });

    expect(html).toContain(`title="${longCommand}"`);
    expect(html).toContain('…');
  });

  it('没有命令时是命令自己的空态，不冒充产物空态（两者并列）', () => {
    const html = renderPanel({ commands: [], artifacts: [] });

    expect(html).toContain('最近命令');
    expect(html).toContain('还没有执行过命令');
    expect(html).toContain('还没有产出文件');
    expect(html).toContain('暂无命令');
  });

  it('有命令没产物时两块各说各的：命令区块不被产物空态顶替', () => {
    const html = renderPanel({ commands: [command()], artifacts: [] });

    expect(html).toContain('还没有产出文件');
    expect(html).toContain('ls -la');
    expect(html).not.toContain('还没有执行过命令');
  });
});

describe('mergeSandboxProbe：两条请求互相降级', () => {
  const ready = { state: 'ready', expires_at: null, artifact_uri: null };
  const artifactList = [artifact()];

  it('两条都成功：各用各的', () => {
    const merged = mergeSandboxProbe(
      { ok: true, value: ready },
      { ok: true, value: { state: 'ready', artifacts: artifactList } }
    );

    expect(merged.status).toEqual(ready);
    expect(merged.artifacts?.artifacts).toHaveLength(1);
    expect(merged.failed).toBe(false);
  });

  it('/status 挂了但 /artifacts 成功：用后者的 state 兜底，不假装「还没有启动」', () => {
    const merged = mergeSandboxProbe(
      { ok: false },
      { ok: true, value: { state: 'destroyed', artifacts: artifactList } }
    );

    // 机器已回收、文件还能下载——退化成 null 会显示成「从没建过」，用户以为全没了
    expect(merged.status?.state).toBe('destroyed');
    expect(merged.artifacts?.artifacts).toHaveLength(1);
    // 一条成功就不算探测失败
    expect(merged.failed).toBe(false);
  });

  it('/artifacts 挂了但 /status 成功：机器状态照常显示，产物空', () => {
    const merged = mergeSandboxProbe({ ok: true, value: ready }, { ok: false });

    expect(merged.status).toEqual(ready);
    expect(merged.artifacts).toBeNull();
    expect(merged.failed).toBe(false);
  });

  it('两条都失败才算 failed', () => {
    const merged = mergeSandboxProbe({ ok: false }, { ok: false });

    expect(merged.status).toBeNull();
    expect(merged.failed).toBe(true);
  });

  it('/artifacts 成功但没有 state（从来没有过机器）时不编一个状态出来', () => {
    const merged = mergeSandboxProbe(
      { ok: false },
      { ok: true, value: { state: null, artifacts: [] } }
    );

    expect(merged.status).toBeNull();
    expect(merged.failed).toBe(false);
  });

  it('产物列表只来自 /artifacts（/status 的 artifact_uri 是对象键，不是可下载地址）', () => {
    const withUri = { state: 'destroyed', expires_at: null, artifact_uri: 'sbx_abc/workspace.tar.gz' };
    const merged = mergeSandboxProbe({ ok: true, value: withUri }, { ok: true, value: { state: 'destroyed', artifacts: [] } });

    // 不能拿 artifact_uri 拼下载地址：预签名必须由服务端签
    expect(merged.artifacts?.artifacts).toEqual([]);
  });

  it('命令成功时原样带上列表与总数', () => {
    const merged = mergeSandboxProbe(
      { ok: true, value: ready },
      { ok: true, value: { state: 'ready', artifacts: [] } },
      { ok: true, value: { commands: [command()], total: 9 } },
    );

    expect(merged.commands).toHaveLength(1);
    expect(merged.commandsTotal).toBe(9);
    expect(merged.failed).toBe(false);
  });

  it('命令失败只降级成空列表：不挡状态与产物，也不把整体算成探测失败', () => {
    const merged = mergeSandboxProbe(
      { ok: true, value: ready },
      { ok: true, value: { state: 'ready', artifacts: artifactList } },
      { ok: false },
    );

    expect(merged.commands).toEqual([]);
    expect(merged.commandsTotal).toBe(0);
    expect(merged.status).toEqual(ready);
    expect(merged.artifacts?.artifacts).toHaveLength(1);
    expect(merged.failed).toBe(false);
  });

  it('不传命令结果时等同降级为空列表（旧两参调用不变）', () => {
    const merged = mergeSandboxProbe(
      { ok: true, value: ready },
      { ok: true, value: { state: 'ready', artifacts: [] } },
    );

    expect(merged.commands).toEqual([]);
    expect(merged.commandsTotal).toBe(0);
  });

  it('文件成功时原样带上列表与截断标记', () => {
    const merged = mergeSandboxProbe(
      { ok: true, value: ready },
      { ok: true, value: { state: 'ready', artifacts: [] } },
      { ok: true, value: { commands: [], total: 0 } },
      { ok: true, value: { items: [file()], truncated: true } },
    );

    expect(merged.files).toHaveLength(1);
    expect(merged.filesTruncated).toBe(true);
    expect(merged.failed).toBe(false);
  });

  it('文件失败只降级成空列表：不挡状态与产物，不算整体探测失败', () => {
    const merged = mergeSandboxProbe(
      { ok: true, value: ready },
      { ok: true, value: { state: 'ready', artifacts: artifactList } },
      { ok: true, value: { commands: [command()], total: 1 } },
      { ok: false },
    );

    expect(merged.files).toEqual([]);
    expect(merged.filesTruncated).toBe(false);
    expect(merged.commands).toHaveLength(1);
    expect(merged.artifacts?.artifacts).toHaveLength(1);
    expect(merged.failed).toBe(false);
  });

  it('不传文件结果时等同降级为空列表（旧调用不变）', () => {
    const merged = mergeSandboxProbe(
      { ok: true, value: ready },
      { ok: true, value: { state: 'ready', artifacts: [] } },
    );

    expect(merged.files).toEqual([]);
    expect(merged.filesTruncated).toBe(false);
  });
});

describe('当前文件纯函数', () => {
  it('机器活跃判定：ready/paused/provisioning 为真，其余为假', () => {
    expect(isSandboxMachineActive('ready')).toBe(true);
    expect(isSandboxMachineActive('paused')).toBe(true);
    expect(isSandboxMachineActive('provisioning')).toBe(true);
    expect(isSandboxMachineActive('destroyed')).toBe(false);
    expect(isSandboxMachineActive('destroying')).toBe(false);
    expect(isSandboxMachineActive('failed')).toBe(false);
    expect(isSandboxMachineActive(null)).toBe(false);
    expect(isSandboxMachineActive(undefined)).toBe(false);
    expect(isSandboxMachineActive('migrating')).toBe(false);
  });

  it('相对路径展示：压掉 ./、重复斜杠与尾斜杠，普通路径原样', () => {
    expect(formatSandboxFilePath('a/b.txt')).toBe('a/b.txt');
    expect(formatSandboxFilePath('./a//b.txt/')).toBe('a/b.txt');
    expect(formatSandboxFilePath('a/./b')).toBe('a/b');
    expect(formatSandboxFilePath('')).toBe('');
  });

  it('大小格式化与产物共用同一套读法', () => {
    expect(describeFileSize(0)).toBe('空文件');
    expect(describeFileSize(2048)).toBe('2 KB');
    expect(describeFileSize(-1)).toBe('未知大小');
  });

  it('修改时间：本地「月日 时:分」，拿不到返回空串', () => {
    expect(describeFileModified('2026-10-28T10:05:00')).toBe('10月28日 10:05');
    expect(describeFileModified(null)).toBe('');
    expect(describeFileModified(undefined)).toBe('');
    expect(describeFileModified('not-a-date')).toBe('');
  });

  it('数量提示：截断时明说仅部分', () => {
    expect(describeFileCount([file(), file()])).toBe('2 个文件');
    expect(describeFileCount([file()], true)).toBe('1 个文件（仅部分）');
    expect(describeFileCount([])).toBe('暂无文件');
  });

  it('空态两句互不冒充：未启动说未启动，活着但空说还没生成', () => {
    expect(describeFileEmpty(false)).toContain('执行环境未启动');
    expect(describeFileEmpty(true)).toContain('还没有文件');
    expect(describeFileEmpty(true)).not.toContain('未启动');
  });

  it('describeSandboxStatus 把活跃状态带进 view，文件区块据此选空态', () => {
    expect(describeSandboxStatus(status('ready')).machineActive).toBe(true);
    expect(describeSandboxStatus(status('destroyed')).machineActive).toBe(false);
    expect(describeSandboxStatus(null).machineActive).toBe(false);
  });
});

describe('SandboxPanelContent 当前文件区块与立即导出', () => {
  it('列出活文件（路径、大小、修改时间）并给本站下载链接', () => {
    const html = renderPanel({ files: [file()] });

    expect(html).toContain('当前文件');
    expect(html).toContain('1 个文件');
    expect(html).toContain('data/report.csv');
    expect(html).toContain('2 KB');
    expect(html).toContain('10月28日 10:05');
    expect(html).toContain('/api/sandbox/files/download?session_id=sess_x&amp;path=data%2Freport.csv');
    expect(html).toContain('aria-label="下载 data/report.csv"');
  });

  it('截断时明说只显示了部分文件', () => {
    const html = renderPanel({ files: [file()], filesTruncated: true });

    expect(html).toContain('1 个文件（仅部分）');
    expect(html).toContain('只显示了部分文件');
  });

  it('机器活着但没有文件时是活文件自己的空态，不冒充产物空态', () => {
    const html = renderPanel({ files: [], artifacts: [] });

    expect(html).not.toContain('执行环境未启动，启动后可浏览文件');
    expect(html).toContain('还没有文件');
    expect(html).toContain('还没有产出文件');
    expect(html).toContain('点「立即导出」');
  });

  it('机器未启动时文件区块说未启动，与产物空态并列存在', () => {
    const html = renderPanel({ files: [], artifacts: [], view: describeSandboxStatus(null) });

    expect(html).toContain('执行环境未启动，启动后可浏览文件');
    expect(html).toContain('还没有产出文件');
  });

  it('已回收机器同样说未启动（文件列表为空但机器曾经存在过）', () => {
    const html = renderPanel({ files: [], view: describeSandboxStatus(status('destroyed')) });

    expect(html).toContain('执行环境未启动，启动后可浏览文件');
  });

  it('产物空态指向立即导出（新能力已上线，不在等回收）', () => {
    const html = renderPanel({ artifacts: [] });

    expect(html).toContain('还没有产出文件');
    expect(html).toContain('立即导出');
    expect(html).toContain('回收时自动导出');
  });

  it('「立即导出」按钮在产物区块旁；进行中禁用防连点', () => {
    // 刷新按钮无回调时也会 disabled，所以两个按钮都给回调后才断言 idle 全站无 disabled
    const idle = renderPanel({ onExportNow: vi.fn(), onRefresh: vi.fn() });
    expect(idle).toContain('立即导出');
    expect(idle).not.toContain('disabled=""');

    const busy = renderPanel({ onExportNow: vi.fn(), onRefresh: vi.fn(), exporting: true });
    expect(busy).toContain('disabled=""');
  });

  it('没有可导出回调或机器未启动时导出按钮禁用', () => {
    expect(renderPanel({})).toContain('disabled=""');
    expect(renderPanel({ onExportNow: vi.fn(), view: describeSandboxStatus(null) })).toContain('disabled=""');
  });

  it('没有下载地址拼装函数时文件行渲染不可点的下载占位而不是假链接', () => {
    const html = renderToStaticMarkup(
      createElement(SandboxPanelContent, {
        view: describeSandboxStatus(status('ready')),
        artifacts: [],
        files: [file()],
        now: NOW,
      }),
    );

    expect(html).toContain('aria-disabled="true"');
    expect(html).not.toContain('/files/download');
  });
});
