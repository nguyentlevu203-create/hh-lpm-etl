param(
    [string]$ReportDate = (Get-Date).AddDays(-1).ToString("yyyy-MM-dd"),
    [ValidateSet("previous_day", "previous_week_same_day", "previous_month_same_day")]
    [string]$CompareMode = "previous_day",
    [string]$VatRates = $env:DAILY_PNL_VAT_RATES,
    [string]$SkuMap = "config\product_sku_alias_master_v4_7_6.csv",
    [string]$BundleMap = "config\bundle_component_map_v4_7_6.csv",
    [string]$GiftMaster = "config\non_revenue_gift_skus.csv",
    [string]$ConflictsFile = "config\ceo_pnl_open_conflicts_v4_7_9.csv",
    [string]$ResidualWarnRatio = "",
    [string]$RegressionAgainst = "",
    [string]$RegressionReport = "",
    [string[]]$RawReplaySummary = @(),
    [string]$Template = "",
    [string]$OutXlsx = "",
    [switch]$RequireVatRates,
    [switch]$StoreDb,
    [switch]$WithoutGrowthContext,
    [switch]$AllowMissingTargets,
    [switch]$AllowMissingInventory,
    [switch]$AllowUnmappedTop20
)
$ErrorActionPreference = "Stop"
$root = $PSScriptRoot
$builder = Join-Path $root "scripts\build_ceo_daily_pnl_package_v4_7_9.py"
$validator = Join-Path $root "scripts\validate_ceo_daily_pnl_package_v4_7_9.py"
$renderer = Join-Path $root "scripts\render_ceo_daily_top20_v4_7_8.py"
$outDir = Join-Path $root "outbox\packages"
$required = @(
    "scripts\build_ceo_daily_pnl_package_v4_7_8.py",
    "scripts\build_ceo_daily_pnl_package_v4_7_7.py",
    "scripts\build_ceo_daily_pnl_package_v4_7_6.py",
    "scripts\build_ceo_daily_pnl_package_v4_7_5.py",
    "scripts\build_ceo_daily_pnl_package_v4_7_4.py",
    "scripts\build_ceo_daily_pnl_package_v4_7_3.py",
    "scripts\build_ceo_daily_pnl_package_v4_7.py",
    "scripts\build_ceo_daily_pnl_package_v4_5.py",
    "scripts\shopee_gift_classifier_v4_7_9.py",
    "scripts\validate_ceo_daily_pnl_package_v4_7_8.py",
    "scripts\validate_ceo_daily_pnl_package_v4_7_7.py",
    "scripts\validate_ceo_daily_pnl_package_v4_7_6.py",
    "scripts\render_ceo_daily_top20_v4_7_8.py",
    "config\product_sku_alias_master_v4_7_4.csv",
    "config\bundle_component_map_v4_7_4.csv",
    $SkuMap,
    $BundleMap,
    $GiftMaster,
    $ConflictsFile
)
foreach ($rel in $required) { $p=Join-Path $root $rel; if (-not (Test-Path $p)) { throw "Missing v4.7.9 prerequisite: $p" } }
if (($Template -and -not $OutXlsx) -or ($OutXlsx -and -not $Template)) { throw "-Template and -OutXlsx must be given together" }
if (-not $env:PGHOST -and $env:ETL_DB_HOST) { $env:PGHOST=$env:ETL_DB_HOST }
if (-not $env:PGPORT -and $env:ETL_DB_PORT) { $env:PGPORT=$env:ETL_DB_PORT }
if (-not $env:PGDATABASE -and $env:ETL_DB_NAME) { $env:PGDATABASE=$env:ETL_DB_NAME }
if (-not $env:PGUSER -and $env:ETL_DB_USER) { $env:PGUSER=$env:ETL_DB_USER }
if (-not $env:PGPASSWORD -and $env:ETL_DB_PASSWORD) { $env:PGPASSWORD=$env:ETL_DB_PASSWORD }
$argsBuilder=@($builder,"--date",$ReportDate,"--compare-mode",$CompareMode,"--sku-map",$SkuMap,"--bundle-map",$BundleMap,"--gift-master",$GiftMaster,"--conflicts-file",$ConflictsFile,"--out-dir",$outDir)
if ($ResidualWarnRatio) { $argsBuilder += @("--residual-warn-ratio",$ResidualWarnRatio) }
if ($VatRates) { $argsBuilder += @("--vat-rates",$VatRates) }
if ($RequireVatRates) { $argsBuilder += "--require-vat-rates" }
if ($StoreDb) { $argsBuilder += "--store-db" }
if ($WithoutGrowthContext) { $argsBuilder += "--without-growth-context" }
if ($AllowMissingTargets) { $argsBuilder += "--allow-missing-targets" }
if ($AllowMissingInventory) { $argsBuilder += "--allow-missing-inventory" }
if ($AllowUnmappedTop20) { $argsBuilder += "--allow-unmapped-top20" }
Write-Host "Building CEO Daily P&L v4.7.9 for $ReportDate ..."
& python @argsBuilder
if ($LASTEXITCODE -ne 0) { throw "v4.7.9 builder failed with exit code $LASTEXITCODE (data_quality ERROR => can_send=false)" }
$package=Join-Path $outDir ("ceo_daily_pnl_package_v4_7_9_{0}.json" -f $ReportDate)
if ($Template) {
    & python $renderer --package $package --template $Template --out $OutXlsx
    if ($LASTEXITCODE -ne 0) { throw "v4.7.9 Top20 render failed" }
}
$argsValidator=@($validator,$package,"--sku-map",(Join-Path $root $SkuMap))
if ($RegressionAgainst) { $argsValidator += @("--regression-against",$RegressionAgainst) }
if ($RegressionReport) { $argsValidator += @("--regression-report",$RegressionReport) }
foreach ($s in $RawReplaySummary) { $argsValidator += @("--raw-replay-summary",$s) }
if ($OutXlsx) { $argsValidator += @("--xlsx",$OutXlsx) }
& python @argsValidator
if ($LASTEXITCODE -ne 0) { throw "v4.7.9 validation failed" }
Write-Host "PASS: $package"
