[CmdletBinding()]
param()

$ErrorActionPreference = 'Stop'
$ProjectRoot = (Resolve-Path (Join-Path $PSScriptRoot '..\..')).Path
$RuntimeRoot = Join-Path $ProjectRoot 'server\data\wvp-runtime'
$OfficialCompose = Join-Path $RuntimeRoot 'wvp-GB28181-pro\docker\docker-compose.yml'
$OverlayCompose = Join-Path $PSScriptRoot 'docker-compose.cvops.yml'
$EnvFile = Join-Path $RuntimeRoot '.env'

if (-not (Test-Path -LiteralPath $OfficialCompose) -or -not (Test-Path -LiteralPath $EnvFile)) {
    throw 'The GB28181 runtime has not been initialized.'
}

docker compose --project-name cvops-gb28181 --env-file $EnvFile -f $OfficialCompose -f $OverlayCompose down
if ($LASTEXITCODE -ne 0) { throw 'Failed to stop the GB28181 containers.' }
