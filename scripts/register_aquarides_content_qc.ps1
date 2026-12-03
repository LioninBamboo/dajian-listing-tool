[CmdletBinding()]
param(
    [string]$ProjectRoot = 'C:\Users\poonx\AutoParts_Listing_Tool',
    [datetime]$RunAt = [datetime]::Today.AddHours(11).AddMinutes(30)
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

$taskName = 'AquaRides Content QC'
$userId = '{0}\{1}' -f $env:USERDOMAIN, $env:USERNAME
# Detect-only: never bare --fix on the daily scan. Use AquaRides Content QC Fix for writes.
$action = New-ScheduledTaskAction `
    -Execute $pythonw `
    -Argument ('"{0}" --email' -f $qcScript) `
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
    Execute = $task.Actions.Execute
    Arguments = $task.Actions.Arguments
    WorkingDirectory = $task.Actions.WorkingDirectory
    NextRunTime = $info.NextRunTime
}
