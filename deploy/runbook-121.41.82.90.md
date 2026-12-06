# 部署 Runbook · 121.41.82.90

> 目标机：`121.41.82.90`（Linux，需 root 或 sudo）
> 方式：单机 Docker Compose，一条命令拉起 MySQL / Redis / RabbitMQ / app / worker / mock / Prometheus
> 预计耗时：首次 5–8 分钟（含镜像构建），之后升级 1–2 分钟
> 代码仓库：https://github.com/hulong877-eng/aftersale-for-oneshop

---

## 0. 先确认三件事（不满足先解决）

登录服务器后执行：

```bash
whoami && uname -a
docker --version && docker compose version     # 没有就按第 1 步装
df -h / && free -m                             # 建议 ≥ 10G 磁盘、≥ 2G 内存
curl -sI https://github.com | head -1          # 服务器能否访问 GitHub
```

---

## 1. 装 Docker（已装可跳过）

```bash
curl -fsSL https://get.docker.com | sudo sh
sudo systemctl enable --now docker
sudo usermod -aG docker "$USER" && newgrp docker
docker compose version      # 应输出 v2.x
```

---

## 2. 拉代码

```bash
sudo mkdir -p /srv && sudo chown "$USER" /srv
cd /srv
git clone https://github.com/hulong877-eng/aftersale-for-oneshop.git
cd aftersale-for-oneshop
git log --oneline -1        # 应为 e4154be 或更新
```

> 服务器访问不了 GitHub 时：在本地打包后传上去——
> ```bash
> # 本地（Windows PowerShell）
> git archive --format=tar.gz -o aftersale.tar.gz HEAD
> scp aftersale.tar.gz root@121.41.82.90:/srv/
> # 服务器
> cd /srv && mkdir aftersale-for-oneshop && tar -xzf aftersale.tar.gz -C aftersale-for-oneshop && cd aftersale-for-oneshop
> ```

---

## 3. 生成生产配置

```bash
cd /srv/aftersale-for-oneshop/deploy
cp .env.prod.example .env

# 一次性生成三个随机密钥，直接写进 .env（下面这段可整段粘贴）
JWT=$(python3 -c "import secrets;print(secrets.token_urlsafe(48))")
CB=$(python3 -c "import secrets;print(secrets.token_urlsafe(32))")
DBP=$(python3 -c "import secrets;print(secrets.token_urlsafe(16))")
MQP=$(python3 -c "import secrets;print(secrets.token_urlsafe(16))")

sed -i "s|^JWT_SECRET=.*|JWT_SECRET=$JWT|" .env
sed -i "s|^FUND_CALLBACK_SIGN_SECRET=.*|FUND_CALLBACK_SIGN_SECRET=$CB|" .env
sed -i "s|CHANGE_ME_DB_PASSWORD|$DBP|" .env
sed -i "s|CHANGE_ME_MQ_PASSWORD|$MQP|" .env
```

**还要手动改一个**：LLM Key（否则 Agent 只能走 mock 裁决）

```bash
sed -i "s|^LLM_API_KEY=.*|LLM_API_KEY=sk-你的真实key|" .env
# 不接真实模型就保持 LLM_MOCK=false + 留空？不行——prod 下会失败，改成：
# sed -i "s|^LLM_MOCK=.*|LLM_MOCK=true|" .env
```

检查产物（不要截图外发，含密钥）：

```bash
grep -E '^(ENV|DB_URL|JWT_SECRET|LLM_MOCK|DEV_AUTH_ENABLED)=' .env
```

---

## 4. 启动

```bash
docker compose up -d --build          # 首次 5–8 分钟
docker compose ps                     # 7 个服务，app/worker/mock 应为 running
docker compose logs -f app            # 看到 "migrations done" 与 "Application startup complete"
```

`Ctrl+C` 只是退出日志查看，不影响容器运行。

---

## 5. 验证（全部通过才算成功）

```bash
curl -fsS http://127.0.0.1:8000/healthz     # {"status":"ok"}
curl -fsS http://127.0.0.1:8000/readyz      # 200；503 说明 DB/Redis 没通
curl -fsS http://127.0.0.1:8000/metrics | head -5
```

浏览器打开：`http://121.41.82.90:8000/ui/`

冒烟三步：

1. 买家登录 → 订单列表 → 申请售后 → 提交成功
2. 客服台领取 → 看卷宗 → 同意 → 状态变为「退款中/已退款」
3. 运营台 → 熔断级别正常、对账无差异

---

## 6. 放行端口（只开 8000）

```bash
sudo ufw allow 8000/tcp
sudo ufw status
```

> **千万不要**对公网开放 3306 / 6379 / 5672 / 15672：这些服务在本 compose 里没有额外认证加固。
> 需要本机访问时用 SSH 隧道：`ssh -L 3306:127.0.0.1:3306 root@121.41.82.90`

---

## 7. 日常操作

```bash
cd /srv/aftersale-for-oneshop/deploy

docker compose logs -f worker              # 消费者与定时任务
docker compose restart app worker          # 重启
docker compose down                        # 停止（数据卷保留）
docker compose down -v                     # 连数据一起删（危险）

# 备份数据库
docker compose exec -T mysql sh -c 'mysqldump -uroot -p"$MYSQL_ROOT_PASSWORD" aftersale' \
  | gzip > /srv/backup-$(date +%F).sql.gz

# 升级（app 启动会自动 alembic upgrade）
cd /srv/aftersale-for-oneshop && git pull && cd deploy && docker compose up -d --build
```

---

## 8. 出问题怎么查

| 现象 | 命令 / 原因 |
|---|---|
| `docker compose up` 构建失败 | `docker compose logs --tail=100 app`；多为网络拉不到 pip 源，可配国内镜像后重试 |
| `readyz` 503 | `docker compose logs mysql redis`；等健康检查通过（mysql 首次初始化约 30s） |
| 创建工单 503 `DEPENDENCY_UNAVAILABLE` | Redis 未就绪（限流 fail-closed）：`docker compose logs redis` |
| 页面打不开 | `sudo ufw status`、`docker compose ps` 的端口映射、云厂商安全组是否放行 8000 |
| 工单卡在「已受理」 | `docker compose logs worker`；`/metrics` 看 outbox 是否堆积 |
| 事件进死信 | `curl /admin/outbox/dead` 查看，修复后 `POST /admin/outbox/{event_id}/retry` |

**回滚**：

```bash
cd /srv/aftersale-for-oneshop
git log --oneline -5          # 找到上一个稳定提交
git checkout <commit>
cd deploy && docker compose up -d --build
```

---

## 9. 上线前安全清单

- [ ] `.env` 里 JWT / 回调 / DB / MQ 密码全部是随机串（第 3 步已生成）
- [ ] `DEV_AUTH_ENABLED=false`
- [ ] 只开 8000，其余端口不对公网
- [ ] 服务器安全组同步收紧
- [ ] 已配好每日 mysqldump（可挂 cron）
- [ ] 记下当前提交号 `git rev-parse --short HEAD`，回滚用

---

## 10. 执行完回给我这三行

```bash
git rev-parse --short HEAD
curl -s -o /dev/null -w '%{http_code}\n' http://127.0.0.1:8000/readyz
docker compose ps --format '{{.Name}} {{.State}}'
```

我据此确认部署是否真的成功，再补遗漏。

---

## 11. 服务器上已有别的服务：先共存，再考虑停

> **原则：能共存就不要停。** 停未知服务可能连带停掉别人的依赖（数据库/网关/监控），而且恢复要靠你记得原命令。

### 11.1 先摸清现状（只读，不改任何东西）

```bash
# 谁在占端口
sudo ss -tlnp | grep -E ':(80|443|8000|8001|3306|6379|5672|15672|9090)\b' || echo "目标端口都空闲"

# 有没有 docker 容器在跑
docker ps --format 'table {{.Names}}\t{{.Image}}\t{{.Ports}}\t{{.Status}}'

# 有没有 systemd 服务（非 docker 部署的服务）
systemctl list-units --type=service --state=running --no-pager | head -30
```

### 11.2 判断要不要停

| 情况 | 处理 |
|---|---|
| 占的是 **80/443**（nginx 等），我们只用 8000 | **不用停**，共存 |
| 占的是 **3306/6379/5672**（已有 MySQL/Redis/RabbitMQ） | 两种选择：①把我们的服务改到别的端口（11.3）；②直接复用已有的（11.4） |
| 占的是 **8000** | 把我们改到 18000（11.3），不动它 |
| 占的是 **9090**（Prometheus） | 把我们的 Prometheus 端口改掉，或直接注释掉该服务 |

### 11.3 共存方案：换端口 + 独立项目名（推荐）

在 `deploy/.env` 里加一行，给 compose 一个独立项目名（容器名、网络、数据卷都会自动加前缀，互不影响）：

```bash
echo 'COMPOSE_PROJECT_NAME=aftersale' >> deploy/.env
```

再改宿主机端口映射（只改左边，容器内端口不动）。`deploy/docker-compose.yml`：

```yaml
services:
  app:
    ports: ["18000:8000"]        # 原来是 8000:8000
  mock:
    ports: ["18001:8001"]
  mysql:
    ports: ["13306:3306"]
  redis:
    ports: ["16379:6379"]
  rabbitmq:
    ports: ["15673:5672", "25672:15672"]
  prometheus:
    ports: ["19090:9090"]
```

改完：

```bash
docker compose -p aftersale up -d --build
curl -s -o /dev/null -w '%{http_code}\n' http://127.0.0.1:18000/readyz
```

> 应用与依赖之间走 compose 内部网络（`mysql:3306`），所以宿主机端口改了**不影响**应用连接，只影响你在宿主机上访问它们。

### 11.4 复用已有 MySQL/Redis/RabbitMQ

如果服务器上已有稳定的 MySQL/Redis/MQ，比再跑一套更省资源。做法：

1. `deploy/.env` 把地址指向宿主机已有实例（注意 compose 里 `depends_on` 要去掉对应服务）：

```bash
DB_URL=mysql+asyncmy://aftersale:密码@host.docker.internal:3306/aftersale?charset=utf8mb4
REDIS_URL=redis://host.docker.internal:6379/0
RABBITMQ_URL=amqp://user:pass@host.docker.internal:5672/
```

2. Linux 上 `host.docker.internal` 需要在 compose 里加：

```yaml
    extra_hosts:
      - "host.docker.internal:host-gateway"
```

3. 在已有 MySQL 里建库与账号（**不要**直接给 root）：

```sql
CREATE DATABASE aftersale DEFAULT CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci;
CREATE USER 'aftersale'@'%' IDENTIFIED BY '强密码';
GRANT ALL PRIVILEGES ON aftersale.* TO 'aftersale'@'%';
FLUSH PRIVILEGES;
```

4. 迁移会由 app 容器自动执行；首次务必确认 `alembic upgrade head` 成功（`docker compose logs app`）。

### 11.5 如果确实要停掉那个服务

**只在 11.2 判定为端口冲突、且你确认它不重要时**才做。

```bash
# ① 先记下它是什么、原来怎么起的（这行一定要留档）
systemctl status <服务名> --no-pager
sudo systemctl cat <服务名> | head -40
# 或 docker 的：
docker inspect <容器名> --format '{{.Config.Cmd}} {{.HostConfig.RestartPolicy.Name}}'

# ② 优雅停止（不要用 kill -9）
sudo systemctl stop <服务名>
# 或
docker stop <容器名>

# ③ 确认端口已释放
sudo ss -tlnp | grep -E ':(8000|3306|6379|5672)\b' || echo "已释放"

# ④ 确认真的不需要开机自启时才禁用（不确定就别 disable）
# sudo systemctl disable <服务名>
```

**恢复办法**（记在便签上）：

```bash
sudo systemctl start <服务名>      # 或 docker start <容器名>
```

> 停之前问自己一句：这台机器上还有别人依赖它吗？如果答不上来，就走 11.3 共存。

### 11.6 停掉之后资源够不够

```bash
free -m && df -h /
docker stats --no-stream     # 看内存/CPU 占用
```

本套服务常驻内存约 1.2–1.6G（MySQL 400M + RabbitMQ 300M + app/worker 各 150M + 其余），2G 内存机器建议关掉或调小 MySQL 的 `innodb_buffer_pool_size`。

---

## 12. 多个服务共用同一个依赖（nginx / MySQL / Redis / RabbitMQ）

**核心结论：端口才是硬冲突，进程/容器本身不冲突。** 共享依赖分三层处理——入口共享、数据共享、运行时隔离。

### 12.1 反向代理（nginx）：一个入口分发给多个服务

不要让每个服务各占 80/443；让 nginx 唯一持有入口，按域名或路径转发。

```nginx
# /etc/nginx/conf.d/aftersale.conf
upstream aftersale_app {
    server 127.0.0.1:18000;      # 我们（宿主端口，见 11.3）
    keepalive 16;
}

server {
    listen 80;
    server_name aftersale.example.com;     # 关键：用域名区分，不要用端口区分

    client_max_body_size 8m;
    proxy_read_timeout 120s;               # Agent 取证可能几秒到几十秒，别用默认 60s

    location / {
        proxy_pass http://aftersale_app;
        proxy_http_version 1.1;
        proxy_set_header Host $host;
        proxy_set_header X-Real-IP $remote_addr;
        proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
        proxy_buffering off;               # 若以后接流式输出，必须关缓冲
    }
}
```

已有服务同理，各自一个 `server_name` / 一个 `conf.d/*.conf`，互不改动。改完 `sudo nginx -t && sudo systemctl reload nginx`（**reload 不中断现有连接，不要用 restart**）。

> 注意：本项目内嵌 UI 走同域名 `/ui/`，无需单独配置；`/metrics` 建议只允许内网访问：
> ```nginx
> location /metrics { allow 127.0.0.1; allow 10.0.0.0/8; deny all; proxy_pass http://aftersale_app; }
> ```

### 12.2 Redis：共享实例 + 逻辑隔离

一个 Redis 可被多个服务用，但要隔离 **db index 或 key 前缀**，并防止互相驱逐：

```bash
# 我们的服务用 db 1（默认是 0）
REDIS_URL=redis://:密码@127.0.0.1:6379/1
```

规则：

1. **不要 `FLUSHALL`**，只能用 `FLUSHDB` 且确认在正确的 db 上；生产建议直接禁用：`rename-command FLUSHALL ""`。
2. `maxmemory-policy` 用 `volatile-lru`（只淘汰带 TTL 的 key），本项目的限流/锁/缓存都带 TTL，不会误伤别人的持久化 key。
3. 内存吃紧时给各服务约定配额，靠 key 前缀 + 监控（`INFO memory`）盯。
4. 若对方用 db 0 且 key 无前缀，我们换 db index 是最省事的隔离；反之若必须共用 db，给本项目所有 key 加前缀（需改代码，当前未做）。

### 12.3 MySQL：共享实例 + 独立库 + 最小权限

```sql
CREATE DATABASE aftersale DEFAULT CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci;
CREATE USER 'aftersale'@'127.0.0.1' IDENTIFIED BY '强密码';
GRANT SELECT, INSERT, UPDATE, DELETE, CREATE, ALTER, INDEX, REFERENCES ON aftersale.* TO 'aftersale'@'127.0.0.1';
FLUSH PRIVILEGES;
```

要点：

- **不要共用 root**，也不要把权限给到 `*.*`（迁移需要 DDL，但只限本库）。
- 连接数：`max_connections` 是全局的，本项目 app/worker 各约 5–10 连接，先算总量再调。
- 字符集统一 `utf8mb4`，时区在同一实例内必须一致（本项目按 UTC naive 存储）。
- 大版本必须一致：本项目要求 MySQL 8（`asyncmy` + `caching_sha2_password`）。

### 12.4 RabbitMQ：共享实例 + 独立 vhost

```bash
rabbitmqctl add_vhost aftersale
rabbitmqctl add_user aftersale '强密码'
rabbitmqctl set_permissions -p aftersale aftersale ".*" ".*" ".*"
# 连接串
RABBITMQ_URL=amqp://aftersale:密码@127.0.0.1:5672/aftersale
```

- vhost 隔离队列/交换机命名空间，比只靠前缀更彻底。
- 本项目另有 `MQ_PREFIX`（`specs.py`），可用于同 vhost 内再加一层前缀——vhost + 前缀双保险，e2e 就跑在前缀 `e2e_` 下。
- 注意 `MQ_PREFIX` 是**导入期常量**，改了要重启 app 与 worker。

### 12.5 运行时依赖（Python 包）：不要共享环境

两个服务共用一套 venv 是典型的坑：A 升级 `pydantic` 会把 B 弄挂。正确做法：

- 每服务独立 venv（`/srv/a/.venv`、`/srv/b/.venv`），或各自容器；
- 版本用 lock 文件锁死（本项目用 `requirements.lock`）；
- 依赖冲突时优先拆容器，而不是在系统 Python 里凑版本。

### 12.6 共享的代价（要心里有数）

| 风险 | 说明 | 缓解 |
|---|---|---|
| 单点故障 | nginx / Redis / MySQL 挂了，两个服务一起挂 | 入口至少配进程守护；数据层做备份 |
| 升级窗口 | 共享库升级要同时考虑两个服务 | 先灰度一个服务，观察后再升另一个 |
| 资源争抢 | 一方打满连接数/内存，另一方被拖死 | 连接池上限、Redis 配额、MySQL 用户级限流 |
| 配置误伤 | 改 nginx 一处语法错，全部站点 502 | 每次 `nginx -t` 后再 reload，配置入版本库 |
| 故障定位变难 | 两个服务日志混在一起 | 日志按服务分文件/分容器，加请求 ID |

**什么时候不该共享**：数据库大版本不一致、合规要求物理隔离、一方有明显突发流量、或者任何一方不能被另一个的故障带走。
