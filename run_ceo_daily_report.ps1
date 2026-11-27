# CEO Daily report: (optional ETL) -> v4.7.9 package -> 7-sheet workbook -> validation -> (optional) email.
#
#   .\run_ceo_daily_report.ps1 -ReportDate 2026-11-26                 # package + workbook + validation, NO email
#   .\run_ceo_daily_report.ps1 -ReportDate 2026-11-26 -RunEtl         # load the raw files in data\ first
#   .\run_ceo_daily_report.ps1 -ReportDate 2026-11-26 -SkipPackage    # re-render from an existing package
#   .\run_ceo_daily_report.ps1 -ReportDate 2026-11-26 -EmailOnly -DryRun   # reviewed workbook -> .eml drafts only
#   .\run_ceo_daily_report.ps1 -ReportDate 2026-11-26 -EmailOnly -Send     # reviewed workbook -> real Gmail send
#   (-DryRun / -Send also work in a full run, without -EmailOnly.)
#
# An existing outbox\reports workbook for the same date is never overwritten silently (it may already
# have been e-mailed): the run stops unless -Force is given, and then the old file is moved to
# outbox\reports\_superseded\ first. -OutDir renders somewhere else (e.g. a scratch folder for testing).
#
# Fail-fast: every native step is checked; any failure stops the run before the email step.
# The ETL step runs the 4 channel ETLs only (it does NOT send the staff scorecard e-mails that
# run_daily_all.ps1 sends). DB/SMTP secrets come from the environment (see .env.example).
# This file is ASCII-only on purpose (Windows PowerShell 5.1 reads BOM-less files as ANSI).
param(
    [string]$ReportDate = (Get-Date).AddDays(-1).ToString("yyyy-MM-dd"),
    [switch]$RunEtl,
    [switch]$SkipPackage,
    [switch]$DryRun,
    [switch]$Send,
    [switch]$Force,
    [switch]$EmailOnly,
    [string]$OutDir = ""
)
$ErrorActionPreference = "Stop"
Set-Location $PSScriptRoot
if ($DryRun -and $Send) { throw "Use either -DryRun or -Send, not both." }
if ($EmailOnly -and -not ($DryRun -or $Send)) { throw "-EmailOnly needs -DryRun or -Send." }
if ($EmailOnly -and ($RunEtl -or $Force)) { throw "-EmailOnly uses the existing reviewed workbook; do not combine it with -RunEtl or -Force." }
$null = [datetime]::ParseExact($ReportDate, "yyyy-MM-dd", $null)

function Assert-Step([string]$Name) {
    if ($LASTEXITCODE -ne 0) { throw "FAILED: $Name (exit code $LASTEXITCODE). Stopped; no e-mail was sent." }
    Write-Host "PASS: $Name"
}

$env:PYTHONIOENCODING = "utf-8"
$package = Join-Path $PSScriptRoot ("outbox\packages\ceo_daily_pnl_package_v4_7_9_{0}.json" -f $ReportDate)
$ddmmyyyy = ([datetime]::ParseExact($ReportDate, "yyyy-MM-dd", $null)).ToString("dd-MM-yyyy")
# "Bao cao ngay" with Vietnamese accents (U+00E1, U+00E0), NFC as the sender expects.
$reportName = "B" + [char]0x00E1 + "o c" + [char]0x00E1 + "o ng" + [char]0x00E0 + "y " + $ddmmyyyy + ".xlsx"
if (-not $OutDir) { $OutDir = Join-Path $PSScriptRoot "outbox\reports" }
$xlsx = Join-Path $OutDir $reportName
if ($EmailOnly) {
    if (-not (Test-Path $xlsx)) { throw "Reviewed workbook not found: $xlsx" }
} elseif ((Test-Path $xlsx) -and -not $Force) {
    throw "Workbook already exists (it may already have been e-mailed): $xlsx. Use -EmailOnly to e-mail it, or -Force to move it to _superseded and render again."
}

Write-Host "======================================"
Write-Host "CEO DAILY REPORT $ReportDate"
Write-Host "======================================"

if ($EmailOnly) { $SkipPackage = $true }

if ($RunEtl) {
    foreach ($name in @("ETL_DB_PASSWORD")) {
        if (-not (Get-Item "Env:$name" -ErrorAction SilentlyContinue)) { throw "Missing environment variable $name (see .env.example)." }
    }
    if (-not $env:ETL_DB_NAME) { $env:ETL_DB_NAME = "DuLieu" }
    if (-not $env:ETL_DB_USER) { $env:ETL_DB_USER = "postgres" }
    if (-not $env:ETL_DB_HOST) { $env:ETL_DB_HOST = "localhost" }
    if (-not $env:ETL_DB_PORT) { $env:ETL_DB_PORT = "5433" }
    python scripts\nhanh_etl.py;  Assert-Step "Nhanh ETL"
    python scripts\shopee_etl.py; Assert-Step "Shopee ETL"
    python scripts\tiktok_etl.py; Assert-Step "TikTok ETL"
    python scripts\mt_gt_etl.py;  Assert-Step "MT/GT ETL"
}

if (-not $SkipPackage) {
    & (Join-Path $PSScriptRoot "run_daily_pnl_v4_7_9.ps1") -ReportDate $ReportDate
    Write-Host "PASS: package v4.7.9 build + validation"
}
if (-not (Test-Path $package)) { throw "Package not found: $package" }

if (-not $EmailOnly) {
    $renderArgs = @("scripts\render_ceo_daily_workbook_v4_7_9.py", "--date", $ReportDate, "--package", $package, "--out", $xlsx)
    if ($Force) { $renderArgs += "--overwrite" }
    python @renderArgs
    Assert-Step "Workbook render"
}

python scripts\validate_ceo_daily_pnl_package_v4_7_9.py $package --sku-map config\product_sku_alias_master_v4_7_6.csv --xlsx $xlsx
Assert-Step "Workbook Top20 parity + package gates"

if ($DryRun -or $Send) {
    $sendArgs = @{ ReportDate = $ReportDate; XlsxPath = $xlsx; PackagePath = $package }
    if ($DryRun) { $sendArgs.DryRun = $true }
    & (Join-Path $PSScriptRoot "run_send_ceo_daily_individual.ps1") @sendArgs
    if ($DryRun) { Write-Host "PASS: dry-run drafts in outbox\email_drafts\ceo_daily_individual\$ReportDate" }
    else { Write-Host "PASS: e-mails sent" }
} else {
    Write-Host "Workbook ready (not e-mailed): $xlsx"
    Write-Host "Next: review it, then: .\run_ceo_daily_report.ps1 -ReportDate $ReportDate -EmailOnly -DryRun   (then -EmailOnly -Send)"
}
