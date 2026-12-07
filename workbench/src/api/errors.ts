/**
 * 错误体解析与认证失败处置 —— 试验台两条请求通道共用。
 *
 * 为什么单独一个文件：试验台有两条通道（`client.ts` 的 `/api`、`demoClient.ts` 的
 * `/demo`），后端错误体又有三种形状：
 *
 *   - `{error: {code, message}}`   demo_server 老端点
 *   - `{detail: {code}}`           FastAPI 风格
 *   - `{code, message, data}`      统一响应中间件（code 在顶层）
 *
 * 这段逻辑原先在两条通道里**各写一遍**，后果是「改了一条、另一条不知道」：面板真实
 * 点击时，demo 通道仍打印 `HTTP 401 invalid_token: invalid_token: 签名不匹配` ——
 * 业务码重复两次、且不告诉人该做什么。所以提取只在这里做一份。
 */

/** 认证类失败码。命中它们说明本地 token 不再被接受：换个值才有意义，重试原值没有。 */
export const AUTH_FAILURE_CODES = new Set(['invalid_token', 'missing_credential', 'token_expired'])

export interface ParsedError {
  /** 业务错误码；后端没给时为空串 */
  code: string
  /** 后端原文；没有时为空串 */
  message: string
}

/**
 * 后端常把 code 也写进 message（`invalid_token: JWT 应为三段`）。再拼一次就成了
 * `invalid_token: invalid_token: ...` —— 面板上看着像框架 bug 的就是这个。
 */
function dedupeCode(code: string, message: string): ParsedError {
  const prefix = `${code}: `
  if (code && message.startsWith(prefix)) {
    return { code, message: message.slice(prefix.length) }
  }
  return { code, message }
}

export function parseErrorPayload(payload: unknown): ParsedError {
  if (!payload || typeof payload !== 'object') {
    // 非 JSON 响应（代理错误页之类）把原文当 message，别吞掉
    return { code: '', message: typeof payload === 'string' ? payload : '' }
  }
  const record = payload as Record<string, any>

  for (const wrapper of [record.error, record.detail]) {
    if (wrapper && typeof wrapper === 'object') {
      const code = typeof wrapper.code === 'string' ? wrapper.code : ''
      const message = typeof wrapper.message === 'string' ? wrapper.message : ''
      if (code || message) return dedupeCode(code, message)
    }
  }

  const code =
    typeof record.code === 'string'
      ? record.code
      : typeof record.error_code === 'string'
        ? record.error_code
        : ''
  const message = typeof record.message === 'string' ? record.message : ''
  return dedupeCode(code, message)
}

export function isAuthFailure(status: number, code: string): boolean {
  return status === 401 && AUTH_FAILURE_CODES.has(code)
}

/**
 * 认证失败的统一文案：只说「签名不匹配」不可执行，必须指出下一步是去哪个面板。
 *
 * 不带业务码前缀——调用方用 `formatHttpError` 拼码，这里再拼一次就重复了。
 */
export function authFailureHint(): string {
  return (
    '本地令牌已失效（demo 重启会更换签名密钥）。' + '点右上角「退出」，回到登录页重新签发即可'
  )
}

/**
 * 把状态码与解析结果拼成给人看的错误文本。
 *
 * 保留 `HTTP <status>` 前缀：面板的 `extractErrorCode` 会从文本里回抠状态码，
 * 去掉它会让「没有业务码的失败」在界面上显示成空。
 */
export function formatHttpError(status: number, parsed: ParsedError): string {
  const detail = [parsed.code, parsed.message].filter(Boolean).join(': ')
  return `HTTP ${status} ${detail}`.trim()
}
