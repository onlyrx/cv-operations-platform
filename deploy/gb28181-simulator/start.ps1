[CmdletBinding()]
param(
    [string]$VideoRoot = '',
    [ValidateRange(1, 9999999)]
    [int]$DeviceNumberStart = 1,
    [switch]$Rebuild
)

$ErrorActionPreference = 'Stop'
$ProjectRoot = (Resolve-Path (Join-Path $PSScriptRoot '..\..')).Path
$WorkspaceRoot = (Resolve-Path (Join-Path $ProjectRoot '..\..')).Path
$ConnectionFile = Join-Path $ProjectRoot 'server\data\wvp-runtime\cvops-connection.json'
$RuntimeRoot = Join-Path $ProjectRoot 'server\data\gb28181-simulator-runtime'
$ConfigRoot = Join-Path $RuntimeRoot 'config'
$ManifestFile = Join-Path $RuntimeRoot 'manifest.json'
$Image = 'cvops/gb28181-mp4-simulator:e2a6097'
$ContainerLabel = 'com.cvops.gb28181-simulator=true'

if (-not $VideoRoot) { $VideoRoot = $WorkspaceRoot }
$VideoRoot = (Resolve-Path -LiteralPath $VideoRoot).Path
if (-not (Test-Path -LiteralPath $ConnectionFile)) {
    throw 'Start the WVP GB28181 stack before starting MP4 devices.'
}

$connection = Get-Content -LiteralPath $ConnectionFile -Raw | ConvertFrom-Json
$requiredConnectionFields = @('sip_id', 'sip_domain', 'sip_port', 'sip_password', 'wvp_ui', 'wvp_username', 'wvp_password')
foreach ($field in $requiredConnectionFields) {
    if ([string]::IsNullOrWhiteSpace([string]$connection.$field)) {
        throw "Missing '$field' in the WVP connection file."
    }
}

$videos = @(Get-ChildItem -LiteralPath $VideoRoot -File |
    Where-Object { $_.Extension -ieq '.mp4' } |
    Sort-Object Name)
if ($videos.Count -eq 0) {
    throw "No MP4 files were found in $VideoRoot"
}

$ffprobe = Get-Command ffprobe -ErrorAction SilentlyContinue
if (-not $ffprobe) { throw 'ffprobe is required to validate MP4 codecs.' }
foreach ($video in $videos) {
    $codec = (& $ffprobe.Source -v error -select_streams v:0 -show_entries stream=codec_name -of default=noprint_wrappers=1:nokey=1 -- $video.FullName).Trim()
    if ($LASTEXITCODE -ne 0 -or $codec -ne 'h264') {
        throw "The simulator requires H.264 MP4 input: $($video.FullName)"
    }
}

$wvpContainer = (docker ps --filter 'name=cvops-gb28181-polaris-wvp-1' --format '{{.Names}}' | Select-Object -First 1)
if (-not $wvpContainer) { throw 'The WVP container is not running.' }
$inspect = docker inspect $wvpContainer | ConvertFrom-Json
$networkName = @($inspect[0].NetworkSettings.Networks.PSObject.Properties.Name |
    Where-Object { $_ -like '*media-net' } |
    Select-Object -First 1)
if (-not $networkName) { throw 'The WVP media network was not found.' }

$buildArgs = @('build', '-t', $Image, '-f', (Join-Path $PSScriptRoot 'Dockerfile'))
if ($Rebuild) { $buildArgs += '--no-cache' }
$buildArgs += $PSScriptRoot
& docker @buildArgs
if ($LASTEXITCODE -ne 0) { throw 'Failed to build the GB28181 MP4 simulator image.' }

$existing = @(docker ps -aq --filter "label=$ContainerLabel")
if ($existing.Count -gt 0) {
    & docker rm -f @existing | Out-Null
    if ($LASTEXITCODE -ne 0) { throw 'Failed to replace existing simulator containers.' }
}

New-Item -ItemType Directory -Force -Path $ConfigRoot | Out-Null
$manifestDevices = @()
$utf8NoBom = [System.Text.UTF8Encoding]::new($false)
$domain = [string]$connection.sip_domain
$civilCode = $domain.Substring(0, 6)

for ($index = 0; $index -lt $videos.Count; $index++) {
    $number = $DeviceNumberStart + $index
    $deviceId = $domain + '118' + $number.ToString('D7')
    $channelId = $domain + '132' + $number.ToString('D7')
    $containerName = 'cvops-gb28181-mp4-' + $number.ToString('D3')
    $configPath = Join-Path $ConfigRoot ($containerName + '.json')
    $video = $videos[$index]

    $config = [ordered]@{
        localSipPort = 5060
        serverID = [string]$connection.sip_id
        realm = $domain
        serverAddr = "polaris-wvp:$($connection.sip_port)"
        userName = $deviceId
        password = [string]$connection.sip_password
        regExpire = 3600
        keepaliveInterval = 30
        maxKeepaliveRetry = 3
        transport = 'udp'
        gbID = $deviceId
        videoFile = "/videos/$($video.Name)"
        devices = @(
            [ordered]@{
                deviceID = $channelId
                name = $video.BaseName
                manufacturer = 'CVOPS'
                model = 'MP4-LOOP'
                owner = 'CVOPS'
                civilCode = $civilCode
                address = "virtual://$($video.Name)"
                parental = '0'
                safeWay = '0'
                registerWay = '1'
                secrecy = '0'
                status = 'ON'
            }
        )
    }
    [System.IO.File]::WriteAllText($configPath, ($config | ConvertTo-Json -Depth 6), $utf8NoBom)

    $runArgs = @(
        'run', '-d',
        '--name', $containerName,
        '--restart', 'unless-stopped',
        '--label', $ContainerLabel,
        '--label', "com.cvops.gb28181.device-id=$deviceId",
        '--label', "com.cvops.gb28181.channel-id=$channelId",
        '--network', $networkName,
        '--mount', "type=bind,source=$configPath,target=/app/config/sim.conf,readonly",
        '--mount', "type=bind,source=$VideoRoot,target=/videos,readonly",
        $Image
    )
    & docker @runArgs | Out-Null
    if ($LASTEXITCODE -ne 0) { throw "Failed to start $containerName" }

    $manifestDevices += [pscustomobject][ordered]@{
        container = $containerName
        device_id = $deviceId
        channel_id = $channelId
        channel_name = $video.BaseName
        video_file = $video.FullName
        loop = $true
    }
}

$manifest = [ordered]@{
    engine = 'lzh2nix/gb28181Simulator + CVOPS MP4 patch'
    upstream_commit = 'e2a6097e5af9efcc719a64d1276f6d4551585142'
    generated_at = (Get-Date).ToString('o')
    wvp_ui = [string]$connection.wvp_ui
    sip_server = "$(($connection.advertised_ip)):$($connection.sip_port)"
    devices = $manifestDevices
}
[System.IO.File]::WriteAllText($ManifestFile, ($manifest | ConvertTo-Json -Depth 6), $utf8NoBom)

$passwordBytes = [System.Text.Encoding]::UTF8.GetBytes([string]$connection.wvp_password)
$passwordMd5 = [System.BitConverter]::ToString(
    [System.Security.Cryptography.MD5]::Create().ComputeHash($passwordBytes)
).Replace('-', '').ToLowerInvariant()
$wvpBase = ([string]$connection.wvp_ui).TrimEnd('/')
$loginUri = $wvpBase + '/api/user/login?username=' + [uri]::EscapeDataString([string]$connection.wvp_username) + '&password=' + $passwordMd5
$login = (Invoke-WebRequest -UseBasicParsing -Method Get -Uri $loginUri).Content | ConvertFrom-Json
$token = [string]$login.data.accessToken
if ([string]::IsNullOrWhiteSpace($token)) { throw 'WVP login failed while verifying simulated devices.' }
$headers = @{'access-token' = $token}

$expectedIds = @($manifestDevices | ForEach-Object { $_.device_id })
$registered = @()
for ($attempt = 0; $attempt -lt 45; $attempt++) {
    Start-Sleep -Seconds 2
    $catalogUri = $wvpBase + '/api/device/query/devices?page=1&count=1000'
    $response = (Invoke-WebRequest -UseBasicParsing -Method Get -Uri $catalogUri -Headers $headers).Content | ConvertFrom-Json
    $catalog = if ($null -ne $response.data) { $response.data } else { $response }
    $registered = @($catalog.list | Where-Object {
        $isOnline = if ($null -ne $_.onLine) { [bool]$_.onLine } else { [bool]$_.status }
        $expectedIds -contains $_.deviceId -and $isOnline
    })
    if ($registered.Count -eq $expectedIds.Count) { break }
}

if ($registered.Count -ne $expectedIds.Count) {
    docker logs --tail 80 $manifestDevices[0].container
    throw "Only $($registered.Count) of $($expectedIds.Count) simulated devices registered with WVP."
}

# The simulator emits UTF-8 MANSCDP XML. Set WVP explicitly before reloading
# Catalog, otherwise its GB2312 default permanently corrupts Chinese names.
foreach ($device in $registered) {
    $device.charset = 'UTF-8'
    $deviceJson = $device | ConvertTo-Json -Depth 8 -Compress
    Invoke-WebRequest -UseBasicParsing -Method Post `
        -Uri ($wvpBase + '/api/device/query/device/update') `
        -Headers $headers -ContentType 'application/json; charset=utf-8' -Body $deviceJson | Out-Null
    Invoke-WebRequest -UseBasicParsing -Method Get `
        -Uri ($wvpBase + '/api/device/query/devices/' + $device.deviceId + '/sync') `
        -Headers $headers | Out-Null
}

$syncedChannels = @()
for ($attempt = 0; $attempt -lt 30; $attempt++) {
    Start-Sleep -Seconds 1
    $syncedChannels = @()
    foreach ($mapping in $manifestDevices) {
        $channelUri = $wvpBase + '/api/device/query/devices/' + $mapping.device_id + '/channels?page=1&count=100'
        $channelHttp = Invoke-WebRequest -UseBasicParsing -Method Get -Uri $channelUri -Headers $headers
        $channelJson = [System.Text.Encoding]::UTF8.GetString($channelHttp.RawContentStream.ToArray())
        $channelResponse = $channelJson | ConvertFrom-Json
        $channelCatalog = if ($null -ne $channelResponse.data) { $channelResponse.data } else { $channelResponse }
        $match = @($channelCatalog.list | Where-Object {
            $_.deviceId -eq $mapping.channel_id -and $_.name -eq $mapping.channel_name
        })
        if ($match.Count -eq 1) { $syncedChannels += $mapping.channel_id }
    }
    if ($syncedChannels.Count -eq $manifestDevices.Count) { break }
}
if ($syncedChannels.Count -ne $manifestDevices.Count) {
    throw "Only $($syncedChannels.Count) of $($manifestDevices.Count) simulated channel catalogs synced with exact UTF-8 names."
}

$manifestDevices | Select-Object device_id, channel_id, channel_name, video_file | Format-Table -AutoSize
Write-Host "Registered $($registered.Count) MP4 GB28181 devices with WVP."
Write-Host "Verified $($syncedChannels.Count) UTF-8 channel catalogs."
Write-Host "Manifest: $ManifestFile"
