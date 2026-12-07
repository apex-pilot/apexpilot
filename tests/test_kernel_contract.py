"""Kernel 契约测试：``Settings`` fail-fast、``create_app`` 选项、``App`` 生命周期、``get_logger``。

规格之外补这一层的原因：``test_isolation`` 只回答“隔离成不成立”，
但 还有“配置错了会不会启动”（fail-fast）与“日志会不会污染宿主”两条验收意图，
它们没有对应测试文件，放这儿统一守住。
"""

from __future__ import annotations

import logging
from typing import Any

import pytest

from apexpilot.kernel import SUPPORTED_ABI, Settings, create_app
from apexpilot.kernel.errors import AppStateError, SettingsError
from apexpilot.kernel.logging import APP_ID_ATTR, TRACE_ID_ATTR, get_logger

# 从代码常量派生：抬 ABI minor 时不必回来改测试
_HOST_ABI = f"{SUPPORTED_ABI[0]}.{SUPPORTED_ABI[1]}"


def _settings(app_name: str = "contract", **overrides: Any) -> Settings:
    kwargs: dict[str, Any] = {
        "app_name": app_name,
        "env": "test",
        "debug": False,
        "log_level": "INFO",
        "abi_version": _HOST_ABI,
    }
    kwargs.update(overrides)
    return Settings(**kwargs)


# ---------------------------------------------------------------- Settings fail-fast
def test_valid_settings_pass() -> None:
    settings = _settings()
    assert settings.validate() is settings


@pytest.mark.parametrize("bad_name", ["", "   ", None, 123])
def test_empty_app_name_is_rejected(bad_name: Any) -> None:
    with pytest.raises(SettingsError):
        _settings(app_name=bad_name).validate()


@pytest.mark.parametrize("bad_env", ["", "production", "staging", "prod-us"])
def test_invalid_env_is_rejected(bad_env: str) -> None:
    with pytest.raises(SettingsError):
        _settings(env=bad_env).validate()


def test_env_is_case_insensitive() -> None:
    assert _settings(env="PROD").validate().env == "PROD"
    assert _settings(env=" Test ").validate().env == " Test "


def test_prod_with_debug_is_rejected() -> None:
    with pytest.raises(SettingsError, match="debug"):
        _settings(env="prod", debug=True).validate()


def test_invalid_log_level_is_rejected() -> None:
    with pytest.raises(SettingsError, match="log_level"):
        _settings(log_level="VERBOSE").validate()


def test_empty_db_url_is_rejected_but_none_is_fine() -> None:
    assert _settings(db_url=None).validate().db_url is None
    with pytest.raises(SettingsError, match="db_url"):
        _settings(db_url="").validate()
    with pytest.raises(SettingsError, match="db_url"):
        _settings(db_url="   ").validate()


def test_all_problems_are_reported_at_once() -> None:
    with pytest.raises(SettingsError) as excinfo:
        Settings(app_name="", env="nope", debug=True, log_level="LOUD").validate()
    message = str(excinfo.value)
    for fragment in ("app_name", "env", "log_level"):
        assert fragment in message


def test_settings_is_frozen() -> None:
    settings = _settings()
    with pytest.raises(Exception):
        settings.app_name = "hacked"  # type: ignore[misc]


def test_db_url_credentials_are_redacted() -> None:
    settings = _settings(db_url="postgresql://alice:s3cret@db:5432/app")
    assert "s3cret" not in repr(settings)
    assert "s3cret" not in str(settings.redacted())
    assert settings.redacted()["db_url"] == "postgresql://alice:***@db:5432/app"


def test_from_env_is_explicit_and_validates() -> None:
    env = {
        "APEXPILOT_APP_NAME": "env-app",
        "APEXPILOT_ENV": "test",
        "APEXPILOT_DEBUG": "false",
        "APEXPILOT_LOG_LEVEL": "DEBUG",
        "APEXPILOT_ABI_VERSION": "2.0",
        "APEXPILOT_DB_URL": "sqlite:///:memory:",
    }
    settings = Settings.from_env(environ=env)
    assert settings.app_name == "env-app"
    assert settings.log_level == "DEBUG"
    assert settings.abi_version == "2.0"


def test_from_env_requires_app_name(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("APEXPILOT_APP_NAME", raising=False)
    with pytest.raises(SettingsError, match="APEXPILOT_APP_NAME"):
        Settings.from_env(environ={})


def test_from_env_rejects_bad_bool() -> None:
    with pytest.raises(SettingsError, match="DEBUG"):
        Settings.from_env(environ={"APEXPILOT_APP_NAME": "x", "APEXPILOT_DEBUG": "maybe"})


# --------------------------------------------------------------- create_app / App
def test_create_app_rejects_unknown_option() -> None:
    with pytest.raises(TypeError, match="未知选项"):
        create_app(_settings(), use_httpz=False)  # type: ignore[call-arg]


def test_create_app_rejects_non_settings() -> None:
    with pytest.raises(TypeError, match="Settings"):
        create_app({"app_name": "x"})  # type: ignore[arg-type]


def test_create_app_fails_fast_on_invalid_settings() -> None:
    with pytest.raises(SettingsError):
        create_app(_settings(env="prod", debug=True))


def test_create_app_does_not_start() -> None:
    app = create_app(_settings())
    assert app.is_started is False
    assert app.is_shutdown is False
    assert app.startup() is app


def test_router_is_fastapi_when_available_otherwise_none() -> None:
    app = create_app(_settings("router-check"))
    try:
        import fastapi  # noqa: F401
    except ImportError:
        assert app.router is None
    else:
        assert app.router is not None
        names = {getattr(route, "path", None) for route in app.router.routes}
        assert "/_kernel/healthz" in names

    assert create_app(_settings("router-off"), use_http=False).router is None


def test_injected_router_is_respected() -> None:
    sentinel = object()
    app = create_app(_settings("router-inject"), router=sentinel)
    assert app.router is sentinel


def test_app_id_option_is_respected() -> None:
    app = create_app(_settings("pinned"), app_id="my-app-id")
    assert app.ctx.app_id == "my-app-id"


def test_startup_twice_is_idempotent_and_shutdown_blocks_restart() -> None:
    app = create_app(_settings("lifecycle"))
    app.startup().startup()
    assert app.is_started is True
    app.shutdown()
    app.shutdown()
    with pytest.raises(AppStateError):
        app.startup()


# ------------------------------------------------------------------- get_logger
def test_get_logger_returns_stdlib_logger_with_app_id() -> None:
    app = create_app(_settings("log-app"), use_http=False)
    logger = get_logger(app.ctx, "unit")
    assert isinstance(logger, logging.Logger)
    assert logger.name == "apexpilot.log-app.unit"

    records: list[logging.LogRecord] = []

    class _Capture(logging.Handler):
        def emit(self, record: logging.LogRecord) -> None:
            records.append(record)

    handler = _Capture()
    logger.addHandler(handler)
    try:
        logger.info("hello")
    finally:
        logger.removeHandler(handler)

    assert len(records) == 1
    assert getattr(records[0], APP_ID_ATTR) == app.ctx.app_id
    assert hasattr(records[0], TRACE_ID_ATTR)


def test_get_logger_respects_host_root_handler() -> None:
    """根 logger 已有 handler 时，SDK 不自建 handler（避免重复输出）。"""
    root = logging.getLogger()
    app = create_app(_settings("log-host"), use_http=False)
    host_handler = logging.StreamHandler()
    before = list(root.handlers)
    root.addHandler(host_handler)
    try:
        logger = get_logger(app.ctx, "host")
        assert logger.propagate is True
        assert all(not getattr(h, "_apexpilot_own_handler", False) for h in logger.handlers)
        assert host_handler in root.handlers  # 宿主 handler 原样保留
    finally:
        root.removeHandler(host_handler)
        assert root.handlers == before


def test_get_logger_does_not_change_root_level() -> None:
    root = logging.getLogger()
    before = root.level
    app = create_app(_settings("log-level", log_level="DEBUG"), use_http=False)
    get_logger(app.ctx)
    assert root.level == before
    app.ctx.logger.debug("debug message")  # 不抛异常即可
