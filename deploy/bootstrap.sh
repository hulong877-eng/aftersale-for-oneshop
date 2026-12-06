#!/usr/bin/env bash
# 一键部署：生成 .env（不存在时）→ 构建镜像 → 启动 → 等就绪 → 打印状态
# 用法（在仓库根目录或任意位置）：bash deploy/bootstrap.sh
set -euo pipefail

cd "$(dirname "$0")/.."
ROOT="$(pwd)"
echo "[bootstrap] 仓库目录: $ROOT"

command -v docker >/dev/null 2>&1 || { echo "[bootstrap] 未安装 docker"; exit 1; }
docker compose version >/dev/null 2>&1 || { echo "[bootstrap] 缺少 docker compose 插件"; exit 1; }

if [ ! -f deploy/.env ]; then
  echo "[bootstrap] 生成 deploy/.env（随机密钥，演示用配置）"
  cp deploy/.env.prod.example deploy/.env
  python3 - <<'PY'
import re, secrets
from pathlib import Path

path = Path("deploy/.env")
text = path.read_text(encoding="utf-8")
jwt = secrets.token_urlsafe(48)
cb = secrets.token_urlsafe(32)

repl = {
    "ENV": "dev",                     # 演示环境：允许 dev 直发 token
    "DEBUG": "false",
    "DEV_AUTH_ENABLED": "true",
    # 与 compose 内的 mysql/rabbitmq 默认账号保持一致
    "DB_URL": "mysql+asyncmy://aftersale:aftersale@mysql:3306/aftersale?charset=utf8mb4",
    "RABBITMQ_URL": "amqp://guest:guest@rabbitmq:5672/",
    "JWT_SECRET": jwt,
    "FUND_CALLBACK_SIGN_SECRET": cb,
    # 不接真实模型也能跑：走确定性 mock 裁决
    "LLM_MOCK": "true",
    "LLM_API_KEY": "",
}

out = []
for line in text.splitlines():
    key = line.split("=", 1)[0] if "=" in line else ""
    out.append(f"{key}={repl[key]}" if key in repl else line)
path.write_text("\n".join(out) + "\n", encoding="utf-8")
print("[bootstrap] .env 已生成（密钥随机）")
PY
else
  echo "[bootstrap] deploy/.env 已存在，跳过生成"
fi

echo "[bootstrap] 构建并启动（首次约 5-8 分钟）"
docker compose -f deploy/docker-compose.yml up -d --build

echo "[bootstrap] 等待 app 就绪 ..."
for i in $(seq 1 60); do
  code=$(curl -s -o /dev/null -w '%{http_code}' http://127.0.0.1:8000/readyz || true)
  if [ "$code" = "200" ]; then
    echo "[bootstrap] readyz=200，部署成功"
    break
  fi
  sleep 5
  [ "$i" = "60" ] && { echo "[bootstrap] 等待超时，查看日志：docker compose -f deploy/docker-compose.yml logs --tail=80 app"; }
done

docker compose -f deploy/docker-compose.yml ps
echo "[bootstrap] 访问 http://<服务器IP>:8000/ui/"
