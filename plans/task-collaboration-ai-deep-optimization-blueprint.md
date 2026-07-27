# 益语智库：协作任务与 AI 任务闭环优化计划（架构适配修订版）

状态：架构复核完成，待实施
修订日期：2026-07-16
适用基线：`fix/yiyu-0.28.3-repair-20260716` 当前工作树
修订原则：保留现有 Electron + 本地 FastAPI + SQLite + 可选云同步架构，不引入第二套任务、队列或同步真相源

## 1. 架构复核结论

上一版计划的产品目标正确，但实现形态不是现有架构下的最稳方案，主要有三处过度设计：

1. 把内部 AI 的 `ai_task_plans/plan_executor` 与外部 AI 的轮询领任务强行合并成一套通用 plan/lease/attempt 状态机。
2. 为桌面端本地 API 新建 `/api/v2/tasks` 和跨版本矩阵；实际上 renderer 与本地 backend 随同一个 Electron 安装包发布。
3. 新建通用 task outbox；实际上 `tasks` 已有 `sync_status`、`pending_sync_action`、`cloud_payload_json`、`local_mutation_seq`、失败快照和启动恢复。

修订后的方案采用四个边界：

- 人工协作：继续使用 `tasks + task_collaborators`，由后端计算当前用户投影。
- 内部 AI：继续使用 `ai_task_plans + plan_executor`，只补真实成功语义、幂等与重启恢复。
- 外部 AI：直接把 `tasks WHERE owner_id = bot.actor_id` 作为队列，通过专用 bot API 认领和回填；不进入 `ai_task_plans`。
- 云同步：复用现有 task pending 记录作为持久同步队列；不再建平行 outbox。

## 2. 已确认的现有架构事实

| 事实 | 代码现状 | 对计划的约束 |
|---|---|---|
| 桌面进程 | Electron 单实例，启动一个本地 Uvicorn/FastAPI 后端，并有 watchdog | 内部执行先按单 worker 设计，不上分布式 fencing |
| 本地数据库 | SQLite WAL、`RLock`、`BEGIN IMMEDIATE`、事务 helper | 任务认领和接收可用条件更新实现原子 CAS |
| 任务模型 | `tasks` 已有 creator/owner/status/source/sync/local mutation 字段 | 不复制任务表，不重复增加 mutation version |
| 协作者模型 | `task_collaborators` 已有 `is_owner/inbox_status/handled_at` | 第一阶段可直接推导参与状态，不先做大迁移 |
| 本地任务列表 | `/api/v1/tasks` 从 SQLite 返回整块 TaskBoard，前端自行过滤 | 应在同一 v1 契约增加 viewer projection，前端只消费投影 |
| 云同步 | pending payload、重试 sweeper、启动恢复、mutation seq 已存在 | 先修正当前机制，不新建 task outbox |
| 内部 AI | 审批后通过 `BackgroundTasks` 执行 `plan_executor` | 需补重启恢复和逐步幂等，但保留 plan 架构 |
| 外部 AI | 已有 bot token 守门，无 owner-scoped task API | 新增专用 bot task API；禁止复用人类 PATCH |
| 客户列表 | `/api/v1/clients` 返回前仍同步拉云端 | 改成本地立即返回、后台刷新 |
| 性能热点 | task PATCH 仍同步等云端，成长提炼内含 AI 调用 | 把非关键副作用移出请求主路径，但复用现有持久状态 |

## 3. 产品真相表

所有个人任务界面必须遵守同一张表。`creator_id` 只表示发起人，不自动产生执行参与权。

| 当前用户关系/任务整体结果 | 协作收件箱 | 委派历史 | 我的任务 | 我的日历 |
|---|---:|---:|---:|---:|
| 仅发起人，至少一人仍 `pending` | 显示“外发待接收” | 显示 | 不显示 | 不显示 |
| 仅发起人，无 pending 且所有人 `accepted` | 不显示 | 显示“已接收” | 不显示 | 不显示 |
| 仅发起人，部分接受、部分退回 | 显示“退回待处理” | 显示 | 不显示 | 不显示 |
| 仅发起人，所有人退回 | 显示“退回待处理” | 显示 | 不显示 | 不显示 |
| 负责人/协作者，尚未接收 | 显示“待我确认” | 不显示 | 不显示 | 不显示 |
| 已接收负责人/协作者 | 不显示 | 仅兼任发起人时显示 | 显示 | 显示 |
| 自建且自己负责 | 不显示 | 可选活动历史 | 显示 | 显示 |
| 已退回参与人 | 历史结果，不再作为待办 | 可查看本人参与记录 | 不显示 | 不显示 |
| 改派后的旧负责人/被撤销协作者 | 不显示 | 仅发起人/管理员活动历史保留变更 | 不显示 | 不显示 |
| 已取消/终止任务 | 不显示 | 相关人可见终态 | 不显示 | 不显示 |
| 与任务无关 | 不返回 | 不返回 | 不显示 | 不显示 |

补充规则：

- 发起人如果同时是负责人或已接收协作者，按执行参与者显示。
- 同一人命中多个角色时，优先级固定为：`accepted executor > pending inbound > returned/history > initiator outbound/history`；界面不能用数组顺序自行决定。
- 发起人“退回待处理”在改派、重新邀请或取消后消失；不额外发明一套 acknowledgement 状态。
- 改派事务必须写活动审计、移除完全撤销的旧 owner 协作行并创建新 owner 的 `pending` 邀请；旧 owner 不能继续执行或出现在清单/日历。若业务明确要求旧 owner 留作普通协作者，则必须由操作者显式选择，并把其 `is_owner=0`、保留 accepted；不新增含义模糊的 `revoked` inbox 状态。
- 旧数据中 `creator_id != owner_id` 且 owner 没有邀请记录时，默认 `legacy_unconfirmed`，不能默认为已接收。
- 发起人需要通过“委派历史/活动记录”查看已派发任务，不通过“我的任务”或日历追踪。
- 给 AI 派发也遵守同一规则：人是 creator、AI 是 owner；人的任务清单和日历不显示，委派历史可追踪。
- 管理员查看全组织任务必须走显式管理视图，不能复用个人任务投影。

## 4. 目标架构

```mermaid
flowchart LR
    UI["任务编辑器 / 收件箱 / 清单 / 日历"] --> V1["本地 /api/v1/tasks"]
    V1 --> POLICY["task_participation_policy"]
    POLICY --> TASKS[("tasks")]
    POLICY --> COLLAB[("task_collaborators")]
    POLICY --> PROJ["viewerRoles / viewerSurfaces / capabilities"]
    PROJ --> UI

    INTERNAL["内部 AI"] --> PLANS[("ai_task_plans")]
    PLANS --> EXEC["plan_executor + restart recovery"]
    EXEC --> STEPRUNS[("ai_plan_step_runs")]
    EXEC --> TASKS
    EXEC --> DOCS[("documents / agent_run_log")]

    EXTERNAL["外部 AI worker"] --> BOTAPI["owner-scoped bot task API"]
    BOTAPI --> BOTRUNS[("bot_task_runs")]
    BOTAPI --> TASKS
    BOTAPI --> DOCS

    TASKS --> PENDING["现有 pending_sync_action / cloud_payload_json / mutation_seq"]
    PENDING --> CLOUD["现有 cloud sync worker"]
```

关键约束：

- `tasks` 是人和 AI 的唯一任务真相源。
- `ai_task_plans` 只表达内部 AI 的多步计划，不承担外部 AI 配送。
- `ai_plan_step_runs` 与 `bot_task_runs` 只保存执行恢复元数据，不复制 task 业务状态，也不成为第二套队列。
- 个人界面投影和操作授权使用同一个 policy 结果，不能各自重写条件。
- 安全校验永远在后端生效；feature flag 只能控制前端是否启用新展示。

## 5. 最小契约改动

在现有 `TaskRecord` 上做加法扩展，不新建 `/api/v2/tasks`：

```text
viewerRoles: initiator | owner | collaborator | self_owner []
viewerAssignmentState: pending | accepted | returned | legacy_unconfirmed | null
viewerSurfaces:
  inboxInbound: boolean
  inboxOutbound: boolean
  delegationHistory: boolean
  taskList: boolean
  calendar: boolean
viewerCapabilities:
  readDetail | accept | return | edit | reassign |
  updateProgress | uploadArtifact | cancel | delete []
taskProjectionPolicyVersion: integer
```

兼容策略：

- 本地 renderer 与本地 backend 同包发布，但旧 backend 进程可能仍占用默认端口；Electron 启动握手把 `task-projection-v1` 加入 `REQUIRED_BACKEND_FEATURES`，新版 renderer 在 TaskBoard 缺少 `taskProjectionPolicyVersion >= 1` 时阻断任务页面并提示重启/升级，不能静默回退到 creator 过滤。
- 字段在模型中给默认值，方便测试和旧缓存解码。
- 云端旧版本不需要返回这些字段；本地拉取后按本地行和当前身份重新计算。
- `/api/v1/tasks` 只返回当前用户相关任务（creator、owner、collaborator）；无关任务不返回。
- 同一 TaskBoard 可同时承载个人清单、协作收件箱和委派历史，前端按 `viewerSurfaces` 分流。
- “字段加法”不代表行为兼容：相关性过滤是安全语义升级，只允许向前修复。云端先按组织灰度并用旧客户端做无关任务不泄露的兼容烟测；若旧 UI 必须暂时保留，只能发布带安全过滤适配的兼容构建，不能回退原始旧包。

## 6. 实施单元

### Unit 0：保护当前工作树并冻结证据

优先级：P0
预计：0.5–1 人日
风险：低

当前 `backend/app/main.py`、`backend/app/db.py`、`src/renderer/App.tsx` 有大量未提交修改。先做：

1. 记录分支、HEAD、`git status --short`、相关文件 diff stat。
2. 将用户现有修改提交到原分支，或制作可恢复补丁与数据库副本；不覆盖、不 reset。
3. 从确认后的基线建立独立 worktree/分支。
4. 对真实数据目录使用 SQLite Online Backup API 备份，并运行 `PRAGMA integrity_check`。
5. 跑任务、协作、日历、AI plan、同步的现有测试，建立“已知失败清单”。

退出标准：任何后续单元都能独立回滚；测试基线和数据库恢复路径明确。

### Unit 1：建立纯策略内核和契约测试

优先级：P0
依赖：Unit 0
预计：1.5–2 人日
主要文件：

- `backend/app/services/task_participation_policy.py`（新增）
- `backend/tests/test_task_participation_policy.py`（新增）
- `src/shared/taskParticipation.ts`（仅保留类型/适配，不复制规则）

实施：

1. 输入 `viewer_id + task + collaborators`，输出 roles、assignment state、surfaces、capabilities。
2. 新增组织级 `resolve_task_actor_ids(workspace_context)`：在线时主身份只取经凭证校验的 cloud session user id；组织离线/重启时，仅允许“此前验证的当前 sandbox session snapshot + `cloud_offline_local_access_matches` 通过 + snapshot organization 与 sandbox organization 一致”恢复同一 cloud user id。本地草稿才允许 `current_operator_id`。`local_identities.bound_cloud_user_id` 和同 id 的 `mirror_users` 只能做一致性校验/目录补充，不能单独授予组织任务身份；禁止按姓名、邮箱、全局 local identity 或前端 header 猜身份，任何绑定冲突都 fail closed 并记录可诊断错误。
3. 把第 3 节真相表全部写成参数化测试，策略输入为 canonical actor id set，而不是单个不明来源的 id。
4. 对 owner/self-owner/creator+collaborator、pending+accepted、accepted+returned、all-returned、old-owner、cancelled、legacy missing invitation 做交叉测试。
5. 第一阶段不新增 assignment revision。接收和退回用数据库条件更新：只有当前 `inbox_status='pending'` 才能成功。
6. 增加“同一用户退回后被再次邀请”的竞态测试；只有该测试证明现结构无法防 stale accept 时，才加最小 `invitation_token`，不预建通用版本系统。
7. 身份契约测试覆盖在线 cloud subject、合法/过期/错组织的 offline access marker、snapshot 缺失、本地 session 云绑定仅作校验、mirror/operator 映射、workspace 切换与冲突 fail-closed；任何显示名相同或全局 local identity 命中都不得扩大 actor id set。

退出标准：真相表全部由一个纯函数覆盖，后端和 UI 不再各有一套角色判断。

### Unit 2：在现有 v1 API 落地权威投影和能力授权

优先级：P0
依赖：Unit 1
预计：3–4 人日，拆成 2–3 个小 PR
主要文件：

- `backend/app/main.py`
- `backend/app/models.py`
- `cloud_backend/app/main.py`（云端读取权限）
- 对应 backend/cloud tests

实施顺序：

1. 调用 Unit 1 的 actor resolver；组织空间必须有在线已验证 session，或与当前 sandbox/organization 严格匹配且仍获离线授权的已验证 snapshot；本地草稿空间才回退 `current_operator_id`。禁止从前端 header 任意指定真人身份。
2. `fetch_tasks` 先按 sandbox/organization 和 viewer 相关性收窄，再为每个任务计算投影。
3. `GET /api/v1/tasks` 保持路径和 TaskBoard 结构，仅增加投影字段和相关任务过滤。
4. 新增 `require_task_capability(task_id, capability, workspace_context)`，不存在或无关统一返回 404；相关但能力不足返回 403。
5. 分批接入：
   - 第一批：PATCH/DELETE、confirm/reject、reassign/cancel。
   - 第二批：detail/activity/attachment read/write。
   - 第三批：其他 task 子资源和批量操作。
6. 云端任务列表按登录用户做相同“相关任务”过滤，避免把全组织任务先拉到本地；本地仍重新计算投影，不能信任云端缓存的 viewer 字段。
7. 管理员全量视图另开明确 admin endpoint/参数并做角色校验。
8. `TaskBoardResponse` 固定返回 `taskProjectionPolicyVersion=1`，health/backend-info 暴露 `task-projection-v1`；Electron 后端复用探测和新版 renderer 都校验该 feature。
9. 云端“mine”过滤先对测试组织和内部账号 canary；同时跑新版、本轮安全兼容版和仍在支持期的旧客户端，确认旧客户端不会因缺投影字段重新扩大可见范围。

测试重点：

- 发起人可从委派历史读详情、可改派/取消，但不能更新执行进度。
- pending 负责人/协作者可读并确认，不能提前出现在任务清单/日历。
- accepted 协作者可更新进度/上传产物，不能改派。
- 无关用户对任务、活动和附件均拿到 404。
- workspace 切换过程中冻结的 identity 不串组织。
- 默认端口存在旧 backend 时，新 renderer 拒绝进入任务页并触发受控重启；不能误连后继续使用旧 creator 逻辑。

退出标准：后端成为唯一授权和投影真相源；前端绕过过滤也拿不到无关数据或越权操作。

### Unit 3：四个前端表面统一消费投影

优先级：P0
依赖：Unit 2
预计：2–3 人日
主要文件：

- `src/renderer/App.tsx`
- `src/renderer/components/TaskCalendarView.tsx`
- `src/shared/types.ts`

实施：

1. 删除 `creatorId === currentUserId` 即属于“我的任务”的规则。
2. 我的任务只使用 `viewerSurfaces.taskList`。
3. 日历只使用 `viewerSurfaces.calendar`。
4. 协作收件箱分别使用 `inboxInbound` 和 `inboxOutbound`；全员接受后 outbound 自动消失，并用 `delegationHistory` 保留委派历史入口。
5. 任务按钮由 `viewerCapabilities` 控制；UI 隐藏不是安全边界，服务端仍校验。
6. 接收/退回/改派成功后，统一刷新 TaskBoard；乐观更新失败时恢复单条任务，不整页闪回。
7. AI owner 使用 bot 成员目录显示名称，不把真人发起人自动塞入 collaborator。

退出标准：同一任务在清单、日历、收件箱没有互相矛盾的显示；用户描述的发起人场景通过。

### Unit 4：内部 AI 原位加固，不改造成外部任务队列

优先级：P1
依赖：Unit 2；可在独立文件中与 Unit 1–2 并行开发，但必须在 Unit 2 后合并
预计：4–5 人日
主要文件：

- `backend/app/services/plan_executor.py`
- `backend/app/services/bot_members.py`
- `backend/app/services/agent_governance.py`
- `backend/app/main.py` 启动恢复与 progress endpoint

实施：

1. 保留 `ai_task_plans` 的审批状态与执行状态，不为外部 worker 增加 `awaiting_external`。增加明确 `plan_origin=user_assignment|system_maintenance`：用户给 AI 安排的计划必须有真实 `task_id`；只有显式系统维护计划允许 `task_id IS NULL`。
2. 把执行入口拆成两条明确路径，并为每次 backend 启动生成随机 `runner_instance_id`：
   - 新执行 acquisition：CAS `pending_execute -> running`，`execution_generation+1`，写当前 runner；只有赢家执行，挡住重复 approve/BackgroundTasks；
   - 崩溃 resume：应用单实例启动恢复时，CAS `status=running AND generation=N AND runner_instance_id=旧值 -> running/same N/runner_instance_id=当前值/recovery_attempt+1`。同一新进程只有第一次 takeover 能赢，恢复不能再递增 generation。
3. 对用户任务，新执行 acquisition 的同一事务还必须校验 `task.owner_id == bot.actor_id`，把 owner 的 `task_collaborators.inbox_status pending -> accepted`、`handled_at` 和 `tasks.status todo -> doing` 一起提交。无法接收时不启动 plan；resume 只校验 owner/任务仍匹配，不重复接收。这保证 AI 真正“接单”，人的 outbound 收件箱按产品规则消失。
4. 新增最小 `ai_plan_step_runs` 持久表，唯一键为 `(plan_id, execution_generation, step_index)`，并为每步保存 deterministic `effect_key`、input hash、`started|succeeded|failed|uncertain`、outcome/error/时间。它只解决现有 JSON steps 的执行日志与崩溃恢复，不成为第二套任务队列。
5. handler 返回统一结果：`success | failed | unsupported | noop`；只有明确 `success` 且真实效果断言通过才计成功。0 个 subtask、unsupported tool、占位 noop 必须失败或 needs_revision。
6. 外部 LLM/工具调用不包在 SQLite 长事务里；但任务/文档等本地业务效果使用 deterministic 业务 id/effect key，效果落库、step outcome 与审计在同一 SQLite 事务提交。可重复副作用必须先查 effect key。
7. 修正短文/长度参数和能力路由，增加真实产物断言，不能只断言 execution_status。执行成功后按 task policy 勾完成；失败保留用户可见错误，不伪勾完成。
8. 删除 AI 创建任务时把人类发起人自动写成 accepted collaborator 的逻辑。
9. 启动时扫描 approved 且 `pending_execute/running` 的 plan；分别走 acquisition/resume。对 `started` 但无 outcome 的 step：先按 effect key 查业务效果，已存在则补记 succeeded；明确 replay-safe 才重试；无法判定的外部副作用标 `uncertain` 并进入人工复核，绝不盲目重放。
10. 增加幂等 finalizer：当本 generation 全部 step succeeded、但崩溃发生在 plan/task 终态提交前，恢复进程在一个事务内再次校验 generation、owner 和 effects，CAS 写 plan success 与 task done/completed_at；若任务已完成则只补齐 plan 终态，若任务已被改派/取消则停止并标人工冲突。
11. 当前是单本地 backend worker，不引入分布式 lease/fencing；本地 CAS + generation + runner instance 已足够。若未来允许多进程 executor，再设计跨进程 lease。

退出标准：重复审批、关闭应用再打开和恢复并发不会重复执行；内部 AI 开始时已真实接收任务，结束时有可审计产物或明确失败/uncertain；unsupported/noop 不再冒充成功。

### Unit 5：外部 AI 使用 task-level owner-scoped API

优先级：P1
依赖：Unit 1、Unit 2
预计：5–7 人日
主要文件：

- `backend/app/main.py` 的 bot routes
- `backend/app/services/bot_members.py`
- `backend/app/services/plan_executor.py` 中可复用的文档插入 helper
- bot API tests

新增接口（仍在 v1）：

```text
GET  /api/v1/org/bots/{bot_id}/skill
GET  /api/v1/org/bots/{bot_id}/tasks?status=todo,doing
POST /api/v1/org/bots/{bot_id}/tasks/{task_id}/claim
POST /api/v1/org/bots/{bot_id}/tasks/{task_id}/heartbeat
POST /api/v1/org/bots/{bot_id}/tasks/{task_id}/artifacts
POST /api/v1/org/bots/{bot_id}/tasks/{task_id}/result
```

实施：

1. 全部接口复用 `_verify_bot_actor_or_403`，再强制 `task.owner_id == bot.actor_id` 和同 organization/sandbox。
2. 不复用人类 `PATCH /api/v1/tasks/{id}`，避免越权和真人 session token 耦合。
3. 新增最小 `bot_task_runs` 执行元数据表，而不是通用队列：`run_id/task_id/bot_actor_id/generation/status/attempt_count/claimed_at/heartbeat_at/completed_at/last_error/claim_token_hash/idempotency_key`，每个 task 只允许一个 active generation。`tasks` 仍是业务真相；run 表只负责恢复、失败诊断与人工重试。
4. claim 在 `BEGIN IMMEDIATE` 中做 CAS，并在同一事务完成三件事：确认 owner 仍是该 bot；把 owner 邀请 `pending -> accepted`；把 task `todo -> doing` 并创建 run。响应返回 `run_id + generation +` 一次性展示的高熵 `claim_token`，数据库只存 token hash。相同 bot 恢复 active run 时原子轮换 token 并使旧 token 失效；其他状态返回明确冲突。
5. heartbeat/artifact/result 除 bot bearer 外都必须提交 `run_id + generation + claim_token`，并在事务内同时校验 task、bot、current generation、active status 和 token hash，之后才能写入。heartbeat 只更新该 run 的 `heartbeat_at`。Phase 1 不自动抢回超时任务；UI 根据阈值显示“可能离线”，由有 `reassign/cancel` 能力的人执行重试、改派或取消。
6. result 请求体只允许 `outcome=success|retryable_failure|terminal_failure`、受限文本内容和服务端签发的 `artifact_id`；organization/sandbox/client/task/creator/owner 全由服务端推导，拒绝 worker 传入归属字段或任意文件路径。artifact endpoint 以流式上传写入 content-addressed 隔离存储，校验大小、MIME/扩展名、内容 hash 和配额后才返回 artifact id；result 只能引用同 bot、同 task、同 current run/generation 的 artifact，跨 client/task 引用一律拒绝。未被成功 result 引用的上传由延迟 GC 清理，避免假装文件系统写入能与 SQLite 原子提交。
7. result 在事务内按 current generation 处理：
   - `success`：幂等插入产物，run succeeded，task `done/completed_at`，审计和 pending sync 同时提交；
   - `retryable_failure`：当前 run 记 failed_retryable；未达上限则 task 回 `todo`，下一次 claim 才原子创建 `generation+1/attempt+1`；达到上限转 terminal failure；
   - `terminal_failure`：run 标 terminal_failed，task 保持可见的 `doing + failed run` 状态但不再返回可 claim，由发起人从委派历史人工重试/改派/取消。
8. 复用现有通用 `idempotency_keys`；同一 Idempotency-Key 重试返回同一结果，不重复插文档。terminal failure 的人工 retry 必须先显式 requeue，下一次 claim 才创建新 generation；旧 run token 的 result/heartbeat 不能写入新 generation。
9. 抽取 `insert_bot_document`，由内部和外部 AI 共享 documents 完整字段写法。
10. `/skill` 返回机器可读流程、header、状态转换、结果 outcome、重试上限、产物边界和错误码；不依赖各机器不同的文件系统路径。
11. Phase 1 明确每个 bot 只有一个活动 consumer。worker 重启通过 claim 恢复自身 active `doing` run 并轮换 token，再拉 `todo`；只有出现同一 bot 多 worker 并行时，才在 run 表上扩展有过期时间的 lease 与 fencing token，不把分布式机制放进所有 task/plan。
12. 人给 AI 派发任务仍创建普通 task：creator=人、owner=bot。人在委派历史追踪，不进自己的清单/日历。
13. 云端现有 `tasks.owner_id` 和 `task_collaborators.user_id` 外键指向 `employee_accounts`，不能直接写 `org_bots.actor_id`。采用最小兼容方案：
    - 为每个 bot 建立同 actor_id 的不可登录 shadow principal，并新增 `employee_accounts.account_kind='bot'`；
    - shadow principal 不绑定 identity、不签发 refresh session、密码为不可用随机散列；
    - 人员目录排除 shadow 的普通员工展示，只由 org_bots 适配器输出一次 `isBot=true` 记录；
    - bot 创建/禁用与 shadow principal 在同一事务同步，旧 bot 用 dry-run backfill；
    - 这样复用现有 task 外键和查询，不重建 tasks/task_collaborators 为多态外键。
14. reassign/cancel/人工 requeue 必须在同一任务事务中把 active run 改为 superseded/cancelled、清空 `claim_token_hash`，再改变 owner 或 task 状态；generation 只允许由下一次成功 claim 递增。bot 禁用/撤销 bearer token 前也必须枚举 active run，要求操作者选择“等待完成、重试转交、改派或取消”并完成上述失效，不能先断 token 再留下永久 doing。
15. Phase 1 的轮询宿主明确为本机桌面 backend：应用/后端关闭时 AI 不会继续领新任务，UI 必须显示 bot 最近轮询时间和“工作器离线”。若产品要求 7x24 小时执行，再把同一 owner-scoped 契约部署到 cloud backend，并使用 bot token 独立鉴权；不得借用真人 cloud session。
16. `/skill` 要求外部 worker 对不可逆外部动作使用 `task_id + generation + action` 幂等键；软件只能保证 claim/result/文档回填幂等，不能替外部系统撤销已发生的副作用。

退出标准：外部 AI 能鉴权、真实接收、拉取、认领、心跳、重启恢复、分级失败、人工重试/改派、幂等回填、产出文档并勾完成；bot A 无法读取或修改 bot B 的任务，旧 generation 不能污染新执行。

### Unit 6：本地优先与任务勾选性能

优先级：P1
依赖：Unit 2
预计：2–3 人日
主要文件：

- `backend/app/main.py`
- 现有 task/client sync tests
- 新增基准脚本

实施：

1. `/api/v1/clients` 先读 SQLite 立即返回；云 membership/client pull 放后台，并复用现有 TTL/in-flight guard。
2. task PATCH 的 HTTP 主路径在同一 SQLite 事务提交业务字段、递增后的 `local_mutation_seq`、精确 cloud payload/base snapshot、pending action 和审计，随后返回本地 TaskRecord；不能先改任务再另事务补 pending。
3. 云更新直接交给现有 `sync_pending_tasks_if_due`/启动恢复，不建新 task outbox。为每个 sandbox 增加单调递增且不含秘密的 `sync_context_epoch`：登录/退出、access/refresh token 轮换、organization/cloud instance/API URL 改变时递增。worker 取任务时冻结 `sandbox_id/organization_id/cloud_instance/cloud_api/token context + sync_context_epoch + mutation_seq`，workspace 切换不改变在途请求的归属；日志只记 epoch，不记 token/fingerprint 原文。
4. 云响应只允许以 `task_id + sandbox_id + frozen mutation_seq + frozen sync_context_epoch == current epoch` CAS finalize；旧响应不得清掉更新 mutation 的 pending/error，重新登录/切换实例前发出的响应也不得提交。错误策略固定为：
   - 401：只有 frozen epoch 仍等于当前 epoch 时，才暂停该 workspace 同步并要求重新登录；epoch 已变化则丢弃旧 401、保留 pending 给新凭证重试；
   - 403/404：当前 mutation 标非重试冲突并人工处理，只能按 CAS 补偿对应旧版本，不能覆盖后续本地编辑；
   - 409：拉取云端冲突版本，进入显式 merge/conflict UI，保留本地当前值；
   - 422：当前 mutation 标终态校验错误，显示字段原因并提供用户确认后的补偿；
   - 429/5xx/network：指数退避并保留 pending。
5. `ingest_task_growth_candidate` 不在 PATCH 主线程调用；投递到现有后台执行器或最佳努力线程池。它已有 task 级 dedupe key，禁止再建业务关键 outbox。
6. 去掉重复成长摄入，只保留一个入口。
7. 对 task update、client list 分别记录 p50/p95；日志不含 token 和正文。

性能门禁（固定测试机、离线云、20 次预热、100 次请求）：

- task PATCH 本地 p95 < 300ms，0 失败。
- client list 本地 p95 < 300ms，云不可用不阻塞。
- 快速 doing→done→doing 后，最大 `local_mutation_seq` 最终获胜。
- 重启后 pending 任务继续同步，不能永久 syncing。
- 在 workspace A 发起同步后切到 B，A 的响应只能写回 A 且必须通过 frozen seq/epoch CAS；在途时重新登录、轮换 token、改 organization/cloud instance/API URL 的旧 success/401 均不能清 pending 或暂停新 session；401/409/422/429/5xx 分支均有自动化测试。

退出标准：云端、TLS 或 AI 服务慢都不再阻塞本地勾选和本地客户列表。

### 合并边界与文件所有权

为避免 `backend/app/main.py` 和 `plan_executor.py` 上的并行修改互相覆盖，实施时固定顺序：

1. Unit 1 独占 policy/identity resolver 与纯测试。
2. Unit 2 独占 models、task routes、capability guard 和 Electron backend feature 握手；先合并。
3. Unit 3 只在 Unit 2 契约稳定后改 renderer。
4. Unit 4 独占 `plan_executor.py`、内部 plan schema/recovery；对 `main.py` 只提交单独的 startup/trigger 小 PR，并在 Unit 2 后 rebase。
5. Unit 5 独占 bot routes、`bot_task_runs` 和 bot lifecycle；共享文档写入 helper 先抽到无路由依赖的新 service，再由 Unit 4/5 分别调用，避免双方同时改 `plan_executor.py`。
6. Unit 6 最后改 task/client 主路径和 sync worker；不得重写 Unit 2 的 capability guard。

开发可以并行，合并依赖仍是 `Unit 1 -> Unit 2 -> Unit 3/4/5 -> Unit 6`；每个 PR 都要在最新前序基线上重跑自己的契约测试。

### Unit 7：最小数据审计与修复

优先级：P1
依赖：Unit 1–6
预计：2–3 人日
风险：高；必须 dry-run

实施：

1. 只读审计 creator-only、owner 缺邀请、AI 注入人类 collaborator、孤儿 plan/task、重复 AI 产物、永久 running、`uncertain` step、stale bot heartbeat、terminal bot run、永久 syncing。
2. 修复脚本默认 `--dry-run`，每条输出证据和预期变化；`--apply` 需要 audit id。
3. 只修复来源、时间、plan/task/审计记录均能互相印证的数据；不确定项进入人工复核。
4. 第一阶段不回填大而全的 assignment origin/revision 字段；只有运行时规则无法可靠推导的数据才做最小 expand-only schema。
5. 备份后在副本执行修复和恢复演练，再碰真实库。
6. 回滚使用补偿脚本，不把生产库恢复到旧快照而丢掉新数据。

退出标准：脚本重复运行幂等；不确定历史数据未被自动改写；新版本不再产生伪 accepted 或孤儿 AI 记录。

### Unit 8：三用户 + AI 全链路验收与发布

优先级：P0 发布门禁
依赖：Unit 1–7
预计：2–3 人日

验收矩阵：

1. 发起人 A、负责人 B、协作者 C：接收前后逐步检查收件箱/清单/日历。
2. A 仅发起：B/C 全接受后，A 的收件箱消失，A 清单和日历始终不显示。
3. A 同时是 accepted 协作者：A 清单和日历显示。
4. pending+accepted、accepted+returned、all returned、重新邀请、改派 owner、撤销协作者、取消/终止等边界；验证角色优先级与“退回待处理”的消失条件。
5. 三用户分属不同 organization：无关用户始终 404；组织离线只接受合法 sandbox offline marker + 同组织已验证 snapshot，错组织/过期 marker/仅 local identity 绑定全部 fail closed。
6. 内部 AI：用户任务无 task_id 拒绝、重复 approve、并发启动、接单原子性、旧 runner 到新 runner 的同 generation takeover、unsupported、空 plan、step effect 已落库但 outcome 未写、全部 step 完成但 finalizer 未提交、应用中途退出和恢复。
7. 外部 AI：无 token、错误 bot、跨 bot 越权、claim 接单原子性、token hash 不泄露、resume 轮换 token、heartbeat stale、worker 重启、三种 result outcome、达到重试上限、人工新 generation、旧 token/generation 回调、reassign/cancel/禁用时 run 原子失效、任意路径注入/超限上传/跨 task 或 client artifact 引用、bot shadow principal 不可登录且目录不重复。
8. 云离线：本地创建/编辑/勾选可用；恢复网络后按 mutation seq 收敛；workspace 切换、在途重新登录/token 轮换/实例配置变更，以及 401/409/422/429/5xx 分支不串写或丢 pending。
9. 兼容：新版 renderer 遇到旧 backend 必须阻断；cloud canary 同时验证新版、安全兼容版和仍支持旧客户端不扩大数据可见性。
10. 安装版烟测，而非仅开发环境和 build 成功。

发布顺序：

1. 先合并策略测试与后端投影/授权。
2. 同一安装包切换前端投影消费。
3. 灰度内部 AI 修复。
4. 外部 bot API 先给测试 bot，稳定后开放正式轮询。
5. 最后执行历史数据 apply。

回滚：

- renderer 与本地 backend 是同一安装包的兼容单元，不能单独把 UI 回滚到旧的 creator 过滤；投影语义问题采用向前修复。
- 后端授权上线后不能通过 feature flag 关闭；若安装包整体回退，必须使用已验证过 `task-projection-v1` 安全语义的兼容构建。原始旧包会重新暴露无关任务或越权接口，禁止回退。
- 新增字段采用 expand-only，旧包忽略；不做破坏性 down migration。
- 内部 AI 回滚前先停止 scheduler/BackgroundTasks 新触发，等待当前 generation 完成或把它标为可恢复；保留 plan/step run 记录，不能在仍有执行写入时切代码。
- 外部 AI 撤销 bot token 前，先将所有 active run 等待完成、显式 requeue/reassign 或 cancel；任务和 run 数据都保留。
- pending sync 可暂停 worker，不能丢弃本地 pending payload。

## 7. 运维独立项：正式域名与证书

TLS/DNS/401/5xx 与本地任务逻辑是不同故障域，不能混在源码 PR 中。由有生产权限的负责人独立执行：

1. 核对 `api.yiyu.love` DNS、SAN、证书链、到期日和反向代理上游。
2. 续签后验证 health、登录、refresh、客户同步、任务同步。
3. 配置到期前告警和不含敏感 token 的合成监控。
4. 禁止关闭 TLS 校验、改用裸 IP HTTPS 或把 401 当证书故障处理。

## 8. 明确不做的事项

- 不新建 `/api/v2/tasks`。
- 不为 task 再建一套通用 outbox。
- 不把外部 bot 放进 `ai_task_plans`。
- 不在单进程内部 executor 上预埋分布式 lease/fencing。
- 不先做全量 schema 重构再验证产品规则。
- 不让前端 creator/owner/collaborator 条件继续各自演化。
- 不用数据库快照回退覆盖灰度期间的新业务数据。

## 9. 推荐立即启动顺序

严格顺序：

1. Unit 0：保护工作树和真实数据库。
2. Unit 1：先把产品真相表变成可执行测试。
3. Unit 2：后端投影与权限。
4. Unit 3：前端四表面切换。
5. Unit 4：内部 AI 接单与崩溃一致性。
6. Unit 5：外部 AI 轮询、失败回收与安全边界。
7. Unit 6：在投影和 AI 写入语义稳定后收口本地响应性能与同步。
8. Unit 7–8：数据修复、安装版验收和发布。

这一路径先修用户当前可见的任务显隐问题，再解决性能，最后接入 AI 闭环；每一步都建立在现有数据模型和运行机制上，没有跨越式重构。
