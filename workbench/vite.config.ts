import { fileURLToPath, URL } from 'node:url'
import { defineConfig, loadEnv } from 'vite'
import vue from '@vitejs/plugin-vue'

/**
 * 试验台的 dev 代理目标。
 *
 * 默认指向本机 8900（与 dashboard 同一后端）。改成远程环境写 `VITE_PROXY_TARGET`，
 * 只换代理不动前端请求路径 —— 前端一律走相对路径 `/api`，同源，不触发跨域。
 */
export default defineConfig(({ mode }) => {
  const env = loadEnv(mode, process.cwd(), '')
  const proxyTarget = (env.VITE_PROXY_TARGET || 'http://127.0.0.1:8900').replace(/\/+$/, '')

  /** target 可能带子路径前缀（http://h:8091/studio）；代理只吃 origin，前缀交给 rewrite。 */
  let proxyOrigin = proxyTarget
  let proxyBasePath = ''
  try {
    const url = new URL(proxyTarget)
    proxyOrigin = `${url.protocol}//${url.host}`
    proxyBasePath = url.pathname.replace(/\/+$/, '')
  } catch {
    // 允许写成 localhost:8900 这类省略协议的简写，原样交给 http-proxy
  }

  const proxyRule = {
    target: proxyOrigin,
    ws: true,
    changeOrigin: true,
    rewrite: (path: string) => (proxyBasePath ? `${proxyBasePath}${path}` : path),
  }

  return {
    plugins: [vue()],
    resolve: {
      alias: { '@': fileURLToPath(new URL('./src', import.meta.url)) },
    },
    server: {
      port: 5174,
      strictPort: true,
      proxy: {
        '/api': proxyRule,
        '/health': proxyRule,
        // demo_server（sdk/examples）走单独的代理：它是演示后端，不是 dashboard。
        // 用代理而不是让 demo 加 CORS —— 跨域头是给外部集成方用的，
        // 试验台是本机工具，同源就够了，也少一个「CORS 配错就静默失败」的坑。
        '/demo': {
          target: (env.VITE_DEMO_TARGET || 'http://127.0.0.1:8000').replace(/\/+$/, ''),
          changeOrigin: true,
          rewrite: (path: string) => path.replace(/^\/demo/, ''),
        },
      },
    },
    test: {
      environment: 'node',
      include: ['src/**/*.test.ts'],
    },
  }
})
