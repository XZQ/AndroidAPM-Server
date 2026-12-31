# AGENTS.md

## Purpose

This is the repository-local handoff entry for AndroidAPM-Server. Source code, migrations, and executable verification are the source of truth. Correct documentation whenever it disagrees with runtime behavior.

## Read order

Current contract counts and verification evidence live in `docs/12-统计契约与口径.md` and `docs/PROJECT_HANDOFF.md`; read the newest handoff entry before relying on any dated baseline below.

1. `docs/00-总体规划.md`
2. `docs/01-总体架构.md`
3. `docs/02-SDK-Collector协议.md`
4. `docs/03-安全与租户.md`
5. `docs/04-OTLP映射与SigNoz.md`
6. `docs/05-Dashboard与告警.md`
7. `docs/06-符号化与远程配置.md`
8. `docs/07-测试与验收.md`
9. `docs/08-部署与运维.md`
10. `docs/09-实施路线图.md`
11. `docs/10-Web控制台与本地联调.md`
12. `docs/云端待建设清单.md`
    Current local operations: `docs/11-本地产品功能.md` and `docs/adr/0010-本地性能告警与管理面.md`.
13. `docs/13-云端运行环境.md` — current cloud runtime facts, deployment drift and remaining acceptance work.
14. `docs/adr/0006-发生时身份与installation假名化.md`
15. `docs/adr/0007-同源Web控制台与短时会话.md`
16. `docs/adr/0008-保留策略与容量准入.md`
17. `docs/adr/0009-符号化Issue指纹与旧链接.md`
18. `docs/12-统计契约与口径.md` 和 `docs/PROJECT_HANDOFF.md`（当前契约口径与验证证据）
19. `docs/adr/0010-本地性能告警与管理面.md` 和 `docs/adr/0011-运行会话统计与多信号导出.md`

## Current verified baseline

- Baseline date: `2026-09-12`
- Branch: `main` (sole local/remote branch since 2026-10-13; complete implementation history retained)
- Runtime: Python `3.11.15`, FastAPI `0.139.0`, SQLAlchemy `2.0.51`
- Persistence: PostgreSQL production model; SQLite is used only for fast compatibility tests
- Telemetry target: OTLP/HTTP Logs to SigNoz `v0.133.0`, installation method pinned to Foundry `v0.2.13`; the service is deployed behind HTTPS on a Seoul Lighthouse instance, but SigNoz/TLS/PostgreSQL/backup **on-site acceptance remains unverified** (see `docs/13-云端运行环境.md`)
- Schema: seven append-only Alembic revisions through `20260912_0007`; the two latest revisions widen release identities and preserve raw Issue aliases while backfilling Java symbol fingerprints
- Collector V2/V3: typed explicit envelopes and exact post-commit schema/batch/count ACK; V3 carries occurrence-bound release/installation/native identity
- Identity: V2/V3 installation values are replaced before persistence by a tenant/domain-separated, versioned HMAC; V3 release identity is stored as `OCCURRENCE_BOUND`
- Query/BFF: fixed-scope `apmq1` viewer/investigator credentials, bounded release-health/fingerprint/Issue-detail/data-quality queries, investigator-only event/raw access, audited human release decisions, and HMAC-bound cursors
- Web console: React/TypeScript/Vite same-origin routed console for overview, Issues/detail, event exploration/detail, releases, quality, and explicit capability gaps; raw `apmq1` is exchanged once for a revocable, short-lived HttpOnly session with bound CSRF protection
- Symbolization: independent CI keys, private-volume artifact adapter, just-in-time single-job claims, unique claim tokens, database-clock expiry fencing, bounded job deadlines and streaming output limits; Native frames use exact per-module ELF identities and explicit partial resolution, missing modules spend no tool attempts; disabled by default until audited production R8/LLVM tools are deployed
- Operations: bounded asynchronous key verification, private worker metrics, safe exception diagnostics, terminal raw retention with replay metadata and explicit evidence expiry/coverage states, and transactional ingest capacity backpressure
- Local verification (historical 2026-09-12 baseline, superseded by the dated notes below): dependency sync, Ruff, mypy over 55 source files, 204 backend tests with the opt-in local NDK 27 / LLVM 18 two-ELF regression, 12 required documents, all four frontend gates with 18 Vitest tests, seven-revision SQLite migration checks; routed-console desktop/mobile browser smoke remains historical 2026-09-04 evidence
- Verification (historical 2026-09-12): real Android `HttpApmUploader` V2/V3 loopback E2E passed against seven-revision test-only SQLite with Gzip/exact ACK/typed and occurrence persistence/HMAC/replay; six PostgreSQL integration tests were skipped without a configured connection. Do not infer deployment from local evidence; the cloud service is independently verified from its public HTTPS surface (see `docs/13-云端运行环境.md`)

2026-10-13 本地产品扩展：八版 migration 至 `20261013_0008`，Normalization v3 和 70 个性能数值契约；性能/告警/设置为真实 API 页面。告警独立持久化 evaluator/outbox，管理权限、CSRF、凭据/配置生命周期和 scope 审计见 ADR 0010、`docs/11-本地产品功能.md`。上文数字属于历史基线，当前验证以 PROJECT_HANDOFF 最新条目为准。

2026-10-14 本地统计：九版 migration 至 `20261014_0009`，Normalization v4、243 numeric fields / 66 event contracts / 29 fixed categories、Native/tombstone 独立统计、标准匿名 runtime sessions 与 device/OS 分布、手动 Trace 与 opt-in OTLP Metrics/Traces。服务端字段 7–9 是已审查的向后兼容 optional 扩展，客户端 durable codec 当时规划为 V5、实际仍是 V4。阅读 `docs/12-统计契约与口径.md` 与 `docs/adr/0011-运行会话统计与多信号导出.md`；逐信号 frozen export plan 和 lease fencing 必须保留。

2026-11-02 修正：durable V5 / session_start / span v2 的「已完成」描述与当前客户端源码不符；当前 SDK 仍为 V4。Web 产品页本轮已实际接入 API。

2026-11-15 现状（覆盖上文所有历史基线）：唯一分支 `main`；十版 migration head `20261115_0010`；服务端 Normalization v4 / 243 数值字段 / 66 事件 / 29 固定类别；SDK 仍为 V4。云端 HTTPS 服务已上线运行，但部署配置未回收、SigNoz/备份/SSO/真机等现场验收仍未完成。当前验证以 `docs/PROJECT_HANDOFF.md` 的 2026-11-15 条目为准，运行事实与待办见 `docs/13-云端运行环境.md`。上文 2026-09-12 的 55 files / 204 tests / 12 docs / 18 Vitest / 七版等数字均为历史基线，不代表当前状态。

2026-11-29 现状（覆盖上文）：首尔云端线上运行 `94abea0`（迁移 head `20261126_0011`，十一版，`ix_inbox_scope_status`/`ix_symbol_job_tenant_status` 索引已在云端 PG 落库；运行时 env=staging、export=false）；仓库 HEAD 已前进至 `56173cc`（代码提交 `447bdc3`，远端 CI 全绿但**尚未部署**，线上仍为 `94abea0`）。部署配置已回收（docs/13 第 0 节），本机具备 SSH 通道，已完成首次异地 pg_dump 拉取与临时库 pg_restore 演练，以及首次真机 Strict V3 全链路 E2E 实测（Xiaomi `22041216UC` / Android 14 → 首尔 `94abea0`，97 条 V3 事件 / 15 模块 / 29 事件族 / 88 项性能指标与公网全接口闭环）。数值契约 **246**（66 事件 / 29 固定类别）；客户端 65 固定事件全覆盖。当前验证以 `docs/PROJECT_HANDOFF.md` 最新条目为准。

2026-12-19 现状（覆盖上文）：迁移 head `20261219_0012`（十二版，回填终态 `finalized_at` 并补保留/告警/审计清理索引）；服务端 Normalization v4 / **246 数值字段 / 67 事件 / 35 固定类别**（新增 `core/host_integration` 与 `sdk_health` 采集能力布尔）；宿主接线覆盖在 SQL 侧按接线点×状态归约，分母与会话率同为窗口内有效 `session_start` 的会话；告警指标只统计 occurrence-bound 事件，停用规则会显式关闭其实例；符号化工具启动前的可重试失败计入重试预算。本轮代码提交 `485015b` 已推送，远端 CI #49 **success**（含 PostgreSQL 集成与迁移 `20261219_0012`）；**2026-12-19 已部署至首尔**（`b148f02`，迁移 head `20261219_0012`；回滚点、发布前备份与唯一配置变更见 `docs/13-云端运行环境.md` 第 0 节）。当前验证以 `docs/PROJECT_HANDOFF.md` 的 2026-12-19 条目为准。

2026-12-20 现状（覆盖上文）：唯一分支 `main` HEAD `9950f07`（代码提交 `4536795`：事故事件身份集中到 `constants.py` 单一来源、`web_auth.py` 无时区凭据过期按 UTC），远端 CI #52 **success**；**已部署至首尔 staging**（`9950f07`，`current -> releases/9950f07-src`）。**无新迁移**，head 仍 `20261219_0012`；部署配置零变更，发布前备份 `androidapm-pre-9950f07-20261220T021043Z.dump`、回滚点 `rollback-before-9950f07` / `...-before-9950f07` 旧公网容器均保留，41 项验收全绿。当前验证以 `docs/PROJECT_HANDOFF.md` 的 2026-12-20 条目与 `docs/13-云端运行环境.md` 第 0 节为准。

2026-12-20 提交说明规范化（历史改写，覆盖对提交号的解读）：`main` 当日改写，仅把 2026-09-12 起 42 个提交的类型前缀改为首字母大写（`Fix:`/`Feat:`/`Docs:`/`Chore:`…），代码树逐提交不变；`8064318`（2026-09-07）之后 43 个提交的对象号全部变化（如 `9950f07`→`82fb9c5`、`4536795`→`a974dfe`、`b148f02`→`fd48425`、`94abea0`→`d3c37a9`）。**上文各日期条目、`docs/*.md` 与提交说明正文里的旧提交号均指改写前的提交**，完整对照表与影响见 `docs/PROJECT_HANDOFF.md` 的 2026-12-20「提交说明规范化」条目；首尔线上产物仍按旧号命名（`releases/9950f07-src` 等），运维核对时不要换算。线上版本未变：仍是 `9950f07` 的内容（新历史对应 `82fb9c5`），其后只有文档提交。强推后远端 CI #54 **success**（2m 38s）。

2026-12-27 全仓审计与清理（覆盖上文迁移 head，2026-12-29 已部署至首尔）：十三版 migration head `20261227_0013`（移除 4 个已被取代的 `inbox_events` 冗余 B-tree 索引，并在 PostgreSQL 对齐 `0008` 未命名的两条告警外键约束，使 PostgreSQL `alembic check` 纳入 CI）。本轮同步修复批量入库/符号化 PG 参数分块、制品上传清理竞态与 Windows 长路径、协议 422 原始输入脱敏与严格浮点校验、认证线程池重启与事件循环阻塞、监控快照索引拆分、会话密钥轮换下宿主接线 `UNAVAILABLE`、CLI/API 审计动作统一、Worker 批量进度/单次多信号投影、Web 控制台时间窗锚定/请求取消/表单与密钥保护/跨版本 Trace 跳转、`Dockerfile` 非 root 制品卷目录与 `--mount=from=uv`、以及生产配置/密钥扫描/文档口径漂移。首尔线上当时仍运行 `9950f07`（迁移 `20261219_0012`）。

2026-12-29 现状（覆盖上文）：唯一分支 `main` HEAD `0fd0d2e`（2026-12-27 全仓审计轮，CI #58 success）；**已部署至首尔 staging**（`current -> releases/0fd0d2e-src`，四容器统一 `sha256:9e22f8a6a6fb…` / OCI rev `0fd0d2eef9…`，非 root `10001:10001`，0 重启）。迁移 head `20261227_0013`（十三版：删 4 个冗余 inbox 索引、对齐 PostgreSQL 告警 FK 名、CI 纳入 `alembic check`）；`compose run` 不带 `--build` 以保留活动标签；部署配置零变更，发布前备份 `androidapm-pre-0fd0d2e-20261229T000025Z.dump`、回滚点 `rollback-before-0fd0d2e` / `...-before-0fd0d2e` 旧公网容器均保留，48 项验收全绿。前端产物 `index-C14tomIf.js` / `index-DQ_b-un-.css`。当前验证以 `docs/PROJECT_HANDOFF.md` 的 2026-12-29 条目与 `docs/13-云端运行环境.md` 第 0 节为准。

2027-01-01 现状（覆盖上文）：唯一分支 `main` HEAD `15679d7`；**已部署至首尔 staging**（`current -> releases/15679d7-src`，四容器统一 `sha256:6001b3b1e884…` / OCI rev `15679d71b67f…`，非 root `10001:10001`，0 重启）。**无新迁移**，head 仍 `20261227_0013`；部署配置零变更，发布前备份 `androidapm-pre-15679d7-20261231T164824Z.dump`、回滚点 `rollback-before-15679d7` / `...-before-15679d7` 旧公网容器均保留，48 项验收全绿。前端产物仍 `index-C14tomIf.js` / `index-DQ_b-un-.css`（本轮仅移除冗余类型 `export`）。**注意**：该 SHA 的 push [CI #61](https://github.com/XZQ/AndroidAPM-Server/actions/runs/52904996177) 仅失败于 Step 15「Validate container assets」，其余 14 步全 success，服务器侧等价命令实证通过；如需严格满足「CI 已通过的完整 SHA」应重跑该 job。当前验证以 `docs/PROJECT_HANDOFF.md` 的 2027-01-01 条目与 `docs/13-云端运行环境.md` 第 0 节为准。

## Non-negotiable invariants

- A `2xx` ingest response means the complete batch was durably committed to the inbox.
- V2/V3 success additionally requires exact `X-Apm-Schema-Version`, `X-Apm-Batch-Id`, and `X-Apm-Event-Count` response headers after commit.
- A non-`2xx` response must never cause the client to delete the batch.
- Deduplication is enforced by a database unique constraint on `(tenant_id, event_id)`; duplicate replay is acknowledged successfully.
- A mixed valid/invalid batch is rejected as a whole until a versioned item-level ACK protocol exists.
- PostgreSQL is the production inbox. In-memory or SQLite substitutes are test/development-only and must not be presented as production delivery guarantees.
- Workers use owner/lease/expiry claims. Only the active owner may mark an event delivered or failed.
- Raw secrets are never stored. Ingest keys are hashed, scoped, rotatable, and auditable.
- Tenant identity comes from authenticated credentials, never from an untrusted event field or header alone.
- SigNoz is an external pinned dependency. Do not copy or fork its core application into this repository.
- Raw Android events remain recoverable until downstream export succeeds or an explicit retention/dead-letter policy disposes them.
- Product facts use exact client `module/name/field` contracts. `module=crash` is not equivalent to a crash because it also contains `app_exit`.
- The default periodic SDK-health runtime identity is currently `core/sdk_health`; do not build production assets from helper/test-only `sdk_self_monitor/sdk_health_report` without a versioned client change.
- Missing, unavailable, not-applicable, invalid, unknown-coverage, late, and real zero are distinct states. Never fill a missing metric or denominator with zero.
- Crash-free/ANR-free session metrics require standard occurrence-bound runtime session identity, valid session_start inside the query window, complete identity/SDK-health coverage and quality gates. Never infer sessions from installation/event counts; historical app_exit/tombstone evidence does not count as a live session failure. They additionally require every runtime session to report SDK health with the capture channel available: a disabled channel is UNAVAILABLE, an unreported one UNKNOWN_COVERAGE; "no incident observed" is never crash-free on its own.
- Host integration coverage uses the same started-session denominator and the newest valid `core/host_integration` snapshot per session and point; only registered point/state ordinals are interpreted, unregistered ones are counted, silence is never a wiring verdict, and the reduction happens in SQL so it cannot hit the query row budget.
- URL, SQL, path, stack, exception message, JavaScript, and arbitrary context/extras are high-cardinality or sensitive; raw retention does not authorize default OTLP attribute indexing.
- V2 resource/build values remain upload-batch declarations and must stay `BATCH_DECLARED`; V3 occurrence values are frozen into each durable Android event and stored as `OCCURRENCE_BOUND`.
- Known V2/V3 installation and optional V3 session plaintext must never enter payloads, logs, OTLP, queries or audits. Separate HMAC domains retain tenant scope and original key versions for replay; absent new optional keys never change legacy V3 payload hashes.
- Query credentials own immutable tenant/app/environment scope. Request parameters/cursors never widen scope; viewer is L0-only, investigator/admin may read L1/L2 and record decisions, and only independently provisioned admin may manage keys/configs/alerts. Existing keys never acquire admin rights automatically.
- Browsers never persist raw `apmq1` credentials. Web sessions on externally reachable deployments (`EXTERNAL_ENVIRONMENTS`: production and staging) require HTTPS Secure cookies, a dedicated signing key of at least 32 bytes, database revocation checks, and CSRF on ambient-cookie writes. The `environment` returned by `/v1/web/session` is a non-secret runtime deployment label used only for UI evidence warnings; it is never an authorization input and is distinct from the fixed Query Key data scope.

## Engineering rules

- Target Python 3.11 and manage dependencies with `uv`.
- Type all public functions and keep `mypy` clean.
- Add docstrings to public modules, classes, and functions; comment security, durability, retry, and compatibility branches.
- Extract protocol limits, header names, retry bounds, and status values into named constants.
- Use structured logs. Never log credentials, authorization headers, raw mapping files, or unrestricted event bodies.
- Migrations are append-only after publication. Never edit an applied production migration.
- Keep protocol parsing independent from persistence and OTLP mapping so each layer is fuzzable and replaceable.
- Preserve unknown event fields in the raw payload for forward compatibility, while emitting only allow-listed indexed attributes.
- Write commit subjects in English as `Type: Subject` with a capitalized type prefix (`Fix:`, `Feat:`, `Docs:`, `Chore:`, `Test:`, `Refactor:`, `Perf:`), never lowercase `fix:`/`docs:`. Do not rewrite published history to fix wording again: the 2026-12-20 normalization already changed 43 commit ids.

## Documentation policy

- Update `README.md` and the matching `docs/*.md` whenever behavior or integration requirements change.
- Add or supersede an ADR when a durable architecture decision changes.
- Keep current verification evidence in `docs/PROJECT_HANDOFF.md`; do not rewrite historical claims as if they were current.
- `docs/云端待建设清单.md` is the single cross-repository cloud backlog. The Android client must link to it rather than duplicate it.

## Required finish checks

1. `git status --short --branch`
2. `uv sync --all-groups --frozen`
3. `uv run ruff check .`
4. `uv run mypy src`
5. `uv run pytest`
6. `uv run python scripts/verify_docs.py`
7. `uv run python scripts/check_secrets.py`
8. `pnpm --dir web run lint`
9. `pnpm --dir web run typecheck`
10. `pnpm --dir web run test`
11. `pnpm --dir web run build`
12. `git diff --check`
13. Container build, `docker compose config` and production-overlay `config` when Docker is available
14. Before an external deployment: `python scripts/check_production_config.py --env-file .env.production` (never prints values)
15. After push, exact equality among `HEAD`, the pushed remote branch, and `git ls-remote`
