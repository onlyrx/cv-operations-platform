[CmdletBinding()]
param()

$ErrorActionPreference = 'Stop'
$ProjectRoot = (Resolve-Path (Join-Path $PSScriptRoot '..\..')).Path
$Python = (Get-Command python.exe -ErrorAction Stop).Source
$Npm = (Get-Command npm.cmd -ErrorAction Stop).Source
$UserId = "$env:USERDOMAIN\$env:USERNAME"

function Register-CvopsTask {
    param(
        [Parameter(Mandatory = $true)]
        [string]$Name,
        [Parameter(Mandatory = $true)]
        [string]$Executable,
        [Parameter(Mandatory = $true)]
        [string]$Arguments
    )

    $action = New-ScheduledTaskAction `
        -Execute $Executable `
        -Argument $Arguments `
        -WorkingDirectory $ProjectRoot
    $trigger = New-ScheduledTaskTrigger -AtLogOn -User $UserId
    $settings = New-ScheduledTaskSettingsSet `
        -AllowStartIfOnBatteries `
        -DontStopIfGoingOnBatteries `
        -RestartCount 999 `
        -RestartInterval (New-TimeSpan -Minutes 1) `
        -ExecutionTimeLimit (New-TimeSpan -Days 3650) `
        -MultipleInstances IgnoreNew
    $principal = New-ScheduledTaskPrincipal `
        -UserId $UserId `
        -LogonType Interactive `
        -RunLevel Highest

    Register-ScheduledTask `
        -TaskName $Name `
        -Action $action `
        -Trigger $trigger `
        -Settings $settings `
        -Principal $principal `
        -Description 'CV运营管理平台本地服务' `
        -Force | Out-Null
}

Register-CvopsTask `
    -Name 'CVOPS-API' `
    -Executable $Python `
    -Arguments '-m server.run'

Register-CvopsTask `
    -Name 'CVOPS-Web' `
    -Executable $Npm `
    -Arguments 'run preview -- --host 127.0.0.1 --port 4178'

Start-ScheduledTask -TaskName 'CVOPS-API'
Start-ScheduledTask -TaskName 'CVOPS-Web'

Write-Host 'CVOPS API and web autostart tasks are installed and started.'
