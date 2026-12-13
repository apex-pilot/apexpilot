# apexpilot.plugin

插件进程内的运行时。写插件的人只跟这个包打交道。

## 职责

把「一个 Python 函数」变成 AI 能调用的工具，并给插件一个受控的能力入口：

- `tool.py` —— `@tool` 装饰器：校验名字、从签名推导参数 Schema、登记到模块级注册表
- `context.py` —— `Ctx` / `HttpClient` / `PluginError`：身份、密钥、受限出网（域名白名单 + SSRF 拦截），以及公开的 `host_allowed()` 匹配规则
- `static.py` —— **静态**解析（不执行代码）：从 `tool.py` 源码里的 AST 推导工具清单、参数 Schema、`ALLOWED_HOSTS`，宿主注册工具前靠它
- `guard.py` —— **静态扫描引擎**：按调用方给的 `ScanPolicy` 找出越界 import / 危险调用 / 逃逸属性；策略（禁什么、怎么解释）留在宿主
- `runner.py` —— 进程入口：加载插件目录的 `tool.py`，取工具、注入 `Ctx`、把结果写成一行哨兵

容器执行、客户端本机执行、宿主内嵌三种形态共用这一份实现；宿主只负责把身份和
密钥注入进来，并把 `apexpilot_ext` 这个名字再导出一次（插件作者看到的是短名）。

## 入口

先读 `__init__.py`（对外面），再看 `tool.py`；`static.py` 是运行期的静态镜像
（AST 版 Schema 推导，两边规则由 `tests/test_plugin_static.py` 的一致性用例钉住），
`runner.py` 只在排查「插件在本机跑不起来」时看。

## 不做什么

- **不是装载器**：把打包好的插件装配进 `AppContext` 的是 `kernel/plugin.py`（`PluginLoader`），
  两套契约面向不同的人（框架宿主 vs 插件作者）。
- **不做权限判断**：谁能调这个工具由执行环境（宿主 / 容器网络 / 客户端）决定。
- **不 import 宿主**：这里一旦依赖 `server.*`，插件就再也做不到「一个包拎走就能跑」。

## 依赖纪律

只允许标准库 + `apexpilot.agentkit` / `apexpilot.kernel`；唯一的三方例外是
`httpx`（`ctx.http` 里延迟 import，不用网络的插件没有它也能加载）。
`sdk/tests/test_plugin_runtime_deps.py` 扫源码守这条规则。
