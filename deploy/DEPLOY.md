# 部署手册（单机 Docker Compose）

> 目标：一台 Linux 服务器（推荐 2C4G，Ubuntu 22.04），一条命令拉起全部依赖与应用。
> 适用场景：演示 / 内网单机部署。生产多实例需要额外的负载均衡与 MQ 高可用方案，不在本手册范围。

---

## 一、服务器准备

```bash
# 1. 安装 Docker 与 compose 插件（Ubuntu 示例）
curl -fsSL https://get.docker.com | sh
sudo usermod -aG docker $USER && newgrp docker
docker compose version

# 2. 放行端口（只需对外暴露 8000；其余端口建议只在本机/内网）
sudo ufw allow 8000/tcp
```

> 不要对公网暴露 3306 / 6379 / 5672 / 15672：它们没有认证加固。

## 二、拉代码与配置

```bash
git clone https://github.com/hulong877-eng/aftersale-for-oneshop.git
cd aftersale-for-oneshop/deploy

cp .env.prod.example .env
# 必须修改：DB_URL 密码、RABBITMQ_URL 密码、JWT_SECRET、LLM_API_KEY、FUND_CALLBACK_SIGN_SECRET
vim .env
```

生成随机密钥：

```bash
python3 -c "import secrets;print(secrets.token_urlsafe(48))"
```

## 三、启动

```bash
docker compose up -d --build
docker compose ps
docker compose logs -f app        # 观察 alembic 迁移与启动
```

`app` 容器启动时会先执行 `alembic upgrade head`（`RUN_MIGRATIONS=1`），worker 与 mock 不执行，避免并发迁移。

## 四、验证

```bash
curl -fsS http://127.0.0.1:8000/healthz        # {"status":"ok"}
curl -fsS http://127.0.0.1:8000/readyz         # 依赖探活（DB 必须通）
curl -fsS http://127.0.0.1:8000/metrics | head # Prometheus 指标
```

浏览器打开 `http://<服务器IP>:8000/ui/`：买家端、客服台、运营台。

冒烟路径：

1. 买家登录 → 订单列表 → 申请售后 → 提交
2. 客服台领取 → 看卷宗 → 同意 → 观察状态流转
3. 运营台确认熔断级别正常、对账无差异

## 五、日常运维

```bash
docker compose logs -f worker          # 消费者 + 定时任务
docker compose restart app worker      # 重启
docker compose down                    # 停止（保留数据卷）
docker compose down -v                 # 连数据一起删（危险）
```

**数据备份**（MySQL）：

```bash
docker compose exec mysql mysqldump -uroot -p"$MYSQL_ROOT_PASSWORD" aftersale \
  | gzip > backup-$(date +%F).sql.gz
```

**升级**：

```bash
git pull
cd deploy && docker compose up -d --build   # app 重启时自动迁移
```

## 六、排障速查

| 现象 | 排查 |
|---|---|
| `readyz` 返回 503 | DB 未就绪：`docker compose logs mysql`，确认健康检查通过 |
| 创建工单返回 503 `DEPENDENCY_UNAVAILABLE` | Redis 不可用（限流/防重是 fail-closed 设计）：`docker compose logs redis` |
| 工单停在「已受理」 | `docker compose logs worker`；查看 outbox 是否堆积（`/metrics` 的 outbox 指标） |
| 事件进死信 | 管理接口 `GET /admin/outbox/dead` 查看，修复后 `POST /admin/outbox/{event_id}/retry` |
| 页面样式错乱 | 浏览器缓存：静态资源带版本号，强制刷新一次 |

## 七、安全清单（上线前逐条确认）

- [ ] `JWT_SECRET` / `FUND_CALLBACK_SIGN_SECRET` / DB / MQ 密码全部换掉
- [ ] `DEV_AUTH_ENABLED=false`（prod 环境开启会直接启动失败，这是有意的）
- [ ] 只暴露 8000；3306/6379/5672/15672 不对外
- [ ] 服务器开启自动安全更新；定期 `docker compose pull` 更新基础镜像
- [ ] 备份任务已配置（上面第五节的 mysqldump 可挂 cron）

---

## 八、备用方案：无 Docker（systemd + 本机 MySQL/Redis/RabbitMQ）

适用于服务器装不了 Docker 的情况：

```bash
# 1. 依赖
sudo apt install -y python3.11 python3.11-venv mysql-server redis-server rabbitmq-server

# 2. 代码与虚拟环境
git clone https://github.com/hulong877-eng/aftersale-for-oneshop.git /srv/aftersale
cd /srv/aftersale && python3.11 -m venv .venv && .venv/bin/pip install -r requirements.lock

# 3. 配置
cp deploy/.env.prod.example .env   # 改 DB_URL 指向 127.0.0.1、Redis/RabbitMQ 本机地址
.venv/bin/alembic upgrade head

# 4. systemd 单元（app 与 worker 各一份）
sudo tee /etc/systemd/system/aftersale-app.service >/dev/null <<'EOF'
[Unit]
Description=aftersale app
After=network.target mysql.service redis-server.service rabbitmq-server.service

[Service]
WorkingDirectory=/srv/aftersale
EnvironmentFile=/srv/aftersale/.env
ExecStart=/srv/aftersale/.venv/bin/uvicorn app.main:app --host 0.0.0.0 --port 8000
Restart=always

[Install]
WantedBy=multi-user.target
EOF

sudo systemctl daemon-reload
sudo systemctl enable --now aftersale-app
```

worker 单元同上，把 `ExecStart` 换成 `.venv/bin/python -m app.consumers.worker`，单元名改为 `aftersale-worker`。

> 迁移只跑一次（`.venv/bin/alembic upgrade head`），不要放进两个服务的 `ExecStart`，否则并发迁移会互相锁表。

---

## 九、改代码后怎么最快生效（不必每次重建镜像）

镜像把代码烤进去了，`rebuild` 一次几分钟。开发/演示期用**挂载 + 热重载**：

```bash
cd /home/admin/aftersale-for-oneshop
docker compose -f deploy/docker-compose.yml -f deploy/docker-compose.dev.yml up -d app worker mock
```

- `app` 容器挂载宿主 `./app`，`uvicorn --reload` 监听改动 → **改完保存即生效**；
- `worker` 也挂载源码，但没有 reload → 改完执行 `docker compose -f deploy/docker-compose.yml -f deploy/docker-compose.dev.yml restart worker`；
- 只改前端（`app/static/ui/*.html`）连重启都不用，浏览器强刷即可。

同步代码到服务器（GitHub 克隆不通时的可行路径）：

```bash
curl -sL -o /tmp/code.tgz https://codeload.github.com/hulong877-eng/aftersale-for-oneshop/tar.gz/refs/heads/main
rm -rf /tmp/code && mkdir -p /tmp/code && tar xzf /tmp/code.tgz -C /tmp/code --strip-components=1
cp -r /tmp/code/app /tmp/code/deploy /home/admin/aftersale-for-oneshop/
```

**什么时候必须重建镜像**：改了 `pyproject.toml`（依赖）、`Dockerfile`、`migrations/` 的新迁移（迁移本身要跑 `alembic upgrade head`，见下）。

迁移不用重建镜像：

```bash
docker compose -f deploy/docker-compose.yml exec app alembic upgrade head
```
