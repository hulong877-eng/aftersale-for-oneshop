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
