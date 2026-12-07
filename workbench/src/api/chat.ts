/**
 * 会话与消息接口。打 demo_server 的 `/chat/*`，走 `/demo` 代理。
 *
 * **这里没有 updateMessage / deleteMessage，不是漏写**：服务端就没有那个接口。
 * 消息是「当时模型看到了什么」的唯一证据，回放、序列对比、审计都以它为基准，
 * 可改就等于结论可被事后重写（见 `docs/实施/P3-Chat规格.md` 判断点 1）。
 *
 * 翻页用 `after_seq` 游标而不是 offset/page：并发写入时 offset 会重复上一页末尾
 * 或跳过一条，而聊天恰恰是「用户发消息的同时模型在回」的并发场景。
 */
import { demoCall } from './demoClient'

const JSON_HEADERS = { 'content-type': 'application/json' }

export interface ChatConversation {
  id: string
  tenant_id: string
  owner_id: string
  title: string
  created_at: string
  /** 当前最大消息序号，0 表示还没有消息 */
  seq: number
}

export interface ChatMessage {
  /** 会话内单调递增，由服务端分配 */
  seq: number
  role: string
  text: string
  /** 完整消息体（Message.to_dict()），能原样回灌给 Agent */
  payload: Record<string, unknown>
  created_at: string
}

export interface ChatPageReport {
  conversation: ChatConversation
  messages: ChatMessage[]
  /** 下一页的游标：直接传给 after_seq */
  next_after: number
  has_more: boolean
}

export interface ChatEventReport {
  /** user_appended / agent_event / assistant_appended / aborted */
  kind: string
  message?: ChatMessage
  agent_event?: { type: string; step: number; text: string }
  reason?: string
}

export interface ChatTurnReport {
  conversation_id: string
  events: ChatEventReport[]
  page: ChatPageReport
  note: string
}

export interface ChatConversationList {
  count: number
  conversations: ChatConversation[]
  note: string
}

export const chatApi = {
  /** 列我自己的会话（租户与主体都得匹配；别人问一律「不存在」）。 */
  conversations() {
    return demoCall<ChatConversationList>('/chat/conversations')
  },

  create(title = '') {
    return demoCall<ChatConversation>('/chat/conversations', {
      method: 'POST',
      headers: JSON_HEADERS,
      body: JSON.stringify({ title }),
    })
  },

  /** 按游标翻页。`afterSeq` 传上一页的 `next_after`，不传就是从头。 */
  messages(conversationId: string, afterSeq = 0, limit = 20) {
    const query = `after_seq=${afterSeq}&limit=${limit}`
    return demoCall<ChatPageReport>(
      `/chat/conversations/${encodeURIComponent(conversationId)}/messages?${query}`,
    )
  },

  /**
   * 一轮对话：追加用户消息 → 跑 Agent → 落库最终答复。
   *
   * 用户那句**先**落库：模型挂了、网断了，用户输入仍然在。答复只在流完整跑完时落，
   * 半截答复进历史会污染下一轮上下文。
   */
  turn(conversationId: string, text: string) {
    return demoCall<ChatTurnReport>(
      `/chat/conversations/${encodeURIComponent(conversationId)}/turn`,
      {
        method: 'POST',
        headers: JSON_HEADERS,
        body: JSON.stringify({ text }),
      },
    )
  },
}
