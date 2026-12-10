/**
 * G-COVER 门禁：36 项能力逐项可定位，且有任务或「不做」声明。
 *
 * 为什么需要这么一个脚本：能力矩阵写在实施方案 §9 里，manifest 写在 features/ 下，
 * 两者一旦脱钩，症状是「文档说支持、实际没有」或「实现了但清单里查不到」。前者最要命
 * ——集成方按清单排期，读到一条不存在的支持，会在联调最后一天才发现。
 *
 * 所以这里做**双向**校验：
 *
 * 1. 矩阵 → 实现：每一项都要有定位（feature 或源码路径），且状态与声明一致；
 * 2. 实现 → 矩阵：`features/` 下每一份 manifest 都要被某一行引用，或者在 EXTRA 里
 *    带理由登记——新加能力却不更新清单，同样是一种漂移。
 *
 * 校验结果不落盘成第二份清单：能力状态以 `sdk/docs/README.md` 与 `api/*.md`
 * （由 gen-docs.mjs 从同一批 features 生成）为唯一对外口径，这里只守矩阵与源码的一致性。
 *
 * 用法：
 *   node scripts/coverage.mjs          # 校验
 *   node scripts/coverage.mjs --check  # 同上（CI 用，保留参数兼容）
 *
 * 关于「36 项」这个数字：按实施方案 §9 逐条数下来，加上后来补齐的接入层能力
 * （限流 / 多租户 / OpenAPI / WebSocket / 容器与 microVM 沙箱 / 四个运行时子包 /
 * 重放 C 层）共 **44** 项——A2A 在 §9.1 的「已覆盖」和 §9.2 的「已排任务」里
 * 各出现一次，去重后计入一次。这里以逐条清单为准，
 * 并在输出里如实报 37，而不是为了对上文档把某项藏起来。
 */

import { existsSync, readdirSync, readFileSync } from 'node:fs'
import { join, resolve } from 'node:path'
import { fileURLToPath } from 'node:url'
import yaml from 'js-yaml'

const SDK_ROOT = resolve(fileURLToPath(new URL('.', import.meta.url)), '../..')
const FEATURES_DIR = join(SDK_ROOT, 'workbench', 'features')
const SRC_DIR = join(SDK_ROOT, 'apexpilot-framework', 'src', 'apexpilot')
/**
 * 能力矩阵：与实施方案 §9 逐条对应。
 *
 * kind 的三种取值决定了「什么算定位到了」：
 *
 * - `feature`     有 manifest，且状态是可用/灰度/开发中（有测试、能跑）
 * - `planned`     有 manifest 但状态是 planned/wip；`features` 为空表示连 manifest
 *                 都还没有（如实标「未排」，不假装配一个占位）
 * - `code`        框架级能力，没有 HTTP 端点，靠源码路径定位
 *
 * 一项可以同时给 features 与 code：比如「模型」既有面板也要指到 adapters。
 */
export const MATRIX = [
  // ---------------------------------------------------------------- 接入层与运行时补齐
  // 这七项都是**框架级**能力：对外没有独立的 HTTP 面板，因此按 kind=code 用源码路径
  // 定位。不给它们编一个面板，是因为「面板能点」与「能力真的在」是两件事——
  // 前者会被演示得很好，后者才是集成方依赖的东西。
  {
    id: 'ratelimit',
    name: '限流接入层',
    section: '9.1',
    kind: 'code',
    code: ['gateway/ratelimit'],
    note: '令牌桶 + 分路由规则 + 可替换 BucketStore；键取 sub 不取 token',
  },
  {
    id: 'tenant',
    name: '多租户接入层',
    section: '9.1',
    kind: 'code',
    code: ['gateway/tenant'],
    note: '凭证 > 头 > 域名 > 默认；头不能覆盖凭证；未知租户不回退默认',
  },
  {
    id: 'openapi',
    name: 'OpenAPI 生成与注册表',
    section: '9.1',
    kind: 'code',
    code: ['gateway/openapi'],
    note: '注册 → 生成 → 查询/管理四条端点；漂移双向可查，文档不指向不存在的端点',
  },
  {
    id: 'websocket',
    name: 'WebSocket 接入',
    section: '9.1',
    kind: 'code',
    code: ['adapters/http/websocket.py'],
    note: '零依赖 ASGI 通道 + 帧编解码 + FrameReader 裸 socket 桥；不自动 accept',
  },
  {
    id: 'sandbox-backends',
    name: '容器 / microVM 沙箱',
    section: '9.1',
    kind: 'code',
    code: ['agentkit/sandbox'],
    note: '使用方显式选择，默认不注册；capabilities 只报真的强制了的项',
  },
  {
    id: 'agentkit-subpackages',
    name: '运行时子包（prompt / state / graph / memory）',
    section: '9.1',
    kind: 'code',
    code: [
      'agentkit/prompt.py',
      'agentkit/state.py',
      'agentkit/graph.py',
      'agentkit/memory.py',
    ],
    note: '从 agent/engine 抽出；合并语义、窗口截断规则、变量替换各有独立契约',
  },
  {
    id: 'replay-c',
    name: '重放 C 层（重跑一致性）',
    section: '9.1',
    kind: 'code',
    code: ['agentkit/replay/consistency.py'],
    note: '先定「同结果」口径（忽略项/归一化/浮点容差）再逐字段比对；缺节点/多节点都算不一致',
  },
  // ---------------------------------------------------------------- §9.1 已覆盖
  {
    id: 'auth',
    name: '认证网关',
    section: '9.1',
    kind: 'feature',
    features: ['auth.dev-token', 'auth.whoami', 'auth.usage'],
    note: '唯一入口 authenticate()；限流键取 sub 不取 token',
  },
  {
    id: 'knowledge',
    name: '知识库',
    section: '9.1',
    kind: 'feature',
    features: ['knowledge.ingest', 'knowledge.search', 'knowledge.stats'],
    code: ['modules/knowledge'],
    note: '切分 / 向量 / 重排三段可替换，零依赖实现可跑',
  },

  {
    id: 'memory',
    name: '记忆',
    section: '9.1',
    kind: 'feature',
    features: ['memory.put', 'memory.items', 'memory.recall'],
    code: ['modules/memory'],
    note: '显式写入 + 精确/语义两条召回；用 MemoryScope 而非独立 tenant_id',
  },
  {
    id: 'engine',
    name: '执行链',
    section: '9.1',
    kind: 'code',
    code: ['agentkit/engine'],
    note: '节点执行、分支、中断恢复；G-SDK-5 门禁守在 tests/test_gate_g_sdk_5.py',
  },
  {
    id: 'a2a',
    name: 'A2A（智能体间协议）',
    section: '9.1',
    kind: 'feature',
    features: ['gateway.a2a'],
    code: ['gateway/a2a'],
    note: '服务端三方法 + 六态状态机；客户端三方法 + 六态消费 + InProcessTransport；不做 message:stream 的 SSE 与推送',
  },
  {
    id: 'tool',
    name: '工具',
    section: '9.1',
    kind: 'code',
    features: ['agentkit.tool-schema'],
    code: ['agentkit/tool.py'],
    note: '实现已可用（@tool 生成 Schema 并校验、命名空间隔离、同 id 拒绝）；试验台面板仍标 planned',
  },
  {
    id: 'plugin',
    name: '插件',
    section: '9.1',
    kind: 'feature',
    features: ['plugins.list', 'plugins.load'],
    code: ['kernel/plugin.py'],
    note: '预检七步 + 事务式装配 + 快照回滚，拒载时零残留',
  },
  {
    id: 'prompt',
    name: '提示词',
    section: '9.1',
    kind: 'code',
    code: ['agentkit/message.py'],
    note: '只提供消息构造（role/content/多模态块），不提供模板库——模板是宿主的内容资产',
  },

  {
    id: 'mcp',
    name: 'MCP',
    section: '9.1',
    kind: 'feature',
    features: ['mcp.initialize', 'mcp.tools.list', 'mcp.tools.call', 'mcp.client'],
    code: ['gateway/mcp', 'agentkit/mcp'],
    note: '服务端三传输 + 客户端三传输，两侧各共用一份协议核心；暴露面由 manifest 白名单控制（Q-11）',
  },
  {
    id: 'chat',
    name: '对话',
    section: '9.1',
    kind: 'feature',
    features: ['modules.chat', 'kernel.chat'],
    code: ['kernel/chat.py', 'modules/chat'],
    note: '只追加 + seq 游标翻页 + tenant/owner 隔离；不做编辑、SSE 编码、跨会话检索',
  },
  {
    id: 'session',
    name: '会话',
    section: '9.1',
    kind: 'feature',
    features: ['session.pool', 'session.limits'],
    code: ['adapters/session.py'],
    note: '上限 + 等待超时 + 空闲回收 + 异常丢弃（坏会话不放回池）',
  },
  {
    id: 'workflow',
    name: '工作流',
    section: '9.1',
    kind: 'code',
    code: ['agentkit/engine', 'kernel/graph.py'],
    note: '与「执行链」同一套图执行器；workflow 是它的业务叫法',
  },
  {
    id: 'model',
    name: '模型',
    section: '9.1',
    kind: 'feature',
    features: [
      'model.invoke',
      'model.stream',
      'model.sse',
      'model.openai-compat',
      'model.anthropic',
    ],
    code: ['agentkit/model.py', 'providers/openai_compat.py', 'providers/anthropic.py'],
    note: 'provider 协议 + 流式；真 SSE 由 adapters/http 分块送出；内置两个协议适配器（各为一个协议族，零依赖，供应商仍由宿主定）',
  },
  {
    id: 'connector',
    name: '连接器',
    section: '9.1',
    kind: 'feature',
    features: ['connector.deliver', 'connector.ingest'],
    code: ['modules/connector'],
    note: '公共消息模型只留 6 字段；入站幂等 + 出站三态熔断',
  },
  {
    id: 'policy',
    name: '权限',
    section: '9.1',
    kind: 'feature',
    features: ['policy.check', 'policy.tenant'],
    code: ['kernel/policy_rules.py'],
    note: '六条内置规则 + Q-12 的 R6/R7/R8；缺归属字段时拒绝而不是放过',
  },



  {
    id: 'context',
    name: '上下文工程',
    section: '9.1',
    kind: 'feature',
    features: ['agentkit.compress', 'agentkit.recall'],
    code: ['agentkit/compress.py', 'agentkit/recall.py'],
    note: '摘要压缩 + 检索式注入，两者可叠用；失败一律降级',
  },
  {
    id: 'replay-event',
    name: '重放（事件级）',
    section: '9.1',
    kind: 'code',
    code: ['agentkit/stream'],
    note: '事件级重放：订阅可从 offset 续推（Last-Event-ID）',
  },
  {
    id: 'sandbox',
    name: '沙箱',
    section: '9.1',
    kind: 'feature',
    features: ['sandbox.capabilities', 'sandbox.probe'],
    code: ['agentkit/sandbox'],
    note: 'Enforced 逐项报告实际防住了什么；Docker / microVM 由宿主注入',
  },

  // ---------------------------------------------------------------- §9.2 已排任务
  {
    id: 'schedule',
    name: '定时任务',
    section: '9.2',
    kind: 'code',
    code: ['kernel/scheduler.py', 'modules/schedule'],
    note: 'cron 计算 + 到点触发；持久化由宿主注入',
  },
  {
    id: 'logging',
    name: '日志',
    section: '9.2',
    kind: 'code',
    code: ['kernel/logging.py', 'kernel/trace.py'],
    note: '结构化日志 + trace id 注入；库代码禁止 print（ruff T20）',
  },
  {
    id: 'multi-agent',
    name: '多智能体',
    section: '9.2',
    kind: 'code',
    code: ['modules/app'],
    note: '四种编排：group / planner / supervisor / module',
  },
  {
    id: 'tool-bridge',
    name: '接口转工具',
    section: '9.2',
    kind: 'code',
    code: ['gateway/tool_bridge'],
    note: '把 HTTP 接口描述成工具；凭证走 CredentialProvider，不进消息体',
  },
  {
    id: 'metering',
    name: '消费 / 计量',
    section: '9.2',
    kind: 'code',
    code: ['kernel/metering'],
    note: '聚合 + 配额预判 + 明细留存；落库失败只累加 dropped，不拖垮业务',
  },
  {
    id: 'approval',
    name: '审批',
    section: '9.2',
    kind: 'code',
    features: ['agentkit.approval-policy'],
    code: ['agentkit/approval'],
    note: '一套 5 态状态机 + 策略字段（Q-08b），A2A 与本地共用',
  },

  // ---------------------------------------------------------------- §9.3 仍需明确
  {
    id: 'agent',
    name: '智能体',
    section: '9.3',
    kind: 'feature',
    features: ['agentkit.agent-run'],
    code: ['agentkit/agent.py'],
    note: '边界：agent 是执行单元，modules/app 是编排单元；两者不合并',
  },
  {
    id: 'model-gateway',
    name: '模型网关',
    section: '9.3',
    kind: 'feature',
    features: [
      'model.provider',
      'model.quota',
      'model.resilience',
      'model.explicit-chain',
      'model.quota-standalone',
    ],
    code: ['gateway/model'],
    note: '按调用方路由 + 配额（两档同时生效）+ 韧性（重试/显式降级/按 provider 熔断，默认全关）；provider_for 把 agent 也纳入准入；候选序列可由调用方按请求给定（ainvoke_over / astream_over），准入与结算也可脱离网关单独调用（check_quota / record_usage）',
  },
  {
    id: 'event-gateway',
    name: '事件网关',
    section: '9.3',
    kind: 'feature',
    features: ['event.publish', 'event.subscribe', 'event.stats', 'event.ws'],
    code: ['gateway/event'],
    note: 'SSE + WS 两条传输共用同一套 seq 空间与补课循环（Q-16 修订 Q-13 的 SSE-only）；背压按 Event.kind 优先、主题前缀兜底（观测丢最旧 / 领域断开，两套规则不投票）；死信可显式重投（有上限，不自动重试）',
  },
  {
    id: 'third-party-bridge',
    name: '第三方 bridge',
    section: '9.3',
    kind: 'feature',
    features: ['connector.ingest'],
    code: ['modules/connector'],
    note: '已并入 connectors，不另立一套；manifest 里显式声明「通用消息模型」',
  },
  {
    id: 'replay-exec',
    name: '重放（执行级）',
    section: '9.3',
    kind: 'feature',
    features: ['agentkit.replay', 'agentkit.replay-sequence'],
    code: ['agentkit/replay'],
    note: 'B 层（模型响应 tape）+ A 层（工具调用序列对比）已交付；C 层 checkpoint 重跑一致性未做',
  },

  // ---------------------------------------------------------------- §9.4 建议不做


  // ---------------------------------------------------------------- 能力上收（Q-15~Q-27，2026-12）
  {
    id: 'metrics',
    name: '指标聚合与埋点钩子',
    section: 'Q15-27',
    kind: 'feature',
    features: ['kernel.metrics'],
    code: ['kernel/metrics.py'],
    note: '11 个标准名；未设钩子零开销；标签基数上限 20→other；不做 exporter',
  },
  {
    id: 'audit',
    name: '审计事件契约',
    section: 'Q15-27',
    kind: 'feature',
    features: ['kernel.audit'],
    code: ['kernel/audit.py'],
    note: '十个必发触发点；敏感键丢弃不脱敏；存储与保留期留宿主',
  },
  {
    id: 'rbac',
    name: '细粒度权限（RBAC / ABAC）',
    section: 'Q15-27',
    kind: 'feature',
    features: ['kernel.rbac'],
    code: ['kernel/rbac.py'],
    note: '角色单链继承 + ABAC 条件；三态判定；fail-closed 且与"没权限"可区分；不做 DSL 与管理 UI',
  },
  {
    id: 'memory-extract',
    name: '记忆自动抽取',
    section: 'Q15-27',
    kind: 'feature',
    features: ['memory.extract'],
    code: ['modules/memory/extractor.py'],
    note: '走 Q-20 结构化输出；按 dedupe_key 幂等合并；旧值进 superseded 链不物理删；失败只累加 dropped（不阻塞主链路）',
  },

  {
    id: 'knowledge-parse',
    name: '知识库文档解析',
    section: 'Q15-27',
    kind: 'feature',
    features: ['knowledge.parsers'],
    code: ['modules/knowledge/parsers.py'],
    note: '四个内置解析器 + 注册表（宿主可注册 OCR/表格）；必须带 locator（页/段/行）；缺 extras 报 parser_unavailable 而不是静默返回空',
  },

  {
    id: 'context-assemble',
    name: '上下文组装（预算与优先级）',
    section: 'Q15-27',
    kind: 'feature',
    features: ['context.assemble'],
    code: ['agentkit/context.py'],
    note: 'P0 不可丢（超了报 context_overflow）、P1 工具按 rank 裁但保持原序、P2 整条丢、P3 按时间丢最旧且不留孤儿 tool 消息；build() 是同步纯函数，两次结果字节级一致',
  },

  {
    id: 'a2a-client',
    name: 'A2A 客户端（六态消费）',
    section: 'Q15-27',
    kind: 'code',
    code: ['gateway/a2a/client.py'],
    note: 'message/send · tasks/get · tasks/cancel + 六态消费（input-required 是协议的一部分，不是错误）+ InProcessTransport 同进程对接；不做 Push Notification；message/stream 在传输无真流时显式轮询降级',
  },

  {
    id: 'mcp-extensions',
    name: 'MCP 扩展面（resources / prompts / sampling / 分页）',
    section: 'Q15-27',
    kind: 'code',
    code: ['agentkit/mcp/client.py'],
    note: 'nextCursor 翻页（游标回环直接报错）+ 工具快照与 refresh()；resources/prompts 在能力未声明时本地先拒；sampling 是反向请求，按「有 method」判别而不是「有没有 id」',
  },

  {
    id: 'run-cancel',
    name: '执行取消（协作式 / 跨进程 / 幂等）',
    section: 'Q15-27',
    kind: 'code',
    code: ['agentkit/engine/runcontrol.py', 'agentkit/engine/runner.py'],
    note: '三处协作点（节点边界 / 节点内 check_cancelled / 结束前）+ deadline 转取消；查的是 store 不是快照（跨进程）；返回最后落盘的检查点，不留半个节点；run.cancel 审计失败不阻断取消',
  },

  {
    id: 'sandbox-probe',
    name: '沙箱可用性探测与安全基线',
    section: 'Q15-27',
    kind: 'code',
    code: ['agentkit/sandbox/registry.py', 'agentkit/sandbox/docker.py', 'agentkit/sandbox/microvm.py'],
    note: 'probe 收敛成 SandboxProbe（不抛异常）+ 候选后端探测不注册；docker 固定基线 cap-drop ALL + no-new-privileges + network none + read-only；capabilities 报 True 的每一项都有对应命令行参数可断言',
  },
  {
    id: 'structured-output',
    name: '结构化输出',
    section: 'Q15-27',
    kind: 'feature',
    features: ['agentkit.structured'],
    code: ['agentkit/structured.py'],
    note: 'json_schema → json_object → 提示词兜底；失败带原文；与流式互斥',
  },
  {
    id: 'model-cache',
    name: '模型响应缓存',
    section: 'Q15-27',
    kind: 'feature',
    features: ['model.cache'],
    code: ['agentkit/cache.py'],
    note: '默认关；带工具/高温/多模态永不缓存；流式按原块边界回放',
  },
  {
    id: 'shared-backend',
    name: '共享后端实现',
    section: 'Q15-27',
    kind: 'code',
    code: ['adapters/redis_store.py', 'adapters/sql_store.py'],
    note: 'Redis 五协议 + DB-API 关系库；键按 app 命名空间；不可用即报错不降级',
  },

  // 2026-12-07 补齐的 6 项：库内 API，用 demo_server 端点包一层让面板能真跑。
  // 原先标 planned（等于「没面板」），面板接完后连同 manifest 一起改 stable。
  {
    id: 'sdk-new-capabilities',
    name: '出口网关 / 真语义 embedding / 事件→Span / MCP OAuth / 记忆 TTL / RRF 融合',
    section: 'Q15-27',
    kind: 'feature',
    features: [
      'sandbox.egress',
      'knowledge.embedding',
      'knowledge.hybrid',
      'agentkit.trace-sink',
      'mcp.oauth',
      'memory.ttl',
    ],
    code: [
      'agentkit/sandbox/egress.py',
      'adapters/embedding/openai_compat.py',
      'modules/knowledge/hybrid.py',
      'agentkit/trace_sink.py',
      'agentkit/mcp/oauth.py',
      'kernel/memory.py',
      'modules/memory/service.py',
    ],
    note: '实现已落地（127 例单测覆盖）；面板待接 sdk 通道',
  },

]

/**
 * 矩阵之外、但清单里必须出现的 manifest。
 *
 * 两类：①36 项之外的必要前置（HTTP 接入与中间件，P3 规划 §1 明说它不属于任何一项）；
 * ②框架骨架与开发体验（CLI、试验台自身）。每条都要写理由——没有理由的 extra
 * 就是「清单漏了」。
 */
export const EXTRA = [
  {
    feature: 'gateway.middleware-chain',
    reason: '36 项之外的必要前置：10 层槽位固定序（ADR-008），36 项都要穿过它',
  },
  {
    feature: 'gateway.unified-response',
    reason: '同上：对外响应体契约，属横切而非某项能力',
  },
  {
    feature: 'gateway.idempotency',
    reason: '同上：写请求幂等，G-MW 门禁的一部分',
  },
  {
    feature: 'kernel.app-factory',
    reason: '框架骨架：装配与生命周期，不构成某项「能力」',
  },
  {
    feature: 'kernel.instance-isolation',
    reason: '框架骨架：多实例隔离，G-SDK-1 门禁的落点',
  },
  {
    feature: 'cli.apex',
    reason: '开发体验：命令行入口',
  },
  {
    feature: 'cli.contract',
    reason: '开发体验：插件契约检查（G-SDK-4 的可执行形态）',
  },
  {
    feature: 'workbench.tasks-probe',
    reason: '试验台自身：链路自检',
  },
  {
    feature: 'modules.orchestration',
    reason: '§9 之外补登记：四种多 Agent 编排共用检查点/流式/审批底座，教程 09 章的核心能力，此前只有 /app/orchestrate 端点与方案在用、没有能力面板',
  },
  {
    feature: 'agentkit.approval',
    reason: '§9 之外补登记：审批中断与 fencing token 恢复，教程 08/10 章核心能力，此前只有 /agent/resume 端点与方案在用、没有能力面板',
  },
  {
    feature: 'gateway.ratelimit',
    reason: '框架级接入层：无独立 HTTP 端点，登记为 cli 型 manifest，commands 实跑 SDK 片段与 tests/test_ratelimit_layer.py',
  },
  {
    feature: 'gateway.tenant',
    reason: '框架级接入层：无独立 HTTP 端点，cli 型 manifest，commands 实跑 SDK 片段与 tests/test_tenant_layer.py',
  },
  {
    feature: 'gateway.openapi',
    reason: '框架级接入层：无独立 HTTP 端点，cli 型 manifest，commands 实跑 SDK 片段与 tests/test_openapi.py',
  },
  {
    feature: 'gateway.tool-bridge',
    reason: '框架级接入层：无独立 HTTP 端点，cli 型 manifest，commands 实跑 SDK 片段与 tests/test_tool_bridge.py',
  },
  {
    feature: 'kernel.metering',
    reason: '框架级接入层：无独立 HTTP 端点，cli 型 manifest，commands 实跑 SDK 片段与 tests/test_metering.py',
  },
  {
    feature: 'kernel.sqlite',
    reason: '可替换存储适配器：无独立 HTTP 端点，cli 型 manifest，commands 实跑 SDK 片段与 tests/test_sqlite_store.py',
  },
  {
    feature: 'kernel.observability',
    reason: '框架级底座：日志/trace/指标钩子无独立 HTTP 端点，cli 型 manifest，commands 实跑 SDK 片段与 test_trace/test_metrics',
  },
  {
    feature: 'kernel.scheduler',
    reason: '框架级调度器：无独立 HTTP 端点，cli 型 manifest，commands 实跑 SDK 片段与 tests/test_scheduler.py、test_schedule_module.py',
  },
  {
    feature: 'agentkit.stream',
    reason: '事件级断线续推底座：SSE/WS 传输在 gateway/event，cli 型 manifest，commands 实跑 SDK 片段与 tests/test_stream.py',
  },
  {
    feature: 'model.runtime-config',
    reason: '运行时模型配置：/model/config 三端点让 /agent/run 走用户自己的模型；面板用 form preset 演示（读状态 + 空 key 校验 + 复读），刻意不改动现有配置',
  },
  {
    feature: 'mcp.extensions',
    reason: 'Q-27 上收的 MCP 扩展面：resources/prompts/sampling/分页有 13 条单测，但 /mcp/client/probe 只演示 tools 链路，故按 cli 型 manifest 单列，commands 实跑方法自检与 tests/test_mcp_extensions.py',
  },
  {
    feature: 'agentkit.engine-events',
    reason: '§9 之外补登记：引擎执行期业务事件出口（emit / event_scope），此前只在 engine/events.py 内部、没有对外说明；面板真跑两节点图并验无 sink / sink 故障 / 作用域复位',
  },
  {
    feature: 'agentkit.engine-async',
    reason: '§9 之外补登记：AsyncEngine 与「同步引擎跑 async 节点会静默算错」这条对照，server 侧换引擎的前置能力，此前只有测试没有对外说明',
  },
  {
    feature: 'agentkit.engine-runtime',
    reason: '§9 之外补登记：运行时上下文（每次运行的外部依赖，不进检查点），换 Engine 三项前置之一；面板对比带/不带 runtime 与检查点里的键',
  },
  {
    feature: 'agentkit.engine-checkpoint-async',
    reason: '§9 之外补登记：异步检查点存储与「构造期拒绝同步 store」，异步宿主（SQLAlchemy async）必需；面板真跑内存异步 store',
  },
  {
    feature: 'agentkit.prompt',
    reason: '§9 之外补登记：提示词模板 + 少样本 + 系统提示预算（退句子边界），提示词是每轮重复付的钱，超预算截断必须带标记'
  },
  {
    feature: 'agentkit.tool-tiering',
    reason: '§9 之外补登记：工具分层下发（常驻 / 延迟 / 已激活），工具一多就是主要 token 开销；面板真跑 apply_tiers 并验幂等与激活',
  },
  {
    feature: 'agentkit.tool-from-schema',
    reason: '§9 之外补登记：手写 JSON Schema 的工具接入（from_schema）与 from_function 的两种推导失败，宿主接存量工具时必踩',
  },
  {
    feature: 'agentkit.tool-incremental',
    reason: '§9 之外补登记：工具参数凑齐即产出（增量执行），大参数工具的感知延迟差一秒以上；面板真解析 SSE 分片并记录产出时点',
  },
  {
    feature: 'model.fallback',
    reason: '§9 之外补登记：多模型回退（前一个失败换下一个），错误可回退性由宿主谓词注入；面板展示真实调用序列与「不传谓词即不回退」的对照',
  },
  {
    feature: 'model.idle-timeout',
    reason: '§9 之外补登记：空闲超时与总超时分开，两种超时都报 ModelTimeoutError 但处置相反；面板对两种触发各跑一次并展示已收到的分片数',
  },
  {
    feature: 'model.reasoning',
    reason: '§9 之外补登记：思考内容（reasoning_content）单独放 meta 不进正文、下一轮必须原样回传；面板验证回传时请求体里确实带回该字段',
  },
  {
    feature: 'model.request-passthrough',
    reason: '§9 之外补登记：供应商私有参数原样透传，同时守住保留键不被覆盖、None 不写进请求体；面板回显实际请求体的顶层键',
  },
  {
    feature: 'model.name-normalization',
    reason: '§9 之外补登记：工具名清洗与 base_url 规范化——不写就变成线上 400/404 且症状与真实原因无关；面板逐例展示清洗前后与 64 字符上限',
  },
]

const STATUS_OF_USABLE = new Set(['stable', 'beta', 'wip'])

function walkYaml(dir) {
  const found = []
  for (const entry of readdirSync(dir, { withFileTypes: true })) {
    const full = join(dir, entry.name)
    if (entry.isDirectory()) found.push(...walkYaml(full))
    else if (entry.name.endsWith('.yaml') || entry.name.endsWith('.yml')) found.push(full)
  }
  return found.sort()
}

function loadFeatures() {
  const map = new Map()
  for (const file of walkYaml(FEATURES_DIR)) {
    const data = yaml.load(readFileSync(file, 'utf8'))
    if (!data || typeof data !== 'object' || !data.feature) {
      throw new Error(`${file} 不是合法的 manifest（缺 feature 字段）`)
    }
    map.set(data.feature, { ...data, source: file.slice(FEATURES_DIR.length + 1) })
  }
  return map
}

function existsCode(relative) {
  return existsSync(join(SRC_DIR, relative)) || existsSync(join(SRC_DIR, `${relative}.py`))
}

/** 逐项校验，返回 { problems, rows }。problems 为空才算通过。 */
export function audit(matrix = MATRIX, extra = EXTRA, features = loadFeatures()) {
  const problems = []
  const rows = []
  const referenced = new Set()

  for (const item of matrix) {
    const resolved = []
    for (const id of item.features ?? []) {
      referenced.add(id)
      const manifest = features.get(id)
      if (!manifest) {
        problems.push(`[${item.id}] 引用的 feature ${id} 不存在（features/ 下找不到）`)
        continue
      }
      resolved.push(manifest)
    }

    for (const relative of item.code ?? []) {
      if (!existsCode(relative)) {
        problems.push(`[${item.id}] 源码路径不存在：apexpilot/${relative}`)
      }
    }

    if (item.kind === 'feature') {
      if (resolved.length === 0) problems.push(`[${item.id}] 标了可用，但没给任何 feature`)
      for (const manifest of resolved) {
        if (!STATUS_OF_USABLE.has(manifest.status)) {
          problems.push(
            `[${item.id}] 标了可用，但 ${manifest.feature} 的状态是 ${manifest.status}`,
          )
        }
      }
      if ((item.code ?? []).length === 0 && resolved.length === 0) {
        problems.push(`[${item.id}] 没有任何可定位的东西`)
      }
    } else if (item.kind === 'planned') {
      if (resolved.length === 0 && !item.note) {
        problems.push(`[${item.id}] 标了计划中但既没 feature 也没说明`)
      }
      for (const manifest of resolved) {
        if (manifest.status !== 'planned' && manifest.status !== 'wip') {
          problems.push(
            `[${item.id}] 标了计划中，但 ${manifest.feature} 的状态是 ${manifest.status}（该更新矩阵了）`,
          )
        }
      }
    } else if (item.kind === 'code') {
      if ((item.code ?? []).length === 0) problems.push(`[${item.id}] kind=code 但没给源码路径`)
    } else {
      problems.push(`[${item.id}] 未知 kind：${item.kind}`)
    }

    rows.push({ item, manifests: resolved })
  }

  // 反向：每个 manifest 都要被引用，或在 EXTRA 里带理由登记
  for (const entry of extra) {
    referenced.add(entry.feature)
    if (!features.has(entry.feature)) {
      problems.push(`EXTRA 里的 ${entry.feature} 不存在（features/ 下找不到）`)
    }
    if (!entry.reason || !entry.reason.trim()) {
      problems.push(`EXTRA 里的 ${entry.feature} 没写理由——没理由的 extra 就是清单漏了`)
    }
  }
  for (const id of features.keys()) {
    if (!referenced.has(id)) {
      problems.push(`features/ 里的 ${id} 没有被能力清单引用，也没在 EXTRA 里登记`)
    }
  }

  return { problems, rows }
}

function main() {
  const features = loadFeatures()
  const { problems, rows } = audit(MATRIX, EXTRA, features)

  if (problems.length) {
    console.error(`✗ 能力矩阵校验失败（${problems.length} 项）：`)
    for (const problem of problems) console.error(`  - ${problem}`)
    process.exit(1)
  }

  console.log(`✓ 能力矩阵与实现一致（${rows.length} 项，${features.size} 份 manifest）`)
}

// 只在直接执行时跑 main：被测试 import 时不要产生副作用
if (process.argv[1] && process.argv[1].endsWith('coverage.mjs')) {
  main()
}
