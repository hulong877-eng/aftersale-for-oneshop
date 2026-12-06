#!/bin/sh
# 容器入口：只有 app 服务负责迁移（worker/mock 通过 RUN_MIGRATIONS=0 跳过，避免并发迁移）
set -e

if [ "${RUN_MIGRATIONS:-0}" = "1" ]; then
  echo "[entrypoint] running database migrations ..."
  alembic upgrade head
  echo "[entrypoint] migrations done"
fi

exec "$@"
