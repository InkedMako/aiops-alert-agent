from functools import lru_cache
from typing import Literal

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    """全部配置项，来源优先级：环境变量 > .env > 默认值。"""

    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8", extra="ignore")

    database_url: str = "postgresql+asyncpg://alert:alert@localhost:5433/alert"
    redis_url: str = "redis://localhost:6380/0"

    # 模型侧：默认直连 DeepSeek 官方 API。provider=mock 只留给单测，不参与任何验收结论
    # openai 兼容 vLLM / Ollama(/v1) / 其他云 API，只依赖 base_url
    llm_provider: Literal["mock", "deepseek", "openai"] = "deepseek"
    llm_base_url: str = "https://api.deepseek.com/v1"
    llm_model: str = "deepseek-flash"
    llm_api_key: str = ""
    # DEEPSEEK_API_KEY 环境变量走这里，避免把 key 写进配置文件
    deepseek_api_key: str = ""
    llm_timeout_s: float = 120.0
    llm_max_concurrency: int = 4
    # 诊断节点最多尝试次数：超时/输出非法才重试，不会重试到"猜对"为止
    llm_max_attempts: int = 2
    # deepseek-flash 是推理模型：reasoning_tokens 也算在 max_tokens 里，
    # 1024 会被推理吃掉导致 content 为空/截断，这里给足余量
    llm_max_tokens: int = 2048

    # Embedding：mock 用 jieba 词袋哈希（确定性、无语义模型），ollama 走 /api/embed
    embedding_provider: Literal["mock", "ollama", "openai"] = "mock"
    embedding_model: str = "bge-m3"
    embedding_dim: int = 1024
    embedding_base_url: str = "http://127.0.0.1:11434"
    embedding_timeout_s: float = 30.0

    log_level: str = "INFO"
    webhook_token: str = "dev-token"

    # 去重与抑制
    dedup_window_s: int = 300

    # 验证器：连续 N 次健康、间隔 M 秒
    verify_attempts: int = 2
    verify_interval_s: float = 30.0

    # 审批
    approval_timeout_s: int = 900
    token_ttl_s: int = 600
    # 审批令牌 HMAC 密钥。demo 给默认值；生产必须从环境变量注入并定期轮换
    approval_secret: str = "dev-approval-secret-change-me"

    scenario_timeout_s: float = 300.0

    # ---- 工具网关（6.4）----
    tool_timeout_read_s: float = 3.0
    tool_timeout_search_s: float = 2.0
    tool_timeout_exec_s: float = 30.0
    tool_timeout_verify_s: float = 5.0
    # mock 工具的人为延迟与失败率：只有能注入失败，"回滚成功率"才测得出来
    mock_tool_latency_ms: int = 50
    mock_exec_failure_rate: float = 0.0
    mock_exec_delay_ms: int = 300
    mock_rollback_failure_rate: float = 0.0
    # 定向失败注入：逗号分隔的工具名（可用 rollback:scale_in 这种带前缀的），给演示/联调用
    mock_fail_actions: str = ""

    # 通知通道：留空 = 只写日志/审计（不联网）；配了就 POST 到钉钉/飞书机器人
    alert_notify_webhook: str = ""

    cors_origins: list[str] = Field(default_factory=list)


@lru_cache
def get_settings() -> Settings:
    return Settings()
