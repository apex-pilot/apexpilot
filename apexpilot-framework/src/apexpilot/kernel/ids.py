"""可读 ID 生成：``{prefix}_{timestamp}_{random}``。

## 为什么不用裸 uuid4

日志、工单、前端 URL 里到处都是 id。裸 uuid 有两个问题：**看不出类型**（
``a3f9...`` 是任务还是会话？），**看不出时间**（排查「这条记录是哪天建的」要回表）。
带前缀 + 时间戳的形态让这两件事都能用肉眼完成。

代价是**不保证全局唯一**（同秒同前缀仍有碰撞可能，靠 8 位随机兜住）。所以：
- 需要强唯一的地方用 uuid4 / 数据库自增（本模块不适用）；
- 需要「人能读、能按时间排、能看出实体类型」的地方用它。

## 时间戳用本地时间

``%Y%m%d%H%M%S`` 取本地时区。跨时区部署时同一前缀的 id 排序会与真实时间不一致——
这是刻意的取舍：ID 是给人看的，本机时间才是运维眼里的时间。需要严格 UTC 的场景
不要用本模块，直接用 ``uuid4().hex``。
"""

from __future__ import annotations

import uuid
from datetime import datetime

__all__ = (
    "generate_id",
    "is_valid_id",
)


def generate_id(prefix: str) -> str:
    """生成带前缀的 ID。

    格式 ``{prefix}_{YYYYmmddHHMMSS}_{8位hex}``，例如 ``task_20260825143012_a3f9b2c1``。

    :param prefix: 前缀（``task`` / ``session`` / ``tool_call`` 等），会被 ``strip``；
        空前缀返回不带前缀的形态而不是报错——日志里缺个前缀比抛异常打断业务好。

    **前缀原样拼接**（含下划线，如 ``tool_call``）：ID 会进数据库与 URL，改分隔符
    等于让历史数据与新数据长得不一样，检索按前缀切分的地方会全部失效。
    """
    safe = str(prefix or "").strip()
    timestamp = datetime.now().strftime("%Y%m%d%H%M%S")
    random_part = uuid.uuid4().hex[:8]
    if not safe:
        return f"{timestamp}_{random_part}"
    return f"{safe}_{timestamp}_{random_part}"


def is_valid_id(id_str: str, prefix: str) -> bool:
    """粗校验：非空、且以 ``{prefix}_`` 开头。

    只做形状校验，**不校验时间戳是否合法、随机段是否 8 位**——它的用途是
    「路由参数看起来像不像这个实体的 id」，不是「这个 id 真实存在」。

    用 ``startswith(prefix + "_")`` 而不是按 ``_`` 切分后比第一段：多段前缀
    （``tool_call``）切分后第一段是 ``tool``，会把自己生成的 id 判成非法。
    """
    safe = str(prefix or "").strip()
    if not id_str or not safe:
        return False
    return str(id_str).startswith(f"{safe}_")
