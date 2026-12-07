"""执行重放的第一层：模型响应 tape（录下来、按同样请求放回去）。

为什么单独一层而不是直接做「重放整个执行」：模型输出本身不可复现（温度、版本、供应商
漂移），所以「重放」必须先有**确定性**，再有**对比**。这个包只负责确定性——它让一次
模型调用可被完整录下并按内容哈希放回，于是：

- 依赖模型的测试不再需要 API key，也不再随机闪红；
- 后续的「工具调用序列对比」才有意义（不然每次工具序列都可能不同，只能比结构）。

不做的事（规格 §5）：不录工具结果、不按序号回放、不假装能自动脱敏、不含工具序列对比。
"""

from __future__ import annotations

from .consistency import (
    DEFAULT_MAX_MISMATCHES,
    ConsistencyReport,
    DeterminismPolicy,
    StateMismatch,
    diff_states,
    verify_replay,
)
from .errors import TapeError, TapeMissError
from .models import TAPE_SCHEMA_VERSION, TapeEntry
from .provider import TapeMode, TapeProvider, tape_key
from .sequence import (
    ArgumentChange,
    ArgumentDiff,
    DiffKind,
    SequenceDiff,
    SequenceError,
    SequenceReport,
    ToolStep,
    compare_sequences,
    tool_sequence,
    tool_sequence_from_chunks,
)
from .store import FileTapeStore, MemoryTapeStore, TapeStore

__all__ = (
    "DEFAULT_MAX_MISMATCHES",
    "ConsistencyReport",
    "DeterminismPolicy",
    "StateMismatch",
    "diff_states",
    "verify_replay",
    "TAPE_SCHEMA_VERSION",
    "ArgumentChange",
    "ArgumentDiff",
    "DiffKind",
    "FileTapeStore",
    "MemoryTapeStore",
    "SequenceDiff",
    "SequenceError",
    "SequenceReport",
    "TapeEntry",
    "TapeError",
    "TapeMissError",
    "TapeMode",
    "TapeProvider",
    "TapeStore",
    "ToolStep",
    "compare_sequences",
    "tape_key",
    "tool_sequence",
    "tool_sequence_from_chunks",
)
