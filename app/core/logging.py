"""结构化日志：业务日志必带 ticket_id / buyer_id / operator / risk_level / trace_id"""
import logging
import sys

_LEVELS = {"dev": logging.DEBUG, "test": logging.INFO, "prod": logging.INFO}


def setup_logging(env: str = "dev") -> None:
    handler = logging.StreamHandler(sys.stdout)
    handler.setFormatter(
        logging.Formatter(
            "%(asctime)s %(levelname)s [%(name)s] %(message)s",
            datefmt="%Y-%m-%dT%H:%M:%S%z",
        )
    )
    root = logging.getLogger()
    root.handlers.clear()
    root.addHandler(handler)
    root.setLevel(_LEVELS.get(env, logging.INFO))
    # 第三方库降噪
    for noisy in ("aiomysql", "aiopika", "aio_pika", "httpcore", "httpx"):
        logging.getLogger(noisy).setLevel(logging.WARNING)


def get_logger(name: str) -> logging.Logger:
    return logging.getLogger(name)
