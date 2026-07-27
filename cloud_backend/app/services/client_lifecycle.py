"""客户稳定编号的统一写入生命周期守门。

删除墓碑是服务器权威事实。普通创建、同步、upsert 和叙事导入只能检查，
不能清除墓碑；正式恢复需要独立命令、命令幂等回执、预期删除版本、贯穿客户
及所有写入回执的生命周期世代号（lifecycle epoch）和审计链。在这些合同全部
落地前不提供任何恢复开关；deletion_version 不能冒充生命周期世代号。
"""
from __future__ import annotations

import sqlite3
from typing import Any

from app.db import Database


class ClientLifecycleDeletedError(RuntimeError):
    """本组织的客户稳定编号已经被明确删除。"""


class ClientLifecycleScopeError(RuntimeError):
    """稳定编号属于另一个组织；调用方只能得到未找到语义。"""


def _fetch_tombstone(store: Database | sqlite3.Connection, client_id: str) -> Any:
    query = """
        SELECT organization_id, deletion_version
        FROM client_deletion_tombstones
        WHERE client_id = ?
    """
    if isinstance(store, sqlite3.Connection):
        return store.execute(query, (client_id,)).fetchone()
    return store.fetchone(query, (client_id,))


def assert_client_write_allowed(
    store: Database | sqlite3.Connection,
    *,
    organization_id: str,
    client_id: str,
) -> None:
    """拒绝所有试图用普通写入口复活墓碑客户的请求。

    client_id 在全系统稳定且全局唯一，因此即使墓碑属于其他组织，也不能让
    当前组织占用同一编号；同时用 scope error 避免泄露删除事实。
    """
    tombstone = _fetch_tombstone(store, client_id)
    if tombstone is None:
        return
    if str(tombstone["organization_id"]) != organization_id:
        raise ClientLifecycleScopeError("Client not found")
    raise ClientLifecycleDeletedError("Client has been deleted")
