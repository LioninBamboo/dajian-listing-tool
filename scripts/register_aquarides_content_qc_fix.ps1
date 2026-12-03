[CmdletBinding()]
param(
    [string]$ProjectRoot = 'C:\Users\poonx\AutoParts_Listing_Tool',
    [datetime]$RunAt = [datetime]::Today.AddHours(12).AddMinutes(10),
    [int]$Limit = 30
)

$ErrorActionPreference = 'Stop'

$ProjectRoot = [System.IO.Path]::GetFullPath($ProjectRoot)
$pythonw = Join-Path $ProjectRoot '.venv\Scripts\pythonw.exe'
if (-not (Test-Path -LiteralPath $pythonw)) {
    throw "pythonw.exe not found: $pythonw"
}

$qcScript = Join-Path $ProjectRoot 'scripts\trading_content_qc.py'
if (-not (Test-Path -LiteralPath $qcScript)) {
    throw "QC script not found: $qcScript"
}

$taskName = 'AquaRides Content QC Fix'
$userId = '{0}\{1}' -f $env:USERDOMAIN, $env:USERNAME
# Capped write path: CRITICAL/HIGH only inside the script; always pair with --limit.
$action = New-ScheduledTaskAction `
    -Execute $pythonw `
    -Argument ('"{0}" --fix --email --limit {1}' -f $qcScript, $Limit) `
    -WorkingDirectory $ProjectRoot
$trigger = New-ScheduledTaskTrigger -Daily -At $RunAt
$settings = New-ScheduledTaskSettingsSet `
    -AllowStartIfOnBatteries `
    -DontStopIfGoingOnBatteries `
    -StartWhenAvailable `
    -MultipleInstances IgnoreNew `
    -ExecutionTimeLimit (New-TimeSpan -Hours 6)
$principal = New-ScheduledTaskPrincipal `
    -UserId $userId `
    -LogonType Interactive `
    -RunLevel Limited

Register-ScheduledTask `
    -TaskName $taskName `
    -Action $action `
    -Trigger $trigger `
    -Settings $settings `
    -Principal $principal `
    -Force | Out-Null

$task = Get-ScheduledTask -TaskName $taskName
$info = Get-ScheduledTaskInfo -TaskName $taskName
[PSCustomObject]@{
    TaskName = $task.TaskName
    State = $task.State
    Arguments = $task.Actions.Arguments
    NextRunTime = $info.NextRunTime
}
