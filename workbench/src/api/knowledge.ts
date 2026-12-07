/**
 * 知识库接口。打的是 `sdk/examples/demo_server`，走 `/demo` 代理。
 *
 * 切分与重排策略都是**按请求传参**的：面板上改一下就能对比三套策略的差异，
 * 不需要重建索引（KnowledgeBase 只持有存储引用，策略是每次现建的）。
 */
import { demoCall } from './demoClient'

export interface IngestRequest {
  doc_id: string
  title?: string
  text: string
  chunker?: string
  max_chars?: number
  overlap?: number
}

export interface IngestResult {
  doc_id: string
  chunks: number
  dimension: number
  chunker: string
}

export interface KnowledgeHit {
  chunk_id: string
  doc_id: string
  index: number
  title: string
  heading: string | null
  text: string
  score: number
  vector_score: number | null
  rerank_score: number | null
}

export interface SearchResult {
  query: string
  reranker: string
  hits: KnowledgeHit[]
}

export interface DocSummaryDto {
  doc_id: string
  title: string
  chunks: number
}

export interface KnowledgeStats {
  documents: number
  chunks: number
  vectors: number
  consistent: boolean
  dimension: number | null
  embedding_model: string
  chunker: string
  reranker: string
  docs: DocSummaryDto[]
}

function post<T>(path: string, body: unknown): Promise<T> {
  return demoCall<T>(path, {
    method: 'POST',
    headers: { 'content-type': 'application/json' },
    body: JSON.stringify(body),
  })
}

export interface EmbeddingProbe {
  case: string
  ok: boolean
  error: string | null
}

export interface EmbeddingResult {
  texts: string[]
  hashing: {
    impl: string
    dim: number
    is_semantic: boolean
    pairs: { left: string; right: string; cosine: number }[]
  }
  openai_compat: {
    impl: string
    is_semantic: boolean
    note: string
    probes: EmbeddingProbe[]
  }
}

export interface HybridChannelRank {
  id: string
  score?: number
  cosine?: number
}

export interface HybridResult {
  query: string
  keyword_channel: { size: number; rank: { id: string; score: number }[] }
  vector_channel: { rank: { id: string; cosine: number }[] }
  fused: { id: string; rrf: number; text: string }[]
  order_changed: boolean
  note: string
}

export const knowledgeApi = {
  /** 入库一篇纯文本。同 doc_id 是整体替换，不是追加。 */
  ingest: (body: IngestRequest) => post<IngestResult>('/knowledge/ingest', body),

  /** 检索。`reranker` 可传 keyword / none，用来对比重排效果。 */
  search: (query: string, topK = 3, reranker = 'keyword') =>
    post<SearchResult>('/knowledge/search', { query, top_k: topK, reranker }),

  /** 库概况：文档数、块数、向量数、是否一致。 */
  stats: () => demoCall<KnowledgeStats>('/knowledge/stats'),

  /**
   * 两种 embedding 的可观测差异。**余弦为 0 就是重点**：零依赖实现是词面级的，
   * 「模型网关」与「model gateway」在它眼里毫不相干。
   */
  embedding: (texts?: string[]) =>
    post<EmbeddingResult>('/knowledge/embedding', texts ? { texts } : {}),

  /** 两路召回 + RRF 融合。返回两路各自的名次，便于看融合到底改变了什么。 */
  hybrid: (query: string, docs?: string[]) =>
    post<HybridResult>('/knowledge/hybrid', { query, ...(docs ? { docs } : {}) }),
}
