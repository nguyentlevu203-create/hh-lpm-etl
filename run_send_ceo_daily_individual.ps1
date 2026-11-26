param(
    [Parameter(Mandatory=$true)]
    [string]$ReportDate,

    [Parameter(Mandatory=$true)]
    [string]$XlsxPath,

    [Parameter(Mandatory=$false)]
    [string]$RecipientsCsv = ".\config\ceo_daily_email_recipients.csv",

    # Optional only for backwards compatibility: defaults to, and must equal,
    # outbox\packages\ceo_daily_pnl_package_v4_7_9_<ReportDate>.json.
    [Parameter(Mandatory=$false)]
    [string]$PackagePath = "",

    [switch]$DryRun,
    [switch]$ValidateOnly,
    # Duplicate-send guard only. Never bypasses ETL/package/workbook gates.
    [switch]$Force,
    # Developer preview: .eml files even if gates FAIL. No SMTP path.
    [switch]$PreviewUnsafe,

    [Parameter(Mandatory=$false)]
    [string]$OnlyEmail = ""
)

$ErrorActionPreference = "Stop"

# Native exit codes are NOT caught by $ErrorActionPreference in PowerShell 5.1;
# check $LASTEXITCODE immediately after every python call.
function Assert-LastExitCode {
    param(
        [Parameter(Mandatory=$true)]
        [string]$StepName
    )

    if ($LASTEXITCODE -ne 0) {
        throw "$StepName failed with exit code $LASTEXITCODE"
    }
}

try {
    if ($ReportDate -notmatch '^\d{4}-\d{2}-\d{2}$') {
        throw "ReportDate must be YYYY-MM-DD, got: $ReportDate"
    }

    $scriptPath = ".\scripts\send_ceo_daily_excel_individual.py"
    $preflightPath = ".\scripts\ceo_send_preflight.py"
    foreach ($p in @($scriptPath, $preflightPath)) {
        if (-not (Test-Path $p)) {
            throw "Missing sender script: $p"
        }
    }
    if (-not (Test-Path $XlsxPath)) {
        throw "Missing Excel report: $XlsxPath"
    }
    if (-not (Test-Path $RecipientsCsv)) {
        throw "Missing recipients CSV: $RecipientsCsv"
    }

    # PACKAGE IS MANDATORY: the sender is never called without --package.
    $canonicalPackage = ".\outbox\packages\ceo_daily_pnl_package_v4_7_9_$ReportDate.json"
    if (-not $PackagePath) {
        $PackagePath = $canonicalPackage
    }
    if (-not (Test-Path $PackagePath)) {
        throw "Missing package JSON: $PackagePath"
    }
    $resolvedPackage = (Resolve-Path $PackagePath).Path
    if (-not (Test-Path $canonicalPackage) -or $resolvedPackage -ne (Resolve-Path $canonicalPackage).Path) {
        throw "Package must be $canonicalPackage for ReportDate $ReportDate, got: $PackagePath"
    }

    # READ-ONLY PREFLIGHT before the sender: ETL freshness + package + workbook.
    & python $preflightPath --date $ReportDate --package $PackagePath --xlsx $XlsxPath
    if (-not $PreviewUnsafe) {
        Assert-LastExitCode "CEO email preflight (ETL_GATE/PACKAGE_GATE/WORKBOOK_GATE)"
    }

    $pyArgs = @(
        $scriptPath,
        "--date", $ReportDate,
        "--xlsx", $XlsxPath,
        "--recipients", $RecipientsCsv,
        "--package", $PackagePath
    )

    if ($DryRun) {
        $pyArgs += "--dry-run"
    }
    if ($ValidateOnly) {
        $pyArgs += "--validate-only"
    }
    if ($Force) {
        $pyArgs += "--force"
    }
    if ($PreviewUnsafe) {
        $pyArgs += "--preview-unsafe"
    }
    if ($OnlyEmail) {
        $pyArgs += @("--only-email", $OnlyEmail)
    }

    & python @pyArgs
    Assert-LastExitCode "CEO email sender"
}
catch {
    Write-Host "CEO EMAIL BLOCKED/FAILED: $($_.Exception.Message)"
    exit 1
}

exit 0
