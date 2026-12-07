<!-- 本文件由 sdk/workbench/scripts/gen-docs.mjs 从 sdk/workbench/features/**/*.yaml 生成，请勿手工编辑。改内容请改 manifest 后重跑 `npm run docs:gen`。 -->

# workbench

共 1 项：可用 1。

| 功能 | 状态 | 一句话 |
|---|---|---|
| [任务列表链路自检](#workbenchtasks-probe) | 可用 | 通过既有 tasksApi.list 拉取当前用户的任务列表，并在面板上展示真实响应与耗时。 |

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
