# HL-ACT-001 文档家族激活资格合同与 DDL 草案 v0.1

> 状态：**NO-GO / 仅供审查**
> 日期：2026-07-22
> 本文件没有执行建表、迁移或数据库写入，也没有解锁共享 DEV。
> 目标：在两个不同导入、不同 `document_id` 同时进入同一客户、负责人和文档家族时，稳定得到“一条成功，一条明确冲突”，绝不双激活，也不因互相等待而双失败。

## 一、为什么现有最终事务围栏不够

已用两个应用实例、两个 SQLite 连接和同一份隔离数据库做过受控并发反对测试：

- 只拦截已激活竞争者时，失败往往由统一来源回执偶然触发，不能证明家族唯一性由激活边界保证。
- 把 `preparing` 竞争者也纳入最终检查时，某次得到一成一败，但重复运行出现两条都冲突失败。
- 根因不是 SQLite 损坏，而是当前账本只有“单个导入文档的激活尝试”，没有“这个文档家族当前由谁提交”的唯一持久化资格。
- 最终激活事务失败后的补偿是下一笔独立事务；第二个连接可能在两笔事务之间进入，所以不能用读取顺序稳定选出赢家。

因此，继续在 `documents`、`source_registry` 或导入尝试表里借字段充当锁，会形成新的蜘蛛网；跨批次提前撤销对方投影又会破坏补偿所有权。HL-ACT-001 在增加正式家族资格之前保持 NO-GO。

## 二、唯一范围键

家族资格的唯一范围必须全部使用稳定编号，不使用名称推断：

`sandbox_id + organization_id + client_id + owner_user_id + document_family_id`

- `organization_id` 允许本地沙箱使用空字符串，但必须与客户所属沙箱的权威回执一致。
- `client_id`、`owner_user_id`、`document_family_id` 均不能为空。
- `document_family_id` 必须由已冻结的家族规范化规则产生；修改规则必须提升规则版本，禁止静默改变旧键。
- 客户、负责人或家族任一项不确定时，不创建资格，不继续准备来源。

## 三、最小物理模型

下面是 DDL **草案**，只能经用户独立授权后进入显式迁移；禁止在运行请求里 `CREATE TABLE` 或补列。

```sql
CREATE TABLE document_family_activation_claims (
    claim_id TEXT PRIMARY KEY,
    sandbox_id TEXT NOT NULL,
    organization_id TEXT NOT NULL DEFAULT '',
    client_id TEXT NOT NULL,
    owner_user_id TEXT NOT NULL,
    document_family_id TEXT NOT NULL,
    family_rule_version TEXT NOT NULL,

    state TEXT NOT NULL CHECK (state IN (
        'claimed',
        'preparing',
        'awaiting_publication',
        'active',
        'compensating',
        'released'
    )),
    fencing_token INTEGER NOT NULL CHECK (fencing_token > 0),

    candidate_attempt_id TEXT NOT NULL DEFAULT '',
    candidate_import_id TEXT NOT NULL DEFAULT '',
    candidate_document_id TEXT NOT NULL DEFAULT '',
    candidate_source_id TEXT NOT NULL DEFAULT '',
    predecessor_document_id TEXT NOT NULL DEFAULT '',

    public_document_id TEXT NOT NULL DEFAULT '',
    public_source_id TEXT NOT NULL DEFAULT '',
    public_generation INTEGER NOT NULL DEFAULT 0,

    lease_expires_at TEXT,
    heartbeat_at TEXT,
    claimed_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    published_at TEXT,
    released_at TEXT,
    last_failure_code TEXT NOT NULL DEFAULT '',

    UNIQUE (
        sandbox_id,
        organization_id,
        client_id,
        owner_user_id,
        document_family_id
    )
);

CREATE UNIQUE INDEX ux_document_family_claim_candidate_attempt
ON document_family_activation_claims(candidate_attempt_id)
WHERE candidate_attempt_id != '';

CREATE INDEX ix_document_family_claim_state_lease
ON document_family_activation_claims(state, lease_expires_at);
```

设计解释：

- 一行代表一个家族，不为每次导入新增一条永久“锁记录”。
- `public_*` 是当前可以被所有功能读取的正式版本；`candidate_*` 是尚未公开的候选版本，两者不得混为一列。
- `fencing_token` 每次取得、接管或释放后重试都递增。旧 worker 即使迟到，也无法用旧 token 激活。
- 不给这些逻辑引用配置级联删除。资格是审计与并发裁决记录，业务文档删除不能把它一起抹掉。

## 四、状态和事务边界

### 1. 取得资格必须早于来源和知识投影

导入可以先创建最小占位文档，但在创建 `source_registry`、切块、向量或知识投影前，必须在一笔 `BEGIN IMMEDIATE` 事务中：

1. 重证沙箱、组织、客户、负责人和家族键。
2. 新家族插入 `claimed`，token=1。
3. 已有 `released` 家族用 CAS 改为 `claimed` 并增加 token。
4. 已有 `active` 家族只有在候选明确携带“当前 `public_document_id` 是其直接前任”的稳定编号证据时，才允许作为版本升级取得资格。
5. 其余请求返回明确冲突；输家不得创建来源、不得进入统一来源解析，也不得增加 `imported_count`。

### 2. 私有准备

取得资格后才生成候选目录、事实、切块和向量。每次关键写入都必须同时匹配：

`claim_id + candidate_attempt_id + fencing_token + state`

任何一项不一致均返回 `document_family_claim_stale_fence`，不允许猜测恢复。

### 3. 文件发布与最终激活

当前“先把数据库投影标 active，再等待正式文件发布”的次序需要调整为：

1. 候选完成后，资格进入 `awaiting_publication`；此时 `public_*` 仍是旧版本，新候选对问答、候选生成、引用和同步均不可见。
2. 文件发布器提交持久化文件回执。
3. 同一笔最终事务重证文件 hash、scope、attempt、token、版本链和资格状态；然后一次完成：
   - 候选 source/doc/v2/knowledge 变为 active/current；
   - 合法直接前任变为 superseded；
   - `public_*` 切换到候选；
   - 清空 `candidate_*`；
   - 资格进入 `active` 并增加 `public_generation`；
   - 写入正式激活回执和同步 outbox。
4. 只有这笔事务与文件回执都成功，才允许 `imported_count += 1`。

这使统一来源解析只读取 `public_*`，不会再把另一个尚在准备的同家族候选当作当前文档的失效来源。

## 五、冲突、补偿、超时和重试

### 明确结果码

- `document_family_claim_active_conflict`：已有正式版本，且本次不是其合法直接后继。
- `document_family_claim_busy_retryable`：已有未结束候选；本次零业务写入，可稍后显式重试。
- `document_family_claim_predecessor_mismatch`：升级声称的前任不是当前公开版本。
- `document_family_claim_stale_fence`：worker 的 token 已过期或被替换。
- `document_family_claim_scope_mismatch`：组织、沙箱、客户或负责人不一致。
- `document_family_claim_expired`：原资格已过期并被协调器关闭。

所有冲突均为 `imported_count=0`，前台不得显示“已处理完成”。

### 补偿

- 解析失败：精确补偿本 attempt 的私有投影，随后用同一个 token 把资格改为 `released`。
- 文件发布失败：文件补偿回暂存区，候选投影保持不可查询并精确补偿，`public_*` 不变。
- 最终数据库激活失败：正式文件补偿回暂存区；旧公开版本保持 active；候选不可见。
- 补偿不得撤销别的 attempt，也不得按文件名、家族名猜测目标。

### 超时与接管

- 建议租约 15 分钟，长解析任务每 60 秒写一次 heartbeat；具体时间需用户授权。
- 只有 `claimed`/`preparing` 可以因租约过期进入协调流程。
- `awaiting_publication`、`compensating` 不允许仅凭时间被偷走，必须核对 outbox、文件回执和 attempt 账本。
- 接管不是静默继续旧任务：协调器先用旧 token 完成精确补偿并记录 `document_family_claim_expired`，再由显式重试取得新 token。
- 迟到 worker 的所有写入均因 token 不一致而成为零副作用失败。

## 六、统一来源解析合同

所有问答、检索、候选生成、引用、向量投影和远端同步复用同一条规则：

- 只接受家族资格 `public_document_id/public_source_id` 指向的版本。
- `candidate_*` 无论已经完成多少切块，都不是公开权威。
- `source_registry.status='active'` 仍是必要条件，但不再单独构成充分条件；它必须与当前家族公开回执一致。
- 撤销公开版本时，家族资格与 source/doc/v2/knowledge/vector 在同一可补偿事务中关闭；禁止只改其中一张表。
- 版本升级发布成功后，旧引用按版本链说明“已被新版本替代”，不得混入当前检索。

## 七、迁移和回填门

显式迁移前必须对隔离副本做只读盘点：

- 每个唯一范围没有 active：不回填。
- 恰好一个完整、可查询 active：回填一条 `state='active'`，并记录其 public document/source。
- 多个 active 或跨投影状态矛盾：进入隔离清单，**不自动选赢家**，Candidate GO 保持 NO-GO。
- family、owner、sandbox 任一缺失：进入待修复清单，不按名称推断。

回填脚本必须可重复运行、输出 manifest/hash、只在一次性 candidate 副本执行；共享 DEV 和真实资料继续禁止破坏性自检。

## 八、必须新增的反对测试

1. 两个连接、两个导入、两个 document，同 scope+family 同时抢资格：稳定一成一败，连续重复不少于 20 次。
2. 输家在资格失败后：零 source、零切块、零向量、`imported_count=0`、明确冲突码。
3. 已有 active 根 + 伪造前任：拒绝；公开版本不变。
4. 已有 active 根 + 精确直接后继：允许准备；发布前旧版本仍可查询，新版本不可查询。
5. 文件发布失败：候选补偿、旧版本仍可查询、暂存文件可重试。
6. 数据库最终激活失败：正式文件回暂存、资格不切换、无虚假成功。
7. token 过期后的迟到 worker：所有写入零副作用。
8. 超时协调与新重试并发：只能一个新 token 成功。
9. 撤销与回答并发：正文和引用 fail-closed；恢复/重导后四条消费链全部恢复。
10. 多组织、同名客户、同名负责人、同名文件：稳定编号范围不串线。
11. 共享 DEV client/sandbox 被误指为并发 fixture：测试入口硬拒绝。
12. 运行中源码哈希与测试 manifest 不一致：拒绝宣称通过。

## 九、回退方案

- 新逻辑只先进入一次性 candidate lab；不在共享 DEV 直接启用。
- 回退前停止新导入并等待/协调所有非终态 claim，禁止在有 `claimed/preparing/awaiting_publication/compensating` 时切回。
- 代码回退后暂时保留 claim 表作为审计证据，不立即 DROP；先证明旧读取没有依赖，再另行批准清理。
- 任何回退都不得把 `candidate_*` 当成公开版本，也不得恢复双 active。

## 十、需要用户明确批准的事项

以下每项都属于新权限，未批准前不执行：

1. 批准在一次性隔离 candidate 数据库新增 `document_family_activation_claims` 表和两个索引。
2. 批准把“取得家族资格”移动到来源、切块、向量和知识投影创建之前。
3. 批准把正式 active/superseded 切换移动到文件发布回执之后，并纳入同一最终事务。
4. 批准统一来源解析增加“必须匹配家族公开回执”的条件，所有消费者共同使用。
5. 批准只读回填盘点与隔离副本回填；多 active、缺 stable ID 一律人工裁决。
6. 批准租约与协调器策略（建议 15 分钟租约、60 秒 heartbeat），以及过期后“先补偿、再显式重试”。
7. 批准上述 12 组负向门和不少于 20 轮双连接重复并发测试。
8. 只有隔离 candidate 全绿、蓝图更新、主线程独立反对复验后，才另行申请共享 DEV 接入；本文件不包含该授权。

## 十一、当前裁决

- 稳定基线：保留，标准激活聚焦回归 7/7 通过。
- 相邻基线：`test_prepared_document_activation_standard_import.py` 与
  `test_revoked_reimport_contract.py` 合并复验 25/25 通过（2026-07-22）。
  这只证明撤回不稳定围栏后没有破坏既有导入、撤销、重导和补偿语义，
  不能作为并发家族唯一激活已经通过的证据。
- 无物理家族资格的最终事务读围栏：**FAIL / 已撤回**。
- HL-ACT-001：**NO-GO**。
- Schema、迁移、真实数据库、共享 DEV：**0 次执行**。
