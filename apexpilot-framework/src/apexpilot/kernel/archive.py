"""归档解压安全：Zip Slip 与 Zip Bomb 的统一防护。

## 为什么是内核原语

「用户上传一个 zip，我们解开它」这个动作在 agent 系统里到处都是：插件包、技能包、
工作流模板、沙箱产物导入。每一处自己写解压循环，就会有一处忘掉其中一条检查——
而这三条检查的失效后果都不是「报错」，是**静默地写到不该写的位置**或**把磁盘撑爆**：

- **Zip Slip**（路径穿越）：条目名写成 ``../../etc/cron.d/x`` 或绝对路径，解压后
  落到目标目录之外。只判 ``name.startswith("/")`` 不够——``a/../../b`` 不命中该判据，
  必须在 ``realpath`` 之后再比对前缀。
- **Zip Bomb**（压缩炸弹）：42 KB 的包解出 4 PB。必须在**解压前**按元数据
  （``file_size`` / ``compress_size``）判定，解压后再看已经晚了。
- **文件数炸弹**：单文件不大但有几百万个，撑爆 inode。

## 边界

- 只做**校验与安全解压**，不做上传、不做病毒扫描、不做格式识别（那是 adapters/宿主）；
- 阈值由调用方按场景给（插件包和用户素材的上限差两个数量级），本模块只给一组
  保守默认值；
- 符号链接条目一律按普通文件写入，不还原链接——链接是 Zip Slip 的常见变体，
  还原它等于把校验绕过去。
"""

from __future__ import annotations

import os
import shutil
import zipfile
from dataclasses import dataclass
from io import BytesIO

__all__ = (
    "DEFAULT_MAX_ARCHIVE_SIZE",
    "DEFAULT_MAX_FILES",
    "DEFAULT_MAX_RATIO",
    "DEFAULT_MAX_UNCOMPRESSED",
    "ZipPolicy",
    "ZipSecurityError",
    "safe_extract",
    "validate_zip",
)

#: 压缩包本体上限（默认 100 MB）
DEFAULT_MAX_ARCHIVE_SIZE = 100 * 1024 * 1024
#: 解压后总大小上限（默认 1 GB）
DEFAULT_MAX_UNCOMPRESSED = 1024 * 1024 * 1024
#: 文件数上限
DEFAULT_MAX_FILES = 10_000
#: 单文件压缩比上限（Zip Bomb 判据）
DEFAULT_MAX_RATIO = 200


class ZipSecurityError(ValueError):
    """ZIP 安全校验失败。"""


@dataclass
class ZipPolicy:
    """ZIP 解压安全阈值。

    ``max_ratio`` 按**单文件**判而不是整包：整包比值会被大量已压缩文件（jpg/png）
    摊平，炸弹只要混在一堆图片里就能绕过；单文件比值才抓得住「一个条目解出 4 GB」。
    """

    max_archive_size: int = DEFAULT_MAX_ARCHIVE_SIZE
    max_uncompressed: int = DEFAULT_MAX_UNCOMPRESSED
    max_files: int = DEFAULT_MAX_FILES
    max_ratio: int = DEFAULT_MAX_RATIO


def validate_zip(data: bytes, policy: ZipPolicy | None = None) -> None:
    """校验 ZIP 包是否安全（压缩包大小 + 解压总大小 + 文件数 + 单文件压缩比）。

    不落盘，只读元数据。失败抛 :class:`ZipSecurityError`。
    """
    p = policy or ZipPolicy()
    if len(data) > p.max_archive_size:
        raise ZipSecurityError(f"压缩包超过大小限制: {len(data)} > {p.max_archive_size}")
    if data[:4] != b"PK\x03\x04":
        raise ZipSecurityError("不是合法的 zip 文件（魔数校验失败）")
    try:
        zf = zipfile.ZipFile(BytesIO(data))
    except zipfile.BadZipFile as exc:
        raise ZipSecurityError(f"zip 文件损坏: {exc}") from exc

    with zf:
        total = 0
        count = 0
        for info in zf.infolist():
            if info.is_dir():
                continue
            count += 1
            if count > p.max_files:
                raise ZipSecurityError(f"文件数超过限制: {count} > {p.max_files}")
            total += info.file_size
            if total > p.max_uncompressed:
                raise ZipSecurityError(f"解压总大小超过限制: {total} > {p.max_uncompressed}")
            if info.compress_size > 0 and (info.file_size / info.compress_size) > p.max_ratio:
                raise ZipSecurityError(f"极端压缩比（Zip Bomb 防护）: {info.filename}")


def safe_extract(
    zf: zipfile.ZipFile, dest_dir: str, policy: ZipPolicy | None = None
) -> int:
    """把 ``zf`` 安全解压到 ``dest_dir``，返回解压文件数。

    防 Zip Slip：条目名先拒绝对路径与 ``..`` 段，落入路径 ``realpath`` 后**再**
    校验是否仍在目标目录内——两道都要，前者挡明显攻击，后者挡符号链接与
    ``a/../../b`` 这类绕过写法。
    """
    p = policy or ZipPolicy()
    dest_resolved = os.path.realpath(dest_dir)
    total = 0
    count = 0
    for info in zf.infolist():
        if info.is_dir():
            continue
        name = info.filename.replace("\\", "/")
        if name.startswith("/") or ".." in name.split("/"):
            raise ZipSecurityError(f"路径穿越拦截: {info.filename}")
        target = os.path.realpath(os.path.join(dest_dir, name))
        if target != dest_resolved and not target.startswith(dest_resolved + os.sep):
            raise ZipSecurityError(f"路径穿越拦截: {info.filename}")
        count += 1
        if count > p.max_files:
            raise ZipSecurityError(f"文件数超过限制: {count} > {p.max_files}")
        total += info.file_size
        if total > p.max_uncompressed:
            raise ZipSecurityError(f"解压总大小超过限制: {total} > {p.max_uncompressed}")
        os.makedirs(os.path.dirname(target), exist_ok=True)
        with zf.open(info) as src, open(target, "wb") as out:
            shutil.copyfileobj(src, out)
    return count
