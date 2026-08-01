[CmdletBinding()]
param(
    [Parameter(Mandatory = $true)]
    [string]$RegistryBase,
    [Parameter(Mandatory = $true)]
    [string]$TokenUrl,
    [Parameter(Mandatory = $true)]
    [string]$Repository,
    [string]$Reference = 'master',
    [Parameter(Mandatory = $true)]
    [ValidatePattern('^sha256:[0-9a-f]{64}$')]
    [string]$ExpectedManifestDigest,
    [Parameter(Mandatory = $true)]
    [string]$ImageTag,
    [string]$CacheDirectory = '',
    [ValidateRange(1, 32)]
    [int]$Parallelism = 24
)

$ErrorActionPreference = 'Stop'
$ProjectRoot = (Resolve-Path (Join-Path $PSScriptRoot '..\..')).Path
if (-not $CacheDirectory) {
    $CacheDirectory = Join-Path $ProjectRoot 'server\data\wvp-runtime\registry-cache'
}
$CacheDirectory = [System.IO.Path]::GetFullPath($CacheDirectory)
$runtimeRoot = [System.IO.Path]::GetFullPath((Join-Path $ProjectRoot 'server\data\wvp-runtime'))
if (-not $CacheDirectory.StartsWith($runtimeRoot, [System.StringComparison]::OrdinalIgnoreCase)) {
    throw "Cache directory must remain inside $runtimeRoot"
}

$compressedRoot = Join-Path $CacheDirectory 'compressed'
$layoutRoot = Join-Path $CacheDirectory 'docker-layout'
$blobRoot = Join-Path $layoutRoot 'blobs\sha256'
New-Item -ItemType Directory -Force -Path $compressedRoot, $blobRoot | Out-Null

function Get-Token {
    $response = Invoke-RestMethod -Uri $TokenUrl -TimeoutSec 30
    if (-not $response.token) { throw 'Registry did not return a bearer token.' }
    return [string]$response.token
}

function Invoke-RegistryJson {
    param(
        [Parameter(Mandatory = $true)][string]$Uri,
        [Parameter(Mandatory = $true)][string]$Accept,
        [Parameter(Mandatory = $true)][string]$Token
    )
    return Invoke-RestMethod -Uri $Uri -Headers @{
        Authorization = "Bearer $Token"
        Accept = $Accept
    } -TimeoutSec 60
}

function Assert-FileDigest {
    param(
        [Parameter(Mandatory = $true)][string]$Path,
        [Parameter(Mandatory = $true)][string]$Digest
    )
    if (-not (Test-Path -LiteralPath $Path)) { return $false }
    $actual = (Get-FileHash -LiteralPath $Path -Algorithm SHA256).Hash.ToLowerInvariant()
    return $actual -eq $Digest.Substring(7)
}

function Receive-Blob {
    param(
        [Parameter(Mandatory = $true)][string]$Digest,
        [Parameter(Mandatory = $true)][long]$Size,
        [Parameter(Mandatory = $true)][string]$Token
    )
    $hex = $Digest.Substring(7)
    $target = Join-Path $compressedRoot $hex
    if (Assert-FileDigest -Path $target -Digest $Digest) {
        Write-Host "Using verified cached layer $Digest"
        return $target
    }

    $url = "$RegistryBase/v2/$Repository/blobs/$Digest"
    $partCount = [Math]::Min($Parallelism, [Math]::Max(1, [Math]::Ceiling($Size / 8MB)))
    $chunkSize = [long][Math]::Ceiling($Size / $partCount)
    $jobs = @()

    for ($index = 0; $index -lt $partCount; $index++) {
        $start = [long]$index * $chunkSize
        if ($start -ge $Size) { break }
        $end = [Math]::Min($Size - 1, $start + $chunkSize - 1)
        $partPath = "$target.part-$($index.ToString('D3'))"
        $expectedLength = $end - $start + 1
        $existingLength = if (Test-Path -LiteralPath $partPath) {
            (Get-Item -LiteralPath $partPath).Length
        } else { 0 }
        if ($existingLength -eq $expectedLength) { continue }
        if ($existingLength -gt $expectedLength) {
            throw "Range part $partPath is larger than expected."
        }
        $jobs += Start-Job -ScriptBlock {
            param($CurlUrl, $InitialToken, $RefreshTokenUrl, $RangeStart, $RangeEnd, $OutputPath, $ExpectedLength)
            $tokenForAttempt = $InitialToken
            for ($attempt = 0; $attempt -lt 60; $attempt++) {
                $currentLength = if (Test-Path -LiteralPath $OutputPath) {
                    (Get-Item -LiteralPath $OutputPath).Length
                } else { 0 }
                if ($currentLength -eq $ExpectedLength) { return }
                if ($currentLength -gt $ExpectedLength) {
                    throw "Range part is larger than expected."
                }
                if ($attempt -gt 0) {
                    try {
                        $tokenForAttempt = [string](Invoke-RestMethod -Uri $RefreshTokenUrl -TimeoutSec 30).token
                    } catch {
                        Start-Sleep -Seconds 2
                        continue
                    }
                }
                $requestStart = $RangeStart + $currentLength
                $remainingLength = $ExpectedLength - $currentLength
                $resumePath = "$OutputPath.resume"
                if (Test-Path -LiteralPath $resumePath) { [System.IO.File]::Delete($resumePath) }
                & curl.exe -fLs --connect-timeout 20 --max-time 90 `
                    -H "Authorization: Bearer $tokenForAttempt" `
                    -H "Range: bytes=$requestStart-$RangeEnd" `
                    -o $resumePath $CurlUrl
                $receivedLength = if (Test-Path -LiteralPath $resumePath) {
                    (Get-Item -LiteralPath $resumePath).Length
                } else { 0 }
                if ($receivedLength -gt $remainingLength) {
                    throw "Registry ignored requested range $requestStart-$RangeEnd."
                }
                if ($receivedLength -gt 0) {
                    $destination = [System.IO.File]::Open($OutputPath, [System.IO.FileMode]::Append, [System.IO.FileAccess]::Write)
                    $source = [System.IO.File]::OpenRead($resumePath)
                    try { $source.CopyTo($destination) } finally {
                        $source.Dispose()
                        $destination.Dispose()
                    }
                    [System.IO.File]::Delete($resumePath)
                }
                Start-Sleep -Seconds 1
            }
            throw "Range $RangeStart-$RangeEnd did not finish after 60 resumable attempts."
        } -ArgumentList $url, $Token, $TokenUrl, $start, $end, $partPath, $expectedLength
    }

    if ($jobs.Count -gt 0) {
        Write-Host "Downloading $Digest ($([Math]::Round($Size / 1MB, 1)) MiB) with $($jobs.Count) parallel range requests"
        $jobs | Wait-Job | Out-Null
        $errors = @()
        foreach ($job in $jobs) {
            try { Receive-Job -Job $job -ErrorAction Stop | Out-Host } catch { $errors += $_ }
        }
        $jobs | Remove-Job -Force
        if ($errors.Count -gt 0) { throw $errors[0] }
    }

    $output = [System.IO.File]::Open($target, [System.IO.FileMode]::Create, [System.IO.FileAccess]::Write)
    try {
        for ($index = 0; $index -lt $partCount; $index++) {
            $partPath = "$target.part-$($index.ToString('D3'))"
            $input = [System.IO.File]::OpenRead($partPath)
            try { $input.CopyTo($output) } finally { $input.Dispose() }
        }
    } finally {
        $output.Dispose()
    }
    if ((Get-Item -LiteralPath $target).Length -ne $Size) {
        throw "Downloaded blob $Digest has an unexpected size."
    }
    if (-not (Assert-FileDigest -Path $target -Digest $Digest)) {
        throw "Downloaded blob $Digest failed SHA-256 verification."
    }
    return $target
}

$token = Get-Token
$index = Invoke-RegistryJson `
    -Uri "$RegistryBase/v2/$Repository/manifests/$Reference" `
    -Accept 'application/vnd.oci.image.index.v1+json, application/vnd.docker.distribution.manifest.list.v2+json' `
    -Token $token
$descriptor = $index.manifests | Where-Object {
    $_.platform.os -eq 'linux' -and $_.platform.architecture -eq 'amd64'
} | Select-Object -First 1
if (-not $descriptor) { throw 'Registry image has no linux/amd64 manifest.' }
if ($descriptor.digest -ne $ExpectedManifestDigest) {
    throw "Registry manifest is $($descriptor.digest); expected $ExpectedManifestDigest."
}

$manifest = Invoke-RegistryJson `
    -Uri "$RegistryBase/v2/$Repository/manifests/$($descriptor.digest)" `
    -Accept 'application/vnd.oci.image.manifest.v1+json, application/vnd.docker.distribution.manifest.v2+json' `
    -Token $token

$configDigest = [string]$manifest.config.digest
$configPath = Receive-Blob -Digest $configDigest -Size ([long]$manifest.config.size) -Token $token
$config = Get-Content -LiteralPath $configPath -Raw | ConvertFrom-Json
if ($config.os -ne 'linux' -or $config.architecture -ne 'amd64') {
    throw 'Image configuration is not linux/amd64.'
}
if ($config.rootfs.diff_ids.Count -ne $manifest.layers.Count) {
    throw 'Image layer count does not match rootfs diff IDs.'
}

$layoutConfigPath = Join-Path $blobRoot $configDigest.Substring(7)
[System.IO.File]::Copy($configPath, $layoutConfigPath, $true)
$layerPaths = @()
$layerSources = [ordered]@{}

for ($indexValue = 0; $indexValue -lt $manifest.layers.Count; $indexValue++) {
    $layer = $manifest.layers[$indexValue]
    $token = Get-Token
    $compressedPath = Receive-Blob -Digest ([string]$layer.digest) -Size ([long]$layer.size) -Token $token
    $diffId = [string]$config.rootfs.diff_ids[$indexValue]
    $uncompressedPath = Join-Path $blobRoot $diffId.Substring(7)

    if (-not (Assert-FileDigest -Path $uncompressedPath -Digest $diffId)) {
        Write-Host "Expanding and verifying layer $($layer.digest)"
        $input = [System.IO.File]::OpenRead($compressedPath)
        $gzip = [System.IO.Compression.GZipStream]::new($input, [System.IO.Compression.CompressionMode]::Decompress)
        $output = [System.IO.File]::Open($uncompressedPath, [System.IO.FileMode]::Create, [System.IO.FileAccess]::Write)
        try { $gzip.CopyTo($output) } finally {
            $output.Dispose()
            $gzip.Dispose()
            $input.Dispose()
        }
        if (-not (Assert-FileDigest -Path $uncompressedPath -Digest $diffId)) {
            throw "Expanded layer $($layer.digest) failed rootfs diff ID verification."
        }
    }

    $relativePath = "blobs/sha256/$($diffId.Substring(7))"
    $layerPaths += $relativePath
    $layerSources.Add($diffId, [ordered]@{
        mediaType = 'application/vnd.oci.image.layer.v1.tar'
        size = (Get-Item -LiteralPath $uncompressedPath).Length
        digest = $diffId
    })
}

$manifestEntry = [ordered]@{
    Config = "blobs/sha256/$($configDigest.Substring(7))"
    RepoTags = @($ImageTag)
    Layers = $layerPaths
    LayerSources = $layerSources
}
$manifestJson = ConvertTo-Json -InputObject @($manifestEntry) -Depth 10 -Compress
$topLayerHex = ([string]$config.rootfs.diff_ids[-1]).Substring(7)
$repositoriesJson = ConvertTo-Json -InputObject @{
    ($ImageTag.Split(':')[0]) = @{ ($ImageTag.Split(':')[-1]) = $topLayerHex }
} -Depth 5 -Compress
$utf8NoBom = [System.Text.UTF8Encoding]::new($false)
[System.IO.File]::WriteAllText((Join-Path $layoutRoot 'manifest.json'), $manifestJson, $utf8NoBom)
[System.IO.File]::WriteAllText((Join-Path $layoutRoot 'repositories'), $repositoriesJson, $utf8NoBom)

$archivePath = Join-Path $CacheDirectory 'image.tar'
if (Test-Path -LiteralPath $archivePath) { [System.IO.File]::Delete($archivePath) }
& tar.exe -cf $archivePath -C $layoutRoot blobs manifest.json repositories
if ($LASTEXITCODE -ne 0) { throw 'Failed to create Docker image archive.' }
& docker image load -i $archivePath
if ($LASTEXITCODE -ne 0) { throw 'Docker rejected the verified image archive.' }
& docker image inspect $ImageTag --format '{{.Id}} {{.RepoTags}}'
if ($LASTEXITCODE -ne 0) { throw 'Imported image is not available under the requested tag.' }
