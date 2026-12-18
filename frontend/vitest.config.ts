import { defineConfig } from 'vitest/config'

/**
 * 自动化测试配置（与 vite.config.ts 分开）。
 *
 * vitest 3 自带一份 vite 的 rollup 类型，和项目用的 vite 8（rolldown）插件类型对不上，
 * 把 `test` 写进 vite.config.ts 会让 `tsc -b` 报插件类型不兼容；独立配置文件既避开
 * 这个类型冲突，也不影响生产构建。
 */
export default defineConfig({
  // 根 tsconfig 只有 references，esbuild 读不到 jsx 配置：显式用自动 JSX 运行时，
  // 否则测试里的 TSX 会按经典运行时编译、报 "React is not defined"。
  esbuild: { jsx: 'automatic' },
  test: {
    environment: 'jsdom',
    setupFiles: ['./tests/setup.ts'],
    include: ['tests/**/*.test.{ts,tsx}'],
    restoreMocks: true,
    css: false,
  },
})
