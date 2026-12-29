[CmdletBinding()]
param(
    [string]$ProfileDir = (Join-Path $env:USERPROFILE '.dsh\profiles\desktop'),
    [string]$DshHome = (Join-Path $env:USERPROFILE '.dsh'),
    [string]$AntigravityPluginsDir = (Join-Path $env:USERPROFILE '.gemini\config\plugins'),
    [switch]$RemoveConfig
)

Set-StrictMode -Version Latest
$ErrorActionPreference = 'Stop'

$Utf8NoBom = New-Object System.Text.UTF8Encoding($false)
$ScriptDir = Split-Path -Parent $MyInvocation.MyCommand.Path
$CommonScript = Join-Path $ScriptDir 'lib\DshBridgeProfile.ps1'
if (-not (Test-Path -LiteralPath $CommonScript -PathType Leaf)) {
    throw "dsh-bridge uninstall: shared helper not found: $CommonScript"
}
. $CommonScript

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
        throw "dsh-bridge uninstall: cannot parse $Label at $Path : $($_.Exception.Message)"
    }
}

function New-UninstallBackupDirectory {
    $stamp = Get-Date -Format 'yyyyMMdd-HHmmss'
    $root = Join-Path $DshHome 'backups\dsh-bridge'
    $directory = Join-Path $root ('uninstall-' + $stamp)
    $suffix = 1
    while (Test-Path -LiteralPath $directory) {
        $directory = Join-Path $root ('uninstall-' + $stamp + '-' + $suffix)
        $suffix++
    }
    New-Item -ItemType Directory -Path $directory -Force | Out-Null
    return $directory
}

$removed = $false
$backupDir = $null

if (Test-Path -LiteralPath $ProfileDir -PathType Container) {
    $ProfileDir = (Resolve-Path -LiteralPath $ProfileDir).Path
    $patchPath = Join-Path $ProfileDir 'cordis.patch.yml'
    $profileManifestPath = Join-Path $ProfileDir 'package.json'

    $patchPlan = $null
    if (Test-Path -LiteralPath $patchPath -PathType Leaf) {
        $existingPatch = [System.IO.File]::ReadAllText($patchPath, [System.Text.Encoding]::UTF8)
        $patchPlan = Get-DshBridgePatchPlan $existingPatch
        if ($patchPlan.HasUnmanagedRow) {
            Write-Warning 'cordis.patch.yml has an unmanaged "dsh-bridge" row; it was left untouched. Review it manually.'
        }
    } else {
        Write-Host "No cordis.patch.yml at $ProfileDir; skipping patch cleanup."
    }

    $manifestPlan = $null
    $dshPackageRemovalAllowed = $true
    if (Test-Path -LiteralPath $profileManifestPath -PathType Leaf) {
        $profileManifest = Read-JsonFile $profileManifestPath 'the DSH profile package.json'
        try {
            $manifestPlan = Remove-DshBridgeProfileManifest -Manifest $profileManifest
        } catch {
            throw "dsh-bridge uninstall: $($_.Exception.Message)"
        }
        if ($manifestPlan.LeftNonLocalDependency) {
            $dshPackageRemovalAllowed = $false
            Write-Warning 'The DSH profile records dsh-plugin-commander-bridge from a non-local dependency. Leaving its dependency entry, bundle selection, and package directory untouched; remove it from DSH Plugins if desired.'
        }
    } else {
        Write-Warning "DSH profile package.json not found at $ProfileDir; skipping profile registration cleanup."
    }

    $patchChanged = ($null -ne $patchPlan) -and [bool]$patchPlan.Changed
    $manifestChanged = ($null -ne $manifestPlan) -and [bool]$manifestPlan.Changed
    if ($patchChanged -or $manifestChanged) {
        $backupDir = New-UninstallBackupDirectory
        if ($patchChanged) {
            Copy-Item -LiteralPath $patchPath -Destination (Join-Path $backupDir 'cordis.patch.yml') -Force
        }
        if ($manifestChanged) {
            Copy-Item -LiteralPath $profileManifestPath -Destination (Join-Path $backupDir 'package.json') -Force
        }
    }

    $manifestTemp = $null
    $patchTemp = $null
    $manifestApplied = $false
    $patchApplied = $false
    try {
        if ($manifestChanged) {
            Write-Step "Removing dsh-bridge registration from $profileManifestPath"
            $manifestTemp = Join-Path $ProfileDir ('.package.json.dsh-bridge-' + [guid]::NewGuid().ToString('N') + '.tmp')
            [System.IO.File]::WriteAllText($manifestTemp, (ConvertTo-DshBridgeJsonText $manifestPlan.Manifest), $Utf8NoBom)
            Move-Item -LiteralPath $manifestTemp -Destination $profileManifestPath -Force
            $manifestTemp = $null
            $manifestApplied = $true
        }
        if ($patchChanged) {
            Write-Step "Removing dsh-bridge managed block from $patchPath"
            $patchTemp = Join-Path $ProfileDir ('.cordis.patch.yml.dsh-bridge-' + [guid]::NewGuid().ToString('N') + '.tmp')
            [System.IO.File]::WriteAllText($patchTemp, [string]$patchPlan.Text, $Utf8NoBom)
            Move-Item -LiteralPath $patchTemp -Destination $patchPath -Force
            $patchTemp = $null
            $patchApplied = $true
        }
    } catch {
        $reason = $_.Exception.Message
        Write-Warning 'Uninstall failed while updating the profile; attempting to restore the previous files.'
        try {
            if ($manifestApplied) {
                Copy-Item -LiteralPath (Join-Path $backupDir 'package.json') -Destination $profileManifestPath -Force
            }
            if ($patchApplied) {
                Copy-Item -LiteralPath (Join-Path $backupDir 'cordis.patch.yml') -Destination $patchPath -Force
            }
        } catch {
            Write-Warning "Rollback encountered an error: $($_.Exception.Message). Backup is at $backupDir"
        }
        throw "dsh-bridge uninstall failed: $reason Backup: $backupDir"
    } finally {
        if ($null -ne $manifestTemp -and (Test-Path -LiteralPath $manifestTemp)) {
            Remove-Item -LiteralPath $manifestTemp -Force -ErrorAction SilentlyContinue
        }
        if ($null -ne $patchTemp -and (Test-Path -LiteralPath $patchTemp)) {
            Remove-Item -LiteralPath $patchTemp -Force -ErrorAction SilentlyContinue
        }
    }
    if ($manifestChanged -or $patchChanged) {
        $removed = $true
    }

    $dshTarget = Join-Path (Join-Path $ProfileDir 'node_modules') 'dsh-plugin-commander-bridge'
    if ((Test-Path -LiteralPath $dshTarget) -and -not $dshPackageRemovalAllowed) {
        Write-Host "Leaving $dshTarget because the DSH profile owns this package from a non-local dependency."
    } elseif (Test-Path -LiteralPath $dshTarget) {
        $manifestPath = Join-Path $dshTarget 'package.json'
        if (Test-Path -LiteralPath $manifestPath -PathType Leaf) {
            $manifest = Read-JsonFile $manifestPath 'the installed DSH plugin package.json'
            $name = Get-DshBridgeJsonProperty $manifest 'name'
            if ($name -eq 'dsh-plugin-commander-bridge') {
                Write-Step "Removing $dshTarget"
                Remove-Item -LiteralPath $dshTarget -Recurse -Force
                $removed = $true
            } else {
                Write-Warning "Leaving $dshTarget untouched because it belongs to '$name'."
            }
        } else {
            Write-Warning "Leaving $dshTarget untouched because it has no package.json."
        }
    }
} else {
    Write-Warning "DeepSeek Harness profile not found: $ProfileDir (skipping profile cleanup)."
}

if (Test-Path -LiteralPath $AntigravityPluginsDir -PathType Container) {
    $agyTarget = Join-Path $AntigravityPluginsDir 'dsh-bridge'
    if (Test-Path -LiteralPath $agyTarget) {
        $manifestPath = Join-Path $agyTarget 'plugin.json'
        if (Test-Path -LiteralPath $manifestPath -PathType Leaf) {
            $manifest = Read-JsonFile $manifestPath 'the installed Antigravity plugin manifest'
            $name = Get-DshBridgeJsonProperty $manifest 'name'
            if ($name -eq 'dsh-bridge') {
                Write-Step "Removing $agyTarget"
                Remove-Item -LiteralPath $agyTarget -Recurse -Force
                $removed = $true
            } else {
                Write-Warning "Leaving $agyTarget untouched because it belongs to '$name'."
            }
        } else {
            Write-Warning "Leaving $agyTarget untouched because it has no plugin.json."
        }
    }
} else {
    Write-Host "No Antigravity plugins directory at $AntigravityPluginsDir; skipping plugin cleanup."
}

if ($RemoveConfig) {
    $configPath = Join-Path $DshHome 'commander-bridge.json'
    if (Test-Path -LiteralPath $configPath -PathType Leaf) {
        Write-Step "Removing bridge config $configPath"
        Remove-Item -LiteralPath $configPath -Force
        $removed = $true
    } else {
        Write-Host "No bridge config at $configPath."
    }
} else {
    $configPath = Join-Path $DshHome 'commander-bridge.json'
    Write-Host "Bridge config kept: $configPath (use -RemoveConfig to delete it)."
}

Write-Host ''
if ($removed) {
    Write-Host 'dsh-bridge uninstalled.' -ForegroundColor Green
} else {
    Write-Host 'Nothing to uninstall (dsh-bridge was not present).'
}
if ($null -ne $backupDir) {
    Write-Host "  Profile backup: $backupDir"
}
Write-Host 'Other plugins, dependency entries, bundle selections, cordis.patch.yml rows, and credential files were left untouched.'
Write-Host 'Restart DeepSeek Harness / reload Antigravity to drop the MCP tools and loopback listener.'
