param(
    [string]$RemoteUrl = '',
    [string]$CommitMessage = 'Publish CV Operations Platform'
)

$ErrorActionPreference = 'Stop'
$ProjectRoot = (Resolve-Path (Join-Path $PSScriptRoot '..')).Path
Set-Location -LiteralPath $ProjectRoot

if (-not (Test-Path -LiteralPath '.git')) {
    git init -b main
    if ($LASTEXITCODE -ne 0) { throw 'Unable to initialize the local Git repository.' }
}
if (-not $RemoteUrl) {
    $RemoteUrl = Read-Host 'GitHub or Gitee repository URL'
}
if ($RemoteUrl -notmatch '^(https://|ssh://|git@).+') {
    throw 'Remote URL must use HTTPS or SSH.'
}

npm run check:release
if ($LASTEXITCODE -ne 0) { throw 'Release boundary check failed.' }

$existingOrigin = git remote get-url origin 2>$null
if ($LASTEXITCODE -eq 0) {
    if ($existingOrigin.Trim() -ne $RemoteUrl.Trim()) {
        throw "The existing origin is $existingOrigin. Remove or update it explicitly before publishing elsewhere."
    }
} else {
    git remote add origin $RemoteUrl
    if ($LASTEXITCODE -ne 0) { throw 'Unable to add the origin remote.' }
}

$changes = git status --porcelain
if ($changes) {
    git add --all
    if ($LASTEXITCODE -ne 0) { throw 'Unable to stage release files.' }
    git config user.name 2>$null
    if ($LASTEXITCODE -ne 0) { git config user.name 'CV Operations Platform' }
    git config user.email 2>$null
    if ($LASTEXITCODE -ne 0) { git config user.email 'opensource@cvops.local' }
    git commit -m $CommitMessage
    if ($LASTEXITCODE -ne 0) { throw 'Unable to create the release commit.' }
}

git push --set-upstream origin main
if ($LASTEXITCODE -ne 0) { throw 'Git push failed. Check repository permissions and Git credentials.' }
