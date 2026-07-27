"""Reviewed persistence boundary for data-gap evidence cards.

This module deliberately owns the physical insert used by the compensation
service.  It is a separation-of-responsibility boundary, not a security
sandbox: callers in the same Python process can still reach the database, so
the public write route remains fail-closed until process/schema authority is
available.
"""
from __future__ import annotations

from dataclasses import dataclass
import re
from datetime import datetime, timezone
from typing import Any, Protocol


class _WriteDb(Protocol):
    def execute(self, sql: str, params: tuple = ...) -> Any: ...
    def fetchone(self, sql: str, params: tuple = ...) -> Any: ...


class DataGapEvidenceItem(Protocol):
    title: str
    snippet: str
    url: str | None
    source_level: str
    confidence: float
    relation_to_internal: str
    related_internal_fact_id: str | None


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


@dataclass(frozen=True)
class DataGapEvidenceCommand:
    """Complete pre-write authority envelope for exactly one evidence card."""

    expected_card_id: str
    client_id: str
    candidate_item_id: str
    data_center_document_id: str
    source_registry_id: str
    source_lifecycle_version: int
    organization_id: str
    sandbox_id: str
    acl_generation: str
    knowledge_cutoff: str
    content_hash: str
    authority_receipt_id: str
    authority_receipt_version: str
    action_policy_receipt_id: str
    action_policy_version: str

    def __post_init__(self) -> None:
        for field_name, value in self.__dict__.items():
            if field_name == "source_lifecycle_version":
                if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
                    raise ValueError("source_lifecycle_version must be a positive integer")
            elif not isinstance(value, str) or not value.strip():
                raise ValueError(f"{field_name} must be a non-empty string")


@dataclass(frozen=True)
class DataGapEvidenceReceipt:
    """Read-after-write receipt; all authority fields were re-read from storage."""

    card_id: str
    client_id: str
    candidate_item_id: str
    data_center_document_id: str
    source_registry_id: str
    source_lifecycle_version: int
    organization_id: str
    sandbox_id: str
    acl_generation: str
    knowledge_cutoff: str
    content_hash: str
    authority_receipt_id: str
    authority_receipt_version: str
    action_policy_receipt_id: str
    action_policy_version: str
    status: str


class DataGapEvidenceStore:
    """The only reviewed persistence API used by data-gap business logic."""

    __slots__ = ("_database",)

    def __init__(self, database: _WriteDb) -> None:
        self._database = database

    def create(
        self,
        item: DataGapEvidenceItem,
        command: DataGapEvidenceCommand,
    ) -> DataGapEvidenceReceipt:
        if type(command) is not DataGapEvidenceCommand:
            raise TypeError("command must be an exact DataGapEvidenceCommand")
        now = _now_iso()
        url = item.url or "internal://intelligence_candidate"
        domain = "unknown"
        if item.url:
            match = re.search(r"://([^/]+)", item.url)
            if match:
                domain = match.group(1)

        cursor = self._database.execute(
            """INSERT INTO external_evidence_cards (
                id, source_url, source_domain, source_tier, title,
                published_at, fact_excerpt, summary, tags_json,
                related_scope_type, related_scope_id, confidence,
                status, review_note, linked_proposal_ids_json,
                created_at, updated_at, topic_candidate_id, client_id,
                data_center_ingest_event_id, relation_to_internal,
                related_internal_fact_id, source_registry_id,
                source_lifecycle_version, organization_id, sandbox_id,
                acl_generation, knowledge_cutoff, content_hash,
                authority_receipt_id, authority_receipt_version,
                action_policy_receipt_id, action_policy_version
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, '[]', 'client', ?, ?,
                      'candidate', '', '[]', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (
                command.expected_card_id,
                url,
                domain,
                item.source_level,
                item.title,
                now,
                item.snippet,
                item.snippet[:200],
                command.client_id,
                item.confidence,
                now,
                now,
                command.candidate_item_id,
                command.client_id,
                command.data_center_document_id,
                item.relation_to_internal,
                item.related_internal_fact_id,
                command.source_registry_id,
                command.source_lifecycle_version,
                command.organization_id,
                command.sandbox_id,
                command.acl_generation,
                command.knowledge_cutoff,
                command.content_hash,
                command.authority_receipt_id,
                command.authority_receipt_version,
                command.action_policy_receipt_id,
                command.action_policy_version,
            ),
        )
        if getattr(cursor, "rowcount", 1) != 1:
            raise RuntimeError("evidence insert did not write exactly one row")
        row = self._database.fetchone(
            """SELECT id AS card_id, client_id, topic_candidate_id AS candidate_item_id,
                      data_center_ingest_event_id AS data_center_document_id,
                      source_registry_id, source_lifecycle_version, organization_id,
                      sandbox_id, acl_generation, knowledge_cutoff, content_hash,
                      authority_receipt_id, authority_receipt_version,
                      action_policy_receipt_id, action_policy_version, status
                 FROM external_evidence_cards WHERE id=?""",
            (command.expected_card_id,),
        )
        if row is None:
            raise RuntimeError("evidence insert has no readable persistence receipt")
        materialized = dict(row)
        expected = {
            "card_id": command.expected_card_id,
            "client_id": command.client_id,
            "candidate_item_id": command.candidate_item_id,
            "data_center_document_id": command.data_center_document_id,
            "source_registry_id": command.source_registry_id,
            "source_lifecycle_version": command.source_lifecycle_version,
            "organization_id": command.organization_id,
            "sandbox_id": command.sandbox_id,
            "acl_generation": command.acl_generation,
            "knowledge_cutoff": command.knowledge_cutoff,
            "content_hash": command.content_hash,
            "authority_receipt_id": command.authority_receipt_id,
            "authority_receipt_version": command.authority_receipt_version,
            "action_policy_receipt_id": command.action_policy_receipt_id,
            "action_policy_version": command.action_policy_version,
            "status": "candidate",
        }
        if materialized != expected:
            raise RuntimeError("persisted evidence authority receipt does not match the command")
        return DataGapEvidenceReceipt(**expected)
