import { defineConfig, loadEnv } from 'vite'
import react from '@vitejs/plugin-react'

export default defineConfig(({ mode }) => {
  const env = loadEnv(mode, '.', '')
  const apiTarget = env.CVOPS_API_PROXY_TARGET || 'http://127.0.0.1:8000'
  const apiProxy = {
    '/api': { target: apiTarget, changeOrigin: true },
    '/captures': { target: apiTarget, changeOrigin: true },
  }

  return {
    plugins: [react()],
    server: { proxy: apiProxy },
    preview: { proxy: apiProxy },
  }
})
