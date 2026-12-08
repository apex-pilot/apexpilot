"""本地目录文件存储。

三个用途：

- 宿主没配对象存储时的**兜底**（不需要 S3/COS 也能跑）；
- 单机部署、嵌入式形态；
- 测试替身——比 mock 更真实，行为与生产一致。

**``presign`` 明确不支持**：本地文件没有「临时授权访问」这个概念。返回一个
``file://`` 路径是**误导**——任何有文件系统权限的进程都能读，那不等于签发了
限时凭证，调用方却会以为拿到了带时效的 URL。所以这里直接抛错，逼调用方走
「后端代理下载」（服务端自己读文件、按鉴权规则回给客户端），那条路是安全的。

**key 必须校验**：``../`` 能把读写点挪到根目录外，等于整个磁盘暴露给任何能
传到用户输入的地方。所有成员方法都先过 :meth:`_resolve`。
"""

from __future__ import annotations

import os
import tempfile
from pathlib import Path, PurePosixPath
from typing import Sequence

from ...kernel.storage import StorageError

__all__ = ("LocalFileStore",)


class LocalFileStore:
    """把本地目录当作 ``ObjectStore`` 用。

    .. code-block:: python

        store = LocalFileStore("~/.apexpilot/objects")
        store.put("docs/a.pdf", data, content_type="application/pdf")
        data = store.get("docs/a.pdf")

    :param root: 根目录。不存在时按需创建。
    """

    __slots__ = ("_root",)

    def __init__(self, root: str | os.PathLike) -> None:
        resolved = Path(root).expanduser()
        resolved.mkdir(parents=True, exist_ok=True)
        self._root = resolved.resolve()

    @property
    def root(self) -> Path:
        return self._root

    # ------------------------------------------------------------------ 写入
    def put(self, key: str, data: bytes, content_type: str = "") -> None:
        """写入；同 key 覆盖。

        ``content_type`` 被忽略：文件系统不存 MIME。保留参数是为了满足协议——
        调用方不该因为换了个后端就要改调用方式。
        """
        target = self._resolve(key)
        target.parent.mkdir(parents=True, exist_ok=True)
        # 先写临时文件再 rename：中途崩溃不会留下半个文件被当成完整内容读走
        fd, tmp_path = tempfile.mkstemp(dir=str(target.parent), prefix=".tmp-")
        try:
            with os.fdopen(fd, "wb") as handle:
                handle.write(data)
            os.replace(tmp_path, target)
        except Exception as exc:  # noqa: BLE001
            try:
                os.unlink(tmp_path)
            except OSError:
                pass
            raise StorageError(f"写入本地文件失败（key={key!r}）：{exc}") from exc

    def delete(self, key: str) -> None:
        """删除；不存在视为成功（协议要求幂等）。"""
        target = self._resolve(key)
        try:
            target.unlink()
        except FileNotFoundError:
            return
        except OSError as exc:
            raise StorageError(f"删除本地文件失败（key={key!r}）：{exc}") from exc
        # 顺手清掉空目录，避免删了几万个文件留下几千个空壳
        self._prune_empty_dirs(target.parent)

    # ------------------------------------------------------------------ 读取
    def get(self, key: str) -> bytes:
        target = self._resolve(key)
        try:
            return target.read_bytes()
        except FileNotFoundError as exc:
            raise StorageError(f"对象不存在（key={key!r}）") from exc
        except OSError as exc:
            raise StorageError(f"读取本地文件失败（key={key!r}）：{exc}") from exc

    def exists(self, key: str) -> bool:
        return self._resolve(key).is_file()

    def list_prefix(self, prefix: str) -> Sequence[str]:
        """列出前缀下的全部 key（相对 root 的 POSIX 形式），按字典序。"""
        base = self._resolve(prefix) if prefix else self._root
        if not base.exists():
            return ()
        keys: list[str] = []
        if base.is_file():
            return (self._to_key(base),)
        for path in sorted(base.rglob("*")):
            if path.is_file() and not path.name.startswith(".tmp-"):
                keys.append(self._to_key(path))
        return tuple(keys)

    def presign(self, key: str, expires: int = 3600) -> str:
        """不支持：本地文件无法签发限时凭证。

        调用方应走「后端代理下载」——由服务端读文件、按鉴权规则回给客户端。
        """
        raise StorageError(
            "LocalFileStore 不支持 presign：本地文件无法签发限时访问凭证"
            "（返回 file:// 路径会误导为「已授权」，任何有文件权限的进程都能读）。"
            "请改走服务端代理下载。"
        )

    # ------------------------------------------------------------------ 内部
    def _resolve(self, key: str) -> Path:
        """把 key 解析成 root 下的绝对路径，越界直接拒绝。"""
        raw = str(key or "").strip()
        if not raw:
            raise StorageError("key 不能为空")
        # 统一成 POSIX 形式再检查：Windows 的反斜杠也要拦住
        normalized = raw.replace("\\", "/")
        if normalized.startswith("/") or (len(normalized) > 1 and normalized[1] == ":"):
            raise StorageError(f"key 必须是相对路径，不接受绝对路径：{key!r}")

        pure = PurePosixPath(normalized)
        if ".." in pure.parts:
            raise StorageError(f"key 不能包含 '..'：{key!r}")

        target = (self._root / pure).resolve()
        # 双保险：即使前面的检查漏了，也确认最终路径仍在 root 内
        try:
            target.relative_to(self._root)
        except ValueError as exc:
            raise StorageError(f"key 越出存储根目录：{key!r}") from exc
        return target

    def _to_key(self, path: Path) -> str:
        return path.relative_to(self._root).as_posix()

    def _prune_empty_dirs(self, start: Path) -> None:
        current = start
        while current != self._root and current.is_dir():
            try:
                next(current.iterdir())
                return  # 还有内容，停
            except StopIteration:
                try:
                    current.rmdir()
                except OSError:
                    return
                current = current.parent

    def __repr__(self) -> str:
        return f"LocalFileStore(root={self._root!s})"
