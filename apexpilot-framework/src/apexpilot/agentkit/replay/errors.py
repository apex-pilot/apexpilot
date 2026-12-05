"""tape 的错误。"""

from __future__ import annotations

__all__ = ("TapeError", "TapeMissError")


class TapeError(Exception):
    """tape 层的错误基类。"""


class TapeMissError(TapeError):
    """replay 模式下没命中：**不降级、不联网**，直接报。

    降级去打真实模型的代价不是钱，是「确定性」：测试会变成「偶尔联网、偶尔结果不同」
    却仍然是绿的——那比没有 tape 更糟，因为它看上去在验证什么。

    信息要能直接照做（G-ABI 那条门禁的结论）：缺的是哪条 key、哪条请求、现在该做什么。
    """

    def __init__(
        self,
        key: str,
        *,
        model_id: str,
        recorded: int,
        preview: str = "",
    ) -> None:
        self.key = key
        self.model_id = model_id
        self.recorded = recorded
        self.preview = preview
        hint = (
            f"tape 里现有 {recorded} 条，没有一条匹配这个请求。"
            "可能原因：①messages/工具描述/options 变了（key 是内容哈希，改一个字就会 miss）；"
            "②用错了 tape 文件；③这条请求从未录过。"
            "修法：用 TapeMode.RECORD 重跑一次生成 tape，或用 TapeMode.AUTO 边用边录。"
        )
        detail = f"\n  请求预览：{preview}" if preview else ""
        super().__init__(f"tape 未命中 key={key} model={model_id}。{hint}{detail}")
