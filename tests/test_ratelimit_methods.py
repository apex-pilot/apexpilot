"""按 HTTP 方法限定限流规则。

同一个路径下常有「高频只读轮询」与「重量级写操作」并存（例如项目的 stats 与 DELETE），
纯前缀规则会把两者一起豁免。用 ``RateRule.methods`` 声明，比让宿主拼
``"GET /api/x"`` 这类路由字符串可靠：后者忘了拼，豁免就悄悄覆盖到写操作上。
"""

from __future__ import annotations

from apexpilot.gateway.ratelimit import RateLimit, RateLimitService, RateRule


def _service() -> RateLimitService:
    return RateLimitService(
        rules=(
            RateRule(
                name="projects_readonly",
                limit=RateLimit(capacity=600, refill_per_second=10.0),
                routes=("/api/projects/",),
                methods=("get", "head", "options"),  # 故意小写：构造期归一
            ),
            RateRule(
                name="projects",
                limit=RateLimit(capacity=30, refill_per_second=0.5),
                routes=("/api/projects/",),
            ),
        )
    )


def test_readonly_rule_matches_its_methods() -> None:
    service = _service()
    assert service.rule_for("/api/projects/1/stats", "GET").name == "projects_readonly"
    assert service.rule_for("/api/projects/1/stats", "HEAD").name == "projects_readonly"


def test_write_method_falls_back_to_stricter_rule() -> None:
    """DELETE 不能被只读豁免吃掉——它会落到同一前缀的普通规则上。"""
    service = _service()
    assert service.rule_for("/api/projects/1", "DELETE").name == "projects"
    assert service.rule_for("/api/projects/1", "POST").name == "projects"


def test_missing_method_does_not_claim_method_scoped_rule() -> None:
    """没给方法时，按方法限定的规则不命中——否则调用方漏传方法就等于全豁免。"""
    service = _service()
    assert service.rule_for("/api/projects/1").name == "projects"


def test_rule_without_methods_matches_any_method() -> None:
    service = _service()
    assert service.rule_for("/api/projects/1", "PUT").name == "projects"


def test_methods_are_normalized_to_upper_case() -> None:
    rule = RateRule(name="x", limit=RateLimit(capacity=1), routes=("/a",), methods=("get",))
    assert rule.methods == ("GET",)


def test_empty_or_bad_method_rejected() -> None:
    import pytest

    with pytest.raises(ValueError):
        RateRule(name="x", limit=RateLimit(capacity=1), routes=("/a",), methods=("",))
