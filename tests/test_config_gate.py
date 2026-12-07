"""生产配置门禁：非 dev/test 环境启动时，默认密钥/地址/口令必须被显式覆盖。"""
import pytest

from app.core.config import FundSettings, Settings


def test_prod_rejects_all_defaults() -> None:
    with pytest.raises(ValueError) as e:
        Settings(_env_file=None, env="prod")
    msg = str(e.value)
    assert "JWT_SECRET" in msg
    assert "FUND_CALLBACK_SIGN_SECRET" in msg
    assert "DB_URL" in msg
    assert "RABBITMQ_URL" in msg
    assert "FUND_CALLBACK_BASE_URL" in msg


def test_prod_accepts_fully_overridden() -> None:
    Settings(
        _env_file=None,
        env="prod",
        jwt_secret="x" * 64,
        db_url="mysql+asyncmy://app:StrongPass@prod-db:3306/aftersale?charset=utf8mb4",
        rabbitmq_url="amqp://app:StrongPass@prod-mq:5672/",
        fund=FundSettings(
            _env_file=None,
            callback_sign_secret="real-secret",
            callback_base_url="https://pay.example.com/callback",
        ),
    )


def test_prod_rejects_dev_auth_enabled() -> None:
    with pytest.raises(ValueError) as e:
        Settings(
            _env_file=None,
            env="prod",
            jwt_secret="x" * 64,
            db_url="mysql+asyncmy://app:StrongPass@prod-db:3306/aftersale?charset=utf8mb4",
            rabbitmq_url="amqp://app:StrongPass@prod-mq:5672/",
            fund=FundSettings(
                _env_file=None,
                callback_sign_secret="real-secret",
                callback_base_url="https://pay.example.com/callback",
            ),
            dev_auth_enabled=True,
        )
    assert "DEV_AUTH_ENABLED" in str(e.value)


def test_dev_env_skips_gate() -> None:
    # 开发环境用默认值不应报错（这是本地跑测试的前提）
    Settings(_env_file=None, env="dev")
