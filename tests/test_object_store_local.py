"""LocalFileStore：本地目录实现的 ObjectStore。

重点在**路径穿越防护**——本地文件存储要是能写出根目录，等于把整个磁盘暴露给
任何能控制 key 的输入（比如用户上传的文件名）。
"""

from __future__ import annotations

import pytest

from apexpilot.adapters.object_store import LocalFileStore
from apexpilot.kernel.storage import ObjectStore, StorageError


@pytest.fixture
def store(tmp_path):
    return LocalFileStore(tmp_path / "objects")


class TestProtocol:
    def test_is_object_store(self, store):
        assert isinstance(store, ObjectStore)

    def test_creates_root(self, tmp_path):
        root = tmp_path / "deep" / "nested" / "objects"
        store = LocalFileStore(root)
        assert root.is_dir()
        assert store.root == root.resolve()


class TestBasicOps:
    def test_put_get_roundtrip(self, store):
        store.put("docs/a.txt", b"hello")
        assert store.get("docs/a.txt") == b"hello"

    def test_put_overwrites(self, store):
        store.put("a.txt", b"one")
        store.put("a.txt", b"two")
        assert store.get("a.txt") == b"two"

    def test_put_bytes_only(self, store):
        """二进制安全：不能因为内容里有 \\x00 或非 UTF-8 就坏掉。"""
        payload = bytes(range(256))
        store.put("bin/dat", payload)
        assert store.get("bin/dat") == payload

    def test_delete_is_idempotent(self, store):
        store.put("a.txt", b"x")
        store.delete("a.txt")
        store.delete("a.txt")  # 再删一次不报错（协议要求）

    def test_exists(self, store):
        assert store.exists("a.txt") is False
        store.put("a.txt", b"x")
        assert store.exists("a.txt") is True

    def test_get_missing_raises(self, store):
        with pytest.raises(StorageError, match="对象不存在"):
            store.get("nope.txt")


class TestListPrefix:
    def test_lists_all(self, store):
        store.put("a.txt", b"1")
        store.put("docs/b.txt", b"2")
        store.put("docs/c.txt", b"3")

        assert set(store.list_prefix("")) == {"a.txt", "docs/b.txt", "docs/c.txt"}

    def test_filters_by_prefix(self, store):
        store.put("a.txt", b"1")
        store.put("docs/b.txt", b"2")

        assert store.list_prefix("docs") == ("docs/b.txt",)

    def test_missing_prefix_returns_empty(self, store):
        assert store.list_prefix("nope") == ()


class TestPathTraversal:
    """key 必须被困在 root 内——这是本地存储的核心安全边界。"""

    @pytest.mark.parametrize(
        "bad_key",
        [
            "../escape.txt",
            "../../etc/passwd",
            "a/../../escape.txt",
            "/etc/passwd",
            "..\\escape.txt",          # Windows 风格反斜杠
            "C:\\Windows\\evil.txt",   # 盘符
            "",
            "   ",
        ],
    )
    def test_rejects_escaping_keys(self, store, bad_key):
        with pytest.raises(StorageError):
            store.put(bad_key, b"x")

    def test_rejects_on_read_too(self, store):
        """不光写入要拦，读也要拦——否则可以读任意文件。"""
        with pytest.raises(StorageError):
            store.get("../secret.txt")

    def test_rejects_on_exists(self, store):
        with pytest.raises(StorageError):
            store.exists("../secret.txt")

    def test_allows_nested_dots_in_name(self, store):
        """文件名里有点是合法的，只有作为路径段的 .. 才危险。"""
        store.put("a..b/c..d.txt", b"x")
        assert store.get("a..b/c..d.txt") == b"x"


class TestPresign:
    def test_presign_not_supported(self, store):
        """本地文件签不出限时凭证，必须明确报错而不是给个 file:// 骗人。"""
        store.put("a.txt", b"x")
        with pytest.raises(StorageError, match="不支持 presign"):
            store.presign("a.txt")


class TestHousekeeping:
    def test_prunes_empty_dirs_on_delete(self, store):
        store.put("deep/nested/a.txt", b"x")
        store.delete("deep/nested/a.txt")
        assert not (store.root / "deep" / "nested").exists()
        assert not (store.root / "deep").exists()

    def test_keeps_non_empty_dirs(self, store):
        store.put("d/a.txt", b"1")
        store.put("d/b.txt", b"2")
        store.delete("d/a.txt")
        assert (store.root / "d").is_dir()

    def test_no_tmp_files_left_behind(self, store):
        store.put("a.txt", b"x")
        leftovers = [p for p in store.root.rglob(".tmp-*")]
        assert leftovers == []

    def test_list_ignores_tmp_files(self, store):
        store.put("a.txt", b"x")
        (store.root / ".tmp-stale").write_bytes(b"junk")
        assert store.list_prefix("") == ("a.txt",)
