# 来源生命周期直写旁路 P0 反对审查

日期：2026-07-20
范围：只读枚举 `source_registry`（来源总登记表）中会把来源改成“有效 / 已撤销”，或会写入“生命周期代次”的生产 SQL、同步路径与测试夹具。
本轮边界：没有修改 Schema、触发器、正式数据库或迁移脚本；只增加了隔离测试断言。

## 给非技术人员的一句话结论

当前已经有一条正确的“来源生命周期高速公路”：每次撤销、恢复都把来源的“代次号码”加一，旧内容因代次过期而永远不能重新生效。

但“删除聊天消息”仍从旁边开了一条没有收费闸口的小路：它把来源改成“已撤销”，却没有更新代次号码。真实前台测试已证明，状态变了，代次仍停在 `1`。因此，本项当前判定为 **FAIL / NO-GO**：不能宣布来源撤销、恢复和远端同步已经全局安全，也不能据此开始正式数据迁移。

## 北极星判定规则

1. 同一个来源编号的每一次有效状态变化，都必须产生更大的代次号码。
2. 第一次“有效 → 已撤销”只能加一；重复点击、重复消息、重放回执不得继续加。
3. 越权、身份失效、审计写入失败或事务失败，状态和代次必须一起不变。
4. 远端较旧的“有效”消息，永远不能覆盖本地较新的撤销墓碑。
5. 新建来源可以从代次 `1` 开始，但不能把“恢复旧来源”伪装成“新建来源”。
6. 本地、云端和派生内容必须使用同一套来源编号、状态和代次，不得各自猜测。

## 一、生产入口全量清单

| 等级 | 生产位置 | 实际行为 | 代次是否单调 | 审查结论 |
|---|---|---|---|---|
| P0 | `backend/app/services/chat_delete_command.py:203-208`，真实路由在 `backend/app/main.py:61675-61724` | 删除聊天问答时，直接把相关来源从“有效”改成“已撤销” | **否**。只写状态和更新时间 | 已被真实红测证实，是当前最高优先级旁路 |
| 通过 | `backend/app/services/source_lifecycle.py:788-808` | 权威撤销命令使用预检代次进行并发校验，并执行“代次 +1” | 是 | 正确主线 |
| 通过 | `backend/app/services/source_lifecycle.py:1698-1718` | 权威恢复命令只允许从“已撤销”恢复，并执行“代次 +1” | 是 | 正确主线 |
| 部分通过 | `backend/app/services/source_lifecycle.py:1887-2039` | 远端事件只有在传入代次更大时才可应用；撤销后的远端“有效”事件被拒绝 | 算法是 | 隔离测试通过，但全仓没有找到生产调用者，尚未接上真实入口 |
| 新建入口 | `backend/app/services/source_registry_store.py:427-447` | 登记全新来源，状态从“有效”、代次从数据库默认值 `1` 开始 | 新身份，不属于恢复 | 合理；应补静态守门，防止未来用它绕过恢复 |
| P0 扩展风险 | `backend/app/services/source_registry_store.py:530-541` | 把旧版本直接改成“已替代” | **否** | 虽不属于本次仅查的“有效 / 已撤销”，但同属终止状态；也必须推进代次并发墓碑 |
| 迁移工具 | `scripts/migrate_v23_backfill_source_registry.py:142-173` | 把历史文档登记成新的“有效”来源 | 未显式写代次，依赖表默认值 | 只能在生命周期列已建立之后运行；正式迁移前应显式写 `1` 并验证执行顺序 |

补充排除项：

- `backend/app/services/team_sync_executor.py:108-130` 只回填沙箱、云实例范围，不改变来源生命周期状态。
- `backend/app/services/source_registry_store.py:206-239` 只回填沙箱、云实例、组织归属，不改变来源生命周期状态。
- `backend/app/main.py:20168-20209`、`62261-62269` 改的是文档投影状态，不是来源总登记表；它们仍须由来源权威状态约束，但不是本次直接写来源状态的入口。

## 二、远端同步的第二个 P0 断点

旧的团队同步路径虽然不直接修改本地来源状态，却可能把已撤销来源的旧内容继续发往云端：

1. 入队时只选择有效来源：`backend/app/services/team_sync_executor.py:184-200`。
2. 真正发送时只按队列表取编号：`backend/app/services/team_sync_executor.py:345-382`。
3. 重新构造发送内容时，没有再次要求来源仍为“有效”：`backend/app/services/team_sync_executor.py:253-277`。
4. 发送包没有来源状态，也没有生命周期代次：`backend/app/services/team_sync_executor.py:281-318`。
5. 后台真实线程会自动执行该发送器：`backend/app/main.py:5787-5863`；手动接口也会执行：`backend/app/main.py:56822-56856`。
6. 当前仓库的云端没有找到 `/api/v1/data-center/items/batch` 接收路由，因此眼下通常会得到“不支持”而停止；这不等于合同安全，只说明风险暂时没有完整落地入口。

结果：来源在入队后、发送前被撤销时，旧队列仍可能发送旧正文；云端又没有代次可做“只接受更新版本”的比较。这个路径不能用于证明“远端旧事件无法复活”。

正确目标不是简单丢掉已撤销队列项，因为云端可能已经保存旧正文；正确目标是发送一条带来源编号、终止状态和更大代次的墓碑消息，并让云端按代次做原子比较。

## 三、测试夹具与生产入口的区分

以下直接写状态只存在于测试，用来模拟撤销、旧库或攻击场景，不是生产功能入口：

- 聊天沉淀：`test_chat_message_reverse_ingester_gate.py:305,378`、`test_chat_message_reverse_ingester_opposition.py:83,109`、`test_chat_source_revocation_gate.py:77,119`。
- 上下文与咨询：`test_company_brain_context_scope.py:122`、`test_consultation_atomic_risk_projection_access.py:285,468`。
- 派生内容代次反例：`test_derived_projection_source_lifecycle_version.py:162-173,259-264`；其中后两处故意模拟“撤销后恢复但不推进代次”的旧错误。
- 数字资产与知识检索：`test_digital_asset_revocation_boundary.py:154,204,285`、`test_knowledge_v2_source_whitelist.py:240-243,489`。
- 历史资料与主消费者：`test_legacy_document_memory_lineage.py:219,382,566`、`test_main_projection_consumer_access.py:86,128,173`。
- 叙事、私密报告与工作台旧值：`test_narrative_mirror_reauthorization.py:160`、`test_private_document_report_lineage.py:501`、`test_workspace_chat_legacy_value_recovery.py:449-462`。

测试中的“新建有效来源”主要是造测试数据，分布在 `test_authority_surfaces_independent_opposition.py`、`test_business_command_http_gate.py`、`test_company_brain_context_project_scope.py`、`test_company_brain_context_scope.py`、`test_plan_document_source_scope.py`、`test_shutdown_lifecycle_gate.py`、`test_team_sync_executor_scope.py` 以及生命周期合同测试。它们不会被产品运行时调用。

建议后续把“测试模拟撤销”收敛到一个明确命名的测试帮助函数；否则静态检查很难区分测试故意造坏数据与新增生产旁路。

## 四、真实红测证据

新增测试位置：

- `backend/tests/test_chat_delete_authority_repairs.py:403-461`：真实启动应用、创建组织工作区和聊天来源、从真实 HTTP 删除接口执行两次删除。
- `backend/tests/test_chat_delete_authority_repairs.py:464-525`：事务内身份复核失败，来源状态与代次保持不变。
- `backend/tests/test_chat_delete_authority_repairs.py:613-680`：审计写入故障导致整个删除事务回滚，来源状态与代次保持不变。

执行命令：

```bash
cd backend
python3 -m pytest -q \
  tests/test_chat_delete_authority_repairs.py::test_chat_delete_revocation_must_advance_source_lifecycle_version \
  tests/test_chat_delete_authority_repairs.py::test_chat_delete_revocation_unauthorized_attempt_keeps_source_version \
  tests/test_chat_delete_authority_repairs.py::test_chat_delete_rolls_back_if_audit_write_fails
```

真实结果：`1 failed, 2 passed`。

- 通过：重复删除读取已提交回执，没有再次改变状态或代次。
- 通过：身份失效时，聊天和来源都没有变化。
- 通过：审计写入失败时，聊天、来源、代次和相关事实一起回滚。
- 失败：首次有效撤销后，状态从“有效”变成“已撤销”，但代次仍是 `1`；合同要求变成 `2`。失败核心是 `assert 1 == 1 + 1`。

原子性结论：聊天删除目前确实在一个 `BEGIN IMMEDIATE` 写事务中执行（`chat_delete_command.py:463-528`），所以最小修复可以留在同一个事务内完成，不需要拆成两个操作。

权威远端算法的隔离证据：

```bash
python3 -m pytest -q \
  tests/test_source_lifecycle_contract.py::test_g10_old_active_sync_event_cannot_revive_newer_revocation_tombstone
```

结果：`1 passed`。这只证明函数本身正确，不证明真实同步链已经接入它。

## 五、建议施工顺序

### P0-1：先封住聊天删除旁路

最小修复点是 `chat_delete_command.py:203-208`：第一次把“有效”改成“已撤销”时，在同一条 SQL、同一个事务中同时执行“代次 +1”，并记录撤销人、原因、撤销时间与当前审计命令编号。重复删除依靠既有回执返回，不能再次加一。

长期结构不要继续复制 SQL。应在 `source_lifecycle.py` 提供一个“可在调用方现有事务中使用”的权威撤销原语，让聊天删除、文件删除、版本替代都走同一条主线；外层业务命令只负责决定撤销哪些来源。

退出条件：本报告的三条聊天测试全部通过，且完整聊天删除测试文件通过。

### P0-2：补远端生命周期传输合同

先补红测，再改实现：

1. 来源入队后被撤销，发送器不得继续发送一份没有状态和代次的旧正文。
2. 发送包必须包含稳定来源编号、状态、生命周期代次、组织和沙箱范围。
3. 云端必须按“只有传入代次更大才更新”的原子规则接收。
4. 云端已有旧正文时，本地撤销必须发送墓碑，而不是静默丢队列。
5. 将生产接收入口接到 `apply_remote_lifecycle_event` 等价规则，并验证旧“有效”事件不能覆盖新墓碑。

退出条件：本地后台线程、手动同步接口、云端接收端三条真实链都通过“先撤销、后收到旧有效事件”的负向测试。

### P0-3：收口“已替代”旁路

`supersede_version` 也必须单调推进旧来源代次，并向所有派生内容和云端发终止信号。不能因为状态名不是“已撤销”就绕过生命周期高速公路。

### P1：冻结迁移和静态守门

1. 历史回填脚本显式写入初始代次 `1`，并声明必须在生命周期列建立后执行。
2. 新增静态测试：生产目录若出现不含代次更新的 `UPDATE source_registry SET status=...`，默认失败；只允许权威模块或受审白名单。
3. 测试夹具统一走专用帮助函数，避免生产旁路混入测试噪声。

## 最终判定

- 权威撤销 / 恢复函数：**PASS（隔离证据）**。
- 旧远端“有效”事件拒绝算法：**PASS（隔离证据）**。
- 所有真实生产撤销入口均推进代次：**FAIL**。
- 真实本地到云端生命周期闭环：**NO-GO（合同与接入缺失）**。
- 当前是否可宣布来源生命周期高速公路完成：**NO-GO**。

在 P0-1 与 P0-2 退出条件满足前，不应执行正式数据迁移，也不应把当前架构标记为可长期稳定运行。

## 六、P0-1 修复后证据（2026-07-20）

本节是对“四、真实红测证据”和“最终判定”的后续施工结果；保留前面的红测，作为修复确实关闭了真实缺口的基线。

### 6.1 实现收口

- `backend/app/services/source_lifecycle.py:728-780` 新增可嵌入调用方事务的唯一撤销原语。它用“来源编号 + 当前仍有效 + 预期代次”的原子比较，把状态改为“已撤销”并把代次精确加一；当前库已经存在撤销元数据列时，同时记录撤销时间、撤销人、原因和命令编号。它不建表、不迁移数据。
- `backend/app/services/source_lifecycle.py:844-856` 的正式来源撤销命令改为复用同一原语，原有授权、预检和并发冲突语义不变。
- `backend/app/services/chat_delete_command.py:167-216,466-475` 的聊天反向沉淀清理不再直接改状态。它先在原有客户、沙箱、聊天来源和消息编号范围内冻结有效来源及其代次，再在聊天删除的同一个 `BEGIN IMMEDIATE` 事务内逐条调用权威原语；任一比较失败都会抛出冲突，使来源、聊天、派生事实和审计一起回滚。
- 旧库可能只有 `lifecycle_version` 而尚无完整撤销元数据列。共享原语只写当前已存在的可选元数据列，但“状态 + 代次 + 更新时间”始终在同一条原子更新中完成，因此没有通过聊天删除偷偷迁移 Schema。

### 6.2 三道新增否决门

执行：

```bash
cd backend
python3 -m pytest -q --disable-warnings \
  tests/test_chat_delete_authority_repairs.py::test_chat_delete_revocation_must_advance_source_lifecycle_version \
  tests/test_chat_delete_authority_repairs.py::test_chat_delete_revocation_unauthorized_attempt_keeps_source_version \
  tests/test_chat_delete_authority_repairs.py::test_chat_delete_rolls_back_if_audit_write_fails
```

结果：`3 passed`。

- 首次真实 HTTP 删除：来源从“有效”变为“已撤销”，代次精确 `+1`。
- 第二次删除：读取既有提交回执，状态和代次不再变化。
- 当前身份失效：聊天、来源状态和代次全部不变。
- 审计写入失败：聊天、来源状态、代次和相关派生事实全部回滚。

### 6.3 完整回归

```bash
cd backend
python3 -m pytest -q --disable-warnings tests/test_chat_delete_authority_repairs.py
python3 -m pytest -q --disable-warnings tests/test_source_lifecycle_contract.py
```

结果：

- 聊天删除权威修复：`10 passed`。
- 来源生命周期合同：`13 passed`。
- `python3 -m py_compile` 与 `git diff --check`：通过。

### 6.4 修复后判定

- P0-1“聊天删除撤销旁路”：**PASS**。
- 权威撤销 / 恢复及旧事件防复活算法：**PASS（当前合同回归证据）**。
- P0-2“真实本地到云端携带状态与代次的墓碑闭环”：**NO-GO，未在本次施工中修改**。
- 当前是否可宣布整个来源生命周期高速公路完成：**仍为 NO-GO**。

因此，本次只关闭本地聊天删除旁路；在 P0-2 的发送包、云端原子接收和真实后台线程/手动同步负向链全部通过前，仍不得执行正式数据迁移，也不得把全局架构标记为长期稳定完成。

## 七、P0-2 候选闭环证据（2026-07-20）

### 7.1 先出现的真实红灯

本轮先只在临时 SQLite 库写负向门，再修实现：

- 来源入队后改为“已撤销”：发送包没有关闭动作、状态和代次，还携带旧正文。
- 来源在入队后代次发生变化：发送端不知道队列捕获时的代次，无法判断包是否已过期。
- 同一二代文档有多条来源，其中任一条失效：原发送器只看当前队列条目，仍会发出整份正文。
- 云端重复收到同一墓碑：当时没有生产接收服务可以执行该合同，测试在导入阶段即因模块不存在失败。
- 云端先收到“已撤销、代次 2”，后收到“有效、代次 1”：旧包复活门在最小实现的第一次运行中仍失败，原因是迟到包改写了关闭原因，被误判为新应用。
- 真实 FastAPI 测试客户端请求 `/api/v1/data-center/items/batch`：原结果是 `404 Not Found`。

这些红灯表明本轮修复的是真空白，不是为既有实现补一组自我证明的测试。

### 7.2 候选实现收口

- `backend/app/services/team_sync_executor.py` 在队列中固化入队时的生命周期代次；真正发送前，重新查询当前来源及同一二代文档的全部来源。
- 当前队列来源已失效、当前代次与入队代次不同，或同文档任一来源失效时，统一发送 `close` 投影；关闭包的 `v2Document` 必为空，不再外发正文。
- 发送包携带稳定来源编号、文档编号、当前状态、当前代次、入队代次、同文档完整来源向量，以及“组织—沙箱—云实例”三段范围。
- `cloud_backend/app/services/team_source_lifecycle_sync.py` 新增云端单调应用服务：来源向量合并和文档投影关闭在同一个 `BEGIN IMMEDIATE` 事务中完成；低代次被忽略，相同代次的关闭优先于激活，重开必须来自更高代次。
- `cloud_backend/app/routes_team_source_sync.py` 和 `cloud_backend/app/main.py` 接入真实云端路由。路由要求已批准的登录身份，并校验登录组织与本云实例；未登录返回 `401`，伪造组织返回 `403`。
- 云端重复墓碑返回 `duplicates`，不新增来源镜像、不改写关闭投影；低代次“有效”包也返回 `duplicates`，正文仍为空。
- 保留了原队列的“只有来源元数据、没有二代文档正文”能力：云端可建立有效但无正文的投影，不会为通过新合同而伪造文档内容。

### 7.3 候选代码绿灯

执行：

```bash
backend/.venv/bin/pytest -q --disable-warnings \
  backend/tests/test_team_sync_source_lifecycle_closure.py \
  backend/tests/test_team_sync_executor_scope.py \
  backend/tests/test_background_cloud_sync_scope.py \
  backend/tests/test_shutdown_lifecycle_gate.py

cloud_backend/.venv/bin/pytest -q --disable-warnings \
  cloud_backend/tests/test_team_source_lifecycle_sync.py \
  cloud_backend/tests/test_team_source_lifecycle_sync_route.py \
  cloud_backend/tests/test_cloud_instance_identity.py \
  cloud_backend/tests/test_multi_org_auth.py
```

结果：

- 本地发送器、范围隔离、后台/手动调用关系及崩溃重试：`28 passed`。
- 云端单调合并、重复墓碑、旧代次防复活、无正文来源兼容、真实 FastAPI 路由、云实例与多组织回归：`10 passed`。
- `py_compile` 与针对性 `git diff --check`：通过。

### 7.4 必须保留的 NO-GO 边界

本轮证明的是“候选代码 + 临时库 + 真实 FastAPI 测试客户端”，不是已部署云环境，因此仍保留以下否决项：

1. 尚未在已安装桌面端与真实云端之间跑“入队—撤销—后台发送—迟到旧包”端到端证据，也未发布任何版本。
2. 新云端关闭投影目前是生命周期权威镜像；云端知识检索、对象存储、向量索引等所有真实消费者尚未证明都以该关闭投影为否决门；不能因为镜像已关闭，就宣布所有旧正文已不可读。
3. 来源在已同步队列被确认之后才发生撤销/恢复时，还需把新代次再次投递到 outbox；本轮锁定并关闭的是“已入队、未发送”竞态窗口。
4. 未对正式库执行表变更或回填，也未验证旧队列在正式数据中的代次基线转换；这些都必须在备份、预演和反对审查后才能进入。
5. 发送前如果二代文档记录已经消失，当前分组会退化为只核验当前来源；还没有用不依赖文档实体行的稳定“文档身份”保证同文档全部来源仍可被找齐。
6. 沙箱编号已随同步包传输，但云端目前只能独立验证登录组织和云实例；尚缺服务端权威的“沙箱必须属于该组织”校验，因此不得将沙箱隔离标记为完成。

因此，P0-2 的“发送前再核验 + 云端单调关闭”候选合同为 **PASS**；但整个来源生命周期高速公路仍是 **NO-GO**，不允许正式数据迁移或长期稳定声明。

## 八、P0-3 至 P0-5：派生谱系、旧消费者关闭闸门与反对审查修复（2026-07-20）

### 8.1 新增的权威主线

- 云端来源投影新增不可由请求自动创建的“组织—沙箱—云实例”绑定。手机知识发布和数据中心批量同步都先核验服务端绑定；请求携带一个从未登记的沙箱返回 `403`，不会顺手注册。
- 文档投影把 `client_id`、成员修订号、成员摘要、成员数量和完整来源代次向量一起固化。派生快照发布必须提交每个依赖文档的成员修订、成员摘要和来源向量摘要；缺失、陈旧、跨客户或已关闭依赖一律拒绝。
- `team_derivative_lineage` 作为统一派生谱系边表，记录一个工作台/客户 DNA/会议/知识代理/战略驾驶舱/客户理解快照依赖的全部文档。没有这张边表的旧镜像统一视为 `legacy_unverified`，不按标题、路径或裸 `sourceId` 猜关联。
- 手机镜像批量发布在一个 `BEGIN IMMEDIATE` 事务中写“旧镜像行 + 派生谱系”。批次第二项证明失效时，第一项也回滚，不留下半批内容。
- 读取时重新核验服务端绑定、客户、文档状态、成员修订/摘要和完整来源向量。最新快照失效时返回缺失，不回退到同来源的旧快照，防止撤销后静默复活旧知识。

### 8.2 已接入关闭闸门的真实消费者

1. 客户工作台：工作台快照、客户 DNA、会议摘要、知识代理和战略驾驶舱快照全部经过统一读取闸门。
2. 战略驾驶舱：驾驶舱、工作台和 DNA 的组合读取经过统一闸门。
3. 客户理解：公开理解接口、能力探测和咨询 AI 使用的实体/关系/事实都经过派生谱系闸门。
4. 咨询 AI：客户 DNA、知识代理、事件线镜像和客户理解的提示词拼装只读当前有效派生内容；关闭了无组织隔离的桌面 `app.db` 环境变量回退。
5. 向量检索：必须精确指定组织和客户，并对每个 Chroma 候选逐条执行 SQL 派生谱系复核；删除了客户查空后退到组织全局的回退。缺少完整谱系元数据的向量写入被拒绝。
6. 历史咨询答案：仍可作为用户可见历史，但因没有不可变输入依赖，不再自动作为下一次 AI 上下文，也不再异步写入向量库。
7. 战略叙事输入收集器：直接查询旧工作台和客户理解表的旁路已封闭；撤销来源后，这两类内容不会再进入下一轮叙事生成提示词。
8. 手机知识发布：必须使用已存在的服务端沙箱绑定、组织内客户和当前依赖证明；伪造沙箱、陈旧依赖、跨客户依赖都在落库前失败。
9. 手机能力探测：不再按旧表“有行就亮绿灯”；只有通过派生谱系复核的客户理解/知识镜像才报告可用。无谱系的上下文缓存固定报告不可用。

### 8.3 独立可执行的负向反例

- 直接插入一条没有 `team_derivative_lineage` 的旧客户理解快照：公开理解接口返回 `missing`，能力探测返回 `false`。
- 发布一条有完整证明的客户理解快照后，把其来源以更高代次关闭：理解接口变为 `missing`，战略叙事收集器得到空理解，咨询 AI 的 evidence 与 system prompt 都不再包含已关闭事实。
- 手机请求携带未登记沙箱：返回 `403`，镜像表和谱系表都没有新增行。
- 同一批先发有效项、再发陈旧来源向量证明：整个批次返回 `409`，两项镜像和谱系均为零。
- Chroma 同时返回旧无谱系、已关闭和当前有效候选：只允许 SQL 谱系复核通过的当前有效候选进入结果。
- 向量查询不带客户编号：直接返回空，不存在组织级全局兜底。
- 旧代次“有效”包迟到：不能覆盖更高代次的关闭投影，正文保持为空。

### 8.4 当前回归证据

执行：

```bash
backend/.venv/bin/pytest -q --disable-warnings \
  backend/tests/test_team_sync_source_lifecycle_closure.py \
  backend/tests/test_team_sync_executor_scope.py \
  backend/tests/test_background_cloud_sync_scope.py \
  backend/tests/test_shutdown_lifecycle_gate.py \
  backend/tests/test_chat_delete_authority_repairs.py \
  backend/tests/test_source_lifecycle_contract.py

cloud_backend/.venv/bin/pytest -q --disable-warnings \
  cloud_backend/tests/test_team_source_lifecycle_sync.py \
  cloud_backend/tests/test_team_source_lifecycle_sync_route.py \
  cloud_backend/tests/test_cloud_instance_identity.py \
  cloud_backend/tests/test_multi_org_auth.py \
  cloud_backend/tests/test_knowledge_store_lifecycle_guard.py \
  cloud_backend/tests/test_mobile_consult_contract.py
```

结果：本地生命周期/持久 outbox/发送器 `55 passed`；云端绑定/投影/旧消费者/AI/向量 `32 passed`；`py_compile` 与定向 `git diff --check` 通过。

### 8.5 仍未闭环，继续保持 NO-GO

1. 已生成并缓存的 `client_narrative_versions` 还没有不可变输入依赖和读取闸门；本轮只保证“下一次生成不再读已关闭镜像”，不能证明关闭来源会让历史叙事立即失效。`narrative/ingest` 也尚未要求来源证明。
2. `cloud_context_bundle_cache` 没有派生谱系。当前没有发现生产读取者，并已禁止能力探测把它报告为可用；在补齐依赖合同前只能继续隔离。
3. 任务/事件线附件下载和报告聚合使用独立的任务域授权，但多数附件没有可证明的统一文档来源编号。按照 Task Domain Contract 冻结边界，本轮没有按标题、路径或文件名猜测关联，也没有改任务表；这些附件不能被宣称已纳入来源撤销高速公路。
4. 尚未在已安装桌面端与真实云端执行“发布派生快照—关闭来源—工作台/驾驶舱/理解/咨询 AI/叙事/向量同时消失”的端到端运行证据，也没有部署。
5. 正式库没有执行 Schema、数据回填或迁移；旧镜像默认隔离会造成兼容窗口内的有意降级，必须先完成只读盘点、备份和可回滚预演。
6. 云端已有“组织—沙箱—云实例”验票闸门，但候选代码中尚无受控的发证/绑定流程；当前回归测试由测试代码直接写入授权记录。正式环境若没有管理员/设备注册形成的服务端权威绑定，合法同步也会被安全地拒绝。不得为了通车恢复“请求自己注册沙箱”旁路。

因此，P0-1 至 P0-5 的候选主线和已列真实消费者达到 **PARTIAL PASS**；全局仍为 **NO-GO**。下一优先级不是放宽闸门，而是给叙事版本建立同样的派生谱系、定义附件的可信来源边界、建立可审计的服务端绑定发证流程，并完成真实桌面—云端端到端证据。
