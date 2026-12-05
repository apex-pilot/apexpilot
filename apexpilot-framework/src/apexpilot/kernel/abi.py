"""ABI 版本与兼容判定：插件能否装进宿主，只由这里的规则决定。

两个版本轴刻意分开，不要合并：

- ``abi``——插件与宿主之间的**接口契约**版本，形如 ``"1.4"``。只有宿主接口发生
  破坏性或新增变更时才动它，它是兼容判定的**唯一输入**；
- ``version``——模块自身的**实现**版本，形如 ``"1.3.7"``。模块作者随时可以涨，
  不参与任何兼容判定。

合并成一个版本号会让「接口契约」与「实现迭代」绑死：每次发版都要重新论证兼容性。

兼容矩阵（宿主 ABI 为 ``M.m``）::

    插件 M.k, k <= m       允许（同 major 向后兼容，插件只用旧接口）
    插件 M.k, k >  m       拒载（插件用了宿主没有的接口）
    插件 M-1.*             允许，标记为已弃用（保留一个 major 的迁移窗口）
    插件 更早的 major      拒载（超出保留期）

保留期按「发布」计而不是按时间计：一个 major 被支持到「下一个 major 发布之后」。
按时间（例如「保留六个月」）无法在 CI 里断言，只能靠人记；按发布计则是
:data:`SUPPORTED_MAJORS` 这个元组的长度，改一行、断言一次即可。

弃用与移除声明在 :data:`DEPRECATED_SINCE` / :data:`REMOVED_WHEN_HOST_MAJOR` 里，
统一用「宿主 major 到达几」表达而不是版本字符串——整数才能被
:func:`audit_supported_majors` 直接比较，字符串版本还得先解析、还容易写错格式。
审计守住的是最容易出的事：**该移除的忘了移除**，让保留期事实上变成无限。
"""

from __future__ import annotations

import re
from dataclasses import dataclass

__all__ = (
    "SUPPORTED_ABI",
    "SUPPORTED_MAJORS",
    "MAX_SUPPORTED_MAJORS",
    "DEPRECATED_SINCE",
    "REMOVED_WHEN_HOST_MAJOR",
    "AbiCompat",
    "check_compat",
    "parse_abi",
    "audit_supported_majors",
)

#: 宿主当前 ABI，``(major, minor)``。
SUPPORTED_ABI: tuple[int, int] = (1, 0)

#: 宿主同时支持的 major，**连续递减**，首位必为当前 major。
#: 每发布一个新 major 就往左加一个、按保留期裁掉最右一个。
SUPPORTED_MAJORS: tuple[int, ...] = (1,)

#: 同时支持的 major 数量上限。2 表示保留一个迁移窗口，不是「越多越好」。
MAX_SUPPORTED_MAJORS = 2

#: major -> 自宿主的哪个 major 起标记为弃用（仍可装载，只是提示升级）。
DEPRECATED_SINCE: dict[int, int] = {}

#: major -> 宿主升到哪个 major 时移除。到期仍在支持列表里，审计就会报错。
REMOVED_WHEN_HOST_MAJOR: dict[int, int] = {1: 2}

_ABI_RE = re.compile(r"^(?P<major>\d+)\.(?P<minor>\d+)$")


def parse_abi(value: object) -> tuple[int, int]:
    """把 ``"1.4"`` 解析成 ``(1, 4)``。

    :raises ValueError: 不是 ``整数.整数`` 形态
    """
    if not isinstance(value, str):
        raise ValueError(f"ABI 版本必须是字符串，当前为 {type(value).__name__}")
    matched = _ABI_RE.match(value.strip())
    if matched is None:
        raise ValueError(f"ABI 版本必须形如 '1.4'（整数.整数），当前为 {value!r}")
    return int(matched.group("major")), int(matched.group("minor"))


@dataclass(frozen=True)
class AbiCompat:
    """一次兼容判定的结果。

    :attr:`message` 不是随手拼的日志：它固定包含「插件要求 / 宿主支持 / 原因 / 修复」
    四段信息，让人不读宿主源码就能选对动作。
    """

    ok: bool
    plugin: tuple[int, int]
    host: tuple[int, int]
    deprecated: bool = False
    reason: str = ""
    remedy: str = ""

    @property
    def message(self) -> str:
        """四段式诊断文本（无论通过与否都可以打出来）。"""
        plugin_text = f"{self.plugin[0]}.{self.plugin[1]}"
        host_text = f"{self.host[0]}.{self.host[1]}"
        majors = ", ".join(str(m) for m in SUPPORTED_MAJORS)
        head = "兼容" if self.ok else "不兼容"
        lines = [
            f"ABI {head}：插件要求 {plugin_text}，宿主 {host_text}（宿主支持 major：{majors}）"
        ]
        if self.reason:
            lines.append(f"  原因：{self.reason}")
        if self.remedy:
            lines.append(f"  修复：{self.remedy}")
        if self.ok and self.deprecated:
            since = DEPRECATED_SINCE.get(self.plugin[0])
            hint = f"，自宿主 major {since} 起弃用" if since else ""
            lines.append(f"  提示：该插件使用旧的 ABI major {self.plugin[0]}{hint}，建议升级")
        return "\n".join(lines)


def check_compat(
    plugin_abi: object,
    *,
    host_abi: tuple[int, int] = SUPPORTED_ABI,
    supported_majors: tuple[int, ...] = SUPPORTED_MAJORS,
) -> AbiCompat:
    """判定一个插件的 ABI 能否装进宿主。

    只做判定、不改任何状态：调用方拿到 ``ok`` 为 False 后必须整模块放弃登记，
    不能出现「注册一半再报错」的残留。
    """
    try:
        plugin = parse_abi(plugin_abi)
    except ValueError as exc:
        return AbiCompat(
            ok=False,
            plugin=(-1, -1),
            host=host_abi,
            reason=f"版本号无法解析：{exc}",
            remedy="把插件清单里的 abi 改成 '主版本.次版本'，例如 '1.0'",
        )

    host_major, host_minor = host_abi
    plugin_major, plugin_minor = plugin

    if plugin_major not in supported_majors:
        newest = max(supported_majors) if supported_majors else host_major
        if plugin_major > newest:
            # 主客必须写清：原稿是「插件使用了宿主 99.x 才提供的接口」，读起来像宿主是 99.x，
            # 用户会去升级到一个不存在的版本。装载报错是唯一能看到这句话的地方。
            reason = (
                f"插件的 ABI major {plugin_major} 高于宿主 {host_major}"
                f"（插件用了宿主还没有的接口）"
            )
            remedy = f"升级宿主到 ABI {plugin_major}.x，或安装该插件面向 ABI {newest}.x 的版本"
        else:
            oldest = min(supported_majors) if supported_majors else host_major
            reason = (
                f"插件使用的 ABI major {plugin_major} 已超出保留期"
                f"（宿主当前只保留 major {oldest} 及更新版本）"
            )
            remedy = f"把插件升级到 ABI {oldest}.x 或更新版本"
        return AbiCompat(ok=False, plugin=plugin, host=host_abi, reason=reason, remedy=remedy)

    if plugin_major == host_major and plugin_minor > host_minor:
        return AbiCompat(
            ok=False,
            plugin=plugin,
            host=host_abi,
            reason=f"插件要求的次版本 {plugin_minor} 高于宿主的 {host_minor}",
            remedy=(
                f"升级宿主到 ABI {plugin_major}.{plugin_minor}，"
                f"或安装次版本不高于 {host_minor} 的插件版本"
            ),
        )

    deprecated = plugin_major != host_major
    return AbiCompat(ok=True, plugin=plugin, host=host_abi, deprecated=deprecated)


def audit_supported_majors(
    *,
    supported_majors: tuple[int, ...] = SUPPORTED_MAJORS,
    removed_when: dict[int, int] = REMOVED_WHEN_HOST_MAJOR,
    current_abi: tuple[int, int] = SUPPORTED_ABI,
) -> list[str]:
    """校验支持列表与移除计划是否自洽，返回问题清单（空列表=通过）。

    :func:`check_compat` 只看单个插件；这里看「保留期这条规则本身有没有被遵守」，
    两个方向都查：该移除的没移除（保留期变无限），以及没到期就提前移除（插件被
    无故拒载）。
    """
    problems: list[str] = []
    if not supported_majors:
        problems.append("SUPPORTED_MAJORS 不能为空，至少支持当前 major")
        return problems

    current_major = current_abi[0]
    if len(supported_majors) > MAX_SUPPORTED_MAJORS:
        problems.append(
            f"同时支持 {len(supported_majors)} 个 major，超过上限 {MAX_SUPPORTED_MAJORS}"
        )
    if supported_majors[0] != current_major:
        problems.append(
            f"SUPPORTED_MAJORS 首位应为当前 major {current_major}，实际为 {supported_majors[0]}"
        )

    expected = tuple(range(supported_majors[0], supported_majors[0] - len(supported_majors), -1))
    if supported_majors != expected:
        problems.append(f"SUPPORTED_MAJORS 必须连续递减，期望 {expected}，实际 {supported_majors}")

    for major, when in removed_when.items():
        if when <= current_major and major in supported_majors:
            problems.append(
                f"major {major} 应随宿主 major {when} 一同移除，却仍在支持列表里"
                "（保留期事实上变成了无限）"
            )
        if when > current_major and major not in supported_majors:
            problems.append(
                f"major {major} 计划在宿主 major {when} 才移除，现在就不支持了（提前移除）"
            )
    return problems
