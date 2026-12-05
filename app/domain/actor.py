"""操作者值对象：领域/应用层不依赖接入层类型（消除 app.api.deps 反向依赖）"""
from dataclasses import dataclass

from app.domain.enums import OperatorRole


@dataclass(frozen=True, slots=True)
class Actor:
    user_id: str
    role: OperatorRole

    @property
    def is_system(self) -> bool:
        return self.role == OperatorRole.SYSTEM_AGENT


SYSTEM = Actor("system_agent", OperatorRole.SYSTEM_AGENT)
