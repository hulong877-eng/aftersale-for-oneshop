# aftersale_for_oneshop

单商户自营电商的**智能售后工单系统**：以工单为核心载体，覆盖「申请 → 信息核验 → 分诊 → 裁决 → 资金 / 退货履约 → 对账 → 审计」全链路。低风险申请自动办结，高风险转人工复核；LLM 仅对复杂纠纷单做多步取证并给出建议，资金放行始终由规则与人工把关。

```
Python 3.11 · FastAPI · SQLAlchemy 2.0 (async) · MySQL 8 / SQLite · Redis · RabbitMQ
APScheduler · Prometheus · Docker Compose · OpenAI 兼容 LLM 协议
```

---

## 核心能力

| 方向 | 说明 |
|---|---|
| **状态模型** | 工单采用四维正交状态（生命周期 / 处理队列 / 资金状态 / 关单结论）+ 白名单流转校验；对外仍提供单一状态视图 |
| **分诊路由** | 纯规则判定「简单 / 灰区 / 复杂」，零 LLM 成本；简单单模板化办结、灰区直接轻人工、复杂单进入 Agent 取证队列 |
| **Agent 取证** | Function Calling 按需查询订单快照、物流轨迹、买家历史、政策知识库；最多 4 步 / 6 次工具调用 / 30 秒墙钟，工具只读、身份参数由服务端注入，产出受 JSON Schema 约束的裁决建议 |
| **资损防护** | 结算额度按「订单 + 买家日」双维度原子预占，审批通过才确认、驳回即释放；单笔 / 实付 / 剩余 / 日累计四类硬上限，自动与人工通道统一走同一护栏 |
| **资金闭环** | 出款幂等（同一轮次单一 fund_id）、回调按 `callback_id` 幂等且成功态不可逆、回调丢失由对账任务收敛、失败支持人工重试 |
| **消息可靠性** | 事务性 Outbox（业务与事件同事务提交、唯一投递器、指数退避、死信）+ 消费端幂等，保证处理失败可重试、重复投递不重复执行 |
| **可观测与运维** | SLA 巡检与滞留工单看门狗、Worker 心跳与外部看护、Prometheus 指标与多级熔断、数据保留策略 |
| **审计** | 每张工单一条哈希链（seq / prev_hash / entry_hash），头指针 CAS 推进，支持逐单校验与回放 |

## 架构

```mermaid
flowchart LR
    B[买家] -->|REST| API[FastAPI 接入层\nJWT / RBAC / 限流 / 熔断]
    API -->|落库 + 登记事件| DB[(MySQL)]
    DB -->|Outbox 投递| MQ[RabbitMQ\n8 队列]
    MQ --> W[消费者 Worker\n幂等 / 隔离并发 / 延迟重试 / 死信]
    W -->|信息核验| UP1[Mock 订单 / 用户中心]
    W -->|复杂单取证| LLM[OpenAI 兼容 LLM]
    W -->|风控硬规则| W
    W -->|发起赔付| UP2[Mock 资金系统\n异步回调 + 验签]
    UP2 -.回调.-> API
    W -->|SLA / 对账 / 保留| APS[APScheduler 定时任务]
    W -->|通知| UP3[Mock 通知服务]
    API --> M[Prometheus /metrics]
```

**主链路**：创建（INIT）→ 核验（INFO_VERIFY）→ 分诊 → 风控（PROCESSING）→ 自动办结 / 人工复核 → 资金执行（FUNDING）→ 回调或对账收敛（SUCCESS_CLOSED）；退货退款在裁决后进入退货履约（RETURN_PENDING），仓库签收通过才打款。

## 目录结构

```
app/
├── api/            # 接入层：按角色路由（buyer / cs / risk / finance / admin / callback）+ RBAC
├── application/    # 应用层：用例编排（受理、申诉、证据重判）
├── domain/         # 领域层：Ticket 聚合根、四维状态机、售后申请、结算规则（零框架依赖）
├── modules/        # 业务模块：verify / triage / aijudge / agent / risk / review / fund / fulfillment / notify / ops
├── infrastructure/ # 适配层：DB / Redis / MQ / Outbox / 审计链 / 限流 / 指标 / 上游客户端
├── consumers/      # RabbitMQ Worker：队列隔离、幂等、延迟重试、死信、定时任务
└── static/ui/      # 内嵌演示前端（买家端 / 客服台 / 运营台，零构建）
migrations/         # Alembic 迁移
mock_upstream/      # Mock 订单 / 用户 / 资金 / 通知服务（支持故障注入）
scripts/            # 端到端验收、链路矩阵、评估集、演示数据、运维工具
docs/               # 需求 / 设计 / 测试 / 部署文档与 OpenAPI
deploy/             # Docker Compose / Dockerfile / 环境变量模板
```

## 快速开始

### 方式一：本地开发（SQLite + 本机 Redis）

```bash
python -m venv .venv && .\.venv\Scripts\activate      # Windows
pip install -r requirements.lock
copy deploy\.env.example .env  # 按需填写 LLM_API_KEY；不填则用确定性 Mock 裁决

alembic upgrade head
uvicorn mock_upstream.main:app --port 8001            # 订单 / 用户 / 资金 / 通知 Mock
uvicorn app.main:app --port 8000                      # API
python -m app.consumers.worker                        # 消费者 + 定时任务
```

打开 <http://127.0.0.1:8000/ui/> 即可演示；接口文档见 <http://127.0.0.1:8000/docs>。
> **Redis 是必需的**：限流、防重、分布式锁都是 fail-closed 设计（Redis 不可用时创建工单直接返回 503 `DEPENDENCY_UNAVAILABLE`），
> 这是有意为之——风控失效时宁可拒绝也不放行。无 Docker 时可先起一个便携版：
>
> ```bash
> # Windows（下载后解压到任意目录）
> redis-server.exe --port 6379
> # Linux: sudo apt install redis-server && sudo systemctl start redis
> ```


### 方式二：完整环境（MySQL + Redis + RabbitMQ）

```bash
docker compose -f deploy/docker-compose.yml up -d
# 迁移与启动方式同上，.env 中 DB_URL 指向 MySQL
```

### 验证

```bash
pytest -q                                   # 单元 / 集成 / 可靠性回归
python scripts/e2e_all_flows.py             # 链路验收矩阵（含全局不变量断言）
python scripts/e2e_local.ps1                # MySQL 端到端（A/B/C 三条资金路径）
python scripts/eval_agent.py                # Agent 评估集（一致率 / 步数 / 耗时）
```

## 演示界面

| 页面 | 路径 | 能力 |
|---|---|---|
| 买家端 | `/ui/orders.html` | 登录注册、我的订单、订单详情、三步申请售后、售后记录与详情（补证据 / 申诉 / 回填退货单号） |
| 客服工作台 | `/ui/cs.html` | 待复核队列、领取、聚合卷宗（Agent 步骤 / 证据 / 规则命中 / 审计时间线）、同意 / 驳回 / 升级 / 打标 |
| 运营台 | `/ui/ops.html` | 熔断开关、用户风险画像、资金对账报告 |

## 接口概览

| 角色 | 主要接口 |
|---|---|
| BUYER | 订单列表、创建售后（幂等）、工单列表 / 详情、补充证据、申诉、回填退货单号 |
| CS | 待办队列、领取、聚合详情、裁决提交、退货签收核验 |
| RISK | 用户风险画像、黑名单 / 薅羊毛标记、规则配置 |
| FINANCE | 资金流水、对账报告、悬单重试 / 关闭 |
| ADMIN | 熔断等级、规则配置、审计链校验 |
| 资金系统 | 回调（HMAC 验签 + 幂等签收） |

完整契约见 [docs/openapi.json](docs/openapi.json)。

## 文档

| 阶段 | 文档 |
|---|---|
| 需求与可行性分析 | [docs/01-需求与可行性分析.md](docs/01-需求与可行性分析.md) |
| 规划与立项 | [docs/02-规划与立项.md](docs/02-规划与立项.md) |
| 架构与详细设计 | [docs/03-架构与详细设计.md](docs/03-架构与详细设计.md) |
| 架构白话导读 | [docs/ARCHITECTURE-PLAIN.md](docs/ARCHITECTURE-PLAIN.md) |
| 测试与压测报告 | [docs/04-测试与压测报告.md](docs/04-测试与压测报告.md) |
| 部署与运维手册 | [docs/06-部署与运维手册.md](docs/06-部署与运维手册.md) |
| 标准逐项验收 | [docs/09-标准验收.md](docs/09-标准验收.md) |
| API 契约 | [docs/openapi.json](docs/openapi.json) |

## 设计要点

**状态与并发**
- 四维正交状态 + 白名单流转；未映射组合抛显式异常，可全表巡检。
- 工单写入走乐观锁（version 条件更新），冲突作为可重试错误交给消息重试。

**资金**
- 审批前在结算账本预占额度（订单维度累计不超实付、买家日维度不超上限），打款成功确认、驳回或退货拒收释放。
- 回调幂等维度是 `callback_id` 而非 `fund_id`：人工重试会重新出款并产生新回调，成功态不可逆。

**消息**
- 业务只 `stage_event()`（与写同事务），由唯一投递器发送；失败保留待重试，超限进死信。
- 消费端「先查后标」：处理前只读判断是否已消费，处理成功后与业务改动同事务写幂等标记，保证失败可重试。

**Agent 边界**
- 工具全部只读，参数由工单上下文注入，模型不能指定订单 / 买家身份；越权调用直接拒绝并审计。
- 循环有硬预算（步数 / 工具数 / 墙钟），任一超限即收敛为「转人工」，不重试、不猜。

**可靠性验证**
- 除单元与集成测试外，维护链路验收矩阵与全局不变量断言：滞留工单、未投递事件、死信必须为 0。

## 范围与边界（有意裁剪）

- **售后类型**：仅 `REFUND` / `RETURN_REFUND`；不做换货、补发、维修、价保
- **商品粒度**：工单按订单整体处理，无 SKU 行级退货
- **质检环节**：退货只有「签收通过 / 拒收」两档，无质检分档
- **运费**：`freight_bear` 只记账，不结算运费或理赔运费险
- **客服体系**：无排班 / 绩效 / 自动分配（领取为手动）
- **通知**：仅接 Mock 通知服务，未接短信 / 邮件 / 企微
- **身份**：买家本地账号仅用于演示，生产应替换为用户中心认证

> 复杂度预算集中在「资金安全 + 状态机 + 消息可靠性」三件事上，其余保持最小可用形态。

## 技术栈

Python 3.11 · FastAPI · Pydantic v2 · SQLAlchemy 2.0 (async) · Alembic · MySQL 8 / SQLite · Redis（令牌桶限流 / 分布式锁 / 缓存）· RabbitMQ（aio-pika，延迟重试 + DLX + 事务性 Outbox）· APScheduler · Prometheus · pytest · ruff · mypy · Docker Compose · GitHub Actions
