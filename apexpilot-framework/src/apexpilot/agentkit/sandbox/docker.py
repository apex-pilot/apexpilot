"""容器沙箱：把工具调用放进 Docker 容器里跑。

为什么这必须是**可选**而不是默认：容器要求宿主机装好 Docker、拉得到镜像、
并能起容器。把它设成默认，等于让「嵌入式、无 Docker」的部署形态直接跑不起来——
而嵌入式正是本 SDK 的第一形态。所以这里只提供实现，注册与否由使用方决定
（``SandboxRegistry().register(DockerSandbox(image=...))``）。

容器里怎么调到工具函数？用**函数自己的模块路径**：

    fn.__module__ + fn.__qualname__  →  importlib 导入 → 按 JSON 参数调用

这意味着镜像里必须装着同一份代码（这正是容器沙箱的前提：代码与镜像同源）。
嵌套函数（``__qualname__`` 里带 ``<locals>``）无法按名字导入，会明确报错——
而不是在容器的 stderr 里留下一个 ``NameError`` 让人猜。

``capabilities()`` 只报**容器参数真的能保证**的东西。CPU 时间用 ``--ulimit cpu``
（不是 ``--cpus``：后者限的是核数份额，不是累计 CPU 时间），内存用 ``--memory``，
进程数用 ``--pids-limit``，文件大小用 ``--ulimit fsize``。
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any, Callable

from ..tool import ToolResult, ToolSpec
from ._runner import build_payload, run_program, tool_result_from_program
from .egress import EgressPolicy
from .protocol import Enforced, IsolationLevel, Limits, SandboxError

__all__ = ("DockerSandbox", "RUNNER_SOURCE")

#: 容器内的分发脚本。经 ``docker run ... python -c`` 传入。
#:
#: 只用标准库：镜像里不该为了调度器多装任何东西。异常一律转成
#: ``{"ok": false, "error": ...}`` 打到 stdout 并以非零码退出——
#: 让宿主拿到结构化结果，而不是去猜一段 traceback。
RUNNER_SOURCE = r"""
import importlib, json, sys

def emit(payload) -> None:
    # 不用 print：SDK 源码里禁止 print（会污染宿主 stdout），
    # 而这段脚本本身也是 SDK 的源码，静态检查一视同仁。
    sys.stdout.write(json.dumps(payload, ensure_ascii=False, default=str) + "\n")

def main() -> int:
    try:
        payload = json.load(sys.stdin)
    except Exception as exc:
        emit({"ok": False, "error": f"无法解析入参: {exc}"})
        return 2
    try:
        target = importlib.import_module(payload["module"])
        for part in payload["function"].split("."):
            target = getattr(target, part)
        emit({"ok": True, "value": target(**payload.get("arguments", {}))})
        return 0
    except Exception as exc:
        emit({"ok": False, "error": f"{type(exc).__name__}: {exc}"})
        return 1

sys.exit(main())
"""


class DockerSandbox:
    """把工具调用放进一次性容器执行。

    :param image: 镜像名。**必须**含运行环境与同一份业务代码。
    :param network: ``none``（默认）会切断容器网络；给 ``bridge`` 就等于放弃这一项隔离，
        ``capabilities()`` 会如实变成 ``network_isolated=False``。
    :param read_only: 根文件系统只读（默认开）；可写目录只有 ``tmpfs``。
    :param extra_args: 追加到 ``docker run`` 的参数（挂载、env、secrets 都从这里走）。
    :param tool_entry: 工具 → ``(模块路径, 函数限定名)`` 的映射。默认取函数自身的
        ``__module__`` / ``__qualname__``，镜像里装同一份代码时无需任何配置。
    """

    name = "docker"

    __slots__ = (
        "_cpu_seconds",
        "_docker_bin",
        "_egress",
        "_egress_proxy_url",
        "_extra_args",
        "_image",
        "_limits",
        "_memory_bytes",
        "_network",
        "_pids_limit",
        "_python",
        "_read_only",
        "_tmpfs",
        "_tool_entry",
    )

    def __init__(
        self,
        image: str,
        *,
        docker_bin: str = "docker",
        python: str = "python3",
        network: str = "none",
        read_only: bool = True,
        tmpfs: str = "/tmp:rw,noexec,nosuid,size=64m",
        memory_bytes: int | None = None,
        cpu_seconds: float | None = None,
        pids_limit: int | None = None,
        extra_args: Sequence[str] = (),
        limits: Limits | None = None,
        tool_entry: Callable[[ToolSpec], tuple[str, str]] | None = None,
        egress: EgressPolicy | None = None,
        egress_proxy_url: str | None = None,
    ) -> None:
        if not image or not image.strip():
            raise SandboxError("DockerSandbox 需要镜像名")
        if memory_bytes is not None and memory_bytes < 1:
            raise SandboxError(f"memory_bytes 至少为 1，当前 {memory_bytes!r}")
        if cpu_seconds is not None and cpu_seconds <= 0:
            raise SandboxError(f"cpu_seconds 必须为正数，当前 {cpu_seconds!r}")
        if pids_limit is not None and pids_limit < 1:
            raise SandboxError(f"pids_limit 至少为 1，当前 {pids_limit!r}")
        # 出口策略必须有可指向的代理，否则“受限出网”就是句空话。
        # 宁可构造期报错，也不要在运行期静默退化成全通（bridge 无代理 = 什么都能访）。
        if egress is not None and not egress_proxy_url:
            raise SandboxError(
                "启用 egress 时必须同时给 egress_proxy_url（容器的 HTTP_PROXY 指向它）；"
                "否则容器能出网却无人把关，等于退回 bridge 全通"
            )
        if egress is not None and network == "none":
            # 全断网下容器连不到代理，白名单无从生效。自动切 bridge 并在
            # capabilities().notes 里写明——比默默失效诚实，也比要求两个参数友好。
            network = "bridge"
        self._egress = egress
        self._egress_proxy_url = egress_proxy_url
        self._image = image.strip()
        self._docker_bin = docker_bin
        self._python = python
        self._network = network
        self._read_only = read_only
        self._tmpfs = tmpfs
        self._memory_bytes = memory_bytes
        self._cpu_seconds = cpu_seconds
        self._pids_limit = pids_limit
        self._extra_args = tuple(extra_args)
        self._limits = limits or Limits()
        self._tool_entry = tool_entry or _default_entry

    # ------------------------------------------------------------------ 能力
    def capabilities(self) -> Enforced:
        return Enforced(
            isolation=IsolationLevel.CONTAINER,
            # CPU 时间：--ulimit cpu 是累计秒数，正好对应 Limits.cpu_seconds
            cpu_seconds=True,
            wall_seconds=True,
            memory_bytes=True,
            max_output_bytes=True,
            # --ulimit fsize 限的是单文件大小，与 Limits.max_file_bytes 同义
            max_file_bytes=True,
            max_processes=True,
            network_isolated=self._network == "none",
            egress_restricted=self._egress is not None,
            filesystem_isolated=self._read_only,
            notes=(
                f"镜像 {self._image}；网络 {self._network}；根文件系统"
                f"{'只读' if self._read_only else '可写'}",
                *(
                    (f"出口受 EgressPolicy 限制（{len(self._egress.allow)} 条白名单，"
                     f"代理 {self._egress_proxy_url}），未命中一律 403",)
                    if self._egress is not None else ()
                ),
                "容器内按函数自身的 __module__ + __qualname__ 定位工具，镜像里必须有同一份代码",
                "cap-drop ALL + no-new-privileges 是固定基线，不可通过参数关闭",
                "显存/GPU 不在限制项内：需要时用 extra_args 透传 --gpus",
            ),
        )

    # ------------------------------------------------------------------ 探测
    @classmethod
    async def available(cls, docker_bin: str = "docker") -> tuple[bool, str]:
        """宿主上是否有可用的 Docker。**失败原因要能直接给人看**。"""
        try:
            result = await run_program(
                [docker_bin, "version", "--format", "{{.Server.Version}}"], b"", timeout=5
            )
        except SandboxError as exc:
            return False, str(exc)
        if result.timed_out:
            return False, f"{docker_bin} version 超时（守护进程可能没启动）"
        if not result.ok:
            return False, f"{docker_bin} version 失败：{result.text()}"
        return True, result.stdout.decode("utf-8", "replace").strip()

    async def probe(self) -> tuple[bool, str]:
        """用**这个实例自己的** ``docker_bin`` 探测（不是默认的 ``docker``）。

        实例可能指向别的二进制（podman 兼容层、远端上下文），拿默认名去探测会得出
        "可用"但实际调用失败的错误结论。
        """
        return await type(self).available(self._docker_bin)

    # ------------------------------------------------------------------ 命令
    def command_for(self, spec: ToolSpec, limits: Limits) -> list[str]:
        """拼出 ``docker run`` 命令。单独暴露是为了能在不起容器的情况下断言参数——
        少一个 ``--network none`` 是安全检查里最容易漏、也最难在运行时发现的一条。
        """
        argv = [self._docker_bin, "run", "--rm", "-i"]
        # 安全基线（ADR-003），**故意不可配**：能被人一键关掉的基线，等于没有基线。
        # cap-drop ALL 去掉了所有 Linux capabilities（含 NET_RAW：留着就能自己发包）；
        # no-new-privileges 挡住 setuid 提权——两条都不依赖镜像本身做对。
        argv += ["--cap-drop", "ALL", "--security-opt", "no-new-privileges"]
        if self._network:
            argv += ["--network", self._network]
        if self._read_only:
            argv += ["--read-only", "--tmpfs", self._tmpfs]

        memory = limits.memory_bytes or self._memory_bytes
        if memory:
            argv += ["--memory", f"{int(memory)}b"]
        cpu = limits.cpu_seconds or self._cpu_seconds
        if cpu:
            # ulimit cpu 的单位是秒（整数），向上取整避免 0
            argv += ["--ulimit", f"cpu={max(1, int(cpu + 0.999))}"]
        pids = limits.max_processes or self._pids_limit
        if pids:
            argv += ["--pids-limit", str(int(pids))]
        if limits.max_file_bytes:
            argv += ["--ulimit", f"fsize={int(limits.max_file_bytes)}"]

        argv += list(self._extra_args)
        # 出口白名单：容器只被允许走代理，代理按 EgressPolicy 判定后转发。
        # 大小写同时给——不同工具链读的环境变量名不一样（curl 读小写，
        # requests 读大写，Node 两者都看）。
        if self._egress_proxy_url:
            url = self._egress_proxy_url
            for key in ("HTTP_PROXY", "HTTPS_PROXY", "http_proxy", "https_proxy"):
                argv += ["-e", f"{key}={url}"]
            for key in ("NO_PROXY", "no_proxy"):
                argv += ["-e", f"{key}=localhost,127.0.0.1,::1"]
        argv += [self._image, self._python, "-c", RUNNER_SOURCE]
        return argv

    # ------------------------------------------------------------------ 执行
    async def execute(
        self,
        spec: ToolSpec,
        arguments: Mapping[str, Any],
        *,
        limits: Limits | None = None,
        tool_call_id: str | None = None,
    ) -> ToolResult:
        effective = limits or self._limits
        module, function = self._tool_entry(spec)
        if "<locals>" in function:
            return ToolResult(
                ok=False,
                error=(
                    f"工具 {spec.id} 定义在嵌套作用域里（{function}），"
                    "容器内无法按名字导入。把工具移到模块顶层，或改用 tool_entry 显式映射"
                ),
                arguments=dict(arguments),
                tool_call_id=tool_call_id,
            )

        payload = build_payload(module, function, arguments)

        try:
            result = await run_program(
                self.command_for(spec, effective),
                payload,
                timeout=effective.wall_seconds,
                # 两道闸：这里是**传输/内存**的保险（放 4 倍），
                # 下面 tool_result_from_program 里才是对外的输出契约。
                # 用同一个阈值会让值检查永远走不到——JSON 一定比它的值大。
                max_output_bytes=max(effective.max_output_bytes * 4, 64 * 1024),
            )
        except SandboxError as exc:
            # 起不了容器是「这次调用没法开始」，不是工具失败
            return ToolResult(
                ok=False, error=str(exc), arguments=dict(arguments), tool_call_id=tool_call_id
            )

        return tool_result_from_program(
            result,
            spec=spec,
            arguments=arguments,
            tool_call_id=tool_call_id,
            limits=effective,
            label="容器",
        )

    def __repr__(self) -> str:
        return f"DockerSandbox(image={self._image!r}, network={self._network!r})"


def _default_entry(spec: ToolSpec) -> tuple[str, str]:
    """默认用函数自身的模块路径。镜像里装同一份代码时，这就是唯一正确的答案。"""
    module = getattr(spec.fn, "__module__", None) or ""
    qualname = getattr(spec.fn, "__qualname__", None) or ""
    if not module or not qualname:
        raise SandboxError(
            f"工具 {spec.id} 的函数缺少 __module__ / __qualname__，无法在容器内定位；"
            "请传入 tool_entry 显式映射"
        )
    return module, qualname
