import { lazy, Suspense, useCallback, useEffect, useRef, useState } from 'react';
import { Loader2 } from 'lucide-react';

import { ChatContainer } from './components/ChatContainer';
import { ChatProvider } from './components/ChatProvider';
import { ErrorBoundary } from './components/ErrorBoundary';
import { LoginPage } from './components/LoginPage';
import { ResetPasswordPage } from './components/ResetPasswordPage';
import { Sidebar } from './components/Sidebar';
import { Toaster } from './components/Toaster';
import { ThemeProvider } from './context/ThemeContext';
import { DetailLevelProvider } from './context/DetailLevelContext';
import { PerformanceUsageProvider } from './context/PerformanceUsageContext';
import { MessageQueuePrefProvider } from './context/MessageQueuePrefContext';
import { useAuth } from './hooks/use-auth';
import { useCapabilities } from './hooks/use-capabilities';
import { useChatSessions } from './hooks/use-chat-sessions';
import { useForeignFileDropGuard } from './hooks/use-foreign-file-drop-guard';
import { useGlobalShortcuts } from './hooks/use-global-shortcuts';
import { useIsMobileViewport } from './hooks/use-media-query';
import { apiFetch } from './lib/api';
import { describeConnectionFailure } from './lib/connection-failure';
import { ModelListShapeError, readModelListResponse } from './lib/models-response';
import { downloadMarkdownFile } from './lib/export-markdown';
import { resolveDrawerRestoreTarget, trapTabIndex } from './lib/focus-trap';
import {
  isPasswordResetPath,
  passwordResetSuccessMessage,
  readResetPasswordToken,
} from './lib/password-reset';
import { notify } from './lib/toast';
import { cn } from './lib/utils';
import { startSync, stopSync } from './lib/sync/engine';
import type { ModelItem } from './types';

/**
 * 设置页只在打开时才加载。
 *
 * 它是全 app 里最重的一块非首屏 UI（分区菜单 + 改密表单 + 偏好开关），静态 import 时
 * 连未登录用户在登录页就要把它下载并解析完——单 chunk 打包下全站只有一份 bundle，
 * 不切就只能一起付。
 */
const SettingsPage = lazy(() =>
  import('./components/SettingsPage').then((module) => ({ default: module.SettingsPage }))
);

/** `useModels` 的 state 形状。必须显式声明：否则 `[]`/`null` 会被推成 `never[]` 与字面量 `null`，写入真实数据时报错。 */
interface ModelsState {
  models: ModelItem[];
  modelsError: string | null;
  defaultModel: string | null;
}

/**
 * 拉取可用模型列表。
 *
 * 单独成 hook：与会话状态无关，失败时只要能让用户重试即可。
 * `reloadToken` 让重试复用同一条 effect，而不是把请求逻辑塞进回调再由 effect 调用。
 *
 * `refreshModels` 返回的 Promise 在**这次拉取真正结束**时才结算：ModelSelector 的重试
 * 按钮靠它维持转圈态，只 bump token 立刻返回会让转圈只闪一帧。
 */
function useModels() {
  const [state, setState] = useState<ModelsState>({
    models: [],
    modelsError: null,
    defaultModel: null,
  });
  const [reloadToken, setReloadToken] = useState(0);
  /** 等待「本次拉取结束」的调用方。同一个 token 只跑一次请求，因此用队列而不是 Map。 */
  const pendingReloads = useRef<Array<() => void>>([]);

  const settleReloads = useCallback(() => {
    const waiters = pendingReloads.current;
    pendingReloads.current = [];
    for (const resolve of waiters) resolve();
  }, []);

  useEffect(() => {
    // 忽略过期响应：连点重试时，先发的请求可能后到
    let active = true;

    void (async () => {
      try {
        // 走 apiFetch：会话过期时它会通知全局退回登录页，不必在这里判断 401
        const res = await apiFetch('/api/models');
        if (!res.ok) throw new Error(`HTTP ${res.status}`);

        // 外部 JSON 必须先校验再进 state：直接把 `data.models` 塞进去，格式一变
        // （字符串、对象、字段改名）就会在渲染时抛 `models.map is not a function`，
        // 整个应用被 ErrorBoundary 兜住——真正坏的其实只是模型菜单。
        const { models, defaultModel, dropped } = await readModelListResponse(res);
        if (!active) return;

        if (dropped > 0) {
          console.warn(`模型列表里有 ${dropped} 条格式不合法，已忽略`);
        }
        setState({
          models,
          defaultModel,
          modelsError: models.length > 0 ? null : '模型列表为空',
        });
      } catch (err) {
        if (!active) return;
        console.error('获取模型列表失败:', err);
        // 浏览器原始报错（Failed to fetch / HTTP 500）不是给用户看的：翻译成能行动的话。
        // 不认识的异常退化为「请求失败，请稍后重试」，菜单里的「重试」按钮仍然可用。
        // 形状错误单独一句：`describeConnectionFailure` 会把它的内部描述原样透传，
        // 而「models 字段不是数组（收到 string）」不是给用户看的。
        setState((prev) => ({
          ...prev,
          modelsError:
            err instanceof ModelListShapeError
              ? '模型列表返回格式异常，请重试；若一直失败请联系管理员'
              : describeConnectionFailure(err).message,
        }));
      } finally {
        // 只有最新一次拉取才结算：旧请求已被 cleanup 标成过期，它的完成不代表
        // 「最新数据已回来」，提前结算会让转圈在该转时停下
        if (active) settleReloads();
      }
    })();

    return () => {
      active = false;
    };
  }, [reloadToken, settleReloads]);

  const refreshModels = useCallback(
    () =>
      new Promise<void>((resolve) => {
        // 先登记再 bump：effect 在本次提交之后才跑，不存在「请求结束早于登记」的窗口
        pendingReloads.current.push(resolve);
        setReloadToken((token) => token + 1);
      }),
    [],
  );

  // 切回这个标签页时重拉一次。模型清单可能在别处被改过（管理后台是独立服务，通常
  // 开在另一个标签页；或管理员从另一台机器改了启停）：只在挂载时拉一次的话，用户看到的是一份可能已经
  // 过期的列表，而失败的代价是「选了后台已停用的模型 → 请求报 model_unavailable」。
  // 这次拉取不展示 loading：旧列表继续可用，拿到了再替换（失败也保留旧列表）。
  useEffect(() => {
    const handleVisibility = () => {
      if (document.visibilityState === 'visible') void refreshModels();
    };

    document.addEventListener('visibilitychange', handleVisibility);
    return () => document.removeEventListener('visibilitychange', handleVisibility);
  }, [refreshModels]);

  return { ...state, refreshModels };
}

/**
 * 探测登录态期间的占位。
 *
 * 不能直接渲染主界面再跳转：那会先发起 `/api/models` 等已登录才该发的请求，
 * 拿到 401 再被踢回登录页，用户看到一次无意义的闪烁。
 */
function AuthLoadingScreen() {
  return (
    <div
      role="status"
      className="app-shell flex w-screen items-center justify-center bg-background text-foreground"
    >
      {/* 转圈图标是装饰，读屏要听的是下面这句状态文本 */}
      <Loader2 className="size-5 animate-spin text-muted-foreground" aria-hidden="true" />
      <span className="sr-only">正在检查登录状态…</span>
    </div>
  );
}

export interface AuthenticatedShellProps {
  userEmail: string | null;
  /** 当前账号角色（`user` / `admin` / `superadmin`），设置页里展示。 */
  userRole: string | null;
  /** 当前账号是否已启用两步验证（`/api/auth/me` 的 `totp_enabled`），设置页 MFA 块展示用。 */
  userTotpEnabled: boolean | null;
  /** MFA 启用/关闭成功：把新状态回填 useAuth 的 user，设置页关闭重开仍显示最新状态。 */
  onTotpEnabledChange: (enabled: boolean) => void;
  /** 服务端已使本会话失效（改密）：切回未登录并说明原因。 */
  onSessionExpired: (message: string) => void;
  onLogout: () => void | Promise<unknown>;
}

/** 抽屉根节点与首个可聚焦控件的选择器。 */
const SIDEBAR_DRAWER_SELECTOR = 'aside[aria-label="历史对话侧边栏"]';
/** 重新展开侧边栏的入口（抽屉收起后出现）：关闭抽屉时把焦点还给这里。 */
const DRAWER_REOPEN_SELECTOR = 'button[aria-label="展开侧边栏"]';
const FOCUSABLE_SELECTOR =
  'a[href], button:not([disabled]), input:not([disabled]), select:not([disabled]), textarea:not([disabled]), [tabindex]:not([tabindex="-1"])';

/**
 * 移动端抽屉的键盘/读屏可达性：打开时把焦点移进抽屉、Tab 在抽屉内循环、Esc 关闭、
 * 关闭后把焦点还给打开它的那个按钮。
 *
 * 遮罩只挡住了鼠标，`inert` 也只解决背景不可达；焦点若不跟着进抽屉，键盘用户仍会
 * 停在看不见的背景控件上，读屏也不会知道抽屉出现了。Tab 不循环的话焦点会跑到地址栏
 * 或背景里被 inert 的控件上，用户以为抽屉坏了。
 */
function useMobileDrawerA11y(isMobile: boolean, isOpen: boolean, onClose: () => void): void {
  useEffect(() => {
    if (!isMobile || !isOpen) return undefined;

    const drawer = document.querySelector<HTMLElement>(SIDEBAR_DRAWER_SELECTOR);
    const previouslyFocused = document.activeElement;
    // 焦点已经在抽屉里就不动它：搜索框的 autoFocus 比本 effect 先执行，⌘K 打开抽屉
    // 就是靠它把光标直接放进入口；无条件聚焦第一个控件会把这个位置抢回去。
    const active = document.activeElement;
    const focusInside = drawer !== null && active !== null && drawer.contains(active);
    if (!focusInside) {
      // preventScroll：抽屉是 fixed 定位，聚焦不该带着页面滚一下
      (drawer?.querySelector<HTMLElement>(FOCUSABLE_SELECTOR) ?? drawer)?.focus({
        preventScroll: true,
      });
    }

    const handleKeyDown = (event: KeyboardEvent) => {
      // 抽屉里弹出的确认框是 portal 到 body 的独立弹层：焦点在弹层里时
      // Esc 只该关它，Tab 也该由弹层自己管（它是模态的）
      const target = event.target;
      if (target instanceof Element && target.closest('[role="dialog"], [role="alertdialog"]')) return;

      if (event.key === 'Escape') {
        onClose();
        return;
      }

      if (event.key !== 'Tab' || !drawer) return;
      const focusable = [...drawer.querySelectorAll<HTMLElement>(FOCUSABLE_SELECTOR)].filter(
        (element) => element.offsetParent !== null || element === document.activeElement,
      );
      const currentIndex = focusable.indexOf(document.activeElement as HTMLElement);
      const next = trapTabIndex(focusable.length, currentIndex, event.shiftKey);
      if (next === null) return;
      event.preventDefault();
      focusable[next]?.focus({ preventScroll: true });
    };

    document.addEventListener('keydown', handleKeyDown);
    return () => {
      document.removeEventListener('keydown', handleKeyDown);
      // 关闭后把焦点还给打开抽屉的按钮：否则焦点落在已被移除的节点上，退回 <body>。
      //
      // 必须延后一拍：cleanup 发生在 React 提交之前，此时「展开侧边栏」按钮还没被重新
      // 渲染出来（打开抽屉时它被卸载了），当场查 DOM 只能拿到 null。
      setTimeout(() => {
        // 这一拍之内抽屉又被打开了（快速连点）：焦点已经在抽屉里，不要再抢
        if (document.querySelector(SIDEBAR_DRAWER_SELECTOR)) return;
        const toRestore = resolveDrawerRestoreTarget(
          previouslyFocused,
          drawer,
          document.querySelector<HTMLElement>(DRAWER_REOPEN_SELECTOR),
        );
        if (toRestore instanceof HTMLElement) toRestore.focus({ preventScroll: true });
      }, 0);
    };
  }, [isMobile, isOpen, onClose]);
}

/**
 * 已登录后的主界面：布局与装配。
 *
 * 单独成组件而不是写在 `App` 里的条件分支中：`useModels` / `useChatSessions` 是
 * 已登录才该跑的副作用，只有整个组件按登录态挂载/卸载才能自然做到，而 hook 不能
 * 条件调用。
 */
function AuthenticatedShell({
  userEmail,
  userRole,
  userTotpEnabled,
  onTotpEnabledChange,
  onSessionExpired,
  onLogout,
}: AuthenticatedShellProps) {
  const { models, modelsError, defaultModel, refreshModels } = useModels();
  // 运行时能力只用于裁剪空对话页的起步建议（按 web_search / sandbox）。
  // 失败时降级为「无联网搜索」等保守值，不阻塞界面。
  // 模型菜单的「重试」顺带重探一次，管理员刚配好 Key 时最常用的动作就是这个。
  const { capabilities, retry: refreshCapabilities } = useCapabilities();
  const {
    sessions,
    currentSessionId,
    currentModel,
    currentReasoningEffort,
    createSession,
    selectSession,
    updateTitle,
    togglePin,
    setPinned,
    removeSessions,
    clearAllSessions,
    exportSession,
    exportSessions,
    selectModel,
    selectReasoningEffort,
  } = useChatSessions({ models, defaultModel });

  const isMobile = useIsMobileViewport();

  // 设置页挂在 shell 层：侧边栏收起时 AccountBar 不渲染，齿轮入口留在侧边栏 / 抽屉里
  const [settingsOpen, setSettingsOpen] = useState(false);

  // 抽屉的开合是「用户手动状态 + 断点默认值」的组合。用渲染期调整而不是 effect：
  // 断点变化时清掉手动覆盖即可，不需要额外一轮渲染。
  const [sidebarOverride, setSidebarOverride] = useState<boolean | null>(null);
  const [trackedIsMobile, setTrackedIsMobile] = useState(isMobile);

  if (trackedIsMobile !== isMobile) {
    setTrackedIsMobile(isMobile);
    setSidebarOverride(null);
  }

  const isSidebarOpen = sidebarOverride ?? !isMobile;
  const setIsSidebarOpen = setSidebarOverride;

  const handleOpenSettings = useCallback(() => {
    setSettingsOpen(true);
    // 移动端是从抽屉里点进来的：顺手把抽屉收掉，返回时看到的才是对话而不是抽屉
    if (isMobile) setSidebarOverride(false);
  }, [isMobile]);
  const handleCloseSettings = useCallback(() => setSettingsOpen(false), []);
  /** ⌘, 在设置页上等同于「再按一次返回」：它已经是页面，没有「关不掉的模态」这回事。 */
  const handleToggleSettings = useCallback(() => setSettingsOpen((open) => !open), []);

  /**
   * 「搜索」请求：⌘K 与侧边栏的搜索按钮都走这里——展开侧边栏（移动端即打开抽屉）
   * 并把光标放进搜索框。
   *
   * 用递增计数器而不是布尔值：布尔值重复置 true 不会触发重渲染，用户关掉搜索后
   * 再点一次就打不开了。计数器的每次变化都是一次独立请求。
   */
  const [searchRequest, setSearchRequest] = useState(0);

  const handleToggleSidebar = useCallback(() => {
    setSidebarOverride(!isSidebarOpen);
  }, [isSidebarOpen]);

  const handleOpenSearch = useCallback(() => {
    // 移动端上「展开侧边栏」就是打开抽屉，搜索框在抽屉里。
    setSidebarOverride(true);
    setSearchRequest((request) => request + 1);
  }, []);

  // ⌘K / Ctrl+K 打开搜索；⌘, / Ctrl+, 打开设置。
  // 设置页占据整屏时不接搜索键：抽屉在设置页背后展开，用户看不见也回不去。
  useGlobalShortcuts({
    onOpenSearch: handleOpenSearch,
    onOpenSettings: handleToggleSettings,
    blockSearch: settingsOpen,
  });

  const handleSelectSession = useCallback(
    (sessionId: string) => {
      selectSession(sessionId);
      if (isMobile) setSidebarOverride(false);
    },
    [selectSession, isMobile]
  );

  const handleCreateSession = useCallback(async () => {
    await createSession();
    if (isMobile) setSidebarOverride(false);
  }, [createSession, isMobile]);

  // 收敛为稳定引用：内联箭头会在 App 重渲染时换身份，令 SidebarSessionItem 的 memo 失效。
  const handleDeleteSession = useCallback(
    (sessionId: string) => removeSessions([sessionId]),
    [removeSessions]
  );

  /**
   * 导出整段会话：读库生成 Markdown，再交给浏览器下载。
   *
   * 下载动作留在组件层（`downloadMarkdownFile` 需要 DOM），hook 只负责「记录 → 文本」
   * 这一段纯数据转换——那部分有单测，下载本身没有可断言的状态。
   */
  const handleExportSession = useCallback(
    async (sessionId: string) => {
      const { filename, markdown } = await exportSession(sessionId);
      if (!downloadMarkdownFile(filename, markdown)) {
        // 没有 DOM（SSR/测试环境）时下载根本不会发生：不能报「已导出」
        notify('error', '导出失败：当前环境不支持下载');
        return;
      }
      // 下载动作本身在下载栏里可见，但用户点完菜单后没有任何页面内反馈；给一条确认
      notify('success', `已导出 ${filename}`);
    },
    [exportSession]
  );

  /** 批量导出：合并成一个归档文件（逐个下载会被浏览器拦截并要求多次确认）。 */
  const handleExportSessions = useCallback(
    async (sessionIds: string[]) => {
      const { filename, markdown, sessionCount } = await exportSessions(sessionIds);
      if (!downloadMarkdownFile(filename, markdown)) {
        notify('error', '导出失败：当前环境不支持下载');
        return;
      }
      // 用归档里实际写入的会话数：墓碑会话会被跳过，「选中 N 个」可能大于真实导出数
      const exported = sessionCount ?? sessionIds.length;
      notify('success', `已导出 ${exported} 个会话（${filename}）`);
    },
    [exportSessions]
  );

  const closeSidebar = useCallback(() => setSidebarOverride(false), []);
  useMobileDrawerA11y(isMobile, isSidebarOpen, closeSidebar);

  return (
    <div className="app-shell flex w-screen overflow-hidden bg-background text-foreground font-sans antialiased">
      {/*
        对话区与设置页互斥显示，但对话区**不卸载**（只是 `hidden`）：卸载 ChatProvider
        会掐断正在生成的回答、丢掉草稿与滚动位置。`hidden` 之后它同时退出布局、
        退出读屏树，设置页拿走整屏。
      */}
      <div className={cn('flex min-h-0 min-w-0 flex-1', settingsOpen && 'hidden')}>
        <Sidebar
          sessions={sessions}
          currentSessionId={currentSessionId}
          onSelectSession={handleSelectSession}
          onCreateSession={handleCreateSession}
          onUpdateTitle={updateTitle}
          onDeleteSession={handleDeleteSession}
          onExportSession={handleExportSession}
          onExportSessions={handleExportSessions}
          onTogglePinSession={togglePin}
          onBatchDelete={removeSessions}
          onBatchTogglePin={setPinned}
          onClearAllSessions={clearAllSessions}
          isOpen={isSidebarOpen}
          onToggleOpen={handleToggleSidebar}
          searchRequest={searchRequest}
          userEmail={userEmail}
          onOpenSettings={handleOpenSettings}
          onLogout={onLogout}
        />

        {/* 遮罩：仅移动端抽屉需要 */}
        {isMobile && isSidebarOpen && (
          <div
            onClick={() => setIsSidebarOpen(false)}
            aria-hidden="true"
            className="fixed inset-0 bg-black/60 z-20 md:hidden backdrop-blur-xs"
          />
        )}

        {/*
          对话主界面：包裹在 ChatProvider (assistant-ui Runtime) 中，Thread 位于 elements/thread.aui。
          `inert` 在移动端抽屉打开时封住背景（遮挡层只挡指针事件），min-h-0 保证内部
          滚动容器拿得到确定高度。
        */}
        <main inert={isMobile && isSidebarOpen} className="flex min-h-0 min-w-0 flex-1">
          {currentSessionId && (
            <ErrorBoundary key={currentSessionId} fallbackTitle="对话区域加载异常">
              <ChatProvider
                key={currentSessionId}
                currentSessionId={currentSessionId}
                currentModel={currentModel}
                currentReasoningEffort={currentReasoningEffort}
                permissionCatalog={capabilities?.permissions}
                permissionPresets={capabilities?.permission_presets}
                defaultPermissions={capabilities?.default_permissions}
              >
                <ChatContainer
                  sessionTitle={sessions.find((s) => s.id === currentSessionId)?.title}
                  /*
                    必须把 updateTitle 的 Promise 交回去：`void` 掉之后 ChatContainer 的
                    `await onUpdateTitle(...)` 会立刻成功，保存失败既不报错、也不会把编辑器
                    留在原地——用户只看到标题悄悄回退，错误只出现在控制台。
                  */
                  onUpdateTitle={(title) =>
                    currentSessionId ? updateTitle(currentSessionId, title) : undefined
                  }
                  models={models}
                  modelsError={modelsError}
                  webSearchAvailable={capabilities?.web_search ?? false}
                  sandboxAvailable={capabilities?.sandbox ?? false}
                  permissionCatalog={capabilities?.permissions}
                  permissionPresets={capabilities?.permission_presets}
                  defaultPermissions={capabilities?.default_permissions}
                  currentModel={currentModel}
                  currentReasoningEffort={currentReasoningEffort}
                  onSelectModel={selectModel}
                  onSelectReasoningEffort={selectReasoningEffort}
                  // 模型菜单的「重试」顺带重探运行时能力：管理员刚配好搜索 Key 时，
                  // 最常做的就是回聊天页点这个按钮——只刷模型列表会留下「已启用搜索但
                  // 起步建议里没有搜索示例」的错位。
                  onRefreshModels={async () => {
                    refreshCapabilities();
                    await refreshModels();
                  }}
                  onToggleSidebar={handleToggleSidebar}
                  onCreateSession={handleCreateSession}
                  isSidebarOpen={isSidebarOpen}
                />
              </ChatProvider>
            </ErrorBoundary>
          )}
        </main>
      </div>

      {settingsOpen && (
        <Suspense
          fallback={
            <div className="bg-background flex h-full w-full items-center justify-center gap-2 text-sm text-muted-foreground">
              <Loader2 className="size-4 animate-spin" aria-hidden="true" />
              正在加载设置…
            </div>
          }
        >
          <SettingsPage
            onClose={handleCloseSettings}
            userEmail={userEmail}
            userRole={userRole}
            userTotpEnabled={userTotpEnabled}
            onTotpEnabledChange={onTotpEnabledChange}
            onPasswordChanged={() => onSessionExpired('密码已修改，请用新密码重新登录')}
          />
        </Suspense>
      )}
    </div>
  );
}

/**
 * 应用根：认证网关。
 *
 * 三态分流：探测中显示占位、未登录显示登录页、已登录才挂载主界面。
 * 会话过期的处理不在这里——`apiFetch` 收到 401 会通知 `useAuth`，状态自然回到未登录。
 *
 * 全局 ErrorBoundary 不在这里：它挂在 main.tsx 里包住 App 本身，否则捕不到 App
 * 自身渲染期抛出的错误。这里只保留「对话区域」那层按会话重建的边界。
 */
export function App() {
  const {
    status,
    user,
    pending,
    error,
    probeFailed,
    retryProbe,
    login,
    mfaToken,
    verifyMfa,
    cancelMfa,
    register,
    logout,
    expireSession,
    clearError,
    setTotpEnabled,
  } = useAuth();
  const userId = user?.id ?? null;

  // 把文件拖到输入框以外的地方时，浏览器会导航到那个文件、整个应用被替换掉
  // （正在生成的回答与草稿全丢）。输入框自己处理框内拖放，这里兜住框外。
  useForeignFileDropGuard();

  /*
    同步引擎跟着登录态起停：它持有游标与定时器，必须和「当前是谁」同生命周期。
    依赖写成 userId 而不是 user 对象：`/api/auth/me` 每次刷新都可能返回新对象，
    用对象做依赖会把整条同步链路反复重启。
  */
  useEffect(() => {
    if (!userId) return undefined;
    startSync(userId);
    return () => stopSync();
  }, [userId]);

  /*
    重置密码是唯一不用登录态的整页：管理员把完整链接（`/reset-password?token=…`）
    线下交给用户，可能是未登录、也可能带着旧会话打开，所以路径命中时优先于三态分流
    无条件显示（不等待登录探测）。应用没有路由库，这一条路径判定就是全部「路由」；
    令牌只在这一帧从查询串读进重置页状态，不写任何持久化。
    重置成功回跳登录页时查询串带 `password_reset=success`，据此给登录页一句提示。
  */
  const currentSearch = typeof window !== 'undefined' ? window.location.search : '';
  const isResetRoute =
    typeof window !== 'undefined' && isPasswordResetPath(window.location.pathname);
  const resetToken = isResetRoute ? readResetPasswordToken(currentSearch) : null;
  const resetNotice = passwordResetSuccessMessage(currentSearch);

  return (
    <ThemeProvider>
      {/* 对话显示偏好（详细/简洁）要覆盖登录页之外的整个聊天界面；
          放在这里而不是 AuthenticatedShell 里，是因为设置页挂在 shell 层。 */}
      <DetailLevelProvider>
      {/* 「性能与用量」偏好（统计药丸的详细程度）：与对话显示正交，
          同样要覆盖设置页与聊天界面两侧，所以挂在这一层。 */}
      <PerformanceUsageProvider>
      {/* 「生成中发送」偏好（排队 / 阻塞）：消费方是 ChatProvider 的队列装配与
          输入框发送门，同样横跨设置页与聊天界面，挂在同一层。 */}
      <MessageQueuePrefProvider>
      {/* 动作反馈（导出完成 / 新建失败）：持久状态仍用页面内联条，不用 toast */}
      <Toaster />
      {isResetRoute ? (
        <ResetPasswordPage token={resetToken} />
      ) : status === 'loading' ? (
        <AuthLoadingScreen />
      ) : status === 'anonymous' ? (
        <LoginPage
          onLogin={login}
          onRegister={register}
          mfaToken={mfaToken}
          onVerifyMfa={verifyMfa}
          onCancelMfa={cancelMfa}
          pending={pending}
          error={error}
          notice={resetNotice}
          onClearError={clearError}
          probeFailed={probeFailed}
          onRetryProbe={() => void retryProbe()}
        />
      ) : (
        <AuthenticatedShell
          userEmail={user?.email ?? null}
          userRole={user?.role ?? null}
          userTotpEnabled={user?.totp_enabled ?? false}
          onTotpEnabledChange={setTotpEnabled}
          onSessionExpired={expireSession}
          onLogout={logout}
        />
      )}
      </MessageQueuePrefProvider>
      </PerformanceUsageProvider>
      </DetailLevelProvider>
    </ThemeProvider>
  );
}

export default App;
