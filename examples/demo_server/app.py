"""demo 应用：把 auth + http + metering 装在一起。

用途只有一个：让四件套里「试验台面板真实调用（非 mock）」有东西可调。

**它不是生产样板**：``/auth/dev-token`` 端点在生产里绝不该存在——那是把
签发权直接挂在公网上。这里保留它，是为了让面板能一键拿到 token 而不必
先去某个 IDP 注册账号。
"""

from __future__ import annotations

import secrets
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from apexpilot.adapters.http import (
    ApexHttpApp,
    Request,
    Response,
    Router,
    create_asgi_app,
    map_error,
)
from apexpilot.gateway.auth import AuthGateway, HmacTokenVerifier, RateLimit, sign_token
from apexpilot.kernel import Meter

__all__ = ("DemoBundle", "build")

#: 默认速率：突发 20 次，稳态 5 次/秒。小到能演示 429，大到不阻碍手工调试。
DEFAULT_RATE_LIMIT = RateLimit(capacity=20, refill_per_second=5.0)


@dataclass(frozen=True)
class DemoBundle:
    """装好的一整套东西。测试与面板都用它，不自己拼。"""

    app: ApexHttpApp
    gateway: AuthGateway
    meter: Meter
    router: Router
    secret: str


class _BadRequest(Exception):
    """demo 内部的参数错误，由 handler 自己翻译成 400。"""


def build(
    *,
    secret: str | None = None,
    rate_limit: RateLimit | None = DEFAULT_RATE_LIMIT,
) -> DemoBundle:
    """装配 demo 应用。

    :param secret: 不传则**每次启动随机生成**。随机而不是写死：写死的密钥进了
        仓库就等于公开密钥，那个坏习惯就是架构 §6.3 点名的「密钥默认值」问题的来源。
        代价是重启后旧 token 失效——demo 场景正好顺便演示 401。
    """
    resolved = secret or secrets.token_urlsafe(32)
    gateway = AuthGateway(HmacTokenVerifier(resolved), rate_limit=rate_limit)
    meter = Meter(max_events=200)
    router = Router()

    def healthz(_request: Request) -> Response:
        return Response.json({"ok": True, "service": "apexpilot-demo"})

    def dev_token(request: Request) -> Response:
        """签发一个开发用令牌。**公开端点，所以自己限流**。"""
        _enforce_public_limit(gateway, request)
        payload = _as_object(request.json())
        scopes = payload.get("scopes", ["chat"])
        if isinstance(scopes, str):
            scopes = [scopes]
        token = sign_token(
            resolved,
            subject=str(payload.get("sub") or "demo-user"),
            tenant=(str(payload["tenant"]) if payload.get("tenant") else None),
            scopes=scopes,
            expires_in=float(payload.get("expires_in") or 3600.0),
        )
        _record(meter, request, ok=True)
        return Response.json({"access_token": token, "token_type": "Bearer"})

    def whoami(request: Request) -> Response:
        principal = request.principal
        _record(meter, request, ok=True)
        return Response.json(
            {
                "subject": principal.subject_id,
                "tenant": principal.tenant_id,
                "scopes": sorted(principal.scopes),
                "anonymous": principal.is_anonymous,
            }
        )

    def echo(request: Request) -> Response:
        """需要 ``chat`` scope。用来演示 403 与 scope 判定。"""
        gateway.require_scope(request.principal, "chat")
        payload = _as_object(request.json())
        _record(meter, request, ok=True)
        return Response.json({"received": payload})

    def usage(_request: Request) -> Response:
        totals = meter.totals()
        entries = meter.entries()
        return Response.json(
            {
                "totals": {
                    "calls": totals.calls,
                    "failures": totals.failures,
                    "tokens": totals.total_tokens,
                    "duration": round(totals.duration, 4),
                },
                "by_route": [
                    {
                        "name": entry.name,
                        "calls": entry.total.calls,
                        "failures": entry.total.failures,
                    }
                    for entry in entries
                    if entry.kind == "http"
                ],
                "dropped": meter.dropped,
            }
        )

    router.get("/healthz", healthz)
    router.post("/auth/dev-token", dev_token)
    router.get("/auth/whoami", whoami)
    router.post("/echo", echo)
    router.get("/usage", usage)

    app = create_asgi_app(
        router=router,
        auth=gateway,
        # dev-token 必须匿名可达，否则面板无从拿到第一个 token
        public_paths=("/auth/dev-token",),
        state={"meter": meter, "gateway": gateway},
        # demo 自己的参数错误映射成 400；不映射的话会落到默认的 500——
        # 「客户端传错了」和「服务端炸了」是两回事，混在一起会让排障方向完全错
        error_mapper=_map_demo_error,
    )
    return DemoBundle(app=app, gateway=gateway, meter=meter, router=router, secret=resolved)


def _enforce_public_limit(gateway: AuthGateway, request: Request) -> None:
    """公开端点绕过了认证，也就绕过了认证里的限流，得自己补一道。"""
    limiter = gateway.limiter
    if limiter is not None:
        limiter.allow(gateway.rate_key(None, ip=request.client_ip()))


def _as_object(payload: Any) -> Mapping[str, Any]:
    if payload is None:
        return {}
    if not isinstance(payload, Mapping):
        raise _BadRequest(f"请求体应为 JSON 对象，当前是 {type(payload).__name__}")
    return payload


def _record(meter: Meter, request: Request, *, ok: bool) -> None:
    """按路由记一次用量。键用 ``METHOD path``，方便面板按端点看调用量。"""
    meter.record_usage(
        "http",
        f"{request.method} {request.path}",
        calls=1,
        ok=ok,
        tenant=getattr(request.principal, "tenant_id", None) or "",
        user=getattr(request.principal, "subject_id", None) or "",
    )


def _map_demo_error(exc: BaseException) -> Response:
    if isinstance(exc, _BadRequest):
        return Response.error(400, "bad_request", str(exc))
    return map_error(exc)
