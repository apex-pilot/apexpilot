"""沙箱的可用性探测与安全基线（Q-23）。

两条门禁断言在这里落地：

1. **未装后端时零副作用**：探测收敛成
   ``SandboxProbe(available=False, code="sandbox_unavailable")``，**不抛异常**——
   "探测"这个动作本身不该失败；
2. **``capabilities`` 逐项真实上报**：每一项报 ``True``，命令里就必须有对应的强制参数
   （``--network none`` / ``--read-only`` / ``--memory`` / ``--ulimit cpu`` / ``--pids-limit``
   / ``--ulimit fsize``）。少一条不报错，只是隔离没了——所以必须能被断言出来。

``--cap-drop ALL`` 与 ``--security-opt no-new-privileges`` 没有对应的 ``Enforced`` 字段
（它们是"基线"而不是"限额"），因此单独断言：**恒在，且不可通过参数关闭**。
"""

from __future__ import annotations

import pytest

from apexpilot.agentkit.sandbox import (
    DockerSandbox,
    Enforced,
    IsolationLevel,
    Limits,
    MicroVMSandbox,
    SandboxProbe,
    SandboxRegistry,
    encoded_size,
)
from apexpilot.agentkit.tool import ToolSpec


def spec() -> ToolSpec:
    def echo(text: str = "") -> str:
        return text

    return ToolSpec(id="demo.echo", fn=echo, parameters={"type": "object"}, description="回声")


def docker(**kwargs) -> DockerSandbox:
    defaults = dict(
        image="python:3.11-slim",
        memory_bytes=256 * 1024 * 1024,
        cpu_seconds=5,
        pids_limit=32,
    )
    defaults.update(kwargs)
    return DockerSandbox(**defaults)


# ---------------------------------------------------------------- 可用性探测


async def test_probe_unknown_name_is_unavailable_not_an_exception() -> None:
    """没注册的名字：返回结果，不抛。调用方要的是"能不能用"，不是一次崩溃。"""
    probe = await SandboxRegistry().probe("nope")

    assert isinstance(probe, SandboxProbe)
    assert probe.available is False
    assert probe.code == "sandbox_unavailable"
    assert "nope" in probe.detail
    assert probe.capabilities is None


async def test_probe_builtins_are_available() -> None:
    registry = SandboxRegistry()
    for name in ("inprocess", "subprocess"):
        probe = await registry.probe(name)
        assert probe.available is True, probe.detail
        assert probe.capabilities is not None
        assert probe.capabilities.isolation in {
            IsolationLevel.INPROCESS,
            IsolationLevel.PROCESS,
        }


async def test_probe_docker_without_daemon_reports_reason_without_raising() -> None:
    """本机没有 docker / 守护进程没起：给原因，不给异常。

    用指向不存在路径的 ``docker_bin``，让这条用例在任何机器上都确定性成立。
    """
    registry = SandboxRegistry()
    registry.register(docker(docker_bin="/nonexistent/docker"))

    probe = await registry.probe("docker")

    assert probe.available is False
    assert probe.code == "sandbox_unavailable"
    assert probe.detail  # 原因要能直接给人看
    # 能力矩阵照样给出来：运维能看出"缺的是环境，不是这个后端不支持"
    assert probe.capabilities is not None
    assert probe.capabilities.isolation is IsolationLevel.CONTAINER


async def test_probe_microvm_without_runner_reports_reason() -> None:
    registry = SandboxRegistry()
    registry.register(MicroVMSandbox(["/nonexistent/microvm-runner"]))

    probe = await registry.probe("microvm")

    assert probe.available is False
    assert probe.code == "sandbox_unavailable"
    assert "microvm-runner" in probe.detail


async def test_probe_uses_instance_own_binary() -> None:
    """探测用的是**实例自己的** docker_bin，不是默认的 ``docker``。

    实例可能指向 podman 兼容层或别的路径；拿默认名去探测会得出"可用"但调用失败的错误结论。
    """
    registry = SandboxRegistry()
    registry.register(docker(docker_bin="/nonexistent/podman-compat"))

    probe = await registry.probe("docker")

    assert "/nonexistent/podman-compat" in probe.detail


def test_probe_serializes_for_admin_endpoint() -> None:
    """管理端点直接透传 ``to_dict()``：形状稳定，前端不用二次拼装。"""
    probe = SandboxProbe(
        name="docker",
        available=False,
        code="sandbox_unavailable",
        detail="没装",
        capabilities=Enforced(isolation=IsolationLevel.CONTAINER, notes=("n",)),
    )
    payload = probe.to_dict()

    assert payload["name"] == "docker"
    assert payload["capabilities"]["isolation"] == "container"
    assert payload["capabilities"]["notes"] == ["n"]


# ---------------------------------------------------------------- 安全基线


def test_cap_drop_and_no_new_privileges_are_always_present() -> None:
    """两条基线恒在，且不能通过参数关掉（能一键关掉的基线等于没有基线）。"""
    argv = docker().command_for(spec(), Limits())
    joined = " ".join(argv)

    assert "--cap-drop ALL" in joined
    assert "--security-opt no-new-privileges" in joined
    assert "--rm" in joined  # 短命容器：跑完立刻消失，不留残留


def test_baseline_ignores_user_args_tricks() -> None:
    """把危险参数塞进 extra_args 也不能把基线顶掉（基线在前，用户参数在后只影响其余）。"""
    argv = docker(extra_args=("--cap-add", "SYS_ADMIN")).command_for(spec(), Limits())
    joined = " ".join(argv)

    # 用户可以在 extra_args 里加东西——那是他们的选择；但 --cap-drop ALL 必须在
    assert "--cap-drop ALL" in joined
    assert argv.index("--cap-drop") < argv.index("--cap-add")


@pytest.mark.parametrize(
    ("capability", "args"),
    [
        ("network_isolated", ["--network", "none"]),
        ("filesystem_isolated", ["--read-only"]),
        ("memory_bytes", ["--memory"]),
        ("cpu_seconds", ["--ulimit", "cpu="]),
        ("max_processes", ["--pids-limit"]),
        ("max_file_bytes", ["--ulimit", "fsize="]),
    ],
)
def test_every_reported_capability_has_its_flag(capability: str, args: list[str]) -> None:
    """门禁：``capabilities`` 说 ``True`` 的，命令里就得有对应参数。

    逐项断言而不是"整体看起来对"——少一条 ``--network none`` 不会报错，
    只会在某天变成"以为隔离了网络，实际没有"。
    """
    limits = Limits(max_file_bytes=1024 * 1024)
    sandbox = docker()
    enforced = sandbox.capabilities()
    argv = sandbox.command_for(spec(), limits)
    joined = " ".join(argv)

    if not getattr(enforced, capability):
        pytest.skip(f"当前配置没有开启 {capability}，无需断言")
    assert all(token in joined for token in args), f"{capability} 报 True 但命令里没有 {args}"


def test_disabling_isolation_is_reported_honestly() -> None:
    """主动关掉隔离 → capabilities 必须报 False，不能继续说"隔离了"。"""
    sandbox = docker(network="bridge", read_only=False)
    enforced = sandbox.capabilities()

    assert enforced.network_isolated is False
    assert enforced.filesystem_isolated is False
    joined = " ".join(sandbox.command_for(spec(), Limits()))
    assert "--network none" not in joined
    assert "--read-only" not in joined


def test_limits_override_sandbox_defaults_in_command() -> None:
    """调用方传的 limits 要压过沙箱默认值（否则"这次只给 64MB"就失效了）。"""
    sandbox = docker(memory_bytes=1024 * 1024 * 1024)
    argv = sandbox.command_for(spec(), Limits(memory_bytes=64 * 1024 * 1024))

    index = argv.index("--memory")
    assert argv[index + 1] == f"{64 * 1024 * 1024}b"


# ---------------------------------------------------------------- microVM 的诚实性


def test_microvm_reports_only_what_sdk_can_enforce() -> None:
    """assume 不声明 → 隔离项一律 False：报满等于骗人，而隔离强度会被当作安全前提依赖。"""
    sandbox = MicroVMSandbox(["runner"])
    enforced = sandbox.capabilities()

    assert enforced.isolation is IsolationLevel.MICROVM
    assert enforced.wall_seconds is True  # SDK 自己做的
    assert enforced.max_output_bytes is True  # SDK 自己做的
    for name in ("memory_bytes", "network_isolated", "filesystem_isolated", "max_processes"):
        assert getattr(enforced, name) is False, name
    assert any("宿主" in note for note in enforced.notes)


def test_microvm_assume_shows_up_and_is_marked_as_host_guaranteed() -> None:
    sandbox = MicroVMSandbox(["runner"], assume=("network_isolated", "memory_bytes"))
    enforced = sandbox.capabilities()

    assert enforced.network_isolated is True
    assert enforced.memory_bytes is True
    assert any("network_isolated" in note for note in enforced.notes)


def test_microvm_rejects_unknown_assume() -> None:
    """拼错能力名就报错，不静默忽略（静默忽略等于"声明了但没生效"）。"""
    from apexpilot.agentkit.sandbox import SandboxError

    with pytest.raises(SandboxError, match="assume"):
        MicroVMSandbox(["runner"], assume=("network_isolate",))


def test_encoded_size_uses_json_not_repr() -> None:
    """上限判定要按真正发出去的形式算（JSON），不是 Python repr。"""
    assert encoded_size({"a": 1}) == len('{"a": 1}'.encode())
    assert encoded_size({"中文": "值"}) < len(str({"中文": "值"}).encode()) + 10


# ---------------------------------------------------------------- 注册表约束


def test_registry_refuses_silent_override() -> None:
    from apexpilot.agentkit.sandbox import SandboxError

    registry = SandboxRegistry()
    registry.register(docker())
    with pytest.raises(SandboxError, match="override=True"):
        registry.register(docker())


def test_registry_without_builtins_has_nothing() -> None:
    """``with_builtins=False`` 适合"只允许跑在容器里"的部署：进程内执行根本不该有名字。"""
    registry = SandboxRegistry(with_builtins=False)

    assert registry.names() == ()
