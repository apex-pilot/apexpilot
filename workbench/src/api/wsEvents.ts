/**
 * 事件订阅的 WebSocket 通道（Q-16）。
 *
 * 与 `events.ts` 的 SSE 通道是**同一套规则的两条传输**：同一个 seq 空间、
 * 同一个 topic 白名单、同一套背压。所以这个文件只做"连上、收帧、关掉"，
 * 不重新解释任何语义。
 *
 * 凭证走 query：浏览器 `new WebSocket()` 不能设置 `Authorization` 头，
 * 这是 WS 与 HTTP 的硬差异（服务端的 `WebSocketAuth` 就是为此存在的）。
 */
import { getToken } from './client'
import { DEMO_BASE } from './demoClient'

/** 服务端发出的四类帧。 */
export interface WsFrame {
  type: 'hello' | 'event' | 'error' | 'pong'
  /** 事件序号：与 SSE 的 `id:` 完全相等（同一 offset 空间） */
  seq?: number | null
  topic?: string
  event_id?: string
  timestamp?: number
  payload?: Record<string, unknown>
  /** hello：客户端请求的续推位置 */
  cursor?: number
  /** hello：`none` 表示没有 store，断了接不上（别假装能续推） */
  replay?: 'offset' | 'none'
  topics?: string[]
  code?: string
  message?: string
}

export interface WsSessionResult {
  frames: WsFrame[]
  /** 服务端关闭码；1008 = 参数非法 / 未授权（客户端该改请求，不是重连） */
  closeCode: number | null
}

export interface CollectOptions {
  /** 逗号分隔的 topic；白名单外会被 1008 拒 */
  topics: string
  /** 从哪个 seq 之后开始收；不传 = 从头（有 store 时会补课） */
  resumeFrom?: number
  /** 收够几个 event 帧就停 */
  count?: number
  timeoutMs?: number
  onFrame?: (frame: WsFrame) => void
}

function socketUrl(options: CollectOptions): string {
  const scheme = window.location.protocol === 'https:' ? 'wss:' : 'ws:'
  const params = new URLSearchParams({ topics: options.topics })
  const token = getToken()
  if (token) params.set('token', token)
  if (options.resumeFrom !== undefined) params.set('resume_from', String(options.resumeFrom))
  return `${scheme}//${window.location.host}${DEMO_BASE}/events/ws?${params.toString()}`
}

/**
 * 连上事件 WS，收够 ``count`` 个 event 帧（或超时）后关闭。
 *
 * 超时不是失败：WS 是长连接，本来就可能一直没新事件。调用方拿 ``frames`` 自己判断。
 */
export function collectEvents(options: CollectOptions): Promise<WsSessionResult> {
  const count = options.count ?? 1
  const timeoutMs = options.timeoutMs ?? 3000

  return new Promise((resolve, reject) => {
    const url = socketUrl(options)
    let socket: WebSocket
    try {
      socket = new WebSocket(url)
    } catch (cause) {
      reject(new Error(`无法建立 WS 连接（${url}）：${(cause as Error).message}`))
      return
    }

    const frames: WsFrame[] = []
    let closeCode: number | null = null
    let settled = false

    const finish = () => {
      if (settled) return
      settled = true
      window.clearTimeout(timer)
      try {
        socket.close()
      } catch {
        // 已经关了，忽略
      }
      resolve({ frames, closeCode })
    }

    const timer = window.setTimeout(finish, timeoutMs)

    socket.onmessage = (message: MessageEvent<string>) => {
      let frame: WsFrame
      try {
        frame = JSON.parse(message.data) as WsFrame
      } catch {
        // 服务端只会发 JSON；解析不了说明是别的东西，不该静默吞掉
        reject(new Error(`收到无法解析的帧：${message.data}`))
        return
      }
      frames.push(frame)
      options.onFrame?.(frame)
      if (frames.filter((item) => item.type === 'event').length >= count) finish()
    }
    socket.onclose = (event: CloseEvent) => {
      closeCode = event.code
      // 1008 = 参数非法 / 未授权：立即返回已收到的帧，让面板显示原因
      finish()
    }
    socket.onerror = () => {
      // onerror 之后一定会有 onclose，那里统一收尾（避免 resolve 两次）
    }
  })
}
