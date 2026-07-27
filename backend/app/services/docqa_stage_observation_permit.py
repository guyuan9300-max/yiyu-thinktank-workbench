"""One-time, server-ordered observation permits for the isolated DocQA lab.

The browser is an evidence collector, not the authority for the lifecycle
stage, run identity, chain identity, or correlation identifier.  This service
therefore issues only the *next* stage in the frozen 26-stage sequence and
consumes that permit exactly once.

The authority is deliberately process-local.  It changes no business schema
and persists no user data.  A process restart invalidates every outstanding
permit, which is the safe behaviour for a disposable candidate lab.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
import hashlib
import hmac
import re
import secrets
from threading import RLock
import time
from typing import Callable, TypeVar

from app.services.docqa_action_authority_ledger import RUN004_STAGE_SEQUENCE
from app.services.lab_runtime_authority import (
    LabRuntimeAuthority,
    require_lab_runtime_authority,
)


OBSERVATION_PERMIT_CONTRACT_ID = "DOCQA-STAGE-OBSERVATION-PERMIT-v1.0.0"
RUN004_DOCQA_CHAIN_ID = "cycle004-run004-docqa-lifecycle"
_TOKEN = re.compile(r"^[A-Za-z0-9_-]{32,128}$")
_STAGE_SEQUENCE = tuple(
    stage_id
    for stage_id, _ordinal in sorted(
        RUN004_STAGE_SEQUENCE.items(),
        key=lambda item: item[1],
    )
)
_CAUSAL_ACTION_STAGE: dict[str, str] = {
    "DOCQA-LC-S03-WAIT-V1-ACTIVE": "DOCQA-LC-S02-IMPORT-V1",
    "DOCQA-LC-S07-VERIFY-V1-ANSWER": "DOCQA-LC-S06-SEND-V1-QUESTION",
    "DOCQA-LC-S11-VERIFY-OLD-CITATION-DISABLED": (
        "DOCQA-LC-S10-CONFIRM-V1-REVOKE"
    ),
    "DOCQA-LC-S14-WAIT-RESTORED-V1-ACTIVE": "DOCQA-LC-S13-RESTORE-V1",
    "DOCQA-LC-S17-VERIFY-RESTORED-V1-ANSWER": (
        "DOCQA-LC-S16-SEND-RESTORED-V1-QUESTION"
    ),
    "DOCQA-LC-S21-WAIT-V2-ACTIVE": (
        "DOCQA-LC-S20-IMPORT-SAME-NAME-CHANGED-V2"
    ),
    "DOCQA-LC-S24-VERIFY-V2-ANSWER": "DOCQA-LC-S23-SEND-V2-QUESTION",
}
_ResultT = TypeVar("_ResultT")


class DocQaStageObservationPermitError(RuntimeError):
    """A frozen lab observation permit could not be safely issued or used."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


def validate_observation_permit_http_request(
    *,
    query_items: list[tuple[str, str]],
    body: bytes,
) -> str:
    """Accept exactly one opaque server-issued permit and no request body."""

    if body:
        raise DocQaStageObservationPermitError(
            "DOCQA_OBSERVATION_REQUEST_INVALID",
            "阶段观察请求不得携带正文",
        )
    if len(query_items) != 1 or query_items[0][0] != "observationPermit":
        raise DocQaStageObservationPermitError(
            "DOCQA_OBSERVATION_REQUEST_INVALID",
            "阶段观察请求必须且只能携带一个 observationPermit",
        )
    token = str(query_items[0][1] or "").strip()
    if not _TOKEN.fullmatch(token):
        raise DocQaStageObservationPermitError(
            "DOCQA_OBSERVATION_REQUEST_INVALID",
            "阶段观察许可格式无效",
        )
    return token


@dataclass(frozen=True)
class IssuedObservationPermit:
    contract_id: str
    runtime_run_id: str
    chain_id: str
    stage_id: str
    stage_ordinal: int
    observation_request_id: str
    permit_token: str
    expires_at: str

    def public_payload(self) -> dict[str, object]:
        return {
            "contractId": self.contract_id,
            "runtimeRunId": self.runtime_run_id,
            "chainId": self.chain_id,
            "stageId": self.stage_id,
            "stageOrdinal": self.stage_ordinal,
            "observationRequestId": self.observation_request_id,
            "observationPermit": self.permit_token,
            "expiresAt": self.expires_at,
        }


@dataclass(frozen=True)
class ConsumedObservationPermit:
    contract_id: str
    runtime_run_id: str
    chain_id: str
    stage_id: str
    stage_ordinal: int
    observation_request_id: str
    causal_action_request_id: str | None = None


@dataclass(frozen=True)
class _OutstandingPermit:
    issued: IssuedObservationPermit
    expires_monotonic: float


class DocQaStageObservationPermitAuthority:
    """Freeze and advance one server-owned 26-stage observation sequence."""

    def __init__(
        self,
        frozen_authority: LabRuntimeAuthority,
        *,
        chain_id: str = RUN004_DOCQA_CHAIN_ID,
        ttl_seconds: float = 60.0,
        authority_loader: Callable[[], LabRuntimeAuthority] = (
            require_lab_runtime_authority
        ),
        monotonic_clock: Callable[[], float] = time.monotonic,
        utcnow: Callable[[], datetime] | None = None,
    ) -> None:
        if not isinstance(frozen_authority, LabRuntimeAuthority):
            raise TypeError("frozen_authority 必须是已验证的实验运行权威")
        if chain_id != RUN004_DOCQA_CHAIN_ID:
            raise ValueError("DocQA 观察链编号不属于冻结合同")
        if (
            not isinstance(ttl_seconds, (int, float))
            or isinstance(ttl_seconds, bool)
            or ttl_seconds <= 0
            or ttl_seconds > 300
        ):
            raise ValueError("观察许可有效期必须位于 0 到 300 秒之间")
        self._frozen_authority = frozen_authority
        self._chain_id = chain_id
        self._ttl_seconds = float(ttl_seconds)
        self._authority_loader = authority_loader
        self._clock = monotonic_clock
        self._utcnow = utcnow or (lambda: datetime.now(timezone.utc))
        self._next_index = 0
        self._outstanding: _OutstandingPermit | None = None
        self._consumed_token_hashes: set[str] = set()
        self._consumed_request_ids_by_stage: dict[str, str] = {}
        self._lock = RLock()

    @property
    def next_stage_id(self) -> str | None:
        with self._lock:
            if self._next_index >= len(_STAGE_SEQUENCE):
                return None
            return _STAGE_SEQUENCE[self._next_index]

    def _assert_frozen_lab_authority(self) -> None:
        try:
            current = self._authority_loader()
        except Exception as exc:  # fail closed across all binding failures
            raise DocQaStageObservationPermitError(
                "DOCQA_OBSERVATION_LAB_AUTHORITY_MISSING",
                "实验运行权威不可用",
            ) from exc
        if (
            not isinstance(current, LabRuntimeAuthority)
            or current.runtime_run_id != self._frozen_authority.runtime_run_id
            or current.binding_sha256 != self._frozen_authority.binding_sha256
            or current.experiment_id != self._frozen_authority.experiment_id
        ):
            raise DocQaStageObservationPermitError(
                "DOCQA_OBSERVATION_LAB_AUTHORITY_DRIFT",
                "实验运行权威已偏离应用启动时冻结值",
            )

    def issue_next(self) -> IssuedObservationPermit:
        """Issue one unpredictable permit for the server-selected next stage."""

        with self._lock:
            self._assert_frozen_lab_authority()
            now_monotonic = self._clock()
            if self._outstanding is not None:
                if now_monotonic < self._outstanding.expires_monotonic:
                    raise DocQaStageObservationPermitError(
                        "DOCQA_OBSERVATION_PERMIT_ALREADY_OUTSTANDING",
                        "当前阶段已有尚未消费的观察许可",
                    )
                self._outstanding = None
            if self._next_index >= len(_STAGE_SEQUENCE):
                raise DocQaStageObservationPermitError(
                    "DOCQA_OBSERVATION_CHAIN_COMPLETE",
                    "冻结的 26 阶段观察链已经完成",
                )

            issued_at = self._utcnow()
            if issued_at.tzinfo is None:
                issued_at = issued_at.replace(tzinfo=timezone.utc)
            expires_at = datetime.fromtimestamp(
                issued_at.timestamp() + self._ttl_seconds,
                tz=timezone.utc,
            )
            stage_id = _STAGE_SEQUENCE[self._next_index]
            issued = IssuedObservationPermit(
                contract_id=OBSERVATION_PERMIT_CONTRACT_ID,
                runtime_run_id=self._frozen_authority.runtime_run_id,
                chain_id=self._chain_id,
                stage_id=stage_id,
                stage_ordinal=self._next_index + 1,
                observation_request_id=f"lab-observe-{secrets.token_hex(16)}",
                permit_token=secrets.token_urlsafe(32),
                expires_at=expires_at.isoformat(timespec="microseconds").replace(
                    "+00:00", "Z"
                ),
            )
            self._outstanding = _OutstandingPermit(
                issued=issued,
                expires_monotonic=now_monotonic + self._ttl_seconds,
            )
            return issued

    def consume(
        self,
        *,
        stage_id: str,
        permit_token: str,
    ) -> ConsumedObservationPermit:
        """Consume the outstanding permit once and advance the frozen order."""

        return self.consume_after_success(
            stage_id=stage_id,
            permit_token=permit_token,
            operation=lambda consumed: consumed,
        )

    def authorize_action(
        self,
        *,
        stage_id: str,
        permit_token: str,
    ) -> ConsumedObservationPermit:
        """Validate the current action binding without consuming the permit."""

        with self._lock:
            self._assert_frozen_lab_authority()
            _fingerprint, issued = self._require_outstanding_locked(
                stage_id=stage_id,
                permit_token=permit_token,
            )
            return self._consumed_binding(issued)

    def consume_after_success(
        self,
        *,
        stage_id: str,
        permit_token: str,
        operation: Callable[[ConsumedObservationPermit], _ResultT],
    ) -> _ResultT:
        """Run a read-only resolver and consume only after it succeeds.

        The route uses this form so a temporarily unresolved wait stage cannot
        burn the permit and poison the remaining sequence.  The callback must
        not perform an externally visible mutation.
        """

        with self._lock:
            self._assert_frozen_lab_authority()
            token_fingerprint, issued = self._require_outstanding_locked(
                stage_id=stage_id,
                permit_token=permit_token,
            )
            consumed = self._consumed_binding(issued)
            result = operation(consumed)
            self._consumed_token_hashes.add(token_fingerprint)
            self._consumed_request_ids_by_stage[issued.stage_id] = (
                issued.observation_request_id
            )
            self._outstanding = None
            self._next_index += 1
            return result

    def _require_outstanding_locked(
        self,
        *,
        stage_id: str,
        permit_token: str,
    ) -> tuple[str, IssuedObservationPermit]:
        normalized_token = str(permit_token or "").strip()
        token_fingerprint = ""
        if _TOKEN.fullmatch(normalized_token):
            # A fingerprint lets us distinguish a replay from an unrelated
            # forged token without retaining the bearer value.
            token_fingerprint = hashlib.sha256(
                normalized_token.encode("ascii")
            ).hexdigest()
        if token_fingerprint in self._consumed_token_hashes:
            raise DocQaStageObservationPermitError(
                "DOCQA_OBSERVATION_PERMIT_REPLAYED",
                "观察许可已经消费，禁止重放",
            )
        if not _TOKEN.fullmatch(normalized_token):
            raise DocQaStageObservationPermitError(
                "DOCQA_OBSERVATION_PERMIT_INVALID",
                "观察许可格式无效",
            )
        outstanding = self._outstanding
        if outstanding is None:
            raise DocQaStageObservationPermitError(
                "DOCQA_OBSERVATION_PERMIT_UNKNOWN",
                "当前运行没有可消费的观察许可",
            )
        if self._clock() >= outstanding.expires_monotonic:
            raise DocQaStageObservationPermitError(
                "DOCQA_OBSERVATION_PERMIT_EXPIRED",
                "观察许可已经过期",
            )
        issued = outstanding.issued
        if stage_id != issued.stage_id:
            raise DocQaStageObservationPermitError(
                "DOCQA_OBSERVATION_STAGE_OUT_OF_ORDER",
                "浏览器请求的阶段不是服务器冻结的下一阶段",
            )
        if not hmac.compare_digest(normalized_token, issued.permit_token):
            raise DocQaStageObservationPermitError(
                "DOCQA_OBSERVATION_PERMIT_INVALID",
                "观察许可与当前阶段不匹配",
            )
        return token_fingerprint, issued

    def _consumed_binding(
        self,
        issued: IssuedObservationPermit,
    ) -> ConsumedObservationPermit:
        causal_action_request_id = None
        causal_stage_id = _CAUSAL_ACTION_STAGE.get(issued.stage_id)
        if causal_stage_id is not None:
            causal_action_request_id = self._consumed_request_ids_by_stage.get(
                causal_stage_id
            )
            if causal_action_request_id is None:
                raise DocQaStageObservationPermitError(
                    "DOCQA_OBSERVATION_CAUSAL_ACTION_MISSING",
                    "当前阶段缺少冻结映射要求的前序动作请求编号",
                )
        return ConsumedObservationPermit(
            contract_id=issued.contract_id,
            runtime_run_id=issued.runtime_run_id,
            chain_id=issued.chain_id,
            stage_id=issued.stage_id,
            stage_ordinal=issued.stage_ordinal,
            observation_request_id=issued.observation_request_id,
            causal_action_request_id=causal_action_request_id,
        )
