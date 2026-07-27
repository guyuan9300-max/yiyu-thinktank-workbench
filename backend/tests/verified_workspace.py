"""测试专用的已验证组织工作区身份构造器。

这里只补齐生产合同本来就要求的组织、云实例、会话用户和凭证，绝不绕过
身份解析，也不把裸组织壳伪装成当前用户。
"""

from __future__ import annotations

import json
from typing import Any

from app.services.sandbox_registry import (
    build_cloud_offline_local_access_marker,
    set_sandbox_setting,
)


def bind_verified_organization_identity(
    client: Any,
    sandbox_id: str,
    *,
    organization_id: str,
    organization_name: str | None = None,
    cloud_instance_id: str | None = None,
    user_id: str | None = None,
    full_name: str | None = None,
    access_token: str | None = None,
    primary_role: str = "employee",
    online: bool = True,
) -> dict[str, str]:
    """为测试工作区建立一套完整且互相一致的组织身份。"""

    normalized_org_id = str(organization_id or "").strip()
    if not normalized_org_id:
        raise ValueError("organization_id is required")
    normalized_name = str(organization_name or f"测试组织 {normalized_org_id}").strip()
    normalized_cloud_instance_id = str(
        cloud_instance_id or f"cli_{normalized_org_id}"
    ).strip()
    normalized_user_id = str(user_id or f"user_{normalized_org_id}").strip()
    normalized_access_token = str(access_token or f"token_{normalized_org_id}").strip()

    state = client.app.state.app_state
    sandbox_row = state.db.fetchone(
        "SELECT cloud_api_url FROM sandboxes WHERE id = ?",
        (sandbox_id,),
    )
    if sandbox_row is None:
        raise ValueError(f"sandbox not found: {sandbox_id}")
    cloud_api_url = str(sandbox_row["cloud_api_url"] or "").strip()
    state.db.execute(
        """
        UPDATE sandboxes
           SET organization_id = ?, organization_name = ?,
               cloud_instance_id = ?, identity_state = 'verified'
         WHERE id = ?
        """,
        (
            normalized_org_id,
            normalized_name,
            normalized_cloud_instance_id,
            sandbox_id,
        ),
    )
    session_user = {
        "id": normalized_user_id,
        "organizationId": normalized_org_id,
        "organizationName": normalized_name,
        "email": f"{normalized_user_id}@example.test",
        "fullName": str(full_name or f"用户 {normalized_user_id}"),
        "primaryRole": str(primary_role or "employee"),
        "accountStatus": "approved",
        "membershipStatus": "approved",
    }
    serialized_user = json.dumps(session_user, ensure_ascii=False)
    set_sandbox_setting(
        state.db,
        sandbox_id,
        "cloud_access_token",
        normalized_access_token if online else "",
    )
    set_sandbox_setting(
        state.db,
        sandbox_id,
        "cloud_session_user",
        serialized_user,
    )
    set_sandbox_setting(
        state.db,
        sandbox_id,
        "cloud_session_user_snapshot",
        serialized_user,
    )
    set_sandbox_setting(
        state.db,
        sandbox_id,
        "cloud_offline_local_access",
        build_cloud_offline_local_access_marker(
            sandbox_id=sandbox_id,
            organization_id=normalized_org_id,
            cloud_instance_id=normalized_cloud_instance_id,
            cloud_api_url=cloud_api_url,
            user_id=normalized_user_id,
        ),
    )
    return session_user
