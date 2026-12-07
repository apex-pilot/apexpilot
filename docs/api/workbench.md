<!-- 本文件由 workbench/scripts/gen-docs.mjs 从 workbench/features/**/*.yaml 生成，请勿手工编辑。改内容请改 manifest 后重跑 `npm run docs:gen`。 -->

# workbench

共 3 项：可用 1 / 不支持 2。

| 功能 | 状态 | 一句话 |
|---|---|---|
| [任务列表链路自检](#workbenchtasks-probe) | 可用 | 通过既有 tasksApi.list 拉取当前用户的任务列表，并在面板上展示真实响应与耗时。 |
| [对话面板自检](#workbenchchat-selfcheck) | 不支持 | 收发一轮问答，验证 chat 面板的消息渲染、轮次与回填。 |
| [流式面板自检](#workbenchstream-selfcheck) | 不支持 | 按固定节奏逐条推送 5 个阶段事件，用于验证 stream 面板本身（逐条可见、可中止、耗时统计）。 |

---

<a id="workbenchtasks-probe"></a>

### 任务列表链路自检

- 标识：`workbench.tasks-probe`
- 状态：**可用**

**是什么。** 通过既有 tasksApi.list 拉取当前用户的任务列表，并在面板上展示真实响应与耗时。

**解决什么。** 试验台的价值在于「点一下就看到真东西」。这条用无副作用的只读接口，验证面板到后端的链路通畅，也是后续每个功能面板的样板。

**不做什么。** 不做任务创建/启停（那些有副作用，需要单独的确认流程），不缓存响应，不对返回数据做任何加工。

#### SDK 用法

```python
# 新框架的 HTTP 层尚未提供，本项验证的是试验台既有链路。
# 等 gateway 就绪后，这里会替换为 SDK 调用：
#   from apexpilot.kernel import create_app
#   app = create_app(Settings(app_name="demo"))
#   async with app.client() as client:
#       tasks = await client.get("/tasks", params={"limit": 10})
from workbench.src.api.tasks import tasksApi  # 示意：前端 SDK 层
```

#### HTTP 用法

```bash
curl -s "$BASE_URL/api/tasks?limit=10" \
  -H "Authorization: Bearer $TOKEN"
```

#### 输入

| 字段 | 类型 | 必填 | 说明 |
|---|---|---|---|
| `limit` | `integer` | 否 | 返回条数上限，默认 10<br>例：`10` |

#### 输出

| 字段 | 类型 | 必填 | 说明 |
|---|---|---|---|
| `items` | `array<TaskItem>` | 否 | 任务列表；后端分页模式下位于 items 字段 |
| `total` | `integer` | 否 | 总数（仅分页模式返回） |

#### 错误


| 错误码 | 含义 | 怎么复现 |
|---|---|---|
| `HTTP_401` | 未登录或 token 失效 | 清除本地 token 后点击运行 |

相关：`agentkit.agent-run`

<a id="workbenchchat-selfcheck"></a>

### 对话面板自检

- 标识：`workbench.chat-selfcheck`
- 状态：**不支持**

**是什么。** 收发一轮问答，验证 chat 面板的消息渲染、轮次与回填。

**解决什么。** 对话类能力（chat / A2A / 多智能体）都复用同一个面板形态，先把面板本身验证掉。

**不做什么。** **本项判为明确不做**：它不调后端、只在前端推固定文案，能证明的只有「面板会 渲染」，而这件事已被 `modules.chat`（真实收发）与流式面板覆盖。留着会让 WORKBENCH 看起来永远差两项。代码保留供离线看面板形态，但不再作为能力项维护。

#### SDK 用法

```python
# 自检项，无 SDK 示例。
```

#### HTTP 用法

```bash
# 自检项，无 HTTP 示例。
```

#### 输入

| 字段 | 类型 | 必填 | 说明 |
|---|---|---|---|
| `message` | `string` | 是 | 发送的提问<br>例：`"你好"` |

#### 输出

| 字段 | 类型 | 必填 | 说明 |
|---|---|---|---|
| `reply` | `string` | 否 | 回复文本（自检为固定前缀 + 原问题） |

#### 错误


| 错误码 | 含义 | 怎么复现 |
|---|---|---|
| `EMPTY_INPUT` | 提问为空 | 不填提问直接发送 |

相关：`modules.chat`

<a id="workbenchstream-selfcheck"></a>

### 流式面板自检

- 标识：`workbench.stream-selfcheck`
- 状态：**不支持**

**是什么。** 按固定节奏逐条推送 5 个阶段事件，用于验证 stream 面板本身（逐条可见、可中止、耗时统计）。

**解决什么。** 流式能力是核心能力，但真实流式接口需要任务 id 才能触发。先用自检把面板验证掉，等真实流式功能接入时只需换 preset。

**不做什么。** **本项判为明确不做**：不调后端、只按固定节奏推事件，产出的不是真实执行进度； 它能证明的「流式渲染」已由「模型调用（真 SSE）」「事件订阅（真 SSE）」两项 stable 覆盖。代码保留供离线看面板形态，但不再作为能力项维护。

#### SDK 用法

```python
# 自检项，无 SDK 示例。
```

#### HTTP 用法

```bash
# 自检项，无 HTTP 示例。
```

#### 输入

| 字段 | 类型 | 必填 | 说明 |
|---|---|---|---|
| `steps` | `integer` | 否 | 阶段数量，默认 5<br>例：`5` |

#### 输出

| 字段 | 类型 | 必填 | 说明 |
|---|---|---|---|
| `steps` | `integer` | 否 | 实际推送的阶段数 |

#### 错误


| 错误码 | 含义 | 怎么复现 |
|---|---|---|
| `ABORTED` | 用户中止 | 运行中点击「中止」 |
