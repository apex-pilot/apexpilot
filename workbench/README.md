# 功能试验台（workbench）

每个功能的**说明、用法、可点击面板、接口模块**，全部由 `features/**/*.yaml` 驱动。
新增一个功能 = 加一份 manifest，不写第二份文档、不改界面代码。

## 为什么是独立工程

试验台要求「所见即真实」：面板上跑的就是生产代码里的 `src/api/*.ts`。
这带来两个和宿主应用冲突的约束：

1. **它必须能独立跑**。集成方、测试同学、外部合作方打开一个地址就能看到每个能力的
   真实状态，不需要先装一整套宿主应用、也不该被宿主的登录墙挡在外面。
2. **它不该把宿主的 UI 框架拖进来**。试验台只需要按钮和输入框，绑上宿主的设计系统
   意味着任何一次设计系统升级都可能弄坏试验台，反之亦然。

所以它是独立工程：自带 API 层、自带控件、自带主题变量。宿主那边不留入口，
两边只共享后端接口契约。

## 启动

```bash
cd workbench
npm install
npm run dev          # http://localhost:5174
```

后端默认连本机 `8900`。连别的环境：

```bash
VITE_PROXY_TARGET=http://192.168.1.10:8900 npm run dev
```

### 登录态

localStorage 按 origin 隔离，跑在 5174 时拿不到宿主（5555）的 token。两种办法：

- 地址栏带一次性 token：`http://localhost:5174/?token=<access_token>`
  （收下即写进 localStorage 并从地址栏抹掉）
- 或在 devtools 里手工写入 `localStorage.setItem('ai_cli_auth', JSON.stringify({access_token: '...'}))`

## 一份 manifest 长什么样

```yaml
feature: workbench.tasks-probe      # 唯一 id，形如 <模块>.<功能>
title: 任务列表链路自检
module: workbench                   # 左栏按它分组
status: stable                      # stable | beta | wip | planned

description:
  what: 一句话说清这个功能做什么
  why: 为什么需要它（解决什么问题）
  notDoing: 明确不做什么（防止读者误以为包含）

usage:
  sdk: |
    ...python...
  http: |
    ...curl...

inputs:
  - name: limit
    type: integer                   # integer/number/boolean/enum(a|b)/string
    required: false
    description: 返回条数上限，默认 10

outputs:
  - name: items
    type: array<TaskItem>
    description: 任务列表

errors:                             # 必填，至少一条
  - code: HTTP_401
    message: 未登录或 token 失效
    trigger: 清除本地 token 后点击运行

tester:
  type: form                        # form | stream | chat | raw
  preset: tasks.list                # 映射到 testers/registry.ts 里的 handler

related:
  - agentkit.agent-run
```

**三条硬约束**（由测试守住，不靠自觉）：

| 约束 | 谁在守 |
|---|---|
| 每个功能至少声明一条可复现的 `errors` | `types.test.ts` + `features.contract.test.ts` |
| `related` 只能指向已登记的 feature | `features.contract.test.ts` |
| `tester.type` 不是 `raw` 时，`preset` 必须能在 registry 里解析到 | `features.contract.test.ts` |

前两条的意义：只能演示 happy path 的试验台等于没验证；交叉引用写错会让读者点进死链。

## 加一个功能

1. 写 `features/<模块>/<功能>.yaml`
2. 若要在页面上真跑：在 `src/workbench/testers/registry.ts` 加一个 handler，
   内部**只允许**调用 `src/api/*.ts` 里的函数（不许绕过 api 层直接 fetch）
3. manifest 的 `tester.preset` 填 handler 的 key
4. `npm test` —— 契约测试会检查引用完整性

## 目录

```
features/            # 能力的唯一事实来源
guide/               # SDK 说明页的唯一事实源（不是能力，不进能力矩阵）
src/
  api/               # 极简 fetch 封装 + 按域拆的接口函数
  components/        # CodeBlock（highlight.js）、StatusBadge
  utils/             # 功能状态枚举与文案
  workbench/         # manifest 类型与校验、加载器、详情页、三种测试面板
  pages/             # 左栏目录 + 右栏详情的整页
```

## 生成 SDK 文档

`sdk/docs/`（API 参考 + 索引）不是手写的，是这份 manifest 的另一个视图：

```bash
npm run docs:gen     # 按 features/**/*.yaml 重新生成
npm run docs:check   # 只检查有没有漂移，不写文件（CI 用）
```

`npm test` 里的 `docs.contract.test.ts` 会逐字比对生成结果与磁盘文件 ——
直接改生成出来的 md 会红，改了 manifest 忘了重跑也会红。

## SDK 说明页（guide/）

顶栏第二个页签（`?view=guide`）是给集成方的导览：现在有什么、完整度多少、怎么分层、
还缺什么、源码从哪读起。

它和 features/ 刻意分开，原因只有一个：**features 里的每份 yaml 都是一项可探测的能力**
（要接面板、要进能力矩阵、要声明可复现错误）。导览不是能力，混进去会把「能力总数」这个
数字污染掉，也会让 G-COVER 多出一堆不需要探测的条目。

```
guide/sdk-overview.yaml   # 分层边界 / 未排期缺口 / 阅读路径 / 门禁，都是人写的内容
src/workbench/guide.ts    # 类型 + 校验 + 加载（纯逻辑，可单测）
src/pages/GuidePage.vue   # 渲染
```

两种内容来源，别混：

| 内容 | 来源 | 会不会过期 |
|---|---|---|
| 能力数、可用率、模块分布、明确不做的清单 | `features/**/*.yaml` 实时聚合 | 不会，加功能自动跟上 |
| 分层职责与边界、缺口理由、阅读顺序 | `guide/sdk-overview.yaml` 手写 | 靠 `guide.contract.test.ts` 拦 |

那份契约测试干三件事：声明的每个文件路径必须真实存在（相对仓库根）、每个分层名必须对应
`src/apexpilot/` 下的真实包目录、每步阅读必须带一个以「？」结尾的问题。挪了文件却忘了改
这一页，`npm test` 会先红。

## 验证

```bash
npm test             # manifest 校验 / 加载 / registry / 真实 manifest 契约 / 导览路径
npm run build        # vue-tsc --noEmit && vite build
```

`features.contract.test.ts` 扫的是**真实**的 `features/` 目录，所以它是这个工程
最有价值的一道闸：manifest 写错、引用悬空、preset 未实现，都过不了。
