# 协作任务与 AI 闭环：蓝图对照审计与下一步执行计划

> 日期：2026-07-17
> 状态：待执行
> 适用工作树：`/Users/guyuanyuan/.openclaw/workspace/yiyu-0.28.3-repair`
> 当前分支：`fix/yiyu-0.28.3-repair-20260716`
> 当前基线提交：`5db9588`

## 0. 本计划的地位

本文件不是第二份架构蓝图，也不重新定义产品逻辑。

- 架构与产品真值仍以 `plans/task-collaboration-ai-deep-optimization-blueprint.md` 为唯一主蓝图。
- 本文件只负责三件事：核对主蓝图与相关设计是否冲突、记录当前真实完成度、把下一步执行顺序收敛成可验证的关卡。
- 如果本文件与主蓝图冲突，以主蓝图为准；如需改变主蓝图，必须先修改主蓝图并重新审查，不能在实现中暗改。

### 0.1 工程预检

- Git 可用；远端为 `origin`，默认分支为 `origin/main`。
- 当前环境没有 GitHub CLI，因此本计划采用“本地隔离提交/补丁 + 人工发起 PR”的 direct mode，不宣称已经创建 PR。
- 当前工作树不干净。Step 0 完成前禁止把不明归属修改混入提交，也禁止用 stash/reset/checkout 掩盖用户修改。
- 每个 Step 对应一个独立变更包；Step 4 是文档合同包，Step 8 是发布包。未来接入 PR 时保持同样边界。

## 1. 目标与非目标

### 1.1 本轮总目标

把下面两条链路建立在同一套任务真值、身份解析、权限判定和审计机制上：

1. 人与人协作：发起人只在“我发出的/协作收件箱”看到任务；未作为负责人或协作者时，不能进入自己的任务清单和日历；接收者接受后才进入其任务清单和日历。
2. 人给 AI 派单：人创建任务并把 AI 设为负责人；AI 可安全认领、执行、回传过程与成果；任务状态和日历投影与人的执行者逻辑一致。

### 1.2 明确非目标

- 不新建第二张业务任务表。
- 不新建与现有同步体系平行的队列、outbox 或 API v2。
- 不把旧的 `owner=真人、source_id=机器人` 模型当成新 AI 派单真值。
- 不通过放宽“可验证组织身份”的 fail-closed 校验来消除测试失败。
- 不在本计划内扩大移动端多工作区范围；移动端仍受 S0 门禁约束。
- 不在脏工作树上直接打正式安装包或发布生产版本。

## 2. 已核对的蓝图与结论

### 2.1 设计关系

| 设计来源 | 与本项目的关系 | 执行裁决 |
| --- | --- | --- |
| `plans/task-collaboration-ai-deep-optimization-blueprint.md` | 产品真值与主架构 | 唯一主蓝图 |
| `docs/task-calendar/minimal-input-v1.md`、`docs/calendar-week-intelligence-spec.md` | 日历也是 AI 理解用户的证据来源 | 只有“已接受且需要本人执行”的任务才能进入个人日历证据；发起人代办不得污染个人时间分析 |
| `docs/org-model-foundation-plan.md` | 部门、角色、上下级、权限是组织边界 | AI 成员也必须有组织身份、角色与权限，不能成为绕开组织模型的特殊账户 |
| `plans/mobile-multi-workspace-switcher-blueprint.md` | 组织沙箱与身份路由 | 继续使用可验证组织身份和沙箱边界；本轮不扩展移动端范围 |
| `docs/CLOUD_SYNC_OPTIMAL_PLAN_20260527.md` | 云同步总体原则 | 复用现有 pending sync、同步模板和 worker；任务投影在本地重算，不另造同步机制 |
| `docs/V3_0_AI_DRIVEN_SOFTWARE_EVAL_DESIGN_20260523.md` | AI 行动、审批、审计安全门 | 人主动把任务派给 AI 可直接创建普通任务；AI 自主新建正式任务、产生外部影响或越权动作仍需审批 |
| `docs/B_AI_EXTERNAL_AGENT_DRYRUN_CONTRACT.md` | 旧外部 AI dry-run 约束 | 旧合同可提供安全边界参考，但不阻止本次用户明确授权后的任务级闭环；审批与审计要求继续保留 |
| `docs/A_M8_M9_M10_PLAN_EXECUTOR_REPORT.md` | 内部 AI 执行器现状 | 复用现有 `ai_task_plans/plan_executor`，补强并发、代际、恢复和真实成功语义，不重写一套 |
| `docs/codex-release-runbook.md` | 正式发布门禁 | 只有清洁、已提交、全量验证通过的主线才能进入签名、安装和发布 |

### 2.2 对旧 AI 任务桥的裁决

已经发现两套可复用实现：

- `/Users/guyuanyuan/openclaw/workspace/yiyu-thinktank-workbench`
- `/Users/guyuanyuan/openclaw/workspace/yiyu-exp-external-agent`

其中较完整实现的 13 项 bot bridge 测试当前全部通过，说明 token 校验、`/skill`、配对说明、任务输出回流文档等代码有复用价值。但它的核心模型是“真人为 owner、机器人写入 source_id 并直接改 status”，与新主蓝图中“发起人是真人、负责人是 AI”不一致。

因此：

- 可以定向移植：bot token 校验、机器人自我约束、`/skill` 合同、配对说明、输出文档写入、云同步标记的测试思路。
- 禁止整体 cherry-pick：旧分支与当前分支分叉较大，且职责模型错误。
- 必须重写：派单主体、认领协议、claim token/心跳、代际防陈旧写、结果提交、任务投影与审计关联。

## 3. 当前真实完成度

| 主蓝图单元 | 当前状态 | 证据 | 尚欠出口条件 |
| --- | --- | --- | --- |
| Unit 0 基线与护栏 | 部分完成 | 已有独立修复分支和备份；`git diff --check` 通过 | 工作树仍混有多类未提交修改；缺少任务协作专属变更台账和可复现基线 |
| Unit 1 参与关系与身份解析 | 代码级完成 | 参与策略、actor resolver 和相关模型已实现；聚焦测试纳入下述 46 项通过结果 | 需随 Unit 2 广域回归一起确认无旁路 |
| Unit 2 服务端投影与能力校验 | 部分完成 | `task-projection-v1`、viewer roles/surfaces/capabilities 已出现；聚焦测试通过 | 广域回归仍有 24 项失败；端点能力矩阵未封闭；组织身份测试夹具未统一 |
| Unit 3 前端按投影渲染 | 未开始 | `src/shared/types.ts` 尚无投影字段；`App.tsx` 仍主要按 raw status/owner 推导；日历仍可能纳入不该显示的任务 | 必须先过 Unit 2 门禁 |
| Unit 4 内部 AI 执行硬化 | 蓝图增量未开始 | 现有 plan executor 可复用 | CAS、generation、step run、恢复、真实输出语义未完成 |
| Unit 5 外部 AI 派单闭环 | 仅有错误模型的 donor | 旧实现 13 项测试通过 | owner=AI 真值、claim/heartbeat/artifact/result、claim token/generation 和审计未实现 |
| Unit 6 云同步与性能 | 未开始 | 可复用 pending sync | 业务事实同步、context epoch/CAS finalize、投影重算、索引和性能预算未完成；本地 AI run 不进入 task pending |
| Unit 7 审计、dry-run 与回滚 | 未开始 | 现有审计基础可复用 | 新动作字典、拒绝路径、dry-run 和回滚演练未完成 |
| Unit 8 安装包与真实验收 | 未开始 | 已安装应用仍是旧版本 | 开发版三身份 E2E、正式包签名/安装/冒烟均未执行 |

### 3.1 当前验证快照

已通过：

```bash
uv run --project backend pytest -q \
  backend/tests/test_task_participation_policy.py \
  backend/tests/test_task_actor_resolution.py \
  backend/tests/test_task_projection_api.py \
  backend/tests/test_task_mutation_ordering.py
# 46 passed

npm run typecheck:renderer
npm run build:main
```

当前未通过：

```bash
uv run --project backend pytest -q --tb=no \
  backend/tests/test_task_projection_api.py \
  backend/tests/test_attachment_cloud_proxy_auth.py \
  backend/tests/test_http_route_sandbox_guards.py \
  backend/tests/test_task_mutation_ordering.py \
  backend/tests/test_task_editor_plan_link.py
# 24 failed, 39 passed
```

失败主要分两类：

1. 旧测试夹具创建了组织工作区，却没有完整模拟真实登录后的可验证成员身份，任务创建被正确地 fail-closed 为 401/404。
2. 少量旧断言仍假定“把负责人加入协作者后立即 accepted”，与新蓝图要求的“被派发者先 pending，主动接受后才进入执行面”冲突。

裁决：修测试环境和旧断言，不降低生产身份校验。

## 4. 下一步关键路径

以下步骤按顺序执行。任何步骤未满足出口条件，都不能把后续步骤标记为完成。

### Step 0：封存执行基线与变更归属

**目的**：避免在现有脏工作树中误覆盖用户修改，也避免以后无法判断某项 bug 是本轮引入还是原有。

**涉及文件**：

- 新建 `docs/task-collaboration/implementation-ledger.md`
- 新建 `docs/task-collaboration/baseline-known-failures.md`
- 新建或补全备份目录内的 `manifest.sha256`
- 只读核对当前 `git status`、相关 diff 和备份目录
- 现有备份：`/Users/guyuanyuan/.openclaw/backups/yiyu-task-collaboration/20260717T082841`

**动作**：

1. 把与 Unit 1/2 相关的修改、无关用户修改、尚不明确的修改分栏登记。
2. 记录每个相关文件的目的、归属单元、已跑测试和回滚方式。
3. 记录每个备份文件的大小与 SHA-256，核验数据库备份是否由 SQLite Online Backup 产生；在备份副本上执行 `PRAGMA integrity_check`，并验证代码 patch 可以在对应 HEAD 的临时副本中 clean apply。不直接操作运行中的真实库文件。
4. 分别跑任务、协作、日历、内部 AI plan 和同步的基线测试，把通过、失败、跳过及环境阻断写入 known-failures；不能只保留当前聚焦任务测试。
5. 在台账中固定当前 HEAD、分支和验证命令；不清理、不重置用户修改。

**出口条件**：

- 所有即将继续修改的文件都有归属。
- 可以仅依赖 HEAD、备份和台账复现当前状态。
- manifest hash、SQLite 完整性、patch 可应用性和五类测试基线都有证据。
- 没有使用 reset、checkout 或删除未跟踪文件。

**回滚**：只撤销本步骤新建的台账；不触碰代码和用户数据。

### Step 1：关闭 Unit 2——身份、投影与端点权限回归

**目的**：让服务端成为唯一可信的可见性与可操作性来源，前端不再需要猜。

**主要文件**：

- `backend/app/task_actor_resolution.py`
- `backend/app/task_participation_policy.py`
- `backend/app/models.py`
- `backend/app/main.py`
- `cloud_backend/app/models.py`
- `cloud_backend/app/main.py`
- 新建 `docs/task-collaboration/endpoint-capability-matrix.md`
- 对应 cloud task scope/projection tests
- `backend/tests/test_task_actor_resolution.py`
- `backend/tests/test_task_participation_policy.py`
- `backend/tests/test_task_projection_api.py`
- `backend/tests/test_task_mutation_ordering.py`
- `backend/tests/test_attachment_cloud_proxy_auth.py`
- `backend/tests/test_http_route_sandbox_guards.py`
- `backend/tests/test_task_editor_plan_link.py`
- 视复用情况新增 `backend/tests/task_identity_fixtures.py`

**动作**：

1. 建立统一测试身份工厂，模拟真实登录后的 `organization_id`、成员 ID、角色、verified identity 和 session user；替换各测试文件中不完整的组织工作区夹具。
2. 完整身份矩阵必须覆盖：在线 verified cloud subject；合法、过期、错组织的 offline marker；verified snapshot 缺失；workspace 切换中的冻结身份；local identity/mirror 只能做一致性校验；同名、邮箱或前端 header 命中绝不授予组织任务身份；任意绑定冲突都 fail closed 并记录可诊断错误。
3. 保留本地个人草稿沙箱的明确回退规则，并分别断言“缺身份”“身份不属于当前组织”“组织离线证据不足”“本地个人沙箱”。
4. 把端点能力矩阵写入 `docs/task-collaboration/endpoint-capability-matrix.md`：读取、编辑、删除、接受、拒绝、完成、附件、评论、review note、plan link、智能摘要、批量动作、云端代理；每个端点只能调用统一 capability guard。
5. 修正旧断言：负责人/协作者新接收任务默认 `pending`；只有接受动作后才产生执行面。
6. 校验本地投影与云端个人读取 `/api/v1/tasks?perspective=mine` 的“仅返回相关任务”语义一致；department/organization perspective 必须分别校验部门负责人/管理员权限，不能扩大个人视角。
7. 校验 Electron backend feature 握手：旧 backend 占默认端口、缺 `task-projection-v1` 或 projection version 不匹配时，新 renderer 必须受控阻断/重启，不能回到旧 creator 过滤。

**验证**：

```bash
uv run --project backend pytest -q \
  backend/tests/test_task_participation_policy.py \
  backend/tests/test_task_actor_resolution.py \
  backend/tests/test_task_projection_api.py \
  backend/tests/test_task_mutation_ordering.py \
  backend/tests/test_attachment_cloud_proxy_auth.py \
  backend/tests/test_http_route_sandbox_guards.py \
  backend/tests/test_task_editor_plan_link.py
```

然后补跑全部任务相关测试：

```bash
uv run --project backend pytest -q backend/tests -k "task or collaborator or attachment or sandbox"

uv run --project cloud_backend pytest -q \
  cloud_backend/tests/test_task_projection_scope.py \
  cloud_backend/tests/test_task_direct_id_org_scope.py \
  cloud_backend/tests/test_task_create_org_scope.py
```

**出口条件**：

- 上述范围 0 failed。
- 端点能力矩阵中无未归类端点、无直接 raw status 越权写入。
- 生产身份校验没有被放宽。
- `task-projection-v1` 的版本、字段和 fail-closed 行为有自动化测试。

**回滚**：以 Step 0 台账中的逐文件 patch 回退；保留测试身份工厂可独立回退，不改数据库结构。

### Step 2：执行 Unit 3——前端只消费服务端投影

**依赖**：Step 1 全绿。

**目的**：彻底消除“发起人因创建过任务而进入自己的任务清单或日历”的前端二次推导。

**主要文件**：

- `src/shared/types.ts`
- `src/renderer/App.tsx`
- `src/renderer/components/tasks/TaskCalendarView.tsx`
- 任务列表、协作收件箱、发出任务和详情页的 selector/test 文件

> 路径校正：主蓝图写到 `TaskCalendarView.tsx` 时，当前真实位置是 `src/renderer/components/tasks/TaskCalendarView.tsx`。

**动作**：

1. 在共享类型中加入 `viewerRoles`、assignment/participation 状态、`viewerSurfaces`、`viewerCapabilities` 和 projection version。
2. 将“我的任务、协作收件箱、我发出的、日历”四个入口全部改为服务端 surfaces 选择器；删除按 `task.status === 'inbox'`、owner 或 creator 自行猜测入口的逻辑。
3. 所有按钮只由 capabilities 决定；前端隐藏不是授权，服务端仍继续兜底。
4. 日历和周智能证据只纳入 `calendar=true` 的任务；creator-only 委派任务不得进入时间负荷、逾期压力和周复盘。
5. feature/version 不匹配时展示明确升级提示，不降级为旧规则。

**必须覆盖的真值表**：

| 当前用户关系/整体结果 | inboxInbound | inboxOutbound | delegationHistory | taskList | calendar |
| --- | ---: | ---: | ---: | ---: | ---: |
| 仅发起人，至少一人 pending | 否 | 是：外发待接收 | 是 | 否 | 否 |
| 仅发起人，所有人 accepted | 否 | 否 | 是：已接收 | 否 | 否 |
| 仅发起人，部分 accepted、部分 returned | 否 | 是：退回待处理 | 是 | 否 | 否 |
| 仅发起人，所有人 returned | 否 | 是：退回待处理 | 是 | 否 | 否 |
| 负责人/协作者 pending | 是：待我确认 | 否 | 否 | 否 | 否 |
| 已 accepted 负责人/协作者 | 否 | 否 | 仅兼任发起人时是 | 是 | 是 |
| 自建且自己负责 | 否 | 否 | 可选活动历史 | 是 | 是 |
| 发起人同时是 accepted 执行者 | 否 | 由其他参与者状态决定 | 是 | 是 | 是 |
| 已 returned 的非发起参与人 | 否 | 否 | 本人参与历史可查 | 否 | 否 |
| 改派后的旧负责人/removed 协作者 | 否 | 否 | 仅授权历史可查 | 否 | 否 |
| legacy_unconfirmed | 是：待本人确认 | 否 | 发起人可查 | 否 | 否 |
| cancelled/terminated | 否 | 否 | 相关人可查终态 | 否 | 否 |
| 无关用户 | 不返回 | 不返回 | 不返回 | 不返回 | 不返回 |

**验证**：

```bash
npm run typecheck:renderer
npm run build:main
```

并新增 selector/component 测试，逐行覆盖上表和 feature mismatch。

**出口条件**：

- 代码搜索不再发现四个入口用 raw status/owner/creator 重新推导 surfaces。
- 单元测试逐行证明真值表。
- 发起人不是执行者时，其日历数据源中不存在该任务。

**回滚**：投影 feature gate 可整体关闭新 UI，但不允许回退到会误展示的旧算法；关闭时显示升级/暂不可用提示。

### Step 3：三身份运行态 E2E

**依赖**：Step 2 全绿。

**目的**：用真实运行态证明 API、状态刷新、协作收件箱、任务清单和日历形成一致闭环。

**场景角色**：发起人 A、负责人 B、协作者 C；另加无关用户 D 作为越权对照。

**场景**：

1. A 创建任务并派给 B、C：A 的 outbound 显示“外发待接收”，但 taskList/calendar 始终不出现；B、C 仅在 inbound 显示。
2. B 接受、C 仍 pending：B 进入 taskList/calendar；A 的 outbound 仍在，不能提前消失。
3. C 也接受：A 的 outbound 消失、delegationHistory 保留；A 的 taskList/calendar 仍不出现；B、C 均进入执行面。
4. 新场景中 B 接受、C returned：A 的 outbound 显示“退回待处理”，C 不进入执行面。
5. A 对退回任务分别执行重新邀请、改派和取消：只有这些明确处置后，“退回待处理”才按真值表消失。
6. 覆盖所有人 returned、A 自建自负责、A 同时是 accepted 协作者、legacy_unconfirmed、cancelled/terminated。
7. A 修改截止时间或改派 owner 后，各身份 surfaces 和能力立即刷新；旧 owner 不再能执行。
8. D 对任务、子资源和活动的读写均被拒绝，跨组织拿 404。
9. 执行者完成后验证发起人、执行者的终态和活动日志；周智能只计入 accepted executor。

**产物**：

- 新增 API/E2E 自动化用例。
- 保存一份不含敏感信息的验收结果清单；截图只作为辅助，API 与数据库断言为主。

**验证**：

```bash
uv run --project backend pytest -q backend/tests/test_task_three_actor_e2e.py
npm run typecheck:renderer
```

**出口条件**：所有九类场景通过，特别是“全部 accepted 后 outbound 消失”和“returned 时 outbound 保留待处理”；无需手工刷新才能纠正 surfaces，无跨组织数据泄漏。

**回滚**：E2E 只使用临时数据目录或专用测试组织；失败时删除临时测试目录，不删除或还原真实用户库。

### Step 4：AI donor 差异设计与共享协议冻结

**依赖**：Step 1；可在 Step 2/3 期间只读分析，但不能抢先合并。

**目的**：复用成熟代码，同时阻止旧错误职责模型进入新主线。

**动作**：

1. 对比当前主线与两个 donor，仅形成逐函数复用清单，不做全分支合并。
2. 冻结新真值：`creator=真人`、`owner=AI bot actor`、AI 参与状态与人类执行者同源。
3. 冻结协议：list/claim/heartbeat/artifact/result；claim 返回一次性展示的 claim token，后续写入带 run id、generation、claim token 和幂等键。Phase 1 不引入分布式失效令牌或自动抢回。
4. 冻结审批边界：执行已被人明确派发的任务不重复审批；AI 新建正式子任务、外发、付费、删除或跨权限动作进入审批。
5. 确定复用项：token guard、`/skill`、pairing instruction、output-to-document、pending sync 标记及对应测试模式。

**出口条件**：形成“一项 donor 能力 → 新文件/函数 → 是否改写 → 测试”的差异表；不存在 owner=human/source_id=bot 的新写路径。

**验证**：逐项把 donor 函数、目标函数、职责变化和测试编号登记到 implementation ledger；代码搜索确认后续设计不复用旧 `/status` 写入口。

**回滚**：本步骤只冻结文档合同；若审查不通过，撤销差异表并重新审查，不产生代码或数据库副作用。

### Step 5：Unit 4——先硬化内部 AI 执行器

**依赖**：Step 4 协议冻结。

**目的**：先把本地内部 AI 的执行状态机做对。内部和外部 AI 共享任务参与规则、产物写法和“真实成功才完成”的业务语义，但不合并为同一套执行状态机。

**主要范围**：

- `backend/app/services/plan_executor.py`
- `ai_task_plans` 相关模型/迁移
- 新增 step run / generation / runner instance 或等价字段
- 内部 AI 执行与任务状态映射测试

**动作**：

1. 新 acquisition 必须以 `ai_task_plans.status='approved'` 且 `execution_status='pending_execute'` 为前置；用 CAS 防重复 approve/BackgroundTasks 和旧 runner 覆盖新结果。“人明确派单不重复审批”不等于绕过既有 plan approval 状态。
2. 增加 `plan_origin=user_assignment|system_maintenance`：用户派给 AI 的执行计划必须绑定真实 task；只有显式系统维护计划允许没有 task。
3. 新 acquisition 在同一事务 CAS plan、递增 generation、记录 runner instance，并把 AI owner 的 pending 邀请接收、task 切换 doing；resume 接管保持同一 generation，只替换 runner instance，绝不再次递增 generation。
4. 外部 LLM/工具调用不得包在 SQLite 长事务内；业务效果、step outcome/effect、审计和 `agent_run_log` 在短事务中一致留痕。
5. 记录 step run、确定性的 effect key、输入摘要、输出 artifact、错误类型和恢复决策。
6. 明确成功语义：不能把 noop、空输出或 unsupported action 当作完成；真实业务效果与 step outcome 必须可核验。
7. backend 启动扫描 approved 且 `pending_execute/running` 的 plan；启动恢复先用 effect key 判断效果是否已落库，不可判定的外部副作用进入 `uncertain` 人工复核，不能盲目重放。
8. finalizer 再次校验 generation、owner 和 effects 后原子提交 plan/task 终态；任务已改派或取消时停止并转人工冲突。
9. 当前单本地 backend 只使用 CAS + generation + runner instance，不引入分布式失效令牌或自动抢回。

**验证**：

以下 `test_ai_plan_execution_consistency.py` 与 `test_plan_executor.py` 是本 Step 应新增的契约测试文件：

```bash
uv run --project backend pytest -q \
  backend/tests/test_ai_plan_execution_consistency.py \
  backend/tests/test_plan_executor.py
```

**出口条件**：并发认领、重复回调、进程中断、空输出、unsupported action、重试和人工取消均有自动化测试。

**回滚**：先停止新的内部 plan 触发，等待当前 generation 完成或标记可恢复，再回退代码；保留 plan/step run 记录，新增字段只做 expand-only，不做破坏性 down migration。

### Step 6：Unit 5——外部 AI 认领、心跳与结果回传

**依赖**：Step 1 与 Step 4。可与 Step 5 在互不重叠的文件中开发，但按主蓝图顺序在 Step 5 之后合并。

**目的**：让轮询或其他 transport 只负责配送，不决定业务真值。

**主要范围**：

- `tasks` 与参与关系继续作为业务任务真值
- 新增/完善 bot run 表，而不是新建第二张业务任务表
- owner scoped bot API
- 审计与结果 artifact

**动作**：

1. 人通过普通任务创建 API 把 AI 设为 owner；AI 不通过 source_id 冒充执行者。
2. list 只返回当前 bot 作为 owner 且可执行的任务。
3. 新增最小 `bot_task_runs`，只保存 run id、task/bot、generation、状态、attempt、claim/heartbeat/completed 时间、错误、claim token hash 和幂等键；它不是业务任务真值。复用现有通用 `idempotency_keys`，不能另造重复幂等表。
4. claim 在 `BEGIN IMMEDIATE` 中原子接收任务、切换为 doing、创建 current generation，并只在响应中展示一次高熵 claim token；数据库只存 token hash。同一任务只允许一个 active generation，恢复 active run 时原子轮换 token。
5. heartbeat 只记录当前 run 的最近活动。Phase 1 不自动抢回或释放 stale run；界面显示“可能离线”，由有权限的人明确选择重试、改派或取消。
6. artifact 进入受限的 content-addressed 隔离存储，服务端校验大小、类型、hash、配额和 task/run 归属；result 不能提交任意文件路径或伪造 organization/client/owner。未被成功 result 引用的 artifact 延迟 GC，并有配额与跨 task/client 引用拒绝测试。
7. result 只允许 success、retryable failure、terminal failure 三类；只有 success 原子提交产物、run、task completed、审计和 pending sync。retryable 未达上限时 task 回 todo，下一次 claim 才创建新 generation；达到上限转 terminal。terminal failure 保持 `doing + failed run` 可见但不再可 claim，必须由发起人显式 requeue/改派/取消。旧 token/generation 永远失效。
8. 完成结果回流任务详情、文档/知识资产和活动日志；任何外部动作继续走审批。
9. reassign/cancel/requeue 与 active run 失效必须在同一事务完成；不能先撤 bot token 再留下永久 doing。
10. 为 bot 建立同 actor id、`account_kind='bot'` 的不可登录 shadow principal，保持现有云端任务外键与组织权限语义；人员目录排除 shadow，org_bots 适配器只输出一次 bot。bot 禁用与 active run 处置必须同一事务协调。
11. 创建/派发前校验 bot 的 organization、部门、岗位/角色、汇报线和相应任务权限；shadow principal 只解决外键，不得绕过现有 reporting line、permission policy 或 Approval Queue。
12. bot 的 claim、heartbeat、artifact、result、retry/reassign/cancel 都写入 `agent_run_log`；需要审批的外部影响动作必须在 Approval Queue 中有自动化断言。
13. Phase 1 的轮询宿主固定为本机桌面 backend；应用关闭时只显示 worker 离线，不假装 7x24 继续执行。未来迁到云端时复用同一 owner-scoped 合同和独立 bot token，不能借用真人 session。
14. `/skill` 文档与真实端点、状态机、错误码保持自动化一致。

**验证**：

以下 `test_bot_task_owner_api.py` 与 `test_bot_task_bridge_security.py` 是本 Step 应新增的契约测试文件：

```bash
uv run --project backend pytest -q \
  backend/tests/test_bot_task_owner_api.py \
  backend/tests/test_bot_task_bridge_security.py
```

**出口条件**：跨 bot、跨组织、伪造/已轮换 token、旧 generation、重复 result 全部被拒绝；轮询中断后可恢复；stale run 不会被后台误抢；成果在 UI 可见且可追溯。

**回滚**：先停止 bot 新 claim；逐个把 active run 明确完成、requeue、改派或取消并失效 claim token，再撤销路由。保留 tasks、runs、artifact 与审计记录，不删除已产生的业务证据。

### Step 7A：Unit 6——本地优先、同步收敛与性能

**依赖**：技术上依赖 Step 1；为避免合同返工，按 Step 3、5、6 之后合并。

**同步边界**：现有 pending sync 只承载 task、participation、document 等已有业务事实；projection 在本地按当前 viewer 重算。`ai_plan_step_runs` 与 `bot_task_runs` 在 Phase 1 只作为本机恢复/审计元数据，不进入 task pending，也不新增云端权威或冲突合同。若未来要跨设备同步 run，必须先修订主蓝图。

**动作**：

1. `/api/v1/clients` 先读本地 SQLite 立即返回，云 membership/client pull 放到现有后台刷新并复用 TTL/in-flight guard。
2. task PATCH 在同一 SQLite 事务提交业务字段、递增后的 `local_mutation_seq`、精确 cloud payload/base snapshot、pending action 和审计，再返回本地 TaskRecord；禁止先改任务、后用另一个事务补 pending。
3. 复用 `sync_pending_tasks_if_due` 和启动恢复，不建新 outbox。为每个 sandbox 使用单调 `sync_context_epoch`；登录/退出、access/refresh token 轮换、organization、cloud instance 或 API URL 变化时递增。
4. worker 取任务时冻结 sandbox、organization、cloud instance、cloud API、token context、epoch 和 mutation seq；云响应只有在 task id、sandbox、frozen mutation seq 与当前 epoch 全部匹配时才能 CAS finalize。
5. 错误策略固定并逐支测试：当前 epoch 的 401 暂停该 workspace 并要求登录，旧 epoch 401 丢弃但保留 pending；403/404 进入非重试冲突；409 进入显式 merge；422 显示字段错误并等待补偿；429/5xx/network 指数退避且保留 pending。
6. `ingest_task_growth_candidate` 移出 PATCH 主线程，并删除重复成长摄入入口；不能新建业务关键 outbox。
7. 对 owner、参与状态、updated_at 和 pending/mutation 查询增加必要索引；日志只记录 epoch/seq/耗时，不记录 token 或任务正文。

**验证**：

```bash
uv run --project backend pytest -q \
  backend/tests/test_task_mutation_ordering.py \
  backend/tests/test_task_sync_context_epoch.py \
  backend/tests/test_task_local_first_performance.py
```

性能基准使用固定测试机、离线云、20 次预热和 100 次正式请求：task PATCH 与 client list 本地 p95 均小于 300ms、0 失败；doing→done→doing 以最大 mutation seq 收敛；重启后 pending 继续同步；workspace 切换及 401/403/404/409/422/429/5xx 不串写或丢 pending。

**出口条件**：云、TLS 或 AI 服务变慢不阻塞本地勾选；同步只提交匹配的最新 mutation/context；没有 AI run 平行同步真值。

**回滚**：暂停 sync worker 但保留 pending payload；不能清空 pending 或用旧云响应覆盖新本地 mutation。

### Step 7B：Unit 7——历史审计、dry-run 与补偿修复

**依赖**：Step 3、5、6、7A。

**动作**：

1. 定义审计动作字典：派发、接受、拒绝、撤回、改派、claim、heartbeat stale、artifact、result、审批、人工接管。
2. 只读审计 creator-only、owner 缺邀请、AI 被错误注入人类 collaborator、孤儿 plan/task、重复 AI 产物、永久 running/uncertain、stale bot heartbeat、terminal bot run 和永久 syncing。
3. 修复脚本默认 `--dry-run`，逐条报告证据、预计变化和 audit id；`--apply` 必须显式带 audit id。
4. 只有来源、时间、task、plan/run 与审计能互相印证时才自动修复；不确定项进入人工复核，不扩建大而全的 assignment revision。
5. 修复脚本重复运行必须幂等；真实库上线后的回滚使用对应 audit id 的补偿脚本，不能用旧快照覆盖灰度期间的新业务数据。
6. 只在数据库副本演练 DB、WAL/SHM、代码 patch 的恢复，并证明任务、参与关系、日历投影和 AI 终态可重建。

**验证**：

```bash
uv run --project backend pytest -q backend/tests/test_task_data_audit.py
```

**出口条件**：dry-run 与 apply 输出可追溯；不确定历史数据未被自动改写；新版本不再产生伪 accepted、孤儿 AI 记录或永久 syncing；补偿回滚演练通过。

**回滚**：只使用对应 audit id 的幂等补偿脚本；不恢复旧生产快照。

### Step 8：Unit 8——安装版验收与发布

**依赖**：前述全部出口条件满足。正式发布必须从最新 `origin/main` 建立全新、干净的 release worktree，并把已审查变更按既定顺序合入；禁止在当前脏修复树里直接切 main 或打正式包。

**动作**：

1. 候选包使用隔离的 Electron userData/测试数据库目录安装，不覆盖或迁移正式用户数据；正式数据只做可验证备份。执行三身份人与人场景和 AI 派单场景。
2. 检查实际应用路径、版本、端口、后端 feature、日志和数据源边界，避免“测的是源码、运行的是旧包”。
3. 验证升级、旧客户端 fail-closed、崩溃恢复、离线恢复和卸载前数据保留策略。
4. 按 release runbook 完成提交、签名、公证、安装冒烟和发布记录。

**出口条件**：安装版而非仅源码通过全部关键场景；包可定位、可安装、可启动、可回滚；未签名/未提交/测试未全绿时禁止发布。

**回滚**：只能回滚到已经验证过 `task-projection-v1` 安全语义的兼容构建；禁止回到会扩大任务可见范围的原始旧包。回滚前按 Unit 4/5 规则安全处置 active AI generation/run，并保留 pending sync。

## 5. 依赖图、审查强度与变更包

```mermaid
flowchart LR
    S0["Step 0 基线"] --> S1["Step 1 Unit 2 封口"]
    S1 --> S2["Step 2 前端投影"]
    S2 --> S3["Step 3 三身份 E2E"]
    S1 --> S4["Step 4 AI 差异合同"]
    S4 --> S5["Step 5 内部 AI"]
    S4 --> S6["Step 6 外部 AI"]
    S3 --> S7A["Step 7A 同步/性能"]
    S5 --> S7A
    S6 --> S7A
    S7A --> S7B["Step 7B 审计/修复"]
    S7B --> S8["Step 8 安装发布"]
```

- Step 2/3 与 Step 5/6 在 Step 1 以后可按文件所有权并行开发。
- Step 5 与 Step 6 可以并行开发，但内部、外部 AI 不共用执行状态机；只共享策略和文档写入 helper，并按 Step 5 → Step 6 顺序合并。
- Step 0、2、3、8 适合默认实现强度；Step 1、4、5、6、7A、7B 涉及权限、并发、身份、同步或数据修复，必须使用最高审查强度并至少进行一次对抗性复核。
- 每个 Step 独立提交/补丁、独立测试记录、独立回滚说明；未通过前序出口条件的变更可以开发，但不能合并或宣称完成。

## 6. 文件所有权与并行规则

为了减少当前大文件冲突，后续如果并行执行，只允许在边界清晰时拆分：

| 工作流 | 优先拥有文件 | 不得同时修改 |
| --- | --- | --- |
| Unit 2 身份/投影 | `task_actor_resolution.py`、`task_participation_policy.py`、后端测试 | 不与 AI API 同时改 `main.py` 同一区段 |
| Unit 3 前端 | `src/shared/types.ts`、`App.tsx`、任务组件 | 不在 Unit 2 协议未冻结前自行加兼容字段 |
| Unit 4 内部 AI | `plan_executor.py`、step run 模型 | 不改人类 surfaces 规则 |
| Unit 5 外部 AI | bot service、owner scoped routes、bot run 测试 | 先抽离 route/helper，避免直接在巨型 `main.py` 平行编辑 |
| Unit 6 | sync、mutation/context、性能测试 | 不同步本地 AI run，不重写 capability guard |
| Unit 7 | audit、dry-run、补偿脚本 | 等 Unit 3–6 数据合同冻结后再开始 |

合并顺序固定为：Unit 2 → Unit 3/三身份 E2E → 共享 AI 协议 → Unit 4 → Unit 5 → Unit 6 → Unit 7 → Unit 8。

## 7. 全局不可妥协门禁

1. **身份门**：组织任务必须能解析为当前组织内、可验证的 actor；无法解析就拒绝。
2. **投影门**：前端只消费服务端 surfaces/capabilities，不自行猜角色。
3. **日历门**：只有本人已接受且承担执行的任务进入个人日历与周智能。
4. **AI 所有权门**：人派给 AI 时，AI 是 owner/执行者；source_id 只能表示来源，不能代替职责关系。
5. **并发门**：内部 AI 完成写入绑定 plan id、execution generation、runner instance、effect key；外部 AI 绑定 run id、generation、claim token、Idempotency-Key。Phase 1 不自动抢回 stale run。
6. **审批门**：AI 自主扩大任务、产生外部影响或高风险写入时必须审批。
7. **同步门**：复用既有 pending sync，只同步 task/participation/document 等业务事实；projection 本地重算，Phase 1 的 step run/bot run 留在本机作为恢复和审计元数据。
8. **发布门**：源码测试通过不等于交付；必须安装真实候选包并做运行态冒烟。

## 8. 计划变更协议

- 每个 Step 状态只能是 `pending / in_progress / completed / blocked`，同一时刻最多一个合并关键路径 Step 为 `in_progress`。
- 拆分、插入、跳过或重排 Step 时，必须同时更新依赖图、文件所有权、验证命令、退出标准和回滚；在 implementation ledger 记录原因与证据。
- 任何产品真值或架构边界变化，必须先修改主蓝图并重新通过对抗审查，不能只改本执行计划。
- 聚焦测试通过只能证明局部实现，不能覆盖广域回归、运行态 E2E 或安装版门禁。
- 发现新旧实现冲突时先停在接口边界，保留 donor 证据，禁止为了“省事”整体合并错误模型。

## 9. 现在应该立即执行什么

立即执行 **Step 0 + Step 1**，不要直接进入前端日历修改，也不要先合并旧 AI bot 分支。

Step 1 的唯一成功标准不是“聚焦 46 项继续通过”，而是把当前 24 项广域回归失败归零，同时保留身份 fail-closed。完成后再进入 Unit 3；这样才能确保日历修复建立在稳定的任务真值上，而不是把后端不一致隐藏在界面过滤中。
