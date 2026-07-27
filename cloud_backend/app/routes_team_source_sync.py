"""Authenticated cloud ingress for monotonic source/document projections."""
from __future__ import annotations

from typing import Any, Callable

from fastapi import Body, Header, HTTPException, Query

from app.services.team_source_lifecycle_sync import (
    apply_team_source_sync_batch,
    load_team_document_projection,
    search_team_document_projections,
    team_sync_scope_binding_is_active,
)


def register_team_source_sync_routes(
    app: Any,
    state: Any,
    *,
    require_approved_member: Callable[[Any, str | None], Any],
) -> None:
    def require_authorized_scope(
        *,
        authorization: str | None,
        organization_id: str,
        sandbox_id: str,
        cloud_instance_id: str,
    ) -> None:
        current_user = require_approved_member(app, authorization)
        if organization_id != current_user.organizationId:
            raise HTTPException(status_code=403, detail="organization scope mismatch")
        configured_cloud_id = state.db.get_setting("cloud_instance_id", "").strip()
        if not configured_cloud_id or cloud_instance_id != configured_cloud_id:
            raise HTTPException(status_code=409, detail="cloud instance scope mismatch")
        if not team_sync_scope_binding_is_active(
            state.db,
            organization_id=organization_id,
            sandbox_id=sandbox_id,
            cloud_instance_id=cloud_instance_id,
        ):
            raise HTTPException(status_code=403, detail="sandbox scope is not authorized")

    @app.post("/api/v1/data-center/items/batch")
    def post_team_source_sync_batch(
        payload: dict[str, Any] = Body(...),
        authorization: str | None = Header(default=None),
    ) -> dict[str, list[dict[str, str]]]:
        scope = payload.get("scope")
        items = payload.get("items")
        if not isinstance(scope, dict) or not isinstance(items, list):
            raise HTTPException(status_code=422, detail="scope and items are required")
        organization_id = str(scope.get("organizationId") or "").strip()
        sandbox_id = str(scope.get("sandboxId") or "").strip()
        cloud_instance_id = str(scope.get("cloudInstanceId") or "").strip()
        require_authorized_scope(
            authorization=authorization,
            organization_id=organization_id,
            sandbox_id=sandbox_id,
            cloud_instance_id=cloud_instance_id,
        )
        for item in items:
            if not isinstance(item, dict):
                raise HTTPException(status_code=422, detail="each item must be an object")
            client_id = str(item.get("clientId") or "").strip()
            if not client_id or state.db.fetchone(
                "SELECT 1 FROM clients WHERE id=? AND organization_id=?",
                (client_id, organization_id),
            ) is None:
                raise HTTPException(
                    status_code=422,
                    detail="each item must reference a client in the authenticated organization",
                )
        try:
            return apply_team_source_sync_batch(
                state.db,
                organization_id=organization_id,
                sandbox_id=sandbox_id,
                cloud_instance_id=cloud_instance_id,
                items=items,
                require_scope_binding=True,
            )
        except ValueError as exc:
            if not team_sync_scope_binding_is_active(
                state.db,
                organization_id=organization_id,
                sandbox_id=sandbox_id,
                cloud_instance_id=cloud_instance_id,
            ):
                raise HTTPException(
                    status_code=403, detail="sandbox scope is not authorized"
                ) from exc
            raise HTTPException(status_code=422, detail=str(exc)) from exc

    @app.get("/api/v1/data-center/documents/{document_key}")
    def get_team_document(
        document_key: str,
        organization_id: str = Query(alias="organizationId"),
        sandbox_id: str = Query(alias="sandboxId"),
        cloud_instance_id: str = Query(alias="cloudInstanceId"),
        authorization: str | None = Header(default=None),
    ) -> dict[str, Any]:
        require_authorized_scope(
            authorization=authorization,
            organization_id=organization_id,
            sandbox_id=sandbox_id,
            cloud_instance_id=cloud_instance_id,
        )
        projection = load_team_document_projection(
            state.db,
            organization_id=organization_id,
            sandbox_id=sandbox_id,
            cloud_instance_id=cloud_instance_id,
            document_key=document_key,
        )
        if projection is None:
            raise HTTPException(status_code=404, detail="document projection not found")
        if projection["projectionStatus"] != "active":
            raise HTTPException(status_code=410, detail="document projection is closed")
        return projection

    @app.get("/api/v1/data-center/search")
    def search_team_documents(
        organization_id: str = Query(alias="organizationId"),
        sandbox_id: str = Query(alias="sandboxId"),
        cloud_instance_id: str = Query(alias="cloudInstanceId"),
        query: str = Query(default=""),
        authorization: str | None = Header(default=None),
    ) -> dict[str, list[dict[str, Any]]]:
        require_authorized_scope(
            authorization=authorization,
            organization_id=organization_id,
            sandbox_id=sandbox_id,
            cloud_instance_id=cloud_instance_id,
        )
        return {
            "items": search_team_document_projections(
                state.db,
                organization_id=organization_id,
                sandbox_id=sandbox_id,
                cloud_instance_id=cloud_instance_id,
                query=query,
            )
        }


__all__ = ["register_team_source_sync_routes"]
