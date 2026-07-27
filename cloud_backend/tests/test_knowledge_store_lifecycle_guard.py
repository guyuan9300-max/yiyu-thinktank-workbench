from __future__ import annotations

from app import knowledge_store


class _FakeCollection:
    def __init__(self) -> None:
        self.upserts: list[dict[str, object]] = []
        self.last_query: dict[str, object] | None = None

    def count(self) -> int:
        return 3

    def upsert(self, **kwargs) -> None:  # noqa: ANN003
        self.upserts.append(kwargs)

    def query(self, **kwargs):  # noqa: ANN003, ANN201
        self.last_query = kwargs
        return {
            "documents": [["旧无谱系", "已关闭", "当前有效"]],
            "metadatas": [[
                {"organization_id": "org-a", "client_id": "client-a"},
                {
                    "organization_id": "org-a",
                    "client_id": "client-a",
                    "derivative_id": "closed",
                },
                {
                    "organization_id": "org-a",
                    "client_id": "client-a",
                    "derivative_id": "active",
                },
            ]],
        }


def test_vector_write_without_durable_lineage_is_rejected(monkeypatch) -> None:
    collection = _FakeCollection()
    monkeypatch.setattr(knowledge_store, "_chroma_collection", collection)

    accepted = knowledge_store.add_knowledge(
        organization_id="org-a",
        source="consultation",
        content="这段内容没有可撤销的输入谱系",
        metadata={"client_id": "client-a"},
    )

    assert accepted is False
    assert collection.upserts == []


def test_vector_query_requires_exact_client_and_live_lineage(monkeypatch) -> None:
    collection = _FakeCollection()
    monkeypatch.setattr(knowledge_store, "_chroma_collection", collection)

    snippets = knowledge_store.query_knowledge(
        organization_id="org-a",
        client_id="client-a",
        query="测试",
        n_results=5,
        lineage_guard=lambda metadata: metadata.get("derivative_id") == "active",
    )

    assert snippets == ["当前有效"]
    assert collection.last_query is not None
    assert collection.last_query["where"] == {
        "$and": [
            {"organization_id": "org-a"},
            {"client_id": "client-a"},
        ]
    }
    assert collection.last_query["include"] == ["documents", "metadatas"]


def test_vector_query_has_no_organization_global_fallback(monkeypatch) -> None:
    collection = _FakeCollection()
    monkeypatch.setattr(knowledge_store, "_chroma_collection", collection)

    snippets = knowledge_store.query_knowledge(
        organization_id="org-a",
        client_id="",
        query="测试",
        lineage_guard=lambda _metadata: True,
    )

    assert snippets == []
    assert collection.last_query is None
