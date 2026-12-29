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
$StartMarker = '# >>> dsh-bridge managed block >>>'
$EndMarker = '# <<< dsh-bridge managed block <<<'
$ManagedBlockPattern = '(?s)' + [regex]::Escape($StartMarker) + '.*?' + [regex]::Escape($EndMarker) + '[ \t]*\r?\n?'
$ConflictPattern = '(?m)^\s*-\s+id:\s*["'']?dsh-bridge["'']?(?:\s*#.*)?\s*$'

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

function Get-OptionalProperty {
    param(
        [Parameter(Mandatory = $true)]$Object,
        [Parameter(Mandatory = $true)][string]$Name
    )
    $property = $Object.PSObject.Properties[$Name]
    if ($null -eq $property) {
        return $null
    }
    return $property.Value
}

function Remove-ManagedPatchBlock {
    param([AllowEmptyString()][string]$Existing)

    $withoutBlock = [regex]::Replace($Existing, $ManagedBlockPattern, '')
    $hadBlock = $withoutBlock -ne $Existing
    $hasUnmanagedRow = [regex]::IsMatch($withoutBlock, $ConflictPattern)
    if (-not $hadBlock) {
        return [pscustomobject]@{ Changed = $false; Text = $Existing; HadBlock = $false; HasUnmanagedRow = $hasUnmanagedRow }
    }

    if ($Existing -match "`r`n") {
        $newline = "`r`n"
    } elseif ($Existing.Contains("`n")) {
        $newline = "`n"
    } else {
        $newline = [Environment]::NewLine
    }

    $base = $withoutBlock.TrimEnd()
    $hasRow = $false
    foreach ($line in ($base -split "\r?\n")) {
        $trimmed = $line.Trim()
        if ($trimmed.Length -gt 0 -and -not $trimmed.StartsWith('#')) {
            $hasRow = $true
            break
        }
    }
    if ($hasRow) {
        $newText = $base + $newline
    } elseif ($base.Length -gt 0) {
        $newText = $base + $newline + '[]' + $newline
    } else {
        $newText = '[]' + $newline
    }
    return [pscustomobject]@{ Changed = $true; Text = $newText; HadBlock = $true; HasUnmanagedRow = $hasUnmanagedRow }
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
    if (Test-Path -LiteralPath $patchPath -PathType Leaf) {
        $existingPatch = [System.IO.File]::ReadAllText($patchPath, [System.Text.Encoding]::UTF8)
        $result = Remove-ManagedPatchBlock $existingPatch
        if ($result.Changed) {
            Write-Step "Removing dsh-bridge managed block from $patchPath"
            $backupDir = New-UninstallBackupDirectory
            Copy-Item -LiteralPath $patchPath -Destination (Join-Path $backupDir 'cordis.patch.yml') -Force
            $tempPath = Join-Path $ProfileDir ('.cordis.patch.yml.dsh-bridge-' + [guid]::NewGuid().ToString('N') + '.tmp')
            try {
                [System.IO.File]::WriteAllText($tempPath, $result.Text, $Utf8NoBom)
                Move-Item -LiteralPath $tempPath -Destination $patchPath -Force
            } finally {
                if (Test-Path -LiteralPath $tempPath) {
                    Remove-Item -LiteralPath $tempPath -Force -ErrorAction SilentlyContinue
                }
            }
            if ($result.HasUnmanagedRow) {
                Write-Warning 'cordis.patch.yml still has an unmanaged "dsh-bridge" row; it was left untouched. Review it manually.'
            }
            $removed = $true
        } elseif ($result.HasUnmanagedRow) {
            Write-Warning 'cordis.patch.yml has an unmanaged "dsh-bridge" row; it was left untouched. Review it manually.'
        }
    } else {
        Write-Host "No cordis.patch.yml at $ProfileDir; skipping patch cleanup."
    }

    $dshTarget = Join-Path (Join-Path $ProfileDir 'node_modules') 'dsh-plugin-commander-bridge'
    if (Test-Path -LiteralPath $dshTarget) {
        $manifestPath = Join-Path $dshTarget 'package.json'
        if (Test-Path -LiteralPath $manifestPath -PathType Leaf) {
            $manifest = Read-JsonFile $manifestPath 'the installed DSH plugin package.json'
            $name = Get-OptionalProperty $manifest 'name'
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
            $name = Get-OptionalProperty $manifest 'name'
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
    Write-Host "  Patch backup: $backupDir"
}
Write-Host 'Other plugins, cordis.patch.yml rows, and credential files were left untouched.'
Write-Host 'Restart DeepSeek Harness / reload Antigravity to drop the MCP tools and loopback listener.'
