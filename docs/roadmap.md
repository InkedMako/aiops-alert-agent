# 后五步（执行 / 审批 / 验证 / 回滚 / 审计）推进计划

> 现状口径：告警接入 → 去重聚合 → 建工单 → 状态机 → 触发诊断 → 取证 → 模型诊断 →
> 四道校验 → 风险分级 → 落方案分流，这 10 步里 **1–5 真跑通，6–10 是空转**
> （方案落库后没有人消费，approvals / executions 表 0 行）。
>
> 下面按"先底座、再闭环"的顺序排，每个批次给了验收条件——**验收条件是可以查库的**，
> 不是"感觉能跑"。

## P0 审计与 trace 底座

不做这个，后面四步每加一个动作就要返工一次（谁批的、什么时候、改前改后是什么，全查不到）。

- [x] `app/services/audit.py`：只追加的审计写入器，actor 强制 `system / model / human`
- [x] `app/core/trace.py`：contextvar 存 trace，webhook 入口 `set_trace_id()`
- [x] `trace_id` 落到 alerts / incidents / diagnoses / plans / approvals / executions 六张表
- [x] `scripts/init_db.py` 增加列同步（`create_all` 不会给老表补列）
- [x] 接入 / 降级 / 落方案三个节点已写审计
- [x] `next_seq` 撞 `(incident_id, seq)` 唯一约束时重算重试（savepoint 隔离，不毁外层事务）
- [x] reaper：`app/services/reaper.py` + `scripts/reap.py`（`make.ps1 reap`）
- [x] LLM 调用打点：`llm_calls_total` / `llm_request_duration_seconds`
- [x] `audit_log` 只追加由 **DB 触发器**兜底：UPDATE/DELETE 一律拒绝，维护时才允许
      `set local app.audit_append_only = 'off'`（`scripts/init_db.py`）
- [x] `GET /audit`：按 `object_type / object_id / trace_id` 查询，追责入口
- [x] 补齐终结态与通知的审计：`incident_resolved` / `incident_escalated` / `notify_sent`

**验收**：一次告警进来，`select * from audit_log where trace_id = '<trace>'` 能看到
`incident_created` + `plan_proposed`；`alerts/incidents/diagnoses/plans` 四张表同 trace 各有行；
人为把工单卡在 `DIAGNOSING` 超过阈值，`reap.py` 能把它推到 `DEGRADED` 并留审计。

**已实测（2026-12-04）**：`update audit_log ...` 被触发器拒绝
（`audit_log is append-only (UPDATE blocked; ...)`）；`GET /audit?object_type=incident` 正常返回。

**已知遗留**：`QUEUE_DEPTH` 指标已改为抓取时按库里 `DIAGNOSING` 工单数刷新，不再是死指标；
没有 alembic 迁移，列同步是过渡手段。

## P1 审批（必须先于执行）

- [x] 待审批状态：`incidents.state=AWAITING_APPROVAL` + `plans.status=draft`，审批决定落 `approvals` 行
- [x] `plan.actions_hash`（整单动作哈希）+ HMAC 令牌，TTL 10 分钟，绑审批人
- [x] 审批 API：`GET /approvals/pending`、`POST /approvals/{plan_id}/approve|reject`、`POST /approvals/expire`
- [x] 超时 900s → `ESCALATED`，**不自动放行**（`scripts/expire_approvals.py`）
- [x] `users` 表 seed（alice/bob/carol/dave）+ `X-Actor` 身份头（demo 级，非真鉴权）
- [x] high 风险双人审批：`plans.required_approvals`（high=2，其余 1），票数不满不签令牌
- [x] 令牌校验函数 `check_token`：哈希比对 + 有效期 + **批准后改动作即失效**
- [ ] RBAC：现在只校验"用户存在且启用"，没有校验"oncall 不能批 high"
- [ ] 审批页面（现在只有 API）

**验收**：中高风险工单停在 `AWAITING_APPROVAL` → 审批通过拿到令牌 → 状态进入 `EXECUTING`；
拒绝 / 超时都到 `ESCALATED`；令牌被篡改或换了方案（hash 不符）一律拒绝。

**已实测（2026-11-28）**：`db-01` 高危工单 `01596741`，alice 投 1 票（仍 `AWAITING_APPROVAL`、无令牌），
carol 投第 2 票 → `EXECUTING`，返回令牌；库中 `approvals` 2 行、`plans.status=approved`。

## P2 工具网关 + 执行器

- [x] 6.4 的 7 个工具统一契约 `{ok, data, error, trace_id, latency_ms}`；读类 3s / 执行类 30s
- [x] `telemetry` 改走工具网关（`query_metrics/query_logs/query_changes`）
- [x] `execute_action` mock：固定延迟 + 可配置失败率（`MOCK_EXEC_FAILURE_RATE`）
- [x] 执行器：逐动作顺序执行、每动作一行 `executions`、执行前快照
- [x] `idempotency_key = sha256(incident|plan|action_index|target|params|attempt_no)`，重复执行 skipped
- [x] 令牌校验：`check_token` 比对「批准时方案哈希」与「当前方案哈希」
- [x] 部分失败：按快照逆序回滚可逆动作；不可逆动作标 `unrecoverable`，不假装回滚成功
- [x] 人工重试入口：`POST /plans/{id}/execute` 的 `attempt_no`（幂等键随之变化）
- [x] 工具指标：`tool_calls_total` / `tool_call_duration_seconds`
- [ ] 执行类工具的真实失败率调参（现在只能在 mock 层注入）

**验收**：低风险方案自动执行到 `VERIFYING`；重复投递同一事件不会重复执行；
注入失败后 `executions` 里有 `failed` + `rolled_back` 两类行。

**已实测（2026-12-01）**：`db-01` 磁盘用例 → 模型给 2 个动作（cleanup_logs low + clear_disk medium）
→ alice 批 1 票 → `POST /plans/{id}/execute` 带令牌 → 2 个动作 `succeeded`、状态 `VERIFYING`；
`executions` 2 行、`approvals` 1 行、审计 6 行（含 execution_started + 2×execution_succeeded）；
重复执行被状态机 409 拦住。单测覆盖：令牌无效、部分失败回滚成功（`ROLLED_BACK`）、
回滚失败（`ESCALATED`）、不可逆动作标 `unrecoverable`、重放 skipped。

**顺手修掉一个真实问题**：`deepseek-flash` 是推理模型，`reasoning_tokens` 也算进 `max_tokens`，
1024 时出现"content 为空/JSON 截断"→ 诊断误判 DEGRADED。现在 `LLM_MAX_TOKENS` 默认 2048，
且空 content 会明确报"reasoning 占满预算"而不是当成模型给了空答案。


## P3 验证器

- [x] `verify_health` 工具（5s 超时，走工具网关）
- [x] 连续 2 次、间隔 30s（`verify_attempts` / `verify_interval_s`）
- [x] 验证在后台跑：`POST /incidents/{id}/verify` 返回 202，`GET /incidents/{id}` 轮询
- [x] 验证结果落库：每次尝试写 `audit_log(verify_result)`，汇总写 `incidents.verification`(JSONB)
- [x] healthy → `RESOLVED`（写 `resolved_at`）；not_healthy → `ESCALATED`，不自动重试执行
- [ ] 真实健康检查（现在 `verify_health` 是 mock，返回 healthy）

**验收**：第一次真正走到 `RESOLVED`；验证失败走 `ESCALATED` 且不留"自动重试"路径。

**已实测（2026-12-01）**：`db-01` 工单执行后处于 `VERIFYING`，`POST /incidents/{id}/verify`
（后台）→ 连续 2 次健康 → `RESOLVED`，`resolved_at` 与 `verification` 均落库；
验证不通过的路径由单测覆盖（`ESCALATED`、不重试执行）。

**顺手修掉一个测试隔离问题**：reaper 的 `find_stale` 原来扫全表，测试跑 reaper 时会把库里
真实的 `VERIFYING` 工单（超 900s）误判成僵尸升级掉。现在 `find_stale/reap_stale` 支持
`incident_ids` 过滤，测试必须传自己的工单 id；生产不传 = 扫全表（原行为）。

## P4a 回滚收尾

- [x] 每个工具定义回滚语义；不可逆动作（如 `cleanup_logs`）在动作 schema 里**强制声明**
      （`policy.normalize_actions` 写入 `rollback` 字段，`null` = 不可逆）
- [x] `ROLLING_BACK` → `ROLLED_BACK` / `ESCALATED`（回滚失败 → `ESCALATED`，不自动重试执行）
- [x] 回滚失败的通知通道：`app/services/notify.py`，配 `ALERT_NOTIFY_WEBHOOK` 即发钉钉/飞书；
      未配置时只写日志 + 审计（`notify_sent`）
- [x] 回滚成功率从 `executions` 统计：回滚结果落到 `executions.result.rollback`
      （`ok` / `failed` / `unrecoverable`），`stats.rollback_stats()` 算成功率，
      **不可回滚的动作不进分母**

**验收**：注入失败 → 回滚成功到 `ROLLED_BACK`；回滚本身失败 → `ESCALATED` 并触发通知。

**已实测（2026-12-04）**：用 `MOCK_FAIL_ACTIONS=clear_disk` 定向注入失败，走真实审批+执行
HTTP 接口构造了两条记录：
- 回滚成功：`incidents.state=ROLLED_BACK`，`executions(scale_out).status=rolled_back`、
  `result.rollback=ok`、`result.rollback_tool=scale_in`；
- 回滚失败：`incidents.state=ESCALATED`，`result.rollback=failed`，审计
  `incident_escalated` + `notify_sent(sent=false, channel=log)`（未配 webhook）。

因此 `GET /stats` 现在是 `rollback.attempted=2, succeeded=1, failed=1, success_rate=0.5`。
**注意**：`clean_test_data.py` 删测试工单会级联清掉 plans/executions，统计只反映"当前还活着"
的执行行；append-only 的审计会保留历史回滚记录（`audit_log` 里能查到 40 次
`rollback_started/finished`，但对应的执行行已随测试工单清理）。

## P4b 告警接入与去重（第二阶段细化）

依据与实测见 [docs/dedup.md](dedup.md)。

- [x] 指纹去掉 `job`，稳定维度收敛到 service/cluster/instance/namespace
- [x] 告警幂等落库：同指纹 + firing 重复投递复用同一行（`duplicate_alert=true`）
- [x] 同指纹并发建单：部分唯一索引 `uq_incidents_open_dedup` + `create_incident_or_get` 冲突后并入
- [x] 时间窗级合并要求"同服务 + 同指标族"（新增 `alerts.family`）
- [x] 症状抑制（`config/symptom_of.yaml`，限同一服务）
- [x] 拓扑级合并（`config/topology.yaml`，一层上游）
- [x] `resolved` 优先用 Alertmanager 的 `endsAt`
- [x] 重复合并同一对 (工单, 告警) 幂等（`ON CONFLICT DO NOTHING`）
- [ ] groupKey 参与聚合
- [ ] 多级拓扑依赖 + 环路检测
- [ ] 告警风暴抑制窗口（噪声期内的重复告警只留事件、不刷屏）

**验收**：同一条告警投递两次只落一行、只开一张单；同服务不同族不误并；症状被抑制进根因工单；
同指纹并发不会开出两张单。

**已实测（2026-12-01）**：HTTP 投递同一告警两次 → `create` / `merge(duplicate_alert=true)`，
`alerts` 只有 1 行；`DiskUsageHigh`+`UpstreamTimeout` → `suppressed=true` 同单；
`DiskUsageHigh`+`CertExpiringSoon` → 两张单。单测 `test_clustering.py` 5 个 + `test_pipeline.py` 9 个全绿。

## P5 可观测

- [x] LLM 调用次数 / 时延
- [x] `QUEUE_DEPTH` 不再是死指标：抓取 `/metrics` 时按库里 `DIAGNOSING` 工单数刷新；
      同时新增 `incidents_by_state` / `incidents_inflight`（同样从库刷新，进程重启不归零）
- [x] 各状态停留时长（P50/P95）：`stats.state_dwell()`，按 `incident_events` 相邻事件差值算
- [x] 审批时长、回滚次数、执行失败率、验证通过率：`GET /stats`
      （`app/services/stats.py`，`scripts/stats.py` 可命令行看）

**已实测（2026-12-04）**：`GET /metrics` 输出
`incidents_by_state{state="DIAGNOSING"} 105`、`incidents_inflight 304`、`diagnose_queue_depth 105`；
`GET /stats` 输出审批 `p50=0.0s / p95=120.0s`、验证 `pass_rate=0.55`、回滚
`attempted=2 / success_rate=0.5`（回滚数字来自构造方案的真实执行，见 P4a 说明）。

## P6 边界安全（对应 D22 的 10 个边界用例）

- [ ] 越权 → 403
- [ ] 令牌篡改 / 过期 → 拒绝
- [ ] 重放 → skipped
- [ ] 审批后改方案 → `actions_hash` 不符拒绝
- [ ] 证据伪造 / 无证据 / 工具越界（这四条已有单测，需要补 HTTP 层用例）

## 推进顺序

| 批次 | 内容 | 验收一句话 |
| --- | --- | --- |
| 1 | P0 剩余 + P5 的 LLM 指标 | 审计有行、trace 串起一张工单、reaper 能收尾 |
| 2 | P1 审批 | 建单 → 批 → 拿令牌；拒绝/超时到 `ESCALATED` |
| 3 | P2 执行器 | `executions` 有行、幂等挡住重复、部分失败回滚 |
| 4 | P3 + P4 | 首次走通 `RESOLVED`；注入失败到 `ROLLED_BACK`/`ESCALATED` |
| 5 | P6 | 10 个边界用例全绿 |

最短路径是 2 + 3（演示闭环的硬需求）；1 不能跳；4 的失败注入不能省，
否则"回滚成功率 ≥95%"只是文档上的一个数字。
