# Windows PowerShell 5.1 一键启动与脱敏诊断包采集脚本（允许由 AI 调用）
# 注意：严格兼容 Windows PowerShell 5.1，不使用 pwsh 7 专属语法。
param(
    [string]$ConfigPath = "demo-app\src\main\resources\demo-twin.properties",
    [string]$DiagDir = "diagnostics",
    [switch]$DryRun
)

$ErrorActionPreference = "Stop"
$RootDir = Split-Path -Parent $PSScriptRoot
Push-Location $RootDir

try {
    Write-Output "[1/3] Running pre-start safety guard (LOOPBACK / scheduler / discovery)..."
    python scripts\collect_diagnostics.py --check-config $ConfigPath
    if ($LASTEXITCODE -ne 0) {
        Write-Error "Pre-start safety guard rejected startup. Aborting."
        exit 1
    }

    $LogFile = Join-Path $DiagDir "startup.log"
    if (-not (Test-Path $DiagDir)) {
        New-Item -ItemType Directory -Path $DiagDir | Out-Null
    }

    $ExitCode = 0
    if ($DryRun) {
        "DRY_RUN_OK host=LOOPBACK" | Out-File -FilePath $LogFile -Encoding utf8
    } else {
        Write-Output "[2/3] Starting synthetic twin via Maven test/run..."
        try {
            mvn -o -s settings-offline.xml test -Dtwin.stubs.running=false *> $LogFile
            $ExitCode = $LASTEXITCODE
        } catch {
            $_ | Out-String | Out-File -FilePath $LogFile -Append -Encoding utf8
            $ExitCode = 1
        }
    }

    Write-Output "[3/3] Collecting sanitized diagnostic bundle..."
    python scripts\collect_diagnostics.py --collect --log $LogFile --out-dir $DiagDir --exit-code $ExitCode
    exit $ExitCode
} finally {
    Pop-Location
}
