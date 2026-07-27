from __future__ import annotations

import sys
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Event, Lock

import pytest
from fastapi.testclient import TestClient


sys.path.append(str(Path(__file__).resolve().parents[1]))

from app.services import knowledge_base


class _BlockingFakeQdrantClient:
    constructed: list["_BlockingFakeQdrantClient"] = []
    constructed_lock = Lock()
    first_started = Event()
    release_construction = Event()

    def __init__(self, *, path: str) -> None:
        self.path = path
        self.close_count = 0
        with self.constructed_lock:
            self.constructed.append(self)
            self.first_started.set()
        self.release_construction.wait(timeout=2.0)

    def close(self) -> None:
        self.close_count += 1


class _FakeQdrantClient:
    constructed: list["_FakeQdrantClient"] = []

    def __init__(self, *, path: str) -> None:
        self.path = path
        self.close_count = 0
        self.constructed.append(self)

    def close(self) -> None:
        self.close_count += 1


def _reset_fake_state() -> None:
    _BlockingFakeQdrantClient.constructed = []
    _BlockingFakeQdrantClient.first_started = Event()
    _BlockingFakeQdrantClient.release_construction = Event()
    _FakeQdrantClient.constructed = []


def test_concurrent_calls_construct_one_managed_client_per_data_directory(
    tmp_path: Path,
    monkeypatch,
) -> None:
    knowledge_base._close_qdrant_clients()
    _reset_fake_state()
    monkeypatch.setattr(knowledge_base, "HAS_QDRANT", True)
    monkeypatch.setattr(knowledge_base, "QdrantClient", _BlockingFakeQdrantClient)

    data_dir = tmp_path / "candidate-runtime"
    with ThreadPoolExecutor(max_workers=2) as executor:
        first = executor.submit(knowledge_base.qdrant_client_for, data_dir)
        assert _BlockingFakeQdrantClient.first_started.wait(timeout=1.0)
        second = executor.submit(knowledge_base.qdrant_client_for, data_dir)
        time.sleep(0.05)
        _BlockingFakeQdrantClient.release_construction.set()
        clients = [first.result(timeout=2.0), second.result(timeout=2.0)]

    assert len(_BlockingFakeQdrantClient.constructed) == 1
    assert clients[0] is clients[1]
    knowledge_base._close_qdrant_clients()


def test_equivalent_paths_reuse_one_client_and_close_releases_it_once(
    tmp_path: Path,
    monkeypatch,
) -> None:
    knowledge_base._close_qdrant_clients()
    _reset_fake_state()
    monkeypatch.setattr(knowledge_base, "HAS_QDRANT", True)
    monkeypatch.setattr(knowledge_base, "QdrantClient", _FakeQdrantClient)

    data_dir = tmp_path / "candidate-runtime"
    equivalent_path = data_dir / ".." / data_dir.name
    first = knowledge_base.qdrant_client_for(data_dir)
    second = knowledge_base.qdrant_client_for(equivalent_path)

    assert first is second
    assert len(_FakeQdrantClient.constructed) == 1

    knowledge_base._close_qdrant_clients()
    assert first.close_count == 1
    replacement = knowledge_base.qdrant_client_for(data_dir)
    assert replacement is not first
    assert len(_FakeQdrantClient.constructed) == 2
    knowledge_base._close_qdrant_clients()


def test_closing_one_app_data_directory_does_not_close_another(
    tmp_path: Path,
    monkeypatch,
) -> None:
    knowledge_base._close_qdrant_clients()
    _reset_fake_state()
    monkeypatch.setattr(knowledge_base, "HAS_QDRANT", True)
    monkeypatch.setattr(knowledge_base, "QdrantClient", _FakeQdrantClient)

    data_dir_a = tmp_path / "app-a"
    data_dir_b = tmp_path / "app-b"
    client_a = knowledge_base.qdrant_client_for(data_dir_a)
    client_b = knowledge_base.qdrant_client_for(data_dir_b)

    knowledge_base.close_qdrant_client_for(data_dir_b)
    assert client_a.close_count == 0
    assert client_b.close_count == 1
    assert knowledge_base.qdrant_client_for(data_dir_a) is client_a
    assert knowledge_base.qdrant_client_for(data_dir_b) is not client_b
    knowledge_base._close_qdrant_clients()


def test_application_shutdown_releases_its_managed_qdrant_client(
    tmp_path: Path,
    monkeypatch,
) -> None:
    from app import main as app_main

    knowledge_base._close_qdrant_clients()
    _reset_fake_state()
    monkeypatch.setenv("YIYU_DISABLE_STARTUP_WORKERS", "1")
    monkeypatch.setattr(knowledge_base, "HAS_QDRANT", True)
    monkeypatch.setattr(knowledge_base, "QdrantClient", _FakeQdrantClient)

    data_dir = tmp_path / "candidate-runtime"
    app = app_main.create_app(data_dir)
    state = app.state.app_state
    managed_client = knowledge_base.qdrant_client_for(data_dir)
    try:
        with TestClient(app):
            assert managed_client.close_count == 0
        assert managed_client.close_count == 1
    finally:
        knowledge_base._close_qdrant_clients()
        state.db.conn.close()


@pytest.mark.skipif(
    not knowledge_base.HAS_QDRANT or knowledge_base.QdrantClient is None,
    reason="qdrant-client is not installed",
)
def test_real_embedded_store_can_reopen_after_managed_close_without_losing_collection(
    tmp_path: Path,
) -> None:
    knowledge_base._close_qdrant_clients()
    data_dir = tmp_path / "candidate-runtime"
    collection = "lifecycle_probe"
    first = knowledge_base.qdrant_client_for(data_dir)
    assert first is not None
    first.create_collection(
        collection_name=collection,
        vectors_config=knowledge_base.VectorParams(
            size=4,
            distance=knowledge_base.Distance.COSINE,
        ),
    )

    knowledge_base.close_qdrant_client_for(data_dir)
    second = knowledge_base.qdrant_client_for(data_dir)
    try:
        assert second is not None
        assert second is not first
        assert collection in {item.name for item in second.get_collections().collections}
    finally:
        knowledge_base.close_qdrant_client_for(data_dir)
