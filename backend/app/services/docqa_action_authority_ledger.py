"""Lab-only causal ledger for the Run004 document QA browser chain.

This module deliberately writes to a separate evidence database.  It must never
be pointed at the application database and it is not a production migration.
The ledger records HTTP metadata and hashes only; request/response bodies and
model secrets are not persisted.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
import re
import sqlite3
from threading import RLock
from typing import Mapping


LEDGER_CONTRACT_ID = "DOCQA-ACTION-AUTHORITY-LEDGER-v1.0.0"
LEDGER_FILE_NAME = "docqa-action-authority-ledger.sqlite3"

_OPAQUE_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{5,191}$")
_HEX64 = re.compile(r"^[0-9a-f]{64}$")
_ALLOWED_OUTCOMES = frozenset(
    {"requested", "accepted", "committed", "failed", "compensated"}
)
RUN004_STAGE_SEQUENCE = {
    f"DOCQA-LC-S{ordinal:02d}-{suffix}": ordinal
    for ordinal, suffix in (
        (1, "OPEN-CLIENT"),
        (2, "IMPORT-V1"),
        (3, "WAIT-V1-ACTIVE"),
        (4, "OPEN-V1-ORIGINAL"),
        (5, "ATTACH-V1"),
        (6, "SEND-V1-QUESTION"),
        (7, "VERIFY-V1-ANSWER"),
        (8, "OPEN-V1-CITATION"),
        (9, "REQUEST-V1-REVOKE"),
        (10, "CONFIRM-V1-REVOKE"),
        (11, "VERIFY-OLD-CITATION-DISABLED"),
        (12, "OPEN-TRASH-AND-LOCATE-V1"),
        (13, "RESTORE-V1"),
        (14, "WAIT-RESTORED-V1-ACTIVE"),
        (15, "ATTACH-RESTORED-V1"),
        (16, "SEND-RESTORED-V1-QUESTION"),
        (17, "VERIFY-RESTORED-V1-ANSWER"),
        (18, "OPEN-RESTORED-V1-CITATION"),
        (19, "OPEN-RESTORED-V1-ORIGINAL"),
        (20, "IMPORT-SAME-NAME-CHANGED-V2"),
        (21, "WAIT-V2-ACTIVE"),
        (22, "ATTACH-V2"),
        (23, "SEND-V2-QUESTION"),
        (24, "VERIFY-V2-ANSWER"),
        (25, "OPEN-V2-CITATION"),
        (26, "OPEN-V2-ORIGINAL"),
    )
}
RUN004_CAPTURED_STAGE_ORDER = (
    "DOCQA-LC-S02-IMPORT-V1",
    "DOCQA-LC-S04-OPEN-V1-ORIGINAL",
    "DOCQA-LC-S05-ATTACH-V1",
    "DOCQA-LC-S06-SEND-V1-QUESTION",
    "DOCQA-LC-S08-OPEN-V1-CITATION",
    "DOCQA-LC-S10-CONFIRM-V1-REVOKE",
    "DOCQA-LC-S12-OPEN-TRASH-AND-LOCATE-V1",
    "DOCQA-LC-S13-RESTORE-V1",
    "DOCQA-LC-S15-ATTACH-RESTORED-V1",
    "DOCQA-LC-S16-SEND-RESTORED-V1-QUESTION",
    "DOCQA-LC-S18-OPEN-RESTORED-V1-CITATION",
    "DOCQA-LC-S19-OPEN-RESTORED-V1-ORIGINAL",
    "DOCQA-LC-S20-IMPORT-SAME-NAME-CHANGED-V2",
    "DOCQA-LC-S22-ATTACH-V2",
    "DOCQA-LC-S23-SEND-V2-QUESTION",
    "DOCQA-LC-S25-OPEN-V2-CITATION",
    "DOCQA-LC-S26-OPEN-V2-ORIGINAL",
)


class DocQaActionLedgerError(RuntimeError):
    """Raised when a causal-ledger invariant is violated."""


def _canonical_json(value: object) -> bytes:
    return json.dumps(
        value,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")


def _require_opaque(value: object, field: str) -> str:
    normalized = str(value or "").strip()
    if not _OPAQUE_ID.fullmatch(normalized):
        raise DocQaActionLedgerError(f"{field} 不是合法的不透明编号")
    return normalized


def _require_sha256(value: object, field: str) -> str:
    normalized = str(value or "").strip().lower()
    if not _HEX64.fullmatch(normalized):
        raise DocQaActionLedgerError(f"{field} 不是 SHA-256")
    return normalized


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="microseconds").replace(
        "+00:00", "Z"
    )


@dataclass(frozen=True)
class ActionExchange:
    runtime_run_id: str
    chain_id: str
    stage_id: str
    sequence_no: int
    ui_action_id: str
    api_request_id: str
    method: str
    canonical_path: str
    status_code: int
    request_sha256: str
    response_sha256: str
    sandbox_id: str
    organization_id: str
    client_id: str
    actor_id: str
    outcome: str
    idempotency_key: str = ""
    authority_refs: Mapping[str, str] | None = None
    knowledge_cutoff: str = ""
    observed_at: str = ""


class DocQaActionAuthorityLedger:
    """Append-only, hash-chained ledger stored outside the business database."""

    def __init__(self, evidence_dir: Path, *, business_db_path: Path) -> None:
        resolved_evidence_dir = evidence_dir.resolve()
        resolved_business_db = business_db_path.resolve()
        resolved_evidence_dir.mkdir(parents=True, exist_ok=True)
        ledger_path = (resolved_evidence_dir / LEDGER_FILE_NAME).resolve()
        if ledger_path == resolved_business_db:
            raise DocQaActionLedgerError("动作账本不得复用业务数据库")
        if resolved_business_db.parent == resolved_evidence_dir:
            raise DocQaActionLedgerError("动作账本必须位于独立证据目录")
        self.path = ledger_path
        self._lock = RLock()
        self._conn = sqlite3.connect(
            str(ledger_path),
            check_same_thread=False,
            isolation_level=None,
        )
        self._conn.row_factory = sqlite3.Row
        self._conn.execute("PRAGMA foreign_keys=ON")
        self._conn.execute("PRAGMA journal_mode=WAL")
        self._conn.execute("PRAGMA synchronous=FULL")
        self._init_schema()

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    def _init_schema(self) -> None:
        with self._lock:
            self._conn.executescript(
                """
            CREATE TABLE IF NOT EXISTS action_exchanges (
                receipt_id TEXT PRIMARY KEY,
                contract_id TEXT NOT NULL,
                runtime_run_id TEXT NOT NULL,
                chain_id TEXT NOT NULL,
                stage_id TEXT NOT NULL,
                sequence_no INTEGER NOT NULL CHECK(sequence_no > 0),
                exchange_ordinal INTEGER NOT NULL CHECK(exchange_ordinal > 0),
                ui_action_id TEXT NOT NULL,
                api_request_id TEXT NOT NULL,
                method TEXT NOT NULL,
                canonical_path TEXT NOT NULL,
                status_code INTEGER NOT NULL,
                request_sha256 TEXT NOT NULL,
                response_sha256 TEXT NOT NULL,
                sandbox_id TEXT NOT NULL,
                organization_id TEXT NOT NULL,
                client_id TEXT NOT NULL,
                actor_id TEXT NOT NULL,
                idempotency_key TEXT NOT NULL DEFAULT '',
                outcome TEXT NOT NULL,
                authority_refs_json TEXT NOT NULL DEFAULT '{}',
                knowledge_cutoff TEXT NOT NULL DEFAULT '',
                observed_at TEXT NOT NULL,
                previous_receipt_hash TEXT NOT NULL DEFAULT '',
                receipt_hash TEXT NOT NULL,
                created_at TEXT NOT NULL,
                UNIQUE(runtime_run_id, chain_id, api_request_id),
                UNIQUE(runtime_run_id, chain_id, stage_id, exchange_ordinal)
            );
            CREATE INDEX IF NOT EXISTS idx_action_exchanges_action
                ON action_exchanges(runtime_run_id, chain_id, ui_action_id);
            CREATE INDEX IF NOT EXISTS idx_action_exchanges_sequence
                ON action_exchanges(runtime_run_id, chain_id, sequence_no, exchange_ordinal);
                """
            )

    def append(self, exchange: ActionExchange) -> dict[str, object]:
        runtime_run_id = _require_opaque(exchange.runtime_run_id, "runtime_run_id")
        chain_id = _require_opaque(exchange.chain_id, "chain_id")
        stage_id = _require_opaque(exchange.stage_id, "stage_id")
        ui_action_id = _require_opaque(exchange.ui_action_id, "ui_action_id")
        api_request_id = _require_opaque(exchange.api_request_id, "api_request_id")
        sandbox_id = _require_opaque(exchange.sandbox_id, "sandbox_id")
        organization_id = _require_opaque(exchange.organization_id, "organization_id")
        client_id = _require_opaque(exchange.client_id, "client_id")
        actor_id = _require_opaque(exchange.actor_id, "actor_id")
        if not isinstance(exchange.sequence_no, int) or exchange.sequence_no <= 0:
            raise DocQaActionLedgerError("sequence_no 必须为正整数")
        expected_sequence = RUN004_STAGE_SEQUENCE.get(stage_id)
        if expected_sequence is None or exchange.sequence_no != expected_sequence:
            raise DocQaActionLedgerError("stage_id 与 sequence_no 不符合冻结的26阶段顺序")
        method = str(exchange.method or "").strip().upper()
        if method not in {"GET", "POST", "PUT", "PATCH", "DELETE"}:
            raise DocQaActionLedgerError("method 不在允许范围")
        canonical_path = str(exchange.canonical_path or "").strip()
        if (
            not canonical_path.startswith("/api/v1/")
            or "?" in canonical_path
            or "://" in canonical_path
        ):
            raise DocQaActionLedgerError("canonical_path 必须是无查询串的 /api/v1/ 路径")
        if not isinstance(exchange.status_code, int) or not 100 <= exchange.status_code <= 599:
            raise DocQaActionLedgerError("status_code 非法")
        request_sha256 = _require_sha256(exchange.request_sha256, "request_sha256")
        response_sha256 = _require_sha256(exchange.response_sha256, "response_sha256")
        outcome = str(exchange.outcome or "").strip()
        if outcome not in _ALLOWED_OUTCOMES:
            raise DocQaActionLedgerError("outcome 不在五态合同中")
        observed_at = str(exchange.observed_at or "").strip() or _now_iso()
        authority_refs = dict(exchange.authority_refs or {})
        for key, value in authority_refs.items():
            _require_opaque(key, "authority_refs.key")
            _require_opaque(value, f"authority_refs.{key}")

        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                previous = self._conn.execute(
                """
                SELECT sequence_no, stage_id, ui_action_id, receipt_hash
                  FROM action_exchanges
                 WHERE runtime_run_id=? AND chain_id=?
                 ORDER BY sequence_no DESC, exchange_ordinal DESC
                 LIMIT 1
                """,
                (runtime_run_id, chain_id),
            ).fetchone()
                reused_action = self._conn.execute(
                    """
                    SELECT stage_id
                      FROM action_exchanges
                     WHERE runtime_run_id=? AND chain_id=? AND ui_action_id=?
                     LIMIT 1
                    """,
                    (runtime_run_id, chain_id, ui_action_id),
                ).fetchone()
                if (
                    reused_action is not None
                    and str(reused_action["stage_id"]) != stage_id
                ):
                    raise DocQaActionLedgerError(
                        "同一前台动作编号不得跨阶段复用"
                    )
                if previous is None:
                    if stage_id != RUN004_CAPTURED_STAGE_ORDER[0]:
                        raise DocQaActionLedgerError("动作账本首个服务器动作必须是导入 V1")
                    exchange_ordinal = 1
                    previous_hash = ""
                elif exchange.sequence_no == int(previous["sequence_no"]):
                    if stage_id != previous["stage_id"] or ui_action_id != previous["ui_action_id"]:
                        raise DocQaActionLedgerError("同一序号只能追加同一阶段、同一前台动作")
                    exchange_ordinal = int(
                        self._conn.execute(
                        """
                        SELECT COUNT(*) AS count
                          FROM action_exchanges
                         WHERE runtime_run_id=? AND chain_id=? AND sequence_no=?
                        """,
                        (runtime_run_id, chain_id, exchange.sequence_no),
                        ).fetchone()["count"]
                    ) + 1
                    previous_hash = str(previous["receipt_hash"])
                elif exchange.sequence_no > int(previous["sequence_no"]):
                    try:
                        previous_index = RUN004_CAPTURED_STAGE_ORDER.index(
                            str(previous["stage_id"])
                        )
                    except ValueError as exc:
                        raise DocQaActionLedgerError("账本存在未知的前序动作阶段") from exc
                    if (
                        previous_index + 1 >= len(RUN004_CAPTURED_STAGE_ORDER)
                        or stage_id != RUN004_CAPTURED_STAGE_ORDER[previous_index + 1]
                    ):
                        raise DocQaActionLedgerError("服务器动作阶段发生跳跃")
                    exchange_ordinal = 1
                    previous_hash = str(previous["receipt_hash"])
                else:
                    raise DocQaActionLedgerError("sequence_no 必须单调递增")

                payload = {
                "contractId": LEDGER_CONTRACT_ID,
                "runtimeRunId": runtime_run_id,
                "chainId": chain_id,
                "stageId": stage_id,
                "sequenceNo": exchange.sequence_no,
                "exchangeOrdinal": exchange_ordinal,
                "uiActionId": ui_action_id,
                "apiRequestId": api_request_id,
                "method": method,
                "canonicalPath": canonical_path,
                "statusCode": exchange.status_code,
                "requestSha256": request_sha256,
                "responseSha256": response_sha256,
                "sandboxId": sandbox_id,
                "organizationId": organization_id,
                "clientId": client_id,
                "actorId": actor_id,
                "idempotencyKey": str(exchange.idempotency_key or "").strip(),
                "outcome": outcome,
                "authorityRefs": authority_refs,
                "knowledgeCutoff": str(exchange.knowledge_cutoff or "").strip(),
                "observedAt": observed_at,
                "previousReceiptHash": previous_hash,
            }
                receipt_hash = hashlib.sha256(_canonical_json(payload)).hexdigest()
                receipt_id = f"docqa_action_{receipt_hash[:24]}"
                created_at = _now_iso()
                self._conn.execute(
                """
                INSERT INTO action_exchanges(
                    receipt_id, contract_id, runtime_run_id, chain_id, stage_id,
                    sequence_no, exchange_ordinal, ui_action_id, api_request_id,
                    method, canonical_path, status_code, request_sha256,
                    response_sha256, sandbox_id, organization_id, client_id,
                    actor_id, idempotency_key, outcome, authority_refs_json,
                    knowledge_cutoff, observed_at, previous_receipt_hash,
                    receipt_hash, created_at
                ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                """,
                (
                    receipt_id,
                    LEDGER_CONTRACT_ID,
                    runtime_run_id,
                    chain_id,
                    stage_id,
                    exchange.sequence_no,
                    exchange_ordinal,
                    ui_action_id,
                    api_request_id,
                    method,
                    canonical_path,
                    exchange.status_code,
                    request_sha256,
                    response_sha256,
                    sandbox_id,
                    organization_id,
                    client_id,
                    actor_id,
                    str(exchange.idempotency_key or "").strip(),
                    outcome,
                    _canonical_json(authority_refs).decode("utf-8"),
                    str(exchange.knowledge_cutoff or "").strip(),
                    observed_at,
                    previous_hash,
                    receipt_hash,
                    created_at,
                ),
                )
                self._conn.commit()
            except Exception:
                self._conn.rollback()
                raise
        return {**payload, "receiptId": receipt_id, "receiptHash": receipt_hash}

    def read_chain(self, runtime_run_id: str, chain_id: str) -> list[dict[str, object]]:
        normalized_run = _require_opaque(runtime_run_id, "runtime_run_id")
        normalized_chain = _require_opaque(chain_id, "chain_id")
        with self._lock:
            rows = self._conn.execute(
                """
                SELECT *
                  FROM action_exchanges
                 WHERE runtime_run_id=? AND chain_id=?
                 ORDER BY sequence_no, exchange_ordinal
                """,
                (normalized_run, normalized_chain),
            ).fetchall()
        return [dict(row) for row in rows]

    def read_api_exchange(
        self,
        runtime_run_id: str,
        chain_id: str,
        api_request_id: str,
    ) -> dict[str, object] | None:
        """Return one server-issued exchange after verifying the whole chain."""

        normalized_run = _require_opaque(runtime_run_id, "runtime_run_id")
        normalized_chain = _require_opaque(chain_id, "chain_id")
        normalized_request = _require_opaque(api_request_id, "api_request_id")
        self.verify_chain(normalized_run, normalized_chain)
        with self._lock:
            row = self._conn.execute(
                """
                SELECT *
                  FROM action_exchanges
                 WHERE runtime_run_id=? AND chain_id=? AND api_request_id=?
                """,
                (normalized_run, normalized_chain, normalized_request),
            ).fetchone()
        return dict(row) if row is not None else None

    def verify_chain(self, runtime_run_id: str, chain_id: str) -> dict[str, object]:
        rows = self.read_chain(runtime_run_id, chain_id)
        previous_hash = ""
        previous_sequence = 0
        previous_ordinal = 0
        for row in rows:
            if row["contract_id"] != LEDGER_CONTRACT_ID:
                raise DocQaActionLedgerError("账本合同编号漂移")
            sequence_no = int(row["sequence_no"])
            ordinal = int(row["exchange_ordinal"])
            if sequence_no < previous_sequence:
                raise DocQaActionLedgerError("账本阶段序号倒退")
            if sequence_no == previous_sequence:
                if ordinal != previous_ordinal + 1:
                    raise DocQaActionLedgerError("同阶段交换序号不连续")
            elif ordinal != 1:
                raise DocQaActionLedgerError("新阶段交换序号必须从 1 开始")
            if str(row["previous_receipt_hash"]) != previous_hash:
                raise DocQaActionLedgerError("前序回执摘要断裂")
            try:
                authority_refs = json.loads(str(row["authority_refs_json"]))
            except json.JSONDecodeError as exc:
                raise DocQaActionLedgerError("权威编号 JSON 已损坏") from exc
            payload = {
                "contractId": str(row["contract_id"]),
                "runtimeRunId": str(row["runtime_run_id"]),
                "chainId": str(row["chain_id"]),
                "stageId": str(row["stage_id"]),
                "sequenceNo": sequence_no,
                "exchangeOrdinal": ordinal,
                "uiActionId": str(row["ui_action_id"]),
                "apiRequestId": str(row["api_request_id"]),
                "method": str(row["method"]),
                "canonicalPath": str(row["canonical_path"]),
                "statusCode": int(row["status_code"]),
                "requestSha256": str(row["request_sha256"]),
                "responseSha256": str(row["response_sha256"]),
                "sandboxId": str(row["sandbox_id"]),
                "organizationId": str(row["organization_id"]),
                "clientId": str(row["client_id"]),
                "actorId": str(row["actor_id"]),
                "idempotencyKey": str(row["idempotency_key"]),
                "outcome": str(row["outcome"]),
                "authorityRefs": authority_refs,
                "knowledgeCutoff": str(row["knowledge_cutoff"]),
                "observedAt": str(row["observed_at"]),
                "previousReceiptHash": previous_hash,
            }
            expected_hash = hashlib.sha256(_canonical_json(payload)).hexdigest()
            if str(row["receipt_hash"]) != expected_hash:
                raise DocQaActionLedgerError("回执摘要与内容不一致")
            previous_hash = expected_hash
            previous_sequence = sequence_no
            previous_ordinal = ordinal
        captured_stages = tuple(dict.fromkeys(str(row["stage_id"]) for row in rows))
        complete = captured_stages == RUN004_CAPTURED_STAGE_ORDER
        return {
            "contractId": LEDGER_CONTRACT_ID,
            "runtimeRunId": runtime_run_id,
            "chainId": chain_id,
            "recordCount": len(rows),
            "rootHash": previous_hash,
            "capturedStages": list(captured_stages),
            "terminalStage": captured_stages[-1] if captured_stages else "",
            "complete": complete,
        }

    def verify_complete_chain(
        self,
        runtime_run_id: str,
        chain_id: str,
        *,
        expected_record_count: int,
        expected_root_hash: str,
    ) -> dict[str, object]:
        """Verify a final chain against an externally frozen count and root.

        ``verify_chain`` is intentionally usable while the run is still in
        progress.  It proves internal hash continuity only.  Candidate
        finalization must call this stricter method with the count and root
        copied into the independently signed run manifest; otherwise a valid
        prefix (for example, a database with its tail deleted) is not a
        complete run.
        """

        if (
            not isinstance(expected_record_count, int)
            or expected_record_count < len(RUN004_CAPTURED_STAGE_ORDER)
        ):
            raise DocQaActionLedgerError("冻结的动作交换总数无效")
        frozen_root = _require_sha256(expected_root_hash, "expected_root_hash")
        result = self.verify_chain(runtime_run_id, chain_id)
        if result["complete"] is not True:
            raise DocQaActionLedgerError("动作账本尚未覆盖冻结的全部服务器阶段")
        if int(result["recordCount"]) != expected_record_count:
            raise DocQaActionLedgerError("动作账本记录数与外部冻结值不一致")
        if str(result["rootHash"]) != frozen_root:
            raise DocQaActionLedgerError("动作账本根摘要与外部冻结值不一致")
        return result
