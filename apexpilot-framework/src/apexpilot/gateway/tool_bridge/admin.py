"""ToolBridge 自带的管理面板：SDK 使用者启服务即可见、可管理接口声明。

## 为什么放在 SDK 里而不是宿主

宿主（dashboard）的管理页面向的是「装了一整套桌面应用」的人；而 SDK 的使用者只是
``pip install`` 之后写个服务。他们同样需要把「几个 HTTP 接口变成工具」，却拿不到
宿主的页面。所以这里给一个**只用标准库、可挂载**的轻量版：不引入前端构建链，
页面是一份内联 HTML + 原生 JS，数据走同进程的 JSON 端点。

## 三条硬约束（与 SDK 其他部分一致）

1. **只用标准库**：页面不用 Vue/React，不用模板引擎，全部内联；import 不读文件、
   不建连接，构造后才碰磁盘。
2. **写操作默认关闭**。挂上就暴露「增删接口」等于给攻击者一个改工具表的入口。
   ``allow_write=False`` 时**根本不注册**写路由（404 而不是 403）——攻击面为零，
   而不是靠一个布尔判断挡。
3. **页面不内联任何用户数据**：声明内容一律经 ``textContent`` 写入，避免把接口描述
   里的 ``<script>`` 变成 XSS。

## 用法

```python
from apexpilot.adapters.http import Router, create_asgi_app
from apexpilot.gateway.tool_bridge.admin import JsonFileToolSpecStore, install_tool_admin

router = Router()
store = JsonFileToolSpecStore("~/.apexpilot/tool_specs.json")
install_tool_admin(router, store=store, allow_write=True)   # 访问 /_tools

app = create_asgi_app(router=router)   # 没配 auth 时页面直接可见
```

配了 ``auth`` 时，``/_tools`` 会和其他路由一样先过认证；想让它公开，把路径加进
``public_paths``，但管理面板公开等于把工具表交给任何人，通常不该这么做。

## 仓库可以是异步的

``ToolSpecStore`` 是**同步**协议，但真实宿主的仓库常常只有异步会话（例如
FastAPI + ``async_sessionmaker``）。协议只约束「有 ``list``/``upsert``/``delete``
这三个方法」，并不约束它们是不是协程函数——处理函数统一 ``await`` 返回值，
同步实现（直接返回列表）与异步实现（返回协程）都能用。

为什么不让异步宿主自己去桥接（``run_coroutine_threadsafe`` / 线程里 ``asyncio.run``）：
异步引擎的连接是事件循环绑定的，换个线程/新循环再取池化连接会抛
``Future attached to a different loop``；而桥接又必须阻塞一个线程池线程去等主循环。
把「等」放在处理函数里一层 ``await``，比在每个宿主里各写一遍桥接安全得多。

异步仓库实现 ``AsyncToolSpecStore``（形状相同，签名是 ``async def``）：

```python
class SqlToolSpecStore:                     # 宿主自己的实现
    async def list(self): ...
    async def upsert(self, spec): ...
    async def delete(self, tool_id): ...
```

## 仓库可以顺便说一句话

宿主常常比 SDK 更清楚「这个仓库的写入会落到哪」（例如写进哪个连接器、要不要自动建一个）。
给仓库加一个可选的 ``describe()``（同步或异步都行），面板会把它显示在页面横幅上：

```python
class SqlToolSpecStore:
    ...
    async def describe(self) -> str:
        return "新增接口会落到连接器「自定义接口」"
```

``describe`` 不属于 ``ToolSpecStore`` 协议——没有这个方法的仓库一切照旧，
响应里也就不会出现 ``notice`` 字段。
"""

from __future__ import annotations

import inspect
import json
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import TYPE_CHECKING, Any, Protocol, TypeAlias, runtime_checkable

from .policy import BridgePolicy
from .spec import HttpToolSpec

if TYPE_CHECKING:
    # 仅类型检查可见：运行时绝不导入 adapters.http（否则 ``import gateway`` 会把
    # agentkit 一起拉进来，破坏架构 R3 的隔离约束）。
    from ...adapters.http.router import Router
    from ...adapters.http.types import Request

__all__ = (
    "ADMIN_HTML",
    "AsyncToolSpecStore",
    "JsonFileToolSpecStore",
    "MemoryToolSpecStore",
    "ToolSpecStore",
    "ToolSpecStoreLike",
    "install_tool_admin",
    "spec_from_dict",
    "spec_to_dict",
    "tool_admin_paths",
    "tool_admin_routes",
)

DEFAULT_PREFIX = "/_tools"


# ── 存储 ────────────────────────────────────────────────────────────


@runtime_checkable
class ToolSpecStore(Protocol):
    """同步声明仓库。SDK 只定协议，落哪由使用方决定（内存 / 文件 / 自己的 DB）。"""

    def list(self) -> list[HttpToolSpec]: ...

    def upsert(self, spec: HttpToolSpec) -> None: ...

    def delete(self, tool_id: str) -> bool: ...


@runtime_checkable
class AsyncToolSpecStore(Protocol):
    """异步声明仓库：同一份协议，方法改成协程。

    给「只有异步会话可用」的宿主（FastAPI + ``async_sessionmaker`` 最典型）。
    面板处理函数会 ``await`` 每个返回值，因此同步/异步实现可以混用，
    不需要宿主自己写「线程里跑协程」的桥接。
    """

    async def list(self) -> list[HttpToolSpec]: ...

    async def upsert(self, spec: HttpToolSpec) -> None: ...

    async def delete(self, tool_id: str) -> bool: ...


#: 面板接受的两类仓库。写在函数签名里给使用方看清楚「异步也认」。
ToolSpecStoreLike: TypeAlias = ToolSpecStore | AsyncToolSpecStore


async def call_store(fn: Callable[..., Any], *args: Any) -> Any:
    """调用仓库方法，同步返回值与协程返回值都归一成「等到的结果」。

    只做一层 ``await``，不重试、不吞异常：仓库报错应当直接冒到处理函数，
    由它翻成 4xx/5xx（吞掉会让页面显示「保存成功」而数据没落库）。
    """
    result = fn(*args)
    if inspect.isawaitable(result):
        result = await result
    return result


async def _store_notice(store: ToolSpecStoreLike) -> str:
    """取仓库自带的说明文案（可选能力，没有就返回空串）。

    为什么是鸭子类型而不是协议方法：这条文案纯属「宿主知道自己多了什么，
    顺便告诉用户一句」，不该逼每个仓库都实现。宿主想说明就加个 ``describe()``。
    文案只走 JSON、由页面 ``textContent`` 写入，不进 HTML（防 XSS）。
    """
    describe = getattr(store, "describe", None)
    if describe is None:
        return ""
    text = await call_store(describe)
    return str(text or "").strip()


class MemoryToolSpecStore:
    """进程内存储。重启即空，适合试玩与测试。"""

    __slots__ = ("_specs",)

    def __init__(self, specs: Sequence[HttpToolSpec] = ()) -> None:
        self._specs: dict[str, HttpToolSpec] = {spec.tool_id: spec for spec in specs}

    def list(self) -> list[HttpToolSpec]:
        return list(self._specs.values())

    def upsert(self, spec: HttpToolSpec) -> None:
        self._specs[spec.tool_id] = spec

    def delete(self, tool_id: str) -> bool:
        return self._specs.pop(tool_id, None) is not None


class JsonFileToolSpecStore:
    """JSON 文件存储（只用标准库）。构造时不读文件，首次 ``list`` 才加载。

    写入用「临时文件 + 替换」，避免写一半进程被杀留下半个 JSON 把下次启动搞挂。
    """

    __slots__ = ("_path", "_specs", "_loaded")

    def __init__(self, path: str | Path) -> None:
        self._path = Path(path).expanduser()
        self._specs: dict[str, HttpToolSpec] = {}
        self._loaded = False

    def _ensure_loaded(self) -> None:
        if self._loaded:
            return
        self._loaded = True
        if not self._path.exists():
            return
        try:
            raw = json.loads(self._path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            # 文件损坏不该让服务起不来：按空仓库继续，用户可以在页面上重建。
            return
        items = raw.get("tools") if isinstance(raw, dict) else raw
        if not isinstance(items, list):
            return
        for item in items:
            if not isinstance(item, dict):
                continue
            try:
                spec = spec_from_dict(item)
            except ValueError:
                continue
            self._specs[spec.tool_id] = spec

    def _flush(self) -> None:
        payload = {"tools": [spec_to_dict(spec) for spec in self._specs.values()]}
        self._path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self._path.with_suffix(self._path.suffix + ".tmp")
        tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
        tmp.replace(self._path)

    def list(self) -> list[HttpToolSpec]:
        self._ensure_loaded()
        return list(self._specs.values())

    def upsert(self, spec: HttpToolSpec) -> None:
        self._ensure_loaded()
        self._specs[spec.tool_id] = spec
        self._flush()

    def delete(self, tool_id: str) -> bool:
        self._ensure_loaded()
        removed = self._specs.pop(tool_id, None) is not None
        if removed:
            self._flush()
        return removed


# ── 序列化 ──────────────────────────────────────────────────────────


def spec_to_dict(spec: HttpToolSpec) -> dict[str, Any]:
    """声明 → JSON。不含凭证：``headers`` 按约定只放非敏感头。"""
    return {
        "tool_id": spec.tool_id,
        "method": spec.method,
        "url": spec.url,
        "description": spec.description,
        "parameters": dict(spec.parameters),
        "required": list(spec.required),
        "query_params": list(spec.query_params),
        "body_params": list(spec.body_params),
        "timeout": spec.timeout,
        "response_path": spec.response_path,
        "headers": dict(spec.headers),
    }


def spec_from_dict(payload: Mapping[str, Any]) -> HttpToolSpec:
    """JSON → 声明。字段名只认显式声明，不做别名猜测（写错应 400 而不是静默丢字段）。"""
    return HttpToolSpec(
        tool_id=str(payload.get("tool_id") or ""),
        method=str(payload.get("method") or "GET"),
        url=str(payload.get("url") or ""),
        description=str(payload.get("description") or ""),
        parameters=payload.get("parameters") or {},
        required=tuple(payload.get("required") or ()),
        query_params=tuple(payload.get("query_params") or ()),
        body_params=tuple(payload.get("body_params") or ()),
        timeout=payload.get("timeout"),
        response_path=payload.get("response_path"),
        headers=payload.get("headers") or {},
    )


# ── 路由 ────────────────────────────────────────────────────────────


def _base_path(prefix: str) -> str:
    """校验并归一化前缀：必须以 ``/`` 开头，且不能就是根 ``/``。

    ``"/"`` 归一化后是空串，会注册出 ``""`` 这种非法路径，所以一并拒掉。
    路由构造与 ``tool_admin_paths`` 共用这一处，免得两边对「合法前缀」的理解漂移
    ——白名单是按精确匹配放行的，差一个字符就是「页面打不开」或「页面意外公开」。
    """
    if not prefix.startswith("/"):
        raise ValueError(f"prefix 必须以 / 开头，当前为 {prefix!r}")
    base = prefix.rstrip("/")
    if not base:
        raise ValueError(f"prefix 不能是根路径，当前为 {prefix!r}")
    return base


def tool_admin_routes(
    store: ToolSpecStoreLike,
    *,
    prefix: str = DEFAULT_PREFIX,
    allow_write: bool = False,
    policy: BridgePolicy | None = None,
) -> Router:
    """构造管理面板路由。

    :param store: 声明仓库。同步实现（直接返回）与异步实现（返回协程）都认。
    :param allow_write: 是否注册写操作（POST/DELETE）。默认 ``False`` 时这些路由
        **不存在**，请求得到 404——不暴露比暴露后再拒绝更安全。
    :param policy: 只用于页面展示白名单与允许方法；不传就显示「未配置」。
    """
    base = _base_path(prefix)

    # 延迟导入：``gateway`` 不允许在 import 期把 ``adapters.http``（及其下游
    # ``agentkit``）拉进来（架构 R3，由 test_tool_bridge 的隔离用例钉住）。
    from ...adapters.http.router import Router
    from ...adapters.http.types import Response

    def _state() -> dict[str, Any]:
        return {
            "writable": allow_write,
            "policy": {
                "allowed_hosts": list(policy.allowed_hosts) if policy else [],
                "allowed_methods": list(policy.allowed_methods) if policy else [],
            },
        }

    def page(request: Request) -> Response:
        return Response(
            status=200,
            body=ADMIN_HTML.encode("utf-8"),
            headers={"content-type": "text/html; charset=utf-8", "cache-control": "no-store"},
        )

    async def list_specs(request: Request) -> Response:
        payload = _state()
        payload["specs"] = [spec_to_dict(spec) for spec in await call_store(store.list)]
        # 可选能力：仓库可以自带一句说明（例如「新增会落到哪个连接器」）。
        # 没有就不出现在响应里——协议不强制，页面按有无渲染。
        notice = await _store_notice(store)
        if notice:
            payload["notice"] = notice
        return Response.json(payload, headers={"cache-control": "no-store"})

    router = Router()
    router.get(base, page)
    router.get(f"{base}/api/specs", list_specs)

    if not allow_write:
        return router

    async def upsert_spec(request: Request) -> Response:
        try:
            payload = request.json()
        except ValueError as exc:
            return Response.error(400, "invalid_json", str(exc))
        if not isinstance(payload, dict):
            return Response.error(400, "invalid_spec", "请求体必须是 JSON 对象")
        try:
            spec = spec_from_dict(payload)
        except ValueError as exc:
            return Response.error(400, "invalid_spec", str(exc))
        # 写前先按策略校验：不允许的接口不该进仓库，否则页面上「存好了」但一调就被拒。
        if policy is not None:
            try:
                policy.check(tool_id=spec.tool_id, method=spec.method, url=spec.url)
            except Exception as exc:  # noqa: BLE001 - 策略异常统一转 422
                return Response.error(422, "policy_rejected", str(exc))
        await call_store(store.upsert, spec)
        count = len(await call_store(store.list))
        return Response.json({"spec": spec_to_dict(spec), "count": count})

    async def delete_spec(request: Request) -> Response:
        tool_id = request.query.get("tool_id") or ""
        if not tool_id:
            return Response.error(400, "invalid_spec", "需要 tool_id 查询参数")
        if not await call_store(store.delete, tool_id):
            return Response.error(404, "not_found", f"工具 {tool_id} 不存在")
        count = len(await call_store(store.list))
        return Response.json({"removed": tool_id, "count": count})

    router.post(f"{base}/api/specs", upsert_spec)
    router.add("DELETE", f"{base}/api/specs", delete_spec)
    return router


def tool_admin_paths(prefix: str = DEFAULT_PREFIX) -> tuple[str, ...]:
    """该前缀下会注册的路径。给宿主配置认证白名单用（``public_paths`` 是精确匹配）。

    与 :func:`tool_admin_routes` 共用同一套前缀校验：前缀写错时这里就报错，
    而不是安静地返回一串永远不会被命中的白名单条目。
    """
    base = _base_path(prefix)
    return (base, f"{base}/api/specs")


def install_tool_admin(
    target: Router,
    *,
    store: ToolSpecStoreLike,
    prefix: str = DEFAULT_PREFIX,
    allow_write: bool = False,
    policy: BridgePolicy | None = None,
) -> Router:
    """把管理面板路由装进**已有的** Router，返回同一个 Router（一行接入）。

    ``create_asgi_app`` 只接受一个 Router，所以业务路由与面板路由必须落在同一张表上。
    """
    admin = tool_admin_routes(store, prefix=prefix, allow_write=allow_write, policy=policy)
    for route in admin.routes():
        target.add(route.method, route.path, route.handler)
    return target


# ── 页面 ────────────────────────────────────────────────────────────

#: 单文件页面。无构建、无外链、无内联用户数据（声明内容一律 textContent 写入）。
ADMIN_HTML = """<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>ToolBridge 接口管理</title>
<style>
:root{--bg:#fff;--fg:#1f2328;--mut:#6b7280;--bd:#e5e7eb;--card:#f9fafb;--acc:#2563eb;--danger:#dc2626;--warn:#b45309}
@media(prefers-color-scheme:dark){:root{--bg:#0d1117;--fg:#e6edf3;--mut:#8b949e;--bd:#30363d;--card:#161b22;--acc:#58a6ff;--danger:#f85149;--warn:#d29922}}
*{box-sizing:border-box}
body{margin:0;background:var(--bg);color:var(--fg);font:14px/1.6 -apple-system,BlinkMacSystemFont,"Segoe UI",Roboto,"PingFang SC","Microsoft YaHei",sans-serif}
.wrap{max-width:960px;margin:0 auto;padding:28px 20px 64px}
h1{font-size:18px;font-weight:600;margin:0 0 4px}
.sub{color:var(--mut);font-size:13px;margin:0 0 20px}
.banner{border:1px solid var(--bd);background:var(--card);border-radius:8px;padding:10px 12px;font-size:13px;color:var(--mut);margin-bottom:18px}
.banner b{color:var(--warn);font-weight:500}
h2{font-size:14px;font-weight:600;margin:24px 0 10px;display:flex;align-items:center;gap:8px}
table{width:100%;border-collapse:collapse;font-size:13px}
th,td{text-align:left;padding:8px 10px;border-bottom:1px solid var(--bd);vertical-align:top}
th{color:var(--mut);font-weight:500;font-size:12px}
code{font-family:ui-monospace,SFMono-Regular,Menlo,monospace;font-size:12px;background:var(--card);padding:1px 5px;border-radius:4px}
.mono{font-family:ui-monospace,SFMono-Regular,Menlo,monospace;font-size:12px;word-break:break-all}
.empty{color:var(--mut);padding:18px 0;font-size:13px}
button{font:inherit;cursor:pointer;border-radius:6px;border:1px solid var(--bd);background:var(--card);color:var(--fg);padding:5px 10px}
button.primary{background:var(--acc);border-color:var(--acc);color:#fff}
button.link{border:none;background:none;color:var(--danger);padding:2px 0}
button.link-mini{border:none;background:none;color:var(--acc);padding:2px 0}
button:disabled{opacity:.5;cursor:not-allowed}
form{display:grid;grid-template-columns:1fr 1fr;gap:10px;margin-top:12px}
label{display:flex;flex-direction:column;gap:4px;font-size:12px;color:var(--mut)}
label.full{grid-column:1/-1}
input,select,textarea{font:inherit;font-size:13px;padding:6px 8px;border:1px solid var(--bd);border-radius:6px;background:var(--bg);color:var(--fg);width:100%}
input[readonly]{background:var(--card);color:var(--mut)}
textarea{font-family:ui-monospace,Menlo,monospace;font-size:12px;resize:vertical}
.actions{grid-column:1/-1;display:flex;gap:8px;align-items:center}
.msg{font-size:12px;color:var(--mut)}
.msg.err{color:var(--danger)}
.chips{display:flex;gap:6px;flex-wrap:wrap}
.chip{font-size:12px;border:1px solid var(--bd);border-radius:999px;padding:1px 8px;color:var(--mut)}
.toolbar{display:flex;gap:10px;align-items:center;flex-wrap:wrap;margin:18px 0 6px}
.toolbar .search{max-width:280px;flex:1}
.spacer{flex:1}
.listhead{display:flex;align-items:center;justify-content:space-between;gap:8px}
.listhead h2{margin:0}
.col-ops{width:96px}
td.ops{white-space:nowrap}
td.ops button{margin-right:8px}
td.ops button:last-child{margin-right:0}
.edithead{display:flex;align-items:center;gap:12px;margin:6px 0 4px}
.edithead h2{margin:0}
</style>
</head>
<body>
<div class="wrap">
  <h1>ToolBridge 接口管理</h1>
  <p class="sub">把 HTTP 接口声明成 Agent 可调用的工具。主机白名单、凭证注入、超时重试、响应裁剪由 ToolBridge 统一处理。</p>
  <div class="banner" id="banner"></div>

  <section id="listView">
    <div class="toolbar">
      <span class="msg">策略</span>
      <div class="chips" id="policy"></div>
      <span class="spacer"></span>
      <input id="search" class="search" placeholder="搜索工具 ID / URL / 描述" aria-label="搜索接口">
      <button id="newBtn" class="primary" hidden>新建接口</button>
    </div>
    <div class="listhead">
      <h2>已登记接口 <span class="msg" id="count"></span></h2>
    </div>
    <table>
      <thead><tr><th>工具 ID</th><th>方法 / URL</th><th>描述</th><th class="col-ops"></th></tr></thead>
      <tbody id="rows"></tbody>
    </table>
    <div class="empty" id="empty" hidden>还没有接口。点「新建接口」添加第一个。</div>
  </section>

  <section id="editView" hidden>
    <div class="edithead">
      <button id="backBtn" class="link-mini">← 返回列表</button>
      <h2 id="editTitle">新建接口</h2>
    </div>
    <form id="form">
      <label>工具 ID（点分，如 crm.get_user）<input name="tool_id" placeholder="crm.get_user" required></label>
      <label>方法<select name="method"><option>GET</option><option>POST</option><option>PUT</option><option>PATCH</option><option>DELETE</option></select></label>
      <label class="full">URL（可含 {id} 路径参数）<input name="url" placeholder="https://api.example.com/users/{id}" required></label>
      <label class="full">描述<input name="description" placeholder="按 ID 查用户"></label>
      <label class="full">参数 JSON<textarea name="parameters" rows="5" placeholder='更多提示：{"id":{"type":"string"}}'></textarea></label>
      <label>必填参数（逗号分隔）<input name="required" placeholder="id"></label>
      <label>query 参数（逗号分隔）<input name="query_params" placeholder="fields,lang"></label>
      <label>body 参数（逗号分隔）<input name="body_params" placeholder="name,email"></label>
      <label>响应裁剪路径<input name="response_path" placeholder="data.user（留空返回完整响应）"></label>
      <div class="actions"><button type="submit" class="primary">保存</button><span class="msg" id="formMsg"></span></div>
    </form>
  </section>
</div>
<script>
(function(){
  var BASE = location.pathname;
  while (BASE.length > 1 && BASE.charAt(BASE.length - 1) === '/') BASE = BASE.slice(0, -1);
  var $ = function(id){ return document.getElementById(id); };
  var state = { writable: false, specs: [], keyword: '', loaded: false };

  function el(tag, cls, text){
    var n = document.createElement(tag);
    if (cls) n.className = cls;
    if (text !== undefined) n.textContent = text;
    return n;
  }

  function renderPolicy(p){
    var box = $('policy');
    box.textContent = '';
    var hosts = (p && p.allowed_hosts) || [];
    var methods = (p && p.allowed_methods) || [];
    if (!hosts.length) box.appendChild(el('span','chip','主机白名单：未配置（全部拒绝）'));
    hosts.forEach(function(h){ box.appendChild(el('span','chip','主机 ' + h)); });
    methods.forEach(function(m){ box.appendChild(el('span','chip',m)); });
  }

  function renderBanner(d){
    var box = $('banner');
    box.textContent = '';
    if (d.writable) {
      box.appendChild(el('span', null, '写操作已开启：本页可以增删接口声明。请确保该路径在认证之后。'));
    } else {
      box.appendChild(el('span', null, '只读模式：'));
      box.appendChild(el('b', null, '写操作未开启'));
      box.appendChild(el('span', null, '（挂载时传 allow_write=True 才能在此增删）。'));
    }
    if (d.notice) {
      var note = el('div', null, d.notice);
      note.style.marginTop = '6px';
      box.appendChild(note);
    }
  }

  function filtered(){
    var kw = state.keyword.trim().toLowerCase();
    if (!kw) return state.specs;
    return state.specs.filter(function(s){
      return (s.tool_id || '').toLowerCase().indexOf(kw) >= 0
          || (s.url || '').toLowerCase().indexOf(kw) >= 0
          || (s.description || '').toLowerCase().indexOf(kw) >= 0;
    });
  }

  function renderRows(){
    var rows = $('rows');
    rows.textContent = '';
    var list = filtered();
    var kw = state.keyword.trim();
    $('count').textContent = state.specs.length
      ? '共 ' + state.specs.length + ' 个' + (kw ? '，匹配 ' + list.length + ' 个' : '')
      : '';
    $('empty').hidden = list.length > 0;
    $('empty').textContent = state.specs.length
      ? '没有匹配的接口'
      : '还没有接口。点「新建接口」添加第一个。';
    list.forEach(function(s){
      var tr = el('tr');
      var td1 = el('td'); td1.appendChild(el('code', null, s.tool_id)); tr.appendChild(td1);
      var td2 = el('td');
      td2.appendChild(el('div', 'mono', s.method + ' ' + s.url));
      if (s.response_path) td2.appendChild(el('div', 'msg', '裁剪: ' + s.response_path));
      tr.appendChild(td2);
      tr.appendChild(el('td', 'msg', s.description || '—'));
      var td4 = el('td', 'ops');
      if (state.writable) {
        var edit = el('button', 'link-mini', '编辑');
        edit.onclick = function(){ location.hash = '#/edit?tool_id=' + encodeURIComponent(s.tool_id); };
        td4.appendChild(edit);
        var del = el('button', 'link', '删除');
        del.onclick = function(){ remove(s.tool_id); };
        td4.appendChild(del);
      }
      tr.appendChild(td4);
      rows.appendChild(tr);
    });
  }

  function fillForm(spec){
    var f = $('form');
    var isEdit = !!spec;
    f.reset();
    f.tool_id.readOnly = isEdit;
    if (isEdit) {
      f.tool_id.value = spec.tool_id || '';
      f.method.value = spec.method || 'GET';
      f.url.value = spec.url || '';
      f.description.value = spec.description || '';
      var params = spec.parameters || {};
      f.parameters.value = Object.keys(params).length ? JSON.stringify(params, null, 2) : '';
      f.required.value = (spec.required || []).join(',');
      f.query_params.value = (spec.query_params || []).join(',');
      f.body_params.value = (spec.body_params || []).join(',');
      f.response_path.value = spec.response_path || '';
    }
    $('editTitle').textContent = isEdit ? '编辑接口：' + spec.tool_id : '新建接口';
    $('formMsg').className = 'msg';
    $('formMsg').textContent = '';
  }

  function showList(){
    $('listView').hidden = false;
    $('editView').hidden = true;
    renderRows();
  }

  function showEdit(){
    if (!state.writable) { location.hash = '#/list'; return; }
    var hash = location.hash || '';
    var q = hash.indexOf('?') >= 0 ? hash.slice(hash.indexOf('?') + 1) : '';
    var toolId = '';
    q.split('&').forEach(function(part){
      var kv = part.split('=');
      if (kv[0] === 'tool_id' && kv.length > 1) toolId = decodeURIComponent(kv.slice(1).join('='));
    });
    var spec = null;
    if (toolId) {
      for (var i = 0; i < state.specs.length; i++) {
        if (state.specs[i].tool_id === toolId) { spec = state.specs[i]; break; }
      }
      if (!spec) { location.hash = '#/list'; return; }
    }
    fillForm(spec);
    $('listView').hidden = true;
    $('editView').hidden = false;
  }

  function route(){
    var hash = location.hash || '';
    if (hash.indexOf('#/edit') === 0) showEdit();
    else showList();
  }

  function load(){
    return fetch(BASE + '/api/specs').then(function(r){ return r.json(); }).then(function(d){
      state.writable = !!d.writable;
      state.specs = d.specs || [];
      state.loaded = true;
      $('newBtn').hidden = !state.writable;
      renderBanner(d);
      renderPolicy(d.policy);
      renderRows();
    }).catch(function(e){
      $('banner').textContent = '加载失败：' + e;
    });
  }

  function remove(toolId){
    if (!confirm('删除接口 ' + toolId + '？')) return;
    fetch(BASE + '/api/specs?tool_id=' + encodeURIComponent(toolId), { method: 'DELETE' })
      .then(function(r){ return r.json().then(function(d){ return { ok: r.ok, d: d }; }); })
      .then(function(res){
        if (!res.ok) { alert('删除失败：' + (res.d.error ? res.d.error.message : res.d.detail || '未知错误')); return; }
        load();
      });
  }

  $('search').addEventListener('input', function(ev){
    state.keyword = ev.target.value || '';
    renderRows();
  });

  $('newBtn').addEventListener('click', function(){ location.hash = '#/edit'; });
  $('backBtn').addEventListener('click', function(){ location.hash = '#/list'; });

  $('form').addEventListener('submit', function(ev){
    ev.preventDefault();
    var f = ev.target;
    var params = {};
    var raw = f.parameters.value.trim();
    if (raw) {
      try { params = JSON.parse(raw); }
      catch (e) { $('formMsg').className = 'msg err'; $('formMsg').textContent = '参数不是合法 JSON'; return; }
    }
    var split = function(v){ return v ? v.split(',').map(function(x){ return x.trim(); }).filter(Boolean) : []; };
    var payload = {
      tool_id: f.tool_id.value.trim(),
      method: f.method.value,
      url: f.url.value.trim(),
      description: f.description.value.trim(),
      parameters: params,
      required: split(f.required.value),
      query_params: split(f.query_params.value),
      body_params: split(f.body_params.value),
      response_path: f.response_path.value.trim() || null
    };
    $('formMsg').className = 'msg';
    $('formMsg').textContent = '保存中…';
    fetch(BASE + '/api/specs', {
      method: 'POST',
      headers: { 'content-type': 'application/json' },
      body: JSON.stringify(payload)
    }).then(function(r){ return r.json().then(function(d){ return { ok: r.ok, d: d }; }); })
      .then(function(res){
        if (!res.ok) {
          $('formMsg').className = 'msg err';
          $('formMsg').textContent = '保存失败：' + (res.d.error ? res.d.error.message : res.d.detail || '未知错误');
          return;
        }
        location.hash = '#/list';
        load();
      }).catch(function(e){
        $('formMsg').className = 'msg err';
        $('formMsg').textContent = '保存失败：' + e;
      });
  });

  window.addEventListener('hashchange', route);
  load().then(route);
})();
</script>
</body>
</html>
"""
