# Windows PowerShell 5.1 one-click startup and sanitized diagnostics script (AI-callable).
# Strictly compatible with Windows PowerShell 5.1 (no pwsh 7+ syntax, pure ASCII comments).
param(
    [string]$ConfigPath = "demo-app\src\main\resources\demo-twin.properties",
    [string]$DiagDir = "diagnostics",
    [switch]$DryRun,
    [switch]$Online,
    [string]$FaultSwitch = ""
)

$ErrorActionPreference = "Stop"
[Console]::OutputEncoding = [System.Text.UTF8Encoding]::new($false)
$OutputEncoding = [System.Text.UTF8Encoding]::new($false)
$RootDir = Split-Path -Parent $PSScriptRoot
Push-Location $RootDir

$StubProc = $null
try {
    $ConfigFullPath = (Resolve-Path $ConfigPath).Path
    Write-Output "[1/4] Running pre-start safety guard (LOOPBACK / scheduler / discovery)..."
    python scripts\collect_diagnostics.py --check-config $ConfigFullPath
    if ($LASTEXITCODE -ne 0) {
        Write-Error "Pre-start safety guard rejected startup. Aborting."
        exit 1
    }

    if (-not (Test-Path $DiagDir)) {
        New-Item -ItemType Directory -Path $DiagDir | Out-Null
    }
    $LogFile = Join-Path $DiagDir "startup.log"
    $StubLog = Join-Path $DiagDir "stubs.log"
    $StubErrLog = Join-Path $DiagDir "stubs-err.log"
    $CountsFile = Join-Path $DiagDir "stub-counts.json"

    $ExitCode = 0
    if ($DryRun) {
        "DRY_RUN_OK host=LOOPBACK" | Out-File -FilePath $LogFile -Encoding utf8
    } else {
        # Pre-startup port availability check for admin (19000) and 7 stub channels (19001..19007)
        $RequiredPorts = @(19000, 19001, 19002, 19003, 19004, 19005, 19006, 19007)
        foreach ($Port in $RequiredPorts) {
            $TcpClient = New-Object System.Net.Sockets.TcpClient
            try {
                $Async = $TcpClient.BeginConnect("127.0.0.1", $Port, $null, $null)
                $Connected = $Async.AsyncWaitHandle.WaitOne(150, $false)
                if ($Connected -and $TcpClient.Connected) {
                    Write-Warning ("Port LOOPBACK:{0} is already in use before stub startup." -f $Port)
                }
            } catch {
                # Expected when port is free
            } finally {
                $TcpClient.Close()
            }
        }

        Write-Output "[2/4] Starting local 7-channel LOOPBACK stubs..."
        $StubProc = Start-Process -FilePath "python" `
            -ArgumentList "stubs\multi_channel_stubs.py" `
            -RedirectStandardOutput $StubLog `
            -RedirectStandardError $StubErrLog `
            -PassThru -NoNewWindow

        # Poll /admin/health on 127.0.0.1 instead of fixed sleep
        $StubReady = $false
        for ($i = 0; $i -lt 60; $i++) {
            try {
                $HealthResp = Invoke-WebRequest -UseBasicParsing -Uri "http://127.0.0.1:19000/admin/health" -TimeoutSec 2
                if ($HealthResp.StatusCode -eq 200) {
                    $StubReady = $true
                    break
                }
            } catch {
                Start-Sleep -Milliseconds 250
            }
        }
        if (-not $StubReady) {
            Write-Error "Local 7-channel stubs failed to become healthy on LOOPBACK:19000."
            exit 1
        }

        Write-Output "[3/4] Running Java 8 synthetic twin build & E2E via Maven..."
        $MvnArgs = @()
        if (-not $Online) {
            $MvnArgs += "-o"
            $MvnArgs += "-s"
            $MvnArgs += "settings-offline.xml"
        }
        $env:MAVEN_OPTS = "-Dfile.encoding=UTF-8"
        $MvnArgs += "test"
        $MvnArgs += "-Dfile.encoding=UTF-8"
        $MvnArgs += ("-Dtwin.config.file={0}" -f $ConfigFullPath)
        if ($FaultSwitch -ne "") {
            $MvnArgs += ("-D{0}=true" -f $FaultSwitch)
        }

        $ErrorActionPreference = "Continue"
        & mvn @MvnArgs 2>&1 | Out-File -FilePath $LogFile -Encoding utf8
        $ExitCode = $LASTEXITCODE
        $ErrorActionPreference = "Stop"

        try {
            $resp = Invoke-WebRequest -UseBasicParsing -Uri "http://127.0.0.1:19000/admin/counts" -TimeoutSec 5
            $resp.Content | Out-File -FilePath $CountsFile -Encoding utf8
        } catch {
            Write-Warning ("Failed to fetch stub counts from LOOPBACK:19000: {0}" -f $_.Exception.Message)
            '{"counts_unavailable":true,"error":"fetch_failed"}' | Out-File -FilePath $CountsFile -Encoding utf8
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
