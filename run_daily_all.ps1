$ErrorActionPreference = "Stop"

Set-Location $PSScriptRoot

# =========================
# CREDENTIALS
# Must already be set in the environment (e.g. loaded from a local .env
# that is never committed — see .env.example). This script no longer
# hardcodes any DB/SMTP secret.
# =========================
foreach ($name in @("ETL_DB_PASSWORD", "SMTP_USER", "SMTP_PASSWORD")) {
    if (-not (Get-Item -Path "Env:$name" -ErrorAction SilentlyContinue)) {
        throw "Missing required environment variable `$env:$name. Set it before running run_daily_all.ps1 (see .env.example)."
    }
}
if (-not $env:ETL_DB_NAME) { $env:ETL_DB_NAME = "DuLieu" }
if (-not $env:ETL_DB_USER) { $env:ETL_DB_USER = "postgres" }
if (-not $env:ETL_DB_HOST) { $env:ETL_DB_HOST = "localhost" }
if (-not $env:ETL_DB_PORT) { $env:ETL_DB_PORT = "5433" }
if (-not $env:SMTP_HOST) { $env:SMTP_HOST = "smtp.gmail.com" }
if (-not $env:SMTP_PORT) { $env:SMTP_PORT = "587" }
if (-not $env:SMTP_FROM_EMAIL) { $env:SMTP_FROM_EMAIL = $env:SMTP_USER }
if (-not $env:SMTP_FROM_NAME) { $env:SMTP_FROM_NAME = "Hệ thống báo cáo LPM" }

# =========================
# REPORT DATE
# Không set REPORT_DATE để script tự lấy ngày hiện tại - 1
# =========================
Remove-Item Env:REPORT_DATE -ErrorAction SilentlyContinue

# =========================
# LOG FILE
# =========================
$logDir = "logs"
if (!(Test-Path $logDir)) {
    New-Item -ItemType Directory -Path $logDir | Out-Null
}

$today = Get-Date -Format "yyyy-MM-dd_HH-mm-ss"
$logFile = "logs\daily_run_$today.log"

# =========================
# FAIL-FAST
# Windows PowerShell 5.1 does NOT stop on a native command's non-zero exit
# code, even with $ErrorActionPreference = "Stop". Every native step must be
# checked immediately after it runs, before any other native command can
# overwrite $LASTEXITCODE. A failed critical step stops the pipeline: later
# ETLs do not run and NO email is sent (no fallback to the previous load).
# =========================
$CriticalSteps = @("DB check", "Nhanh ETL", "Shopee ETL", "TikTok ETL", "MT/GT ETL")
$PassedSteps = New-Object System.Collections.Generic.List[string]

function Assert-LastExitCode {
    param(
        [Parameter(Mandatory=$true)]
        [string]$StepName
    )

    if ($LASTEXITCODE -ne 0) {
        throw "CRITICAL step failed: $StepName, exit code $LASTEXITCODE"
    }
    $PassedSteps.Add($StepName)
    Write-Host "PASS: $StepName"
}

Start-Transcript -Path $logFile -Append

$pipelineExitCode = 1
try {
    Write-Host "======================================"
    Write-Host "START DAILY ETL + GMAIL REPORT"
    Write-Host "Time: $(Get-Date)"
    Write-Host "======================================"

    Write-Host "Checking DB connection..."
    python -c "import os, psycopg2; conn=psycopg2.connect(dbname=os.getenv('ETL_DB_NAME'), user=os.getenv('ETL_DB_USER'), password=os.getenv('ETL_DB_PASSWORD'), host=os.getenv('ETL_DB_HOST'), port=os.getenv('ETL_DB_PORT')); print('DB OK'); conn.close()"
    Assert-LastExitCode "DB check"

    Write-Host "Running Nhanh ETL..."
    python scripts\nhanh_etl.py
    Assert-LastExitCode "Nhanh ETL"

    Write-Host "Running Shopee ETL..."
    python scripts\shopee_etl.py
    Assert-LastExitCode "Shopee ETL"

    Write-Host "Running TikTok ETL..."
    python scripts\tiktok_etl.py
    Assert-LastExitCode "TikTok ETL"

    Write-Host "Running MT/GT ETL..."
    python scripts\mt_gt_etl.py
    Assert-LastExitCode "MT/GT ETL"

    # EMAIL HARD GATE: independent of the throws above, refuse to send unless
    # every critical step is recorded as passed in this run.
    $missingSteps = @($CriticalSteps | Where-Object { -not $PassedSteps.Contains($_) })
    if ($missingSteps.Count -gt 0) {
        throw "EMAIL GATE: critical steps not passed: $($missingSteps -join ', '). Emails NOT sent."
    }

    Write-Host "Sending Gmail reports..."
    $env:DRY_RUN="0"
    python scripts\send_staff_scorecard_emails.py
    Assert-LastExitCode "Staff scorecard email"

    Write-Host "======================================"
    Write-Host "DONE DAILY ETL + GMAIL REPORT"
    Write-Host "Time: $(Get-Date)"
    Write-Host "Log file: $logFile"
    Write-Host "======================================"
    $pipelineExitCode = 0
}
catch {
    Write-Host "======================================"
    Write-Host "PIPELINE FAILED: $($_.Exception.Message)"
    Write-Host "Passed steps: $($PassedSteps -join ', ')"
    Write-Host "Pipeline stopped. No later step and no email ran after the failure."
    Write-Host "Log file: $logFile"
    Write-Host "======================================"
    $pipelineExitCode = 1
}
finally {
    Stop-Transcript
}

exit $pipelineExitCode