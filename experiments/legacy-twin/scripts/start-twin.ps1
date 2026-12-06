# Windows PowerShell 5.1 一键启动与脱敏诊断包采集脚本（允许由 AI 调用）
# 注意：严格兼容 Windows PowerShell 5.1，不使用 pwsh 7 专属语法。
param(
    [string]$ConfigPath = "demo-app\src\main\resources\demo-twin.properties",
    [string]$DiagDir = "diagnostics",
    [switch]$DryRun,
    [switch]$Online
)

$ErrorActionPreference = "Stop"
$RootDir = Split-Path -Parent $PSScriptRoot
Push-Location $RootDir

$StubProc = $null
try {
    Write-Output "[1/4] Running pre-start safety guard (LOOPBACK / scheduler / discovery)..."
    python scripts\collect_diagnostics.py --check-config $ConfigPath
    if ($LASTEXITCODE -ne 0) {
        Write-Error "Pre-start safety guard rejected startup. Aborting."
        exit 1
    }

    if (-not (Test-Path $DiagDir)) {
        New-Item -ItemType Directory -Path $DiagDir | Out-Null
    }
    $LogFile = Join-Path $DiagDir "startup.log"
    $StubLog = Join-Path $DiagDir "stubs.log"
    $CountsFile = Join-Path $DiagDir "stub-counts.json"

    $ExitCode = 0
    if ($DryRun) {
        "DRY_RUN_OK host=LOOPBACK" | Out-File -FilePath $LogFile -Encoding utf8
    } else {
        Write-Output "[2/4] Starting local 7-channel LOOPBACK stubs..."
        $StubProc = Start-Process -FilePath "python" -ArgumentList "stubs\multi_channel_stubs.py" -RedirectStandardOutput $StubLog -PassThru -NoNewWindow
        Start-Sleep -Seconds 2

        Write-Output "[3/4] Running Java 8 synthetic twin build & E2E via Maven..."
        $ErrorActionPreference = "Continue"
        if ($Online) {
            & mvn test *> $LogFile
            $ExitCode = $LASTEXITCODE
        } else {
            & mvn -o -s settings-offline.xml test *> $LogFile
            $ExitCode = $LASTEXITCODE
        }
        $ErrorActionPreference = "Stop"

        try {
            $resp = Invoke-WebRequest -UseBasicParsing -Uri "http://localhost:19000/admin/counts" -TimeoutSec 2
            $resp.Content | Out-File -FilePath $CountsFile -Encoding utf8
        } catch {
            "{}" | Out-File -FilePath $CountsFile -Encoding utf8
        }
    }

    Write-Output "[4/4] Collecting sanitized diagnostic bundle..."
    if (Test-Path $CountsFile) {
        python scripts\collect_diagnostics.py --collect --log $LogFile --out-dir $DiagDir --counts-json $CountsFile --exit-code $ExitCode
    } else {
        python scripts\collect_diagnostics.py --collect --log $LogFile --out-dir $DiagDir --exit-code $ExitCode
    }
    exit $ExitCode
} finally {
    if ($StubProc -ne $null -and -not $StubProc.HasExited) {
        Stop-Process -Id $StubProc.Id -Force -ErrorAction SilentlyContinue
    }
    Pop-Location
}
