<#
.SYNOPSIS
  M3 end-to-end demonstration: 18 steps over real HTTP against the disposable test database.

.DESCRIPTION
  Uses the real launcher (python -m run_agentic serve on 127.0.0.1), a mock agent and the
  PostgreSQL test database run_agentic_test. Alembic runs as the TEST MIGRATOR role; the server
  runs as the TEST APPLICATION role. Credentials come from .env.test through the project settings
  and are never printed. Each run registers an agent with a unique key, so the demo can be repeated
  without clearing data. Only the server processes this script starts are stopped.
  run_agentic_db (development) is never touched.

.EXAMPLE
  powershell -ExecutionPolicy Bypass -File scripts\demo\m3_demo.ps1
#>
[CmdletBinding()]
param(
    [int]$FirstPort = 0,
    [int]$SecondPort = 0
)

$ErrorActionPreference = 'Stop'
$root = Resolve-Path (Join-Path $PSScriptRoot '..\..')
Set-Location $root
$python = Join-Path $root '.venv\Scripts\python.exe'
$tools = Join-Path $root 'scripts\demo\m3_demo_tools.py'
$work = Join-Path ([IO.Path]::GetTempPath()) ("m3-demo-" + [Guid]::NewGuid().ToString('N').Substring(0, 8))
New-Item -ItemType Directory -Force $work | Out-Null
$agentKey = 'm3-demo-' + [Guid]::NewGuid().ToString('N').Substring(0, 10)
$script:results = @()
$script:started = @()

function Free-Port {
    $listener = New-Object Net.Sockets.TcpListener([Net.IPAddress]::Loopback, 0)
    $listener.Start(); $port = $listener.LocalEndpoint.Port; $listener.Stop(); return $port
}
function Tool([string[]]$arguments) {
    $text = & $python $tools @arguments
    if ($LASTEXITCODE -gt 1) { throw "tool failed: $($arguments -join ' ')" }
    return ($text | Select-Object -Last 1 | ConvertFrom-Json)
}
function Api([string]$method, [string]$base, [string]$path, $body = $null, [hashtable]$headers = @{}) {
    $parameters = @{ Uri = "$base/api/v1$path"; Method = $method; UseBasicParsing = $true
                     ContentType = 'application/json'; Headers = $headers }
    if ($null -ne $body) { $parameters.Body = ($body | ConvertTo-Json -Depth 10) }
    try {
        $response = Invoke-WebRequest @parameters
        return @{ Status = [int]$response.StatusCode; Body = ($response.Content | ConvertFrom-Json) }
    } catch [System.Net.WebException] {
        if ($null -eq $_.Exception.Response) { throw }
        $status = [int]$_.Exception.Response.StatusCode
        $text = $_.ErrorDetails.Message   # Windows PowerShell 5.1 keeps the error body here
        if (-not $text) { $text = (New-Object IO.StreamReader($_.Exception.Response.GetResponseStream())).ReadToEnd() }
        return @{ Status = $status; Body = ($text | ConvertFrom-Json) }
    }
}
function Check([bool]$condition, [string]$what) { if (-not $condition) { throw "check failed: $what" } }
function Step([int]$number, [string]$title, [string]$detail) {
    $script:results += [pscustomobject]@{ Step = $number; Title = $title; Detail = $detail }
    Write-Host ("STEP {0:D2} PASS  {1} - {2}" -f $number, $title, $detail)
}
function Start-Server([int]$port, [string]$name) {
    $pidfile = Join-Path $work "$name.pid"
    $info = Tool @('start', '--port', $port, '--pidfile', $pidfile)
    $script:started += $pidfile
    $base = "http://127.0.0.1:$port"
    for ($i = 0; $i -lt 160; $i++) {
        try { $r = Api GET $base '/health/ready'; if ($r.Status -eq 200) { return @{ Base = $base; Pidfile = $pidfile; Pid = $info.pid; Ready = $r.Body } } } catch { }
        Start-Sleep -Milliseconds 250
    }
    throw "server '$name' did not become ready"
}

try {
    # 1 - migrate (migrator role) after verifying the connected database identity
    $identity = Tool @('identity')
    Check ($identity.database.EndsWith('_test') -and $identity.disposable) 'connected database is the disposable test database'
    $migrated = Tool @('migrate')
    Check ($migrated.revision -eq '0001') 'revision 0001'
    Step 1 'Alembic upgrade head' "database=$($identity.database) migrator=$($migrated.role) revision=$($migrated.revision)"

    # 2-3 - start the launcher and verify readiness
    if ($FirstPort -eq 0) { $FirstPort = Free-Port }
    $first = Start-Server $FirstPort 'first'
    Step 2 'python -m run_agentic serve' "pid=$($first.Pid) $($first.Base)"
    Check ($first.Ready.checks.database -eq 'ok' -and $first.Ready.checks.schema -eq 'ok') 'readiness checks'
    Step 3 'readiness over HTTP' "status=ready database=$($first.Ready.checks.database) schema=$($first.Ready.checks.schema)"

    # 4 - register a mock agent
    $schema = @{ type = 'object' }
    $register = Api POST $first.Base '/agents' @{
        key = $agentKey; runtime_type = 'mock'; role = 'standalone'
        config = @{ display_name = 'M3 demo'; description = 'M3 demonstration'; input_schema = $schema
                    output_schema = $schema; runtime_config = @{}; execution = @{} } }
    Check ($register.Status -eq 201) 'register returns 201'
    $agentId = $register.Body.agent.id
    $v1Id = $register.Body.version.version_id
    Step 4 'register mock agent' "agent_id=$agentId key=$agentKey"

    # 5 - publish v1
    $publish1 = Api POST $first.Base "/agents/$agentId/versions/1/publish" @{ expected_revision = $register.Body.version.revision }
    Check ($publish1.Status -eq 200 -and $publish1.Body.status -eq 'published') 'v1 published'
    Step 5 'publish version 1' "status=$($publish1.Body.status) version_id=$v1Id"

    # 6 - execute v1
    $run1 = Api POST $first.Base "/agents/$agentId/execute" @{ input = @{ step = 6 } } @{ 'X-Correlation-ID' = 'm3-demo-step-06' }
    Check ($run1.Status -eq 200 -and $run1.Body.version -eq 1 -and $run1.Body.version_id -eq $v1Id -and $run1.Body.output.echo.step -eq 6) 'execute v1'
    $exec1 = $run1.Body.execution_id
    Step 6 'execute version 1' "execution_id=$exec1 version=1 version_id=$v1Id"

    # 7 - history record
    $record1 = Api GET $first.Base "/executions/$exec1"
    Check ($record1.Status -eq 200 -and $record1.Body.status -eq 'completed' -and $record1.Body.version -eq 1 -and $record1.Body.version_id -eq $v1Id) 'history record for v1'
    Step 7 'history record' "status=$($record1.Body.status) version=$($record1.Body.version) version_id=$($record1.Body.version_id)"

    # 8 - draft v2 and publish
    $agentNow = Api GET $first.Base "/agents/$agentId"
    $draft = Api POST $first.Base "/agents/$agentId/versions" @{ expected_agent_revision = $agentNow.Body.revision }
    Check ($draft.Status -eq 201 -and $draft.Body.number -eq 2) 'draft v2 created'
    $v2Id = $draft.Body.version_id
    $publish2 = Api POST $first.Base "/agents/$agentId/versions/2/publish" @{ expected_revision = $draft.Body.revision }
    Check ($publish2.Status -eq 200 -and $publish2.Body.status -eq 'published') 'v2 published'
    Step 8 'create and publish version 2' "version_id=$v2Id"

    # 9 - graceful stop
    $stop1 = Tool @('stop', '--pidfile', $first.Pidfile)
    Check ($stop1.exited -and $stop1.lifecycle_completed -and $stop1.port_released -and -not $stop1.forced) 'graceful stop: exited, lifecycle completed, port released'
    Step 9 'stop server gracefully' "pid=$($stop1.pid) exited=$($stop1.exited) lifecycle_completed=$($stop1.lifecycle_completed) port_released=$($stop1.port_released) forced=$($stop1.forced)"

    # 10 - fresh process
    if ($SecondPort -eq 0) { $SecondPort = Free-Port }
    $second = Start-Server $SecondPort 'second'
    Check ($second.Pid -ne $first.Pid) 'a different process'
    Step 10 'fresh server process' "pid=$($second.Pid) (previous pid=$($first.Pid)) ready"

    # 11 - both versions
    $versions = Api GET $second.Base "/agents/$agentId/versions"
    $numbers = @($versions.Body.items | ForEach-Object { $_.number })
    Check ($versions.Status -eq 200 -and ($numbers -join ',') -eq '1,2') 'both versions listed'
    $byNumber = @{}; $versions.Body.items | ForEach-Object { $byNumber[[int]$_.number] = $_ }
    Check ($byNumber[1].version_id -eq $v1Id -and $byNumber[2].version_id -eq $v2Id) 'version ids unchanged'
    Step 11 'both versions retrieved' "v1=$($byNumber[1].status) v2=$($byNumber[2].status)"

    # 12 - the original execution still references v1
    $again = Api GET $second.Base "/executions/$exec1"
    Check ($again.Status -eq 200 -and $again.Body.version -eq 1 -and $again.Body.version_id -eq $v1Id -and $again.Body.status -eq 'completed') 'original execution still references v1'
    Step 12 'original execution after restart' "execution_id=$exec1 version=$($again.Body.version) version_id=$($again.Body.version_id)"

    # 13 - default execution is v2
    $run2 = Api POST $second.Base "/agents/$agentId/execute" @{ input = @{ step = 13 } }
    Check ($run2.Status -eq 200 -and $run2.Body.version -eq 2 -and $run2.Body.version_id -eq $v2Id -and $run2.Body.output.echo.step -eq 13) 'default executes v2'
    $exec2 = $run2.Body.execution_id
    $record2 = Api GET $second.Base "/executions/$exec2"
    Check ($record2.Body.version -eq 2 -and $record2.Body.version_id -eq $v2Id) 'history references v2'
    Step 13 'execute default version' "execution_id=$exec2 version=2 version_id=$v2Id"

    # 14 - archive v2
    $v2Now = Api GET $second.Base "/agents/$agentId/versions/2"
    $archive2 = Api POST $second.Base "/agents/$agentId/versions/2/archive" @{ expected_revision = $v2Now.Body.revision }
    Check ($archive2.Status -eq 200 -and $archive2.Body.status -eq 'archived') 'v2 archived'
    Step 14 'archive version 2' "status=$($archive2.Body.status)"

    # 15 - default falls back to v1
    $run3 = Api POST $second.Base "/agents/$agentId/execute" @{ input = @{ step = 15 } }
    Check ($run3.Status -eq 200 -and $run3.Body.version -eq 1 -and $run3.Body.version_id -eq $v1Id) 'default falls back to v1'
    $exec3 = $run3.Body.execution_id
    $record3 = Api GET $second.Base "/executions/$exec3"
    Check ($record3.Body.version -eq 1 -and $record3.Body.version_id -eq $v1Id) 'history references v1'
    Step 15 'execute default again' "execution_id=$exec3 version=1 version_id=$v1Id"

    # 16 - archive the agent
    $agentLatest = Api GET $second.Base "/agents/$agentId"
    $archiveAgent = Api POST $second.Base "/agents/$agentId/archive" @{ expected_agent_revision = $agentLatest.Body.revision }
    Check ($archiveAgent.Status -eq 200 -and $archiveAgent.Body.agent.status -eq 'archived') 'agent archived'
    Step 16 'archive the agent' "status=$($archiveAgent.Body.agent.status)"

    # 17 - execution is rejected
    $rejected = Api POST $second.Base "/agents/$agentId/execute" @{ input = @{ step = 17 } }
    Check ($rejected.Status -eq 409 -and $rejected.Body.error.code -eq "AGENT_NOT_EXECUTABLE") ("409 AGENT_NOT_EXECUTABLE, got status=$($rejected.Status) body=" + ($rejected.Body | ConvertTo-Json -Compress -Depth 5))
    Step 17 'execute archived agent' "status=$($rejected.Status) code=$($rejected.Body.error.code)"

    # 18 - three records remain, v1 v2 v1, and the rejected call recorded nothing
    $ids = @($exec1, $exec2, $exec3); $expectedVersions = @(1, 2, 1); $seen = @()
    for ($i = 0; $i -lt 3; $i++) {
        $r = Api GET $second.Base "/executions/$($ids[$i])"
        Check ($r.Status -eq 200 -and $r.Body.status -eq 'completed' -and $r.Body.version -eq $expectedVersions[$i]) "execution $($i + 1) readable"
        $seen += $r.Body.version
    }
    $listing = Api GET $second.Base "/executions?agent_id=$agentId&limit=100"
    Check ($listing.Body.total -eq 3) 'the rejected request added no run'
    $chronological = @($listing.Body.items | Sort-Object started_at | ForEach-Object { $_.version })
    Check (($chronological -join ',') -eq '1,2,1') 'history order v1, v2, v1'
    Step 18 'history intact' "versions=$($seen -join ',') total=$($listing.Body.total) (rejected request recorded no run)"

    $stop2 = Tool @('stop', '--pidfile', $second.Pidfile)
    Check ($stop2.exited -and $stop2.lifecycle_completed -and $stop2.port_released -and -not $stop2.forced) 'final graceful stop'
    $final = Tool @('revision')
    Check ($final.revision -eq '0001') 'test database ends at revision 0001'
    Write-Host ("RESULT 18/18 steps passed; run_agentic_test at revision {0}; servers stopped (pids {1}, {2})" -f $final.revision, $first.Pid, $second.Pid)
    exit 0
}
catch {
    Write-Host "FAILED: $($_.Exception.Message)"
    exit 1
}
finally {
    foreach ($pidfile in $script:started) {   # only processes this run started
        if (Test-Path $pidfile) { & $python $tools stop --pidfile $pidfile --timeout 10 | Out-Null }
    }
    Remove-Item -Recurse -Force $work -ErrorAction SilentlyContinue
}
