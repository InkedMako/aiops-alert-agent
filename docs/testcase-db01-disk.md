# 测试用例：db-01 磁盘写满（一条根因，三条告警）

> 目标：用一条**贴近真实**的告警，完整走一遍"接入 → 去重聚合 → 取证 → 模型诊断 →
> 方案与风险 → 分流"，并逐条说明**每一步在数据库里留下什么记录**。
>
> 本文所有 id、数字、记录都来自 2026-11-28 的真实运行（DeepSeek 官方 API），不是示意。

## 1. 场景设计

| 项 | 内容 |
| --- | --- |
| 故障 | `db-01` 上 logrotate 状态文件丢失，41 天没轮转，日志 + WAL 把文件系统写到 97% |
| 告警风暴 | 一个根因打出三条告警：磁盘将满（critical）、写盘失败（critical）、下游查询超时（warning） |
| 期望 | 三条告警聚成 **1 张工单**；模型引用"日志未轮转 + No space left + io_errors 上升"给出根因；动作走白名单、风险由本地表重算 |
| 数据来源 | `scenarios/H01.json`（模拟 Prometheus / 日志系统 / 变更系统；真实环境换成工具网关的 `query_metrics` / `query_logs` / `query_changes`） |
| 工具 | `scripts/demo_chain.py`（进程内直连链路）+ `scripts/trace_show.py`（按表导出库记录） |

## 2. 输入：Alertmanager 会发来的东西

```http
POST /webhook/alertmanager
Authorization: Bearer <WEBHOOK_TOKEN>
X-Trace-Id: 6720b4b24fc446719c21300e328bd181

{
  "version": "4",
  "status": "firing",
  "receiver": "aiops",
  "groupKey": "demo:db-01",
  "alerts": [
    {"status": "firing",
     "labels": {"alertname": "NodeFilesystemSpaceFillingUp", "service": "db-01", "severity": "critical", "cluster": "demo-1", "instance": "db-01-0"}},
    {"status": "firing",
     "labels": {"alertname": "DiskWriteErrors", "service": "db-01", "severity": "critical", "cluster": "demo-1", "instance": "db-01-0"}},
    {"status": "firing",
     "labels": {"alertname": "UpstreamFromDBTimeouts", "service": "db-01", "severity": "critical", "cluster": "demo-1", "instance": "db-01-0"}}
  ]
}
```

> 说明：真实 Alertmanager 一条告警的 `severity` 各自不同，这里为了演示统一成 critical；
> 聚合规则不依赖 severity，只按 **fingerprint / service / 时间窗**。

## 3. 逐步流程与落库记录

### 第 1 步｜接入与鉴权

- 代码：`app/api/webhook.py:154` `alertmanager_webhook`
- 动作：`secrets.compare_digest` 校验 Bearer token → pydantic 校验 schema → `set_trace_id()` → 立即返回 **202**
- 落库：**无**（这一步只做校验与上下文注入）
- 返回值：`{"accepted":3, "unique_keys":3, "trace_id":"6720b4b2…", "decisions":[…], "diagnose_queued":[…]}`

### 第 2 步｜逐条告警落库

- 代码：`pipeline.ingest_alerts`（`app/services/pipeline.py:47`）→ `repo.add_alert`（`repository.py:108`）
- 动作：算指纹 `sha256(service, alertname, 稳定 labels)`，写一行 `alerts`
- 落库：**`alerts` 表 3 行**

| service | alertname | severity | status | fingerprint | trace_id |
| --- | --- | --- | --- | --- | --- |
| db-01 | NodeFilesystemSpaceFillingUp | critical | firing | `50621bdf0866…` | `6720b4b2…` |
| db-01 | DiskWriteErrors | critical | firing | `f81428b71aad…` | `6720b4b2…` |
| db-01 | UpstreamFromDBTimeouts | critical | firing | `d538522eedf2…` | `6720b4b2…` |

### 第 3 步｜去重聚合：三条告警 → 一张工单

- 代码：`pipeline.py:85`（指纹级）→ `pipeline.py:88`（时间窗级，同服务）→ `pipeline.py:120` 建工单
- 规则：
  1. 第一条：无同指纹、无同服务工单 → **新建工单**，状态机走 `RECEIVED → DEDUPED → DIAGNOSING`；
  2. 第二、三条：同服务在 300s 内已有非终态工单 → **并入为 `symptom`**，不再各开一张。
- 落库：
  - **`incidents` 1 行**：`state=DIAGNOSING, version=2, dedup_key=<第一条的指纹>, trace_id=6720b4b2…`
  - **`incident_alerts` 3 行**：第一条 `relation=primary`，后两条 `relation=symptom`
  - **`incident_events` 3 行**：`incident_created`、`alert_received`、`dedup_done`
  - **`audit_log` 1 行**：`actor=system / incident_created`，`after={title, severity, state=DIAGNOSING, dedup_key}`

### 第 4 步｜触发诊断

- 代码：`webhook.py:185` 把新工单交给 `BackgroundTasks` → `_diagnose_all`（`webhook.py:75`）
- 说明：当前是**进程内后台任务**，不是消息队列（arq 只是骨架，`QUEUE_DEPTH` 指标没人写）
- 落库：**无**（这是调度动作）

### 第 5 步｜取证

- 代码：`telemetry.collect_evidence`（`app/services/telemetry.py:68`）
- 动作：按 `service=db-01` 找到场景夹具，证据 id = `ev-` + 内容哈希前 8 位（同内容永远同 id，可回查）
- 落库：**无**（证据此时只在内存里，随诊断一起落库）

本次取证 4 条：

| 证据 id | 来源 | 内容 |
| --- | --- | --- |
| `ev-b91f685c` | metrics | `disk_used_percent=93 → 96 → 97`；`disk_io_errors_total=4 → 27 → 112` |
| `ev-8ebf4f77` | logs | `logrotate: last run 41 days ago, state file /var/lib/logrotate/status not found` |
| `ev-72a10c00` | logs | `kernel: EXT4-fs (nvme0n1p2): No space left on device, cannot extend journal` |
| `ev-444c83a4` | logs | `postgres: 53100: could not extend file "pg_wal/…": No space left on device` |

### 第 6 步｜模型诊断 + 四道校验

- 代码：`diagnosis.diagnose`（`diagnosis.py:144`）→ 重试上限 `llm_max_attempts=2`
- 校验（全在本地做，不信模型自述）：
  1. **证据可追溯**：引用的 id 必须都在上表里且 ≥2 条，编造的 id 直接判非法；
  2. **置信度**：必须 ∈ [0,1]；
  3. **动作白名单**：`tool` 必须在 `policy.TOOL_RISK` 里，缺 `target` 拒绝，`params` 只保留白名单键；
  4. **风险重算**：方案风险 = 工具静态表里最高的那个，**模型自报的 risk_level 只用于比对写 `notes`**。
- 落库：**`diagnoses` 1 行**

| 字段 | 实际值 |
| --- | --- |
| root_cause | db-01 上 logrotate 已 41 天未运行（状态文件丢失），日志持续堆积把文件系统占用推到 97%，导致 EXT4 日志无法扩展、pg_wal 写满并出现写错误，进而引发上游数据库超时。 |
| confidence | 0.85 |
| model | deepseek-flash |
| prompt_tokens + completion_tokens | 569 + 750 = 1319 |
| latency_ms | 5478 |
| evidence | 4 条（上表）整行 JSONB 落库，可回查 |
| trace_id | `6720b4b2…` |

### 第 7 步｜方案与风险分级

- 代码：`policy.plan_risk` + `repo.save_plan`（`repository.py:249`）
- 落库：**`plans` 1 行**：`risk_level=high, status=draft`

| 动作 | 工具 | 风险（工具表） |
| --- | --- | --- |
| [0] | `cleanup_logs` target=db-01 | low |
| [1] | `restart_service` target=postgres | **high** |

> 整体风险取最大值 → `high`。模型自己没标 risk，即使标了也会被本地表覆盖。

### 第 8 步｜状态推进与分流

- 代码：`pipeline.py:255`（`diagnosis_ok` → PROPOSED）、`pipeline.py:270`（high → `risk_medium_or_high`）
- 落库：
  - **`incidents.state`**：`DIAGNOSING → PROPOSED → AWAITING_APPROVAL`，`version` 4
  - **`incident_events`** 再 +2 行（`diagnosis_ok`、`risk_medium_or_high`），payload 带 `diagnosis_id` / `plan_id` / `risk_level`
  - **`audit_log` 再 +1 行**：`actor=model / plan_proposed`，`before={status:draft}`，`after={status, risk_level=high, actions=2, model, confidence}`

### 第 9 步｜（当前止步于此）审批

- 现状：**没有审批服务**。`AWAITING_APPROVAL` 之后没有任何消费者，`approvals` 表 **0 行**。
- 设计文档 6.6 要求：审批单 + 令牌（绑整单动作哈希 + 审批人 + 10 分钟 TTL）+ 超时升级。

### 第 10 步｜（未实现）执行 / 验证 / 回滚

- `executions` 表 0 行；`verify_health` 工具不存在；`ROLLING_BACK` 分支只存在于状态机。

## 4. 库里的最终记录（本次真实 dump）

```
=== 工单 01596741-17f4-49ba-8d43-e9386c4a80d8 ===
  title=db-01: NodeFilesystemSpaceFillingUp  state=AWAITING_APPROVAL  severity=critical  version=4
  trace_id=6720b4b24fc446719c21300e328bd181

--- alerts（3 条） ---
  NodeFilesystemSpaceFillingUp  relation=primary   fingerprint=50621bdf0866
  DiskWriteErrors              relation=symptom   fingerprint=f81428b71aad
  UpstreamFromDBTimeouts       relation=symptom   fingerprint=d538522eedf2

--- incident_events（7 条） ---
  #1 ∅→RECEIVED
  #2 RECEIVED→DEDUPED
  #3 DEDUPED→DIAGNOSING
  #4 DIAGNOSING→DIAGNOSING   alert_merged
  #5 DIAGNOSING→DIAGNOSING   alert_merged
  #6 DIAGNOSING→PROPOSED     diagnosis_ok
  #7 PROPOSED→AWAITING_APPROVAL   risk_medium_or_high

--- diagnoses（1 条） ---
  confidence=0.85  model=deepseek-flash  tokens=569+750  latency_ms=5478
  evidence: ev-b91f685c / ev-8ebf4f77 / ev-72a10c00 / ev-444c83a4

--- plans（1 条） ---
  risk_level=high  status=draft
  [0] cleanup_logs  db-01       risk=low
  [1] restart_service postgres  risk=high

--- audit_log（2 条） ---
  system  incident_created  after={state: DIAGNOSING, title, severity, dedup_key}
  model   plan_proposed     before={status: draft} after={status, risk_level: high, actions: 2, model, confidence}
```

## 5. 这张工单一共写了几张表、几行

| 表 | 行数 | 用途 |
| --- | --- | --- |
| `alerts` | 3 | 原始告警（含 raw JSONB，可回溯 Alertmanager 原文） |
| `incidents` | 1 | 工单聚合根（状态、version 乐观锁、trace） |
| `incident_alerts` | 3 | 工单 ↔ 告警（primary / symptom） |
| `incident_events` | 7 | 状态机事实来源（追加写、seq 单调） |
| `diagnoses` | 1 | 模型诊断（根因、置信度、证据、tokens、延迟） |
| `plans` | 1 | 处置方案（动作数组、风险、status=draft） |
| `audit_log` | 2 | 动作级审计（actor=system/model） |
| `approvals` / `executions` | 0 | **没有实现，所以是空的** |

## 6. 复现命令

```powershell
# 环境（Docker Desktop 起引擎后）
docker compose up -d
.\.venv\Scripts\python.exe scripts\init_db.py

# 真实链路（需要 key）
$env:DEEPSEEK_API_KEY = "<key>"
.\.venv\Scripts\python.exe -m scripts.demo_chain `
    --service db-01 --severity critical `
    --alertname NodeFilesystemSpaceFillingUp `
    --alertname DiskWriteErrors `
    --alertname UpstreamFromDBTimeouts `
    --fresh

# 把库里留下的记录整表导出
.\.venv\Scripts\python.exe scripts\trace_show.py --latest
```

## 7. 这个用例暴露的两个真实缺口

1. **工具集不够覆盖硬件故障**：如果这台机器的真实原因是**磁盘坏道/即将失效**（而不是日志没轮转），
   正确处置是"下线节点 / 换盘 / 从副本重建"，而 `policy.TOOL_RISK` 白名单里没有这类动作 ——
   模型只能从现有动作里挑一个（本次它挑的是"清理日志 + 重启"），这在真硬件故障下是**错误方案**。
   要么扩充工具集（`drain_node` / `replace_disk` 只能人工审批），要么在检测到 `SMART` 类告警时
   直接走规则兜底转人工。**这是下一步该补的**。
2. **聚合粒度偏粗**：三条同服务告警并成一张工单是对的，但当前只看 "service + 300s"，
   如果同一服务同时有两类互不相关的故障（磁盘、证书），会被强行并成一张。接入拓扑级
   （`symptom_of` 依赖关系）后才能区分"母女告警"和"恰好同时发生"。
