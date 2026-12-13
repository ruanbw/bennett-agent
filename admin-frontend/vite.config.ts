/// <reference types="vitest/config" />
import path from 'path'
import { defineConfig } from 'vite'
import react from '@vitejs/plugin-react'
import tailwindcss from '@tailwindcss/vite'
import { tanstackRouter } from '@tanstack/router-plugin/vite'

// https://vite.dev/config/
export default defineConfig({
  plugins: [
    tanstackRouter({
      target: 'react',
      autoCodeSplitting: true,
    }),
    react(),
    tailwindcss(),
  ],
  resolve: {
    alias: {
      '@': path.resolve(import.meta.dirname, './src'),
    },
  },
  // 开发期把 /api 代理到后端，让管理后台与后端同源：认证走 HttpOnly cookie，
  // 同源下浏览器才会自动带上它。端口 5174 与用户端 dev server（5173）并存。
  server: {
    port: 5174,
    proxy: {
      '/api': 'http://127.0.0.1:8000',
    },
  },
  test: {
    silent: 'passed-only',
    unstubEnvs: true,
    // 仓库 CI 不安装 Playwright 浏览器：只跑 node 环境的纯逻辑测试，
    // 组件级交互由人工在 dev server 里验证。
    environment: 'node',
    include: ['src/**/*.test.ts'],
    // 上游这两份用例依赖 document.cookie（浏览器环境），与仓库的 node 测试策略不兼容。
    exclude: [
      '**/node_modules/**',
      '**/dist/**',
      'src/lib/cookies.test.ts',
      'src/stores/auth-store.test.ts',
    ],
    coverage: {
      // include: ['src/**/*.{js,jsx,ts,tsx}'], // Uncomment to expand the report to all src/**/* so untested modules appear as 0% coverage.
      exclude: [
        'src/components/ui/**',
        'src/assets/**',
        'src/tanstack-table.d.ts',
        'src/routeTree.gen.ts',
        'src/test-utils/**',
        'src/routes/**',
      ],
    },
  },
})
