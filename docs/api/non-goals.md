<!-- 本文件由 workbench/scripts/gen-docs.mjs 从 workbench/features/**/*.yaml 生成，请勿手工编辑。改内容请改 manifest 后重跑 `npm run docs:gen`。 -->

# non-goals

共 3 项：不支持 3。

| 功能 | 状态 | 一句话 |
|---|---|---|
| [数据导出 / 备份](#non-goalsdata-export) | 不支持 | 把会话、记忆、知识库、用量导出成文件，或做定期全量备份。 |
| [国际化（SDK 侧）](#non-goalsi18n) | 不支持 | SDK 内建多语言文案、按 locale 切换错误消息与文档。 |
| [会议记录](#non-goalsmeeting-notes) | 不支持 | 录音转写、说话人分离、会议纪要生成与行动项提取。 |

---

<a id="non-goalsdata-export"></a>

### 数据导出 / 备份

- 标识：`non-goals.data-export`
- 状态：**不支持**

**是什么。** 把会话、记忆、知识库、用量导出成文件，或做定期全量备份。

**解决什么。** 导出与备份是**存储层的运维动作**，边界由宿主持有的数据库决定。SDK 的存储是适配层（`kernel/storage` 与各 store 协议），它故意不拥有数据——既然不拥有，就不该假装能导出。硬做出来只会有两种结果：要么只支持内存实现（生产无意义），要么反向规定宿主的表结构（那就不是适配层了）。

**不做什么。** 不做导出格式、不做备份调度、不做恢复点。宿主做法：备份直接用自己的数据库工具（pg_dump / 快照）；「导出某用户的会话与记忆」写成宿主自己的端点，逐条读 `adapters/session` / `modules/memory` 的读接口（都已是公开协议）。用量明细可从 `kernel/metering` 的 recorder 落库后自行导出。

#### SDK 用法

```python
# 不支持：没有 export 模块。
# 数据都在宿主自己的库里，导出用数据库工具即可；
# 需要逐条读时用公开读接口：
#   modules/memory   —— items() / recall()
#   kernel/metering  —— history() / totals()
```

#### HTTP 用法

```bash
# 不支持：没有对应的 demo 端点。
# 用量明细对照：GET /usage
```

#### 输入

无输入参数。

#### 输出

无输出字段。

#### 错误


| 错误码 | 含义 | 怎么复现 |
|---|---|---|

相关：`memory.items`

<a id="non-goalsi18n"></a>

### 国际化（SDK 侧）

- 标识：`non-goals.i18n`
- 状态：**不支持**

**是什么。** SDK 内建多语言文案、按 locale 切换错误消息与文档。

**解决什么。** 诚实说：SDK 的错误消息、日志、manifest 与本文档目前**全是中文硬编码**，这一项不是「以后再说」而是「确定不做」。理由：SDK 是给集成方在代码里读的（异常文案进日志与堆栈），真正面向终端用户的文案在宿主的 UI 层——在那里做 i18n 才有意义。中途把 SDK 文案抽成 key，只会得到一堆没人翻译的 key，还破坏了「异常里直接能看懂问题」这个优点。机器可读的部分已经有英文标识符：错误码（`rate_limited`、`idempotency_in_flight`）、状态枚举（`stable` / `unsupported`）、字段名全是英文。

**不做什么。** 不做 gettext / locale 切换 / 多语言文档。宿主若要给终端用户做多语言：把 SDK 的**错误码**（不是 message）映射成自己的 i18n 词条——这正是码与文案分离的意义；日志面向开发者，保持单语可读即可。

#### SDK 用法

```python
# 不支持：SDK 文案是中文硬编码。
# 面向终端用户的映射请用错误码：
#   except AuthError as exc:
#       key = f"auth.{exc.code}"      # code 是英文标识符，稳定
#       ui_text = host_i18n.get(key, fallback=exc.message)
```

#### HTTP 用法

```bash
# 不支持：没有 Accept-Language 处理。
# 响应体里的 code 字段是稳定的英文标识符，用它做本地化，不要解析 message。
```

#### 输入

无输入参数。

#### 输出

无输出字段。

#### 错误


| 错误码 | 含义 | 怎么复现 |
|---|---|---|

<a id="non-goalsmeeting-notes"></a>

### 会议记录

- 标识：`non-goals.meeting-notes`
- 状态：**不支持**

**是什么。** 录音转写、说话人分离、会议纪要生成与行动项提取。

**解决什么。** 前半段（转写 + 说话人分离）是**语音基础设施**，后半段（纪要 + 行动项）确实只靠 `agentkit/model` 就能做。但整条链路的价值取决于转写质量，而转写依赖 ASR 服务与音频处理——那部分不属于能力层。拆一半做进来（只做纪要）会造成误解：用户以为「会议记录」被支持了，实际最贵的转写还得自己接。

**不做什么。** 不做 ASR、不做说话人分离、不做会议数据模型。宿主做法：转写用自己的 ASR；转写结果当普通长文本喂给模型，长会议用 `agentkit/compress` 压早期内容 + `agentkit/recall` 按议题捞回原文；行动项落库与提醒用 `modules/schedule`（定时任务）触发。

#### SDK 用法

```python
# 不支持：没有 meeting 模块。
# 纪要这一步可以直接用现成能力组合：
#   agentkit/model      —— 摘要与行动项抽取
#   agentkit/compress   —— 超长转写文本的压缩
#   modules/schedule     —— 行动项到点提醒
```

#### HTTP 用法

```bash
# 不支持：没有对应的 demo 端点。
```

#### 输入

无输入参数。

#### 输出

无输出字段。

#### 错误


| 错误码 | 含义 | 怎么复现 |
|---|---|---|

相关：`agentkit.compress`
