"""Prometheus 业务指标注册（docs/03 §9）"""
from prometheus_client import Counter, Gauge, Histogram

# 工单核心
ticket_created_total = Counter(
    "aftersale_ticket_created_total", "工单创建总量", ["claim_type"]
)
ticket_closed_total = Counter(
    "aftersale_ticket_closed_total", "工单办结总量", ["result", "channel"]
)  # result: approved/rejected；channel: auto/manual
pending_review_backlog = Gauge(
    "aftersale_pending_review_backlog", "人工待复核积压量"
)
suspend_tickets = Gauge("aftersale_suspend_tickets", "资金悬单数量")
expert_review_timeout_total = Counter(
    "aftersale_expert_review_timeout_total", "专家复核超时告警次数（已无更高层可升级）"
)

# 资损
auto_payout_amount_total = Counter(
    "aftersale_auto_payout_amount_total", "自动赔付金额累计"
)
manual_payout_amount_total = Counter(
    "aftersale_manual_payout_amount_total", "人工赔付金额累计"
)
fund_callback_total = Counter(
    "aftersale_fund_callback_total", "资金回调总量", ["status"]
)

# LLM
llm_call_total = Counter("aftersale_llm_call_total", "LLM 调用总量", ["outcome"])
llm_duration_seconds = Histogram(
    "aftersale_llm_duration_seconds", "LLM 调用耗时", buckets=(1, 3, 5, 10, 20, 30, 60)
)

# 熔断
circuit_level = Gauge("aftersale_circuit_level", "当前熔断等级 0-3")

# 异常分层（docs/03 §7 异常分层：业务/外部/系统/熔断）
dead_letter_total = Counter(
    "aftersale_dead_letter_total", "死信消息总量（MQ reject / outbox 死事件）", ["source"]
)
system_errors_total = Counter(
    "aftersale_system_errors_total", "系统异常计数（按分层）", ["layer"]
)  # layer: business/external/system/circuit

# LLM 评估（一致率/转人工率/错判数，评估任务每小时更新）
eval_agree_rate = Gauge("aftersale_eval_llm_agree_rate", "LLM 推荐与最终结果一致率（滚动 24h）")
eval_transfer_rate = Gauge("aftersale_eval_transfer_rate", "人工转接率（滚动 24h）")
eval_misjudge_total = Gauge("aftersale_eval_misjudge_total", "LLM 错判工单数（滚动 24h）")

# 事务性发件箱 / 卡单观测
outbox_pending = Gauge("aftersale_outbox_pending", "未投递事件数（outbox，>0 说明 MQ 投递异常）")
outbox_dead_total = Gauge("aftersale_outbox_dead_total", "死事件数（重试耗尽，待人工重投）")
init_stuck_total = Gauge("aftersale_init_stuck_total", "卡在 INIT 超过阈值的工单数")
