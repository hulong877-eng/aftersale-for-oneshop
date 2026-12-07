"""应用配置（pydantic-settings，环境变量/`.env` 可覆盖全部项）"""
from functools import lru_cache

from pydantic_settings import BaseSettings, SettingsConfigDict


class LLMSettings(BaseSettings):
    """LLM 供应商无关配置：任何 OpenAI 兼容协议服务均可接入（DeepSeek/Qwen/Ollama/OpenAI）。"""

    base_url: str = "https://api.deepseek.com/v1"
    api_key: str = ""
    model: str = "deepseek-chat"
    timeout_seconds: float = 30.0
    max_concurrency: int = 4  # 硬上限 = 模型并发配额，AI 消费池按此封顶
    enabled: bool = True  # 关闭后所有工单强制人工
    mock: bool = True  # 无 API Key 时用确定性 Mock 裁决（本地开发/演示）；接真实模型时置 false

    # ---- Agent 成本与预算护栏（D 步）----
    agent_daily_call_cap: int = 3000  # 全局当日 Agent 调用上限（0=不限）
    agent_max_steps: int = 4  # 单轮 Agent 最大步数（含工具调用与最终裁决）
    agent_max_tool_calls: int = 6  # 单轮最大工具调用次数
    agent_run_deadline_seconds: int = 30  # 单轮墙钟截止，超时收敛转人工
    global_qps: float = 5.0  # 全局限流桶容量（也是每秒补充速率）
    user_limit_per_minute: int = 20  # 单用户每分钟 LLM 调用上限（防羊毛党薅模型费）

    model_config = SettingsConfigDict(env_prefix="LLM_", env_file=".env", extra="ignore")


class RiskSettings(BaseSettings):
    """风控红线默认值（后续可被 risk_rule_config 表覆盖）"""

    single_payout_max: float = 100.0  # 单笔赔付阈值（资损红线，任何通道都不得突破）
    cs_claim_limit: float = 200.0  # 客服可自行裁决的「诉求金额」上限，超出必须主管复核
    supervisor_payout_max: float = 5000.0
    high_risk_amount: float = 3000.0  # 超过该金额的审批自动打高危标记
    blacklist_operators: str = "admin_01"  # 允许增删黑名单的账号（逗号分隔，最小权限）  # 主管单笔上限；再高须风控/财务双签
    daily_payout_max: float = 300.0  # 用户当日累计赔付上限
    appeal_max: int = 2  # 申诉次数阈值，超过升级专家
    ticket_freq_window_seconds: int = 300  # 短时间高频发起售后窗口
    ticket_freq_max: int = 5  # 窗口内最大发起次数
    auto_reject_max: float = 50.0  # 自动驳回金额上限（超过必须人工，防 LLM 误杀）
    auto_approve_max: float = 50.0  # 模板自动同意金额上限（≤ 且证据充分才自动赔付，防羊毛）
    complex_force_human: bool = True  # 复杂纠纷单（Agent 建议）一律人工裁决

    model_config = SettingsConfigDict(env_prefix="RISK_", env_file=".env", extra="ignore")


class AftersaleSettings(BaseSettings):
    """售后时效与金额边界：按诉求类型配置，避免所有商品一刀切 30 天。"""

    default_window_days: int = 30
    window_days_by_claim: dict[str, int] = {
        "REFUND": 15,
        "PARTIAL_REFUND": 30,
        "RESEND": 15,
        "CONSULT": 30,
        "COMPLAINT": 30,
    }
    max_claim_ratio: float = 1.0  # 申请金额上限 = 订单实付 × 该比例

    model_config = SettingsConfigDict(env_prefix="AFTERSALE_", env_file=".env", extra="ignore")


class FundSettings(BaseSettings):
    # 与 mock_upstream 保持一致（演示环境），生产必须覆盖
    callback_sign_secret: str = "aftersale-demo-secret"
    callback_base_url: str = "http://127.0.0.1:8000"  # 资金系统回调通知地址
    sign_tolerance_seconds: int = 300  # 回调时间戳防重放窗口
    funding_timeout_hours: int = 1  # FUNDING 超过 N 小时未回调 → 悬单对账
    reconcile_interval_seconds: int = 300  # 对账任务周期
    reconcile_batch_size: int = 100  # 每轮对账扫描上限
    payout_max_retry: int = 2  # 出款重试上限：INIT/FUND_FAILED 统一，超限转人工处置

    model_config = SettingsConfigDict(env_prefix="FUND_", env_file=".env", extra="ignore")


class Settings(BaseSettings):
    app_name: str = "aftersale_for_oneshop"
    env: str = "dev"  # dev / test / prod
    debug: bool = False

    # 基础设施（本机无 Docker 时仅 app 可启动，业务接口需 MySQL/Redis/RabbitMQ）
    db_url: str = "mysql+asyncmy://aftersale:aftersale@127.0.0.1:3306/aftersale?charset=utf8mb4"
    redis_url: str = "redis://127.0.0.1:6379/0"
    rabbitmq_url: str = "amqp://guest:guest@127.0.0.1:5672/"
    mq_enabled: bool = True  # false 时事件降级为日志发布（无 MQ 环境开发/测试用）
    # 队列/交换机前缀：多套环境（dev / e2e / CI）共用同一 RabbitMQ 时用它隔离，
    # 否则一台实例的 worker 会把另一台的事件消费掉（跨库消费 → 工单卡 INIT）。
    mq_prefix: str = ""

    # 数据保留（天）：只清已投递事件与已结束运行的 Agent 步骤；审计日志永不清理
    retention_outbox_days: int = 7
    retention_agent_step_days: int = 30
    upstream_base_url: str = "http://127.0.0.1:8001"  # Mock 订单/用户/资金/通知服务
    # 证据图片上传（单服务器落本地磁盘；生产可换对象存储，接口不变）
    upload_dir: str = "uploads"  # 相对工作目录的落盘根目录
    upload_max_mb: int = 5  # 单张图片大小上限
    # 分诊路由模式：enforce=按路由执行（LLM 只服务复杂单）；shadow=只记录路由，仍走旧 LLM 单步
    route_mode: str = "enforce"
    archive_after_days: int = 90  # 已关闭工单归档阈值（冷热分离）

    # 鉴权（默认值仅开发用，生产必须覆盖为 32+ 字节随机串）
    jwt_secret: str = "dev-only-secret-change-me-0123456789abcdef"
    jwt_expire_minutes: int = 720
    # dev 直发 token 开关：默认关闭，本地开发在 .env 显式置 true；非 dev/test 环境开启会 fail-fast
    dev_auth_enabled: bool = False
    # 买家会话时长：订单凭证验证通过后的短期 token（生产应配合短信 OTP / 店铺 SSO）
    buyer_session_minutes: int = 120

    llm: LLMSettings = LLMSettings()
    risk: RiskSettings = RiskSettings()
    aftersale: AftersaleSettings = AftersaleSettings()
    fund: FundSettings = FundSettings()

    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8", extra="ignore")

    def model_post_init(self, __context: object) -> None:
        """非开发/测试环境启动 fail-fast（含 staging）：拒绝默认密钥与 dev 直发 token。"""
        if self.env in ("dev", "test"):
            return
        problems: list[str] = []
        if "dev-only-secret" in self.jwt_secret or len(self.jwt_secret) < 32:
            problems.append("JWT_SECRET 必须替换为 32+ 字节随机串")
        if self.fund.callback_sign_secret == "aftersale-demo-secret":
            problems.append("FUND_CALLBACK_SIGN_SECRET 必须替换为真实密钥")
        if "aftersale:aftersale@" in self.db_url:
            problems.append("DB_URL 不得使用默认口令 aftersale:aftersale")
        if "guest:guest@" in self.rabbitmq_url:
            problems.append("RABBITMQ_URL 不得使用默认口令 guest:guest")
        if "127.0.0.1" in self.fund.callback_base_url or "localhost" in self.fund.callback_base_url:
            problems.append("FUND_CALLBACK_BASE_URL 必须是可公网回调的真实地址")
        if self.dev_auth_enabled:
            problems.append("非开发环境必须关闭 DEV_AUTH_ENABLED")
        if problems:
            raise ValueError("生产配置不安全：" + "；".join(problems))


@lru_cache
def get_settings() -> Settings:
    return Settings()
