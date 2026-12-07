<!-- 本文件由 workbench/scripts/gen-docs.mjs 从 workbench/features/**/*.yaml 生成，请勿手工编辑。改内容请改 manifest 后重跑 `npm run docs:gen`。 -->

# vertical

共 5 项：不支持 5。

| 功能 | 状态 | 一句话 |
|---|---|---|
| [创作宇宙](#verticalcreation-universe) | 不支持 | 跨作品的世界观 / 角色 / 素材资产管理，以及它们之间的引用关系。 |
| [数字人](#verticaldigital-human) | 不支持 | 形象驱动、语音合成、口型对齐、实时对话数字人。 |
| [长文 / 小说创作](#verticalnovel) | 不支持 | 分章节大纲、人物设定、章节续写、一致性检查。 |
| [Skill（业务级技能包）](#verticalskill) | 不支持 | 把一段提示词 + 若干工具 + 固定流程打包成「技能」，供用户一键调用。 |
| [视频生成](#verticalvideo-generation) | 不支持 | 文生视频 / 图生视频 / 视频编辑。 |

---

<a id="verticalcreation-universe"></a>

### 创作宇宙

- 标识：`vertical.creation-universe`
- 状态：**不支持**

**是什么。** 跨作品的世界观 / 角色 / 素材资产管理，以及它们之间的引用关系。

**解决什么。** 这是**内容资产管理系统**，不是智能体框架能力。它的价值在数据模型与编辑器（关系图、版本、协作），而这些必须跟着产品走。SDK 若内置一套「宇宙」模型，所有宿主都会被绑到一个错误的抽象上——而这套抽象一旦上线就几乎无法迁移，因为用户数据在里面。

**不做什么。** 不做资产模型、不做关系图、不做版本与协作。宿主用 `kernel/storage` 的适配层自己设计表结构；检索（「找和这个角色相关的所有段落」）可以用 `modules/knowledge` 的切分 + 向量检索；权限边界用 `kernel/policy_rules`。

#### SDK 用法

```python
# 不支持：没有 universe 模块。
# 素材检索这条路是可用的：
#   modules/knowledge —— 切分（chunk）+ 向量检索 + 重排
# 数据模型与编辑器由宿主实现。
```

#### HTTP 用法

```bash
# 不支持：没有对应的 demo 端点。
# 检索能力见 /knowledge/ingest 与 /knowledge/search。
```

#### 输入

无输入参数。

#### 输出

无输出字段。

#### 错误


| 错误码 | 含义 | 怎么复现 |
|---|---|---|

相关：`knowledge.search`

<a id="verticaldigital-human"></a>

### 数字人

- 标识：`vertical.digital-human`
- 状态：**不支持**

**是什么。** 形象驱动、语音合成、口型对齐、实时对话数字人。

**解决什么。** 数字人的核心是**实时音视频管线**：声学模型、TTS、口型驱动、WebRTC 推流，端到端延迟要求通常在 200ms 内。这属于媒体基础设施，与 SDK 的「能力层」定位正交。更现实的一点：这条管线依赖的 SDK（音频、渲染、编解码）本身有几百 MB，塞进来就彻底放弃「clone 下来就能跑」。

**不做什么。** 不做 TTS / ASR / 口型 / 推流，也不做实时音频传输。宿主接法：媒体管线自建；对话与工具调用复用 `modules/app` 的编排 + `agentkit/model` 的 provider；会话状态用 `adapters/session` 的会话池；对外的鉴权与计量走 `gateway/auth` + `kernel/metering`。

#### SDK 用法

```python
# 不支持：没有 audio / avatar 模块。
# 可复用的部分：一次对话 = modules/app 编排 + agentkit/model 调用，
# 会话由 adapters/session 的池子持有（有上限、空闲回收）。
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

相关：`session.pool`

<a id="verticalnovel"></a>

### 长文 / 小说创作

- 标识：`vertical.novel`
- 状态：**不支持**

**是什么。** 分章节大纲、人物设定、章节续写、一致性检查。

**解决什么。** 长文创作看起来「就是调模型」，真正难的是业务数据模型：世界观、人物关系、章节结构、伏笔回收表，每一项都是产品决策而不是框架决策。SDK 若把这些做成内置表结构，等于替所有宿主选了同一种创作流程——而创作类产品恰恰靠流程差异化。能力层该做的是让它能实现，不是替它实现。

**不做什么。** 不做章节 / 人物 / 世界观的数据模型，不做续写流程编排，不做审核与发布。宿主可直接用现成能力拼：长上下文用 `agentkit/compress`（超阈值摘要）+ `agentkit/recall`（按当前情节点回早期设定原话），数据落 `kernel/storage` 的适配实现，多轮推进用 `modules/app` 的编排。

#### SDK 用法

```python
# 不支持：没有 novel 模块。
# 但「别把早期设定写丢」这件事已由能力层解决：
#   compress.compress_history()  —— 超阈值把早期对话压成摘要
#   recall.recall_relevant()     —— 按当前 query 从早期历史捞回最相关的原话
# 两者可叠用：先摘要占位，再把与本章相关的设定补回去。
```

#### HTTP 用法

```bash
# 不支持：没有对应的 demo 端点。
# 长文场景的两条相关端点见 /agent/compress 与 /agent/recall。
```

#### 输入

无输入参数。

#### 输出

无输出字段。

#### 错误


| 错误码 | 含义 | 怎么复现 |
|---|---|---|

相关：`agentkit.compress`、`agentkit.recall`

<a id="verticalskill"></a>

### Skill（业务级技能包）

- 标识：`vertical.skill`
- 状态：**不支持**

**是什么。** 把一段提示词 + 若干工具 + 固定流程打包成「技能」，供用户一键调用。

**解决什么。** 必须与已有的三样东西划清边界，否则会出现第四套并行机制：①`agentkit/tool` 是**执行单元**（有 JSON Schema、有参数校验）；②`kernel/plugin` 是**装配单元**（预检 + 事务式注册，能带工具与页面）；③`modules/app` 是**编排单元**（四种编排模式）。Skill 想表达的是「提示词包 + 业务约定」，它没有新的执行语义——做进来只会让用户困惑该用哪个。

**不做什么。** 不做 skill 的注册表 / 市场 / 热加载。要做「技能」的宿主请这样落：工具用 `@tool` 注册，流程用 `modules/app` 编排成 App，需要随包分发就把它们打进一个插件模块（`kernel/plugin` 已支持 manifest + 预检 + 回滚）。提示词模板放宿主自己的存储里，不要塞进工具描述。

#### SDK 用法

```python
# 不支持：没有 skill 模块。
# 「技能」= 工具 + 编排 + 分发，三件事各有其位：
#   @tool (agentkit/tool)        —— 单个可调用动作
#   modules/app                  —— 多步流程编排
#   kernel/plugin (+ manifests)  —— 打包分发、装配与回滚
```

#### HTTP 用法

```bash
# 不支持：没有对应的 demo 端点。
# 对照：插件装配见 /plugins，编排见 /agent/* 系列。
```

#### 输入

无输入参数。

#### 输出

无输出字段。

#### 错误


| 错误码 | 含义 | 怎么复现 |
|---|---|---|

相关：`plugins.load`、`agentkit.tool-schema`

<a id="verticalvideo-generation"></a>

### 视频生成

- 标识：`vertical.video-generation`
- 状态：**不支持**

**是什么。** 文生视频 / 图生视频 / 视频编辑。

**解决什么。** SDK 的定位是**能力层**：把模型调用、工具执行、会话、权限、计量这些横切关注点做对，让宿主在其上拼业务。视频生成是垂直业务——它需要 GPU 队列、对象存储、转码、素材版权与内容审核，这四样没有一样属于能力层。做进 SDK 的后果是把「零依赖可嵌入」变成假的（要拖一堆媒体处理依赖），而且视频管线的迭代速度远快于框架，绑定后两边都难改。

**不做什么。** SDK 不提供视频生成的任何入口：没有 `video` 模块、没有对应端点、也不承诺。宿主怎么接——①模型侧用 `agentkit/model` 的 provider 协议自己实现异步任务（提交 + 轮询/回调）；②产物进对象存储，任务状态自己落库；③对外套在 `adapters/http` 的 Router 上，权限走 `gateway/auth`，用量记到 `kernel/metering`。这三件事 SDK 是支持的，缺的只是生成与转码本身。

#### SDK 用法

```python
# 不支持：SDK 没有视频生成入口。
# 宿主可以复用能力层的三件事：
#   gateway/auth       —— 谁能提交生成任务
#   kernel/metering    —— 生成时长 / 次数记到谁头上
#   adapters/http      —— 把「提交任务 / 查进度」暴露成端点
# 真正的生成与转码在本仓库之外。
```

#### HTTP 用法

```bash
# 不支持：没有对应的 demo 端点。
# 集成方在能力清单里看到 unsupported，应按「宿主实现」排期，
# 而不是等 SDK 发版。
```

#### 输入

无输入参数。

#### 输出

无输出字段。

#### 错误


| 错误码 | 含义 | 怎么复现 |
|---|---|---|
