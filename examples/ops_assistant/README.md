# 运维助手样板

把教程第 08（断点）、09（编排）、10（审批）章装在一个能跑的项目里。

**它要证明的一件事**：高危动作在有人批准之前，**一点都没有发生**。

## 跑

```bash
cd sdk
PYTHONPATH=examples .venv/bin/python -m ops_assistant
```

不需要 API key。没有 `OPENAI_API_KEY` 时用脚本模型，但**工具调用是真的**——排查结论里的
`40/40`、`2400ms` 都来自 `tools.py` 里的真实数据，不是模型编的。

想用真模型：

```bash
export OPENAI_API_KEY=sk-...
# 换其他 OpenAI 兼容端点（如 DeepSeek）
export OPS_BASE_URL=https://api.deepseek.com/v1
export OPS_MODEL=deepseek-chat
export OPS_VENDOR=deepseek
```

## 一次运行的输出

```
====================================================================
[1] 执行到敏感节点前
====================================================================
状态    : interrupted（3 步）
  排查  : [日志] api 有 2 条 error，最新：2026-12-07T01:12:03Z ERROR pool exhausted: 40/40 ...
  排查  : [指标] api p99=2400ms qps=120 连接占用 40/40（100%）
  排查  : [变更] 最近 1 次变更，最新：deploy api v1.4.2
  汇总  : 需要处置：日志显示连接池打满、指标显示连接 40/40……
审批请求: 重启 api 服务
审批 ID : ap_e47291dea59848ed
待批理由: 排查结论指向连接池耗尽，需要重启释放连接

注意：此时**服务还没重启**——副作用在闸门之后，闸门没过就不会发生。

====================================================================
[2] 人工批准
====================================================================
结果    : approved by alice（确认连接池耗尽，批准重启）

====================================================================
[3] 从检查点恢复执行
====================================================================
状态    : done（1 步）
动作    : 已重启 api
工单    : RESTART-api-0001
批准人  : alice（确认连接池耗尽，批准重启）

====================================================================
[4] 同一条批准再执行一次
====================================================================
AlreadyResumedError: 审批 'ap_e47291dea59848ed' 已在 2026-12-06T13:56:50 被消费，
不能重复恢复执行——同一个批准只允许执行一次，重复执行会让副作用发生两遍
```

## 图长什么样

```
plan (planner: 模型决定查哪几个维度)
  ├─→ inspect (每个子任务跑一次，各自真调工具)
  └─→ decide (aggregate: 汇总成结论)   ← 同时从 plan 出发，等所有分支回来
                    ↓
                  gate (敏感动作闸门)
                    ↓  未批准 → NodeInterrupt（落检查点、返回 approval_id）
                    ↓  已批准 → 执行副作用
```

`plan` 同时连 `inspect` 和 `decide` 看着奇怪，其实是在说「拆解之后同时启动扇出和等汇总」，
`inspect → decide` 表示汇总要等所有分支回来。

## 三个关键设计

### 1. 副作用必须在 `raise NodeInterrupt` 之后

`NodeInterrupt` 的恢复语义是**节点会被从头重新执行**。所以闸门节点这么写：

```python
def gate(config, state):
    approval = dict(state.get("__approval__") or {})
    if approval.get("status") != "approved":
        raise NodeInterrupt(request="重启 api 服务", payload={...})  # 之前不能有副作用
    return {"acted": True, "order_id": "..."}  # 只有这里才动手
```

把「发重启指令」写在 `raise` 之前，恢复时会执行两遍——这是最典型的踩坑方式。

### 2. 审批结论由引擎注入，不用自己传

`engine.resume(approval_id)` 会把审批结果放进 `state["__approval__"]`：

```python
{"approval_id": "ap_...", "status": "approved", "by": "alice", "reason": "..."}
```

它**不合并到顶层**，避免正好有个业务字段叫 `status` 被覆盖。节点只读这个保留键。

### 3. 一条批准只能消费一次

恢复前先 `mark_resumed` 认领。执行中途失败也**不退还**：

> 审批授权的是「发生一次副作用」，失败重试应当走新的审批，而不是拿旧批准再赌一次。

## 为什么直接用 `Engine` 而不是 `App`

`App` 是便利封装，但它内部固定注册了 agent/group/planner/supervisor/aggregate 五种节点，
**没有暴露自定义节点注册**。本样板需要一个「敏感动作闸门」节点，所以直接用
`Engine` + `NodeRegistry`（`graph.py` 顶部有说明）。

如果你不需要自定义节点，用 `App` 更省事——`App` 也支持 `checkpoints=` / `interrupts=`
和 `app.resume(approval_id)`。

## 接着往下扩

| 想加什么 | 怎么做 | 对应章节 |
|---|---|---|
| 让模型自己挑工具 | `Agent(tools=TOOLS)`（本样板模型不调工具，节点直接调纯函数） | 03 |
| 工具关进沙箱 | `Agent(tools=TOOLS, sandbox=SubprocessSandbox())` | 12 |
| 每 5 分钟自动巡检 | `ScheduleService` + `misfire="skip"` + 幂等键 | 11 |
| 按租户限制用量 | `ModelGateway(quota_policy=..., ledger=...)` | 14 |
| 对外提供 HTTP | `create_asgi_app(...)` | 06、13 |
| 客户自己加检查项 | 把 `inspect` 拆成一个插件 | 15 |
| CI 里不花钱 | `TapeProvider(store, mode=TapeMode.REPLAY)` | 16 |

## 自检

```bash
cd sdk && .venv/bin/python -m pytest tests/test_ops_assistant.py -q
# 5 passed
```

其中最重要的一条：`test_run_stops_at_gate_without_side_effect` —— 中断时
`state` 里不能有 `acted` / `order_id`。
