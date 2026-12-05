"""存储接口：未配置时的方法全部快速失败，且异常层次可被统一兜住。"""

from __future__ import annotations

import pytest

from apexpilot.kernel import FileStore, ObjectStore, RelationalStore
from apexpilot.kernel.errors import ApexPilotError
from apexpilot.kernel.storage import (
    StorageError,
    StorageNotConfiguredError,
    unavailable,
)


def test_unavailable_rejects_relational_calls() -> None:
    store = unavailable()

    with pytest.raises(StorageNotConfiguredError):
        store.execute("SELECT 1")
    with pytest.raises(StorageNotConfiguredError):
        store.query("SELECT 1")
    with pytest.raises(StorageNotConfiguredError):
        store.transaction()


def test_unavailable_rejects_file_calls() -> None:
    store = unavailable()

    with pytest.raises(StorageNotConfiguredError):
        store.put("k", b"data")
    with pytest.raises(StorageNotConfiguredError):
        store.get("k")
    with pytest.raises(StorageNotConfiguredError):
        store.delete("k")
    with pytest.raises(StorageNotConfiguredError):
        store.exists("k")
    with pytest.raises(StorageNotConfiguredError):
        store.presign("k")


def test_unavailable_rejects_object_listing() -> None:
    store = unavailable()

    with pytest.raises(StorageNotConfiguredError):
        store.list_prefix("logs/")


def test_unavailable_error_mentions_missing_configuration() -> None:
    store = unavailable()

    with pytest.raises(StorageNotConfiguredError) as excinfo:
        store.query("SELECT 1")

    assert "未配置" in str(excinfo.value)


def test_unavailable_satisfies_all_storage_protocols() -> None:
    store = unavailable()

    assert isinstance(store, RelationalStore)
    assert isinstance(store, FileStore)
    assert isinstance(store, ObjectStore)


def test_error_hierarchy_is_catchable_by_base_error() -> None:
    store = unavailable()

    with pytest.raises(StorageError):
        store.get("k")
    with pytest.raises(ApexPilotError):
        store.get("k")
    assert issubclass(StorageNotConfiguredError, StorageError)
    assert issubclass(StorageError, ApexPilotError)


def test_each_call_returns_an_independent_instance() -> None:
    first = unavailable()
    second = unavailable()

    assert first is not second
