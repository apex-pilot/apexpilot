# 09 多智能体编排

## 本章目标

把「一个 agent 从头查到尾」拆成**一个分诊 + 若干查证 + 一个汇总**。

**本章结束你有**：一条声明式的编排图，模型在运行期决定拆几个子任务、并行去查、最后汇总。

---

## 9.1 为什么非拆不可

单个 agent 查三件事（日志、指标、变更）有三个具体问题：

| 问题 | 表现 |
|---|---|
| 上下文互相干扰 | 日志里几十行噪声会把指标的关键数字挤到窗口边缘 |
| 串行太慢 | 三次查询排队，用户等 3 倍时间 |
| 没法并行扩容 | 想多开一个维度就要改 prompt |

拆开之后：分诊只做一件事（决定查哪几个维度），每个查证 agent 只带自己那份上下文，
汇总只读结论摘要。

## 9.2 四种编排，选一个起点

| 类型 | 什么形态 | 什么时候用 |
|---|---|---|
| `app.agent` | 单个 agent | 一个 agent 就够 |
| `app.group` | 一组 agent 顺序/并行跑 | 固定几条腿，不依赖模型判断 |
| **`app.planner` + `app.aggregate`** | 模型决定拆几个，扇出后汇总 | **子任务数量由问题决定**（本章） |
| `app.supervisor` | 一个 agent 轮流指挥其他人 | 需要多轮往返、动态换人 |

本章做第三种，因为运维排查的子任务数量天然不固定：有时只看日志，有时要同时查五个维度。

## 9.3 图是数据，不是代码

```python
from apexpilot.kernel import EdgeSpec, GraphSpec, NodeSpec
from apexpilot.modules.app import (
    AGENT_NODE_TYPE, AGGREGATE_NODE_TYPE, PLANNER_NODE_TYPE, App, AppAgent,
)

graph = GraphSpec(
    id="triage",
    nodes=(
        NodeSpec(id="plan", type=PLANNER_NODE_TYPE,
                 config={"agent": "planner", "target": "work", "max_tasks": 4}),
        NodeSpec(id="work", type=AGENT_NODE_TYPE,
                 config={"agent": "worker", "input_key": "input",
                         "output_key": "results", "as_list": True}),
        NodeSpec(id="agg", type=AGGREGATE_NODE_TYPE,
                 config={"agent": "summarizer", "items_key": "results", "output_key": "final"}),
    ),
    edges=(
        EdgeSpec(source="plan", target="work"),
        EdgeSpec(source="plan", target="agg"),      # 两条边都从 plan 出
        EdgeSpec(source="work", target="agg"),
    ),
    entry="plan",
)
```

`plan → work` 和 `plan → agg` 两条边看着奇怪，其实是在说：**拆解之后同时启动「扇出」和
「等汇总」**。`work → agg` 表示汇总要等所有分支都回来。执行器按这个拓扑判断谁该跑、谁该等。

图是数据意味着它可以存库、可以按租户下发、可以由插件提供——第 15 章会用到这一点。

## 9.4 装配三个 agent

```python
from apexpilot.agentkit.agent import Agent

app = App(
    name="triage",
    graph=graph,
    agents=[
        AppAgent(name="planner", agent=Agent(name="planner", instructions=PLANNER_PROMPT, model=smart)),
        AppAgent(name="worker", agent=Agent(name="worker", instructions=WORKER_PROMPT, model=smart)),
        AppAgent(name="summarizer", agent=Agent(name="summarizer", instructions=SUMMARY_PROMPT, model=cheap)),
    ],
    reducers={"results": operator.add},     # 分支结果怎么合并
)
```

`reducers` 是扇出的关键：三个分支各写一次 `results`，用 `operator.add` 合并成列表。
没有 reducer 时后写的会覆盖先写的——你会看到「只有最后一个维度的结论」。

三份 prompt 的分工：

```python
PLANNER_PROMPT = """把用户的故障描述拆成若干可独立执行的排查子任务。
只输出 JSON 数组，不要解释。例如：["查日志", "查指标"]"""

WORKER_PROMPT = """你负责一个排查维度。基于给你的子任务给出结论，三句话以内。"""

SUMMARY_PROMPT = """根据各维度的结论给出最终判断：是否需要处置、先做什么。"""
```

planner 的 prompt 里「只输出 JSON 数组」那句不能省——模型经常加一段「好的，我将……」，
而拆解器要能容忍这种情况（它做的是括号匹配而不是严格 JSON 解析），但少给噪声更稳。

## 9.5 三个容易配错的参数

| 参数 | 配错的后果 |
|---|---|
| `PlannerNodeConfig.task_key` | 必须等于 target 节点的 `input_key`，否则 worker 读到空任务，对每个分支都答非所问 |
| `AgentNodeConfig.as_list` | 扇出分支必须 `True`。`False` 时各分支都往 `results` 写字符串，`operator.add` 会拼成一整条长串而不是列表 |
| `max_tasks` | 默认 8。**超了直接报错，不是截断**：`planner 'planner' 拆出 5 个子任务，超过上限 2——超量扇出会同时打满下游接口，请提高 max_tasks 或让它拆得更粗` |

还有一个设计点值得知道：**`input_key` / `output_key` 是显式的，不自动推导**。多 agent 图里
同一个 state 有十几个字段，自动猜「这次该读哪个」猜错的代价是**覆盖上游结果**——而覆盖之后
图还能继续跑，只是答案是错的，属于最难查的那类。

## 9.6 验证：扇出真的发生了

```python
result = app.run({"input": "api 服务变慢，查一下原因", "results": []})
```

真实输出（planner 拆出 3 个子任务）：

```
worker 被调用次数: 3 （= 模型拆出的子任务数）
results: ['该维度未见异常', '该维度未见异常', '该维度未见异常']
final  : 结论：三个维度均正常，无需处置
汇总调用次数: 1
```

三个数字各自的含义：

- **worker 3 次**：分支数量由**模型输出在运行期决定**，不是图上写死的。换个问题得到 2 或 5，
  图不用改；
- **results 是列表**：`as_list=True` + `operator.add` 的结果。如果这里是三个字符串拼在一起，
  就是 `as_list` 配错了；
- **汇总只 1 次**：不是每个分支汇总一次。汇总发生在所有分支回来之后。

同步版 `app.run(state)` 和异步版 `app.arun(state)` 都在，HTTP handler 里用后者。

## 9.7 另外两种编排，什么时候轮到它们

**`app.group`**：几条腿固定、并行跑、结果合并。不需要模型判断拆几个——比如「同时查日志和
指标」。比 planner 便宜（少一次模型调用）。

**`app.supervisor`**：一个 agent 拿着「可选的队友清单」轮流点人，每轮看结果再决定下一步。
适合**需要多轮往返**的场景（查完指标发现要联调查日志），代价是轮数不可预测，必须配
`max_steps`。

选型口诀：**分支数由问题决定 → planner；分支数固定 → group；下一步取决于上一步结果 → supervisor。**

## 9.8 现在你的项目能做什么

- 编排是数据（`GraphSpec`），可存库、可按租户下发；
- 扇出数量运行期决定，reducer 负责合并；
- 三个 agent 各自只带自己那份上下文；
- 汇总只有一个入口，不会出现「多份结论互相矛盾」。

> 🧪 **可以点着看**：`cd workbench && npm run dev` → 「使用方案」→ **④ 多 Agent 协作**

## 下一章

现在编排能跑，但**没有任何一处停下来等人**。真实运维里「重启生产服务」这种动作必须有人批准；
而批准可能发生在几小时后——进程早重启了，状态还在吗？下一章加审批，并把它和上一章的检查点接上。
👉 [10 人工审批](10-approval.md)
