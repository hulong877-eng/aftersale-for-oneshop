"""Mock 上游：内存数据 + 故障注入控制（演示/联调用，模拟订单中心/用户中心/资金系统/通知服务）"""
from datetime import UTC, datetime, timedelta
from threading import Lock


def _utcnow() -> datetime:
    return datetime.now(UTC)


def _days_ago(n: int) -> str:
    return (_utcnow() - timedelta(days=n)).isoformat()


class Control:
    """故障注入开关：POST /_control 可动态修改"""

    def __init__(self) -> None:
        self.order_timeout_seconds: float = 0.0  # >0 时订单查询先睡再回（模拟超时）
        self.order_fail_rate: float = 0.0  # 订单查询 5xx 概率
        self.user_fail_rate: float = 0.0  # 用户画像查询 5xx 概率
        self.payout_fail_rate: float = 0.0  # 资金出款失败概率
        self.callback_delay_seconds: float = 0.3  # 出款回调延迟
        self.payout_pending_forever: bool = False  # 出款后永不回调（悬单对账演示）
        self.callback_suppress: bool = False  # 出款成功但抑制回调推送（模拟回调丢失）
        self.intercept_fail_rate: float = 0.0  # 物流拦截失败概率（模拟包裹已派送）
        self.logistics_fail_rate: float = 0.0  # 物流轨迹查询 5xx 概率（Agent 工具故障演练）
        self.knowledge_fail_rate: float = 0.0  # 知识库检索 5xx 概率（Agent 工具故障演练）

    def dump(self) -> dict:
        return {k: v for k, v in self.__dict__.items()}

    def update(self, patch: dict) -> None:
        for key, value in patch.items():
            if hasattr(self, key):
                setattr(self, key, value)


MAX_NOTIFICATIONS = 1000


class Store:
    def __init__(self) -> None:
        self.lock = Lock()
        self.control = Control()
        self.orders: dict[str, dict] = {
            "ORD-1001": {
                "order_id": "ORD-1001",
                "buyer_id": "buyer_1",
                "status": "DELIVERED",
                "paid_amount": 59.90,
                "created_at": _days_ago(3),
                "sku_id": "SKU0086",
                "sku_name": "316不锈钢保温杯 500ml",
                "sign_time": _days_ago(1),
                "logistics_no": "SF1357924680",
                "phone": "13800001234",
            },
            "ORD-1002": {
                "order_id": "ORD-1002",
                "buyer_id": "buyer_1",
                "status": "PAID",
                "paid_amount": 199.00,
                "created_at": _days_ago(1),
                "sku_id": "SKU0086",
                "sku_name": "316不锈钢保温杯 500ml",
                "sign_time": None,
                "logistics_no": None,
                "phone": "13900005678",
            },
            "ORD-1003": {
                "order_id": "ORD-1003",
                "buyer_id": "buyer_2",
                "status": "DELIVERED",
                "paid_amount": 129.00,
                "created_at": _days_ago(60),  # 超过售后时效
                "sku_id": "SKU0011",
                "sku_name": "空气炸锅 5L",
                "sign_time": _days_ago(55),
                "logistics_no": "YT99887766",
                "phone": "13700001111",
            },
            "ORD-1004": {
                "order_id": "ORD-1004",
                "buyer_id": "buyer_3",
                "status": "DELIVERED",
                "paid_amount": 59.90,
                "created_at": _days_ago(2),
                "sku_id": "SKU0086",
                "sku_name": "316不锈钢保温杯 500ml",
                "sign_time": _days_ago(1),
                "logistics_no": "SF1357924681",
                "phone": "13600002222",
            },
        }
        self.users: dict[str, dict] = {
            "buyer_1": {"buyer_id": "buyer_1", "registered_at": _days_ago(700), "blacklisted": False},
            "buyer_2": {"buyer_id": "buyer_2", "registered_at": _days_ago(90), "blacklisted": False},
            "buyer_3": {"buyer_id": "buyer_3", "registered_at": _days_ago(30), "blacklisted": True},
            "buyer_4": {"buyer_id": "buyer_4", "registered_at": _days_ago(0), "blacklisted": False},
            # 验收/演示用干净买家（各自独立额度与频次窗口，避免互相干扰）
            **{
                f"buyer_{i}": {"buyer_id": f"buyer_{i}", "registered_at": _days_ago(30), "blacklisted": False}
                for i in range(5, 41)
            },
        }
        self.payouts: dict[str, dict] = {}
        self.notifications: list[dict] = []

    def register_order(self, order: dict) -> dict:
        with self.lock:
            self.orders[order["order_id"]] = order
            return order

    def register_payout(self, payout: dict) -> None:
        with self.lock:
            self.payouts[payout["fund_id"]] = payout

    def update_payout(self, fund_id: str, patch: dict) -> None:
        with self.lock:
            self.payouts.setdefault(fund_id, {}).update(patch)

    def push_notification(self, item: dict) -> None:
        with self.lock:
            self.notifications.append(item)
        # 环形上限：长期运行/压测时避免内存无限增长（演示只看最近 1000 条）
        del self.notifications[:-MAX_NOTIFICATIONS]


store = Store()
