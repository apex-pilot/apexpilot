"""tape 的数据形态。

设计上只存**已经聚合好的 chunk 序列**：流式与非流式共享一份记录（非流式本来就是
把流聚合出来的），所以不需要为两者各存一份——两份一定会不同步。
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Mapping

from ..message import ToolCall
from ..model import ModelChunk, Usage

__all__ = ("TapeEntry", "TAPE_SCHEMA_VERSION")

#: tape 文件格式版本。字段变化时改它，旧文件由 store 决定接受还是拒绝。
TAPE_SCHEMA_VERSION = 1


def _chunk_to_dict(chunk: ModelChunk) -> dict[str, Any]:
    return {
        "text": chunk.delta_text,
        "tool_calls": [call.to_dict() for call in chunk.delta_tool_calls],
        "usage": None
        if chunk.usage is None
        else {
            "input_tokens": chunk.usage.input_tokens,
            "output_tokens": chunk.usage.output_tokens,
        },
        "finish_reason": chunk.finish_reason,
    }


def _chunk_from_dict(data: Mapping[str, Any]) -> ModelChunk:
    usage_raw = data.get("usage")
    usage = (
        None
        if not isinstance(usage_raw, Mapping)
        else Usage(
            input_tokens=int(usage_raw.get("input_tokens", 0) or 0),
            output_tokens=int(usage_raw.get("output_tokens", 0) or 0),
        )
    )
    return ModelChunk(
        delta_text=str(data.get("text", "") or ""),
        delta_tool_calls=tuple(
            ToolCall.from_dict(item) for item in data.get("tool_calls", ()) or ()
        ),
        usage=usage,
        finish_reason=data.get("finish_reason"),
    )


@dataclass(frozen=True)
class TapeEntry:
    """一条录制结果。

    ``key`` 是请求内容的哈希（见 ``provider.tape_key``），所以它本身不含时间信息：
    任何时间性内容进了主键，命中率就永远是 0。``created_at`` 只是元数据，给排查用。
    """

    key: str
    model_id: str
    chunks: tuple[ModelChunk, ...]
    created_at: str = ""
    note: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "key": self.key,
            "model_id": self.model_id,
            "created_at": self.created_at,
            "note": self.note,
            "chunks": [_chunk_to_dict(chunk) for chunk in self.chunks],
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> TapeEntry:
        if not isinstance(data, Mapping):
            raise TypeError(f"TapeEntry 必须是映射，当前为 {type(data).__name__}")
        chunks_raw = data.get("chunks")
        if not isinstance(chunks_raw, (list, tuple)):
            raise TypeError(f"TapeEntry.chunks 必须是数组，当前为 {type(chunks_raw).__name__}")
        return cls(
            key=str(data.get("key", "") or ""),
            model_id=str(data.get("model_id", "") or ""),
            chunks=tuple(
                _chunk_from_dict(item) for item in chunks_raw if isinstance(item, Mapping)
            ),
            created_at=str(data.get("created_at", "") or ""),
            note=str(data.get("note", "") or ""),
        )
