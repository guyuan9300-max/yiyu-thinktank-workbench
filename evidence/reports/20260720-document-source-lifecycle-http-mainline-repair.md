# 真实前台文档撤销 / 恢复接入统一来源主线证据

日期：2026-07-20
范围：`DELETE /api/v1/clients/{client_id}/documents/{document_id}` 与新增的同路径 `/restore`。
边界：只使用 pytest 临时数据库和临时文件；没有修改真实数据库、Schema、迁移脚本或前台布局。

## 给非技术人员的结论

真实前台的“删除文档”不再物理删除两代文档记录，也不再绕过来源总登记表。它现在会先冻结操作人、组织、沙箱、客户、全部规范来源和生命周期代次，再执行统一撤销；文件移动有持久化副作用回执。恢复会复用原来的文档编号、来源编号和事实编号。定向与相邻绿门共 `62 passed`。

本结论只表示“文档撤销 / 恢复 HTTP 主线”通过，不表示整套检索范围已经通过。独立反对套件仍有 `8 failed, 54 passed`，集中在类型化选材对跨组织、失效判断和同文档二代来源撤销的关闭逻辑，须由对应 P0 主线继续修复。

## 冻结代码变更

1. `backend/app/main.py:50969-51355`
   - 请求进入后冻结当前操作人、组织、沙箱和客户，并要求操作人仍有效且拥有文档覆盖权限。
   - 撤销和恢复都使用 `@serialize_business_command("client_document", "document_id")`。同一进程内，同一文档的授权、数据库命令和同步文件副作用不会并发穿插。
   - 撤销解析同一文档的全部规范来源，调用 `preflight_source_lifecycle`、`execute_revoke_source` 和 `reconcile_source_lifecycle_effect`。
   - 不再从这个路由物理删除 `documents` 或 `v2_documents`；两代表记录保留为不可检索的撤销投影。
   - 文件移动失败返回可重试 `503` 和持久化命令 / 副作用回执；来源不会被错误重新激活。
   - 恢复使用原撤销回执和文件清单，调用 `stage_restore_payloads` 与 `execute_restore_source`；数据库激活失败时，文件补偿回暂存区。
2. `backend/app/services/source_lifecycle.py:702`
   - 重放持久化回执时，以数据库命令当前状态覆盖早期冻结状态，避免文件副作用已完成后仍返回过时的 `effects_pending`。
3. `backend/tests/test_document_source_lifecycle_endpoints.py`
   - 真实 FastAPI HTTP 动态测试，覆盖成功撤销、文件失败重试、数据库失败先于文件副作用、稳定编号恢复、恢复失败补偿、无规范来源拒绝。

## 旧前台兼容

撤销成功继续返回旧前台已经使用的字段：

- `deleted`
- `documentId`
- `fileName`
- `recycledPath`
- `vectorProjectionJobId`

同时新增持久化证据字段：`lifecycleCommandId`、`lifecycleState`、`sourceIds`、`lifecycleVersions`、`retentionUntil`、`effectReceipts`。动态测试逐项验证旧字段；`vectorProjectionJobId` 保留为 `null`，因为新的统一来源事务 / outbox 是唯一同步权威，路由不再重复入队一条旁路任务。

## 为什么“没有规范来源”必须拒绝

如果一份旧文档还没有登记到来源总表，系统无法证明应该一起关闭哪些二代来源、事实、向量和远端投影。此时继续“删除”会制造一份看似成功、实际仍可能被模型读取的半删除状态。

因此 `resolve_document_source_targets` 返回 `409 source_lineage_incomplete`：原文件、`documents`、`v2_documents` 全部不动，也不创建生命周期命令。正式动态测试 `test_delete_without_canonical_source_fails_closed_and_keeps_original` 已验证该行为。

## 串行化和跨进程边界

`serialize_business_command` 的锁覆盖整个 HTTP handler，包括同步文件副作用，解决同一应用进程内两次点击并发穿插。它本身是进程内锁，不冒充分布式锁；跨进程正确性由数据库中的幂等键、冻结来源代次和原子比较负责，冲突必须失败或读取同一持久化回执。

## 动态证据

定向合同：

```bash
cd backend
PYTHONPATH=. uv run pytest -q \
  tests/test_document_source_lifecycle_endpoints.py \
  tests/test_source_lifecycle_contract.py
```

最终冻结代码结果：`19 passed`（6 个 HTTP 门 + 13 个来源生命周期门）。

相邻绿门：

```bash
cd backend
PYTHONPATH=. uv run pytest -q --disable-warnings \
  tests/test_document_source_lifecycle_endpoints.py \
  tests/test_source_lifecycle_contract.py \
  tests/test_team_sync_source_lifecycle_closure.py \
  tests/test_derived_projection_source_lifecycle_version.py \
  tests/test_plan_document_source_scope.py \
  tests/test_public_documents_generate_scope.py \
  tests/test_business_command_http_gate.py \
  tests/test_business_command_red_gate_repairs.py
```

结果：`62 passed, 73 warnings in 18.05s`。

语法与补丁检查：

```bash
cd backend
uv run python -m py_compile app/main.py app/services/source_lifecycle.py
git diff --check -- app/main.py app/services/source_lifecycle.py \
  tests/test_document_source_lifecycle_endpoints.py
```

结果：退出码 `0`。

独立反对套件（不计入绿门）：加入 `tests/test_typed_scope_revocation_opposition_red.py` 后为 `54 passed, 8 failed`。八项失败均指向类型化检索范围主线的已知 NO-GO，不能用本报告的 `62 passed` 覆盖。

## 本主线退出判定

- 文档真实 HTTP 撤销 / 恢复：**PASS（定向与相邻动态证据）**。
- 物理记录和稳定编号保留：**PASS**。
- 文件失败重试、数据库失败顺序、恢复补偿：**PASS**。
- 旧前台响应兼容：**PASS**。
- 无规范来源时 fail-closed：**PASS**。
- 整体类型化检索关闭：**NO-GO，仍有 8 个独立反对红门，不属于本子任务完成范围**。
