/**
 * 「我的电脑」状态轮询。
 *
 * ## 为什么是轮询
 *
 * 状态会**自己**变（启动完成、闲置回收），但变化的时间点只有服务端知道。用低频轮询
 * 拿快照是这里最省的办法：机器闲置 10 分钟才回收，20s 一次的代价可以忽略，而用户
 * 不必手动刷新就能看到「已就绪」。
 *
 * ## 为什么面板收起时不停表，但降频
 *
 * 停表的话，用户重新打开面板要先等一个周期才看到真实状态（那期间显示的是几分钟前的
 * 旧值）。保留一个更慢的节拍既保持新鲜，又不至于在后台每 20s 打一次接口。
 *
 * ## 失败不弹错误
 *
 * 这块是**装饰性信息**：查不到不代表对话不能继续。失败只在指示器上变成「暂时查不到」，
 * 下一次轮询自然会把状态带回来。
 *
 * ## 为什么「加载中」是算出来的，不是 effect 里 setState 出来的
 *
 * 在 effect 里同步 `setLoading(true)` 会立刻触发第二轮渲染（且换会话时要多一次往返）。
 * 更实际的问题是**旧会话的数据不能显示在新会话上**：`loaded.sessionKey` 与当前会话
 * 不一致时，正确结论是「正在加载」，而这完全可以在渲染期直接算出来。
 */

import { useCallback, useEffect, useRef, useState } from 'react';

import {
  exportSandboxNow,
  fetchSandboxArtifacts,
  fetchSandboxCommands,
  fetchSandboxFiles,
  fetchSandboxStatus,
  type SandboxArtifact,
  type SandboxArtifactsResult,
  type SandboxCommand,
  type SandboxCommandsResult,
  type SandboxFile,
  type SandboxFilesResult,
  type SandboxStatus,
} from '../../lib/sandbox';

/** 面板展开时的刷新周期：够快看到「正在启动 → 已就绪」，又不至于刷成日志。 */
export const SANDBOX_STATUS_POLL_MS = 20_000;
/** 面板收起后的慢节拍：仍然保持新鲜，但不必按展开时的频率打接口。 */
export const SANDBOX_STATUS_IDLE_POLL_MS = 120_000;

export interface SandboxStatusState {
  status: SandboxStatus | null;
  artifacts: SandboxArtifact[];
  commands: SandboxCommand[];
  commandsTotal: number;
  /** 活机器上的当前文件（只读）；失败降级为空列表，不挡其他区块。 */
  files: SandboxFile[];
  /** 文件列表是否被截断（不完整，界面据此明说只显示了部分）。 */
  filesTruncated: boolean;
  /** 最近一次探测是否失败（成功即清空）。 */
  failed: boolean;
  /** 首次加载中（此时不该把「还没有环境」当成结论显示）。 */
  loading: boolean;
  refresh: () => void;
  /** 立即导出进行中：按钮据此禁用防连点。 */
  exporting: boolean;
  /** 立即把活机器导出成产物；成功后刷新产物列表。失败保留旧清单，只记调试日志。 */
  exportNow: () => Promise<void>;
}

/** 一次探测的结果，连同它属于哪个会话。 */
interface LoadedSnapshot {
  sessionKey: string;
  status: SandboxStatus | null;
  artifacts: SandboxArtifact[];
  commands: SandboxCommand[];
  commandsTotal: number;
  files: SandboxFile[];
  filesTruncated: boolean;
  failed: boolean;
}

/** 一次探测的原始结果（各条请求各自的成败）。 */
export interface SandboxProbe {
  status: SandboxStatus | null;
  artifacts: SandboxArtifactsResult | null;
  commands: SandboxCommand[];
  commandsTotal: number;
  files: SandboxFile[];
  filesTruncated: boolean;
  failed: boolean;
}

/**
 * 把两条请求的结果合成一份界面状态（纯函数，可单测）。
 *
 * 三条优先级，每一条都是为了不让一块失败把另一块也拖下水：
 *
 * 1. `/status` 成功就用它；
 * 2. `/status` 失败但 `/artifacts` 成功 → 用后者回显的 `state` 补一份最小状态。
 *    后端在 `/artifacts` 里**也**回了 `state`（两个端点都从最近一条租约读）。不用它的话，
 *    一台已回收、有文件可下载的机器会退化成「还没有启动」——用户会以为机器和产物都没了；
 * 3. 只有**两条都失败**才算「探测失败」。一条成功就说明服务端是通的。
 *
 * 产物列表只有 `/artifacts` 一条来源：`/status` 的 `artifact_uri` 是对象键，
 * 拿它去猜下载地址是错的（预签名必须由服务端签）。
 *
 * 命令历史是第三条只读来源：它失败只降级成空列表，**不参与** `failed` 判定——
 * 「状态查不到」与「命令查不到」是两件不同的事，后者不该让整个指示器变黄。
 * 活文件列表是第四条只读来源，口径与命令一样（失败降级空列表、不参与 `failed`）；
 * 「未启动」与「空目录」由面板结合状态那一块自己说，这个合并函数不背那个语义。
 * 第三/四参可选是为了旧调用（测试）不用为没传结果而改签名；不传时等同失败降级。
 */
export function mergeSandboxProbe(
  statusResult: { ok: true; value: SandboxStatus | null } | { ok: false },
  artifactsResult:
    | { ok: true; value: SandboxArtifactsResult }
    | { ok: false },
  commandsResult?:
    | { ok: true; value: SandboxCommandsResult }
    | { ok: false },
  filesResult?:
    | { ok: true; value: SandboxFilesResult }
    | { ok: false },
): SandboxProbe {
  const artifacts = artifactsResult.ok ? artifactsResult.value : null;

  let status: SandboxStatus | null = statusResult.ok ? statusResult.value : null;
  if (status === null && artifacts?.state) {
    status = { state: artifacts.state, expires_at: null, artifact_uri: null };
  }

  const commands = commandsResult?.ok ? commandsResult.value : null;
  const files = filesResult?.ok ? filesResult.value : null;

  return {
    status,
    artifacts,
    commands: commands?.commands ?? [],
    commandsTotal: commands?.total ?? 0,
    files: files?.items ?? [],
    filesTruncated: files?.truncated ?? false,
    failed: !statusResult.ok && !artifactsResult.ok,
  };
}

/**
 * 拉一次状态、产物与命令历史，并交给 `mergeSandboxProbe` 合成。
 *
 * 三条请求共用同一次轮询节拍（`allSettled`）：一条失败不该让另一条的结果被丢掉，
 * 命令那条失败更是只降级成本块的空列表。
 */
async function loadSandbox(sessionId: string): Promise<Omit<LoadedSnapshot, 'sessionKey'>> {
  const [statusResult, artifactsResult, commandsResult, filesResult] = await Promise.allSettled([
    fetchSandboxStatus(sessionId),
    fetchSandboxArtifacts(sessionId),
    fetchSandboxCommands(sessionId),
    fetchSandboxFiles(sessionId),
  ]);

  if (statusResult.status === 'rejected') {
    console.debug('查询我的电脑状态失败:', statusResult.reason);
  }
  if (artifactsResult.status === 'rejected') {
    console.debug('查询我的电脑产物失败:', artifactsResult.reason);
  }
  if (commandsResult.status === 'rejected') {
    console.debug('查询我的电脑命令历史失败:', commandsResult.reason);
  }
  if (filesResult.status === 'rejected') {
    console.debug('查询我的电脑当前文件失败:', filesResult.reason);
  }

  const merged = mergeSandboxProbe(
    statusResult.status === 'fulfilled'
      ? { ok: true, value: statusResult.value }
      : { ok: false },
    artifactsResult.status === 'fulfilled'
      ? { ok: true, value: artifactsResult.value }
      : { ok: false },
    commandsResult.status === 'fulfilled'
      ? { ok: true, value: commandsResult.value }
      : { ok: false },
    filesResult.status === 'fulfilled' ? { ok: true, value: filesResult.value } : { ok: false },
  );

  return {
    status: merged.status,
    artifacts: merged.artifacts?.artifacts ?? [],
    commands: merged.commands,
    commandsTotal: merged.commandsTotal,
    files: merged.files,
    filesTruncated: merged.filesTruncated,
    failed: merged.failed,
  };
}

/**
 * @param sessionId 当前会话 id；`null` 时不发任何请求
 * @param enabled 后端是否开了沙箱（`/api/capabilities` 的 `sandbox`）；false 时不探测
 * @param active 面板是否展开（决定轮询频率）
 */
export function useSandboxStatus(
  sessionId: string | null,
  enabled: boolean,
  active: boolean,
): SandboxStatusState {
  const [loaded, setLoaded] = useState<LoadedSnapshot | null>(null);
  /** 手动刷新令牌：变化即立刻重新探测（同时复位轮询计时）。 */
  const [attempt, setAttempt] = useState(0);
  /** 上一次请求的会话 id：切会话时用来丢弃在途结果。 */
  const requestSessionRef = useRef<string | null>(null);
  const [exporting, setExporting] = useState(false);
  /** 导出进行中的同步防重入：state 更新是异步的，连点两次时第二次还读到旧值。 */
  const exportingRef = useRef(false);

  const sessionKey = sessionId ?? '';
  const probing = Boolean(sessionId) && enabled;
  // 数据属于当前会话才算「已加载」；换会话的瞬间旧数据立刻失效，显示为加载中
  const fresh = loaded !== null && loaded.sessionKey === sessionKey;

  useEffect(() => {
    // 没开沙箱 / 还没选中会话：什么也不做（整块 UI 本来也不渲染）
    if (!sessionId || !enabled) return undefined;

    let disposed = false;
    let timer: ReturnType<typeof setTimeout> | null = null;
    requestSessionRef.current = sessionId;

    // 用 setTimeout 串行排下一轮而不是 setInterval：慢网络下 setInterval 会积累，
    // 同一时刻多个在途请求依次回来时状态会来回跳。
    const schedule = (delay: number): void => {
      if (disposed) return;
      if (timer !== null) clearTimeout(timer);
      timer = setTimeout(() => void tick(), delay);
    };

    const tick = async (): Promise<void> => {
      const result = await loadSandbox(sessionId);
      if (disposed) return;
      // 切走了会话：这批结果属于上一个会话，不能覆盖当前显示
      if (requestSessionRef.current !== sessionId) return;
      setLoaded({ sessionKey: sessionId, ...result });
      schedule(active ? SANDBOX_STATUS_POLL_MS : SANDBOX_STATUS_IDLE_POLL_MS);
    };

    void tick();

    return () => {
      disposed = true;
      if (timer !== null) clearTimeout(timer);
    };
    // active / attempt 变化都重建轮询：前者换节拍，后者立刻补一次
  }, [sessionId, enabled, active, attempt]);

  const refresh = useCallback(() => {
    setAttempt((value) => value + 1);
  }, []);

  /**
   * 立即导出：成功后先把响应里的产物清单写进当前快照（立刻可见），再触发一次常规
   * 轮询对齐服务端落键后的状态。失败只记调试日志并保留旧清单——这次导出已经是
   * 尽力而为，界面不该为了一个可选动作清空已有的可下载产物。
   * 导出本身幂等（同键覆盖），这里的防重入只是省掉一次重复打包的无谓开销。
   */
  const exportNow = useCallback(async (): Promise<void> => {
    if (!sessionId || !enabled || exportingRef.current) return;
    exportingRef.current = true;
    setExporting(true);
    try {
      const result = await exportSandboxNow(sessionId);
      if (requestSessionRef.current === sessionId) {
        setLoaded((prev) =>
          prev && prev.sessionKey === sessionId
            ? {
                ...prev,
                artifacts: result.artifacts,
                status:
                  prev.status ??
                  (result.state ? { state: result.state, expires_at: null, artifact_uri: null } : prev.status),
              }
            : prev,
        );
      }
      refresh();
    } catch (err) {
      console.debug('沙箱立即导出失败:', err);
    } finally {
      exportingRef.current = false;
      setExporting(false);
    }
  }, [sessionId, enabled, refresh]);

  return {
    status: fresh ? loaded.status : null,
    artifacts: fresh ? loaded.artifacts : [],
    commands: fresh ? loaded.commands : [],
    commandsTotal: fresh ? loaded.commandsTotal : 0,
    files: fresh ? loaded.files : [],
    filesTruncated: fresh ? loaded.filesTruncated : false,
    failed: fresh ? loaded.failed : false,
    loading: probing && !fresh,
    refresh,
    exporting,
    exportNow,
  };
}
