/**
 * 长期记忆接口。打的是 `sdk/examples/demo_server`，走 `/demo` 代理。
 *
 * 记忆与知识库的关键差别体现在参数上：每条记忆都必须带 `scope_type` +
 * `scope_id`——它归属某个主体，不是全库共享的语料。同一个 `key` 在两个
 * `scope_id` 下是两条独立记录，面板上换个 id 就能看到。
 */
import { demoCall } from './demoClient'

export interface MemoryPutRequest {
  scope_type: string
  scope_id: string
  kind: string
  key: string
  value: unknown
  /** 供语义召回的句子；不给则只能精确取回 */
  text?: string | null
  /** 乐观锁：只在这条记忆当前版本等于它时才写 */
  expected_version?: number
}

export interface MemoryPutResult {
  scope_type: string
  scope_id: string
  kind: string
  key: string
  version: number
  updated_at: string
}

export interface MemoryItem {
  kind: string
  key: string
  value: unknown
  text: string | null
  version: number
  updated_at: string
}

export interface MemoryItemsResult {
  scope_type: string
  scope_id: string
  count: number
  items: MemoryItem[]
}

export interface MemoryHit {
  kind: string
  key: string
  value: unknown
  text: string | null
  score: number
}

export interface MemoryRecallResult {
  query: string
  /** 是否走了向量召回。false 表示降级成子串匹配 */
  semantic: boolean
  hits: MemoryHit[]
}

function post<T>(path: string, body: unknown): Promise<T> {
  return demoCall<T>(path, {
    method: 'POST',
    headers: { 'content-type': 'application/json' },
    body: JSON.stringify(body),
  })
}

function scopeQuery(scopeType: string, scopeId: string, extra?: Record<string, string>): string {
  const params = new URLSearchParams({ scope_type: scopeType, scope_id: scopeId, ...extra })
  return params.toString()
}

export interface ExtractFact {
  key: string
  value: string
  text?: string
  confidence?: number
  dedupe_key?: string
}

export interface SupersededValue {
  value: unknown
  text: string | null
  version: number
  at: string
  /** 旧值被哪一版取代：链是「谁取代了谁」，不是单纯时间序 */
  superseded_by: number
}

export interface ExtractedItem {
  key: string
  value: unknown
  version: number
  superseded: SupersededValue[]
}

export interface ExtractStats {
  runs: number
  written: number
  merged: number
  superseded: number
  /** 失败丢弃计数：这个数只会因为出错而增长，最该盯它 */
  dropped: number
  pending_turns: number
  via: string
  last_error: string
}

export interface ExtractResult {
  ok: boolean
  candidates: number
  written: string[]
  skipped: number
  superseded: number
  dropped: number
  via: string
  error: string
  stats: ExtractStats
  items: ExtractedItem[]
}

export interface ExtractState {
  stats: ExtractStats
  policy: {
    every_turns: number
    token_threshold: number
    kind: string
    max_history: number
  }
}

export interface ExtractRequest {
  turns: string[]
  /** demo 里由面板指定「模型抽到了什么」；真实宿主这一步是模型输出 */
  facts?: ExtractFact[]
  /** 让模型故意失败，演示「抽取挂了不拖垮主链路」 */
  fail?: boolean
  scope_type?: string
  scope_id?: string
}

export interface MemoryTtlResult {
  scope: { type: string; id: string }
  ttl_seconds: number
  expires_at: string | null
  visible_now: boolean
  items_before: number
  waited_seconds: number
  visible_after_expiry: boolean
  items_after_expiry: number
  purged: number
  items_after_purge: number
  note: string
}

export const memoryApi = {
  /** 写入或覆盖。同 scope+kind+key 再次调用是覆盖，version 会递增。 */
  put: (body: MemoryPutRequest) => post<MemoryPutResult>('/memory/put', body),

  /** 列出某个主体下的记忆，最近的在前。 */
  items: (scopeType: string, scopeId: string, opts?: { kind?: string; prefix?: string; limit?: number }) =>
    demoCall<MemoryItemsResult>(`/memory/items?${scopeQuery(scopeType, scopeId, {
      ...(opts?.kind ? { kind: opts.kind } : {}),
      ...(opts?.prefix ? { prefix: opts.prefix } : {}),
      ...(opts?.limit ? { limit: String(opts.limit) } : {}),
    })}`),

  /** 召回。`semantic` 字段会告诉你是向量召回还是降级子串。 */
  recall: (scopeType: string, scopeId: string, query: string, topK = 5, kind?: string) =>
    post<MemoryRecallResult>('/memory/recall', {
      scope_type: scopeType,
      scope_id: scopeId,
      query,
      top_k: topK,
      ...(kind ? { kind } : {}),
    }),

  /** 删除一条。scope 走 query——DELETE 带 body 在不少代理上会被丢。 */
  /** 记忆自动抽取（Q-18.1）：喂几轮对话，抽一次并立刻返回合并结果。 */
  extract: (body: ExtractRequest) => post<ExtractResult>('/memory/extract', body),

  /** 抽取器的计数与结构化档位。 */
  extractState: () => demoCall<ExtractState>('/memory/extract/state'),

  forget: (scopeType: string, scopeId: string, kind: string, key: string) =>
    demoCall<{ removed: boolean }>(`/memory/${encodeURIComponent(kind)}/${encodeURIComponent(key)}?${scopeQuery(scopeType, scopeId)}`, {
      method: 'DELETE',
    }),

  /**
   * 真跑 TTL：写入 → 立刻可见 → 过期不可见 → purge 才物理删。
   * 注意它**会真的等**（默认约 1.3 秒），所以面板上能看到时间差。
   */
  ttl: (ttl = 1) => post<MemoryTtlResult>('/memory/ttl', { ttl }),
}
