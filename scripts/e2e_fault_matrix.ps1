# Fault injection matrix: verify degradation behavior under 3 upstream failure modes
# S1 order service 5xx -> ticket rejected (core dependency failure)
# S2 user profile 5xx -> forced manual review (non-core degradation)
# S3 payout failure -> FUND_FAILED suspend ticket (visible in finance reconcile)
# NOTE: keep this file ASCII-only (PowerShell reads BOM-less scripts as ANSI).
$ErrorActionPreference = 'Continue'
Set-Location 'E:\dscode\aftersale_for_oneshop'
$python = 'E:\dscode\aftersale_for_oneshop\.venv\Scripts\python.exe'

Remove-Item '.\e2e_tmp.db' -ErrorAction SilentlyContinue
$env:DB_URL = 'sqlite+aiosqlite:///./e2e_tmp.db'
$env:LLM_MOCK = 'true'

& $python -m alembic upgrade head 2>&1 | Out-Null
Write-Output '[1] DB migrated'

$mock = Start-Job -ScriptBlock { Set-Location 'E:\dscode\aftersale_for_oneshop'; & '.\.venv\Scripts\python.exe' -m uvicorn mock_upstream.main:app --port 8001 2>&1 | Out-Null }
$app = Start-Job -ScriptBlock { Set-Location 'E:\dscode\aftersale_for_oneshop'; $env:DB_URL='sqlite+aiosqlite:///./e2e_tmp.db'; $env:LLM_MOCK='true'; & '.\.venv\Scripts\python.exe' -m uvicorn app.main:app --port 8000 2>&1 | Out-Null }
$worker = Start-Job -ScriptBlock { Set-Location 'E:\dscode\aftersale_for_oneshop'; $env:DB_URL='sqlite+aiosqlite:///./e2e_tmp.db'; $env:LLM_MOCK='true'; & '.\.venv\Scripts\python.exe' -m app.consumers.worker 2>&1 | Out-Null }
Start-Sleep -Seconds 7

function New-Ticket($applyNo, $orderId, $amount) {
    $tokenResp = Invoke-RestMethod -Method Post -Uri 'http://127.0.0.1:8000/api/v1/auth/dev/buyer-token' -ContentType 'application/json' -Body '{"buyer_id":"buyer_1"}'
    $headers = @{ Authorization = "Bearer $($tokenResp.data.access_token)" }
    # UTF-8 payload built from ASCII json file template (Chinese text lives in file)
    $payloadFile = Join-Path 'scripts' 'e2e_payload.json'
    $payloadJson = [System.IO.File]::ReadAllText((Resolve-Path $payloadFile))
    $payloadJson = $payloadJson.Replace('AP_E2E_0001', $applyNo).Replace('ORD-1001', $orderId).Replace('59.90', $amount)
    Invoke-RestMethod -Method Post -Uri 'http://127.0.0.1:8000/api/v1/buyer/tickets' -Headers $headers -ContentType 'application/json; charset=utf-8' -Body ([System.Text.Encoding]::UTF8.GetBytes($payloadJson))
}

function Set-Control($body) {
    Invoke-RestMethod -Method Post -Uri 'http://127.0.0.1:8001/_control' -ContentType 'application/json' -Body $body | Out-Null
}

try {
    # S1: order service 5xx -> rejected (core dependency failure)
    Set-Control '{"order_fail_rate":1.0}'
    New-Ticket 'AP_FLT_S1_01' 'ORD-1001' '59.90' | Out-Null
    Start-Sleep -Seconds 6
    Write-Output '[2] S1 order-5xx result:'
    & $python scripts/debug_e2e_db.py

    # S2: user profile 5xx -> forced manual review (non-core degradation)
    Set-Control '{"order_fail_rate":0.0,"user_fail_rate":1.0}'
    New-Ticket 'AP_FLT_S2_01' 'ORD-1002' '59.90' | Out-Null
    Start-Sleep -Seconds 6
    Write-Output '[3] S2 user-5xx result:'
    & $python scripts/debug_e2e_db.py

    # S3: payout failure -> FUND_FAILED suspend
    Set-Control '{"user_fail_rate":0.0,"payout_fail_rate":1.0}'
    $orderBody = '{"order_id":"ORD-1005","buyer_id":"buyer_1","status":"DELIVERED","paid_amount":39.90,"created_at":"2026-11-29T00:00:00+00:00"}'
    Invoke-RestMethod -Method Post -Uri 'http://127.0.0.1:8001/orders' -ContentType 'application/json; charset=utf-8' -Body ([System.Text.Encoding]::UTF8.GetBytes($orderBody)) | Out-Null
    New-Ticket 'AP_FLT_S3_01' 'ORD-1005' '30.00' | Out-Null
    Start-Sleep -Seconds 8
    Write-Output '[4] S3 payout-fail result:'
    & $python scripts/debug_e2e_db.py
    Set-Control '{"payout_fail_rate":0.0}'

    # Finance reconcile report shows the suspend ticket
    $finResp = Invoke-RestMethod -Method Post -Uri 'http://127.0.0.1:8000/api/v1/auth/dev/staff-token' -ContentType 'application/json' -Body '{"username":"fin_01","role":"FINANCE"}'
    $finHeaders = @{ Authorization = "Bearer $($finResp.data.access_token)" }
    $report = Invoke-RestMethod -Method Get -Uri 'http://127.0.0.1:8000/api/v1/finance/reconcile' -Headers $finHeaders
    Write-Output "[5] finance reconcile: suspend=$($report.data.suspend_tickets.Count) overdue=$($report.data.overdue_funding.Count)"
} finally {
    Stop-Job $mock, $app, $worker -ErrorAction SilentlyContinue
    Remove-Job $mock, $app, $worker -Force -ErrorAction SilentlyContinue
}
Write-Output '[6] done'
