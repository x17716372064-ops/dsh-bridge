[CmdletBinding()]
param(
    [string]$ProfileDir = (Join-Path $env:USERPROFILE '.dsh\profiles\desktop'),
    [string]$DshHome = (Join-Path $env:USERPROFILE '.dsh'),
    [string]$AntigravityPluginsDir = (Join-Path $env:USERPROFILE '.gemini\config\plugins'),
    [switch]$SkipBuild
)

Set-StrictMode -Version Latest
$ErrorActionPreference = 'Stop'

$ScriptDir = Split-Path -Parent $MyInvocation.MyCommand.Path
$RepoRoot = Split-Path -Parent $ScriptDir
$DshSource = Join-Path $RepoRoot 'packages\dsh-plugin-commander-bridge'
$AgySource = Join-Path $RepoRoot 'packages\antigravity-plugin-dsh-bridge'

$Utf8NoBom = New-Object System.Text.UTF8Encoding($false)
$CommonScript = Join-Path $ScriptDir 'lib\DshBridgeProfile.ps1'
if (-not (Test-Path -LiteralPath $CommonScript -PathType Leaf)) {
    throw "dsh-bridge install: shared helper not found: $CommonScript"
}
. $CommonScript

function Fail {
    param([Parameter(Mandatory = $true)][string]$Message)
    throw "dsh-bridge install: $Message"
}

function Write-Step {
    param([Parameter(Mandatory = $true)][string]$Message)
    Write-Host "==> $Message" -ForegroundColor Cyan
}

function Read-JsonFile {
    param(
        [Parameter(Mandatory = $true)][string]$Path,
        [Parameter(Mandatory = $true)][string]$Label
    )
    try {
        return (Get-Content -LiteralPath $Path -Raw -Encoding UTF8 | ConvertFrom-Json)
    } catch {
        Fail "Cannot parse $Label at $Path : $($_.Exception.Message)"
    }
}

function Copy-FileIfExists {
    param(
        [Parameter(Mandatory = $true)][string]$Source,
        [Parameter(Mandatory = $true)][string]$Destination
    )
    if (Test-Path -LiteralPath $Source) {
        Copy-Item -LiteralPath $Source -Destination $Destination -Force
    }
}

function Assert-Profile {
    param([Parameter(Mandatory = $true)][string]$PathValue)
    if (-not (Test-Path -LiteralPath $PathValue -PathType Container)) {
        Fail "DeepSeek Harness profile directory not found: $PathValue"
    }
    if (-not (Test-Path -LiteralPath (Join-Path $PathValue 'package.json') -PathType Leaf)) {
        Fail "Not a DeepSeek Harness profile (package.json missing): $PathValue"
    }
}

function Assert-OwnedDshTarget {
    param([Parameter(Mandatory = $true)][string]$Target)
    if (-not (Test-Path -LiteralPath $Target)) {
        return
    }
    $manifestPath = Join-Path $Target 'package.json'
    if (-not (Test-Path -LiteralPath $manifestPath -PathType Leaf)) {
        Fail "Existing $Target has no package.json. Refusing to overwrite something this script does not own."
    }
    $manifest = Read-JsonFile $manifestPath 'the existing DSH plugin package.json'
    $name = Get-DshBridgeJsonProperty $manifest 'name'
    if ($name -ne 'dsh-plugin-commander-bridge') {
        Fail "Existing $Target belongs to '$name', not dsh-plugin-commander-bridge. Refusing to overwrite it."
    }
}

function Assert-OwnedAgyTarget {
    param([Parameter(Mandatory = $true)][string]$Target)
    if (-not (Test-Path -LiteralPath $Target)) {
        return
    }
    $manifestPath = Join-Path $Target 'plugin.json'
    if (-not (Test-Path -LiteralPath $manifestPath -PathType Leaf)) {
        Fail "Existing $Target has no plugin.json. Refusing to overwrite something this script does not own."
    }
    $manifest = Read-JsonFile $manifestPath 'the existing Antigravity plugin manifest'
    $name = Get-DshBridgeJsonProperty $manifest 'name'
    if ($name -ne 'dsh-bridge') {
        Fail "Existing $Target belongs to '$name', not dsh-bridge. Refusing to overwrite it."
    }
}

function New-StagingDirectory {
    param(
        [Parameter(Mandatory = $true)][string]$Parent,
        [Parameter(Mandatory = $true)][string]$Prefix
    )
    if (-not (Test-Path -LiteralPath $Parent)) {
        New-Item -ItemType Directory -Path $Parent -Force | Out-Null
    }
    $directory = Join-Path $Parent ($Prefix + [guid]::NewGuid().ToString('N'))
    New-Item -ItemType Directory -Path $directory | Out-Null
    return $directory
}

function Remove-StaleStagingDirectories {
    param(
        [Parameter(Mandatory = $true)][string]$Parent
    )
    if ([string]::IsNullOrWhiteSpace($Parent) -or -not (Test-Path -LiteralPath $Parent -PathType Container)) {
        return
    }
    # Never traverse a linked/reparse parent: staging residue may only be
    # cleaned inside a real directory that belongs to this installation.
    $parentItem = Get-Item -LiteralPath $Parent -Force -ErrorAction SilentlyContinue
    if ($null -eq $parentItem -or ($parentItem.Attributes -band [System.IO.FileAttributes]::ReparsePoint) -ne 0) {
        Write-Warning "Skipping staging cleanup because parent is a link or missing: $Parent"
        return
    }
    try {
        $resolvedParent = (Resolve-Path -LiteralPath $Parent).Path
    } catch {
        Write-Warning "Could not resolve staging parent ${Parent}: $($_.Exception.Message)"
        return
    }
    $stagingPattern = '^\.dsh-bridge-staging-[0-9a-f]{32}$'
    $activeWindow = [TimeSpan]::FromMinutes(10)
    $now = [DateTime]::UtcNow
    $entries = @(Get-ChildItem -LiteralPath $resolvedParent -Force -Directory -ErrorAction SilentlyContinue)
    foreach ($entry in $entries) {
        # Only the installer's exact generated pattern (32 lowercase hex).
        if (-not [regex]::IsMatch($entry.Name, $stagingPattern, [System.Text.RegularExpressions.RegexOptions]::CultureInvariant)) {
            continue
        }
        # Never follow or remove a symlink / junction: only a real directory
        # directly inside the plugin parent may be staging residue.
        if (($entry.Attributes -band [System.IO.FileAttributes]::ReparsePoint) -ne 0) {
            Write-Warning "Skipping staging path that is a link: $($entry.FullName)"
            continue
        }
        if ($entry.PSIsContainer -ne $true) {
            continue
        }
        try {
            $full = [System.IO.Path]::GetFullPath($entry.FullName)
            $parentFull = [System.IO.Path]::GetFullPath($resolvedParent).TrimEnd([char[]]@('\', '/'))
            if (-not $full.StartsWith($parentFull + [System.IO.Path]::DirectorySeparatorChar, [System.StringComparison]::OrdinalIgnoreCase)) {
                Write-Warning "Skipping staging path outside plugin parent: $($entry.FullName)"
                continue
            }
            # A recent timestamp on the directory itself means a concurrent
            # install may have just created it (even if still empty); leave it.
            if (($now - $entry.LastWriteTimeUtc) -lt $activeWindow) {
                Write-Warning "Skipping active staging directory: $full"
                continue
            }
            # Enumerate without following links; any reparse point (directory
            # junction or file symlink) makes the whole staging dir untrusted.
            $items = @(Get-ChildItem -LiteralPath $full -Recurse -Force -ErrorAction SilentlyContinue)
            $active = $false
            $linked = $false
            foreach ($candidate in $items) {
                if (($candidate.Attributes -band [System.IO.FileAttributes]::ReparsePoint) -ne 0) {
                    $linked = $true
                    break
                }
                $age = $now - $candidate.LastWriteTimeUtc
                if ($age -lt $activeWindow) {
                    $active = $true
                    break
                }
            }
            if ($active) {
                Write-Warning "Skipping active staging directory: $full"
                continue
            }
            if ($linked) {
                Write-Warning "Skipping staging directory containing a link or reparse point: $full"
                continue
            }
            Remove-Item -LiteralPath $full -Recurse -Force -ErrorAction Stop
        } catch {
            Write-Warning "Could not remove stale staging directory $($entry.FullName): $($_.Exception.Message)"
        }
    }
}

function Copy-DshPayload {
    param([Parameter(Mandatory = $true)][string]$Destination)
    Copy-Item -LiteralPath (Join-Path $DshSource 'package.json') -Destination (Join-Path $Destination 'package.json') -Force
    Copy-Item -LiteralPath (Join-Path $DshSource 'cordis.patch.yml') -Destination (Join-Path $Destination 'cordis.patch.yml') -Force
    Copy-Item -LiteralPath (Join-Path $DshSource 'lib') -Destination (Join-Path $Destination 'lib') -Recurse -Force
    Copy-Item -LiteralPath (Join-Path $DshSource 'client') -Destination (Join-Path $Destination 'client') -Recurse -Force
    Copy-Item -LiteralPath (Join-Path $DshSource 'locale') -Destination (Join-Path $Destination 'locale') -Recurse -Force
    Copy-Item -LiteralPath (Join-Path $DshSource 'assets') -Destination (Join-Path $Destination 'assets') -Recurse -Force
    Copy-FileIfExists (Join-Path $DshSource 'README.md') (Join-Path $Destination 'README.md')
}

function Copy-AgyPayload {
    param([Parameter(Mandatory = $true)][string]$Destination)
    Copy-Item -LiteralPath (Join-Path $AgySource 'plugin.json') -Destination (Join-Path $Destination 'plugin.json') -Force
    Copy-Item -LiteralPath (Join-Path $AgySource 'mcp_config.json') -Destination (Join-Path $Destination 'mcp_config.json') -Force
    Copy-Item -LiteralPath (Join-Path $AgySource 'skills') -Destination (Join-Path $Destination 'skills') -Recurse -Force
    if (Test-Path -LiteralPath (Join-Path $AgySource 'rules') -PathType Container) {
        Copy-Item -LiteralPath (Join-Path $AgySource 'rules') -Destination (Join-Path $Destination 'rules') -Recurse -Force
    }
    $serverTarget = Join-Path $Destination 'server'
    New-Item -ItemType Directory -Path $serverTarget | Out-Null
    Get-ChildItem -LiteralPath (Join-Path $AgySource 'server') -Filter '*.py' -File | ForEach-Object {
        Copy-Item -LiteralPath $_.FullName -Destination (Join-Path $serverTarget $_.Name) -Force
    }
    if (-not (Test-Path -LiteralPath (Join-Path $serverTarget 'mcp_server.py') -PathType Leaf)) {
        Fail 'The Antigravity server/mcp_server.py payload is missing.'
    }
    Copy-FileIfExists (Join-Path $AgySource 'README.md') (Join-Path $Destination 'README.md')
}

function Sync-PluginDirectory {
    param(
        [Parameter(Mandatory = $true)][string]$Source,
        [Parameter(Mandatory = $true)][string]$Destination
    )
    if (-not (Test-Path -LiteralPath $Source -PathType Container)) {
        Fail "Staged plugin payload not found: $Source"
    }
    if (Test-Path -LiteralPath $Destination -PathType Leaf) {
        Fail "Plugin destination is a file, not a directory: $Destination"
    }
    if (-not (Test-Path -LiteralPath $Destination -PathType Container)) {
        New-Item -ItemType Directory -Path $Destination -Force | Out-Null
    }

    $sourceRoot = [System.IO.Path]::GetFullPath($Source).TrimEnd([char[]]@('\', '/'))
    $destinationRoot = [System.IO.Path]::GetFullPath($Destination).TrimEnd([char[]]@('\', '/'))

    $keepDirectories = New-Object 'System.Collections.Generic.HashSet[string]' ([System.StringComparer]::OrdinalIgnoreCase)
    foreach ($directory in @(Get-ChildItem -LiteralPath $sourceRoot -Recurse -Force -Directory)) {
        $relative = $directory.FullName.Substring($sourceRoot.Length).TrimStart([char[]]@('\', '/'))
        $null = $keepDirectories.Add($relative)
        $null = New-Item -ItemType Directory -Path (Join-Path $destinationRoot $relative) -Force
    }

    $keep = New-Object 'System.Collections.Generic.HashSet[string]' ([System.StringComparer]::OrdinalIgnoreCase)
    foreach ($file in @(Get-ChildItem -LiteralPath $sourceRoot -Recurse -Force -File)) {
        $relative = $file.FullName.Substring($sourceRoot.Length).TrimStart([char[]]@('\', '/'))
        $null = $keep.Add($relative)
        $targetPath = Join-Path $destinationRoot $relative
        $targetParent = Split-Path -Parent $targetPath
        if (-not (Test-Path -LiteralPath $targetParent -PathType Container)) {
            $null = New-Item -ItemType Directory -Path $targetParent -Force
        }
        [System.IO.File]::Copy($file.FullName, $targetPath, $true)
    }

    foreach ($file in @(Get-ChildItem -LiteralPath $destinationRoot -Recurse -Force -File)) {
        $relative = $file.FullName.Substring($destinationRoot.Length).TrimStart([char[]]@('\', '/'))
        if (-not $keep.Contains($relative)) {
            Remove-Item -LiteralPath $file.FullName -Force
        }
    }

    foreach ($directory in @(Get-ChildItem -LiteralPath $destinationRoot -Recurse -Force -Directory | Sort-Object { $_.FullName.Length } -Descending)) {
        $relative = $directory.FullName.Substring($destinationRoot.Length).TrimStart([char[]]@('\', '/'))
        if (-not $keepDirectories.Contains($relative) -and @(Get-ChildItem -LiteralPath $directory.FullName -Force).Count -eq 0) {
            Remove-Item -LiteralPath $directory.FullName -Force
        }
    }
}

Assert-Profile $ProfileDir

if (-not (Test-Path -LiteralPath (Join-Path $DshSource 'package.json') -PathType Leaf)) {
    Fail "DSH plugin source not found: $DshSource"
}
foreach ($requiredPayload in @('cordis.patch.yml', 'client\index.js', 'locale\en.json', 'locale\zh.json', 'assets\icon.svg')) {
    if (-not (Test-Path -LiteralPath (Join-Path $DshSource $requiredPayload) -PathType Leaf)) {
        Fail "DSH plugin source is missing required payload: $requiredPayload"
    }
}
if (-not (Test-Path -LiteralPath (Join-Path $AgySource 'server\mcp_server.py') -PathType Leaf)) {
    Fail "Antigravity plugin source not found: $AgySource"
}
if (-not (Test-Path -LiteralPath (Join-Path $AgySource 'skills\dsh-bridge\references\model-profiles.md') -PathType Leaf)) {
    Fail 'Antigravity skill reference payload is missing: skills/dsh-bridge/references/model-profiles.md'
}
foreach ($requiredAgyPayload in @('rules\dsh-bridge-commander.md', 'skills\dsh-bridge\references\task-and-code-quality.md', 'skills\dsh-bridge\references\repo-hygiene.md', 'skills\dsh-bridge\references\autopilot.md', 'server\hygiene_check.py', 'server\quality_check.py', 'server\bridge_cli.py', 'server\autopilot_state.py', 'server\codex_daemon.py')) {
    if (-not (Test-Path -LiteralPath (Join-Path $AgySource $requiredAgyPayload) -PathType Leaf)) {
        Fail "Antigravity plugin source is missing required payload: $requiredAgyPayload"
    }
}

if (-not $SkipBuild) {
    $npm = Get-Command 'npm' -ErrorAction SilentlyContinue
    if ($null -eq $npm) {
        Fail 'npm was not found on PATH. Install Node.js 22+ (and npm), or run with -SkipBuild after building the DSH package.'
    }
    Write-Step "Building $DshSource"
    Push-Location $DshSource
    try {
        if (-not (Test-Path -LiteralPath (Join-Path $DshSource 'node_modules\typescript\bin\tsc'))) {
            Write-Step 'Installing plugin build dependencies with npm install'
            & $npm.Source 'install' '--no-audit' '--no-fund'
            if ($LASTEXITCODE -ne 0) {
                Fail "npm install failed with exit code $LASTEXITCODE"
            }
        }
        & $npm.Source 'run' 'build' '--silent'
        if ($LASTEXITCODE -ne 0) {
            Fail "npm run build failed with exit code $LASTEXITCODE"
        }
    } finally {
        Pop-Location
    }
}

$BuiltEntry = Join-Path $DshSource 'lib\index.js'
if (-not (Test-Path -LiteralPath $BuiltEntry -PathType Leaf)) {
    Fail "Build output is missing: $BuiltEntry. Run npm run build first."
}

$ProfileDir = (Resolve-Path -LiteralPath $ProfileDir).Path
$nodeModules = Join-Path $ProfileDir 'node_modules'
$patchPath = Join-Path $ProfileDir 'cordis.patch.yml'
$dshTarget = Join-Path $nodeModules 'dsh-plugin-commander-bridge'
$agyTarget = Join-Path $AntigravityPluginsDir 'dsh-bridge'

Assert-OwnedDshTarget $dshTarget
Assert-OwnedAgyTarget $agyTarget

$existingPatch = ''
$hadPatch = Test-Path -LiteralPath $patchPath -PathType Leaf
if ($hadPatch) {
    $existingPatch = [System.IO.File]::ReadAllText($patchPath, [System.Text.Encoding]::UTF8)
}
$patchPlan = Get-DshBridgePatchPlan $existingPatch
if ($patchPlan.HasUnmanagedRow) {
    Fail 'cordis.patch.yml contains an unmanaged "dsh-bridge" row. Remove or review it manually; nothing was changed.'
}

$profileManifestPath = Join-Path $ProfileDir 'package.json'
$profileManifestObject = Read-JsonFile $profileManifestPath 'the DSH profile package.json'
$dependencySpec = Get-DshBridgeFileDependencySpec -ProfileDir $ProfileDir -SourceDir $DshSource

$existingDependencies = Get-DshBridgeJsonProperty $profileManifestObject 'dependencies'
if (Test-DshBridgeJsonObject $existingDependencies) {
    $existingDependency = $existingDependencies.PSObject.Properties[$script:DshBridgePackageName]
    if ($null -ne $existingDependency) {
        $existingDependencySpec = [string]$existingDependency.Value
        if ($existingDependencySpec.StartsWith('file:') -or $existingDependencySpec.StartsWith('link:')) {
            try {
                $existingTarget = Resolve-DshBridgeDependencyPath -Spec $existingDependencySpec -ProfileDir $ProfileDir
            } catch {
                Fail "Existing local dependency spec '$existingDependencySpec' for $($script:DshBridgePackageName) is invalid: $($_.Exception.Message)"
            }
            $sourceTarget = [System.IO.Path]::GetFullPath($DshSource).TrimEnd([char[]]@('\', '/'))
            if (-not [string]::Equals($existingTarget, $sourceTarget, [System.StringComparison]::OrdinalIgnoreCase)) {
                Fail "The DSH profile already installs $($script:DshBridgePackageName) from '$existingDependencySpec' ($existingTarget), not from '$sourceTarget'. Refusing to overwrite an installation from another location; remove it from DSH Plugins first, then rerun this installer."
            }
        }
    }
}

try {
    $profilePlan = Update-DshBridgeProfileManifest -Manifest $profileManifestObject -DependencySpec $dependencySpec
} catch {
    Fail $_.Exception.Message
}

# Only after all configuration and ownership validation has passed do we
# remove stale installer-generated staging residues. This prevents a failed or
# rejected install from deleting another installation's in-flight staging.
Remove-StaleStagingDirectories $nodeModules
Remove-StaleStagingDirectories $AntigravityPluginsDir

$manifestChanged = [bool]$profilePlan.Changed
$newManifest = $profilePlan.Manifest
$newManifestText = ''
if ($manifestChanged) {
    $newManifestText = ConvertTo-DshBridgeJsonText $newManifest
}

$stamp = Get-Date -Format 'yyyyMMdd-HHmmss'
$backupRoot = Join-Path $DshHome 'backups\dsh-bridge'
$backupDir = Join-Path $backupRoot $stamp
$suffix = 1
while (Test-Path -LiteralPath $backupDir) {
    $backupDir = Join-Path $backupRoot ($stamp + '-' + $suffix)
    $suffix++
}
New-Item -ItemType Directory -Path $backupDir -Force | Out-Null
if ($hadPatch) {
    Copy-Item -LiteralPath $patchPath -Destination (Join-Path $backupDir 'cordis.patch.yml') -Force
}
if (Test-Path -LiteralPath $profileManifestPath -PathType Leaf) {
    Copy-Item -LiteralPath $profileManifestPath -Destination (Join-Path $backupDir 'package.json') -Force
}
$hadDshTarget = Test-Path -LiteralPath $dshTarget
$hadAgyTarget = Test-Path -LiteralPath $agyTarget
if ($hadDshTarget) {
    Copy-Item -LiteralPath $dshTarget -Destination (Join-Path $backupDir 'dsh-plugin-commander-bridge') -Recurse -Force
}
if ($hadAgyTarget) {
    Copy-Item -LiteralPath $agyTarget -Destination (Join-Path $backupDir 'antigravity-plugin-dsh-bridge') -Recurse -Force
}
Write-Step "Backup written to $backupDir"

$manifestTemp = $null
$patchTemp = $null
$manifestApplied = $false
$patchApplied = $false
$dshStage = $null
$agyStage = $null

try {
    Write-Step 'Staging plugin packages'
    $dshStage = New-StagingDirectory $nodeModules '.dsh-bridge-staging-'
    Copy-DshPayload $dshStage
    $agyStage = New-StagingDirectory $AntigravityPluginsDir '.dsh-bridge-staging-'
    Copy-AgyPayload $agyStage

    if ($manifestChanged) {
        Write-Step "Registering the DSH bundle in $profileManifestPath"
        $manifestTemp = Join-Path $ProfileDir ('.package.json.dsh-bridge-' + [guid]::NewGuid().ToString('N') + '.tmp')
        [System.IO.File]::WriteAllText($manifestTemp, $newManifestText, $Utf8NoBom)
        Move-Item -LiteralPath $manifestTemp -Destination $profileManifestPath -Force
        $manifestTemp = $null
        $manifestApplied = $true
    }

    if ($patchPlan.Changed) {
        Write-Step "Removing the legacy dsh-bridge block from $patchPath"
        $patchTemp = Join-Path $ProfileDir ('.cordis.patch.yml.dsh-bridge-' + [guid]::NewGuid().ToString('N') + '.tmp')
        [System.IO.File]::WriteAllText($patchTemp, [string]$patchPlan.Text, $Utf8NoBom)
        Move-Item -LiteralPath $patchTemp -Destination $patchPath -Force
        $patchTemp = $null
        $patchApplied = $true
    }

    # Mirror the staged payload into the existing directories in place. A
    # running Antigravity server keeps the plugin directory open, so deleting
    # and renaming the directory fails on Windows even though its files can be
    # replaced. Keeping the directory also makes a retry safe.
    Sync-PluginDirectory -Source $dshStage -Destination $dshTarget
    Sync-PluginDirectory -Source $agyStage -Destination $agyTarget
} catch {
    $reason = $_.Exception.Message
    Write-Warning 'Install failed; attempting to restore the previous profile and plugin directories.'
    try {
        if ($manifestApplied) {
            Copy-Item -LiteralPath (Join-Path $backupDir 'package.json') -Destination $profileManifestPath -Force
        }
        if ($patchApplied) {
            if ($hadPatch) {
                Copy-Item -LiteralPath (Join-Path $backupDir 'cordis.patch.yml') -Destination $patchPath -Force
            } elseif (Test-Path -LiteralPath $patchPath) {
                Remove-Item -LiteralPath $patchPath -Force
            }
        }
        if ($hadDshTarget) {
            Sync-PluginDirectory -Source (Join-Path $backupDir 'dsh-plugin-commander-bridge') -Destination $dshTarget
        } elseif (Test-Path -LiteralPath $dshTarget) {
            Remove-Item -LiteralPath $dshTarget -Recurse -Force
        }
        if ($hadAgyTarget) {
            Sync-PluginDirectory -Source (Join-Path $backupDir 'antigravity-plugin-dsh-bridge') -Destination $agyTarget
        } elseif (Test-Path -LiteralPath $agyTarget) {
            Remove-Item -LiteralPath $agyTarget -Recurse -Force
        }
    } catch {
        Write-Warning "Rollback encountered an error: $($_.Exception.Message). Backup is at $backupDir"
    }
    throw "dsh-bridge install failed: $reason Backup: $backupDir"
} finally {
    if ($null -ne $manifestTemp -and (Test-Path -LiteralPath $manifestTemp)) {
        Remove-Item -LiteralPath $manifestTemp -Force -ErrorAction SilentlyContinue
    }
    if ($null -ne $patchTemp -and (Test-Path -LiteralPath $patchTemp)) {
        Remove-Item -LiteralPath $patchTemp -Force -ErrorAction SilentlyContinue
    }
    foreach ($stage in @($dshStage, $agyStage)) {
        if ($null -ne $stage -and (Test-Path -LiteralPath $stage)) {
            Remove-Item -LiteralPath $stage -Recurse -Force -ErrorAction SilentlyContinue
        }
    }
}

Write-Host ''
Write-Host 'dsh-bridge installed.' -ForegroundColor Green
Write-Host "  DSH profile:          $ProfileDir"
Write-Host "  DSH plugin package:   $dshTarget"
Write-Host "  DSH bundle:           dsh-plugin-commander-bridge (profile dependency + bundle selection)"
Write-Host "  Antigravity plugin:   $agyTarget"
Write-Host "  Backup:               $backupDir"
Write-Host ''
Write-Host 'Next steps:'
Write-Host '  1. Restart DeepSeek Harness (or reload the desktop profile). The plugin appears in Plugins -> Installed and starts enabled.'
Write-Host '  2. Reload Antigravity / its MCP configuration. The plugin exposes the dsh_* tools.'
Write-Host "  3. The DSH plugin creates $DshHome\commander-bridge.json on first start; never share its token."
Write-Host '  4. Check GET /health on 127.0.0.1:17890 with the generated token, or call dsh_health from Antigravity.'
Write-Host 'No credential file was read or modified by this installer.'
