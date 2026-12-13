"""插件运行时（``apexpilot.plugin``）的行为契约

四件事一旦破了，插件在现场的表现都是「装了但从来跑不动」：

1. ``Ctx`` 的域名白名单 —— ``None`` 是「不限制」、``[]`` 是「全禁」（两者混了就是默认放行）；
2. SSRF 拦截 —— 内网 / 云元数据地址必须拒；
3. ``@tool`` 的 schema 推导 —— 注入的 ``ctx`` 不能出现在参数里，docstring 的 Args 段要补进说明；
4. 执行入口 —— ``python -m apexpilot.plugin.runner`` 能真的把工具跑起来并回传哨兵结果。
"""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest

from apexpilot.plugin import Ctx, PluginError, build_schema, tool
from apexpilot.plugin.context import _assert_url_allowed, host_allowed

SRC = Path(__file__).resolve().parents[1] / "apexpilot-framework" / "src"


# ── 域名白名单 ────────────────────────────────────────────────────────


def test_none_means_no_restriction():
    assert host_allowed("anything.example.com", None) is True


def test_empty_list_blocks_everything():
    assert host_allowed("api.example.com", []) is False


def test_exact_host_and_case_insensitive():
    assert host_allowed("API.Example.COM", ["api.example.com"]) is True


def test_wildcard_also_matches_bare_domain():
    assert host_allowed("example.com", ["*.example.com"]) is True
    assert host_allowed("a.b.example.com", ["*.example.com"]) is True
    assert host_allowed("notexample.com", ["*.example.com"]) is False


def test_trailing_dot_is_normalized():
    assert host_allowed("api.example.com.", ["api.example.com"]) is True


def test_blank_pattern_does_not_match_everything():
    assert host_allowed("api.example.com", ["", "  "]) is False


# ── SSRF ────────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    "url",
    [
        "http://127.0.0.1/admin",
        "http://10.0.0.5/",
        "http://172.16.3.4/",
        "http://192.168.1.1/",
        "http://169.254.169.254/latest/meta-data/",
        "http://localhost:8000/",
        "http://metadata/",
    ],
)
def test_private_and_metadata_addresses_are_rejected(url: str):
    with pytest.raises(PluginError) as exc:
        _assert_url_allowed(url)
    assert exc.value.code == "ssrf_blocked"


def test_non_http_scheme_is_rejected():
    with pytest.raises(PluginError) as exc:
        _assert_url_allowed("file:///etc/passwd")
    assert exc.value.code == "bad_scheme"


def test_public_ip_and_domain_pass():
    _assert_url_allowed("https://93.184.216.34/")
    _assert_url_allowed("https://api.example.com/orders")


# ── Ctx：身份注入与密钥降级 ──────────────────────────────────────────


def test_ctx_secret_returns_default_instead_of_raising():
    ctx = Ctx(user_id="u1", plugin_id="p1", secrets={"token": "sk-1"})
    assert ctx.secret("token") == "sk-1"
    assert ctx.secret("missing", "fallback") == "fallback"
    assert ctx.has_secret("token") is True
    assert ctx.has_secret("missing") is False


def test_ctx_defaults_to_blocking_all_hosts():
    ctx = Ctx(user_id="u1", plugin_id="p1")
    assert ctx.allowed_hosts == []
    assert ctx.http.allowed_hosts == []


# ── @tool 与 schema ─────────────────────────────────────────────────


def test_ctx_param_is_not_exposed_to_the_model():
    @tool(desc="查订单")
    def query(ctx: Ctx, order_id: str) -> dict:
        """查订单

        Args:
            order_id: 订单号，形如 ORD-123
        """
        return {"order_id": order_id}

    schema = build_schema(query)
    assert "ctx" not in schema["properties"]
    assert schema["required"] == ["order_id"]
    assert schema["properties"]["order_id"]["description"] == "订单号，形如 ORD-123"
    assert schema["additionalProperties"] is False


def test_ctx_annotation_by_name_is_also_skipped():
    # 注解名以 Ctx 结尾的参数同样应被视为注入项（不限定必须是 ctx 这个名字）
    def fn(context: Ctx, n: int) -> int:
        return n

    schema = build_schema(fn)
    assert list(schema["properties"]) == ["n"]


def test_default_value_is_not_required():
    @tool(desc="排序")
    def sort_lines(text: str = "") -> dict:
        return {"text": text}

    schema = build_schema(sort_lines)
    assert schema["required"] == []
    assert schema["properties"]["text"]["type"] == "string"


def test_duplicate_tool_name_is_rejected():
    @tool(desc="一", name="dup_tool_name_case")
    def first() -> int:
        return 1

    with pytest.raises(ValueError, match="工具名重复"):

        @tool(desc="二", name="dup_tool_name_case")
        def second() -> int:
            return 2


# ── 执行入口 ─────────────────────────────────────────────────────────


def test_runner_runs_a_tool_and_emits_sentinel(tmp_path: Path):
    plugin = tmp_path / "plugin"
    plugin.mkdir()
    (plugin / "tool.py").write_text(
        "from apexpilot.plugin import Ctx, tool\n"
        "\n"
        "@tool(desc='排序去重')\n"
        "def sort_lines(ctx: Ctx, text: str = '') -> dict:\n"
        "    lines = sorted({l.strip() for l in (text or '').splitlines() if l.strip()})\n"
        "    return {'lines': lines, 'plugin': ctx.plugin_id}\n",
        encoding="utf-8",
    )
    env = {
        "PYTHONPATH": str(SRC),
        "PATH": "/usr/bin:/bin",
        "PYTHONDONTWRITEBYTECODE": "1",
    }

    proc = subprocess.run(
        [
            sys.executable,
            "-m",
            "apexpilot.plugin.runner",
            str(plugin),
            "sort_lines",
            json.dumps({"text": "b\na\nb"}),
            json.dumps({"user_id": "u1", "plugin_id": "p1"}),
        ],
        capture_output=True,
        text=True,
        env=env,
        timeout=60,
    )

    assert proc.returncode == 0, proc.stderr
    marker = "__EXT_RESULT__"
    line = next(
        (ln for ln in reversed(proc.stdout.splitlines()) if ln.startswith(marker)),
        "",
    )
    payload = json.loads(line[len(marker) :])
    assert payload["ok"] is True
    assert payload["result"] == {"lines": ["a", "b"], "plugin": "p1"}


def test_runner_reports_missing_tool_as_structured_error(tmp_path: Path):
    plugin = tmp_path / "plugin"
    plugin.mkdir()
    (plugin / "tool.py").write_text("VALUE = 1\n", encoding="utf-8")
    env = {
        "PYTHONPATH": str(SRC),
        "PATH": "/usr/bin:/bin",
        "PYTHONDONTWRITEBYTECODE": "1",
    }

    proc = subprocess.run(
        [sys.executable, "-m", "apexpilot.plugin.runner", str(plugin), "nope", "{}", "{}"],
        capture_output=True,
        text=True,
        env=env,
        timeout=60,
    )

    assert proc.returncode == 1
    marker = "__EXT_RESULT__"
    line = next(
        (ln for ln in reversed(proc.stdout.splitlines()) if ln.startswith(marker)),
        "",
    )
    payload = json.loads(line[len(marker) :])
    assert payload["ok"] is False
    assert "找不到工具" in payload["error"]
