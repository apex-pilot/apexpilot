"""``kernel.blob_store``：内容寻址、LRU、TTL、原子写、重启重建索引。"""

from __future__ import annotations

import json
import os
import pathlib
import shutil
import tempfile

import pytest

from apexpilot.kernel.blob_store import BoundedBlobStore


@pytest.fixture()
def tmp_path():
    """进程内临时目录。

    不用 pytest 自带的 ``tmp_path``：本仓库的测试环境里它的 base 目录建不起来
    （sandbox 层已存在同名路径），``mkdtemp`` 则稳定可用。
    """
    path = tempfile.mkdtemp(prefix="blob-store-")
    try:
        yield pathlib.Path(path)
    finally:
        shutil.rmtree(path, ignore_errors=True)


def _store(tmp_path, **kwargs) -> BoundedBlobStore:
    return BoundedBlobStore(str(tmp_path / "blobs"), **kwargs)


def test_same_content_gets_same_id_and_one_file(tmp_path):
    store = _store(tmp_path)
    key = store.put({"a": 1})
    assert store.put({"a": 1}) == key
    assert store.put({"a": 2}) != key
    assert len([n for n in os.listdir(store.root) if n.endswith(".json")]) == 2


def test_roundtrip_and_missing(tmp_path):
    store = _store(tmp_path)
    key = store.put({"text": "中文内容", "n": [1, 2]})
    assert store.get(key) == {"text": "中文内容", "n": [1, 2]}
    assert store.get("nope") is None
    assert store.get("") is None
    assert store.has(key) is True


def test_id_is_decimal_with_prefix(tmp_path):
    """ID 走十进制：hex 串会被 tokenizer 切碎，引用开销翻倍。"""
    store = _store(tmp_path, key_prefix="result_", id_digits=12)
    key = store.put("x")
    assert key.startswith("result_")
    suffix = key[len("result_"):]
    assert suffix.isdigit() and len(suffix) == 12


def test_hex_mode_supported(tmp_path):
    store = _store(tmp_path, key_prefix="h_", id_mode="hex", id_digits=8)
    suffix = store.put("x")[len("h_"):]
    assert len(suffix) == 8 and not suffix.isdigit() or suffix.isdigit()  # 允许纯数字巧合


def test_unserialisable_falls_back_to_str(tmp_path):
    class Weird:
        def __str__(self) -> str:
            return "weird-object"

    store = _store(tmp_path)
    key = store.put(Weird())
    assert store.get(key) == "weird-object"


def test_lru_evicts_oldest_when_over_capacity(tmp_path):
    store = _store(tmp_path, max_entries=2)
    first = store.put("1")
    second = store.put("2")
    third = store.put("3")
    assert store.get(first) is None  # 最旧被淘汰
    assert store.get(second) == "2" and store.get(third) == "3"
    assert store.stats()["entries"] == 2


def test_get_refreshes_lru_position(tmp_path):
    store = _store(tmp_path, max_entries=2)
    first = store.put("1")
    second = store.put("2")
    store.get(first)  # 命中 → 移到末端
    store.put("3")
    assert store.get(first) == "1"
    assert store.get(second) is None  # 现在最旧的是 second


def test_ttl_expires_on_read(tmp_path):
    now = {"t": 1000.0}
    store = _store(tmp_path, ttl_seconds=10, clock=lambda: now["t"])
    key = store.put("v")
    now["t"] = 1005.0
    assert store.get(key) == "v"
    now["t"] = 1020.0
    assert store.get(key) is None


def test_index_rebuilt_from_disk(tmp_path):
    store = _store(tmp_path)
    key = store.put({"k": "v"})
    reopened = _store(tmp_path)  # 新实例：不共享内存索引
    assert reopened.get(key) == {"k": "v"}
    assert reopened.stats()["entries"] == 1


def test_writes_are_atomic_no_tmp_left_behind(tmp_path):
    store = _store(tmp_path)
    store.put({"a": 1})
    assert [n for n in os.listdir(store.root) if n.endswith(".tmp")] == []


def test_stale_index_entry_is_corrected(tmp_path):
    store = _store(tmp_path)
    key = store.put("v")
    os.remove(os.path.join(store.root, f"{key}.json"))  # 外部清掉文件
    assert store.get(key) is None


def test_corrupt_file_returns_none(tmp_path):
    store = _store(tmp_path)
    key = store.put("v")
    with open(os.path.join(store.root, f"{key}.json"), "w", encoding="utf-8") as handle:
        handle.write("{not json")
    assert store.get(key) is None


def test_clear_removes_everything(tmp_path):
    store = _store(tmp_path)
    store.put("a")
    store.put("b")
    store.clear()
    assert store.stats()["entries"] == 0
    assert [n for n in os.listdir(store.root) if n.endswith(".json")] == []


def test_sequence_tracks_legacy_numeric_ids(tmp_path):
    root = tmp_path / "blobs"
    root.mkdir()
    (root / "result_000000000042.json").write_text(json.dumps("old"), encoding="utf-8")
    store = BoundedBlobStore(str(root), key_prefix="result_")
    assert store.sequence == 42
    assert store.get("result_000000000042") == "old"  # 旧 ID 仍可读


def test_rejects_bad_config(tmp_path):
    with pytest.raises(ValueError):
        BoundedBlobStore("")
    with pytest.raises(ValueError):
        _store(tmp_path, id_mode="base64")
    with pytest.raises(ValueError):
        _store(tmp_path, id_digits=2)
