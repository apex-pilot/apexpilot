"""容器 / microVM 沙箱后端：命令拼装、runner 协议、诚实的能力声明。

三个不能靠「跑通即通过」的点：

1. **``--network none`` 这类安全参数必须能被断言**——少一条不报错，只是隔离没了；
2. **``capabilities()`` 不能默认报满**——隔离强度会被上层当安全前提依赖；
3. **失败语义要分得清**：起不了容器、超时、非 JSON 输出、工具自己报错，
   四种处置完全不同。

本文件**不需要装 Docker**：用一个假的可执行脚本模拟 ``docker``/runner，
真正被验证的是「我们怎么拼命令、怎么解析结果」。
"""

from __future__ import annotations

import asyncio
import stat
import sys
from pathlib import Path

import pytest

from apexpilot.agentkit.sandbox import (
    DockerSandbox,
    IsolationLevel,
    Limits,
    MicroVMSandbox,
    SandboxError,
    SandboxRegistry,
)
from apexpilot.agentkit.tool import ToolSpec


def echo_tool(text: str) -> dict[str, str]:
    """被测工具。必须是模块顶层函数：容器内靠模块路径 + 限定名导入它。"""
    return {"text": text}


def _spec() -> ToolSpec:
    return ToolSpec(id="builtin.echo", fn=echo_tool, parameters={})


def _fake_bin(tmp_path: Path, body: str, name: str = "fake-docker") -> str:
    """写一个可执行脚本，模拟 docker CLI。"""
    script = tmp_path / name
    script.write_text(f"#!{sys.executable}\n{body}")
    script.chmod(script.stat().st_mode | stat.S_IEXEC)
    return str(script)


_OK = """
import json, sys
payload = json.load(sys.stdin)
print(json.dumps({"ok": True, "value": {"text": payload["arguments"].get("text")}}))
"""

_FAIL = """
import json, sys
json.load(sys.stdin)
print(json.dumps({"ok": False, "error": "ValueError: 工具自己失败了"}))
"""

_GARBAGE = """
import sys
sys.stdin.read()
print("这不是 JSON")
"""

_SLOW = """
import sys, time
sys.stdin.read()
time.sleep(3)
print(json.dumps({"ok": True, "value": None}))
"""

_BIG = """
import json, sys
json.load(sys.stdin)
print(json.dumps({"ok": True, "value": {"text": "x" * 5000}}))
"""


# ---------------------------------------------------------------- 能力与命令
def test_docker_capabilities_are_honest_about_network() -> None:
    isolated = DockerSandbox(image="py:3.11")
    assert isolated.capabilities().isolation is IsolationLevel.CONTAINER
    assert isolated.capabilities().network_isolated is True
    assert isolated.capabilities().filesystem_isolated is True

    bridged = DockerSandbox(image="py:3.11", network="bridge", read_only=False)
    assert bridged.capabilities().network_isolated is False
    assert bridged.capabilities().filesystem_isolated is False


def test_docker_command_contains_every_limit_flag() -> None:
    sandbox = DockerSandbox(
        image="py:3.11", memory_bytes=64 * 1024 * 1024, pids_limit=16, cpu_seconds=2
    )
    argv = sandbox.command_for(_spec(), Limits(max_file_bytes=1024, wall_seconds=5))
    joined = " ".join(argv)

    assert argv[:4] == [sandbox._docker_bin, "run", "--rm", "-i"]  # noqa: SLF001 - 断言拼装
    assert "--network none" in joined
    assert "--read-only" in joined
    assert "--memory 67108864b" in joined
    assert "--pids-limit 16" in joined
    assert "--ulimit cpu=2" in joined  # CPU **时间**，不是核数份额
    assert "--ulimit fsize=1024" in joined
    assert argv[-4:] == ["py:3.11", "python3", "-c", argv[-1]]
    assert "importlib" in argv[-1]  # 容器内分发脚本被带上


def test_extra_args_are_passed_through_for_hosts_that_need_mounts() -> None:
    sandbox = DockerSandbox(image="py:3.11", extra_args=("-v", "/data:/data:ro"))
    argv = sandbox.command_for(_spec(), Limits())
    assert argv[argv.index("-v") : argv.index("-v") + 2] == ["-v", "/data:/data:ro"]


def test_capabilities_never_claim_more_than_declared_for_microvm() -> None:
    bare = MicroVMSandbox(["runner"])
    caps = bare.capabilities()
    assert caps.isolation is IsolationLevel.MICROVM
    # SDK 只强制这两项
    assert caps.wall_seconds is True
    assert caps.max_output_bytes is True
    # 其余一律不声明 = 没有
    assert caps.memory_bytes is False
    assert caps.network_isolated is False
    assert any("SDK 无法验证" in note for note in caps.notes)

    declared = MicroVMSandbox(["runner"], assume=("network_isolated", "memory_bytes"))
    assert declared.capabilities().network_isolated is True
    assert declared.capabilities().memory_bytes is True


def test_microvm_rejects_unknown_assumption() -> None:
    """拼错能力名时默认成 False 会静默降级，直接拒绝更好。"""
    with pytest.raises(SandboxError, match="无法识别"):
        MicroVMSandbox(["runner"], assume=("memroy_bytes",))


# ---------------------------------------------------------------- 执行
def test_docker_execute_roundtrip(tmp_path: Path) -> None:
    sandbox = DockerSandbox(image="py:3.11", docker_bin=_fake_bin(tmp_path, _OK))
    result = asyncio.run(sandbox.execute(_spec(), {"text": "hi"}, tool_call_id="c1"))
    assert result.ok is True
    assert result.value == {"text": "hi"}
    assert result.tool_call_id == "c1"


def test_docker_tool_failure_becomes_ok_false(tmp_path: Path) -> None:
    sandbox = DockerSandbox(image="py:3.11", docker_bin=_fake_bin(tmp_path, _FAIL))
    result = asyncio.run(sandbox.execute(_spec(), {}))
    assert result.ok is False
    assert "工具自己失败了" in result.error


def test_docker_non_json_output_is_reported_with_exit_code(tmp_path: Path) -> None:
    sandbox = DockerSandbox(image="py:3.11", docker_bin=_fake_bin(tmp_path, _GARBAGE))
    result = asyncio.run(sandbox.execute(_spec(), {}))
    assert result.ok is False
    assert "不是约定的 JSON" in result.error
    assert "退出码" in result.error


def test_docker_timeout_kills_and_reports(tmp_path: Path) -> None:
    sandbox = DockerSandbox(image="py:3.11", docker_bin=_fake_bin(tmp_path, _SLOW))
    result = asyncio.run(sandbox.execute(_spec(), {}, limits=Limits(wall_seconds=0.4)))
    assert result.ok is False
    assert "超时" in result.error
    assert "已 kill" in result.error


def test_docker_oversized_output_is_rejected_not_truncated(tmp_path: Path) -> None:
    sandbox = DockerSandbox(image="py:3.11", docker_bin=_fake_bin(tmp_path, _BIG))
    result = asyncio.run(sandbox.execute(_spec(), {}, limits=Limits(max_output_bytes=100)))
    assert result.ok is False
    assert "拒绝而不截断" in result.error


def test_missing_docker_binary_gives_actionable_error(tmp_path: Path) -> None:
    """装错环境时最需要的是「没装什么」，不是一段 FileNotFoundError 堆栈。"""
    sandbox = DockerSandbox(image="py:3.11", docker_bin=str(tmp_path / "no-such-docker"))
    result = asyncio.run(sandbox.execute(_spec(), {}))
    assert result.ok is False
    assert "找不到可执行文件" in result.error


def test_nested_function_is_rejected_before_starting_a_container(tmp_path: Path) -> None:
    def inner(text: str) -> dict[str, str]:
        return {"text": text}

    spec = ToolSpec(id="builtin.inner", fn=inner, parameters={})
    sandbox = DockerSandbox(image="py:3.11", docker_bin=_fake_bin(tmp_path, _OK))
    result = asyncio.run(sandbox.execute(spec, {"text": "x"}))
    assert result.ok is False
    assert "嵌套作用域" in result.error


def test_microvm_execute_uses_runner_protocol(tmp_path: Path) -> None:
    runner = _fake_bin(tmp_path, _OK, name="fake-runner")
    sandbox = MicroVMSandbox([runner, "--json"])
    result = asyncio.run(sandbox.execute(_spec(), {"text": "vm"}))
    assert result.ok is True
    assert result.value == {"text": "vm"}


def test_microvm_shares_failure_semantics(tmp_path: Path) -> None:
    runner = _fake_bin(tmp_path, _FAIL, name="fake-runner")
    result = asyncio.run(MicroVMSandbox([runner]).execute(_spec(), {}))
    assert result.ok is False
    assert "工具自己失败了" in result.error


# ---------------------------------------------------------------- 选择权
def test_docker_and_microvm_are_not_registered_by_default() -> None:
    """默认不启用：嵌入式形态没有 Docker，默认开等于让「装完就跑不起来」。"""
    assert SandboxRegistry().names() == ("inprocess", "subprocess")


def test_caller_opts_in_explicitly(tmp_path: Path) -> None:
    sandbox = DockerSandbox(image="py:3.11", docker_bin=_fake_bin(tmp_path, _OK))
    registry = SandboxRegistry()
    registry.register(sandbox)
    assert "docker" in registry.names()
    assert registry.resolve("docker") is sandbox

    with pytest.raises(SandboxError, match="已存在"):
        registry.register(DockerSandbox(image="other:1"))


def test_registry_can_disable_builtins_entirely() -> None:
    """只允许在容器里跑的部署：连 inprocess 都不该存在。"""
    registry = SandboxRegistry(with_builtins=False)
    assert registry.names() == ()
    with pytest.raises(SandboxError, match="未知的沙箱"):
        registry.resolve("inprocess")


def test_availability_probe_reports_reason(tmp_path: Path) -> None:
    ok_bin = _fake_bin(tmp_path, 'import sys\nsys.stdin.read()\nprint("24.0.1")\n')
    available, detail = asyncio.run(DockerSandbox.available(ok_bin))
    assert available is True
    assert detail == "24.0.1"

    missing, message = asyncio.run(DockerSandbox.available(str(tmp_path / "nope")))
    assert missing is False
    assert "找不到可执行文件" in message
