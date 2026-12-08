"""OpenAI 兼容的嵌入实现：**真正的语义向量，且零第三方依赖**。

## 为什么不用 httpx / openai 这个 SDK

架构的硬约束是核心 ``dependencies = []``。而"调一个 HTTP 接口拿向量"这件事，
``urllib`` 就够了：一次请求只有一个读者、没有连接池复用的强需求、也不涉及流式。
所以这里沿用 :mod:`apexpilot.providers.openai_compat` 的做法——标准库发请求，
阻塞读取丢进线程，不破坏事件循环。

代价只有一个：**不支持 HTTP/2 与连接复用**。对「入库时批量嵌入」「检索时单条嵌入」
这类低频调用，这点开销可以忽略；真要高频，宿主注入自己的 ``transport`` 即可。

## 它解决的是什么

:class:`~apexpilot.adapters.embedding.hashing.HashingEmbedding` 能跑通链路，
但**没有同义词语义**（"模型网关" 与 "model gateway" 在它眼里毫不相干）。
真实检索要的恰恰是这个语义。所以：

- 不给任何配置：用 ``HashingEmbedding``，链路能跑、检索是词面级；
- 给一个 ``api_key``（或自建兼容网关的 ``base_url``）：用本类，检索是真语义。

两者都满足 ``EmbeddingProvider`` 协议，切换只改构造那一行。
"""

from __future__ import annotations

import asyncio
import json
import urllib.error
import urllib.request
from typing import Any, Callable, Mapping, Sequence, Tuple

from ...kernel.embedding import EmbeddingError

__all__ = ("OpenAICompatEmbedding",)

#: 常见模型的默认维度。``dim`` 不传时按它取；表里没有就要求显式给。
_KNOWN_DIMS: Mapping[str, int] = {
    "text-embedding-3-small": 1536,
    "text-embedding-3-large": 3072,
    "text-embedding-ada-002": 1536,
    "bge-m3": 1024,
    "text2vec-large-chinese": 1024,
}

#: 单次请求最多带多少条。多数兼容网关对批量上限有约束，64 是保守值。
_DEFAULT_BATCH = 64


def _resolve_dim(model: str) -> int | None:
    """按模型名查维度。先精确匹配，再去掉 ``:tag`` 后缀匹配。

    后者是刚需：从 ollama 拉下来的模型名天然带 tag（``bge-m3:latest``），
    而维度表里存的是不带 tag 的名字。要求调用方因为这个后缀额外传 ``dim``，
    等于把供应商的命名习惯变成使用负担。

    只去掉**第一个**冒号及其后内容：模型名里带冒号的真实情况极少，
    而 ``bge-m3:latest`` / ``qwen2:7b`` 这种 tag 形式是常态。
    """
    if model in _KNOWN_DIMS:
        return _KNOWN_DIMS[model]
    base, sep, _tag = model.partition(":")
    if sep and base in _KNOWN_DIMS:
        return _KNOWN_DIMS[base]
    return None


class OpenAICompatEmbedding:
    """走 ``POST {base_url}/embeddings`` 的嵌入实现。

    :param api_key: 供应商密钥。**不必是 OpenAI 的**——任何兼容该形状的网关都行。
    :param base_url: 接口前缀，默认 ``https://api.openai.com/v1``。
    :param model: 模型名。同时用于 ``model_id`` 与默认维度查表。
    :param dim: 向量维度。不传则按 :data:`_KNOWN_DIMS` 查；查不到必须显式给，
        因为 ``VectorStore`` 需要事先知道维度才能建索引。
    :param timeout: 单次请求超时（秒）。
    :param batch_size: 一次请求最多几条；超出自动分片。
    :param transport: 可注入的发送函数，签名 ``(url, headers, body, timeout) -> dict``。
        默认用 urllib；测试与自建连接池都从这里接。
    """

    __slots__ = (
        "_api_key",
        "_base_url",
        "_model",
        "_dim",
        "_timeout",
        "_batch",
        "_transport",
    )

    #: 与 :class:`HashingEmbedding` 区分：这个实现有真正的同义词语义。
    is_semantic = True

    def __init__(
        self,
        *,
        api_key: str,
        model: str = "text-embedding-3-small",
        base_url: str = "https://api.openai.com/v1",
        dim: int | None = None,
        timeout: float = 30.0,
        batch_size: int = _DEFAULT_BATCH,
        transport: (
            Callable[[str, Mapping[str, str], bytes, float], Mapping[str, Any]] | None
        ) = None,
    ) -> None:
        if not api_key or not api_key.strip():
            raise EmbeddingError("OpenAICompatEmbedding 需要 api_key")
        if not base_url or not base_url.strip():
            raise EmbeddingError("OpenAICompatEmbedding 需要 base_url")
        if not model or not model.strip():
            raise EmbeddingError("OpenAICompatEmbedding 需要 model")
        resolved_dim = dim if dim is not None else _resolve_dim(model)
        if resolved_dim is None:
            raise EmbeddingError(
                f"未知模型 {model!r} 的维度，请显式传 dim=；"
                f"已知模型：{', '.join(sorted(_KNOWN_DIMS))}"
                f"（带 :tag 后缀的名字会先去掉后缀再查）"
            )
        if resolved_dim <= 0:
            raise EmbeddingError(f"dim 必须为正数，当前 {resolved_dim!r}")
        if batch_size <= 0:
            raise EmbeddingError(f"batch_size 必须为正数，当前 {batch_size!r}")
        self._api_key = api_key
        self._base_url = base_url.rstrip("/")
        self._model = model
        self._dim = resolved_dim
        self._timeout = timeout
        self._batch = batch_size
        self._transport = transport or _urllib_transport

    # ------------------------------------------------------------------ 协议
    @property
    def dim(self) -> int:
        return self._dim

    @property
    def model_id(self) -> str:
        # 带上 base_url 的主体，避免「同一个模型名、两个不同网关」被当成同一索引
        host = self._base_url.split("//")[-1]
        return f"openai-compat:{self._model}@{host}"

    async def aembed(self, texts: Sequence[str]) -> Tuple[Tuple[float, ...], ...]:
        if not texts:
            return ()
        for index, text in enumerate(texts):
            if not isinstance(text, str):
                raise EmbeddingError(f"第 {index} 条不是字符串：{type(text).__name__}")

        out: list[Tuple[float, ...]] = []
        for start in range(0, len(texts), self._batch):
            chunk = list(texts[start : start + self._batch])
            out.extend(await self._embed_batch(chunk))

        # 条数不一致是最难查的错（「第 i 个 chunk 配第 i 个向量」的约定失效）
        if len(out) != len(texts):
            raise EmbeddingError(
                f"嵌入条数不符：请求 {len(texts)} 条，返回 {len(out)} 条"
            )
        return tuple(out)

    # ------------------------------------------------------------------ 内部
    async def _embed_batch(self, texts: Sequence[str]) -> list[Tuple[float, ...]]:
        body = json.dumps({"model": self._model, "input": list(texts)}).encode("utf-8")
        headers = {
            "Content-Type": "application/json",
            "Authorization": f"Bearer {self._api_key}",
        }
        url = f"{self._base_url}/embeddings"

        # 阻塞 IO 丢线程：urllib 没有异步接口，而一次请求只有一个读者
        payload = await asyncio.to_thread(self._transport, url, headers, body, self._timeout)

        data = payload.get("data")
        if not isinstance(data, list):
            raise EmbeddingError(f"响应缺少 data 字段：{str(payload)[:200]}")
        # 供应商可能乱序返回，按 index 归位
        ordered = sorted(data, key=lambda item: item.get("index", 0))
        vectors: list[Tuple[float, ...]] = []
        for item in ordered:
            raw = item.get("embedding")
            if not isinstance(raw, list):
                raise EmbeddingError(f"响应条目缺少 embedding：{str(item)[:200]}")
            vector = tuple(float(value) for value in raw)
            if len(vector) != self._dim:
                raise EmbeddingError(
                    f"维度不符：期望 {self._dim}，实际 {len(vector)}（model={self._model}）"
                )
            vectors.append(vector)
        return vectors

    def __repr__(self) -> str:
        return (
            f"OpenAICompatEmbedding(model={self._model!r}, dim={self._dim}, "
            f"base_url={self._base_url!r})"
        )


def _urllib_transport(
    url: str, headers: Mapping[str, str], body: bytes, timeout: float
) -> Mapping[str, Any]:
    """默认发送实现。失败一律转成 :class:`EmbeddingError`，附可读原因。"""
    request = urllib.request.Request(url, data=body, headers=dict(headers), method="POST")
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            raw = response.read()
    except urllib.error.HTTPError as exc:
        detail = ""
        try:
            detail = exc.read().decode("utf-8", "replace")[:300]
        except Exception:  # noqa: BLE001 - 读错误体失败不该掩盖原始错误
            pass
        raise EmbeddingError(f"嵌入接口返回 HTTP {exc.code}: {detail}") from exc
    except urllib.error.URLError as exc:
        raise EmbeddingError(f"嵌入接口不可达：{exc.reason}") from exc
    except TimeoutError as exc:
        raise EmbeddingError(f"嵌入接口超时（{timeout}s）") from exc

    try:
        return json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise EmbeddingError(f"响应不是合法 JSON：{raw[:200]!r}") from exc
