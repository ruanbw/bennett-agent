import { afterEach, describe, expect, it, vi } from 'vitest';

import { fetchCapabilities } from './capabilities';

interface StubResponse {
  ok?: boolean;
  status?: number;
  json?: () => Promise<unknown>;
}

/** 记录请求并返回一个最小 Response 形状；apiFetch 只读 ok/status/json。 */
function stubFetch(response: StubResponse) {
  const calls: string[] = [];
  vi.stubGlobal(
    'fetch',
    vi.fn(async (url: string) => {
      calls.push(url);
      return {
        ok: response.ok ?? true,
        status: response.status ?? 200,
        json: response.json ?? (async () => ({})),
      };
    }),
  );
  return calls;
}

afterEach(() => {
  vi.unstubAllGlobals();
});

describe('fetchCapabilities', () => {
  it('解析服务端能力清单', async () => {
    const calls = stubFetch({
      json: async () => ({
        web_search: true,
        sandbox: true,
        tools: ['ask_user_clarification', 'tavily_search', 'sandbox_exec'],
      }),
    });

    await expect(fetchCapabilities()).resolves.toEqual({
      web_search: true,
      sandbox: true,
      tools: ['ask_user_clarification', 'tavily_search', 'sandbox_exec'],
      mcp_servers: [],
      mcp_error: null,
    });
    expect(calls).toEqual(['/api/capabilities']);
  });

  it('非 2xx 抛错，由 hook 统一降级', async () => {
    stubFetch({ ok: false, status: 503 });

    await expect(fetchCapabilities()).rejects.toThrow('HTTP 503');
  });

  it('字段异常时保守降级：布尔只认 true，工具列表过滤非字符串', async () => {
    stubFetch({
      json: async () => ({ web_search: 'yes', sandbox: 'yes', tools: [1, 'tavily_search', null] }),
    });

    await expect(fetchCapabilities()).resolves.toEqual({
      web_search: false,
      sandbox: false,
      tools: ['tavily_search'],
      mcp_servers: [],
      mcp_error: null,
    });
  });

  it('解析权限目录与预设；非法权限键不会漏进选择器', async () => {
    stubFetch({
      json: async () => ({
        web_search: false,
        tools: [],
        permissions: [
          { key: 'read', label: '读取数据', description: '只读', risk: 'low' },
          { key: 'execute', label: '执行命令', description: '执行', risk: 'medium' },
          { key: '', label: '坏条目' },
        ],
        permission_presets: [
          { key: 'ask', label: '每次询问', description: '', permissions: ['read', 'future'] },
        ],
        default_permissions: ['read', 'future'],
      }),
    });

    const capabilities = await fetchCapabilities();

    expect(capabilities.permissions?.map((option) => option.key)).toEqual(['read', 'execute']);
    expect(capabilities.permission_presets?.[0].permissions).toEqual(['read']);
    expect(capabilities.default_permissions).toEqual(['read']);
  });

  it('按服务端上限收窄目录、预设与默认授权', async () => {
    // 上限之外的键在服务端会被裁掉（声明了也等于没授予），所以选择器不该给勾——
    // 勾了不生效比不给勾更难解释，而这里正是唯一能勾的地方。
    stubFetch({
      json: async () => ({
        web_search: false,
        tools: [],
        permissions: [
          { key: 'read', label: '读取数据', description: '只读', risk: 'low' },
          { key: 'execute', label: '执行命令', description: '执行', risk: 'medium' },
          { key: 'manage', label: '环境管理', description: '重置', risk: 'high' },
        ],
        permission_presets: [
          { key: 'auto', label: '自动执行', description: '', permissions: ['read', 'execute'] },
          { key: 'manage-only', label: '只管环境', description: '', permissions: ['manage'] },
        ],
        default_permissions: ['read', 'execute'],
        permission_ceiling: ['read'],
      }),
    });

    const capabilities = await fetchCapabilities();

    expect(capabilities.permissions?.map((option) => option.key)).toEqual(['read']);
    // 裁空的预设整档丢掉：一档什么都不含就是一个点不动的菜单项。
    expect(capabilities.permission_presets?.map((preset) => preset.key)).toEqual(['auto']);
    expect(capabilities.permission_presets?.[0].permissions).toEqual(['read']);
    expect(capabilities.default_permissions).toEqual(['read']);
  });

  it('服务端不给上限时不裁（老服务端）', async () => {
    stubFetch({
      json: async () => ({
        web_search: false,
        tools: [],
        permissions: [
          { key: 'read', label: '读取数据', description: '只读', risk: 'low' },
          { key: 'manage', label: '环境管理', description: '重置', risk: 'high' },
        ],
        default_permissions: ['read'],
      }),
    });

    const capabilities = await fetchCapabilities();

    expect(capabilities.permissions?.map((option) => option.key)).toEqual(['read', 'manage']);
    expect(capabilities.permission_ceiling).toBeUndefined();
  });

  it('响应不是对象时同样不抛，返回保守值', async () => {
    stubFetch({ json: async () => null });

    await expect(fetchCapabilities()).resolves.toEqual({
      web_search: false,
      // 老服务端不返回 sandbox：必须退化成 false，而不是 undefined 透传出去
      sandbox: false,
      tools: [],
      mcp_servers: [],
      mcp_error: null,
    });
  });
});

describe('MCP 能力', () => {
  it('解析 server 与工具清单', async () => {
    stubFetch({
      json: async () => ({
        web_search: false,
        tools: ['filesystem__read_file'],
        mcp_servers: [{ name: 'filesystem', tools: ['read_file'] }],
        mcp_error: null,
      }),
    });

    const capabilities = await fetchCapabilities();

    expect(capabilities.mcp_servers).toEqual([{ name: 'filesystem', tools: ['read_file'] }]);
    expect(capabilities.mcp_error).toBeNull();
  });

  it('丢掉无名条目（name 是渲染键，也是工具名前缀）', async () => {
    stubFetch({
      json: async () => ({
        web_search: false,
        tools: [],
        mcp_servers: [{ tools: ['a'] }, { name: 'ok', tools: ['b'] }, 'nope'],
      }),
    });

    await expect(fetchCapabilities()).resolves.toMatchObject({
      mcp_servers: [{ name: 'ok', tools: ['b'] }],
    });
  });

  it('保留连接失败的原因：工具从列表消失不该变得无从解释', async () => {
    stubFetch({
      json: async () => ({
        web_search: false,
        tools: [],
        mcp_servers: [],
        mcp_error: 'broken: 连接失败',
      }),
    });

    await expect(fetchCapabilities()).resolves.toMatchObject({ mcp_error: 'broken: 连接失败' });
  });
});
