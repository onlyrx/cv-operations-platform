[CmdletBinding()]
param()

$ErrorActionPreference = 'Stop'

foreach ($taskName in @('CVOPS-API', 'CVOPS-Web')) {
    $task = Get-ScheduledTask -TaskName $taskName -ErrorAction SilentlyContinue
    if ($task) {
        Stop-ScheduledTask -TaskName $taskName -ErrorAction SilentlyContinue
        Unregister-ScheduledTask -TaskName $taskName -Confirm:$false
    }
}

Write-Host 'CVOPS autostart tasks were removed.'
