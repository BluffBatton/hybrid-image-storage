param(
    [Parameter(Mandatory=$true)][ValidateSet('inventory','load','fault','central')][string]$Action,
    [ValidatePattern('^[a-zA-Z0-9][a-zA-Z0-9_.-]{0,60}$')][string]$RunId='stand',
    [ValidateSet('pilot','measurement')][string]$Series='pilot',
    [ValidateSet('postgres','ipfs','oracle')][string]$Fault='ipfs',
    [ValidateSet('evm','centralized')][string]$Architecture='evm',
    [ValidateSet('ram','mixed')][string]$Mode='ram',
    [int]$Clients=2, [int]$Seconds=2, [int]$Warmup=1, [int]$Minimum=10,
    [int]$Repeat=1, [int]$Seed=42, [int]$OracleFixtures=2,
    [switch]$BrowserEvidence
)
$ErrorActionPreference='Stop'
Set-Location (Resolve-Path (Join-Path $PSScriptRoot '../..'))
if ((git branch --show-current) -ne 'feature/lab4-experiments') { throw 'Use the Lab 4 worktree' }
$project='hybrid-lab4-experiments'
$envFile='.env.lab4-experiments'
$spec=@('--env-file',$envFile,'-p',$project,'-f','docker-compose.yml','-f','experiments/stand/compose.yml')
$store=Join-Path $PWD 'runtime/lab4'
$containerIds=@(docker ps -a --filter "label=com.docker.compose.project=$project" --format '{{.ID}}')
if ($LASTEXITCODE -ne 0 -or $containerIds.Count -lt 7) { throw 'Experimental project is not available' }

function Execute([string[]]$Arguments) {
    docker compose @spec exec @Arguments
    if ($LASTEXITCODE -ne 0) { throw "Lab 4 fixture command failed with exit $LASTEXITCODE" }
}

if ($Action -eq 'inventory') {
    $out=Join-Path $store "$RunId-docker.json"
    if (Test-Path -LiteralPath $out) { throw 'Inventory file already exists' }
    $services=@(docker inspect --format '{{json .Name}}|{{json .Image}}|{{json .State.Status}}|{{.HostConfig.CpusetCpus}}|{{.HostConfig.Memory}}|{{.HostConfig.MemorySwap}}|{{json .Mounts}}' @containerIds)
    $info=docker info --format '{{json .NCPU}}|{{json .MemTotal}}|{{.OperatingSystem}}'
    $stats=@(docker stats --no-stream --format '{{json .}}')
    $network=@(docker network ls --filter "label=com.docker.compose.project=$project" --format '{{.Name}}')
    $versions=@(docker version --format '{{.Server.Version}}'; docker compose version)
    @{
        utc=[DateTimeOffset]::UtcNow.ToString('o')
        services=$services
        docker=$info
        stats=$stats
        networks=$network
        versions=$versions
    } | ConvertTo-Json -Depth 6 | Set-Content -LiteralPath $out -Encoding UTF8
    return
}

$prefix=@('--series',$Series,'--repeat',"$Repeat",'--seed',"$Seed")
$secretArguments=@()
if ($Architecture -eq 'centralized' -or $Action -eq 'central') {
    $env:LAB4_CENTRAL_AUTH=(Get-Content -LiteralPath $envFile | Where-Object { $_.StartsWith('LAB4_CENTRAL_AUTH=') }).Substring('LAB4_CENTRAL_AUTH='.Length)
    $secretArguments=@('-e','LAB4_CENTRAL_AUTH')
}
if ($Action -eq 'central') {
    Execute (@('-T')+$secretArguments+@('runner','python','-m','experiments.run','--run-id',$RunId)+$prefix+@('centralized'))
    return
}

if ($Action -eq 'load') {
    $lastLoadPath=Join-Path $store 'lab402-last-load.json'
    if ($Series -eq 'measurement') {
        $watch=[Diagnostics.Stopwatch]::StartNew()
        $readyCount=0
        $expectedDeployment=if (Test-Path 'materials/lab4-checkpoint/health-after.json') {
            (Get-Content 'materials/lab4-checkpoint/health-after.json' -Raw | ConvertFrom-Json).deployment_id
        } else { $null }
        $probe=Join-Path $store "$RunId-readiness.jsonl"
        if (Test-Path -LiteralPath $probe) { throw 'Readiness sample file already exists' }
        if ($expectedDeployment -and (Test-Path -LiteralPath $lastLoadPath)) {
            $previous=Get-Content -LiteralPath $lastLoadPath -Raw | ConvertFrom-Json
            if ($previous.architecture -eq 'evm' -and $previous.mode -eq 'mixed' -and $previous.clients -ge 100) {
                docker compose @spec restart --no-deps --timeout 20 api
                if ($LASTEXITCODE -ne 0) { throw 'Experimental API exit or restart failed' }
                $notice=@{utc=[DateTimeOffset]::UtcNow.ToString('o'); event='restart_api_after_high_load';
                          deployment_id=$expectedDeployment; earlier_run=$previous.run_id}
                [IO.File]::AppendAllText($probe,($notice | ConvertTo-Json -Compress)+[Environment]::NewLine)
            }
        }
        while ($readyCount -lt 3) {
            $cpu=$null
            $healthy=$false
            try {
                $readiness=Invoke-RestMethod http://127.0.0.1:8224/api/health -TimeoutSec 4
                $prototype=Invoke-RestMethod http://127.0.0.1:8225/health -TimeoutSec 4
                $healthy=($readiness.status -eq 'healthy' -and $readiness.chain_id -eq 31337 -and $prototype.status -eq 'ok' -and
                    (!$expectedDeployment -or $readiness.deployment_id -eq $expectedDeployment))
                if ($healthy) {
                    $namesToCheck=@("$project-api-1","$project-hardhat-1","$project-postgres-1","$project-centralized-1")
                    $raw=@(docker stats --no-stream --format '{{.CPUPerc}}' @namesToCheck)
                    if ($LASTEXITCODE -eq 0 -and $raw.Count -eq $namesToCheck.Count) {
                        $cpu=($raw | ForEach-Object { [double]::Parse($_.TrimEnd('%'),[Globalization.CultureInfo]::InvariantCulture) } |
                            Measure-Object -Sum).Sum
                    }
                }
            } catch {}
            if ($healthy) { $readyCount++ } else { $readyCount=0 }
            $row=@{utc=[DateTimeOffset]::UtcNow.ToString('o'); healthy=$healthy; cpu_percent=$cpu; consecutive=$readyCount}
            [IO.File]::AppendAllText($probe,($row | ConvertTo-Json -Compress)+[Environment]::NewLine)
            if ($readyCount -lt 3) {
                if ($watch.Elapsed.TotalSeconds -gt 120) { throw 'Experimental services did not become ready before the fixture' }
                Start-Sleep -Seconds 3
            }
        }
    }
    $out=Join-Path $store "$RunId-stats.jsonl"
    if (Test-Path -LiteralPath $out) { throw 'Resource sample file already exists' }
    $names=@(docker ps --filter "label=com.docker.compose.project=$project" --format '{{.Names}}')
    $job=Start-Job -ArgumentList $out,($names -join ',') -ScriptBlock {
        param($Path,$Csv)
        $targets=$Csv.Split(',')
        while ($true) {
            $utc=[DateTimeOffset]::UtcNow.ToString('o')
            docker stats --no-stream --format '{{json .}}' @targets | ForEach-Object {
                $row=$_ | ConvertFrom-Json
                $line=@{utc=$utc; container=$row.Name; cpu=$row.CPUPerc; memory=$row.MemUsage; net_io=$row.NetIO; disk=$row.BlockIO} |
                    ConvertTo-Json -Compress
                [IO.File]::AppendAllText($Path,$line+[Environment]::NewLine)
            }
        }
    }
    try {
        Execute (@('-T')+$secretArguments+@('runner','python','-m','experiments.run','--run-id',$RunId)+$prefix+
                 @('load','--architecture',$Architecture,'--mode',$Mode,'--clients',"$Clients",'--oracle-fixtures',"$OracleFixtures",'--seconds',"$Seconds",'--warmup',"$Warmup",'--minimum',"$Minimum"))
    } finally {
        Stop-Job $job
        Receive-Job $job
        Remove-Job $job
        if ($Series -eq 'measurement') {
            @{run_id=$RunId; architecture=$Architecture; mode=$Mode; clients=$Clients} |
                ConvertTo-Json -Compress | Set-Content -LiteralPath $lastLoadPath -Encoding UTF8
        }
    }
    return
}

function Probe([string]$Phase) {
    Execute (@('-T','runner','python','-m','experiments.run','--run-id',"$RunId-$Phase")+$prefix+
             @('fault-probe','--fault',$Fault,'--phase',$Phase))
}
function ComposeService([string]$Command) {
    docker compose @spec $Command $Fault
    if ($LASTEXITCODE -ne 0) { throw "Lab 4 Docker $Command failed" }
}
Probe 'before'
try {
    if ($Fault -eq 'oracle') { Probe 'pause' } else { ComposeService 'stop' }
    Start-Sleep -Seconds $(if ($Series -eq 'pilot') { 2 } else { 15 })
    Probe 'during'
    if ($BrowserEvidence) {
        node experiments/browser-fault.mjs $Fault during $RunId
        if ($LASTEXITCODE -ne 0) { throw 'Browser during probe failed' }
    }
} finally {
    $watch=[Diagnostics.Stopwatch]::StartNew()
    if ($Fault -eq 'oracle') { Probe 'resume' } else { ComposeService 'start' }
    $apiPort=(Get-Content -LiteralPath $envFile | Where-Object { $_.StartsWith('LAB3_API_PORT=') }).Substring('LAB3_API_PORT='.Length)
    do {
        try {
            $health=Invoke-RestMethod -Uri "http://127.0.0.1:$apiPort/api/health" -TimeoutSec 6
            if ($health.status -eq 'healthy') { break }
        } catch { }
        Start-Sleep -Milliseconds 500
    } while ($watch.Elapsed.TotalSeconds -lt 45)
    $rto=$watch.Elapsed.TotalSeconds
    Probe 'after'
    $before=Get-Content -LiteralPath (Join-Path $store "$Series/$RunId-before/samples.jsonl") | Select-Object -Last 1 | ConvertFrom-Json
    $after=Get-Content -LiteralPath (Join-Path $store "$Series/$RunId-after/samples.jsonl") | Select-Object -Last 1 | ConvertFrom-Json
    foreach($field in 'deployment_id','onchain_images','audit_hash') {
        if ($before.$field -ne $after.$field) { throw "Recovered state differs in $field" }
    }
    if ($before.database_counts.images -ne $after.database_counts.images) { throw 'PostgreSQL image count changed' }
    $expectedDelta=0
    if ($Fault -eq 'oracle') {
        if ($after.oracle_job.status -ne 'confirmed') { throw 'The previously queued Oracle job did not confirm' }
        $expectedDelta=1
    }
    if ($after.database_counts.oracle_jobs -ne ($before.database_counts.oracle_jobs+$expectedDelta) -or
        $after.onchain_audits -ne ($before.onchain_audits+$expectedDelta)) { throw 'Unexpected audit or job count' }
    @{ fault=$Fault; rto_seconds=$rto; run_id=$RunId; repeat=$Repeat; series=$Series; state_verified=$true; utc=[DateTimeOffset]::UtcNow.ToString('o') } |
        ConvertTo-Json | Set-Content -LiteralPath (Join-Path $store "$RunId-recovery.json") -Encoding UTF8
    if ($BrowserEvidence) {
        node experiments/browser-fault.mjs $Fault after $RunId
        if ($LASTEXITCODE -ne 0) { throw 'Browser recovery probe failed' }
    }
}
