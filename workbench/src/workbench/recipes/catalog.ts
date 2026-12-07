/**
 * 十三份使用方案（其中一份是叠加层）。
 *
 * 与能力面板的分工：面板回答「这个能力有没有、参数是什么」，这里回答
 * 「怎么把它们拼成一个能跑的东西、什么时候该这么拼」。
 *
 * 所有 `run` 都打真实端点（demo_server），不是回放录好的响应——页面上的
 * 数字必须是这一次调用产生的，否则「已验证」三个字就没有意义。
 *
 * 没有 `run` 的步骤一律写明 `blockedBy`。宁可让人看到「这一步现在跑不了」，
 * 也不要放一个假造的成功响应。
 *
 * `tutorial` / `tutorials` 把 17 章教程全量映射到方案上：教程讲「为什么」，
 * 方案讲「怎么点通」。一个方案横跨几章就写几条，不让人以为读完一章就够了。
 */
import { a2aApi } from '@/api/a2a'
import { appApi } from '@/api/app'
import { agentkitApi } from '@/api/agentkit'
import { authApi } from '@/api/auth'
import { chatApi } from '@/api/chat'
import { setToken } from '@/api/client'
import { connectorApi } from '@/api/connector'
import { contextApi } from '@/api/context'
import { eventsApi } from '@/api/events'
import { kernelApi } from '@/api/kernel'
import { knowledgeApi } from '@/api/knowledge'
import { libraryApi } from '@/api/library'
import { mcpApi } from '@/api/mcp'
import { memoryApi } from '@/api/memory'
import { middlewareApi } from '@/api/middleware'
import { modelApi } from '@/api/model'
import { pluginsApi } from '@/api/plugins'
import { policyApi } from '@/api/policy'
import { sandboxApi } from '@/api/sandbox'
import { sessionApi } from '@/api/session'
import { tasksApi } from '@/api/tasks'
import type { Recipe } from './types'

export const RECIPES: Recipe[] = [
  {
    id: 'recipe.minimal',
    no: '①',
    title: '最小可用对话',
    scenario:
      '我只想跑通一次「输入 → 模型 → 输出」，还不想碰 HTTP、鉴权、部署。先决定这次用谁的模型：自己的，还是 demo 的脚本。',
    chain: ['model config', 'kernel.create_app', 'kernel.AppContext', 'agentkit.Agent', 'model provider'],
    steps: [
      {
        id: 'model',
        label: '配置模型（可跳过）',
        what: '把 base_url / model / api_key 下发给 demo_server；之后的 /agent/run 走你的模型。不配则走 demo 脚本 provider。',
        because:
          '不配也能跑完，但看到的是脚本回显 ——「链路通了」和「我的模型通了」是两件事，这一步决定你验的是哪件。',
        optional: true,
        run: () => modelApi.getConfig(),
      },
      {
        id: 'factory',
        label: '建 app 实例',
        what: 'create_app 造出实例，走完 startup → shutdown，并附两条拒绝路径。',
        because: '没有实例就没有容器；而 preflight 会在启动前把依赖缺失一次性拦掉，不是等第一个请求才炸。',
        run: () => kernelApi.appFactory('recipe-minimal'),
      },
      {
        id: 'run',
        label: '跑一轮对话',
        what: '走一次完整的 Agent 循环：拼消息 → 调 provider → 收尾。',
        because: '跳过它，前面那些容器只是被创建过，没有任何东西证明链路是通的。',
        run: () => agentkitApi.run({ text: '用一句话说明你能做什么', maxSteps: 2 }),
      },
    ],
    tradeoff:
      '不装 fastapi 也能跑：嵌入式形态下 `App.router is None`，直接拿容器调 Agent。别为了「先跑起来」就上 HTTP——那会把鉴权、中间件、租户全拽进来，而这些问题此刻一个都不存在。',
    pitfalls: [
      '把「脚本 provider 回显成功」当成「模型接好了」：这两个结论差着一整个 HTTP 调用。配置条上写着 `scripted`，就是没接。',
      'startup 之前不要取容器：preflight 是逐项检查配置、ABI、依赖的，绕过它得到的错误会晚一个阶段才暴露。',
      '两个 app 不要共享 Agent 实例：容器互不可见是构造上的事实，共享实例等于把隔离偷偷拆掉。',
    ],
    features: [
      'model.runtime-config',
      'kernel.app-factory',
      'agentkit.agent-run',
      'kernel.instance-isolation',
      'cli.apex',
    ],
    tutorial: '02-first-agent.md',
    tutorials: ['01-bootstrap.md'],
  },

  {
    id: 'recipe.tool-approval',
    no: '②',
    title: '工具调用与审批中断',
    scenario: '模型要调用会改动外部状态的工具（写文件、发消息、改配置），必须先经人批准。',
    chain: ['@tool 装饰器', 'JSON Schema 校验', 'agentkit.Agent (ReAct)', 'checkpoint', 'approval'],
    steps: [
      {
        id: 'schema',
        label: '工具定义与参数校验',
        what: '从函数签名生成 JSON Schema，并把合法/非法参数各送一次。',
        because: '模型给的参数不能直接信；没有这一层，非法参数会一路跑到工具函数里变成异常。',
        run: () => agentkitApi.toolSchema('审计日志保留 90 天', 2),
      },
      {
        id: 'run',
        label: '带工具跑一轮',
        what: 'ReAct 循环里由模型决定调用工具，再把结果回灌给模型。',
        because: '跳过它只剩「工具定义得好不好」；真正的风险在循环里——工具被连调、参数被改写。',
        run: () => agentkitApi.run({ text: '把「审计日志保留 90 天」重复两遍', maxSteps: 3 }),
      },
      {
        id: 'interrupt',
        label: '中断 → 审批 → 恢复 → 再恢复被拒',
        what: '落检查点等批、带 fencing token 恢复执行，然后用同一个审批再恢复一次。',
        because: '这是整条链里唯一「不批准就不该发生」的一环；没有它，前面两步等于把危险工具直接交给模型。',
        // 看两个字段就够了：side_effects.commit_executions 必须是 1，
        // resume_again.rejected 必须是 true。只看到「能恢复」不算验证过。
        run: () => agentkitApi.resume({ approver: 'alice', target: 'prod.yaml' }),
      },
    ],
    tradeoff:
      '审批不要做成「工具里问一句」：那是在业务函数里阻塞，超时、重试、并发全都会咬人。正确做法是把中断落在检查点，恢复时用 fencing token 拒绝迟到的旧执行——状态在 SDK 里，决策在宿主。',
    pitfalls: [
      '恢复时忘了 fencing token：两个执行同时恢复，后写的会覆盖先写的，且日志上看不出谁赢了。',
      '把审批做成同步阻塞：审批人不在线，运行就永远挂着，占着会话和配额。',
    ],
    features: ['agentkit.tool-schema', 'agentkit.agent-run', 'agentkit.approval'],
    tutorial: '10-approval.md',
    tutorials: ['08-sessions.md'],
  },

  {
    id: 'recipe.rag-memory',
    no: '③',
    title: 'RAG + 记忆召回',
    scenario: '用户问到三个月前定下的合规要求，模型必须答得出那句原话，而不是编一个数字。',
    chain: ['modules.knowledge 切分/向量', 'knowledge 检索', 'agentkit.recall 原话召回', 'agentkit.Agent'],
    steps: [
      {
        id: 'ingest',
        label: '文档入库',
        what: '一篇纯文本按块切分、算向量、进库（同 doc_id 是整体替换）。',
        because: '不入库，后面检索永远是空的——你会看到 hits: [] 而不是报错，这恰恰是最难排查的失败。',
        run: () =>
          knowledgeApi.ingest({
            doc_id: 'recipe-compliance',
            title: '合规要求（演示）',
            text: '合规要求：审计日志保留 90 天，不能更短。日志需要包含操作人、时间、对象与结果。留存期满后按归档流程处理，不得直接删除。',
          }),
      },
      {
        id: 'search',
        label: '向量检索',
        what: '用问题去检索段落，看重排前后的顺序与分数。',
        because: '跳过它，召回层拿不到段落；模型只能靠历史里有没有恰好提过这句话——而那正是它最容易编造的地方。',
        run: () => knowledgeApi.search('审计日志要保留多久', 3),
      },
      {
        id: 'recall',
        label: '历史原话召回',
        what: '从早期历史里按 query 捞最相关的几条**原话**，拼成一条可插入的消息。',
        because: '检索解决「文档里有没有」，召回解决「我们当时怎么说的」。两件事的答案经常不一样，都要。',
        run: () => agentkitApi.recall({ query: '审计日志保留多久', top_k: 3 }),
      },
      {
        id: 'run',
        label: '带着上下文跑一轮',
        what: '把召回得到的原话拼进这一轮输入，再问一次模型。',
        because: '前三步只证明「材料取到了」；能不能答对，要看材料有没有真的进到模型眼前。',
        // 真的消费上一步的产物（而不是各跑各的）：勾掉「历史原话召回」再跑，
        // 这里的输入里就没有【历史片段】，输出会跟着变——这才是「组合」而不是「排队点击」。
        run: (ctx) => {
          const recall = ctx.out['recall'] as { message?: string | null } | undefined
          const prefix = recall?.message ? `${recall.message}\n\n` : ''
          return agentkitApi.run({ text: `${prefix}审计日志要保留多久？`, maxSteps: 2 })
        },
      },
    ],
    tradeoff:
      '摘要与召回别混成一条消息：摘要解决「放不下」，召回解决「压掉了但还要」。混在一起模型分不清哪句是原始约束、哪句是概括——而约束恰恰不能概括。',
    pitfalls: [
      '不截断超预算的段落：半句话比没有更糟，模型会把它当完整事实读。',
      '把召回结果塞在 user 消息尾部而不加前缀：模型会以为那是用户刚说的话，跟着一起复述。',
    ],
    features: [
      'knowledge.ingest',
      'knowledge.search',
      'knowledge.stats',
      'knowledge.parsers',
      'agentkit.recall',
      'agentkit.compress',
      'memory.recall',
      'memory.extract',
    ],
    tutorial: '07-knowledge.md',
  },

  {
    id: 'recipe.multi-agent',
    no: '④',
    title: '多 Agent 协作',
    scenario: '一个 Agent 干不完，或者需要跨进程/跨团队把能力拼起来。',
    chain: ['gateway.a2a 能力声明', 'JSON-RPC 任务', '任务状态机', 'modules.app 角色协作'],
    steps: [
      {
        id: 'card',
        label: '能力声明',
        what: '对端先读到本 Agent 的 card：会什么、接受什么输入。',
        because: '没有声明就只能靠约定；约定一变，两边同时坏且没人知道为什么。',
        run: () => a2aApi.card(),
      },
      {
        id: 'demo',
        label: '跑一条完整任务链',
        what: '提交任务 → 状态流转 → 拿到产物，返回每一步的快照。',
        because: '跳过它只剩一张名片；真正的坑在状态机——重复投递、乱序完成、对端超时。',
        run: () => a2aApi.demo({ scenario: 'complete' }),
      },
      {
        id: 'orchestrate',
        label: '编排：角色协作（app.group）',
        what: '两个 Agent 按角色轮流发言，每轮重建上下文，最多跑 max_turns 次。',
        because: '这一步决定「多 Agent」是协作还是互相甩锅；没有编排，A2A 只是两个进程在互相调函数。',
        // 可观测点：transcript 里角色必须交替，且第二位能看到第一位的发言。
        // 共享 messages 的实现会让第二个人看到「自己说过的话」，这里一眼就能看出来。
        run: () => appApi.orchestrate('把 SDK 的可观测性补齐', 4),
      },
    ],
    tradeoff:
      '别默认上 supervisor：动态调度每轮都要多一次模型决策，成本翻倍。角色固定、流程确定的场景用 group 或 module，把「谁来决策」从模型手里拿回来。',
    pitfalls: [
      '任务状态不幂等：同一 task_id 重投一次就多跑一遍，副作用翻倍。',
      '把编排者的 prompt 写成对下属的复述：越往上信息越失真，最好传结构化结果而不是自然语言总结。',
    ],
    features: ['gateway.a2a', 'modules.chat', 'modules.orchestration'],
    tutorial: '09-orchestration.md',
    tutorials: ['13-surfaces.md'],
  },

  {
    id: 'recipe.connector-events',
    no: '⑤',
    title: '消息进出与事件推送',
    scenario:
      '外部平台（飞书 / 企微 / 邮件）会把同一条消息投两次，对端挂了还会拖死你；同时前端要实时看到「处理到哪一步」。',
    chain: ['connector.receive', 'connector.deliver', '熔断三态', 'event.publish', 'event.subscribe'],
    steps: [
      {
        id: 'inbound',
        label: '收一条入站消息',
        what: '按通道 + 外部 id 收一条，返回 accepted 与去重表规模。',
        because: '先看正常路径长什么样；不看这一步，后面那个 duplicate 就没有对照物。',
        // id 带时间戳：固定 id 会让「第一次点」就显示 duplicate（上次点过的残留），
        // 那会把正常路径和幂等路径混成一件事。
        run: (ctx) => {
          const externalId = `msg-${Date.now()}`
          ctx.out.externalId = externalId
          return connectorApi.inbound({
            channel: 'echo',
            external_id: externalId,
            text: '磁盘满了',
          })
        },
      },
      {
        id: 'duplicate',
        label: '再投一次同一条',
        what: '同一个 external_id 再投一遍，返回 duplicate: true 和首次时间。',
        because:
          '连接器最重要的一条：Webhook 重试是常态。不亲手投这一次，你不会知道重复投递是**正常返回**而不是报错——很多实现把它做成异常，结果对方一直重试。',
        run: (ctx) =>
          connectorApi.inbound({
            channel: 'echo',
            external_id: String(ctx.out.externalId ?? 'msg-fallback'),
            text: '磁盘满了',
          }),
      },
      {
        id: 'send',
        label: '出站投递',
        what: '按通道发一条，拿到通道侧消息 id。',
        because: '只做入站的连接器在真实业务里不能用——你得能回。',
        run: () => connectorApi.send({ channel: 'echo', text: '已收到，正在处理' }),
      },
      {
        id: 'circuit',
        label: '把对端打挂，看熔断打开',
        what: '让内置通道必失败，连投四次——前三次 attempts 为 1，第四次变 0：请求根本没发出去。',
        because:
          '「失败」和「没发出去」是两种处置：前者该退避重试，后者该等或复位。混成一个 ok: false，调用方会一直重试一扇已经关上的门。',
        run: async () => {
          const results: unknown[] = []
          for (let i = 0; i < 4; i++) {
            results.push(await connectorApi.send({ channel: 'echo', text: 'x', fail: true }))
          }
          return results
        },
      },
      {
        id: 'reset',
        label: '复位熔断',
        what: '立即闭回去，不必等满 open_seconds。',
        because:
          '熔断是为了止损，不是惩罚运维。修好了还要干等 30 秒，排障时会被当成「代码没生效」。',
        run: () => connectorApi.reset('echo'),
      },
      {
        id: 'stream',
        label: '订阅事件流（真 SSE）',
        what: '先发一条 domain. 事件，再订阅 1.5 秒，看服务端边发生边推。',
        because: '连接器解决「消息进出」，事件流解决「过程可见」。缺后者，前端只能轮询。',
        run: async () => {
          const published = await eventsApi.publish({
            topic: 'domain.order',
            payload: { order_id: 'o-1' },
          })
          const frames = await eventsApi.subscribe({ topics: ['domain.order'], durationMs: 1500 })
          return { published, frames: frames.length, stats: await eventsApi.stats() }
        },
      },
    ],
    tradeoff:
      '别把两者合成一个「消息总线」：连接器管**外部平台的不可靠**（重试、去重、熔断），事件流管**内部状态的可见性**（谁订阅谁收到）。合在一起，一个慢订阅者就能把入站消息挤掉——而那正是最不能丢的那类数据。',
    pitfalls: [
      '事件发布要 event:publish、订阅要 event:subscribe——两个 scope 分开给；只给订阅的凭证发不出事件，而页面统一取证会把这个区别掩盖掉。',
      '用自己生成的 id 做幂等键：重试时 id 变了，去重形同虚设。必须是通道给的 external_id。',
      '把 attempts: 0 当通道故障：那是熔断挡住了，请求根本没发出去。该做的是等或 reset，不是重试。',
      '订阅时不带 lastEventId：断线重连从头收，重复处理一遍。事件流的续推靠显式游标。',
    ],
    features: [
      'connector.ingest',
      'connector.deliver',
      'event.publish',
      'event.subscribe',
      'event.stats',
      'event.ws',
      'kernel.scheduler',
      'agentkit.stream',
    ],
    tutorial: '13-surfaces.md',
    tutorials: ['11-schedule.md'],
  },

  {
    id: 'recipe.long-conversation',
    no: '⑥',
    title: '长对话：压缩 + 记忆召回',
    scenario: '对话越跑越长装不下窗口；同时有些事实（用户偏好、长期任务）必须跨会话记住。',
    chain: ['chat.turn', 'agentkit.compress', 'agentkit.recall', 'memory.put', 'memory.recall'],
    steps: [
      {
        id: 'session',
        label: '建会话并跑一轮',
        what: '建会话 → 追加用户消息 → 跑 Agent → 把最终答复落库。',
        because: '不先有历史，压缩就没有输入。注意用户那句**先**落库：模型挂了输入还在。',
        run: async () => {
          const conv = await chatApi.create('长对话演示')
          const turn = await chatApi.turn(conv.id, '帮我查一下磁盘为什么满')
          return { conversation: conv, turn }
        },
      },
      {
        id: 'compress',
        label: '压缩历史',
        what: '超过阈值时把老轮次摘要掉，保留最近若干轮原文。',
        because: '不压缩就只能硬截断，早期关键信息会整段消失。',
        run: () => agentkitApi.compress({ turns: 40, threshold: 20, keep_recent: 6 }),
      },
      {
        id: 'degrade',
        label: '让摘要失败，看降级',
        what: '摘要供应商失败时降级到截断，而不是把整段历史丢掉或直接报错。',
        because: '这是「压缩」和「截断」的分界：压缩失败必须仍能继续跑。',
        run: () => agentkitApi.compress({ turns: 40, threshold: 20, fail: true }),
      },
      {
        id: 'remember',
        label: '写一条长期记忆',
        what: '按 scope（用户 / 智能体 / 应用）写入一条事实。',
        because: '用户偏好不该每轮重述；它必须和会话历史分开存，否则会被压缩掉。',
        run: () =>
          memoryApi.put({
            scope_type: 'user',
            scope_id: 'u-1',
            kind: 'preference',
            key: 'color',
            value: '深色模式',
            text: '我习惯用深色模式',
          }),
      },
      {
        id: 'recall',
        label: '按需召回',
        what: '用当前问题召回相关事实；返回里的 semantic 说明是向量召回还是降级子串。',
        because: '每轮全量注入会撑爆窗口；按需召回才是长对话的正确姿势。',
        run: () => memoryApi.recall('user', 'u-1', '我喜欢什么配色', 5),
      },
      {
        id: 'items',
        label: '列出记住了什么',
        what: '把该主体下的记忆条目列出来，看 version 与 superseded 链。',
        because: '只写不查，等于不知道覆盖有没有生效；旧值进没进 superseded 链在这里能看到。',
        run: () => memoryApi.items('user', 'u-1', { limit: 10 }),
      },
    ],
    tradeoff:
      '压缩、检索注入、长期记忆是三层，别混：压缩解决「窗口装不下」，召回归「这轮需要哪几条」，记忆解决「跨会话的事实」。把记忆当历史拼进上下文，顺序和角色边界都会乱。',
    pitfalls: [
      '先截断再压缩：截断丢掉的原文再也摘要不出来，顺序不能反。',
      '召回不设 min_score：top_k 取满就返回，0 分段落也进上下文，白烧 token。',
      '把长期记忆当会话历史用：历史要顺序和角色边界，记忆只是事实。',
    ],
    features: ['agentkit.compress', 'agentkit.recall', 'memory.put', 'memory.recall', 'memory.items', 'modules.chat'],
    tutorial: '07-knowledge.md',
  },

  {
    id: 'recipe.sandbox',
    no: '⑦',
    title: '沙箱：管住工具在哪跑',
    scenario:
      '工具要执行用户给的命令，不能让它碰宿主进程；同时要知道「我要求的隔离」和「实际强制的隔离」差在哪。',
    chain: ['sandbox.capabilities', 'sandbox.probe', 'Limits'],
    steps: [
      {
        id: 'capabilities',
        label: '看每种沙箱真正强制了什么',
        what: '列出可用沙箱及其 capabilities——每项只报**真的强制了的**。',
        because:
          '「我配了内存上限」和「它真的生效」是两件事：macOS 上 memory_bytes 设不上，同一份代码在 Linux 上是 true。',
        run: () => sandboxApi.capabilities(),
      },
      {
        id: 'probe',
        label: '真跑一次',
        what: '在沙箱里执行一段代码，返回实际结果与耗时。',
        because: '能力列表是声明，probe 是证据；上线前必须在目标环境跑这一下。',
        run: () => sandboxApi.probe(),
      },
    ],
    tradeoff:
      '默认不注册任何沙箱，这是刻意的：让人显式选择，而不是以为「已经隔离了」。宿主进程直接跑工具最省事，也最危险。',
    pitfalls: [
      '把 capabilities 的 true 当「本机也 true」：同一份配置在不同 OS 上结果不同，上线前必须在目标机跑。',
      '把沙箱当「限制资源」用：它首先解决的是「在哪跑」（隔离），资源上限只是副产品。',
    ],
    features: ['sandbox.capabilities', 'sandbox.probe'],
    tutorial: '12-sandbox.md',
  },

  {
    id: 'recipe.tasks',
    no: '⑧',
    title: '后台任务：查、看、取消',
    scenario: '长任务不能在请求里同步等；要能列出来、点进去看状态、必要时取消。',
    chain: ['tasks.list', 'tasks.get', 'tasks.cancel'],
    steps: [
      {
        id: 'list',
        label: '列任务',
        what: '按状态 / 类型 / 分页查任务列表。',
        because: '没有列表就谈不上运维：出问题时第一句话是「有没有在跑的任务」。',
        run: () => tasksApi.list({ limit: 10 }),
      },
      {
        id: 'get',
        label: '看某一条的详情',
        what: '按 id 取单条，含 input / output / error / duration_ms。',
        because:
          '列表只给概要；排障要看的是 error 文本和耗时——「失败」和「跑了 40 秒才失败」是两种问题。',
        run: async () => {
          const page = await tasksApi.list({ limit: 1 })
          const first = Array.isArray(page) ? page[0] : page?.list?.[0]
          return first ? await tasksApi.get(first.id) : { note: '当前没有任务，先跑一个再回来' }
        },
      },
      {
        id: 'cancel',
        label: '取消它',
        what: '把任务置为取消，返回更新后的状态。',
        because:
          '取消不是「删掉记录」：记录要留着说明「谁在什么时候停的」，否则事后无法解释为什么没产出。',
        run: async () => {
          const page = await tasksApi.list({ limit: 1 })
          const first = Array.isArray(page) ? page[0] : page?.list?.[0]
          return first ? await tasksApi.cancel(first.id) : { note: '没有可取消的任务' }
        },
      },
    ],
    tradeoff:
      '别在请求里同步等长任务：一旦超时，客户端不知道任务是「没开始」还是「跑完了但响应丢了」。任务记录 + 轮询/订阅才是可恢复的做法。教程 11 章讲的是「怎么定时把任务拉起来」，这一页讲的是「拉起来之后怎么查」，两件事不要互相代替。',
    pitfalls: [
      '取消当成删除：记录没了，事后没人能解释那次为什么没产出。',
      '只按 id 查而不校验归属：别人拿到 id 就能看你的任务详情。',
    ],
    features: ['workbench.tasks-probe', 'auth.dev-token'],
  },

  {
    id: 'recipe.plugins',
    no: '⑨',
    title: '插件：装配、加载、拒绝',
    scenario: '把一组工具和模块打包成插件，按需加载；同时要能看清「加载失败」到底因为什么。',
    chain: ['plugins.list', 'plugins.load', 'ABI 校验'],
    steps: [
      {
        id: 'list',
        label: '看已加载的插件',
        what: '返回已加载插件的 manifest 与可用示例包名。',
        because: '先知道现在装了什么，才能判断后面那次 load 是「新装」还是「重复」。',
        run: () => pluginsApi.list(),
      },
      {
        id: 'load',
        label: '加载一个正常插件',
        what: '加载 demo_plugins.hello，返回它注册的工具与模块。',
        because: '加载不是 import 就完了：要登记 manifest、注册工具、检查依赖，最后给你一份报告。',
        run: () => pluginsApi.load('demo_plugins.hello'),
      },
      {
        id: 'reject',
        label: '加载一个 ABI 不兼容的',
        what: '加载 demo_plugins.too_new，看它被拒绝而不是被强行装进去。',
        because:
          '这是插件体系的关键防线：ABI 不匹配时装进去，会在运行到某条路径时才炸，而那时已经很难关联到「是那个插件」。',
        run: async () => {
          try {
            return await pluginsApi.load('demo_plugins.too_new')
          } catch (e) {
            return { rejected: String(e), note: '被拒绝是预期结果，不是故障' }
          }
        },
      },
    ],
    tradeoff:
      '插件不该自带一套权限模型：它声明 requires，由宿主的策略层决定给不给。插件自己判权限，等于每个插件都是一套独立的安全边界。',
    pitfalls: [
      'ABI 不匹配也硬装：错误会推迟到某次调用才暴露，那时已经没人记得装过什么。',
      '插件里写全局状态：一个进程里跑多个 app 时，插件就成了它们之间的后门。',
    ],
    features: ['plugins.list', 'plugins.load', 'cli.contract'],
    tutorial: '15-plugins.md',
  },

  {
    id: 'recipe.model-layer',
    no: '⑩',
    title: '模型层：调用、流式、配额、韧性',
    scenario: '模型调用要能被计量和限额；前端要能边收边显示；换供应商和抖动时还得有退路。',
    chain: ['model.invoke', 'model.stream (SSE)', 'model.quota', 'provider_for', 'resilience', '协议适配器'],
    steps: [
      {
        id: 'invoke',
        label: '非流式调用',
        what: '走 ModelGateway 调 smart 档，返回文本与用量。',
        because: '先看基准：路由、scope、配额、计量都在这条路径上判。',
        run: () => modelApi.invoke('smart', '用一句话说明你能做什么'),
      },
      {
        id: 'stream',
        label: '真 SSE 流式',
        what: '逐帧接收，返回全部帧；每帧是一段增量文本。',
        because:
          '不是「等全部生成完再按句切开」，而是真的边生成边推。分帧跨 chunk 时半个汉字的问题在这一层处理。',
        run: async () => {
          const frames = await modelApi.streamSse('smart', '把这句话分几次说完', { delayMs: 40 })
          return { frames: frames.length, first: frames[0], last: frames[frames.length - 1] }
        },
      },
      {
        id: 'quota',
        label: '看配额用量',
        what: '返回当前主体各档的已用量与上限。',
        because: '配额是「这次能不能调」的依据；不看它，被拒时你只会以为是模型挂了。',
        run: () => modelApi.quota(),
      },
      {
        id: 'denied',
        label: '调一个 scope 不够的档',
        what: 'premium 要求 model:premium，默认 token 没有——返回 403 而不是静默降级。',
        because:
          '静默降级到便宜档最坑：账单看起来正常，质量却莫名其妙掉了，而且没人知道发生过。',
        run: async () => {
          try {
            return await modelApi.invoke('premium', 'hi')
          } catch (e) {
            return { denied: String(e), note: '403 是预期结果，不是故障' }
          }
        },
      },
      {
        id: 'governed',
        label: '让 Agent 也走网关',
        what: 'provider_for 把网关包成 ModelProvider，Agent 的每轮调用同样计入账本。',
        because: '只验证 invoke 会漏掉一条路径：Agent 自己发起的模型调用不一定经过网关。',
        run: () => modelApi.governed('smart', '用一句话说明你能做什么'),
      },
      {
        id: 'resilience',
        label: '重试 / 降级 / 熔断',
        what: '让主档连坏两次，再调一次看退避重试与显式降级链，顺带读熔断器状态。',
        because: '「失败」和「自动换了一条路」是两种结果；不看 breakers 就分不清是哪一种。',
        run: async () => {
          await modelApi.setFlaky(2)
          return { tried: await modelApi.tryRoute('flaky'), state: await modelApi.resilience() }
        },
      },
      {
        id: 'adapters',
        label: '两个协议适配器的装配自检',
        what: '分别装配 OpenAI 兼容与 Anthropic 适配器，看必填字段与 capabilities。',
        because: '供应商协议不同步最容易在换模型时炸；这里能看出 Anthropic 必须给 max_tokens。',
        run: async () => ({
          openai: await modelApi.probeOpenAiCompat('gpt-4o-mini', 'https://api.openai.com/v1', 'openai'),
          anthropic: await modelApi.probeAnthropic(
            'claude-3-5-sonnet',
            'https://api.anthropic.com',
            'anthropic',
            1024,
          ),
        }),
      },
      {
        id: 'cache',
        label: '响应缓存开关对比',
        what: '同一请求关缓存 / 开缓存各跑一次，看命中与逐块回放。',
        because: '带工具、高温、多模态的请求永不缓存；不亲手对比，会把「缓存没生效」当成「没配置」。',
        run: async () => ({ off: await libraryApi.cache(false), on: await libraryApi.cache(true) }),
      },
    ],
    tradeoff:
      '网关只做准入（路由 / scope / 配额 / 计量），不做供应商适配：适配器负责把各家协议翻成同一个 ModelProvider，网关负责决定「这一次允不允许、算谁的账」。混在一起，换一家供应商就要动配额逻辑。',
    pitfalls: [
      '把配额账本放内存：重启清零、多副本各算一份，额度看起来永远用不完。',
      'scope 不够就静默降级：账单正常但质量掉了，且没人知道发生过。',
      '用 EventSource 收流：它不能带 Authorization 头，也没法显式控制 Last-Event-ID。',
    ],
    features: [
      'model.invoke',
      'model.stream',
      'model.sse',
      'model.quota',
      'model.provider',
      'model.resilience',
      'model.cache',
      'model.openai-compat',
      'model.anthropic',
      'auth.dev-token',
      'kernel.metering',
    ],
    tutorial: '04-models.md',
  },

  {
    id: 'recipe.mcp-replay',
    no: '⑪',
    title: '外部工具与回放：接进来、验得住',
    scenario:
      '工具不在我们进程里（别人的 MCP server），同时 CI 不能每次都打真模型——得能录一次、放回来，还要能看出工具调用顺序有没有变。',
    chain: ['MCP 握手', 'tools/list', 'tools/call', 'MCP 客户端', 'tape 重放', '工具调用序列对比'],
    steps: [
      {
        id: 'initialize',
        label: '协议握手',
        what: '协商协议版本，交换 capabilities 与 serverInfo。',
        because: '任何 MCP 客户端连上来的第一条消息；跳过它，后面工具清单对了也可能是碰巧。',
        run: () => mcpApi.initialize(),
      },
      {
        id: 'list',
        label: '看对端暴露了什么',
        what: '返回白名单内的工具清单，每项含扁平名、描述与 inputSchema。',
        because: '清单是「能调什么」的唯一依据；模型不该靠猜工具名。',
        run: () => mcpApi.listTools(),
      },
      {
        id: 'call',
        label: '调一个工具，并复现协议级拒绝',
        what: '正常调一次；再调一个不存在的工具，看 JSON-RPC -32602 而不是 HTTP 500。',
        because: '「工具跑挂了」（isError）和「这次调用本身不成立」（error 段）是两种处置，必须分开看。',
        run: async () => {
          const ok = await mcpApi.callTool('demo.echo', { text: 'ping' })
          let rejected: unknown
          try {
            rejected = await mcpApi.callTool('__no_such_tool__', {})
          } catch (e) {
            rejected = { rejected: String(e), note: '协议拒绝是预期结果，不是故障' }
          }
          return { ok, rejected }
        },
      },
      {
        id: 'client',
        label: '用 SDK 客户端连别人的 MCP server',
        what: '起一个内联 stdio server 当对端，握手 → list → call 全走一遍，返回对端真产出。',
        because: '服务端暴露工具和客户端连别人是两件事；只测前者，换到客户端侧还是会踩传输差异。',
        run: () => mcpApi.probeClient('ping from workbench'),
      },
      {
        id: 'replay',
        label: '录一次、放一次、故意 miss',
        what: '同一请求 record → play 逐 chunk 一致；换一条没录过的请求必须报 TAPE_MISS。',
        because: '回放一旦静默降级去打真模型，「确定性测试」就变成偶尔联网、偶尔结果不同。',
        run: () => agentkitApi.replay({ message: '回放探针', action: 'compare' }),
      },
      {
        id: 'sequence',
        label: '比工具调用序列',
        what: '同输入跑一遍（match），再跑一个多调了一步的场景（分歧定位到第几位）。',
        because: '模型换了版本但文本答案没变时，先变的是它调工具的顺序；只比最终文本看不出来。',
        run: async () => ({
          same: await agentkitApi.replaySequence({ scenario: 'same' }),
          extra: await agentkitApi.replaySequence({ scenario: 'extra' }),
        }),
      },
    ],
    tradeoff:
      '别把 MCP 工具和自己写的 @tool 混成一类：前者是跨进程、有传输失败与协议错误，后者在进程内、失败就是普通异常。统一成 ToolSpec 是为了给 Agent 看，不是为了抹掉这两类错误的区别。',
    pitfalls: [
      '把 tools/call 的 isError 当 HTTP 错误处理：那是工具自己返回的业务失败，协议层是成功的。',
      '回放允许静默打真模型：CI 会变成偶尔联网、偶尔结果不同，且没人能复现。',
      '用自己生成的请求 id 做 tape 键：同一请求每次哈希都变，回放永远 miss。',
    ],
    features: [
      'mcp.initialize',
      'mcp.tools.list',
      'mcp.tools.call',
      'mcp.client',
      'agentkit.replay',
      'agentkit.replay-sequence',
      'gateway.tool-bridge',
      'mcp.extensions',
    ],
    tutorial: '03-tools.md',
    tutorials: ['16-mcp-replay.md'],
  },

  {
    id: 'recipe.session-context',
    no: '⑫',
    title: '会话池与上下文预算',
    scenario:
      '长对话会同时撞上三个约束：会话对象要复用、上下文装不下要按预算裁、模型还得给出能校验的结构化结果。',
    chain: ['SessionPool 复用', '并发上限', 'ContextAssembler 预算', '结构化输出', '文档解析'],
    steps: [
      {
        id: 'borrow',
        label: '连借两次，看复用',
        what: '借一条、归还、再借一条，对比 session_id 与 created 计数。',
        because: '「池」和「每次新建」的区别全在这两个字段上；不对比就只是点了两次接口。',
        run: async () => ({ first: await sessionApi.borrow(), second: await sessionApi.borrow(), stats: await sessionApi.stats() }),
      },
      {
        id: 'burst',
        label: '并发借 4 条，看上限挡住',
        what: '池上限是 2，同时借 4 条：2 条成功、2 条等待超时。',
        because: '串行点击永远撞不到上限；只有并发才能证明「限流真的在这条路径上」。',
        run: () => sessionApi.burst(4, 300),
      },
      {
        id: 'assemble',
        label: '按预算组装一次上下文',
        what: '给一个小预算，看台账里每层是保留、裁剪还是整条丢弃。',
        because: '压缩解决「历史太长」，组装解决「这一轮谁进谁不进」；混在一起会丢掉不该丢的系统约束。',
        run: () => contextApi.assemble({ budget: 120, reserve_output: 30, turns: 40, memories: 6, knowledge: 6, tools: 3 }),
      },
      {
        id: 'structured',
        label: '结构化输出（三级降级）',
        what: '正常拿一份符合 JSON Schema 的结果，再让模型返回坏 JSON 看修复路径。',
        because: '光看「能返回 JSON」没用；关键是失败时带不带原文、说没说走了哪条兜底路径。',
        run: async () => ({ ok: await libraryApi.structured(false), bad: await libraryApi.structured(true) }),
      },
      {
        id: 'parse',
        label: '把文档解析成带定位的块',
        what: '解析一份 Markdown，再故意给一个不认识的扩展名看 unsupported_format。',
        because: '知识库的溯源依赖每块的 locator；解析器不报「不支持」，坏文档会静默变成空库。',
        run: async () => {
          const ok = await libraryApi.parse('guide.md')
          let rejected: unknown
          try {
            rejected = await libraryApi.parse('guide.unknown')
          } catch (e) {
            rejected = { rejected: String(e), note: '不支持的格式被拒是预期结果' }
          }
          return { ok, rejected }
        },
      },
    ],
    tradeoff:
      '会话池管的是「对象复用」，上下文预算管的是「这一轮装哪些字」，结构化输出管的是「答复能不能被程序消费」。三者都会改消息序列，但改的不是同一层，别用一个「上下文管理器」全包了。',
    pitfalls: [
      '把会话池上限当并发限流：它只挡借不到会话的那一次，不控制请求速率。',
      '组装时不留 reserve_output：输入把预算吃满，模型一个字都生成不出来。',
      '结构化输出失败就静默返回空对象：调用方拿到的是「看起来成功」的坏数据。',
    ],
    features: [
      'session.pool',
      'session.limits',
      'context.assemble',
      'agentkit.structured',
      'knowledge.parsers',
      'kernel.sqlite',
    ],
    tutorial: '08-sessions.md',
    tutorials: ['01-bootstrap.md'],
  },

  {
    id: 'recipe.overlay',
    no: '⑬',
    title: '叠加层：鉴权 / 限流 / 计量 / 策略',
    scenario: '①–⑫ 里任意一条要变成能对外服务的系统时，都要叠上这一层。',
    chain: ['auth 签发与校验', '十层中间件链', '统一响应封装', 'policy 判定', 'metering 计量'],
    overlay: true,
    steps: [
      {
        id: 'token',
        label: '签发并装上凭证',
        what: '拿一个带 scope 的 dev token，后续每一步都用它。',
        because: '没有凭证，后面的计量查不到人、策略判定只能按匿名处理——所有观测都会退化成「有人用过」。',
        run: async () => {
          const issued = await authApi.issueDevToken({
            sub: 'recipe-overlay',
            scopes: ['chat', 'event:subscribe'],
          })
          setToken(issued.access_token)
          return issued
        },
      },
      {
        id: 'chain',
        label: '看这条链真正装了哪几层',
        what: '返回十层的实际装配顺序与各自是否生效。',
        because: '「我加了限流」和「限流真的在这条路径上」是两件事；链是装配结果，不是配置文件的复述。',
        run: () => middlewareApi.chain(),
      },
      {
        id: 'unified',
        label: '统一响应封装',
        what: '业务返回值被包成 {code, message, data, trace_id}，并回带 trace 头。',
        because: '前端只认一种错误形状；不统一，每个接口的错误处理都要单独写一遍。',
        run: () => middlewareApi.unified(),
      },
      {
        id: 'policy',
        label: '策略判定',
        what: '三规则依次判：匿名 → scope → 租户归属。',
        because: '授权不是「有没有登录」，而是「这个主体能不能对这个租户的这个资源做这个动作」。',
        run: () => policyApi.check({ resource: 'chat', verb: 'read', resource_tenant: 'acme' }),
      },
      {
        id: 'usage',
        label: '计量汇总',
        what: '按主体汇总用量，看得到是哪一次调用花的。',
        because: '没有计量，配额只能靠猜；而配额一旦靠猜，限流就会变成「谁先来谁占满」。',
        run: () => authApi.usage(),
      },
    ],
    tradeoff:
      '这一层不要写进业务代码：限流、鉴权、计量都挂在中间件链上，业务函数只该看见「已通过」的请求。写进业务里，第二个入口出现时就会漏一份。',
    pitfalls: [
      '限流键用 token 而不是 sub：刷新一次凭证就换一个桶，等于没限。',
      '策略只判「登录没登录」：租户越权就是这么漏出去的——资源归属字段缺省时应当拒绝，而不是放过。',
    ],
    features: [
      'auth.dev-token',
      'auth.usage',
      'auth.whoami',
      'gateway.middleware-chain',
      'gateway.unified-response',
      'policy.check',
      'policy.tenant',
      'gateway.idempotency',
      'kernel.metrics',
      'kernel.audit',
      'kernel.rbac',
      'gateway.ratelimit',
      'gateway.tenant',
      'gateway.openapi',
      'kernel.observability',
    ],
    tutorial: '05-service.md',
    tutorials: ['06-identity.md', '14-metering.md', '17-launch.md'],
  },
]

export function recipeById(id: string): Recipe | undefined {
  return RECIPES.find((r) => r.id === id)
}
