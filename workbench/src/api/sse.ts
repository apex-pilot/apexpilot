/**
 * SSE 分帧。`model` 与 `events` 两处共用。
 *
 * 为什么抽出来：这两处的差别只在「发什么请求」，而「怎么把字节流切成帧」一模一样。
 * 分帧恰好是最容易写错的一步——多字节汉字会被 TCP 拆到两次 `read()`，直接
 * `JSON.parse` 会得到半个字。一份实现比两份各写各的要安全。
 *
 * `id:` 是**续推游标**（事件网关那边就是 offset）。客户端把它原样回传成
 * `Last-Event-ID` 就能接着读。没有 `id:` 的流不能续推，那里为 `null`。
 */
export interface SseFrame {
  event: string
  /** `id:` 行的值；没有则为 null */
  id: string | null
  data: unknown
  /** 到达时刻（毫秒）。面板用它算「首末间隔」——那才是真流式的证据 */
  at: number
}

/**
 * 解一帧。`id:` 按 SSE 规范是「影响它**之后**的事件」，服务端每帧都写 id 时，
 * 直接归到本帧更符合直觉（面板看到的就是「这条事件的 offset」）。
 */
export function parseSseFrame(
  raw: string,
): { event: string; id: string | null; data: unknown } | null {
  let event = 'message'
  let id: string | null = null
  const dataLines: string[] = []
  for (const line of raw.split('\n')) {
    if (line.startsWith('event:')) event = line.slice(6).trim()
    else if (line.startsWith('id:')) id = line.slice(3).trim()
    else if (line.startsWith('data:')) dataLines.push(line.slice(5).trimStart())
  }
  if (dataLines.length === 0) return null
  const text = dataLines.join('\n')
  try {
    return { event, id, data: JSON.parse(text) }
  } catch {
    return { event, id, data: text }
  }
}

export interface ReadEventStreamOptions {
  /** 每收到一帧就回调一次——**这就是「边收边处理」的落点** */
  onFrame?: (frame: SseFrame) => void
}

/**
 * 把响应体读成帧数组。读到流结束、或调用方 abort 时返回**已经收到的**帧。
 *
 * 中止不当错误：事件网关的流本来就不会自然结束（它是「一直盯着」的），
 * 掐断是正常操作。调用方用 `signal.aborted` 区分「我停了」与「服务端关了」。
 */
export async function readEventStream(
  body: ReadableStream<Uint8Array>,
  options: ReadEventStreamOptions = {},
): Promise<SseFrame[]> {
  const reader = body.getReader()
  const decoder = new TextDecoder()
  const frames: SseFrame[] = []
  let buffer = ''

  const accept = (raw: string) => {
    const parsed = parseSseFrame(raw)
    if (!parsed) return
    const frame: SseFrame = { ...parsed, at: Date.now() }
    frames.push(frame)
    options.onFrame?.(frame)
  }

  try {
    for (;;) {
      const { done, value } = await reader.read()
      if (done) break
      buffer += decoder.decode(value, { stream: true })
      let split = buffer.indexOf('\n\n')
      while (split >= 0) {
        accept(buffer.slice(0, split))
        buffer = buffer.slice(split + 2)
        split = buffer.indexOf('\n\n')
      }
    }
    // 收尾时 buffer 里可能还剩最后一帧（服务端末尾通常有空行，但不能假设）
    accept(buffer)
  } catch (error) {
    // abort 后 reader.read() 会抛 AbortError；已收到的帧不该被丢掉
    if ((error as Error)?.name !== 'AbortError') throw error
  }
  return frames
}
