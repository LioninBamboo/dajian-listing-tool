[CmdletBinding()]
param(
    [string]$ProjectRoot = 'C:\Users\poonx\AutoParts_Listing_Tool',
    [datetime]$AuditAt = [datetime]::Today.AddHours(11).AddMinutes(15),
    [datetime]$ApplyAt = [datetime]::Today.AddHours(12).AddMinutes(20),
    [int]$ApplyLimit = 20
)

$ErrorActionPreference = 'Stop'

$ProjectRoot = [System.IO.Path]::GetFullPath($ProjectRoot)
$pythonw = Join-Path $ProjectRoot '.venv\Scripts\pythonw.exe'
if (-not (Test-Path -LiteralPath $pythonw)) {
    throw "pythonw.exe not found: $pythonw"
}

$script = Join-Path $ProjectRoot 'scripts\fitment_audit.py'
if (-not (Test-Path -LiteralPath $script)) {
    throw "fitment_audit.py not found: $script"
}

$userId = '{0}\{1}' -f $env:USERDOMAIN, $env:USERNAME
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

# 1) Detect-only audit
$auditAction = New-ScheduledTaskAction `
    -Execute $pythonw `
    -Argument ('"{0}" --email' -f $script) `
    -WorkingDirectory $ProjectRoot
Register-ScheduledTask `
    -TaskName 'AquaRides Fitment Audit' `
    -Action $auditAction `
    -Trigger (New-ScheduledTaskTrigger -Daily -At $AuditAt) `
    -Settings $settings `
    -Principal $principal `
    -Force | Out-Null

# 2) Capped apply for missing_fitment only (script never auto-fixes mismatch)
$applyAction = New-ScheduledTaskAction `
    -Execute $pythonw `
    -Argument ('"{0}" --apply --email --limit {1}' -f $script, $ApplyLimit) `
    -WorkingDirectory $ProjectRoot
Register-ScheduledTask `
    -TaskName 'AquaRides Fitment Apply' `
    -Action $applyAction `
    -Trigger (New-ScheduledTaskTrigger -Daily -At $ApplyAt) `
    -Settings $settings `
    -Principal $principal `
    -Force | Out-Null

@(
    'AquaRides Fitment Audit',
    'AquaRides Fitment Apply'
) | ForEach-Object {
    $task = Get-ScheduledTask -TaskName $_
    $info = Get-ScheduledTaskInfo -TaskName $_
    [PSCustomObject]@{
        TaskName = $task.TaskName
        State = $task.State
        Arguments = $task.Actions.Arguments
        NextRunTime = $info.NextRunTime
    }
}
