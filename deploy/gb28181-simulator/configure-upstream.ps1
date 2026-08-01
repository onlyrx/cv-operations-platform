[CmdletBinding()]
param(
    [Parameter(Mandatory = $true)]
    [ValidatePattern('^\d{20}$')]
    [string]$ServerGBId,
    [Parameter(Mandatory = $true)]
    [string]$ServerIp,
    [Parameter(Mandatory = $true)]
    [ValidateRange(1, 65535)]
    [int]$ServerPort,
    [Parameter(Mandatory = $true)]
    [ValidateLength(1, 50)]
    [string]$Password,
    [ValidatePattern('^\d{10}$')]
    [string]$ServerGBDomain = '',
    [string]$Name = 'GB28181 upstream platform',
    [ValidateSet('UDP', 'TCP')]
    [string]$Transport = 'UDP'
)

$ErrorActionPreference = 'Stop'
$ProjectRoot = (Resolve-Path (Join-Path $PSScriptRoot '..\..')).Path
$ConnectionFile = Join-Path $ProjectRoot 'server\data\wvp-runtime\cvops-connection.json'
if (-not (Test-Path -LiteralPath $ConnectionFile)) { throw 'WVP connection file was not found.' }
$connection = Get-Content -LiteralPath $ConnectionFile -Raw -Encoding UTF8 | ConvertFrom-Json
if (-not $ServerGBDomain) { $ServerGBDomain = $ServerGBId.Substring(0, 10) }

$passwordBytes = [System.Text.Encoding]::UTF8.GetBytes([string]$connection.wvp_password)
$passwordMd5 = [System.BitConverter]::ToString(
    [System.Security.Cryptography.MD5]::Create().ComputeHash($passwordBytes)
).Replace('-', '').ToLowerInvariant()
$base = ([string]$connection.wvp_ui).TrimEnd('/')
$loginUri = $base + '/api/user/login?username=' + [uri]::EscapeDataString([string]$connection.wvp_username) + '&password=' + $passwordMd5
$login = (Invoke-WebRequest -UseBasicParsing -Method Get -Uri $loginUri).Content | ConvertFrom-Json
$token = [string]$login.data.accessToken
if ([string]::IsNullOrWhiteSpace($token)) { throw 'WVP login failed.' }
$headers = @{'access-token' = $token}

$existsEnvelope = (Invoke-WebRequest -UseBasicParsing -Method Get -Uri ($base + '/api/platform/exit/' + $ServerGBId) -Headers $headers).Content | ConvertFrom-Json
$exists = if ($null -ne $existsEnvelope.data) { [bool]$existsEnvelope.data } else { [bool]$existsEnvelope }
$existing = $null
if ($exists) {
    $existingEnvelope = (Invoke-WebRequest -UseBasicParsing -Method Get -Uri ($base + '/api/platform/info/' + $ServerGBId) -Headers $headers).Content | ConvertFrom-Json
    $existing = if ($null -ne $existingEnvelope.data) { $existingEnvelope.data } else { $existingEnvelope }
}

$payload = [ordered]@{
    enable = $true
    name = $Name
    serverGBId = $ServerGBId
    serverGBDomain = $ServerGBDomain
    serverIp = $ServerIp
    serverPort = $ServerPort
    deviceGBId = [string]$connection.sip_id
    deviceIp = [string]$connection.advertised_ip
    devicePort = [int]$connection.sip_port
    username = [string]$connection.sip_id
    password = $Password
    expires = 3600
    keepTimeout = 60
    transport = $Transport
    characterSet = 'GB2312'
    ptz = $false
    rtcp = $false
    catalogGroup = 1
    asMessageChannel = $false
    sendStreamIp = [string]$connection.advertised_ip
    autoPushChannel = $true
    catalogWithPlatform = 0
    catalogWithGroup = 0
    catalogWithRegion = 0
    civilCode = ([string]$connection.sip_domain).Substring(0, 6)
    manufacturer = 'CVOPS'
    model = 'CVOPS-GB28181'
    address = 'CV operations platform'
    registerWay = 1
    secrecy = 0
}
if ($existing) { $payload.id = [int]$existing.id }
$json = $payload | ConvertTo-Json -Depth 5
$operation = if ($existing) { 'update' } else { 'add' }
Invoke-WebRequest -UseBasicParsing -Method Post -Uri ($base + '/api/platform/' + $operation) -Headers $headers -ContentType 'application/json' -Body $json | Out-Null

$platformEnvelope = (Invoke-WebRequest -UseBasicParsing -Method Get -Uri ($base + '/api/platform/info/' + $ServerGBId) -Headers $headers).Content | ConvertFrom-Json
$platform = if ($null -ne $platformEnvelope.data) { $platformEnvelope.data } else { $platformEnvelope }
if (-not $existing) {
    $channelPayload = @{platformId = [int]$platform.id; all = $true; channelIds = @()} | ConvertTo-Json
    Invoke-WebRequest -UseBasicParsing -Method Post -Uri ($base + '/api/platform/channel/add') -Headers $headers -ContentType 'application/json' -Body $channelPayload | Out-Null
}
Invoke-WebRequest -UseBasicParsing -Method Get -Uri ($base + '/api/platform/channel/push?id=' + [int]$platform.id) -Headers $headers | Out-Null

Write-Host "Configured upstream platform $ServerGBId with all current simulated channels."
Write-Host 'Use WVP Platform Management to inspect registration status and channel sharing.'
