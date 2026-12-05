"""SQLAlchemy 模型：与设计文档第 7 节数据模型一一对应。

约定
----
- 主键 UUID 由数据库 ``gen_random_uuid()`` 生成（pgcrypto/pg13+ 内置）。
- 所有时间列都带时区（``timestamptz``），业务侧统一用 UTC 存放。
- 枚举型字段先落成 TEXT + CHECK 约束，状态机允许的取值集中在
  ``app.services.states`` 里维护，避免 Python 枚举与 DDL 两处漂移。
- 向量列统一 1024 维（bge-m3），检索索引在 6.3 节：向量用 HNSW cosine，
  词法用 ``search_tsv`` + GIN。
"""

from __future__ import annotations

import uuid
from datetime import datetime

from pgvector.sqlalchemy import Vector
from sqlalchemy import (
    ARRAY,
    Boolean,
    CheckConstraint,
    DateTime,
    Float,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB, TSVECTOR
from sqlalchemy.dialects.postgresql import UUID as PGUUID
from sqlalchemy.orm import Mapped, mapped_column

from app.db import Base
from app.services.states import (
    EXECUTION_STATUS,
    RISK_LEVELS,
    STATES,
    TERMINAL_STATES,
)

EMBEDDING_DIM = 1024

INCIDENT_STATES = tuple(STATES)


def _uuid_pk() -> Mapped[uuid.UUID]:
    return mapped_column(
        PGUUID(as_uuid=True),
        primary_key=True,
        server_default=text("gen_random_uuid()"),
    )


def _created_at() -> Mapped[datetime]:
    return mapped_column(DateTime(timezone=True), nullable=False, server_default=text("now()"), index=True)


class Alert(Base):
    """原始告警（Alertmanager 逐条落库，保存 raw 便于回溯）。"""

    __tablename__ = "alerts"

    id: Mapped[uuid.UUID] = _uuid_pk()
    fingerprint: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    service: Mapped[str] = mapped_column(String(128), nullable=False, index=True)
    alertname: Mapped[str] = mapped_column(String(128), nullable=False)
    # 指标族（disk/memory/network/...）：时间窗级去重要求"同服务 + 同族"才合并
    family: Mapped[str | None] = mapped_column(String(32), index=True)
    severity: Mapped[str] = mapped_column(String(16), nullable=False)
    labels: Mapped[dict] = mapped_column(JSONB, nullable=False, default=dict)
    starts_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    # 告警恢复时间：resolved 通知到达后由 6.1 的"告警恢复"流程回填
    ends_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    status: Mapped[str] = mapped_column(String(24), nullable=False, default="firing")
    raw: Mapped[dict] = mapped_column(JSONB, nullable=False, default=dict)
    # 接入层生成的 trace_id：同一批告警共用一个，便于把告警和后续诊断/执行串起来
    trace_id: Mapped[str | None] = mapped_column(String(64), index=True)
    created_at: Mapped[datetime] = _created_at()


class Incident(Base):
    """工单（事件）：一次处置的聚合根，状态机在 6.2 节。"""

    __tablename__ = "incidents"
    __table_args__ = (
        CheckConstraint(f"state IN {INCIDENT_STATES}", name="ck_incidents_state"),
        Index("ix_incidents_dedup_key_created", "dedup_key", "created_at"),
        # 同一指纹在同一时刻只能有一张"还活着"的工单：两个并发请求都判断"没有已有工单"时，
        # 由这个部分唯一索引兜住，后写的一方拿到 IntegrityError 后改成并入。
        Index(
            "uq_incidents_open_dedup",
            "dedup_key",
            unique=True,
            postgresql_where=text(f"state NOT IN {tuple(sorted(TERMINAL_STATES))!r}"),
        ),
    )

    id: Mapped[uuid.UUID] = _uuid_pk()
    title: Mapped[str] = mapped_column(String(255), nullable=False)
    severity: Mapped[str] = mapped_column(String(16), nullable=False)
    state: Mapped[str] = mapped_column(String(32), nullable=False, default="RECEIVED", index=True)
    # 乐观锁版本号：状态转移用 UPDATE ... WHERE version = :expected 保证并发安全
    version: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    dedup_key: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    created_at: Mapped[datetime] = _created_at()
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=text("now()")
    )
    resolved_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    escalated_reason: Mapped[str | None] = mapped_column(Text)
    # 最近一次验证的汇总（尝试次数、每次是否健康、判定结果），供复盘与评测使用
    verification: Mapped[dict | None] = mapped_column(JSONB)
    # 创建该工单的那次接入请求；同一工单后续的诊断/执行都继承它
    trace_id: Mapped[str | None] = mapped_column(String(64), index=True)


class IncidentAlert(Base):
    """工单与告警的多对多关联：primary（触发源）/ symptom（伴随症状）。"""

    __tablename__ = "incident_alerts"

    incident_id: Mapped[uuid.UUID] = mapped_column(
        PGUUID(as_uuid=True), ForeignKey("incidents.id", ondelete="CASCADE"), primary_key=True
    )
    alert_id: Mapped[uuid.UUID] = mapped_column(
        PGUUID(as_uuid=True), ForeignKey("alerts.id", ondelete="CASCADE"), primary_key=True
    )
    relation: Mapped[str] = mapped_column(String(16), nullable=False, default="symptom")


class IncidentEvent(Base):
    """状态转移事件（追加写）：审计与回放的唯一事实来源。"""

    __tablename__ = "incident_events"
    __table_args__ = (UniqueConstraint("incident_id", "seq", name="uq_incident_events_seq"),)

    id: Mapped[uuid.UUID] = _uuid_pk()
    incident_id: Mapped[uuid.UUID] = mapped_column(
        PGUUID(as_uuid=True), ForeignKey("incidents.id", ondelete="CASCADE"), nullable=False, index=True
    )
    seq: Mapped[int] = mapped_column(Integer, nullable=False)
    from_state: Mapped[str | None] = mapped_column(String(32))
    to_state: Mapped[str] = mapped_column(String(32), nullable=False)
    event: Mapped[str] = mapped_column(String(64), nullable=False)
    payload: Mapped[dict] = mapped_column(JSONB, nullable=False, default=dict)
    created_at: Mapped[datetime] = _created_at()


class Diagnosis(Base):
    """模型输出的一次诊断：evidence 必须可追溯到工具返回。"""

    __tablename__ = "diagnoses"

    id: Mapped[uuid.UUID] = _uuid_pk()
    incident_id: Mapped[uuid.UUID] = mapped_column(
        PGUUID(as_uuid=True), ForeignKey("incidents.id", ondelete="CASCADE"), nullable=False, index=True
    )
    root_cause: Mapped[str] = mapped_column(Text, nullable=False)
    confidence: Mapped[float] = mapped_column(Float, nullable=False, default=0.0)
    evidence: Mapped[list] = mapped_column(JSONB, nullable=False, default=list)
    model: Mapped[str] = mapped_column(String(128), nullable=False)
    prompt_tokens: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    completion_tokens: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    latency_ms: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    # 这次模型调用的 trace，用于把 token 花费与一次告警请求对上
    trace_id: Mapped[str | None] = mapped_column(String(64), index=True)
    created_at: Mapped[datetime] = _created_at()


class Plan(Base):
    """处置方案：actions 是有序数组，多动作执行语义见 6.7 blockquote。"""

    __tablename__ = "plans"
    __table_args__ = (CheckConstraint(f"risk_level IN {RISK_LEVELS}", name="ck_plans_risk_level"),)

    id: Mapped[uuid.UUID] = _uuid_pk()
    diagnosis_id: Mapped[uuid.UUID] = mapped_column(
        PGUUID(as_uuid=True), ForeignKey("diagnoses.id", ondelete="CASCADE"), nullable=False, index=True
    )
    actions: Mapped[list] = mapped_column(JSONB, nullable=False, default=list)
    risk_level: Mapped[str] = mapped_column(String(16), nullable=False)
    status: Mapped[str] = mapped_column(String(24), nullable=False, default="draft")
    # 整单动作哈希：审批令牌绑它，防止"批完再改方案"
    actions_hash: Mapped[str | None] = mapped_column(String(64))
    # 需要几票：medium=1，high=2（文档 6.6 的双人审批）
    required_approvals: Mapped[int] = mapped_column(
        Integer, nullable=False, default=1, server_default=text("1")
    )
    trace_id: Mapped[str | None] = mapped_column(String(64), index=True)
    created_at: Mapped[datetime] = _created_at()


class Approval(Base):
    """审批记录：token_hash 只存哈希，令牌明文只在签发时返回一次。"""

    __tablename__ = "approvals"

    id: Mapped[uuid.UUID] = _uuid_pk()
    plan_id: Mapped[uuid.UUID] = mapped_column(
        PGUUID(as_uuid=True), ForeignKey("plans.id", ondelete="CASCADE"), nullable=False, index=True
    )
    # 审批人身份（RBAC），由 users 表校验角色
    approver_id: Mapped[uuid.UUID | None] = mapped_column(PGUUID(as_uuid=True), ForeignKey("users.id"))
    decision: Mapped[str] = mapped_column(String(16), nullable=False)  # approved / rejected
    comment: Mapped[str | None] = mapped_column(Text)
    token_hash: Mapped[str | None] = mapped_column(String(128))
    # 批准那一刻的方案哈希：执行器拿它和当前方案比对，防止"批完改动作"
    plan_hash: Mapped[str | None] = mapped_column(String(64))
    expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    trace_id: Mapped[str | None] = mapped_column(String(64), index=True)
    created_at: Mapped[datetime] = _created_at()


class Execution(Base):
    """单动作执行记录：idempotency_key 唯一，重复投递直接命中原记录。"""

    __tablename__ = "executions"
    __table_args__ = (
        CheckConstraint(f"status IN {EXECUTION_STATUS}", name="ck_executions_status"),
        Index("ix_executions_plan_action", "plan_id", "action_index"),
    )

    id: Mapped[uuid.UUID] = _uuid_pk()
    plan_id: Mapped[uuid.UUID] = mapped_column(
        PGUUID(as_uuid=True), ForeignKey("plans.id", ondelete="CASCADE"), nullable=False
    )
    action_index: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    idempotency_key: Mapped[str] = mapped_column(String(128), nullable=False, unique=True)
    target: Mapped[str | None] = mapped_column(String(255))
    status: Mapped[str] = mapped_column(String(24), nullable=False, default="pending")
    # 执行前快照，用于失败回滚
    snapshot: Mapped[dict] = mapped_column(JSONB, nullable=False, default=dict)
    result: Mapped[dict] = mapped_column(JSONB, nullable=False, default=dict)
    started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    trace_id: Mapped[str | None] = mapped_column(String(64), index=True)


class AuditLog(Base):
    """审计日志：高危动作、审批、回滚都要留痕，trace_id 串联一次请求。"""

    __tablename__ = "audit_log"
    __table_args__ = (Index("ix_audit_log_object", "object_type", "object_id"),)

    id: Mapped[uuid.UUID] = _uuid_pk()
    trace_id: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    actor: Mapped[str] = mapped_column(String(64), nullable=False)
    action: Mapped[str] = mapped_column(String(64), nullable=False)
    object_type: Mapped[str] = mapped_column(String(32), nullable=False)
    object_id: Mapped[str] = mapped_column(String(64), nullable=False)
    before: Mapped[dict | None] = mapped_column(JSONB)
    after: Mapped[dict | None] = mapped_column(JSONB)
    reason: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = _created_at()


class User(Base):
    """审批与高危动作的身份来源（RBAC）。"""

    __tablename__ = "users"

    id: Mapped[uuid.UUID] = _uuid_pk()
    name: Mapped[str] = mapped_column(String(64), nullable=False, unique=True)
    role: Mapped[str] = mapped_column(String(16), nullable=False, default="oncall")
    active: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    created_at: Mapped[datetime] = _created_at()


class Runbook(Base):
    """运维手册：RAG 的静态知识侧。"""

    __tablename__ = "runbooks"

    id: Mapped[uuid.UUID] = _uuid_pk()
    title: Mapped[str] = mapped_column(String(255), nullable=False)
    content: Mapped[str] = mapped_column(Text, nullable=False)
    service: Mapped[str | None] = mapped_column(String(128), index=True)
    tags: Mapped[list | None] = mapped_column(ARRAY(String))
    version: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    embedding: Mapped[list[float] | None] = mapped_column(Vector(EMBEDDING_DIM))
    search_tsv: Mapped[str | None] = mapped_column(TSVECTOR)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=text("now()")
    )


class KBIncidentCase(Base):
    """历史工单快照（知识库侧，与业务 incidents 解耦，允许批量导入）。"""

    __tablename__ = "kb_incident_cases"

    id: Mapped[uuid.UUID] = _uuid_pk()
    source_incident_id: Mapped[str | None] = mapped_column(String(64))
    title: Mapped[str] = mapped_column(String(255), nullable=False)
    service: Mapped[str | None] = mapped_column(String(128), index=True)
    root_cause: Mapped[str] = mapped_column(Text, nullable=False)
    actions: Mapped[list] = mapped_column(JSONB, nullable=False, default=list)
    resolved_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = _created_at()
    embedding: Mapped[list[float] | None] = mapped_column(Vector(EMBEDDING_DIM))
    search_tsv: Mapped[str | None] = mapped_column(TSVECTOR)


class Scenario(Base):
    """评测场景（与 scenarios/*.json 对齐，便于跑批落库复现）。"""

    __tablename__ = "scenarios"

    id: Mapped[str] = mapped_column(String(16), primary_key=True)
    category: Mapped[str] = mapped_column(String(32), nullable=False, index=True)
    alerts: Mapped[list] = mapped_column(JSONB, nullable=False, default=list)
    mock_data: Mapped[dict] = mapped_column(JSONB, nullable=False, default=dict)
    ground_truth: Mapped[dict] = mapped_column(JSONB, nullable=False, default=dict)
    noise: Mapped[dict | None] = mapped_column(JSONB)


class EvalRun(Base):
    """跑批结果：一次场景执行一行，metrics 存结构化指标。"""

    __tablename__ = "eval_runs"

    id: Mapped[uuid.UUID] = _uuid_pk()
    scenario_id: Mapped[str] = mapped_column(
        String(16), ForeignKey("scenarios.id", ondelete="CASCADE"), nullable=False, index=True
    )
    incident_id: Mapped[uuid.UUID | None] = mapped_column(PGUUID(as_uuid=True))
    passed: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    metrics: Mapped[dict] = mapped_column(JSONB, nullable=False, default=dict)
    created_at: Mapped[datetime] = _created_at()


# 向量 / 词法索引：pgvector 0.8 支持 HNSW，维度 1024 低于 2000 上限可直接建
Index(
    "ix_runbooks_embedding_hnsw",
    Runbook.embedding,
    postgresql_using="hnsw",
    postgresql_with={"m": 16, "ef_construction": 64},
    postgresql_ops={"embedding": "vector_cosine_ops"},
)
Index(
    "ix_kb_incident_cases_embedding_hnsw",
    KBIncidentCase.embedding,
    postgresql_using="hnsw",
    postgresql_with={"m": 16, "ef_construction": 64},
    postgresql_ops={"embedding": "vector_cosine_ops"},
)
Index("ix_runbooks_tsv_gin", Runbook.search_tsv, postgresql_using="gin")
Index("ix_kb_incident_cases_tsv_gin", KBIncidentCase.search_tsv, postgresql_using="gin")
