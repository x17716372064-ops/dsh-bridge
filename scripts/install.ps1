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
$StartMarker = '# >>> dsh-bridge managed block >>>'
$EndMarker = '# <<< dsh-bridge managed block <<<'
$ManagedBlockPattern = '(?s)' + [regex]::Escape($StartMarker) + '.*?' + [regex]::Escape($EndMarker) + '[ \t]*\r?\n?'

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

function Get-ManagedPatchContent {
    param([AllowEmptyString()][string]$Existing)

    $unmanaged = [regex]::Replace($Existing, $ManagedBlockPattern, '')
    $conflictPattern = '(?m)^\s*-\s+id:\s*["'']?dsh-bridge["'']?(?:\s*#.*)?\s*$'
    if ([regex]::IsMatch($unmanaged, $conflictPattern)) {
        Fail 'cordis.patch.yml already contains an unmanaged "dsh-bridge" row. Remove or review it manually; nothing was changed.'
    }

    if ($Existing -match "`r`n") {
        $newline = "`r`n"
    } elseif ($Existing.Contains("`n")) {
        $newline = "`n"
    } else {
        $newline = [Environment]::NewLine
    }

    $base = [regex]::Replace($Existing, $ManagedBlockPattern, '')
    $lines = New-Object 'System.Collections.Generic.List[string]'
    foreach ($line in ($base -split "\r?\n")) {
        $lines.Add($line)
    }
    for ($index = $lines.Count - 1; $index -ge 0; $index--) {
        $trimmed = $lines[$index].Trim()
        if ($trimmed.Length -gt 0 -and -not $trimmed.StartsWith('#')) {
            if ($trimmed -match '^\[\]\s*(#.*)?$') {
                $lines.RemoveAt($index)
            }
            break
        }
    }
    $baseText = ($lines -join $newline).TrimEnd()
    $block = @(
        $StartMarker
        '- insert:'
        '    - id: dsh-bridge'
        '      name: dsh-plugin-commander-bridge'
        '      config: {}'
        $EndMarker
    ) -join $newline

    if ($baseText.Length -eq 0) {
        return $block + $newline
    }
    return $baseText + $newline + $newline + $block + $newline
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
    $name = Get-OptionalProperty $manifest 'name'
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
    $name = Get-OptionalProperty $manifest 'name'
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

function Copy-DshPayload {
    param([Parameter(Mandatory = $true)][string]$Destination)
    Copy-Item -LiteralPath (Join-Path $DshSource 'package.json') -Destination (Join-Path $Destination 'package.json') -Force
    Copy-Item -LiteralPath (Join-Path $DshSource 'cordis.patch.yml') -Destination (Join-Path $Destination 'cordis.patch.yml') -Force
    Copy-Item -LiteralPath (Join-Path $DshSource 'lib') -Destination (Join-Path $Destination 'lib') -Recurse -Force
    Copy-FileIfExists (Join-Path $DshSource 'README.md') (Join-Path $Destination 'README.md')
}

function Copy-AgyPayload {
    param([Parameter(Mandatory = $true)][string]$Destination)
    Copy-Item -LiteralPath (Join-Path $AgySource 'plugin.json') -Destination (Join-Path $Destination 'plugin.json') -Force
    Copy-Item -LiteralPath (Join-Path $AgySource 'mcp_config.json') -Destination (Join-Path $Destination 'mcp_config.json') -Force
    Copy-Item -LiteralPath (Join-Path $AgySource 'skills') -Destination (Join-Path $Destination 'skills') -Recurse -Force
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

Assert-Profile $ProfileDir

if (-not (Test-Path -LiteralPath (Join-Path $DshSource 'package.json') -PathType Leaf)) {
    Fail "DSH plugin source not found: $DshSource"
}
if (-not (Test-Path -LiteralPath (Join-Path $AgySource 'server\mcp_server.py') -PathType Leaf)) {
    Fail "Antigravity plugin source not found: $AgySource"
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
$newPatch = Get-ManagedPatchContent $existingPatch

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
$profileManifest = Join-Path $ProfileDir 'package.json'
if (Test-Path -LiteralPath $profileManifest -PathType Leaf) {
    Copy-Item -LiteralPath $profileManifest -Destination (Join-Path $backupDir 'package.json') -Force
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

$patchTemp = $null
$patchChanged = $false
$dshStage = $null
$agyStage = $null

try {
    Write-Step 'Staging plugin packages'
    $dshStage = New-StagingDirectory $nodeModules '.dsh-bridge-staging-'
    Copy-DshPayload $dshStage
    $agyStage = New-StagingDirectory $AntigravityPluginsDir '.dsh-bridge-staging-'
    Copy-AgyPayload $agyStage

    Write-Step "Patching $patchPath"
    $patchTemp = Join-Path $ProfileDir ('.cordis.patch.yml.dsh-bridge-' + [guid]::NewGuid().ToString('N') + '.tmp')
    [System.IO.File]::WriteAllText($patchTemp, $newPatch, $Utf8NoBom)
    Move-Item -LiteralPath $patchTemp -Destination $patchPath -Force
    $patchTemp = $null
    $patchChanged = $true

    if ($hadDshTarget) {
        Remove-Item -LiteralPath $dshTarget -Recurse -Force
    }
    Move-Item -LiteralPath $dshStage -Destination $dshTarget
    $dshStage = $null
    if ($hadAgyTarget) {
        Remove-Item -LiteralPath $agyTarget -Recurse -Force
    }
    Move-Item -LiteralPath $agyStage -Destination $agyTarget
    $agyStage = $null
} catch {
    $reason = $_.Exception.Message
    Write-Warning 'Install failed; attempting to restore the previous profile and plugin directories.'
    try {
        if ($patchChanged) {
            if ($hadPatch) {
                Copy-Item -LiteralPath (Join-Path $backupDir 'cordis.patch.yml') -Destination $patchPath -Force
            } elseif (Test-Path -LiteralPath $patchPath) {
                Remove-Item -LiteralPath $patchPath -Force
            }
        }
        if (Test-Path -LiteralPath $dshTarget) {
            Remove-Item -LiteralPath $dshTarget -Recurse -Force
        }
        if ($hadDshTarget) {
            Copy-Item -LiteralPath (Join-Path $backupDir 'dsh-plugin-commander-bridge') -Destination $dshTarget -Recurse -Force
        }
        if (Test-Path -LiteralPath $agyTarget) {
            Remove-Item -LiteralPath $agyTarget -Recurse -Force
        }
        if ($hadAgyTarget) {
            Copy-Item -LiteralPath (Join-Path $backupDir 'antigravity-plugin-dsh-bridge') -Destination $agyTarget -Recurse -Force
        }
    } catch {
        Write-Warning "Rollback encountered an error: $($_.Exception.Message). Backup is at $backupDir"
    }
    throw "dsh-bridge install failed: $reason Backup: $backupDir"
} finally {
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
Write-Host "  Antigravity plugin:   $agyTarget"
Write-Host "  Backup:               $backupDir"
Write-Host ''
Write-Host 'Next steps:'
Write-Host '  1. Restart DeepSeek Harness (or reload the desktop profile) so the dsh-bridge plugin starts.'
Write-Host '  2. Reload Antigravity / its MCP configuration. The plugin exposes the dsh_* tools.'
Write-Host "  3. The DSH plugin creates $DshHome\commander-bridge.json on first start; never share its token."
Write-Host '  4. Check GET /health on 127.0.0.1:17890 with the generated token, or call dsh_health from Antigravity.'
Write-Host 'No credential file was read or modified by this installer.'
