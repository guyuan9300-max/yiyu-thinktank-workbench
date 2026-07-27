# 手机端多云多账号快速切换：深度实施蓝图

- 状态：现有架构适配性复核 v2；原安全方向保留，实施路径已收敛为“兼容门面 + 不可变 ProfileRuntime + 前台静默切换 + 后台后置”。当前仅 S0 GO，后续阶段按门禁逐项放行
- 日期：2026-07-16
- 基线分支：`fix/yiyu-0.28.3-repair-20260716`
- 基线提交：`5db9588`
- 目标：手机端可以在“益语智库”和“星丛”等工作空间之间快速切换，同时保持云、组织、账号、令牌、本地数据、同步队列和后台任务的严格隔离。

## 1. 最终结果与硬性约束

完成后，用户在“我的”页面打开工作空间入口，再点击目标账号即可切换；点击目标行后不再二次确认。需要重新认证、修复数据或处理活动录音时才增加步骤。

系统必须同时满足：

1. 不破坏现有按组织沙箱化的服务端设计；当前移动端逻辑身份绑定到具体云实例、组织和成员用户。除非服务端以后正式暴露独立 sandbox ID，本项目不得新造 tenant 表或让客户端猜 tenant。
2. 任何请求都不能把 A 云的令牌发送给 B 云，也不能在切换后把 A 云的迟到响应写入 B 云状态。
3. 切换不等于退出。不能调用当前会清库、清队列、清缓存的登出路径。
4. 每个配置档保留独立的数据库、文件、缓存、同步队列和提醒；切回时应恢复原状态。
5. 活动指针提交前失败必须保持原账号；提交后不得悄悄倒退，只能把目标账号恢复到一致的可用或明确降级状态。任何阶段都不能出现“标题是星丛、内容来自益语智库”的半切换状态。
6. 密码、长期令牌、AI Key、TOS 凭据不得进入二维码、日志、Git、文档或普通持久化存储。
7. 正式包只允许 HTTPS 云地址；开发包只可按白名单放行本机或明确的调试地址。
8. 本次升级只接受相同 `applicationId`，并且新旧 APK 使用同一 signer 或 Android 可验证的 signing lineage；覆盖安装后，原账号、离线数据和未同步操作必须可迁移、可核对、可向前恢复。若签名或包名不兼容，本次发布直接阻塞，另立“旧应用协作导出/系统迁移”项目，不能把并存的新应用当成升级成功。迁移提交后旧库只作只读恢复快照，不再作为可写运行库。

本蓝图不把“同时后台同步所有账号”设为第一版目标。第一版只运行当前账号的同步引擎，但必须安全保留其他账号的数据和待同步队列。

## 2. 代码审计结论

| 链路 | 当前实现 | 风险 | 目标结构 |
| --- | --- | --- | --- |
| 云地址与令牌 | `mobile/lib/api.ts` 使用全局 `baseUrl` 和单组 token key | 切换中可能跨云误发令牌或重试到新地址 | 每个配置档拥有不可变 `ApiClient` 与独立 SecureStore key |
| 认证状态 | `mobile/lib/auth-context.tsx` 只维护一个 `user` | 暂时清空用户会被根路由送回登录页 | 认证状态机增加 `switching`、`reauth_required` 等状态 |
| 账号范围 | `mobile/lib/account-scope.ts` 仅使用 `organizationId:userId` | 不同云出现同名组织/用户 ID 时碰撞 | 当前唯一身份为 `cloudInstanceId + organizationId + memberUserId`；origin/base 单独作为凭据绑定 |
| 本地数据库 | `mobile/lib/local-db.ts` 只有 `yiyu_local.db` | 账号范围变化会清任务、录音、队列等数据 | 每个配置档独立 SQLite 文件 |
| 运行时清理 | `mobile/lib/runtime.ts` 切会话时清全部缓存和队列 | 切换会破坏离线状态 | “暂停并保留”与“彻底退出”分开 |
| 同步引擎 | `mobile/lib/sync-engine.ts` 已有 generation 取消保护 | 只保护同步循环；若直接扩展会误丢旧 mutation 确认 | 首版严格 quiesce；S8a 后由 profile DB writer epoch 保护 headless 写入 |
| 登录协议 | 服务端支持组织选择，手机端按单一 token 响应处理 | 多组织用户不能正确完成登录 | 隔离草稿登录 + 组织选择 + 身份复核 |
| 桌面配对 | 桌面只生成网页登录链接；手机无深链消费 | 无法真正自动导入工作空间 | 短时效一次性配对，仅导入可信元数据 |
| 网络安全 | Android/iOS 当前允许广泛明文请求 | HTTP 可被中间人替换服务器或令牌 | release 强制 HTTPS；调试白名单最小化 |
| 通知 | 标识只含 `taskId` | 不同配置档提醒冲突，点击后可能打开错误账号 | 标识和 payload 均包含 `profileId` |
| 发布 | 依赖、签名、版本与 APK 基线未完全收敛 | 无法证明产物可安装且安全 | 单一版本源、正式签名、APK 静态与真机双验收 |

关键证据点（实施时先为这些行为补 characterization test）：

- `mobile/lib/api.ts` 把 server URL、access token、refresh token 固定为三组全局 key，并通过可变模块变量 `baseUrl` 供全部请求读取；`saveTokens` 又分两次落盘。
- `mobile/lib/account-scope.ts` 的 scope 只有 `organizationId:userId`；`mobile/lib/local-db.ts::prepareDatabaseForAccountScope` 在 scope 改变时调用 session 清理，无法承载两个账号并存。
- `mobile/lib/runtime.ts` 的 session reset 会执行 `localDb.clearAllData()`、全缓存和全 smart-input scope 清理；这条路径不能复用于“切换”。
- `mobile/lib/sync-engine.ts` 同时注册后台 TaskManager，但当前没有跨前台/headless runtime 的持久 lease。
- Android release 当前仍指向 debug signing；合并 manifest 同时为 `usesCleartextTraffic=true`、`allowBackup=true`。
- `mobile/app.json`/`mobile/package.json` 为 1.0.0，而个人页硬编码 1.0.4；根项目当前 dirty 版本又不同。
- 桌面 `src/shared/mobilePairingLink.ts` 已有单一可信 endpoint 的防误配思路，但手机 app 只有宽泛 `yiyu` scheme，尚无 verified App Link 消费闭环。

当前已验证：

- `npm run test:core`：本次基线自动发现的 152 项全部通过；长期门禁以 runner 实际发现数和保存的 TAP/JUnit 结果为准，不把 152 写死。
- `npm run check:no-direct-task-api-writes`：通过。
- `npm run verify:rc-android`：当前在依赖/TypeScript 基线处失败；且现脚本只检查已有 APK 并要求设备，尚不构成“构建 + 静态验包 + 真机覆盖安装”的完整发布门禁。
- 当前工作树包含非本计划产生的既有修改；实施必须使用独立 worktree 或先由修改者形成可恢复检查点，不能覆盖现有改动。

当前准入判断：

| 阶段 | 结论 | 原因 |
| --- | --- | --- |
| S0 | GO | 只做事实收敛、契约/工具验证和非数据性护栏 |
| S1 | CONDITIONAL | 必须先确认现有 `/api/v1/cloud-instance`、组织沙箱和 credential generation 契约 |
| S2–S4 | NO-GO | 紧急网络安全修复、关键 mutation 能力矩阵、运行时静默、Online Backup 与迁移协议尚未实现 |
| S5/S6/S8a | NO-GO | 不能在隔离与协调器之前开放切换或恢复后台；S7/S8b 是核心稳定后的可选增强 |
| S9 | NO-GO | 签名覆盖、真机、双云 HTTPS/test identity 和发布证据未齐 |

### 2.1 现有架构适配性复核结论

原蓝图的安全上限足够高，但“所有业务代码一次性显式传 RuntimeContext、registry/profile 两库两阶段 fencing、所有 mutation 先统一幂等、配对与完整删除恢复随首发交付”不适合当前 Expo/React Native 单活动账号架构：它会把本可分阶段验证的功能变成一次大重构，也不能凭 Expo SQLite/FileSystem 获得真正的跨库/跨文件事务。

最终选择如下：

| 决策点 | 采用方案 | 适配原因 |
| --- | --- | --- |
| 数据隔离 | 每 profile 一库、一组权威文件目录 | 当前单库在 scope 变化时会清数据；给所有表补 scope 更容易漏 |
| 代码接入 | `ProfileRuntime` + `api.ts`/`local-db.ts` 兼容门面 | 保留现有 screen 调用形状；每次操作只在入口捕获一次不可变 runtime |
| 首版切换 | 单前台 runtime 全静默后切换 | 第一版只同步活动 profile；先停止并等待同步/上传/写操作，再提交指针，可删除大量旧响应跨档协调复杂度 |
| 后台并发 | 首版 profile 模式禁用旧 BackgroundFetch；S8a 再迁到 BackgroundTask + registry admission + profile DB 单一 writer claim/epoch | 当前 headless callback 直接读取全局 URL/token/DB；不能在切换功能开启时继续运行 |
| 写入恢复 | 端点能力矩阵；可重试端点幂等，不可恢复端点标记 unknown/needs_attention | 不强迫所有前台接口一次性建设通用 ledger，但任何自动重试都必须可证明安全 |
| 身份 | 复用 `/api/v1/cloud-instance`，当前 sandbox 等同 organization | 与现有云端和同事的组织沙箱化一致，不虚构服务端不存在的 tenant |
| 首发范围 | 手工 HTTPS 添加 + 前台切换；扫码/App Links、非活动提醒、完整删除恢复后置 | 缩小签名、camera、域名、生命周期耦合；不降低首版隔离安全性 |

明确不采用：

- 不给现有所有表补 `scope_key` 来承载多账号。
- 不要求第一批 PR 把每个 screen/hook 都改成显式传参；同步、上传、录音等长异步边界必须显式传 `ProfileRuntime`，普通调用先经兼容门面捕获。
- 不做 `registry grant_preparing -> profile DB fence -> registry lease_active` 的跨两库伪原子协议。活动指针和“是否准入新后台 job”只在 registry 记录；真正写权限由对应 profile DB 内同事务校验的 acceptWrites/revision 与 owner+boot+epoch claim 决定。
- 不在尚未验证依赖、签名、Online Backup 和 headless 生命周期前开放切换入口。

## 3. 核心架构决策

### 3.1 配置档模型

新增设备级 `AccountProfile`：

```ts
type AccountProfile = {
  schemaVersion: 1;
  profileId: string;             // 本地随机 UUID，只用于文件名和内部引用
  cloudInstanceId: string;       // 来自现有 /api/v1/cloud-instance
  canonicalOrigin: string;       // 规范化 scheme + host + port
  canonicalApiBaseUrl: string;   // 规范化且受约束的 API base path
  organizationId: string;
  memberUserId: string;          // 当前 SessionUser.id / employee account ID
  workspaceName: string;
  cloudAlias: string;
  displayName?: string;
  maskedEmail?: string;
  authState: "valid" | "expired" | "unverified";
  bindingRevision: number;
  lastIdentityVerifiedAt?: number;
  lastActivatedAt: number;
  createdAt: number;
};
```

规则：

- `profileId` 是本地不透明主键，禁止把服务器 ID 直接拼进路径。
- 当前逻辑唯一键固定为 `cloudInstanceId + organizationId + memberUserId`。服务端现有沙箱边界就是 organization；`tenantKey` 等第三方授权字段不得误用为业务租户。
- 若服务端以后正式增加稳定的 sandbox ID，必须升级 profile schema 并由服务端返回后迁移；客户端不得自行拼接或根据桌面端本地表猜测。
- `canonicalOrigin` 与 `canonicalApiBaseUrl` 都是凭据 audience。相同 `cloudInstanceId` 出现在不同 origin/base URL 时进入 `cloud_identity_conflict`，禁止自动去重、迁移或发 token。
- 独立 fork/clone 必须轮换 `cloudInstanceId + signing secret/session epoch` 并撤销旧 refresh session；原地灾备恢复可以保留同一逻辑 `cloudInstanceId`，但必须递增服务端 session/deployment epoch、失效旧 access/refresh 并要求重新认证。合法服务器迁址必须经过重新登录或可验证的显式 rebind，递增 `bindingRevision`，不能静默改地址。
- 配置档清单、`activeProfileId`、`activationRevision` 和 journal 存入小型设备级 `yiyu_profile_registry.db`。访问/刷新凭据以一个版本化 credential blob 按 `profileId` 分槽存入 SecureStore，避免两个 key 分步写入造成拆分状态。后台阶段所需 profile DB writer epoch/claim 只在 S8a 增加，不提前污染 S1。
- 密码永不持久化。
- 手机端只保存组织 AI 配置的可展示状态；具体组织的模型 Key 继续留在服务端，绝不下发到手机。

建议的注册表与安全存储：

```text
yiyu_profile_registry.db
  profiles
  active_profile
  switch_journal
  migration_journal
  lifecycle_journal
yiyu_credentials_<profileId>_<generation>  # versioned SecureStore blob
```

跨介质操作不能伪装成一个数据库事务。首发只实现创建 journal：
`creating -> db_ready -> token_stored -> identity_reverified -> ready`，启动恢复清理半创建 profile、孤儿 DB 和孤儿凭据。完整 tombstone/quarantine/restore/purge 生命周期放到 S8b，不作为前台切换的首发依赖；在 S8b 以前 UI 不提供“删除配置档”。

### 3.2 本地数据隔离：选择“每配置档一库”

采用：

```text
yiyu_profile_<profileId>.db
recordings/<profileId>/...
record-note-attachments/<profileId>/...
smart-input/<profileId>/...
diagnostics/<profileId>/...
```

不采用“给现有所有表和查询补 `scope_key`”的原因：当前多个表的主键、查询、清理逻辑和队列并未全量带 scope；改造遗漏一个查询就可能串数据。每配置档一库把隔离边界下沉到文件和连接层，改动面更可审计，也便于整档备份、删除和回滚。

新增不可变 `ProfileRuntime = { profile, apiClient, dbStore, runtimeInstanceId, activationRevision }`。为适配现有代码，`api.ts` 与 `local-db.ts` 第一阶段保留原导出形状，但每个调用入口只能通过 `captureActiveRuntime()` 捕获一次 runtime；同步、pending、上传、录音、附件等跨 `await` 的长操作必须显式持有捕获到的 runtime/store，禁止中途重读“当前 DB/client/token”。普通 screen 不需要在首个 PR 全量改签名，切换时以 `profileId` 为 React 根树 key 卸载旧页面，并用 activation revision 拒绝旧只读结果发布。

数据库工厂只按 `profileId` 打开连接；`getDb()` 变为受进程级 bootstrap capability/active-runtime 保护的兼容门面，`yiyu_local.db` 只能由 legacy migration accessor 打开。连接必须分三类：只有 profile writer 可在独占初始化 gate 下、SQL schema/data 事务之外设置并校验持久 `journal_mode/synchronous`，随后才进入 schema/data 事务；普通业务连接只校验预期持久设置并配置连接级 `foreign_keys/busy_timeout`；`legacy-backup` 和 `prepareTarget` 专用连接必须绕过通用初始化器，显式使用 `{ useNewConnection: true }`，立即设置 `query_only=ON/busy_timeout`，并在 `finally` 中 `closeAsync()`。由于 Expo SQLite 打开文件本身不是文件系统级只读，S0 必须真机证明直接打开不改写源 DB/WAL/SHM；若无法证明，必须在 BootGate 和 writer 排空下对 DB/WAL/SHM 做稳定双哈希的字节级 staging 快照，仅打开 staging 副本，再用 Online Backup 生成规范目标，绝不继续直接打开 legacy 原件。

所有长操作必须在第一次 `await` 或任何副作用之前同步调用 `beginOperation(runtime, kind)`：一次性完成 quiesce gate、runtime generation 与 capability 校验并登记 inflight；`finally` 释放。切换先关闭 gate、递增 generation，再等待已登记操作归零，避免“检查通过但尚未登记”的竞态。

### 3.3 API：不可变客户端，而非可变全局地址

新增 `ApiClient`，构造时固定：

```ts
{
  profileId,
  cloudInstanceId,
  organizationId,
  memberUserId,
  canonicalOrigin,
  canonicalApiBaseUrl,
  bindingRevision,
  credentialGeneration,
  tokenProvider,
  runtimeInstanceId,
  activationRevision,
  abortRegistry
}
```

约束：

- 单次请求从开始到重试都使用同一个 origin、base path、profile、organization/member、credential generation 和 runtime 快照。
- 只有请求 URL 的 origin 完全一致、路径位于 API base path 且落在完整路径段边界内时才附加 Authorization；凭据只能按精确 `{profileId, credentialGeneration}` 读取，禁止“当前 token”全局读取。
- URL 解析器拒绝用户名/密码、query、fragment、编码斜杠/路径穿越、非标准混淆写法和 release HTTP。认证请求禁用自动 30x；若将来允许逐跳，必须重新核验且下一跳默认不继承 Authorization。
- 云探测接口永远使用无认证客户端，不能复用当前账号 token。
- 手工添加模式的真实性信任锚是 HTTPS hostname + 系统信任的证书；无认证 cloud probe 只检测误配置或意外 binding drift，公开的 `cloudInstanceId` 不能证明服务器真实性。冷启动和网络恢复后的第一个认证请求前仍先核对绑定；若威胁模型包含“攻击者控制域名且持有有效证书”，必须启用受信 deployment registry、签名 challenge 或审计过的 SPKI pin，不能依赖 probe 返回的 ID。
- 每个 profile 的刷新先做 in-process single-flight；S8a 开启 headless 后再增加 profile DB 内的 refresh claim。若服务端支持 `refreshAttemptId` canonical replay，则按 attempt 恢复；若暂不支持，发送后的网络不确定性必须把该 profile 标成 `reauth_required`，绝不自动重放旧 refresh token。无论采用哪条路径都不得退回全局 token。
- 凭据轮换先写并读回校验新的版本化 SecureStore blob，再由 registry CAS 切换 `credentialGeneration`。保留 active 与 previous generation 直到下一次干净启动且超过固定 grace/TTL；请求开始时直接捕获 token 或精确 generation，旧 generation 不需要复杂的持久 refcount。清理通过简单 journal 可重复执行。
- 只读请求可 abort，结果按 `activationRevision` 丢弃 UI 更新。首版切换前必须等待 mutation/同步静默，因此不存在切换后的旧 mutation completion；无法在超时内证明静默就取消切换并保留 source。
- S8a 重新开启后台后，mutation completion 只写捕获 runtime 对应的 profile DB，并在同一 profile DB 事务内校验 writer epoch；它不能更新全局 store、AuthContext、通知、凭据或发起跨 profile 后续请求。
- 全局认证失败回调、登出回调和 token 撤销都必须携带 `{profileId, runtimeInstanceId, credentialGeneration}`；A 的迟到 401/登出不能清除 B 的会话。现有“测试任意服务器”探针必须先作为独立安全热修改成完全匿名，release 地址只接受 HTTPS。
- 对外错误只保留状态码、可公开错误码和 request id；响应体、token、账号元数据不得进入普通日志。

### 3.4 原子切换协调器

新增唯一入口 `switchAccountProfile(targetProfileId)`。UI、通知点击、深链和自动恢复都只能调用此入口。

状态机：

```text
idle
  -> preflight
  -> quiescing_source
  -> preparing_target
  -> precommit_verification（仅新档案/绑定变化）
  -> pointer_committing      # 唯一不可逆提交点
  -> publishing_target
  -> cloud_verifying         # 已验证热档案可异步执行，期间云写冻结
  -> ready | degraded

提交前失败 -> restore_source -> idle
提交后失败 -> forward_recovery -> ready | degraded
令牌失效   -> reauth_required
```

首版使用“严格静默”而不是双 runtime 排空：profile 模式启用时，旧 `expo-background-fetch` 任务必须注销并由最小 headless handler fail-closed；只有当前前台 runtime 可写。切换 mutex 防止同进程重入，registry journal + expected revision CAS 提供崩溃恢复；普通未发送 pending 留在 source，不阻止切换。活动录音、迁移、数据异常，以及任何已发送但无法安全确认的写操作阻止切换。

S8a 恢复后台后才增加持久 writer 协议：每个 profile DB 自己保存 `writerEpoch/ownerId/ownerBootId/claimExpiresAt/acceptWrites/boundActivationRevision`。`acquireWriter` 必须在该 profile DB 的 `BEGIN IMMEDIATE` 内校验资格与现有 claim、为不同 owner 递增 epoch，并原子写入 owner/boot/expiry；claim、renew、release、pending ack 和业务写各自在事务内以 `(ownerId, ownerBootId, writerEpoch)` CAS，旧 owner 不能共享或续用新 epoch。

切换的 registry `preparing` 先关闭新 headless admission，再通过 source profile DB 的同一写事务与 `acquireWriter` 竞争：若有未过期 claim 就等待其释放/到期，绝不抢占活 owner；无 claim 后才设置 `acceptWrites=false` 并递增 epoch。抢先读到旧 registry 的 headless job若尚未 claim，会在同一 DB 事务竞争中看到关闭资格而失败；已 claim 的 job则先被切换等待。提交前失败恢复 source 的 revision/资格，pointer commit 后只有通过身份验证的 target 才开启写入和新 admission。registry 只保存 active pointer、revision、switch phase/admission，不复制 profile DB writer fence，也不宣称跨两个 SQLite 或 FileSystem 原子；跨介质崩溃由 switch journal 按“提交前恢复 source、提交后激活 target”修复。若某写入口尚未能同事务验 epoch，该入口不得在 headless 模式运行。

切换事务顺序：

1. 取得进程内 switch mutex，以 registry `BEGIN IMMEDIATE`/expected revision CAS 写入 `switchAttemptId`、source/target、`expectedActivationRevision` 和 `preparing`，该 phase 同时关闭新 headless admission。首版没有第二个 JS writer；S8a 以后必须按上一段与 source profile DB 的 `acquireWriter` 在事务内仲裁并等待活 claim，不能只做一次易受竞态影响的“当前没有 claim”观察。
2. 快照 source 的 `ProfileRuntime`、导航和同步状态。普通离线 pending 不阻止；活动录音、迁移、完整性异常、已发送但无法确认的 non-idempotent mutation 是硬门禁。
3. 设置全局 quiesce gate，拒绝 source 新 mutation/refresh/同步/文件写；取消只读请求，并 `await` 当前同步、上传、提醒更新和 DB 写完成。超时就删除 precommit journal、恢复 source 调度并返回结构化阻塞结果，绝不强关句柄后继续切换。
4. 静默成功后关闭 source DB/store；`prepareTarget` 只能用绕过通用初始化器、`useNewConnection: true` 且 `finally closeAsync()` 的独立 `query_only` 连接检查目标 DB，构造只读 target store/capability 和不可变 client，不设置持久 PRAGMA，不启动同步、listener、上传或其他副作用。热路径只做 schema/revision/上次完整性标记快检；完整 `quick_check` 放在迁移、冷启动或周期健康检查。可写 store 只能在 pointer commit 后且本轮身份验证成功时重新打开。
5. 新增、未验证、迁移未验证或 origin/base binding 改变的 target，必须在线完成无认证 cloud probe + `getMe` 身份核对后才能提交。取消/失败保持 source。
6. 已初始化、近期验证且 binding 未变化的 target 可在本地快检后提交并显示缓存；它进入可见的 `verifying` 只读状态，网络验证成功前冻结云 mutation 和同步。这里的 p95 指“本地缓存发布”，不包含网络就绪时间。
7. 单个 registry 事务以 revision CAS 同时写入 `activeProfileId = target`、`activationRevision += 1`、`journal.phase = pointer_committed`；CAS 失败则放弃 staged target，保持 source。
8. 以 target `profileId` 为 UI 根树 key，原子发布新的 `ProfileRuntime`/Auth state。仅已完成本轮云身份验证的 target 才能启动同步和云 mutation；仍处于 `cloud_verifying` 的热 target 只发布缓存和本地 listener，提醒/同步按 S8a 策略保持冻结。启动或验证失败则 target 进入 `degraded/reauth_required` 并按 journal 向前恢复，不得自动把指针翻回 source；如需返回，恢复完成后发起一次新的 target→source 切换。
9. `ready/degraded` 持久化后清理 journal。快速连点竞争 mutex/revision；首版不允许后台 runtime、通知点击或删除操作绕过该入口。

崩溃恢复的唯一规则：`pointer_committed` 之前恢复 source；之后始终向前恢复 target。恢复必须幂等，不能按“当前 UI 看起来像谁”猜测提交结果。

### 3.5 旧版数据迁移

迁移状态：

```text
discovered
  -> identity_verified
  -> data_staged
  -> credentials_staged
  -> resources_verified
  -> registry_committed       # 不可逆提交点
  -> cleanup_pending
  -> complete
```

算法：

1. 将 `expo-router/entry` 包在自定义 entry 中：同步安装 bootstrap sentinel、进程级 `BootstrapCoordinator.readyPromise/state` 并在全局作用域定义极小 TaskManager handler。UI `BootGate` 和无 React view 的后台 handler 都独立 await 同一 coordinator；前者只负责阻止业务路由挂载，不能充当后台就绪来源。后台随后动态 import profile-bound job。迁移期间只有绕过通用 PRAGMA 初始化器的 `openLegacySourceForBackup()` 可用 `useNewConnection: true` 的 query-only 连接打开旧库并在 `finally` 立即关闭；如果 S0 证明打开阶段会改变原件或 sidecar，则 accessor 只能打开在 BootGate + writer 排空后经稳定双哈希确认的 DB/WAL/SHM staging 字节快照，不得打开 legacy 原件；`getDb()` 在 coordinator 未授予对应 runtime capability 前 fail closed，禁止业务路径先调用 `initDatabase()`/`prepareDatabaseForAccountScope()` 或改写源库。
2. 若不存在配置档清单但存在旧 token/server/database，标记 `discovered`，不删除旧文件；先按固定空间公式检查容量，再把未升级的原 schema/WAL 一致备份成 staging snapshot，之后的 DDL/路径转换只允许发生在 staging。
3. 在线时通过现有无认证 `/api/v1/cloud-instance` 和当前 token 的 `getMe` 确认 cloud/org/member；若服务端要求组织选择，则引导完成选择。
4. 离线时允许以 `unverified` 身份只读访问旧数据，但禁止上传、添加新云或执行跨配置档切换，直到完成身份验证。
5. S0 在目标 Expo/Android 真机验证 `SQLite.backupDatabaseAsync` 后，将其固定为数据库一致性快照算法；迁移不得退回“只复制主文件”。备份前用 S3 quiesce 证明前台 sync、旧后台 task、录音/附件、inflight 和 DB/file writer 已排空，并核对 WAL/SHM 与目标同卷临时目录。
6. 先验证“原 schema source -> 未升级 snapshot”逻辑等价，再在 staging 上执行“snapshot -> 新 schema”受控转换；对源/目标执行 `integrity_check`、`foreign_key_check`，核对 `user_version`、schema digest、主键集合和版本化 canonical 内容 digest，而不是只比行数。
7. 只对 authoritative 文件采用逐文件 journal：录音/转写草稿、附件草稿、smart-input 待上传文件和 pending 引用文件执行 `discovered -> copied_to_temp -> hash_verified -> db_paths_staged -> renamed_final -> committed`。可重建 cache、客户情报缓存和诊断导出直接按 profile 重建，不做无收益的全量 manifest。
8. authoritative 文件的 DB 绝对路径、pending payload、smart-input JSON 和 legacy upload op 进入路径重写清单。原文件在总提交前保留；临时文件使用 profile UUID，同卷 rename 前核对 size + SHA-256；迁移期间禁止新文件落入 legacy 目录。
9. pending ops 按稳定排序核对主键、`clientOpId` 唯一性、op 类型、payload hash、retry/freeze/last error、文件引用和 unknown outcome，不以“条数相等”冒充完整。
10. profile DB、文件、凭据和 registry 全部校验，并再次通过空间/fence 门禁后，单个 registry 事务提交 profile/active pointer/journal 到 `registry_committed`。提交前失败恢复 legacy；提交后只向前完成 target，旧库转只读恢复快照，至少保留一个发布周期。
11. 每个 journal 状态都要做强杀、低空间、SecureStore 失效、打开 reader、陈旧 WAL sidecar、旧 schema 版本和重复启动测试；恢复不得重复创建 profile 或删除唯一副本。

不得用“清空后重新拉云端”代替迁移，因为离线记录和 pending ops 可能尚未上云。

### 3.6 添加账号与组织选择

添加流程使用隔离的 draft client：

1. 规范化地址；release 只接受 HTTPS。
2. 无 Authorization 请求健康检查和 `/api/v1/cloud-instance`。
3. 用户登录；所有 token 先仅放登录草稿内存。
4. 若返回多个组织，展示组织选择页并调用服务端组织选择接口。`organization_selection` purpose/type 的 token 只能用于这一步，不能调用受保护业务 API、不能 refresh、不能写入 credential vault；最终 access/refresh token 必须是选定组织后重新签发的正确类型。
5. 调用 `getMe`，确认成员用户、组织、云实例、origin 和 API base path；服务端仍以有效 session 和权威 membership 决定 organization，绝不信任客户端 profile 元数据授权。
6. 检测逻辑重复账号：重复则更新原配置档 token，不创建副本。
7. 所有核对通过后，才按 lifecycle journal 创建配置档、数据库和版本化 SecureStore credential；登录草稿在取消、超时、切后台或进程退出时清空。

登录失败、取消或服务器身份不符时，不得写入配置档清单或覆盖当前会话。

### 3.7 桌面配对

当前桌面二维码不承担认证，只能作为后续配对入口的基础。正式版先维护受审计的部署注册表：

```text
deploymentId + canonicalApiBaseUrl + pairingWebOrigin
+ expectedCloudInstanceId + displayName + status
```

未在注册表中的二维码不能进入正式登录流程；`cloudInstanceId` 自声明本身不是信任锚。协议：

部署注册表必须随 app 签入或由 app 内置根公钥验证版本化远端签名，并支持撤销；绝不能从二维码指向的云以 trust-on-first-use 方式下载后就相信该云自己的条目。

- 桌面端由已登录服务端创建 5–10 分钟有效、单次使用的配对会话。
- 二维码只含 HTTPS/deep-link、放在 URL fragment 的不可猜单次 code、云实例提示和协议版本；code 由手机本地解析后仅通过 HTTPS POST body 交换，不进入 query/path/cookie/referrer。
- 手机交换 code 后只获得经注册表核对的部署元数据；交换前不返回邮箱或组织候选，用户仍需在手机完成一次登录。
- code 过期、已使用、origin 不匹配或云实例不符时立即拒绝。
- 不在二维码中传密码、长期 token、API Key 或云密钥。
- 若实施 S7，首选经过域名验证且 host/path 精确限制的 Android App Links；届时必须确定稳定第一方 HTTPS pairing 域名、最终 signer 和部署责任，裸 IP 不可作为 verified link。它不阻塞 S6 手工 HTTPS 添加；iOS 未实现时不得宣称 Universal Link 已绿。
- 自定义 scheme 只作受限兼容入口，精确限制 host/path、要求再次确认且不能自动激活账号；移除宽泛 `yiyu:` intent filter。
- 配对成功默认只添加 profile，不自动切走当前账号；切换仍必须走协调器。
- 手工添加 HTTPS 地址保留为故障兜底。

如后续确需“电脑授权手机直接登录”，应另立威胁模型、设备确认、撤销、审计和 token audience 方案，不能复用当前桌面长期 token。

## 4. 交互规格

### 4.1 入口与信息结构

- 在 `mobile/app/(tabs)/profile.tsx` 的头像/组织区域加入 48–56dp 工作空间 chip：`益语智库 ▾`。
- 替换当前语义不符的 36×36 搜索图标；设置页保留“账号与工作空间”辅助入口。
- 点击打开底部抽屉“切换工作空间”。
- 当前账号置顶、蓝色勾选；每行展示工作空间、用户提示、云别名和同步状态，不直接展示 IP。
- 每行至少 72dp，所有可点击区域至少 48×48dp。
- 底部固定“添加工作空间”和“管理账号”。

### 4.2 一键规则

| 条件 | 行为 |
| --- | --- |
| 已验证目标、绑定未变、缓存健康 | 点击目标后本地提交并显示缓存；联网验证前只读并显示“正在验证” |
| 当前账号有普通 pending、无在途非幂等 mutation | 直接切换；pending 留在原 profile，切回或其下次激活时同步 |
| 当前账号有活动录音/迁移/不确定非幂等 mutation | 阻止；先保存录音、完成迁移或排空/确认 mutation |
| 当前账号有冲突、冻结或完整性异常 | 阻止，跳转系统健康页 |
| 目标 token 过期 | 打开预填账号的重新认证页；取消则保持原账号 |
| 目标已验证、有健康本地缓存但离线 | 允许切换为离线可用状态；可离线的本地更改只进入目标自己的 pending，必须联网的动作禁用 |
| 目标从未初始化且离线 | 阻止并说明需联网一次 |
| 提交前 503、超时、初始化失败 | 保持原账号，提示“切换失败，仍在原工作空间” |
| 提交后同步/提醒启动失败 | 保持目标账号进入 degraded，向前恢复；不得暗中翻回原账号 |
| 快速连点、返回、切后台 | 单一事务；重复操作不启动第二次切换 |

第一版允许普通 pending 留在非活动 profile，无需同时后台同步所有账号；非活动队列在该 profile 下次激活时继续。只有无法通过幂等协议判定结果的在途 mutation 才阻止切换。

### 4.3 无障碍与隐私

- 所有入口、账号行和危险操作添加 `accessibilityRole`、`accessibilityLabel`、`accessibilityHint`、稳定 `testID`，并按状态提供 `selected/disabled/busy/expanded`；状态图标并入账号行标签，避免重复焦点。
- Modal 打开后隔离背景焦点，关闭后焦点回入口；状态提示用 `accessibilityLiveRegion`，标题使用 heading。TalkBack 切换后聚焦新工作空间标题，提交前失败后恢复原选中行。
- 支持 200% 字号和小屏：底部抽屉可滚动，空间不足时升级全屏页，固定操作不得遮挡账号或错误动作。
- 正文/关键控件对比度至少 4.5:1；状态不能只靠颜色，并尊重减少动态效果。
- 默认锁屏提醒使用通用文案，不暴露任务正文；用户主动开启后才展示详细标题。
- 删除配置档、退出所有账号和清除本地数据使用独立危险操作，不能与普通切换混在一起。

## 5. 安全威胁模型与门禁

| 威胁 | 控制 |
| --- | --- |
| A 云或 A 组织 token 被发往 B | 不可变 ApiClient；profile/credential generation 精确取值；origin + API base path 边界匹配；探测永不带认证；服务端验证 issuer/audience/cloud/org/session 与权威 membership |
| HTTP 中间人替换服务端 | release 强制 HTTPS；移除全局 cleartext/ATS 放行；证书错误不可绕过 |
| 恶意二维码诱导登录假云 | 受审计部署注册表、verified link、短时效单次 code、云实例绑定和用户确认 |
| 切换后旧响应覆盖新状态 | 首版切换先全静默并以 profile key 卸载旧 UI；S8a 后由捕获 runtime + profile DB writer epoch 决定持久化目标 |
| token 刷新并发/崩溃导致会话失效 | profile single-flight、版本化 credential blob、registry CAS；服务端有 canonical replay 则恢复，否则明确 reauth 且不重放 |
| 旧数据迁移丢 pending ops | Online Backup、内容 digest、权威文件 manifest、只向前 journal、旧库只读保留 |
| 文件路径注入 | 只使用本地随机 UUID 生成路径；不使用云/组织/邮箱字符串 |
| Android 备份泄露本地敏感数据 | release 默认关闭备份，或用精确 data-extraction 规则排除 DB/token/录音 |
| 日志和诊断包泄露 | 统一脱敏；禁止 token、密码、完整邮箱、响应正文和绝对录音路径 |
| 配置档删除造成离线数据丢失 | tombstone→quarantine→purge；阻止新 writer claim、排空旧 claim、展示本地数据摘要并可恢复 |
| 组织沙箱被绕过 | 每次登录/刷新核对 cloud + organization + member；服务端不信 profile 元数据；AI 调用只使用目标组织自己的配置 |
| 服务端成功、响应丢失导致重复副作用 | 端点级 `Idempotency-Key`/`clientOpId` 契约、请求 hash、事务内结果记录、unknown outcome 查询恢复 |
| 同源错误路径或重定向泄露 token | API base path 段边界校验；认证请求拒绝 30x；覆盖编码斜杠、跨主机和 HTTPS→HTTP 测试 |

## 6. 依赖图与并行策略

```text
S0 基线、契约与技术验证
  -> S0-E 匿名探针/HTTPS/重定向紧急安全修复
  -> S1 profile registry、credential generation、BootGate shadow
       -> S2 不可变 API + 组织选择 + 端点能力矩阵
            -> S3 ProfileRuntime 兼容门面 + 全局 quiesce
                 -> S4 每 profile 存储 + legacy staging 迁移
                      -> S5 前台静默切换协调器
                           -> S6 手工添加与切换 UI（内部 flag）
                                -> S8a BackgroundTask、通知与诊断隔离
S8a 全绿 -> 默认开启切换
S6 稳定后 -> S8b 删除/恢复；签名/域名/相机就绪后 -> S7 受信配对
S0–S6 + S8a -> S9 对抗测试、双云真机与 APK 发布
```

S1 的 registry/BootGate 可与服务端认证审计并行；正式迁移必须等 S2 关键自动重试端点有安全能力分类、S3 全局静默全绿。S5/S6 可以形成仅供内部 cohort 的“前台同步版”，但旧后台任务保持禁用且不得对外宣称完整发布；默认开放必须等 S8a。S7 和 S8b 不阻塞核心切换首发。每个步骤对应一个可独立评审的小 PR；cutover 后数据只向前迁移。

## 7. 分阶段实施任务

### S0：基线、契约与技术验证

目标：先把所有后续依赖的事实变成可执行契约；本阶段不切用户数据，也不开放 UI。

主要文件：

- `mobile/package.json`
- `mobile/package-lock.json`（移动包自己的权威锁文件；不得误删桌面根项目锁文件）
- `mobile/app.json`
- `mobile/android/app/build.gradle`
- `mobile/android/app/src/main/AndroidManifest.xml`
- 新增 `mobile/scripts/verify-android-static.sh`
- 新增 `mobile/scripts/verify-android-device.sh`
- 新增 `mobile/docs/android-rc-blocker-checklist.md`
- 新增 `mobile/docs/mobile-blocker-ledger.md`
- 新增 `mobile/docs/mobile-cloud-contract.md`
- 新增 `mobile/docs/android-signing-identity.md`（只记证书摘要/决策，不记私钥）

任务：

1. 固化 Node/JDK/Android SDK/Expo 版本和 `npm ci` 流程，解决当前 `expo/tsconfig.base` 缺失。当前依赖混用 SDK 55 canary 与普通包，先用锁文件复现并执行 `expo install --check`；稳定版对齐另做依赖 PR，不与多账号业务重构混交。保存环境摘要和自动发现的测试结果。
2. 先做 S0-E 紧急安全修复：任意地址/cloud probe 永不带当前 Authorization；release 只允许 HTTPS；认证请求拒绝或逐跳校验重定向。当前单账号版的 auth failure 必须比对请求开始时捕获的 server binding 与 credential/session epoch，迟到失败不得清理后来登录的会话；S2 再把它升级为精确的 profile/generation 路由。该修复可独立发布，不等切换 UI。
3. 复用已有 `/api/v1/cloud-instance`，固定当前身份契约为 cloud instance + organization + member user + canonical API binding。审计 JWT 的 issuer/audience/type/session/org 校验，并建立可执行管理命令/runbook：独立 fork/clone 轮换 cloud ID、signing secret/session epoch 并撤销旧 refresh；原地灾备恢复保留逻辑 cloud ID 但递增 session/deployment epoch、失效所有旧 token 并要求重登。不得为本项目新建 tenant。
4. 建立端点能力矩阵：`idempotent`、`outcome_queryable`、`non_idempotent`。优先盘点 refresh、task create/update/delete/complete、附件/录音/文本导入及所有 pending/background 自动重试路径，记录 clientOpId、request hash、发送后响应丢失的处理和事务边界；未覆盖的前台 mutation 可以标 non-idempotent，但在途时必须阻止切换且不得自动重试。
5. 按 [Expo SQLite v55 官方 Online Backup API](https://docs.expo.dev/versions/v55.0.0/sdk/sqlite/) 在项目实际依赖和目标 Android 真机上验证 `backupDatabaseAsync`、`useNewConnection: true`、`finally closeAsync()` 和 query-only 行为：非空 WAL、活动 reader、低空间、强杀恢复、完整性与外键检查；专门证明 legacy/prepareTarget accessor 打开阶段与初始化逻辑都不改写源 DB/WAL/SHM。若打开阶段无法保证不碰原件/sidecar，验证并固定失败分支：BootGate + writer 排空，DB/WAL/SHM 稳定双哈希后作字节级 staging 快照，仅打开 staging 副本，再用 Online Backup 生成规范目标。持久 `journal_mode/synchronous` 只能在独占初始化 gate 下、SQL schema/data 事务之外设置和校验；通过后固定算法和三类连接策略。
6. 做 headless 生命周期 spike：自定义 entry 全局定义最小 task 和进程级 `BootstrapCoordinator`；UI BootGate 与无 React view 的后台 handler 各自 await 同一 readyPromise/capability，证明业务 DB 在 ready 前 fail-closed。记录旧 BackgroundFetch 注销/迁移到 `expo-background-task` 的路径；Expo Go 不作为后台证据。
7. 统一应用版本来源和两种 Android 版本语义。用户指定的 `0.28.1` 是展示用 `versionName`；另设单调整数 `versionCode`，候选包必须高于实际发布基线/将被覆盖包。当前 dirty 根 `package.json` 为 0.28.4、手机还混用 1.0.0/1.0.4，因此先记录“0.28.1 为目标 versionName、dirty 0.28.4 不被本计划覆盖”，再由独立集成分支消除冲突。
8. 采集“当前手机已安装包、历史基线 APK、拟发布 APK”三者 applicationId、versionName、versionCode 和签名证书 SHA-256，形成签名/升级决策表。本次发布只能选择“相同 applicationId + 同一 signer”或“相同 applicationId + Android 可验证 signing lineage”，并保证候选 versionCode 单调增加；未证明兼容前不得承诺覆盖安装，也不得卸载手机旧包。
9. 静态门禁负责干净构建 release、ZIP/bundle freshness、zipalign、签名 allowlist、applicationId/versionName/versionCode、non-debuggable、合并 manifest 的 cleartext/backup/exported/network config 和 SHA-256；它不得因无手机失败。无论是否实施 S7，都必须删除未使用的宽泛 `yiyu:` exported scheme，或把仍需保留的 scheme 精确限制 host/path 且在处理任何状态前执行统一验证。只有实施 S7 时才加入 verified App Link/assetlinks 门禁；未实施时断言不存在 pairing App Link。
10. 真机门禁单独负责授权设备、`adb install -r`、启动、versionName/versionCode/证书/数据保留、logcat crash/ANR。`INSTALL_FAILED_UPDATE_INCOMPATIBLE` 与 `INSTALL_FAILED_VERSION_DOWNGRADE` 都是硬失败，不能用卸载绕过。
11. 做测试框架兼容性 spike：状态机沿用 Node；组件使用兼容当前 Expo 的 Jest Expo + RNTL；固定 `npm run verify:android:e2e` 包装入口。Maestro 负责驱动/内容断言，状态机强杀用 Node/property tests，性能由 app 内 monotonic 埋点记录原始样本；都要有机器可判定退出码和 JUnit/TAP。
12. 在目标 React Native/Android 验证认证请求 `redirect: manual` 的真实行为；若运行时仍会先跟随 30x，S2 必须改用可拦截重定向的原生 HTTP client，不能仅在响应后检查最终 URL。
13. S7 若进入排期，再确定第一方 HTTPS pairing 域名、最终 signer、assetlinks 和相机依赖；它们不阻塞手工 HTTPS 添加与核心切换。

验证：

```bash
cd mobile
npm ci
npm run test:core
npm run check:no-direct-task-api-writes
npm run verify:android:static
# 有授权真机时再运行
npm run verify:android:device
npm run verify:android:e2e
```

回滚：恢复依赖与构建配置即可；不触及用户数据。

退出标准：干净环境可重复安装依赖；匿名 probe/HTTPS 热修全绿；cloud/org/member、refresh、关键 mutation 能力矩阵、备份、headless bootstrap、签名和测试框架均有唯一记录结论；静态与设备门禁能分别报告，不得以“脚本存在”代替验证成功。

### S1：配置档注册表、生命周期 journal 与测试夹具

入口门：S0 已确认 `/api/v1/cloud-instance`、organization/member 身份契约和 credential generation 方案；S0-E 安全热修已通过。

目标：建立多账号的设备级事实来源和跨介质恢复骨架，但暂不改变业务数据库或 token 读取路径。

新增文件：

- `mobile/lib/account-profile-core.ts`
- `mobile/lib/account-profile-store.ts`
- `mobile/lib/profile-registry-db.ts`
- `mobile/lib/account-profile-migration.ts`
- `mobile/lib/profile-lifecycle-journal.ts`
- `mobile/lib/account-profile-core.test.mjs`
- `mobile/lib/account-profile-migration.test.mjs`

修改文件：

- `mobile/lib/storage.ts`
- `mobile/lib/account-scope.ts`
- `mobile/lib/auth-context.tsx`

任务：

1. 实现 profile schema、随机 ID、`cloudInstanceId + organizationId + memberUserId` 逻辑唯一键、origin + API base 规范化、binding revision 和版本迁移；same cloud ID/different binding 进入显式冲突态。
2. registry DB 保存 profile、活动指针、activation revision、credential generation 指针和 switch/migration/lifecycle journal；所有指针更新使用 expected revision CAS。本阶段只预留后台协议版本/兼容位，不在 registry 镜像 writer lease；profile DB 的物理 writer claim 字段到 S4 staging、并在 S8a 启用。
3. 建立 `creating -> db_ready -> token_stored -> identity_reverified -> ready` 创建状态机和故障注入，不开放删除入口；S8b 再增加 tombstone/quarantine/restore/purge。
4. account scope 固定为 cloud + organization + member；缺稳定身份、身份改变或 SecureStore key 失效时进入 `unverified/reauth_required`，禁止云写且绝不回退到全局旧 token。
5. 增加旧单账号识别和 dry-run migration journal，仅盘点 DB、WAL/SHM、文件、AsyncStorage、SecureStore 与 pending，不移动或删除任何数据。
6. 启动恢复扫描 orphan profile DB、credential generation 和半创建状态；恢复动作可重复执行。
7. 增加自定义 entry/bootstrap sentinel、进程级 `BootstrapCoordinator` 与 UI `BootGate`；UI 和 headless 分别 await coordinator，auth context 引入显式状态但保持旧单账号 UI 不变。Web 构建不得把长期 refresh token 落入普通 localStorage。
8. 建立对抗夹具：两云相同 org/user/task/client ID、同 origin 不同 org、同 cloud ID 不同 origin、profile identity 变化。

测试：完整唯一键、身份冲突、非法 URL/base path、key/path 安全、credential generation CAS、registry pointer/journal 原子提交、创建每一步强杀、无 React view 的后台 bootstrap 与 UI BootGate 抢跑、orphan 恢复、迁移 dry-run 重复执行、旧数据零修改。

回滚：新注册表可被旧运行路径忽略；不得删除旧 key/DB，也不得把新 registry 标成正式事实源。

退出标准：不改变现有 UI/运行路径即可稳定表示多个互不碰撞的 profile；所有 lifecycle/journal 状态都有确定恢复动作，S0 夹具全部通过。

### S2：不可变 API、认证、HTTPS 与服务端幂等契约

入口门：S1 registry/credential generation 已稳定；S0 关键自动重试路径的 mutation/refresh 能力矩阵无未知项。

目标：先关闭客户端跨云/跨组织误发，并让所有会自动重试的关键写路径在“成功但响应丢失”时有安全去向；不要求一次改完所有前台 mutation。

新增文件：

- `mobile/lib/api-client.ts`
- `mobile/lib/cloud-identity.ts`
- `mobile/lib/auth-flow.ts`
- `mobile/lib/credential-vault.ts`
- `mobile/lib/api-client.test.mjs`
- `mobile/lib/auth-flow.test.mjs`

修改文件：

- `mobile/lib/api.ts`
- `mobile/lib/base-url.ts`
- `mobile/lib/auth-context.tsx`
- `mobile/app/login.tsx`
- 同步、pending、上传、录音等长异步边界；普通 screen 暂经兼容 facade
- `cloud_backend/app/main.py`
- `cloud_backend/app/models.py` 或等价 migration/model 文件
- 服务端 refresh、任务、附件、录音、转写、智能输入与组织授权测试

任务：

1. 将 `api.ts` 拆为兼容 facade 和 profile-bound client；每次初始请求、401 刷新和重试固定完整 audience/runtime 快照。
2. Authorization 同时校验 origin、API base path 段边界和精确 credential generation；认证请求拒绝所有 30x。新增同源错误路径、编码斜杠、跨主机、HTTPS→HTTP、循环重定向测试。
3. 拆出完全无认证的 cloud probe；冷启动/网络恢复后所有认证请求先等待同一 profile-bound verification barrier 校验 deployment/cloud binding，删除“用当前 token 探测任意目标 URL”的路径。S0-E 已热修的 guard 在此收编为 profile-bound 实现。
4. 支持组织选择；`getMe` 和 refresh 后均复核 cloud/org/member。access/refresh token 与服务端 session 必须绑定并验证 deployment/cloud issuer、audience、organization、member、token type/purpose、session/deployment epoch 和 active session，并与权威 DB membership 比对。受保护 API 只接受 `typ=access`，组织选择 API 只接受 `typ=organization_selection`；selection token 不能 refresh、不能进入 profile credential vault，只能存在于短命登录草稿。组织成员迁移、session 撤销、独立 clone 或原地恢复 epoch 变化后旧 token 失效。不能只验签再按 `sub` 查用户；跨部署共用 secret、跨组织请求均返回 401/403/404 且零副作用。
5. Credential vault 使用版本化单 blob、读回校验和 registry CAS；刷新先做 profile single-flight。优先服务端事务化 rotation + `refreshAttemptId` canonical replay；若该服务端改造未落地，唯一可接受的首版降级是“发送结果不确定 -> 该 profile reauth_required、永不自动重放”，并用故障注入证明不会串档或循环刷新。S8a 再增加跨 headless runtime 的 profile DB refresh claim。
6. 认证响应加 `Cache-Control: private, no-store` 和适当 `Vary`；敏感客户端 GET 不走共享缓存，错误/日志不回显 token、响应正文或账号 PII。
7. 首批覆盖会自动重试、后台执行或有多步副作用的路径：task create/update/delete/complete、附件/录音/文本导入、`transcribe-to-document` 和所有 pending queue 写。可幂等端点新增按 `organizationId + memberUserId + endpoint + clientOpId` 隔离的事务内 ledger，保存 canonical request hash 和结果引用；同 key 不同 body 返回 409。现有 task create 的可选 `payload.id` 仅是“同 ID/同 creator 直接返回”的兼容短路，没有 header、request hash，且手机尚未发送该 ID，不能视作正式 `Idempotency-Key`；资源 ID 与 clientOpId 分离，服务端 `tasks.id` 的全局主键也不得承担跨组织幂等命名空间。现有 update mutation session/order 只是顺序水位，不是结果账本。delete/complete 在未补 ledger/query 契约前只能 `outcome_unknown/needs_attention`，禁止盲重发。
8. 对对象存储等外部副作用使用 staged upload 或稳定 object key；不能把对象存储和 SQLite/Postgres 伪装成一个事务。仅当前队列实际触达的 authoritative 文件是本阶段门禁。
9. 未覆盖的前台端点显式标 `non_idempotent`：不自动重试，调用期间登记 profile-bound inflight，协调器必须等其完成或阻止切换。普通未发送 pending 不阻止。首发把 smart-input/task-draft 归入此类：响应不确定时保留本地输入并进入 `needs_attention`，只有用户明确再次发起才允许新的 provider 调用，不宣称能恢复丢失的原响应。
10. 登出/撤销 session 绑定 profile/runtime/credential generation；登录草稿取消或切后台即清理，迟到登出不能清除另一 profile。

测试：跨 origin/base path 永不附 token；同 origin 不同 org 交错请求；跨 deployment 共用 secret 仍拒绝；selection token 调 protected API、access token 调 selection API、selection token refresh 全部拒绝；revoked session、组织成员迁移、独立 clone 和原地恢复 epoch 变化后旧 token 失效；refresh 在请求前/服务端轮换后响应前/SecureStore 前/CAS 前后逐点强杀，分别证明 canonical replay 或 reauth fallback；组织选择；身份改变；关键 queued mutation 与 `transcribe-to-document` 在服务端成功但响应丢失；同云不同组织故意复用 payload.id/clientOpId 仍无越权或信息泄露；同 key/different body 409；smart-input 不确定结果进入 needs_attention 且不重复 provider 调用；non-idempotent inflight 阻止切换；跨组织任务、附件和组织 AI 配置零副作用；错误/缓存/日志脱敏。

验证命令至少包括手机测试、云端针对性 pytest、`npm run cloud:test` 和 `npm run audit:sandbox`（若脚本尚无则在本 PR 建立）；只跑手机测试不算通过。

回滚：切换 credential generation 前可回 legacy facade；切换后只能向前修复，绝不恢复可变全局 origin 或旧全局 token。

退出标准：抓包只记录 `{profileId, tokenFingerprint, host, path}`，证明 token 与 profile/org/base 零错配；refresh 强杀后要么恢复同一结果、要么精确 reauth；所有自动重试 mutation 都有幂等/查询/unknown 去向，其他 inflight 能可靠阻止切换。

### S3：ProfileRuntime 兼容门面与全局静默

入口门：S2 身份、refresh 安全降级和关键 mutation 能力矩阵全绿。

目标：用最小改造建立所有迁移和前台切换依赖的不可变运行上下文和可证明静默；本阶段不执行 legacy cutover，也不恢复 headless 写入。

新增文件：

- `mobile/lib/runtime-context.ts`
- `mobile/lib/active-runtime.ts`
- `mobile/lib/runtime-quiesce.ts`
- `mobile/lib/inflight-operation-registry.ts`
- 对应状态机测试

修改范围：

- `mobile/lib/runtime.ts`
- `mobile/lib/sync-engine.ts`
- `mobile/lib/local-db.ts`
- 全局 store、后台 TaskManager、录音/附件/智能输入入口

任务：

1. `ProfileRuntime` 不可变绑定 profile、ApiClient、DB store、runtimeInstanceId 和 activationRevision；`captureActiveRuntime()` 是唯一活动入口。
2. `api.ts`/`local-db.ts` 作为兼容 facade：函数调用开始时捕获一次 runtime。同步、pending、上传、录音、附件、提醒等跨 await 的长操作改为显式接收捕获 runtime；禁止它们中途重读全局 client/DB/token/path。
3. 根业务树按 `profileId` key；只读请求可 abort，所有异步 UI 发布检查 activation revision。全局 auth failure、登出和 refresh 回调按 profile/generation 路由。
4. 实现全局 quiesce gate：所有长操作在第一次 await/副作用前同步 `beginOperation(runtime, kind)`，原子完成 gate/generation 校验与 inflight 登记，`finally` 释放。切换先关闭 gate、递增 generation，再等待 inflight registry、同步 promise 和 DB/file writer 归零；超时返回阻塞，不强关句柄、不提交指针。
5. 本阶段先固定 pending 逻辑策略、adapter 和故障测试，不改写 legacy `yiyu_local.db` 的物理 schema；S4 只在 staging profile DB 中落地 `queued | claimed | outcome_unknown | needs_attention` 及 `ownerId/ownerBootId/claimExpiresAt/writerEpoch/attempt/idempotencyKey/requestHash/dispatchStartedAt/nextAttemptAt`。每次尝试必须在首个网络字节发出前，于同一 profile DB 事务内先持久 attempt/key/hash/`dispatchStartedAt` 这个“可能已发送 fence”并提交；S8a 前事务校验独占前台 runtime/revision，S8a 后必须改为 `(ownerId, ownerBootId, writerEpoch)` CAS。只有 `dispatchStartedAt IS NULL`、claim 已失效且新 owner 以更高 epoch CAS 接管后才能回 `queued`；fence 后无论是“尚未发首字节”还是“已发出但响应丢失”就强杀，幂等请求都只能复用原 key/hash，非幂等一律进入 `outcome_unknown`。folding 只能合并 `queued`，不得删除或重写 claimed/outcome_unknown/needs_attention。
6. 智能输入、录音、附件在 401/403 或不确定响应时保留源文件和 pending op；可重建 cache 可清除重拉。
7. profile 模式 feature flag 打开前通过 `getRegisteredTasksAsync()` 按已知 name/type 注销并验证旧 BackgroundFetch 已消失；不能以同名 task 已注册推断类型正确。自定义 headless handler 在 S8a 前只 bootstrap、识别 profile 模式并安全退出，不调用全局 `performSync()`。

测试：同一 runtime 快速重入、A 只读响应迟到、profile-bound 401、gate 检查/operation 登记/第一次 await 的全部交错、fence 提交后但首字节发出前强杀、首字节发出后但响应前强杀、死 claim 与活 headless claim、non-idempotent inflight、hung promise、quiesce 超时恢复、quiesce 期间无新 DB/file op、401/403 保留音频、旧后台任务冷启动安全退出。

回滚：本阶段不切 active pointer 或移动数据，可恢复旧 facade；S0-E 网络安全修复和 BootGate 不回退。

退出标准：任何操作都能回答“属于哪个 runtime、哪个 DB、能否影响当前 UI”；全局 quiesce 在故障注入下可靠，后台任务已 fail-closed，S4 才获准执行数据快照。

### S4：Profile 存储管理器、dry-run 与 legacy 正式迁移

入口门：S3 ProfileRuntime/quiesce 全绿且旧后台任务 fail-closed；S0 已真机证明 Online Backup；S2 已在线确认 legacy 的 cloud/org/member 身份。

目标：把单库、文件、缓存和队列安全迁到 profile 边界，并在不可逆提交后只向前恢复。

新增文件：

- `mobile/lib/profile-database-manager.ts`
- `mobile/lib/profile-data-migration.ts`
- `mobile/lib/profile-storage-paths.ts`
- `mobile/lib/profile-file-manifest.ts`
- 对应迁移/恢复/故障注入测试

修改范围：

- `mobile/lib/local-db.ts`
- `mobile/lib/cache.ts`
- `mobile/lib/smart-input-queue.ts`
- 录音、附件、客户情报、当前焦点、任务看板和所有 AsyncStorage side store

任务：

1. 自定义 entry 同步安装 bootstrap sentinel、进程级 `BootstrapCoordinator` 和最小 task definition；UI `BootGate` 与后台回调各自 await coordinator，前者不作为 headless 依赖。迁移期间只有绕过通用初始化器的 `openLegacySourceForBackup()` 可使用 `{ useNewConnection: true }`、立即 `query_only=ON`、并在 `finally closeAsync()`；若 S0 证明打开阶段会改变 legacy 原件或 sidecar，则它只能打开 BootGate + writer 排空后经稳定双哈希确认的 DB/WAL/SHM staging 字节快照，不得打开 `yiyu_local.db` 原件。业务 `getDb()`/`initDatabase()`/`prepareDatabaseForAccountScope()` 在 coordinator capability ready 前 fail closed。首个源数据动作只能是生成并校验未升级 staging snapshot，S0/S4 要比较源 DB/WAL/SHM 的双哈希、大小与 mtime，排除打开或初始化器改写。
2. 先盘点所有 side store，标注 authoritative、rebuildable、secret、profile-scoped 或 device-global；未经分类的 key/file 阻止 cutover。
3. 数据库工厂必须接收 profile；兼容 `local-db.ts` 从捕获的 ProfileRuntime 取得 store，默认 DB 只作 legacy source。registry 损坏时可扫描 profile DB/manifest 形成恢复候选，但不能猜 active profile。
4. 把“暂停并保留”“tombstone 某 profile”“退出全部账号”拆成不同 API；切换和迁移路径禁止调用 `clearAllData()`。
5. 设置 migration-exclusive 状态，注销旧后台任务，并用 S3 quiesce 证明录音/附件/同步、inflight 和 DB/file writer 排空；空间门禁固定计算 DB + WAL/SHM + staging + authoritative 文件临时副本 + 转换开销 + 安全余量，并在提交前再次校验。
6. 使用已验证的 `backupDatabaseAsync` 生成未升级 staging DB；先证明“原 schema source -> snapshot”逻辑等价，再仅在 staging 上执行“snapshot -> 新 schema”受控转换并写版本化 manifest。校验完整性、外键、schema/user_version、主键集合和版本化 canonical digest；digest 固定 JSON 键序、数值/null、UTF-8、排序/排序规则和文件哈希。
7. 仅对 authoritative 文件执行逐文件 journal，并重写 DB、pending payload、smart-input JSON、legacy upload op 的路径；归属不明文件进入只读 recovery quarantine。可重建内容不迁移，按 profile 重建。
8. staging profile DB 在本阶段才增加 pending 状态及 `ownerId/ownerBootId/claimExpiresAt/writerEpoch/attempt/idempotencyKey/requestHash/dispatchStartedAt/nextAttemptAt`，并建立尚未启用的单行 `profile_writer_state(acceptWrites, boundActivationRevision, writerEpoch, ownerId, ownerBootId, claimExpiresAt)`；S8a 前只有前台 quiesce writer，不得假装多 owner claim 协议已生效，但前台发送仍必须在专属 runtime/revision 事务中预先提交可能已发送 fence；S8a 启用后同一 fence 事务必须再校验 owner+boot+epoch CAS。迁移完整性核对键、顺序、clientOpId、payload hash、retry/freeze/error、unknown outcome 和文件引用。死 claim 只按 S3 的 epoch/CAS 规则恢复；保留录音、缓存、离线音频及其因果顺序。
9. 先 dry-run 输出非秘密 manifest/digest，再显式 cutover；registry_committed 前恢复 legacy，之后只向前完成新 profile，旧库只读保留至少一个发布周期。
10. 新 profile 产生数据后，feature flag 只能隐藏切换 UI并固定当前 profile，不能让代码重新写 legacy 单库。长期升级建立在 Auth/runtime/TaskManager 前运行的 startup schema gate；S8a 前用前台 quiesce + profile-exclusive migration gate，S8a 后再用同一 profile DB 的 writer epoch/claim 排他。active profile 冷启动和 inactive profile 激活都先生成升级前快照，并执行 `snapshot_ready -> schema_expanded -> data_backfilled -> verified -> contract_pending -> complete` journal。migration ID/checksum 不可变，失败进入只读恢复态且不启动旧 schema runtime；inactive profile 必须在活动指针提交前完成，schema expand/contract 至少跨一个发布周期。

测试：旧 schema 0–7、legacy bootstrap 前后每一点强杀、业务组件/TaskManager 抢先初始化被拒绝、非空 WAL、活动 reader、低空间及提交前空间变化、SecureStore 失效、每个 journal 状态强杀、old/temp/final 文件组合、绝对路径重写、归属歧义、canonical digest 重复性、相同 ID 内容隔离、active/inactive profile 跨多 schema 版本与每个 schema journal 阶段强杀、迁移真量级数据、重复启动、registry commit 后向前恢复。

回滚：提交前恢复 legacy；提交后不允许 APK 降级或重开 legacy 写入，只能向前修复/导出。旧库是恢复证据，不是运行回滚通道。

退出标准：A、B 测试 profile 可保存重名数据；legacy 的 DB/文件/pending 全量 digest 对齐；任意强杀点都只有一个可写事实源。

### S5：原子切换协调器与崩溃恢复

入口门：S2–S4 全绿；兼容 facade 与所有长异步边界已 profile-bound；全局 quiesce 和 non-idempotent inflight 阻断全绿；旧后台任务保持禁用。

目标：把 RuntimeContext、活动指针、UI 发布和恢复作为一个有唯一提交点的状态机。

新增文件：

- `mobile/lib/account-switch-coordinator.ts`
- `mobile/lib/account-switch-journal.ts`
- `mobile/lib/account-switch-policy.ts`
- `mobile/lib/account-switch-coordinator.test.mjs`

修改范围：

- `mobile/lib/runtime.ts`
- `mobile/lib/sync-engine.ts`
- `mobile/lib/auth-context.tsx`
- `mobile/app/_layout.tsx`
- `mobile/lib/system-health.ts`

任务：

1. 实现第 3.4 节严格静默状态机、进程内 mutex、registry journal 和 revision CAS；本阶段不引入双 runtime drain 或跨库 writer lease。
2. preflight 读取活动录音、迁移/完整性、身份/credential、inflight mutation、目标缓存与绑定；普通未发送 pending 不阻止。quiesce 未在超时内归零就保持 source 并返回明确阻塞。
3. prepareTarget 只读、无 side effect；新/未验证/重绑 profile 在线验证后才提交，已验证热 profile 可本地提交后进入云验证只读态。
4. registry 事务原子提交 active pointer + activation revision + `pointer_committed`；提交前恢复 source，提交后只向前恢复 target。
5. 根路由在 staging/commit 使用受控过渡层，不跳登录页、不同时渲染两套 profile。热 target 在本轮云验证成功前只发布缓存且保持云写/同步/提醒冻结；验证或随后启动失败进入 target degraded/reauth_required。
6. 所有调用方只接收结构化结果：`switched_local_verifying`、`ready`、`recording_active`、`non_idempotent_inflight`、`reauth_required`、`blocked_integrity`、`source_preserved`、`target_degraded`。
7. Android 返回键和取消只在 precommit 阶段有效；pointer commit 后 UI 明确不可取消并等待 forward recovery。

测试：503、401、超时、DB 打不开、revision CAS 冲突、快速连点、A→B→A、返回/切后台、每个 journal 状态强杀、旧只读响应迟到、non-idempotent inflight、quiesce 超时、postcommit 启动失败；断言始终只有一个前台 writer，提交前总回 source、提交后总恢复 target。

回滚：feature flag 不开放 UI；一旦 pointer cutover 已发生，代码回滚仍须保留 registry/runtime 兼容层和 forward recovery。

退出标准：故障矩阵不存在混合态；提交点语义唯一；热 profile 的“缓存可见时间”和“云就绪时间”分开测量。

### S6：切换 UI 与添加账号

入口门：S5 协调器全绿；S0 已建立可运行的组件测试框架。入口 feature flag 默认关闭，直到 S8a 完成；内部 cohort 只能在明确“后台同步、通知点击与提醒调度全部关闭”的专用包中先验收 S6。

目标：提供清晰、快速、可访问的工作空间切换体验；删除 profile 不在本阶段开放。

新增文件：

- `mobile/components/AccountSwitcherSheet.tsx`
- `mobile/components/AccountLoginForm.tsx`
- `mobile/components/AccountSwitchStatus.tsx`
- `mobile/app/add-account.tsx`
- 对应 RNTL/状态机测试

修改范围：

- `mobile/app/(tabs)/profile.tsx`
- `mobile/components/SettingsAccount.tsx`
- `mobile/app/login.tsx`
- `mobile/app/_layout.tsx`
- `mobile/lib/theme.ts`

任务：

1. 工作空间 chip + 抽屉；从“我的”页计为两次动作（打开 chip、点目标），点击目标后不再确认。
2. 展示 selected、offline、verifying、syncing、reauth、degraded；同步时显示进度/可取消阶段，pointer commit 后禁用返回并标明正在完成。
3. 已验证热 profile 先显示缓存和“正在验证”，云写/同步仍冻结；新/重绑 profile 继续停留 source 等在线验证。
4. 添加账号使用 draft client；核对 deployment/cloud/org/member 和 API binding 后按 lifecycle journal 创建。成功默认只添加，不自动切换；用户可随后点击切换。
5. 账号行 48dp 触控、TalkBack 合并标签、Modal 焦点隔离/恢复、live region、heading、200% 字号/小屏全屏兜底、4.5:1 对比度、非纯颜色状态和减少动态效果。
6. 普通界面展示工作空间与云别名/规范化主机提示，不展示裸 IP、完整邮箱或敏感诊断字段。
7. 删除入口保持不可达，直到 S8b tombstone/quarantine/提醒清理全绿。

测试：抽屉、两次动作/目标无确认、verifying/ready/degraded、添加成功不自动切、503 precommit 保持 source、postcommit 向前恢复、重复账号、快速连点、Android 返回键、200% 字号、小屏、TalkBack 顺序/状态/焦点。

回滚：关闭入口 flag；仍以已迁移的当前 profile 运行，不能回 legacy 单库。

退出标准：RNTL/状态机全绿；性能用 S9 同一组样本测量：先做 10 次不计入的预热，再做 100 次已验证热 profile 往返，起点为目标行 `onPress`，终点为 pointer commit 后目标缓存首帧实际渲染，要求 p95 ≤ 300ms；云验证完成耗时另报且不混入该指标。错误状态都有明确恢复动作且不混档。

### S7：桌面到手机的受信配对

入口门：核心 S6/S8a 稳定后独立排期；最终 signer、稳定第一方 HTTPS pairing 域名、受审计 deployment registry、assetlinks 和相机依赖均已就绪。除非某个发布包明确纳入 S7，否则它不阻塞 S9 的核心切换发布。iOS 未实现时明确不在本期范围。

目标：安全导入云部署元数据，减少手输错误；二维码不传桌面会话。

主要文件：

- `src/shared/mobilePairingLink.ts`
- `src/renderer/App.tsx`
- `cloud_backend/app/main.py`
- `cloud_backend/app/models.py`
- `mobile/app.json` 与 Android intent filter/manifest
- 新增 `mobile/lib/mobile-pairing.ts`
- 新增扫码/深链页面、`expo-camera` 依赖与测试
- pairing 域名的 `/.well-known/assetlinks.json`

任务：

1. 服务端创建 5–10 分钟有效、单次使用 code；只保存 code hash、deployment、签发主体、过期/使用状态和审计字段，单事务消费、限速、通用错误，不存明文 code/长期 token。
2. 桌面仅在明确点击后显示二维码；URL 精确落在 verified host/path，code 只放在不会随 HTTP 请求发送的 URL fragment，由手机本地解析后通过 HTTPS POST body 交换，禁止 query/path/cookie。pairing 页面设置 `Referrer-Policy: no-referrer` 与 `Cache-Control: no-store`；未安装 app、App Link 未验证而回落浏览器时也不得向代理、referrer 或 analytics 泄露 fragment。二维码和交换前响应不含邮箱、组织候选、密码、长期 token、AI/TOS 密钥。
3. Android App Link 配 `autoVerify`、精确 host/path 和 release 证书 fingerprint；用系统验证命令证明 asset links 生效。自定义 scheme 若保留则同样精确，不允许宽泛 `yiyu:`。
4. 冷启动 link、前台 link、扫码统一进入一套验证器并按 code 本地去重，防止同一码处理两次。相机拒绝时提供手工 code/HTTPS 地址兜底。
5. code 交换必须同时匹配 deployment registry、pairing origin、API base 和 expected cloud instance；显示规范化主机名让用户确认。
6. 手机仍完成正常登录并核对 cloud/org/member；只添加 profile，不自动切换。手工 HTTPS 添加继续可用。
7. code/fragment 不进入 analytics、代理 access log、referrer、崩溃详情或普通错误日志；POST body 必须被网关/应用日志显式 redaction。

测试：assetlinks 验证、冷/热启动去重、扫码权限拒绝、篡改、重放、过期、未知 deployment、错 cloud/base/path、503、快速双击、未安装 app/未验证 App Link 浏览器回落、代理/referrer/analytics/POST 日志无 code、添加不切换、秘密扫描。

回滚：禁用 endpoint/入口不影响手工添加或已有 profile；服务器可立即撤销 deployment 状态。

退出标准：桌面二维码到手机添加页闭环成功；系统证明 verified App Link 生效；payload/服务端/手机日志均无秘密。

### S8a：后台、活动账号提醒、通知路由与诊断隔离

入口门：S5/S6 全绿；长异步链路已绑定不可变 `ProfileRuntime`；profile DB 内 writer epoch/claim 的事务 spike 已证明可行。S6 UI 仍默认关闭。

目标：关闭前台切换之外的 profile 泄漏边界，完成后才允许默认打开核心切换入口。

修改范围：

- `mobile/package.json`、移动端权威锁文件及必要 app/native 配置
- `mobile/lib/task-reminder-scheduler.ts`
- 自定义 entry、`expo-background-task`、TaskManager 和通知点击注册
- `mobile/lib/system-health.ts`
- profile 化诊断导出

任务：

1. 增加并锁定 `expo-background-task` 依赖，从已弃用的 `expo-background-fetch` 做显式升级迁移。覆盖安装首次启动必须枚举 `TaskManager.getRegisteredTasksAsync()`，按旧 task name/type 无条件注销并验证消失，再用版本化新名称注册 BackgroundTask，并核对新 task 的 `taskType/options`；不能仅凭同名 `isTaskRegisteredAsync()` 判断。任一步失败就保持后台关闭且不得开放 S6 flag。自定义 entry 只在全局定义最小 task；每次 headless 唤醒通过进程级 coordinator 独立 bootstrap registry，读取已提交 active pointer，再动态加载 profile-bound job。未 ready、身份不完整或 epoch 不一致时 fail-closed，不读取旧全局 URL/token/DB。
2. 第一版后台只处理已提交 active profile；非活动 profile 的 pending 保留到下次激活，且 headless 只允许 dispatch 能力矩阵标为 idempotent/outcome-queryable 的操作。后台读取 registry 的 active pointer/revision 后，`acquireWriter(ownerId, ownerBootId)` 在目标 profile DB 的 `BEGIN IMMEDIATE` 中验证 `acceptWrites/boundActivationRevision`、处理已释放/过期 claim、为不同 owner 递增 epoch并返回新 epoch；claim/renew/release/ack/业务写都以 owner+boot+epoch CAS。S8a 同时扩展切换协调器：registry `preparing` 关闭新 job admission，再在 source DB 的同一事务竞争中等待活 claim 后关闭写资格；提交前失败恢复 source，pointer commit 后仅为已验证 target 开启写资格和 admission。registry 不镜像 writer fence，也不尝试跨两个 SQLite 库建立伪原子事务。
3. 通知 identifier/payload 必须含 `profileId`。首发只调度活动 profile 的提醒：切换时先取消 source 提醒，再按 target 数据重建；点击通知必须通过协调器激活/确认对应 profile 后再导航。过期、删除或需重登的 profile 进入 reauth/health，绝不打开当前 profile 的同 ID 任务。
4. 系统健康页按 profile 展示 pending、outcome_unknown、最后同步、identity/auth、完整性、degraded 和 writer epoch/claim；全局摘要只展示数量。
5. 诊断按 profile 分槽并脱敏；不得含 token、完整邮箱、原始 pairing code、AI Key、绝对录音路径或响应正文。
6. 后台、前台同步、切换和提醒调度共用可审计的 ownership 规则；任何直接调用裸 `getDb()`、全局 `performSync()` 或动态全局 base/token 的路径都由静态守卫阻断。
7. 每次前台冷启动、恢复网络和切换完成都运行 profile-bound catch-up sync；它是 OS 未调度后台任务时的正确性恢复路径，后台任务只优化及时性。

测试：旧 APK 的 BackgroundFetch 覆盖升级到新 APK，枚举结果证明旧 type/name 消失且版本化新 task 的 type/options 正确；迁移中断时后台保持关闭。两个 headless/foreground writer 竞争、claim acquire/renew/release/expiry 的 owner+boot+epoch CAS、admission 关闭竞态、A→B→A 后旧响应和旧 epoch 写入被拒；相同 taskId 提醒隔离；通知先切档再导航；Doze、系统杀进程、设备重启和冷启动；inactive pending 不清除；前台 catch-up；诊断秘密扫描。验收语义仅为“当 OS 或测试触发 task 时，任务完成或安全失败且绝不串档”，不承诺最终必执行或准点 SLA。

回滚：关闭后台任务和通知深链；保留 profile-aware identifier、BootGate、不可变 runtime 和 writer epoch schema，不能恢复危险的全局 DB/client 直达。

退出标准：前台、后台、活动账号提醒、通知和诊断全部跨 profile 隔离；S6 feature flag 才可在集成分支默认开启。

### S8b：非活动账号提醒与配置档删除/恢复（后续增强）

入口门：S8a 稳定；产品已明确删除后是否允许免登录完整恢复。除非某个发布包明确纳入这些能力，否则 S8b 不阻塞 S9 核心切换发布。

目标：在不扩大核心首发风险面的前提下，增加非活动 profile 提醒和可证明的删除/恢复语义。

任务：

1. 非活动 profile 的提醒按 profile 独立调度、取消和点击路由；不得借机启动非活动 profile 的后台同步或写入。
2. 删除严格使用 `tombstoned -> quarantined -> delete_committed -> purge_pending -> purged`；恢复严格使用 `restore_requested -> credential_verified -> files_restored -> reminders_rebuilt -> ready`。
3. 先 tombstone 阻止新 claim 并证明全部 writer/per-op claim 排空，再取消该 profile 提醒、quarantine 文件/DB并提交删除；恢复窗口内保留加密 credential generation。
4. 从 `delete_committed` 以 revision CAS 二选一进入 restore 或 `purge_pending`；后者是不可逆提交点，进入后才允许删除 credential/quarantine。恢复时先复核 credential/cloud binding，再还原文件、重建提醒并标 ready。
5. 若产品选择“删除后必须重新登录”，删除完整撤销承诺并在 UI 明示；两种语义不得同时存在。不能删除当前或最后一个可用 profile。

测试：非活动提醒隔离；删除/恢复每个状态强杀；restore-vs-purge CAS 竞争且 `purge_pending` 后拒绝恢复；文件还原、credential 复核、提醒重建、删除重加；后台/切换/删除竞争。

回滚：关闭非活动提醒和删除 UI，但保留 tombstone、quarantine、journal 和恢复器；已进入 `purge_pending` 的操作只向前完成。

退出标准：删除、恢复和非活动提醒的每个崩溃点都有单一可恢复结果，无跨 profile 副作用。

### S9：对抗测试、双云真机与 APK 发布

入口门：S0–S6 与 S8a 全绿；签名兼容决策、两云 HTTPS deployment、非秘密测试身份和授权真机齐备。S7/S8b 仅在本次发布明确包含对应能力时成为入口门。

目标：用干净构建、真实覆盖安装和真实双云证据证明可交付。

自动化门禁：

1. TypeScript、runner 自动发现的全部 Node/RNTL/状态机/云端测试、任务写入守卫和 sandbox 审计通过，并保存 TAP/JUnit/pytest 证据。
2. 随机/属性测试覆盖 switch/migration/lifecycle/refresh journal 的每个中断点与重复执行。
3. `npm run verify:android:e2e` 必须在本次 release APK 和授权真机上退出 0，并保存 JUnit/TAP；底层可以是 Maestro 或 S0 证明等价的 runner，人工 ADB/截图仅作补充。
4. `verify:android:static` 干净构建并验证 bundle freshness、ZIP、zipalign、签名 allowlist、applicationId/versionName/versionCode、non-debuggable、合并 manifest、备份/cleartext 和 SHA-256；无条件拒绝未精确限制和统一验证的宽泛 exported custom scheme。仅发布包含 S7 时验证 App Link/assetlinks/精确 host/path；不包含 S7 时断言不存在 pairing App Link。
5. APK/日志/二维码/诊断秘密扫描无密码、token、API/TOS key、私钥、调试地址或敏感响应；签名“debug”字符串不作为唯一判据，以证书摘要 allowlist 为准。
6. `verify:android:device` 使用 `adb install -r` 覆盖，不卸载；核对安装前后 applicationId、证书、versionName/versionCode、数据和 logcat crash/ANR，并把签名不兼容或 versionCode 降级都判为硬失败。

双云真机矩阵：

1. 固定基线 APK SHA-256/applicationId/versionName/versionCode/证书/预置数据、手机型号/API 版本、两云 HTTPS origin/base/cloud/org/member 身份、每轮证据路径和 canary 清理办法。
2. 旧版非空 WAL 覆盖迁移，含任务、录音、附件、pending、outcome_unknown 与低空间/强杀；digest 全部对齐。
3. 益语智库↔星丛往返，检查任务、日历、咨询、客户、个人信息、附件与组织 AI；只记录非秘密 org/provider/model 标识，证明使用目标组织自己的配置。
4. 同 cloud/origin 不同 organization，以及两云相同 org/member/task/client ID，交错请求和切换至少 100 次；脱敏代理/服务端 request id 证明 token fingerprint 零错配。
5. 普通 pending 在线/离线均可留在 source 后切换；活动录音、迁移和 non-idempotent inflight 正确阻止。
6. create/update/delete/complete、refresh、附件、录音和 `transcribe-to-document` 在“服务端成功响应丢失”时按能力矩阵证明结果重放、查询恢复或进入不盲重试的 unknown；不得重复副作用。smart-input/task-draft 的不确定结果必须进入 `needs_attention` 并保留本地输入，不能自动重复 ASR/AI provider 调用，也不要求恢复已经丢失的原响应。
7. 新/重绑 target 的 503/超时/DNS/证书失败发生在 precommit 时 source 不变；热 target postcommit 启动失败保持 target degraded 并向前恢复。
8. target token 过期：未提交时取消保持 source；已提交热 profile 进入 target reauth，不显示 source 数据。
9. 每个 journal 状态强杀、切后台、锁屏、快速连点、Android 返回、两个 runtime、Doze、系统杀进程和设备重启后只有一个一致 active profile。
10. 两个 profile 通知冷启动；若发布包含 S7，再测桌面二维码冷/热启动、App Link verified/unverified、扫码拒绝权限和手工兜底；若包含 S8b，再测 profile 删除/重加和非活动提醒。
11. Wi-Fi、蜂窝、飞行模式、200% 字号、小屏和 TalkBack；热 profile 性能先预热 10 次，再以第 12 项同一组 100 次往返样本测量：从目标行 `onPress` 到 pointer commit 后目标缓存首帧，p95 ≤ 300ms；另报云验证完成耗时。
12. 连续往返 100 次作为正式性能和稳定性同一证据集，监控崩溃、ANR、内存、DB/文件句柄、writer claim、重复同步循环和服务端副作用；不允许挑选子集或以人工体感替代指标。

发布退出标准：

- 静态门禁、真机门禁和双云矩阵分别有可保存证据；缺设备不能伪装成产物失败，缺产物也不能伪装成设备阻塞。
- release APK 必须与已安装基线保持相同 applicationId，满足同 signer 或 Android 可验证 signing lineage，并使用高于发布/覆盖基线的 versionCode 后才可覆盖启动；若不满足，发布阻塞，不能通过卸载、并存新 applicationId 或手工复制私有沙箱绕过。
- 两轮完整真机矩阵一致；同事可从明确远端集成分支干净复现构建。
- 交付精确 APK 路径、versionName/versionCode、SHA-256 和非秘密签名摘要；任意场景无数据丢失、token 跨 profile、organization 越界或 UI/内容混合态。

## 8. 分支、协作和交付方式

当前工作树已有其他功能修改。实施前应：

1. 记录当前 dirty 文件及负责人，不擅自暂存、覆盖或提交他人改动。
2. 从已同步的 `5db9588` 新建独立 worktree 和集成分支，建议名：`feat/mobile-multi-workspace-switch`。
3. S0–S9 使用堆叠的小分支/小提交，提交信息标明阶段，例如 `mobile-switch S2: isolate API clients`；cutover 后的提交只能按兼容前缀回退代码，不能逆迁移用户数据。
4. 每一步先 rebase/fetch 检查远端，再合入集成分支；冲突优先保留组织沙箱化、cloudInstanceId 和 org-scoped AI 配置语义。
5. 无 `gh` CLI 时直接 push 远端分支，并把分支名、基线提交、测试结果和未决阻塞发给同事；由同事在 GitHub 页面创建/评审 PR。
6. APK 只从最终集成分支干净构建；交付时给出精确文件名、SHA-256、versionName/versionCode、签名摘要和覆盖安装验证结果。

## 9. 必须先关闭的阻塞项

以下任一未解决，不能宣称“全绿”：

1. `npm ci`/Expo TypeScript 基线未恢复。
2. 两套正式云没有可验证的 HTTPS API base、正确证书、唯一 cloud/org/member 身份和非秘密测试账号。
3. 服务端访问/刷新令牌的 issuer、audience、token type、session 和 organization 约束未完成；自动重试/后台队列会触达的 mutation 未建立逐端点能力矩阵与幂等/结果确认契约。refresh 若无法做 canonical replay，客户端必须在“可能已发送”后要求该 profile 重新登录，绝不盲重放。
4. `backupDatabaseAsync` 在目标 Expo/Android、非空 WAL、低空间和强杀场景未通过。
5. 已安装包/基线 APK/新 APK 的 applicationId、versionName/versionCode、证书摘要与同 signer/可验证 signing lineage 覆盖路径未确定；当前 release 的 debug signing 事实尚未被安全迁移方案取代。候选 versionCode 必须高于发布/覆盖基线；新 applicationId 不属于本次覆盖升级路径。
6. 没有授权 Android 真机或 `adb install -r` 覆盖安装证据。
7. 若发布包含 S7，稳定第一方 pairing HTTPS 域名、deployment registry、assetlinks 与 release 证书未验证。
8. UI/状态机/真机测试框架未形成可执行命令、机器可判定退出码和 JUnit/TAP 保存证据；人工 ADB/截图不能单独放行。
9. 多组织登录、组织选择响应与服务端 organization sandbox 授权审计未完成。
10. APK、二维码、运行日志或诊断秘密扫描失败。
11. 用户指定的 versionName 0.28.1 与当前 dirty 根 0.28.4、手机 1.0.0/1.0.4 尚未收敛为单一展示版本源，Android 单调 versionCode 也尚未确定。
12. 当前既有 dirty 工作树尚未隔离到可恢复检查点/独立 worktree。
13. legacy/query-only 连接仍会触发持久 PRAGMA 或改写源 DB/WAL/SHM，又未启用经稳定双哈希确认的字节级 staging 快照失败分支；或专用连接未使用 `useNewConnection`/可证关闭，或 UI/headless 尚未统一通过进程级 BootstrapCoordinator 获取 capability。
14. 旧 BackgroundFetch 的 name/type 注销、新 BackgroundTask 的版本化注册、writer admission/owner+boot+epoch claim 与前台 catch-up 尚未通过覆盖升级和强杀矩阵。

## 10. 最终验收定义

只有以下四层同时满足，任务才算完成：

- **身份层**：cloud instance、organization、member user、origin、API base 和 credential generation 一一绑定，服务端沙箱授权与组织 AI 配置语义不变。
- **数据层**：数据库、文件、缓存、队列、提醒和诊断均按 profile 隔离；提交前可恢复 source，提交后只向前完成 target。
- **交互层**：从“我的”页打开入口并点击目标；目标点击后无二次确认。异常有明确的 precommit 保持 source 或 postcommit target degraded 去向。
- **交付层**：批准的 signer/lineage 与旧包覆盖兼容，自动化、静态 APK、双云真机和服务端隔离矩阵全绿，同事可从远端分支复现。

在这四层之前，单独增加“切换账号”按钮应视为高风险半成品，不进入发布包。
