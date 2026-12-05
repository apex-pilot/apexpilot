"""：一进程多 app 实例隔离。

覆盖六项隔离矩阵中 可判定的部分：

- 事件总线：A 订阅、B 不订阅 → A 发布时 B 的处理器零调用
- 工具注册表：同名工具互不覆盖；同一 app 内重名拒绝
- 策略 / 任务队列 / 会话池：容器归属各自 app
- 模型缓存：A 的缓存不命中 B
- 生命周期：A 的 shutdown 不影响 B

判定口径见 ``apexpilot.kernel.context`` 模块 docstring。
"""

from __future__ import annotations

import pytest

from apexpilot.kernel import SUPPORTED_ABI, Action, Principal, Settings, create_app
from apexpilot.kernel.errors import AppStateError, DuplicateToolError, ToolNotFoundError

#: 宿主 ABI 从代码常量派生：抬 minor 时不必回来改每一处测试
_HOST_ABI = f"{SUPPORTED_ABI[0]}.{SUPPORTED_ABI[1]}"


def _settings(app_name: str) -> Settings:
    return Settings(
        app_name=app_name,
        env="test",
        debug=False,
        log_level="INFO",
        abi_version=_HOST_ABI,
    )


# ------------------------------------------------------------------ 双 app 隔离总用例
def test_two_apps_isolated() -> None:
    """事件、工具、缓存三项隔离一次断言完。"""
    a = create_app(_settings("iso-a"))
    b = create_app(_settings("iso-b"))

    # 事件总线隔离
    hits: list[str] = []
    a.ctx.event_bus.subscribe("x", lambda event: hits.append("a"))
    b.ctx.event_bus.publish("x", {})
    a.ctx.event_bus.publish("x", {})
    assert hits == ["a"]  # B 发布不影响 A 的计数，A 只收到自己那次

    # 工具注册表隔离
    a.ctx.tool_registry.register("tools.search", lambda q: "A")
    b.ctx.tool_registry.register("tools.search", lambda q: "B")
    assert a.ctx.tool_registry.get("tools.search")("q") == "A"
    assert b.ctx.tool_registry.get("tools.search")("q") == "B"

    # 模型缓存隔离
    a.ctx.model_cache["k"] = 1
    assert "k" not in b.ctx.model_cache


# ---------------------------------------------------------------------- 事件总线
def test_event_handler_of_other_app_is_never_called() -> None:
    a = create_app(_settings("evt-a"))
    b = create_app(_settings("evt-b"))

    calls: list[str] = []

    def handler_b(event: object) -> None:
        calls.append("b")

    b.ctx.event_bus.subscribe("topic.y", handler_b)
    a.ctx.event_bus.subscribe("topic.y", lambda event: calls.append("a"))

    event_a = a.ctx.event_bus.publish("topic.y", {"n": 1})
    assert event_a.type == "topic.y"
    # 事件上带的是 A 的 app_id：B 的处理器从未被触发
    assert event_a.app_id == a.ctx.app_id
    assert calls == ["a"]
    # B 的总线里始终只有它自己那一个处理器，且从未被 A 触发
    event_b = b.ctx.event_bus.publish("topic.y", {"n": 2})
    assert event_b.app_id == b.ctx.app_id
    assert calls == ["a", "b"]

    b.ctx.event_bus.unsubscribe("topic.y", handler_b)
    b.ctx.event_bus.publish("topic.y", {})
    assert calls == ["a", "b"]  # 取消订阅后不再投递


def test_event_bus_instances_are_distinct_objects() -> None:
    a = create_app(_settings("evt-c"))
    b = create_app(_settings("evt-d"))
    assert a.ctx.event_bus is not b.ctx.event_bus
    assert a.ctx.event_bus.app_id != b.ctx.event_bus.app_id


# -------------------------------------------------------------------- 工具注册表
def test_same_tool_name_in_same_app_is_rejected() -> None:
    a = create_app(_settings("tool-a"))
    a.ctx.tool_registry.register("tools.search", lambda q: "A")
    with pytest.raises(DuplicateToolError):
        a.ctx.tool_registry.register("tools.search", lambda q: "A2")


def test_missing_tool_raises_and_find_returns_none() -> None:
    a = create_app(_settings("tool-b"))
    with pytest.raises(ToolNotFoundError):
        a.ctx.tool_registry.get("tools.nope")
    assert a.ctx.tool_registry.find("tools.nope") is None


def test_tool_registry_decorator_and_names_are_per_app() -> None:
    a = create_app(_settings("tool-c"))
    b = create_app(_settings("tool-d"))

    @a.ctx.tool_registry.tool("tools.echo")
    def echo(text: str) -> str:
        return text

    assert a.ctx.tool_registry.names() == ("tools.echo",)
    assert b.ctx.tool_registry.names() == ()
    assert "tools.echo" in a.ctx.tool_registry
    assert "tools.echo" not in b.ctx.tool_registry
    assert echo("hi") == "hi"


# ------------------------------------------------------ 策略 / 任务队列 / 会话池 归属
def test_policy_is_per_app() -> None:
    a = create_app(_settings("pol-a"))
    b = create_app(_settings("pol-b"))
    assert a.ctx.policy is not b.ctx.policy
    # 策略只认得自己的 app_id —— 判定不可能读到对方的配置
    assert a.ctx.policy.app_id == a.ctx.app_id
    assert b.ctx.policy.app_id == b.ctx.app_id
    # 未配置任何规则时判定为拒绝——不做“默认放行”
    decision = a.ctx.policy.evaluate(Principal(subject_id="u1"), Action(resource="r1", verb="read"))
    assert decision.allowed is False
    assert decision.reason


def test_task_queue_is_not_shared() -> None:
    a = create_app(_settings("queue-a"))
    b = create_app(_settings("queue-b"))

    a.ctx.task_queue.submit({"task": "only-for-a"})
    assert a.ctx.task_queue.depth() == 1
    assert b.ctx.task_queue.depth() == 0
    assert b.ctx.task_queue.take() is None  # B 消费不到 A 的任务
    assert a.ctx.task_queue.take() == {"task": "only-for-a"}


def test_session_provider_belongs_to_each_app() -> None:
    class _Provider:
        def __init__(self, tag: str) -> None:
            self.tag = tag

        def session(self) -> str:
            return self.tag

    provider_a, provider_b = _Provider("a"), _Provider("b")
    a = create_app(_settings("sess-a"), session_provider=provider_a)
    b = create_app(_settings("sess-b"), session_provider=provider_b)

    assert a.ctx.session_provider is provider_a
    assert b.ctx.session_provider is provider_b
    assert a.ctx.session_provider.session() == "a"

    # 默认不注入时为 None：内核不需要会话池也能构建
    c = create_app(_settings("sess-c"))
    assert c.ctx.session_provider is None


# ---------------------------------------------------------------------- 模型缓存
def test_model_cache_isolated() -> None:
    a = create_app(_settings("cache-a"))
    b = create_app(_settings("cache-b"))
    assert a.ctx.model_cache is not b.ctx.model_cache

    a.ctx.model_cache["model:gpt"] = "client-a"
    assert "model:gpt" not in b.ctx.model_cache
    b.ctx.model_cache["model:gpt"] = "client-b"
    assert a.ctx.model_cache["model:gpt"] == "client-a"


# ----------------------------------------------------------------- 生命周期隔离
def test_shutdown_one_does_not_affect_other() -> None:
    a = create_app(_settings("down-a"))
    b = create_app(_settings("down-b"))

    seen: list[str] = []
    b.ctx.event_bus.subscribe("y", lambda event: seen.append("b"))
    a.startup()
    b.startup()

    a.shutdown()
    assert a.is_shutdown and not a.is_started
    assert b.is_started and not b.is_shutdown

    # B 仍然完全可用（事件、工具、队列、缓存）
    assert b.ctx.event_bus.publish("y", {}) is not None
    assert seen == ["b"]
    b.ctx.tool_registry.register("tools.after.a.shutdown", lambda: "ok")
    assert b.ctx.tool_registry.get("tools.after.a.shutdown")() == "ok"
    assert b.ctx.task_queue.submit("t") == 1
    b.ctx.model_cache["k"] = 1
    assert b.ctx.model_cache["k"] == 1

    b.shutdown()


def test_shutdown_is_idempotent_and_releases_only_own_state() -> None:
    a = create_app(_settings("down-c"))
    b = create_app(_settings("down-d"))
    b.ctx.event_bus.subscribe("z", lambda event: None)

    a.ctx.event_bus.subscribe("z", lambda event: None)
    a.ctx.model_cache["k"] = 1

    a.shutdown()
    a.shutdown()  # 幂等：重复调用不报错
    assert len(a.ctx.event_bus) == 0
    assert a.ctx.model_cache == {}

    # B 的订阅没被 A 的 shutdown 动过
    assert len(b.ctx.event_bus) == 1


def test_startup_after_shutdown_is_rejected() -> None:
    a = create_app(_settings("down-e"))
    a.startup()
    a.startup()  # 幂等
    assert a.is_started is True
    a.shutdown()
    with pytest.raises(AppStateError):
        a.startup()


def test_context_manager_lifecycle() -> None:
    with create_app(_settings("ctx-mgr")) as app:
        assert app.is_started is True
    assert app.is_shutdown is True


# --------------------------------------------------------------------- 实例标识
def test_app_ids_are_unique_per_instance() -> None:
    apps = [create_app(_settings("same-name")) for _ in range(3)]
    assert len({app.ctx.app_id for app in apps}) == 3
    assert all(app.ctx.app_id.startswith("same-name-") for app in apps)

    pinned = create_app(_settings("pinned"), app_id="fixed-id")
    assert pinned.ctx.app_id == "fixed-id"


def test_no_shared_container_between_instances() -> None:
    a = create_app(_settings("share-a"))
    b = create_app(_settings("share-b"))
    for attr in ("event_bus", "tool_registry", "policy", "task_queue", "model_cache"):
        assert getattr(a.ctx, attr) is not getattr(b.ctx, attr), attr
