<#
.SYNOPSIS
    Install, upgrade, or uninstall Antigravity Gemini Bridge on Windows.

.DESCRIPTION
    Supports both local checkout installs and one-line remote installs via:
      irm https://raw.githubusercontent.com/Plexora-Systems-Inc/antigravity-gemini-bridge/main/scripts/install.ps1 | iex
#>
[CmdletBinding(DefaultParameterSetName = 'Global')]
param(
    [Parameter(ParameterSetName = 'Global')][switch]$Global,
    [Parameter(Mandatory = $true, ParameterSetName = 'Workspace')][string]$Workspace,
    [ValidatePattern('^[a-p]{32}$')][string]$ExtId,
    [ValidateSet('chrome','chromium','brave','edge','all')][string]$Browser = 'chrome',
    [string]$Repo = '',
    [string]$Version = '',
    [switch]$DryRun,
    [switch]$NoCheck,
    [switch]$PatchGlobalMcp,
    [switch]$Uninstall,
    [switch]$PurgeData
)
$ErrorActionPreference = 'Stop'

$RepoSlug = 'antigravity-gemini-bridge'
$DefaultRepo = if ($env:AGB_REPO) { $env:AGB_REPO } else { 'Plexora-Systems-Inc/antigravity-gemini-bridge' }
if (-not $Repo) { $Repo = $DefaultRepo }
if ($Repo -notmatch '^[A-Za-z0-9._-]+/[A-Za-z0-9._-]+$') {
    throw "Invalid -Repo format '$Repo' (expected <owner/repo>)."
}
if ($Version -and ($Version -notmatch '^v(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)([.-][0-9A-Za-z.-]+)?$')) {
    throw "Invalid -Version tag '$Version' (expected e.g. v0.1.0)."
}
if ($PurgeData -and -not $Uninstall) { throw '-PurgeData requires -Uninstall' }
if ($PatchGlobalMcp -and $Workspace) { throw '-PatchGlobalMcp is only supported with -Global' }

$action = if ($Uninstall) { 'uninstall' } else { 'install' }
$owner = 'global'
$target = Join-Path $env:USERPROFILE '.gemini\config\plugins\gemini-bridge'
if ($Workspace) {
    $owner = $ExecutionContext.SessionState.Path.GetUnresolvedProviderPathFromPSPath($Workspace)
    if ($owner.Length -gt 3) { $owner = $owner.TrimEnd('\') }
    $target = Join-Path $owner '.agents\plugins\gemini-bridge'
}
$localRootBase = if ($env:LOCALAPPDATA) { $env:LOCALAPPDATA } else { Join-Path $env:USERPROFILE 'AppData\Local' }
$localBase = Join-Path $localRootBase $RepoSlug
$runtimeTarget = Join-Path $localBase 'runtime'
$extTarget = Join-Path $localBase 'extension'

$localRoot = ''
if ($PSScriptRoot) {
    $candidate = Split-Path -Parent $PSScriptRoot
    if ((Test-Path -LiteralPath (Join-Path $candidate 'plugin\plugin.json') -PathType Leaf) -and
        (Test-Path -LiteralPath (Join-Path $candidate 'scripts\register_native_host.py') -PathType Leaf) -and
        (Test-Path -LiteralPath (Join-Path $candidate 'extension\manifest.json') -PathType Leaf)) {
        $localRoot = $candidate
    }
}
$useRemote = [bool]($Version -or -not $localRoot)

if ($DryRun -and $useRemote) {
    $remoteDesc = if ($Version) {
        "https://github.com/$Repo/releases/download/$Version/${RepoSlug}-${Version}.zip (SHA-256 verified)"
    } else {
        "https://github.com/$Repo/releases/latest (fallback: https://github.com/$Repo/archive/refs/heads/main.zip)"
    }
    Write-Output '[dry-run] Mode: remote bootstrap (no downloads or disk modifications performed)'
    Write-Output "[dry-run] Action: $action ($Browser)"
    Write-Output "[dry-run] Source repository: $Repo"
    Write-Output "[dry-run] Remote source: $remoteDesc"
    Write-Output "[dry-run] Plugin target: $target"
    Write-Output "[dry-run] Runtime target: $runtimeTarget"
    Write-Output "[dry-run] Extension target: $extTarget"
    Write-Output "Would $action $target and $Browser host in $runtimeTarget (patch MCP=$PatchGlobalMcp, purge=$PurgeData)"
    return
}

$probe = 'import sys; assert sys.version_info >= (3, 10); print(sys.executable)'
if (Get-Command py.exe -ErrorAction SilentlyContinue) {
    $python = & py.exe -3 -B -c $probe
} else {
    $python = & python.exe -B -c $probe
}
if ($LASTEXITCODE -ne 0 -or !$python -or !(Test-Path -LiteralPath $python -PathType Leaf)) {
    throw 'Install Python 3.10 or newer with SQLite FTS5.'
}
function Invoke-BridgePython {
    & $python -B @args
    if ($LASTEXITCODE -ne 0) { throw "Bridge command failed ($LASTEXITCODE)" }
}

function Assert-Sha256Match {
    param([string]$ChecksumsPath, [string]$ZipPath)
    $targetName = Split-Path -Leaf $ZipPath
    $expected = $null
    foreach ($line in Get-Content -LiteralPath $ChecksumsPath -Encoding UTF8) {
        $trimmed = $line.Trim()
        if (-not $trimmed) { continue }
        $parts = $trimmed -split '\s+'
        if ($parts.Count -ge 2 -and (Split-Path -Leaf ($parts[-1].TrimStart('*'))) -eq $targetName) {
            $expected = $parts[0].ToLowerInvariant()
            break
        }
    }
    if (-not $expected -or $expected.Length -ne 64) {
        throw "Missing valid SHA-256 entry for $targetName in $ChecksumsPath"
    }
    $actual = (Get-FileHash -LiteralPath $ZipPath -Algorithm SHA256).Hash.ToLowerInvariant()
    if ($actual -ne $expected) {
        throw "SHA-256 mismatch for ${targetName}: expected $expected, got $actual"
    }
}

function Invoke-SafeExtractBundle {
    param([string]$ZipPath, [string]$OutDir)
    $pyScript = @'
import pathlib, stat, sys, zipfile
zip_path = pathlib.Path(sys.argv[1])
out_dir = pathlib.Path(sys.argv[2]).resolve()
with zipfile.ZipFile(zip_path) as zf:
    for info in zf.infolist():
        name = info.filename
        if not name or name.startswith("/") or "\\" in name:
            raise SystemExit(f"Unsafe archive entry path: {name}")
        rel = pathlib.PurePosixPath(name)
        if ".." in rel.parts or (rel.parts and ":" in rel.parts[0]):
            raise SystemExit(f"Unsafe path traversal entry: {name}")
        mode = (info.external_attr >> 16) & 0o170000
        if stat.S_ISLNK(mode):
            raise SystemExit(f"Refusing symlink in archive: {name}")
    zf.extractall(out_dir)

def is_bundle_root(p: pathlib.Path) -> bool:
    return (
        (p / "plugin" / "plugin.json").is_file()
        and (p / "scripts" / "register_native_host.py").is_file()
        and (p / "extension" / "manifest.json").is_file()
    )

candidates = [out_dir] if is_bundle_root(out_dir) else []
for p in out_dir.iterdir():
    if p.is_dir() and is_bundle_root(p):
        candidates.append(p)
if len(candidates) != 1:
    raise SystemExit(f"Expected exactly 1 bridge source root in archive, found {len(candidates)}")
print(str(candidates[0]))
'@
    $extracted = & $python -B -c $pyScript $ZipPath $OutDir
    if ($LASTEXITCODE -ne 0 -or -not $extracted) {
        throw "Failed to safely extract archive $ZipPath"
    }
    return ($extracted | Select-Object -Last 1).Trim()
}

$downloadDir = ''
try {
    $root = $localRoot
    $installSource = "Local checkout ($localRoot)"
    if ($useRemote) {
        $downloadDir = Join-Path ([IO.Path]::GetTempPath()) ("agb-install-" + [guid]::NewGuid().ToString('N'))
        $extractDir = Join-Path $downloadDir 'extracted'
        New-Item -ItemType Directory -Path $extractDir -Force | Out-Null

        $releaseTag = $Version
        if (-not $releaseTag) {
            try {
                $rel = Invoke-RestMethod -Uri "https://api.github.com/repos/$Repo/releases/latest" `
                    -Headers @{ Accept = 'application/vnd.github+json' } -TimeoutSec 20
                if ($rel -and $rel.tag_name) { $releaseTag = [string]$rel.tag_name }
            } catch {
                $releaseTag = ''
            }
        }
        if ($releaseTag) {
            $zipName = "${RepoSlug}-${releaseTag}.zip"
            $baseUrl = "https://github.com/$Repo/releases/download/$releaseTag"
            $zipPath = Join-Path $downloadDir $zipName
            $sumsPath = Join-Path $downloadDir 'SHA256SUMS.txt'
            Write-Output "Downloading $RepoSlug $releaseTag from $Repo..."
            Invoke-WebRequest -Uri "$baseUrl/$zipName" -OutFile $zipPath -TimeoutSec 60
            Invoke-WebRequest -Uri "$baseUrl/SHA256SUMS.txt" -OutFile $sumsPath -TimeoutSec 30
            Assert-Sha256Match -ChecksumsPath $sumsPath -ZipPath $zipPath
            Write-Output "SHA-256 verified: $zipName"
            $root = Invoke-SafeExtractBundle -ZipPath $zipPath -OutDir $extractDir
            $installSource = "GitHub Release $Repo@$releaseTag (SHA-256 verified)"
        } else {
            Write-Output "No GitHub Release published yet for $Repo; falling back to main branch archive..."
            $zipPath = Join-Path $downloadDir 'main.zip'
            Invoke-WebRequest -Uri "https://github.com/$Repo/archive/refs/heads/main.zip" -OutFile $zipPath -TimeoutSec 60
            $root = Invoke-SafeExtractBundle -ZipPath $zipPath -OutDir $extractDir
            $installSource = "GitHub archive $Repo@main"
        }
    }

    $register = Join-Path $root 'scripts\register_native_host.py'
    $hostArgs = @($action, '--owner', $owner, '--browser', $Browser.ToLowerInvariant(), '--deploy-plugin', '--deploy-extension')
    $patchArgs = @('--python', $python, '--server-script', (Join-Path $target 'server\mcp_server.py'))
    if ($ExtId -and !$Uninstall) { $hostArgs += @('--ext-id', $ExtId) }
    if ($Uninstall) { $patchArgs += @('--action', 'remove') }
    if ($DryRun) {
        $hostArgs += '--dry-run'
        $patchArgs += '--dry-run'
    }
    Invoke-BridgePython $register @hostArgs
    if (!$DryRun -and !$Uninstall) {
        Invoke-BridgePython $register patch-plugin-mcp --config (Join-Path $target 'mcp_config.json')
    }
    if ($PatchGlobalMcp) {
        Invoke-BridgePython (Join-Path $root 'scripts\patch_mcp_config.py') @patchArgs
    }
    if ($PurgeData) {
        if ($DryRun) { Write-Output 'Would purge bridge data after the last owner is removed.' }
        else { Invoke-BridgePython $register purge-data --confirm-purge }
    }
    if (!$NoCheck -and !$DryRun -and !$Uninstall) {
        Invoke-BridgePython (Join-Path $target 'server\cli.py') doctor --json
        Write-Output ''
        Write-Output "Installed Antigravity Gemini Bridge ($installSource)"
        Write-Output "  Plugin path : $target"
        Write-Output "  Extension   : $extTarget  (chrome://extensions -> Developer mode -> Load unpacked)"
        Write-Output "  Runtime     : $runtimeTarget"
    }
} finally {
    if ($downloadDir -and (Test-Path -LiteralPath $downloadDir)) {
        Remove-Item -LiteralPath $downloadDir -Recurse -Force -ErrorAction SilentlyContinue
    }
}
