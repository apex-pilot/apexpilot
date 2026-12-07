<!-- 本文件由 sdk/workbench/scripts/gen-docs.mjs 从 sdk/workbench/features/**/*.yaml 生成，请勿手工编辑。改内容请改 manifest 后重跑 `npm run docs:gen`。 -->

# plugins

共 2 项：可用 2。

| 功能 | 状态 | 一句话 |
|---|---|---|
| [已装插件](#pluginslist) | 可用 | 列出当前 app 上已装配好的插件（包名、模块 id、提供的工具），以及可试装的示例包。 |
| [装插件](#pluginsload) | 可用 | 真实装配一个插件包，返回是否成功；失败时给出卡在哪一步、为什么、怎么改。 |

---

<a id="pluginslist"></a>

### 已装插件

- 标识：`plugins.list`
- 状态：**可用**

**是什么。** 列出当前 app 上已装配好的插件（包名、模块 id、提供的工具），以及可试装的示例包。

**解决什么。** 「插件装了没」不能靠翻日志确认。装配是事务的——只有走完预检、register、事后校验三段的才算装上。这个列表就是那三段的产物，也是「回滚是否干净」最现成的证据：装失败之后再来看，坏插件不应该出现在这里。

**不做什么。** 不做插件的启用/禁用开关（enabled_by_default 写在 manifest 里，改它要重新装配）；不做热卸载（卸不干净就不承诺，见规格判断点 4）；不显示版本历史或源码（那是包管理器的事）。

#### SDK 用法

```python
from apexpilot.kernel import PluginLoader, Settings, create_app

app = create_app(Settings(app_name="demo").validate())
loader = PluginLoader(app)

report = loader.load("my_plugin")
print(report.ok, report.module_id, report.tools)

for item in loader.loaded:
    print(item.module_id, item.package, item.tools)

# 同一件事在模块登记表里也看得见
print([manifest.id for manifest in app.ctx.modules.all_manifests()])
```

#### HTTP 用法

```bash
# 先起 demo：cd sdk && PYTHONPATH=examples python -m demo_server
TOKEN=$(curl -s -X POST localhost:8000/auth/dev-token \
  -H 'content-type: application/json' -d '{"sub":"alice","scopes":["chat"]}' \
  | python3 -c 'import sys,json;print(json.load(sys.stdin)["access_token"])')

curl -s localhost:8000/plugins -H "authorization: Bearer $TOKEN"
# => {"loaded":[{"package":"demo_plugins.hello","module_id":"demo_hello",
#      "tools":["module_demo_hello__greet"]}],
#     "samples":["demo_plugins.hello","demo_plugins.too_new"]}
```

#### 输入

无输入参数。

#### 输出

| 字段 | 类型 | 必填 | 说明 |
|---|---|---|---|
| `loaded[].package` | `string` | 否 | 插件包名（就是 import 名） |
| `loaded[].module_id` | `string` | 否 | manifest 里的模块 id，也是工具命名空间里 `module:` 后面那段 |
| `loaded[].tools` | `array` | 否 | 该插件提供的工具扁平名（如 module_demo_hello__greet） |
| `samples` | `array` | 否 | demo 提供的可试装包名：一个合格、一个 ABI 不兼容，用来对比两种结果 |

#### 错误


| 错误码 | 含义 | 怎么复现 |
|---|---|---|
| `HTTP_401` | 未携带凭证 | 清掉登录态后运行 |

相关：`plugins.load`

<a id="pluginsload"></a>

### 装插件

- 标识：`plugins.load`
- 状态：**可用**

**是什么。** 真实装配一个插件包，返回是否成功；失败时给出卡在哪一步、为什么、怎么改。

**解决什么。** 装配最容易出的问题是**留下半成品**——register 注册了工具后崩，工具进了注册表但 manifest 不在；或者反过来。这种状态不报错，只是行为诡异（工具能调但模块查不到）。所以加载器做成事务：所有能预检的（ABI、重名、命名空间、依赖）都在调用插件代码之前判完，剩下的用装配前后的快照整批回滚。面板把 stage 摊出来正是为了区分「没配」和「配错了」——只说「加载失败」，运维不知道该改 abi 还是改代码。

**不做什么。** 不自动扫描目录（装配期代码持有 AppContext 全权，发现来源必须显式声明）；不接管依赖安装（缺包就报缺哪个，不自己 pip install）；不做热卸载；不校验插件工具的行为对不对（那是测试的事）。

#### SDK 用法

```python
from apexpilot.kernel import PluginLoader, Settings, create_app

app = create_app(Settings(app_name="demo").validate())
loader = PluginLoader(app)

report = loader.load("my_plugin")
if report.ok:
    print("装上了", report.module_id, report.tools)
else:
    # stage 告诉你卡在预检的哪一步：import / contract / manifest / abi /
    # duplicate / namespace / dependency / register / verify
    print("拒载于", report.stage, "：", report.reason)
    print("怎么改：", report.remedy)

# 批量装时一个失败不影响其它，逐个看结果
for item in loader.load_all(["plugin_a", "plugin_b"]):
    print(item.package, item.ok, item.stage)

# 失败的插件不会留下任何痕迹——这是事务的承诺
print([m.id for m in app.ctx.modules.all_manifests()])
```

#### HTTP 用法

```bash
TOKEN=$(curl -s -X POST localhost:8000/auth/dev-token \
  -H 'content-type: application/json' -d '{"sub":"alice","scopes":["chat"]}' \
  | python3 -c 'import sys,json;print(json.load(sys.stdin)["access_token"])')

# 合格插件
curl -s -X POST localhost:8000/plugins/load \
  -H "authorization: Bearer $TOKEN" -H 'content-type: application/json' \
  -d '{"package":"demo_plugins.hello"}'
# => {"ok":true,"module_id":"demo_hello","tools":["module_demo_hello__greet"],...}

# ABI 不兼容：注意 HTTP 仍是 200，失败在 body 里
curl -s -X POST localhost:8000/plugins/load \
  -H "authorization: Bearer $TOKEN" -H 'content-type: application/json' \
  -d '{"package":"demo_plugins.too_new"}'
# => {"ok":false,"stage":"abi","reason":"插件使用了宿主 99.x 才提供的接口",
#      "remedy":"升级宿主到 ABI 99.x，或安装该插件面向 ABI 1.x 的版本"}
```

#### 输入

| 字段 | 类型 | 必填 | 说明 |
|---|---|---|---|
| `package` | `string` | 是 | 插件包名（import 名）。demo 可用 demo_plugins.hello / demo_plugins.too_new 对比两种结果<br>例：`"demo_plugins.hello"` |

#### 输出

| 字段 | 类型 | 必填 | 说明 |
|---|---|---|---|
| `ok` | `boolean` | 否 | 是否真正装配完成（manifest 与全部工具都已登记） |
| `stage` | `enum(import\|contract\|manifest\|abi\|duplicate\|namespace\|dependency\|register\|verify)` | 否 | 失败时卡在预检的哪一步；成功时为 null |
| `reason` | `string` | 否 | 具体原因。abi 阶段会写出插件要的版本与宿主版本 |
| `remedy` | `string` | 否 | 怎么改。没有它，这条失败信息只能用来叹气 |
| `tools` | `array` | 否 | 成功时装上的工具扁平名 |
| `duration_ms` | `float` | 否 | 加载耗时（含 import 与 register） |

#### 错误


| 错误码 | 含义 | 怎么复现 |
|---|---|---|
| `PLUGIN_abi` | ABI 不兼容被拒 | package 填 demo_plugins.too_new |
| `PLUGIN_duplicate` | 同一个插件重复装配 | 连续两次装 demo_plugins.hello |
| `PLUGIN_import` | 包不存在或导入失败 | package 填一个不存在的包名 |
| `PLUGIN_register` | 插件的 register() 抛异常，已回滚 | 插件代码在注册一半时抛错（SDK 测试里覆盖，面板不演示） |
| `HTTP_401` | 未携带凭证 | 清掉登录态后运行 |

相关：`plugins.list`
