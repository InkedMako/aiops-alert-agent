# AIOps 告警处置 Agent

告警进来先去重聚类，检索 runbook 与历史工单、调用指标/日志/变更接口取证，由模型给出**带证据的根因假设和处置方案**；
中高风险动作人工审批，执行后自动验证，失败自动回滚，全过程可审计。
模型只在「诊断」「方案」两个节点介入，其余由显式状态机控制。

设计文档：[docs/design.md](docs/design.md)

## 环境要求

| 组件 | 版本 | 备注 |
|---|---|---|
| Python | 3.11 | 本机 `C:\Program Files\Python311` |
| Docker Desktop | 需要 WSL2 后端 | 提供 Postgres(pgvector) + Redis |
| GPU | ≥ 8G 显存 | 推荐；无卡时改 OpenAI 兼容 API |

> Windows 注意：vLLM 无 Windows 原生包，RQ 依赖 `os.fork` 也不可用。本项目模型侧走 OpenAI 兼容 HTTP 接口（vLLM / Ollama / 云 API 皆可），任务队列用 arq。

## 快速开始

```powershell
# 1) 数据库与队列
powershell -ExecutionPolicy Bypass -File make.ps1 up          # = docker compose up -d

# 2) 虚拟环境（首次）
powershell -ExecutionPolicy Bypass -File make.ps1 venv

# 3) 复制配置
Copy-Item .env.example .env

# 4) 建表 + 自检（首次、或改了模型之后）
.\.venv\Scripts\python.exe scripts\init_db.py
.\.venv\Scripts\python.exe scripts\check_pg.py

# 5) 跑测试
powershell -ExecutionPolicy Bypass -File make.ps1 test

# 6) 起服务
.\.venv\Scripts\python.exe -m uvicorn app.main:app --reload --port 8090
```

健康检查与指标：

- `GET /healthz` 进程存活（不计入指标，避免探活污染 P99）
- `GET /readyz` 依赖就绪（Postgres + Redis，返回版本信息；不可用返回 503）
- `GET /metrics` Prometheus 抓取端点：`http_requests_total` / `http_request_duration_seconds` / `webhook_alerts_total` / `llm_calls_total` / `diagnose_queue_depth`

## 真实链路验证（D3/D4）

告警进来会真的落库、去重、取证、调模型、存诊断与方案。先设 key（只在进程环境里，不落盘）：

```powershell
$env:DEEPSEEK_API_KEY = "<你的 key>"
.\.venv\Scripts\python.exe -m scripts.probe_deepseek                # 先看 /v1/models 有哪些真实模型 id
.\.venv\Scripts\python.exe -m scripts.demo_chain            # 进程内直连，不需要起服务
.\.venv\Scripts\python.exe -m scripts.demo_chain --via-http # 走 POST /webhook/alertmanager
.\.venv\Scripts\python.exe -m scripts.demo_chain --fresh    # 忽略历史工单，强制新建一张做复测
```

脚本会打印：工单状态、告警明细、诊断（根因/置信度/证据 id/tokens/延迟）、方案动作与风险、
事件时间线。默认**拒绝在 `LLM_PROVIDER=mock` 或没有 key 的情况下开跑**（退出码 3/4），
这是防止拿桩数据当结论的硬闸门；只有显式 `--allow-mock` 才能离线跑通。

实测记录（2026-11-27，`deepseek-flash`）：A01 两条告警聚成 1 张工单（DiskUsageHigh 主告警 +
UpstreamTimeout 症状），模型给出根因「logrotate 30 天未执行 → app.log 12GB → 磁盘 96% →
上游超时」，引用 3 条可回查证据，置信度 0.86，prompt+completion 717 tokens，诊断延迟约 2.0s
（含网络）；方案 `cleanup_logs`（低风险）、状态停在 `PROPOSED`。走 `--via-http` 时 202 +
后台诊断同样跑通。

状态停在 `AWAITING_APPROVAL`（中/高风险）或 `PROPOSED`（低风险）：审批令牌、执行器、
验证与回滚属于 D5+，没有在这里假装做完。

## 模型后端：默认 DeepSeek 官方 API

业务代码只依赖 `app/services/llm.py` 的 `LLMClient` 与 `app/services/embeddings.py` 的 `Embedder`，**换模型不改业务代码**，只改环境变量：

| 变量 | 取值 | 说明 |
|---|---|---|
| `LLM_PROVIDER` | `deepseek`（默认） / `openai` / `mock` | `deepseek` 走官方 `POST https://api.deepseek.com/v1/chat/completions`；`openai` 走任意兼容端点 |
| `LLM_MODEL` | `deepseek-flash`（默认） | 本账号 `GET /v1/models` 实测返回 `deepseek-flash` 与 `deepseek-v4-pro`（没有 `deepseek-chat` / `deepseek4.1flash`） |
| `DEEPSEEK_API_KEY` | 无默认 | 缺少时 `build_llm()` 直接报错，不会降级成 mock |
| `EMBEDDING_PROVIDER` | `mock`（默认） / `ollama` / `openai` | 检索当前走 PG 词法（tsvector + GIN），向量侧未接真模型 |

- `mock`：只用于单测（`tests/conftest.py` 强制设置），**不参与任何验收结论**。
- 其他现成路径：
  - vLLM（Linux/WSL2 Docker，OpenAI 兼容）：`LLM_PROVIDER=openai LLM_BASE_URL=http://localhost:8000/v1`
  - 本机 Ollama：`LLM_PROVIDER=openai LLM_BASE_URL=http://localhost:11434/v1 LLM_MODEL=qwen2.5:7b-instruct-q4_K_M`

## 审批（P1）

中高风险工单会停在 `AWAITING_APPROVAL`，需要人签字；`high` 风险要**两票**。

```powershell
# 1) 准备审批人（demo 身份，生产应替换为 OIDC/JWT）
.\.venv\Scripts\python.exe scripts\seed_users.py     # alice/oncall、bob/sre、carol/manager、dave/auditor

# 2) 看谁在等审批
curl.exe http://127.0.0.1:8090/approvals/pending

# 3) 批一票（X-Actor 就是"谁批的"；high 要两个不同的人各投一票）
curl.exe -X POST "http://127.0.0.1:8090/approvals/<plan_id>/approve" `
  -H "X-Actor: alice" -H "Content-Type: application/json" -d '{\"comment\":\"同意\"}'

# 4) 驳回：一票即终结，工单升级人工
curl.exe -X POST "http://127.0.0.1:8090/approvals/<plan_id>/reject" -H "X-Actor: bob" `
  -H "Content-Type: application/json" -d '{\"comment\":\"风险太高\"}'

# 5) 超时清理（生产 cron 跑）
.\.venv\Scripts\python.exe scripts\expire_approvals.py --dry-run
```

- 令牌 = `HMAC(secret, plan_id|actions_hash|approver_id|expires_at)`，有效期 `TOKEN_TTL_S=600`；
  **库只存哈希**，明文只在票数满足时的响应里返回一次。
- 批准后只要有人改了动作，`actions_hash` 就变，`check_token` 立即失效。
- 超时不自动放行：`APPROVAL_TIMEOUT_S=900` 到点 → `ESCALATED`。
- 身份是 demo 级（`X-Actor` 头 + users 表存在性校验），**不是真鉴权**。

## 执行（P2）

审批通过后会拿到令牌；调用执行接口就按顺序执行方案的动作，成功后进入 `VERIFYING`。

```powershell
# 需要用上一步返回的 token；attempt_no 用于人工重试（幂等键随之变化）
curl.exe -X POST "http://127.0.0.1:8090/plans/<plan_id>/execute" `
  -H "Content-Type: application/json" -d '{\"token\":\"<token>\",\"attempt_no\":1}'

# 或者用脚本（低风险方案不需要 token）
.\.venv\Scripts\python.exe scripts\execute_plan.py --plan-id <plan_id>
.\.venv\Scripts\python.exe scripts\execute_plan.py --plan-id <plan_id> --token <token> --dry-run
```

- 每个动作一行 `executions`，唯一键 `sha256(incident|plan|index|target|params|attempt)`；
  同一 attempt 重复执行直接 `skipped`，人工重试才会 +1。
- 执行前拍快照；某个动作失败 → 逆序回滚**可逆**动作（`scale_out ↔ scale_in`），
  不可逆动作（`cleanup_logs` 等）标 `unrecoverable`，不假装回滚成功。
- 回滚失败 → `ESCALATED`，**不自动重试执行**。
- 失败注入：`MOCK_EXEC_FAILURE_RATE=1.0` 随机注入；要精确指定"哪一步失败"用
  `MOCK_FAIL_ACTIONS=clear_disk`（可写 `rollback:scale_in`），配合
  `scripts/demo_rollback.py --tag ok` 可复现"回滚成功"与"回滚失败"两条路径。
- 工具层：7 个工具统一契约 + 超时（读 3s / 执行 30s）+ 读类重试 1 次、执行类不重试，
  指标 `tool_calls_total` / `tool_call_duration_seconds`。

## 验证（P3）

执行成功后工单进入 `VERIFYING`，需要连续 N 次健康才判定恢复（默认 2 次、间隔 30s）。

```powershell
# 触发验证（后台执行，立即返回 202）
curl.exe -X POST http://127.0.0.1:8090/incidents/<incident_id>/verify

# 轮询结果：state=RESOLVED 说明恢复；ESCALATED 说明验证不通过（不会自动重试执行）
curl.exe http://127.0.0.1:8090/incidents/<incident_id>

# 或者脚本直跑（联调用，可缩短间隔）
.\.venv\Scripts\python.exe scripts\verify_incident.py --latest --attempts 2 --interval 1
```

- 每次检查写一条 `audit_log(action=verify_result)`；汇总写 `incidents.verification`（JSONB），
  复盘能看到"抽了几次、哪次挂的"。
- `healthy` 判定走 `tools.verify_health`；换真实健康检查只改工具层。
- 验证失败 → `ESCALATED` 并写 `escalated_reason`，**不自动重试执行**（重试要人决定、走新 attempt）。

## 指标、审计与通知（P5）

```powershell
# 一次看全：执行失败率 / 回滚成功率 / 审批时长 / 验证通过率 / 状态停留 P50/P95
curl.exe http://127.0.0.1:8090/stats
.\.venv\Scripts\python.exe scripts\stats.py

# 追责：按对象或 trace 查审计（audit_log 只追加，DB 触发器禁止 UPDATE/DELETE）
curl.exe "http://127.0.0.1:8090/audit?trace_id=<trace>&limit=50"
```

- **回滚成功率**口径：`executions.result.rollback` ∈ `ok/failed` 才进分母，`unrecoverable` 不进。
- **状态停留**来自 `incident_events` 相邻事件差值，不是估算。
- **指标不靠内存**：抓 `/metrics` 时从库里刷新 `incidents_by_state` / `incidents_inflight` /
  `diagnose_queue_depth`，进程重启不会归零。
- **通知**：`ALERT_NOTIFY_WEBHOOK` 配了就 POST 到钉钉/飞书；没配只写日志 + 审计（`notify_sent`），
  通知失败不影响处置主流程。
- **审计不可改**：`audit_log` 由触发器保护，维护脚本需要显式
  `set local app.audit_append_only = 'off'` 才能清理。

## 压测

```powershell
.\.venv\Scripts\locust.exe -f locustfile.py --host http://127.0.0.1:8090 --headless -u 50 -r 10 -t 30s --html report\locust.html
```


> `.env` 是可选的：`app/core/config.py` 里所有配置都有本地默认值（`localhost:5433` / `localhost:6380`），
> 只有要改端口、换模型地址或改 `WEBHOOK_TOKEN` 时才需要复制 `.env.example`。
> 当前会话里 `.env` 的创建被安全策略拦下（`secret.basename.env`），需要的话手动执行上面第 3 步。

## 目录

```
app/          服务主体：api / core / services / workers
    models.py       14 张表（第 7 节数据模型），含 pgvector(HNSW) 与 tsvector(GIN) 索引
    services/states.py     状态机单一事实来源：12 状态 + 17 条转移
    services/llm.py        LLM 抽象：mock（离线）/ OpenAI 兼容 HTTP
    services/embeddings.py Embedding 抽象：mock（jieba 词袋）/ Ollama / OpenAI 兼容
    services/tokenize.py   jieba 切词（词法检索与 mock embedding 共用）
    services/clustering.py 去重规则：指标族、症状抑制、服务拓扑
    services/verifier.py   验证器：连续 N 次健康才 RESOLVED，否则 ESCALATED
    services/tools.py      工具网关：统一契约、超时、读类重试/执行类不重试、失败注入
    services/approvals.py  审批：动作哈希、HMAC 令牌、双人复核、超时升级
    services/executor.py   执行器：幂等键、快照、顺序执行、失败回滚
    services/stats.py      统计口径：执行失败率/回滚成功率/审批时长/验证通过率/状态停留
    services/notify.py     通知通道：webhook 可配，未配置只写日志+审计
    core/metrics.py        Prometheus 指标与 /metrics（抓取时从库刷新状态 gauge）
config/       symptom_of.yaml（症状→根因）、topology.yaml（服务依赖图，mock CMDB）
mock/         mock 的指标、日志、变更、执行、健康接口
scenarios/    30 个评测场景 + 标注
eval/         跑批、消融、报告生成
tests/        单元测试
scripts/      init_db.py（建表 + 补列）/ check_pg.py（连通性自检）/ reap.py（僵尸工单回收）/ demo_chain.py（真实链路验证）
locustfile.py 压测脚本（告警接入 + 探活）
docs/         loadtest.md（压测说明）、roadmap.md（后五步推进计划与验收条件）
```

> 后五步（执行 / 审批 / 验证 / 回滚 / 审计）的缺口、优先级与验收条件见 [docs/roadmap.md](docs/roadmap.md)；告警去重规则见 [docs/dedup.md](docs/dedup.md)。

## 运维脚本

```powershell
.\.venv\Scripts\python.exe scripts\reap.py --dry-run    # 只列卡住的工单
.\.venv\Scripts\python.exe scripts\reap.py              # 收尾：DIAGNOSING→DEGRADED，其余→ESCALATED
.\.venv\Scripts\python.exe scripts\reap.py --stale-seconds 120
```

reaper 会写 `audit_log`（actor=system），reason 带停留时长；`DIAGNOSING` 超时转 `DEGRADED`
（可人工重试诊断），执行/验证/回滚超时转 `ESCALATED`（半途中断必须人来看现场，系统不自动重跑）。

## 已知本机环境坑

- 用户级 `PYTHONHOME` 曾指向已损坏的 miniconda3，导致任何 python 启动失败（`No module named 'encodings'`）。已删除该用户环境变量，备份在 `_env-backup\pythonhome-user.bak.txt`；`make.ps1` 里也会主动清空它。
- `make` 是 GNU Make 3.80，过老；Windows 上统一用 `make.ps1`。
- 本机没有 PowerShell 7（`pwsh` 不在 PATH），只有 Windows PowerShell 5.1，所以命令写 `powershell -ExecutionPolicy Bypass -File make.ps1 <task>`；`make.ps1` 已存为 UTF-8 with BOM，5.1 才能正确解析中文。
