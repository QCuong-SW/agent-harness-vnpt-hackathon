<#
.SYNOPSIS
    Stage 4/5 Production Batch Launcher for Team `conflict rồi` (VNPT AI Hackathon 2026 Track 2).
.EXAMPLE
    .\scripts\run_batch.ps1 -Mode examples
    .\scripts\run_batch.ps1 -Mode examples-k3
    .\scripts\run_batch.ps1 -Mode run -BatchId b0001 -Concurrent 4
    .\scripts\run_batch.ps1 -Mode resume -BatchId b0001
    .\scripts\run_batch.ps1 -Mode pack -BatchId b0001
#>
param(
    [Parameter(Mandatory = $true)]
    [ValidateSet("preflight", "examples", "examples-k3", "run", "resume", "pack")]
    [string]$Mode,

    [string]$BatchId = "b0001",
    [int]$Concurrent = 2,
    [string]$KitDir = "D:\VNPT HACKATHON\vnptai-track2-kit-public-100\kit",
    [string]$AgentPath = "conflict_roi.agent:ConflictRoiAgent"
)

$ErrorActionPreference = "Stop"
$RepoDir = (Resolve-Path (Join-Path $PSScriptRoot "..")).Path
$PyExe = Join-Path $KitDir ".venv\Scripts\python.exe"
$Track2Exe = Join-Path $KitDir ".venv\Scripts\track2.exe"

if (-not (Test-Path $Track2Exe)) {
    throw "track2.exe not found at $Track2Exe. Run Stage 0 venv setup first."
}

$env:PYTHONPATH = $RepoDir
$env:PYTHONUTF8 = "1"
$env:PYTHONIOENCODING = "utf-8"
Push-Location $KitDir
try {
    switch ($Mode) {
        "preflight" {
            & $PyExe (Join-Path $RepoDir "scripts\preflight_check.py") --kit $KitDir --check-docker --live-llm
            & $Track2Exe doctor
        }
        "examples" {
            & $Track2Exe run -p tasks/examples --agent-import-path $AgentPath -n $Concurrent --job-name "examples-$BatchId"
            & $PyExe (Join-Path $RepoDir "scripts\analyze_job.py") (Join-Path $KitDir "jobs\examples-$BatchId")
        }
        "examples-k3" {
            & $Track2Exe run -p tasks/examples --agent-import-path $AgentPath -k 3 -n $Concurrent --job-name "examples-k3-$BatchId"
            & $PyExe (Join-Path $RepoDir "scripts\analyze_job.py") (Join-Path $KitDir "jobs\examples-k3-$BatchId")
        }
        "run" {
            & $PyExe (Join-Path $RepoDir "scripts\preflight_check.py") --kit $KitDir --check-docker
            & $Track2Exe batch run --batch-id $BatchId --agent-import-path $AgentPath -n $Concurrent
            & $PyExe (Join-Path $RepoDir "scripts\analyze_job.py") (Join-Path $KitDir "jobs\$BatchId")
            & $PyExe (Join-Path $RepoDir "scripts\inspect_trajectory.py") (Join-Path $KitDir "jobs\$BatchId") --env-file (Join-Path $KitDir ".env.team")
        }
        "resume" {
            & $Track2Exe batch resume $BatchId
            & $PyExe (Join-Path $RepoDir "scripts\analyze_job.py") (Join-Path $KitDir "jobs\$BatchId")
            & $PyExe (Join-Path $RepoDir "scripts\inspect_trajectory.py") (Join-Path $KitDir "jobs\$BatchId") --env-file (Join-Path $KitDir ".env.team")
        }
        "pack" {
            $JobPath = Join-Path $KitDir "jobs\$BatchId"
            & $PyExe (Join-Path $RepoDir "scripts\analyze_job.py") $JobPath
            & $PyExe (Join-Path $RepoDir "scripts\inspect_trajectory.py") $JobPath --env-file (Join-Path $KitDir ".env.team")
            # Never pass --team (portal binds team `conflict rồi` via logged-in account)
            & $Track2Exe submit pack $BatchId
        }
    }
}
finally {
    Pop-Location
}
