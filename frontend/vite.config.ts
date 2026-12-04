import react from '@vitejs/plugin-react'
import { defineConfig } from 'vite'

// 开发态把 API 代理到本地 uvicorn，前端就不必为了跨域写死 baseURL；
// 生产态由 FastAPI 直接托管 dist，同源，连代理都不需要。
const BACKEND = process.env.UA_BACKEND ?? 'http://127.0.0.1:8000'
const API_ROUTES = ['/sessions', '/tools', '/skills', '/workspace', '/healthz', '/api']

export default defineConfig({
  plugins: [react()],
  server: {
    port: 5173,
    proxy: Object.fromEntries(API_ROUTES.map((route) => [route, { target: BACKEND }])),
  },
  build: {
    outDir: 'dist',
    emptyOutDir: true,
  },
})
