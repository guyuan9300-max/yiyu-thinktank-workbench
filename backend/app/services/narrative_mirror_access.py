"""Authorization-aware access to the local strategic-narrative cache.

The mirror is a revocable projection, never a second source of truth.  A
generated record is readable only when it carries an exact workspace snapshot
and every stable source dependency is still shareable now.
"""

from __future__ import annotations

import json
from dataclasses import asdict, dataclass, is_dataclass
from typing import Any, Iterable, Mapping

from app.db import Database
from app.services.data_center_access import (
    DataCenterAccessContext,
    normalize_access_context,
)
from app.services.derived_projection_access import (
    CLIENT_NARRATIVE_METHODOLOGY,
    PROJECTION_INPUT_MANIFEST,
    ProjectionDependency,
    authorize_derived_projection,
    replace_projection_dependencies_in_transaction,
)
from app.services.projection_input_manifest import (
    build_projection_input_manifest,
    projection_input_manifest_fingerprint,
)


SNAPSHOT_TYPE = "authorization_snapshot"
SNAPSHOT_ID = "verified"
SOURCE_TYPE = "source_registry"
PROJECTION_TYPE = "client_narrative_mirror"
MANIFEST_SELECTION_CONTRACT = "yiyu.client-narrative-public-collector.v1"
METHODOLOGY_CONTRACT_VERSION = "yiyu.client-narrative-methodology.v1"


def _narrative_bundle_material(bundle: Any) -> Mapping[str, Any]:
    """Normalize the narrative domain object; generic code owns canonicalization."""
    if is_dataclass(bundle):
        material = asdict(bundle)
    elif isinstance(bundle, Mapping):
        material = dict(bundle)
    elif hasattr(bundle, "__dict__"):
        material = dict(vars(bundle))
    else:
        raise ValueError("Narrative input bundle is not an object")

    # A successful generation changes pending clarifications to applied.  The
    # statement itself did not change, so seal one status-independent ordered
    # clarification set.  New/discarded/edited statements still change the
    # fingerprint, while pending -> applied does not invalidate the result that
    # just absorbed it.
    clarification_material = [
        dict(item)
        for key in ("pending_clarifications", "applied_clarifications")
        for item in (material.pop(key, []) or [])
        if isinstance(item, Mapping)
    ]
    clarification_material.sort(
        key=lambda item: (
            str(item.get("answered_at") or ""),
            str(item.get("dimension") or ""),
            str(item.get("answer") or ""),
            str(item.get("answered_by") or ""),
        )
    )
    material["clarifications"] = clarification_material
    return material


def narrative_input_manifest(
    bundle: Any,
    access_context: DataCenterAccessContext | dict[str, Any],
) -> str:
    """Hash the exact ordered public collector result, independent of viewer."""
    context = normalize_access_context(access_context)
    if not context.sandbox_id or not context.viewer_user_id:
        raise ValueError("Narrative input manifest requires verified viewer scope")
    client_id = str(getattr(bundle, "client_id", "") or "").strip()
    if not client_id:
        raise ValueError("Narrative input manifest requires client scope")
    manifest = build_projection_input_manifest(
        projection_type=PROJECTION_TYPE,
        projection_id=_projection_id(client_id),
        scope={
            "clientId": client_id,
            "sandboxId": context.sandbox_id,
            "organizationId": context.organization_id,
        },
        audience_contract={
            "kind": (
                "organization_public"
                if context.organization_id
                else "local_single_user"
            ),
        },
        selection_contract={
            "contract": MANIFEST_SELECTION_CONTRACT,
            "ordering": "collector_output",
            "scope": "exact_selected_public_facts",
        },
        normalized_input={"bundle": _narrative_bundle_material(bundle)},
        dependencies={
            "sourceRegistryIds": sorted(
                str(source_id or "").strip()
                for source_id in (
                    getattr(bundle, "shared_source_registry_ids", ()) or ()
                )
                if str(source_id or "").strip()
            )
        },
    )
    return projection_input_manifest_fingerprint(manifest)


def narrative_methodology_fingerprint(bundle: Any) -> str:
    """Fingerprint the exact methodology/prompt contract used by generation."""
    from app.services import narrative_generator

    material = {
        "contractVersion": METHODOLOGY_CONTRACT_VERSION,
        "systemPrompt": str(narrative_generator.SYSTEM_PROMPT),
        "businessContext": tuple(getattr(bundle, "business_context", ()) or ()),
    }
    return projection_input_manifest_fingerprint(material)


@dataclass(frozen=True)
class NarrativeInputFingerprints:
    input_manifest: str
    methodology: str


def current_narrative_input_fingerprints(
    db: Database,
    *,
    client_id: str,
    access_context: DataCenterAccessContext | dict[str, Any],
) -> NarrativeInputFingerprints:
    from app.services.narrative_collector import collect_client_fact_bundle

    context = normalize_access_context(access_context)
    bundle = collect_client_fact_bundle(
        db,
        client_id,
        viewer_user_id=context.viewer_user_id,
        sandbox_id=context.sandbox_id,
        organization_id=context.organization_id,
        access_context=context,
        shared_narrative=True,
    )
    from app.services.narrative_clarification_mirror import (
        attach_mirrored_clarifications,
    )

    attach_mirrored_clarifications(
        db,
        bundle,
        sandbox_id=context.sandbox_id,
        organization_id=context.organization_id,
    )
    return NarrativeInputFingerprints(
        input_manifest=narrative_input_manifest(bundle, context),
        methodology=narrative_methodology_fingerprint(bundle),
    )


def current_narrative_input_manifest(
    db: Database,
    *,
    client_id: str,
    access_context: DataCenterAccessContext | dict[str, Any],
) -> str:
    return current_narrative_input_fingerprints(
        db,
        client_id=client_id,
        access_context=access_context,
    ).input_manifest


def assert_narrative_input_manifest_current(
    db: Database,
    *,
    client_id: str,
    expected_manifest: str,
    expected_methodology: str,
    access_context: DataCenterAccessContext | dict[str, Any],
) -> NarrativeInputFingerprints:
    current = current_narrative_input_fingerprints(
        db,
        client_id=client_id,
        access_context=access_context,
    )
    if current.input_manifest != str(expected_manifest or "").strip():
        raise ValueError("narrative input manifest changed")
    if current.methodology != str(expected_methodology or "").strip():
        raise ValueError("narrative methodology changed")
    return current


def _projection_id(client_id: str) -> str:
    return str(client_id or "").strip()


def _parse_mirror_record_json(raw: str) -> Any:
    """Parse the mirror payload only after authorization has already passed."""
    return json.loads(raw)


@dataclass(frozen=True)
class NarrativeMirrorAuthorization:
    allowed: bool
    reason: str
    source_registry_ids: tuple[str, ...] = ()


def authorize_narrative_mirror(
    db: Database,
    *,
    client_id: str,
    sandbox_id: str,
    organization_id: str,
    access_context: DataCenterAccessContext | dict[str, Any] | None = None,
    current_input_manifest: str | None = None,
    current_methodology: str | None = None,
) -> NarrativeMirrorAuthorization:
    client = str(client_id or "").strip()
    sandbox = str(sandbox_id or "").strip()
    organization = str(organization_id or "").strip()
    context = normalize_access_context(access_context)
    if (
        not client
        or not sandbox
        or context.sandbox_id != sandbox
        or context.organization_id != organization
        or not context.viewer_user_id
    ):
        return NarrativeMirrorAuthorization(False, "workspace_scope_missing")
    try:
        receipt_rows = db.fetchall(
            """
            SELECT dependency_type, dependency_id
            FROM derived_projection_source_dependencies
            WHERE projection_type = ? AND projection_id = ? AND client_id = ?
              AND dependency_type IN (?, ?)
            """,
            (
                PROJECTION_TYPE,
                _projection_id(client),
                client,
                PROJECTION_INPUT_MANIFEST,
                CLIENT_NARRATIVE_METHODOLOGY,
            ),
        )
    except Exception:
        return NarrativeMirrorAuthorization(False, "input_receipt_unavailable")
    receipts = {
        (str(row["dependency_type"] or "").strip(), str(row["dependency_id"] or "").strip())
        for row in receipt_rows
    }
    if (PROJECTION_INPUT_MANIFEST, client) not in receipts:
        return NarrativeMirrorAuthorization(False, "input_manifest_missing")
    if (CLIENT_NARRATIVE_METHODOLOGY, client) not in receipts:
        return NarrativeMirrorAuthorization(False, "methodology_receipt_missing")
    try:
        if current_input_manifest and current_methodology:
            fingerprints = NarrativeInputFingerprints(
                input_manifest=current_input_manifest,
                methodology=current_methodology,
            )
        else:
            fingerprints = current_narrative_input_fingerprints(
                db,
                client_id=client,
                access_context=context,
            )
    except Exception:
        return NarrativeMirrorAuthorization(False, "input_manifest_unavailable")
    authorization = authorize_derived_projection(
        db,
        projection_type=PROJECTION_TYPE,
        projection_id=_projection_id(client),
        client_id=client,
        entity_version_resolvers={
            PROJECTION_INPUT_MANIFEST: lambda identifiers: {
                client: fingerprints.input_manifest
            }
            if client in identifiers
            else {},
            CLIENT_NARRATIVE_METHODOLOGY: lambda identifiers: {
                client: fingerprints.methodology
            }
            if client in identifiers
            else {},
        },
    )
    return NarrativeMirrorAuthorization(
        authorization.allowed,
        authorization.reason,
        authorization.source_registry_ids,
    )


def load_authorized_narrative_mirror(
    db: Database,
    *,
    client_id: str,
    sandbox_id: str,
    organization_id: str,
    access_context: DataCenterAccessContext | dict[str, Any] | None = None,
) -> tuple[dict[str, Any] | None, NarrativeMirrorAuthorization, bool]:
    """Return ``(record, authorization, mirror_exists)`` without leaking JSON."""
    try:
        row = db.fetchone(
            """
            SELECT m.record_json
            FROM client_narrative_local_mirror m
            JOIN clients c ON c.id = m.client_id
            JOIN sandboxes s ON s.id = c.sandbox_id
            WHERE m.client_id = ?
              AND COALESCE(c.sandbox_id, '') = ?
              AND COALESCE(s.organization_id, '') = ?
              AND (
                    COALESCE(m.generator, '') != ''
                 OR COALESCE(m.generated_at, '') != ''
                 OR COALESCE(m.rev, 0) != 0
              )
              AND s.status = 'active'
              AND (
                    (s.kind = 'local' AND COALESCE(s.organization_id, '') = '')
                 OR (s.kind = 'organization' AND COALESCE(s.organization_id, '') != '')
              )
            """,
            (client_id, sandbox_id, organization_id),
        )
    except Exception:
        return None, NarrativeMirrorAuthorization(False, "mirror_read_failed"), False
    if row is None:
        return None, NarrativeMirrorAuthorization(False, "mirror_missing"), False

    authorization = authorize_narrative_mirror(
        db,
        client_id=client_id,
        sandbox_id=sandbox_id,
        organization_id=organization_id,
        access_context=access_context,
    )
    if not authorization.allowed:
        return None, authorization, True
    try:
        record = _parse_mirror_record_json(str(row["record_json"] or ""))
    except (TypeError, json.JSONDecodeError):
        return None, NarrativeMirrorAuthorization(False, "mirror_json_invalid"), True
    if not isinstance(record, dict):
        return None, NarrativeMirrorAuthorization(False, "mirror_json_invalid"), True
    return record, authorization, True


def save_narrative_mirror(
    db: Database,
    *,
    client_id: str,
    record: dict[str, Any],
    source: str,
    sandbox_id: str,
    organization_id: str,
    mirrored_at: str,
    source_dependencies: Iterable[str] | None,
    input_manifest: str | None = None,
    methodology_fingerprint: str | None = None,
    access_context: DataCenterAccessContext | dict[str, Any] | None = None,
) -> bool:
    """Atomically replace the mirror and its authorization snapshot.

    ``None`` means the caller cannot prove source lineage (for example a
    legacy cloud seed).  Such a record may be returned for that live request,
    but it is deliberately unreadable as an offline cache later.  An empty
    iterable means a verified generation consumed no document source.
    """
    if not isinstance(record, dict) or not record.get("dimensions"):
        return False
    client = str(client_id or "").strip()
    sandbox = str(sandbox_id or "").strip()
    organization = str(organization_id or "").strip()
    if not client or not sandbox:
        return False
    source_ids = (
        None
        if source_dependencies is None
        else tuple(sorted({str(value or "").strip() for value in source_dependencies if str(value or "").strip()}))
    )
    context = normalize_access_context(access_context)
    manifest = str(input_manifest or "").strip()
    methodology = str(methodology_fingerprint or "").strip()
    verified_input = bool(
        source_ids is not None
        and manifest
        and methodology
        and context.viewer_user_id
        and context.sandbox_id == sandbox
        and context.organization_id == organization
    )

    def _write(conn: Any) -> bool:
        owner = conn.execute(
            """
            SELECT c.id
            FROM clients c
            JOIN sandboxes s ON s.id = c.sandbox_id
            WHERE c.id = ?
              AND COALESCE(c.sandbox_id, '') = ?
              AND COALESCE(s.organization_id, '') = ?
              AND s.status = 'active'
              AND (
                    (s.kind = 'local' AND COALESCE(s.organization_id, '') = '')
                 OR (s.kind = 'organization' AND COALESCE(s.organization_id, '') != '')
              )
            """,
            (client, sandbox, organization),
        ).fetchone()
        if owner is None:
            return False
        conn.execute(
            """INSERT INTO client_narrative_local_mirror(
                   client_id, rev, generator, model_name, generated_at,
                   overall_confidence, open_clarifications_count, record_json, source, mirrored_at
               ) VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
               ON CONFLICT(client_id) DO UPDATE SET
                   rev=excluded.rev, generator=excluded.generator, model_name=excluded.model_name,
                   generated_at=excluded.generated_at, overall_confidence=excluded.overall_confidence,
                   open_clarifications_count=excluded.open_clarifications_count,
                   record_json=excluded.record_json, source=excluded.source, mirrored_at=excluded.mirrored_at""",
            (
                client,
                int(record.get("rev") or 0),
                str(record.get("generator") or ""),
                str(record.get("modelName") or ""),
                str(record.get("generatedAt") or ""),
                float(record.get("overallConfidence") or 0.0),
                int(record.get("openClarificationsCount") or 0),
                json.dumps(record, ensure_ascii=False),
                source,
                mirrored_at,
            ),
        )
        conn.execute(
            "DELETE FROM client_narrative_source_dependencies WHERE client_id = ?",
            (client,),
        )
        conn.execute(
            """DELETE FROM derived_projection_source_dependencies
               WHERE projection_type = ? AND client_id = ?""",
            (PROJECTION_TYPE, client),
        )
        if verified_input:
            client_row = conn.execute(
                "SELECT COALESCE(updated_at, '') AS updated_at FROM clients WHERE id = ?",
                (client,),
            ).fetchone()
            if client_row is None:
                raise ValueError("Narrative client dependency is missing")
            current_fingerprints: NarrativeInputFingerprints | None = None

            def _current_fingerprints() -> NarrativeInputFingerprints:
                nonlocal current_fingerprints
                if current_fingerprints is None:
                    current_fingerprints = current_narrative_input_fingerprints(
                        db,
                        client_id=client,
                        access_context=context,
                    )
                return current_fingerprints

            replace_projection_dependencies_in_transaction(
                db,
                conn,
                projection_type=PROJECTION_TYPE,
                projection_id=_projection_id(client),
                client_id=client,
                sandbox_id=sandbox,
                organization_id=organization,
                authorized_at=mirrored_at,
                source_dependencies=source_ids or (),
                entity_dependencies=(
                    ProjectionDependency(
                        "client",
                        client,
                        str(client_row["updated_at"] or ""),
                    ),
                    ProjectionDependency(
                        PROJECTION_INPUT_MANIFEST,
                        client,
                        manifest,
                    ),
                    ProjectionDependency(
                        CLIENT_NARRATIVE_METHODOLOGY,
                        client,
                        methodology,
                    ),
                ),
                entity_version_resolvers={
                    PROJECTION_INPUT_MANIFEST: lambda identifiers: {
                        client: _current_fingerprints().input_manifest
                    }
                    if client in identifiers
                    else {},
                    CLIENT_NARRATIVE_METHODOLOGY: lambda identifiers: {
                        client: _current_fingerprints().methodology
                    }
                    if client in identifiers
                    else {},
                },
            )
        return True

    return bool(db.run_in_transaction(_write))
