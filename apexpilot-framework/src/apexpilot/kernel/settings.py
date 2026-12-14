"""Kernel 配置模型：``Settings`` + fail-fast 校验。

设计约束：

1. **不引入 pydantic**：内核只用 ``dataclasses`` + 手写校验，少一个重量依赖。
2. **模块顶层零副作用**：import 本文件不读 ``os.environ``、不建连接、不建 logger。
3. **读取环境变量只能显式调用** ``Settings.from_env()``，不由 import 或 ``create_app`` 隐式触发。
4. **密钥类配置不给默认值**：``db_url`` 默认 ``None``（含义是“内核无 DB 启动”，
   而不是“空串 / 随机值”），显式传空串会被 ``validate()`` 拒绝。
   历史教训：旧系统三处密钥默认值不一致（``auth/service.py:20`` 随机、
   ``signed_url.py:26`` / ``preview_auth.py:32`` 空串），空串参与派生等于密钥公开。

构造函数本身不做校验（便于单独构造后逐字段测试），**校验只发生在 ``validate()``**，
而 ``create_app()`` 第一件事就是调用它——这就是 fail-fast 的入口。
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from typing import Any, Mapping, Optional

from .abi import SUPPORTED_ABI
from .errors import SettingsError

#: 宿主实际实现的 ABI 文本，**从代码常量派生**而不是写死。
#:
#: 写死过一次的教训：``SUPPORTED_ABI`` 抬 minor 后默认配置还停在 ``"1.0"``，启动期
#: 「配置与常量必须一致」的校验直接把所有应用拒了。派生之后抬版只需改常量一处。
_HOST_ABI_TEXT = f"{SUPPORTED_ABI[0]}.{SUPPORTED_ABI[1]}"

__all__ = ("Settings", "SettingsError", "VALID_ENVS", "ENV_PREFIX")

#: 合法的运行环境取值。
VALID_ENVS: tuple[str, ...] = ("dev", "test", "prod")

#: 合法的租户拓扑（Q-12 裁决）。
#:
#: - ``isolated``：一租户一 app 实例，租户边界即 app 边界（默认，面向企业内应用）
#: - ``shared``：一实例服务多租户，租户隔离由宿主自管（面向 C 端智能体平台）
VALID_ISOLATIONS: tuple[str, ...] = ("isolated", "shared")

#: ``isolation="shared"`` 时必须显式声明的租户隔离归属。
#:
#: 这不是形式主义：``shared`` 意味着「一个实例服务多个租户」，而 SDK 不承诺往裸
#: SQL 自动注入租户条件（Q-12）。既然自动隔离做不到，就必须让装配的人用一个显式
#: 字段承认「租户隔离由我自己负责」——那个字段是这句话的书面凭证，出现在 code
#: review 里比一句口头约定有用。
TENANT_ISOLATION_APP_MANAGED: str = "app_managed"

#: ``from_env()`` 默认读取的环境变量前缀。
ENV_PREFIX: str = "APEXPILOT_"

_LOG_LEVELS = frozenset(
    {"CRITICAL", "FATAL", "ERROR", "WARNING", "WARN", "INFO", "DEBUG", "NOTSET"}
)
_TRUE_TOKENS = frozenset({"1", "true", "yes", "on", "y", "t"})
_FALSE_TOKENS = frozenset({"0", "false", "no", "off", "n", "f"})


def _parse_bool(raw: Optional[str], *, default: bool, key: str) -> bool:
    """严格解析布尔环境变量：无法识别的取值直接报错，不做“默认为 False”的静默降级。"""
    if raw is None or not raw.strip():
        return default
    token = raw.strip().lower()
    if token in _TRUE_TOKENS:
        return True
    if token in _FALSE_TOKENS:
        return False
    raise SettingsError(
        f"环境变量 {key} 不是合法布尔值：{raw!r}（可用 true/false/1/0/yes/no/on/off）"
    )


def _mask_db_url(db_url: str) -> str:
    """隐去连接串里的凭据，避免配置随日志外泄。"""
    scheme, sep, rest = db_url.partition("://")
    if not sep:
        return "***"
    if "@" in rest:
        credential, _, tail = rest.partition("@")
        user = credential.split(":", 1)[0]
        return f"{scheme}://{user}:***@{tail}"
    return f"{scheme}://{rest}"


@dataclass(frozen=True, repr=False)
class Settings:
    """一个 app 实例的配置（不可变）。

    :param app_name: app 名称，必填，非空
    :param env: 运行环境，``dev`` / ``test`` / ``prod``
    :param debug: 调试开关；``env=prod`` 时必须为 ``False``
    :param log_level: 日志级别名（``DEBUG`` / ``INFO`` / ``WARNING`` / ``ERROR`` / ``CRITICAL``）
    :param abi_version: 能力 ABI 版本（协议层 ``capability`` 用）
    :param db_url: 数据库连接串；``None`` 表示该 app 不连 DB（内核可无 DB 启动）
    """

    app_name: str
    env: str = "dev"
    debug: bool = False
    log_level: str = "INFO"
    abi_version: str = _HOST_ABI_TEXT
    db_url: Optional[str] = None
    #: 租户拓扑：``isolated``（默认）或 ``shared``（Q-12）
    isolation: str = "isolated"
    #: ``isolation="shared"`` 时必须为 ``"app_managed"``；``isolated`` 时必须为空
    tenant_isolation: Optional[str] = None

    # ------------------------------------------------------------------ 校验
    def validate(self) -> "Settings":
        """fail-fast 校验；不合法则抛 ``SettingsError``（一次性报出全部问题）。"""
        problems: list[str] = []

        if not isinstance(self.app_name, str) or not self.app_name.strip():
            problems.append("app_name 不能为空")

        env = self.env.strip().lower() if isinstance(self.env, str) else ""
        if env not in VALID_ENVS:
            problems.append(f"env 必须是 {VALID_ENVS} 之一，当前为 {self.env!r}")

        if not isinstance(self.debug, bool):
            problems.append(f"debug 必须是 bool，当前为 {type(self.debug).__name__}")
        elif env == "prod" and self.debug:
            problems.append("env=prod 时 debug 必须为 False")

        if not isinstance(self.abi_version, str) or not self.abi_version.strip():
            problems.append("abi_version 不能为空")

        if not isinstance(self.log_level, str) or self.log_level.strip().upper() not in _LOG_LEVELS:
            problems.append(f"log_level 非法：{self.log_level!r}")

        # 空串不是“没配置”，是“配错了”：拒绝启动，避免空密钥参与派生。
        if self.db_url is not None and (
            not isinstance(self.db_url, str) or not self.db_url.strip()
        ):
            problems.append("db_url 为 None 表示无 DB 启动；显式传入时不能为空串")

        problems.extend(self._check_isolation())

        if problems:
            raise SettingsError("Settings 校验失败：" + "；".join(problems))
        return self

    def _check_isolation(self) -> list[str]:
        """校验 Q-12 的两种租户拓扑。

        三条规则：

        1. ``isolation`` 必须是 ``isolated`` / ``shared``；
        2. ``shared`` 必须显式声明 ``tenant_isolation="app_managed"``——SDK 不承诺
           往裸 SQL 自动注入租户条件，那就得让装配的人签字承认这件事；
        3. ``isolated`` 不允许声明 ``tenant_isolation``——那是矛盾配置
           （isolated 下租户就是 app 本身，没有「app 自管租户」这回事）。
        """
        problems: list[str] = []
        isolation = self.isolation.strip().lower() if isinstance(self.isolation, str) else ""
        if isolation not in VALID_ISOLATIONS:
            problems.append(
                f"isolation 必须是 {VALID_ISOLATIONS} 之一，当前为 {self.isolation!r}"
            )
            return problems

        declared = self.tenant_isolation
        if isolation == "shared":
            if declared is None:
                problems.append(
                    "isolation=shared 必须显式声明 tenant_isolation="
                    f"{TENANT_ISOLATION_APP_MANAGED!r}：SDK 不承诺自动注入租户条件，"
                    "需要装配方明确承认「租户隔离由我自己负责」"
                )
            elif (
                not isinstance(declared, str)
                or declared.strip().lower() != TENANT_ISOLATION_APP_MANAGED
            ):
                problems.append(
                    "isolation=shared 时 tenant_isolation 只能是 "
                    f"{TENANT_ISOLATION_APP_MANAGED!r}，当前为 {declared!r}"
                )
        elif declared is not None:
            problems.append(
                "isolation=isolated 时不能声明 tenant_isolation："
                "isolated 下租户即 app 本身，不存在「app 自管租户」"
            )
        return problems

    # ------------------------------------------------------------------ 读取
    @classmethod
    def from_env(
        cls,
        *,
        environ: Optional[Mapping[str, str]] = None,
        prefix: str = ENV_PREFIX,
    ) -> "Settings":
        """从环境变量构造配置。**必须显式调用**，import 期绝不自动执行。

        变量：``APEXPILOT_APP_NAME``（必填）、``APEXPILOT_ENV``、``APEXPILOT_DEBUG``、
        ``APEXPILOT_LOG_LEVEL``、``APEXPILOT_ABI_VERSION``、``APEXPILOT_DB_URL``。

        :param environ: 自定义环境映射（默认取 ``os.environ``），便于测试与嵌入场景注入
        :param prefix: 变量名前缀
        """
        source: Mapping[str, str] = os.environ if environ is None else environ

        raw_app_name = source.get(prefix + "APP_NAME")
        if raw_app_name is None or not raw_app_name.strip():
            # 不为 app_name 提供隐式默认值：缺了就报错（fail-fast）
            raise SettingsError(
                f"缺少必填环境变量 {prefix}APP_NAME（SDK 不会为 app_name 提供隐式默认值）"
            )

        return cls(
            app_name=raw_app_name.strip(),
            env=source.get(prefix + "ENV", "dev"),
            debug=_parse_bool(source.get(prefix + "DEBUG"), default=False, key=prefix + "DEBUG"),
            log_level=source.get(prefix + "LOG_LEVEL", "INFO"),
            abi_version=source.get(prefix + "ABI_VERSION", _HOST_ABI_TEXT),
            db_url=source.get(prefix + "DB_URL"),
        ).validate()

    # ------------------------------------------------------------------ 展示
    def redacted(self) -> dict[str, Any]:
        """可安全打印 / 落日志的配置快照（db_url 凭据已脱敏）。"""
        return {
            "app_name": self.app_name,
            "env": self.env,
            "debug": self.debug,
            "log_level": self.log_level,
            "abi_version": self.abi_version,
            "db_url": None if self.db_url is None else _mask_db_url(self.db_url),
        }

    def __repr__(self) -> str:  # 防止 db_url 里的口令随 repr 进日志
        rendered = ", ".join(f"{key}={value!r}" for key, value in self.redacted().items())
        return f"Settings({rendered})"
