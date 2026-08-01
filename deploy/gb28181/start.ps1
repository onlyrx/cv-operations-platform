[CmdletBinding()]
param(
    [Parameter(Mandatory = $true)]
    [ValidatePattern('^\d{1,3}(\.\d{1,3}){3}$')]
    [string]$AdvertisedIp,
    [ValidatePattern('^\d{20}$')]
    [string]$SipId = '34020000002000000001',
    [ValidatePattern('^\d{10}$')]
    [string]$SipDomain = '3402000000',
    [ValidateRange(1, 65535)]
    [int]$SipPort = 8116,
    [string]$SipPassword = '',
    [string]$WvpPassword = '',
    [string]$AdapterToken = ''
)

$ErrorActionPreference = 'Stop'
$WvpCommit = '642a9fce82cd22246be28a233c046d696a88f283'
$ProjectRoot = (Resolve-Path (Join-Path $PSScriptRoot '..\..')).Path
$RuntimeRoot = Join-Path $ProjectRoot 'server\data\wvp-runtime'
$SourceRoot = Join-Path $RuntimeRoot 'wvp-GB28181-pro'
$OfficialCompose = Join-Path $SourceRoot 'docker\docker-compose.yml'
$OverlayCompose = Join-Path $PSScriptRoot 'docker-compose.cvops.yml'
$EnvFile = Join-Path $RuntimeRoot '.env'
$ConnectionFile = Join-Path $RuntimeRoot 'cvops-connection.json'

function New-LocalSecret {
    return ((New-Guid).Guid.Replace('-', '') + (New-Guid).Guid.Replace('-', ''))
}

if (-not $SipPassword) { $SipPassword = New-LocalSecret }
if (-not $WvpPassword) { $WvpPassword = New-LocalSecret }
if (-not $AdapterToken) { $AdapterToken = New-LocalSecret }

New-Item -ItemType Directory -Force -Path $RuntimeRoot | Out-Null

try {
    docker version --format '{{.Server.Version}}' | Out-Null
} catch {
    $dockerDesktop = 'C:\Program Files\Docker\Docker\Docker Desktop.exe'
    if (-not (Test-Path -LiteralPath $dockerDesktop)) {
        throw 'Docker Desktop is required but was not found.'
    }
    Start-Process -FilePath $dockerDesktop -WindowStyle Hidden
    $ready = $false
    for ($attempt = 0; $attempt -lt 60; $attempt++) {
        Start-Sleep -Seconds 2
        try {
            docker version --format '{{.Server.Version}}' | Out-Null
            $ready = $true
            break
        } catch {}
    }
    if (-not $ready) { throw 'Docker engine did not become ready within 120 seconds.' }
}

if (-not (Test-Path -LiteralPath $SourceRoot)) {
    git clone --depth 1 https://github.com/648540858/wvp-GB28181-pro.git $SourceRoot
    if ($LASTEXITCODE -ne 0) { throw 'Failed to clone WVP-Pro.' }
    git -C $SourceRoot checkout --detach $WvpCommit
    if ($LASTEXITCODE -ne 0) { throw 'Failed to pin the WVP-Pro commit.' }
} else {
    $currentCommit = (git -C $SourceRoot rev-parse HEAD).Trim()
    if ($currentCommit -ne $WvpCommit) {
        throw "Existing WVP-Pro runtime is at $currentCommit; expected $WvpCommit."
    }
}

# WVP-Pro's upstream nginx template assumes that ZLMediaKit listens on port 80.
# CVOPS publishes both the WVP console and the media WebSocket proxy on WebHttp,
# so make the internal proxy target configurable as well. The Compose overlay
# supplies MediaHttp and starts ZLMediaKit on the same port.
$nginxTemplate = Join-Path $SourceRoot 'docker\nginx\templates\nginx.conf.template'
$nginxText = [System.IO.File]::ReadAllText($nginxTemplate, [System.Text.Encoding]::UTF8)
$nginxText = $nginxText.Replace('polaris-media:80', 'polaris-media:${MediaHttp}')
[System.IO.File]::WriteAllText($nginxTemplate, $nginxText, [System.Text.UTF8Encoding]::new($false))

$sourceDockerIgnore = Join-Path $SourceRoot '.dockerignore'
$sourceDockerIgnoreLines = @(
    '.git',
    'target',
    'web/node_modules',
    'docker/logs',
    'docker/volumes'
)
[System.IO.File]::WriteAllLines(
    $sourceDockerIgnore,
    $sourceDockerIgnoreLines,
    [System.Text.UTF8Encoding]::new($false)
)

# Set the initial WVP administrator password before MySQL initializes.
$passwordHash = [System.BitConverter]::ToString(
    [System.Security.Cryptography.MD5]::Create().ComputeHash(
        [System.Text.Encoding]::UTF8.GetBytes($WvpPassword)
    )
).Replace('-', '').ToLowerInvariant()
$sqlFile = Get-ChildItem -LiteralPath $SourceRoot -Recurse -File -Filter '*.sql' |
    Where-Object {
        $_.FullName -match '2\.7\.4' -and
        [System.IO.File]::ReadAllText($_.FullName, [System.Text.Encoding]::UTF8) -match
            "(?ms)INSERT INTO wvp_user\s+VALUES\s+\(1,\s*'admin',\s*'[0-9a-fA-F]{32}'"
    } |
    Select-Object -First 1
if (-not $sqlFile) { throw 'Pinned WVP-Pro MySQL initialization script was not found.' }
$sql = [System.IO.File]::ReadAllText($sqlFile.FullName, [System.Text.Encoding]::UTF8)
$adminPasswordPattern = "(?ms)(INSERT INTO wvp_user\s+VALUES\s+\(1,\s*'admin',\s*')[0-9a-fA-F]{32}(')"
$adminPasswordRegex = [System.Text.RegularExpressions.Regex]::new($adminPasswordPattern)
if (-not $adminPasswordRegex.IsMatch($sql)) {
    throw 'Pinned WVP-Pro administrator seed record was not found.'
}
$sql = $adminPasswordRegex.Replace($sql, ('${1}' + $passwordHash + '${2}'), 1)
[System.IO.File]::WriteAllText($sqlFile.FullName, $sql, [System.Text.UTF8Encoding]::new($false))

$webRoot = Join-Path $SourceRoot 'web'
$staticIndex = Join-Path $SourceRoot 'src\main\resources\static\index.html'
if (-not (Test-Path -LiteralPath $staticIndex)) {
    Push-Location $webRoot
    $previousNodeOptions = $env:NODE_OPTIONS
    try {
        $env:NODE_OPTIONS = '--openssl-legacy-provider'
        & npm.cmd --registry=https://registry.npmmirror.com --no-audit --no-fund install
        if ($LASTEXITCODE -ne 0) { throw 'Failed to install WVP-Pro web dependencies.' }
        & npm.cmd run build:prod
        if ($LASTEXITCODE -ne 0) { throw 'Failed to build the WVP-Pro web console.' }
    } finally {
        $env:NODE_OPTIONS = $previousNodeOptions
        Pop-Location
    }
}

$projectRootForCompose = $ProjectRoot.Replace('\', '/')
$sourceRootForCompose = $SourceRoot.Replace('\', '/')
$envLines = @(
    "Stream_IP=$AdvertisedIp",
    "SDP_IP=$AdvertisedIp",
    "SIP_ShowIP=$AdvertisedIp",
    "SIP_Port=$SipPort",
    "SIP_Domain=$SipDomain",
    "SIP_Id=$SipId",
    "SIP_Password=$SipPassword",
    'MediaRtmp=10001',
    'MediaRtsp=10002',
    'MediaRtp=10003',
    'WebHttp=8080',
    'RecordSip=true',
    'RecordPushLive=false',
    'WVP_USERNAME=admin',
    "WVP_PASSWORD=$WvpPassword",
    "CVOPS_GB_ADAPTER_TOKEN=$AdapterToken",
    'CVOPS_WVP_ADAPTER_PORT=18082',
    "CVOPS_PROJECT_ROOT=$projectRootForCompose",
    "WVP_SOURCE_ROOT=$sourceRootForCompose"
)
[System.IO.File]::WriteAllLines($EnvFile, $envLines, [System.Text.UTF8Encoding]::new($false))

docker compose --project-name cvops-gb28181 --env-file $EnvFile -f $OfficialCompose -f $OverlayCompose up -d --build
if ($LASTEXITCODE -ne 0) { throw 'GB28181 containers failed to start.' }

$health = $null
for ($attempt = 0; $attempt -lt 90; $attempt++) {
    Start-Sleep -Seconds 2
    try {
        $health = Invoke-RestMethod -Uri 'http://127.0.0.1:18082/health' -TimeoutSec 3
        if ($health.status -eq 'ok') { break }
    } catch {}
}
if (-not $health -or $health.status -ne 'ok') {
    docker compose --project-name cvops-gb28181 --env-file $EnvFile -f $OfficialCompose -f $OverlayCompose ps
    throw 'WVP-Pro did not become healthy within 180 seconds.'
}

$connection = [ordered]@{
    engine = 'WVP-Pro + ZLMediaKit'
    pinned_commit = $WvpCommit
    advertised_ip = $AdvertisedIp
    sip_id = $SipId
    sip_domain = $SipDomain
    sip_port = $SipPort
    sip_password = $SipPassword
    wvp_ui = "http://$AdvertisedIp`:8080"
    wvp_username = 'admin'
    wvp_password = $WvpPassword
    adapter_url = 'http://127.0.0.1:18082'
    adapter_token = $AdapterToken
    gateway_paths = [ordered]@{
        health = '/health'
        register = '/adapter/platform/register'
        unregister = '/adapter/platform/unregister'
        heartbeat = '/adapter/platform/heartbeat'
        catalog = '/adapter/platform/catalog'
        play = '/adapter/play/start'
        stop = '/adapter/play/stop'
    }
}
$connection | ConvertTo-Json -Depth 5 | Set-Content -LiteralPath $ConnectionFile -Encoding UTF8

Write-Host "GB28181 service is healthy: $($health.engine)"
Write-Host "WVP UI: http://$AdvertisedIp`:8080"
Write-Host "SIP endpoint: $AdvertisedIp`:$SipPort"
Write-Host "CVOPS connection file: $ConnectionFile"
