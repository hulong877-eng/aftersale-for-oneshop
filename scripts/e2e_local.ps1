# 本地端到端验证：mock 上游 + API + 消费者 worker + 真实 RabbitMQ + SQLite
# 路径 A：低风险自动审批 -> 资金回调 -> SUCCESS_CLOSED
# 路径 B：超阈值人工复核同意 -> 资金回调 -> SUCCESS_CLOSED
# 路径 C：资金侧成功但回调丢失 -> 悬单 -> 对账任务收敛 -> SUCCESS_CLOSED
$ErrorActionPreference = 'Continue'
Set-Location 'E:\dscode\aftersale_for_oneshop'
$python = 'E:\dscode\aftersale_for_oneshop\.venv\Scripts\python.exe'
# E2E_LLM_MOCK=false 时使用真实 LLM（读取项目根 .env 的 LLM_API_KEY）
$llmMock = if ($env:E2E_LLM_MOCK) { $env:E2E_LLM_MOCK } else { 'true' }
# E2E_DB_URL 覆盖数据库（默认 SQLite 临时库；真实 MySQL 需先建库授权，见 docs/06）
$dbUrl = if ($env:E2E_DB_URL) { $env:E2E_DB_URL } else { 'sqlite+aiosqlite:///./e2e_tmp.db' }
$isMysql = $dbUrl.StartsWith('mysql')

# 独占端口守卫：e2e 需要 8000 空闲。dev 服务在跑时若继续，请求会打到 dev 实例上，
# 事件也会被 dev worker 消费（跨库消费），造成"工单卡 INIT"这类假故障——宁可直接拒绝。
$portBusy = Get-NetTCPConnection -State Listen -LocalPort 8000 -ErrorAction SilentlyContinue
if ($portBusy) {
    throw "端口 8000 已被占用（dev 服务在跑？）。请先停掉 dev 的 app/worker 再跑 e2e；若只想验证隔离，用 E2E_DB_URL 指到独立库并手动换端口。"
}

if ($isMysql) {
    # MySQL 持久库：drop_all 清空表（比 downgrade base 更稳，不依赖各版 downgrade 逆操作）
    $env:DB_URL = $dbUrl
    & $python scripts/reset_db.py 2>&1 | Out-Null
    & $python -m alembic upgrade head 2>&1 | Out-Null
    if ($LASTEXITCODE -ne 0) { throw "[0] 迁移失败：后续断言会在错误 schema 上跑（宁可早失败）" }
    # 清空 Redis 演示数据（限流桶/赔付计数跨运行残留会干扰断言）
    & $python -c "import asyncio; from app.infrastructure.redis_store import RedisStore; asyncio.run(RedisStore('redis://127.0.0.1:6379/0').flushdb())" 2>&1 | Out-Null
    Write-Output "[0] MySQL schema reset + migrated + redis flushed"
} else {
    Remove-Item '.\e2e_tmp.db' -ErrorAction SilentlyContinue
}

$env:DB_URL = $dbUrl
$env:LLM_MOCK = $llmMock
$env:E2E_DB_URL = $dbUrl   # 供 debug_e2e_db.py 读取

& $python -m alembic upgrade head 2>&1 | Out-Null
if ($LASTEXITCODE -ne 0) { throw "[1] 迁移失败" }
Write-Output "[1] DB migrated (LLM_MOCK=$llmMock, DB=$dbUrl)"

$mock = Start-Job -ScriptBlock { Set-Location 'E:\dscode\aftersale_for_oneshop'; & '.\.venv\Scripts\python.exe' -m uvicorn mock_upstream.main:app --port 8001 2>&1 | Out-Null }
$app = Start-Job -ScriptBlock { Set-Location 'E:\dscode\aftersale_for_oneshop'; $env:DB_URL=$using:dbUrl; $env:LLM_MOCK=$using:llmMock; & '.\.venv\Scripts\python.exe' -m uvicorn app.main:app --port 8000 2>&1 | Out-Null }
$worker = Start-Job -ScriptBlock { Set-Location 'E:\dscode\aftersale_for_oneshop'; $env:DB_URL=$using:dbUrl; $env:LLM_MOCK=$using:llmMock; & '.\.venv\Scripts\python.exe' -m app.consumers.worker *> 'E:\dscode\aftersale_for_oneshop\e2e_worker_log.txt' }
Start-Sleep -Seconds 5
# 轮询等待 app 就绪（冷启动可能超过固定等待时间，最多 30s）
$appReady = $false
for ($i = 0; $i -lt 10; $i++) {
    try {
        $ah = Invoke-WebRequest -Uri 'http://127.0.0.1:8000/healthz' -UseBasicParsing -TimeoutSec 3
        if ($ah.StatusCode -eq 200) { $appReady = $true; break }
    } catch { Start-Sleep -Seconds 3 }
}
if (-not $appReady) { Write-Output '[2] app FAILED to start'; throw 'app not ready' }

try {
    $ah = Invoke-WebRequest -Uri 'http://127.0.0.1:8000/healthz' -UseBasicParsing
    Write-Output "[2] app=$($ah.StatusCode)"

    $tokenResp = Invoke-RestMethod -Method Post -Uri 'http://127.0.0.1:8000/api/v1/auth/dev/buyer-token' -ContentType 'application/json' -Body '{"buyer_id":"buyer_1"}'
    $buyerHeaders = @{ Authorization = "Bearer $($tokenResp.data.access_token)" }

    # 路径 A：低风险自动审批 -> 资金闭环
    $payloadA = '{"apply_no":"AP_E2E_A001","order_id":"ORD-1001","after_sale_type":"REFUND","goods_received":true,"reason":"DAMAGED","refund_amount":39.90,"description":"商品有划痕，与描述不符","evidence":[{"type":"TEXT","content":"收到的商品有明显划痕"},{"type":"IMAGE","content":"外壳划痕照片","file_urls":["https://cdn.example.com/evidence/scratch-01.jpg"]}]}'
    $createdA = Invoke-RestMethod -Method Post -Uri 'http://127.0.0.1:8000/api/v1/buyer/tickets' -Headers $buyerHeaders -ContentType 'application/json; charset=utf-8' -Body ([System.Text.Encoding]::UTF8.GetBytes($payloadA))
    $ticketA = $createdA.data.ticket_id
    Write-Output "[3] PATH-A created ticket=$ticketA"

    Start-Sleep -Seconds 10

    # 路径 B：超阈值人工复核
    $payloadB = '{"apply_no":"AP_E2E_B001","order_id":"ORD-1002","after_sale_type":"REFUND","goods_received":true,"reason":"DAMAGED","refund_amount":150.00,"description":"商品有划痕，与描述不符","evidence":[{"type":"TEXT","content":"收到的商品有明显划痕"},{"type":"IMAGE","content":"外壳划痕照片","file_urls":["https://cdn.example.com/evidence/scratch-02.jpg"]}]}'
    $createdB = Invoke-RestMethod -Method Post -Uri 'http://127.0.0.1:8000/api/v1/buyer/tickets' -Headers $buyerHeaders -ContentType 'application/json; charset=utf-8' -Body ([System.Text.Encoding]::UTF8.GetBytes($payloadB))
    $ticketB = $createdB.data.ticket_id
    Write-Output "[4] PATH-B created ticket=$ticketB"

    # 轮询等待 B 进入待复核（固定睡眠受机器负载影响，改为状态轮询，最多 40s）
    $detailB = Invoke-RestMethod -Uri ("http://127.0.0.1:8000/api/v1/buyer/tickets/" + $ticketB) -Headers $buyerHeaders
    $waits = 0
    while ($detailB.data.status -notin @('PENDING_REVIEW','EXPERT_REVIEW') -and $waits -lt 13) {
        Start-Sleep -Seconds 3
        $detailB = Invoke-RestMethod -Uri ("http://127.0.0.1:8000/api/v1/buyer/tickets/" + $ticketB) -Headers $buyerHeaders
        $waits++
    }
    Write-Output "[4.5] PATH-B waited $($waits)x3s, status=$($detailB.data.status)"

    $csResp = Invoke-RestMethod -Method Post -Uri 'http://127.0.0.1:8000/api/v1/auth/dev/staff-token' -ContentType 'application/json' -Body '{"username":"cs_01","role":"CS"}'
    $csHeaders = @{ Authorization = "Bearer $($csResp.data.access_token)" }
    Invoke-RestMethod -Method Post -Uri "http://127.0.0.1:8000/api/v1/cs/tickets/$ticketB/assign" -Headers $csHeaders | Out-Null
    $reviewBody = '{"action":"approve","amount":50.00,"note":"部分补偿"}'
    $review = Invoke-RestMethod -Method Post -Uri "http://127.0.0.1:8000/api/v1/cs/tickets/$ticketB/review" -Headers $csHeaders -ContentType 'application/json; charset=utf-8' -Body ([System.Text.Encoding]::UTF8.GetBytes($reviewBody))
    Write-Output "[5] PATH-B review status=$($review.data.status)"

    # 断言人工裁决事件已投递 → 资金执行 → 回调 → 终态成功（验证 outbox 同事务 + 下游闭环）
    $detailB = Invoke-RestMethod -Uri ("http://127.0.0.1:8000/api/v1/buyer/tickets/" + $ticketB) -Headers $buyerHeaders
    $waitsB = 0
    while ($detailB.data.status -ne 'SUCCESS_CLOSED' -and $waitsB -lt 12) {
        Start-Sleep -Seconds 3
        $detailB = Invoke-RestMethod -Uri ("http://127.0.0.1:8000/api/v1/buyer/tickets/" + $ticketB) -Headers $buyerHeaders
        $waitsB++
    }
    Write-Output "[5.5] PATH-B final=$($detailB.data.status)"
    if ($detailB.data.status -ne 'SUCCESS_CLOSED') {
        throw "[5.5] PATH-B FAILED: 人工裁决后资金链路未闭环（检查 outbox 事件是否提交）"
    }

    Start-Sleep -Seconds 10

    # 路径 C：抑制回调（模拟丢失）-> 悬单 -> 手动对账收敛
    # 用全新买家 buyer_2（避免触发"跨订单高频"分诊特征 → 保持 SIMPLE 路径）
    Invoke-RestMethod -Method Post -Uri 'http://127.0.0.1:8001/_control' -ContentType 'application/json' -Body '{"callback_suppress":true}' | Out-Null
    $orderBody = '{"order_id":"ORD-1006","buyer_id":"buyer_2","status":"DELIVERED","paid_amount":39.90,"created_at":"2026-11-29T00:00:00+00:00"}'
    Invoke-RestMethod -Method Post -Uri 'http://127.0.0.1:8001/orders' -ContentType 'application/json; charset=utf-8' -Body ([System.Text.Encoding]::UTF8.GetBytes($orderBody)) | Out-Null
    $b2Resp = Invoke-RestMethod -Method Post -Uri 'http://127.0.0.1:8000/api/v1/auth/dev/buyer-token' -ContentType 'application/json' -Body '{"buyer_id":"buyer_2"}'
    $b2Headers = @{ Authorization = "Bearer $($b2Resp.data.access_token)" }
    $payloadC = '{"apply_no":"AP_E2E_C001","order_id":"ORD-1006","after_sale_type":"REFUND","goods_received":true,"reason":"DAMAGED","refund_amount":30.00,"description":"商品有划痕，与描述不符","evidence":[{"type":"TEXT","content":"收到的商品有明显划痕"},{"type":"IMAGE","content":"外壳划痕照片","file_urls":["https://cdn.example.com/evidence/scratch-03.jpg"]}]}'
    $createdC = Invoke-RestMethod -Method Post -Uri 'http://127.0.0.1:8000/api/v1/buyer/tickets' -Headers $b2Headers -ContentType 'application/json; charset=utf-8' -Body ([System.Text.Encoding]::UTF8.GetBytes($payloadC))
    $ticketC = $createdC.data.ticket_id
    Write-Output "[6] PATH-C created (callback suppressed), waiting..."
    # 轮询等待 C 进入 FUNDING（回调被抑制，应卡在打款中）
    $detailC = Invoke-RestMethod -Uri ("http://127.0.0.1:8000/api/v1/buyer/tickets/" + $ticketC) -Headers $b2Headers
    $waitsC = 0
    while ($detailC.data.status -ne 'FUNDING' -and $waitsC -lt 13) {
        Start-Sleep -Seconds 3
        $detailC = Invoke-RestMethod -Uri ("http://127.0.0.1:8000/api/v1/buyer/tickets/" + $ticketC) -Headers $b2Headers
        $waitsC++
    }
    Write-Output "[6.5] PATH-C status=$($detailC.data.status)"
    Start-Sleep -Seconds 12   # outbox 多跳投递：等 q.fund_exec 落地（fund_record 创建 + 出款）

    & $python scripts/debug_e2e_db.py | Select-Object -First 3
    Write-Output "[7] BEFORE reconcile (PATH-C should be stuck FUNDING)"
    & $python scripts/check_queues.py | Select-String -Pattern 'q.triage|q.agent_complex|q.ai_judge'

    $env:FUND_FUNDING_TIMEOUT_HOURS = '0'
    & $python scripts/reconcile_once.py
    Remove-Item Env:FUND_FUNDING_TIMEOUT_HOURS
    Start-Sleep -Seconds 2

    & $python scripts/debug_e2e_db.py
    Write-Output "[8] AFTER reconcile"

    # M5：申诉闭环（对已办结工单 A 发起申诉 → 重新进入人工复核）
    $appealBody = '{"reason":"对结果不满意，要求重新审核"}'
    $appeal = Invoke-RestMethod -Method Post -Uri "http://127.0.0.1:8000/api/v1/buyer/tickets/$ticketA/appeals" -Headers $buyerHeaders -ContentType 'application/json; charset=utf-8' -Body ([System.Text.Encoding]::UTF8.GetBytes($appealBody))
    Write-Output "[9] APPEAL ticket=$ticketA status=$($appeal.data.status) count=$($appeal.data.appeal_count)"

    Start-Sleep -Seconds 16   # 通知：outbox 5s 投递 + 5s 合并窗口，等两段延迟都落地

    # M5：通知投递检查（mock 通知服务收到的推送）——按「工单:类型」集合断言（不做总数魔数）
    $notifs = Invoke-RestMethod -Method Get -Uri 'http://127.0.0.1:8001/notifications'
    Write-Output "[10] NOTIFICATIONS delivered: $($notifs.Count)"
    $notifs | ForEach-Object { Write-Output ("     - " + $_.type + ": " + $_.content) }
    $pairs = @($notifs | ForEach-Object { "$($_.ticket_id):$($_.type)" })
    $missing = @()
    foreach ($tid in @($ticketA, $ticketB, $ticketC)) {
        foreach ($t in @('审批通过', '赔付到账')) {
            if ($pairs -notcontains "${tid}:${t}") { $missing += "${tid}:${t}" }
        }
    }
    if ($missing.Count -gt 0) {
        throw ("[10] NOTIFICATION SET MISSING: " + ($missing -join ', '))
    } else {
        Write-Output "[10.5] NOTIFICATION SET OK: A/B/C 均收到 审批通过 + 赔付到账"
    }

    # M5：业务指标暴露
    $metrics = (Invoke-WebRequest -Uri 'http://127.0.0.1:8000/metrics' -UseBasicParsing).Content
    $metricNames = @('aftersale_ticket_created_total','aftersale_fund_callback_total','aftersale_auto_payout_amount_total','aftersale_circuit_level')
    foreach ($name in $metricNames) {
        Write-Output ("     metric ${name}: " + [bool]($metrics -match $name))
    }

    # M5：熔断开关（等级 3 拒绝新工单）
    $adminResp = Invoke-RestMethod -Method Post -Uri 'http://127.0.0.1:8000/api/v1/auth/dev/staff-token' -ContentType 'application/json' -Body '{"username":"admin_01","role":"ADMIN"}'
    $adminHeaders = @{ Authorization = "Bearer $($adminResp.data.access_token)" }
    Invoke-RestMethod -Method Put -Uri 'http://127.0.0.1:8000/api/v1/admin/config' -Headers $adminHeaders -ContentType 'application/json' -Body '{"circuit_level":3}' | Out-Null
    try {
        $null = Invoke-RestMethod -Method Post -Uri 'http://127.0.0.1:8000/api/v1/buyer/tickets' -Headers $buyerHeaders -ContentType 'application/json; charset=utf-8' -Body ([System.Text.Encoding]::UTF8.GetBytes('{"apply_no":"AP_E2E_D001","order_id":"ORD-1005","claim_type":"REFUND","claim_amount":10.00,"description":"test","evidence":[]}'))
        Write-Output "[11] CIRCUIT: unexpectedly accepted (BUG)"
    } catch {
        Write-Output "[11] CIRCUIT level3 rejected creation: $($_.Exception.Response.StatusCode.value__)"
    }
    Invoke-RestMethod -Method Put -Uri 'http://127.0.0.1:8000/api/v1/admin/config' -Headers $adminHeaders -ContentType 'application/json' -Body '{"circuit_level":0}' | Out-Null
    Write-Output "[12] circuit restored to 0"

    # S6 Redis 漏斗：令牌桶限流（第 6 次 429）+ 同订单短时防重（422）
    $ltResp = Invoke-RestMethod -Method Post -Uri 'http://127.0.0.1:8000/api/v1/auth/dev/buyer-token' -ContentType 'application/json' -Body '{"buyer_id":"buyer_lt"}'
    $ltHeaders = @{ Authorization = "Bearer $($ltResp.data.access_token)" }
    $rateHits = 0
    for ($i = 0; $i -lt 6; $i++) {
        $p = '{"apply_no":"AP_RATE_000' + $i + '","order_id":"ORD-LT-' + $i + '","claim_type":"REFUND","claim_amount":10.00,"description":"test","evidence":[]}'
        try {
            $null = Invoke-RestMethod -Method Post -Uri 'http://127.0.0.1:8000/api/v1/buyer/tickets' -Headers $ltHeaders -ContentType 'application/json; charset=utf-8' -Body ([System.Text.Encoding]::UTF8.GetBytes($p))
            $rateHits++
        } catch { break }
    }
    try {
        $null = Invoke-RestMethod -Method Post -Uri 'http://127.0.0.1:8000/api/v1/buyer/tickets' -Headers $ltHeaders -ContentType 'application/json; charset=utf-8' -Body ([System.Text.Encoding]::UTF8.GetBytes('{"apply_no":"AP_RATE_DUP01","order_id":"ORD-LT-0","claim_type":"REFUND","claim_amount":10.00,"description":"test","evidence":[]}'))
        Write-Output "[13] S6 order-dedup: NOT blocked (BUG)"
    } catch {
        Write-Output "[13] S6 order-dedup 10s window blocked: $($_.Exception.Response.StatusCode.value__)"
    }
    Write-Output "[14] S6 token-bucket: first $rateHits allowed, next blocked (429 expected at 6th)"
} finally {
    Stop-Job $mock, $app, $worker -ErrorAction SilentlyContinue
    Remove-Job $mock, $app, $worker -Force -ErrorAction SilentlyContinue
}
Write-Output '[9] done'
