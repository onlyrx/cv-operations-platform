$ErrorActionPreference = 'Stop'
$containers = @(docker ps -aq --filter 'label=com.cvops.gb28181-simulator=true')
if ($containers.Count -eq 0) {
    Write-Host 'No CVOPS GB28181 MP4 simulator containers are running.'
    exit 0
}

& docker rm -f @containers | Out-Null
if ($LASTEXITCODE -ne 0) { throw 'Failed to stop one or more simulator containers.' }
Write-Host "Stopped $($containers.Count) GB28181 MP4 simulator containers."
