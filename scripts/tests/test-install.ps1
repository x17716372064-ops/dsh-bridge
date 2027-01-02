[CmdletBinding()]
param(
    [string]$PowerShellExe = '',
    [switch]$KeepTemporary
)

Set-StrictMode -Version Latest
$ErrorActionPreference = 'Stop'

$ScriptDir = $PSScriptRoot
$RepoRoot = Split-Path -Parent (Split-Path -Parent $ScriptDir)
$InstallScript = Join-Path $RepoRoot 'scripts\install.ps1'
$UninstallScript = Join-Path $RepoRoot 'scripts\uninstall.ps1'
$DshSource = Join-Path $RepoRoot 'packages\dsh-plugin-commander-bridge'
$BuiltEntry = Join-Path $DshSource 'lib\index.js'

if ([string]::IsNullOrWhiteSpace($PowerShellExe)) {
    $windowsPowerShell = Get-Command 'powershell.exe' -ErrorAction SilentlyContinue
    if ($null -ne $windowsPowerShell) {
        $PowerShellExe = $windowsPowerShell.Source
    } else {
        $PowerShellExe = 'pwsh'
    }
}
$PowerShellExe = (Get-Command $PowerShellExe -ErrorAction Stop).Source

if (-not (Test-Path -LiteralPath $BuiltEntry -PathType Leaf)) {
    throw 'Build the DSH plugin first (npm run build in packages/dsh-plugin-commander-bridge), then rerun this test.'
}

$script:AssertionCount = 0
$script:TempRoot = Join-Path ([System.IO.Path]::GetTempPath()) ('dsh-bridge-install-tests-' + [guid]::NewGuid().ToString('N'))

function Assert-True {
    param(
        [Parameter(Mandatory = $true)][bool]$Condition,
        [Parameter(Mandatory = $true)][string]$Message
    )
    if (-not $Condition) {
        throw "ASSERTION FAILED: $Message"
    }
    $script:AssertionCount++
}

function Assert-Equal {
    param(
        [AllowNull()]$Expected,
        [AllowNull()]$Actual,
        [Parameter(Mandatory = $true)][string]$Message
    )
    if ($Expected -ne $Actual) {
        throw "ASSERTION FAILED: $Message`nExpected: $Expected`nActual: $Actual"
    }
    $script:AssertionCount++
}

function Write-Utf8NoBom {
    param(
        [Parameter(Mandatory = $true)][string]$Path,
        [Parameter(Mandatory = $true)][AllowEmptyString()][string]$Text
    )
    $encoding = New-Object System.Text.UTF8Encoding($false)
    [System.IO.File]::WriteAllText($Path, $Text, $encoding)
}

function Read-Json {
    param([Parameter(Mandatory = $true)][string]$Path)
    return (Get-Content -LiteralPath $Path -Raw -Encoding UTF8 | ConvertFrom-Json)
}

function New-TestFixture {
    param(
        [Parameter(Mandatory = $true)][string]$Name,
        [ValidateSet('Managed', 'Unmanaged', 'None')][string]$PatchMode = 'Managed',
        [string]$ExistingDependencySpec = '',
        [switch]$ExistingBundle
    )

    $root = Join-Path $script:TempRoot $Name
    $profile = Join-Path $root 'profile'
    $dshHome = Join-Path $root 'dsh-home'
    $agy = Join-Path $root 'agy-plugins'
    New-Item -ItemType Directory -Path $profile, $dshHome, $agy -Force | Out-Null

    $manifestPath = Join-Path $profile 'package.json'
    $patchPath = Join-Path $profile 'cordis.patch.yml'
    $manifestJson = @'
{
  "name": "dsh-bridge-fixture",
  "private": true,
  "dependencies": {
    "dsh-notify-me": "1.0.0"
  },
  "extra": {
    "keep": "中文"
  },
  "dsh": {
    "profile": {
      "bundles": [
        "dsh-notify-me"
      ]
    }
  }
}
'@
    if ($ExistingDependencySpec.Length -gt 0) {
        $manifestJson = $manifestJson.Replace(
            '"dsh-notify-me": "1.0.0"',
            '"dsh-notify-me": "1.0.0",' + [Environment]::NewLine + '    "dsh-plugin-commander-bridge": "' + $ExistingDependencySpec + '"'
        )
    }
    if ($ExistingBundle) {
        $manifestJson = $manifestJson.Replace(
            '        "dsh-notify-me"',
            '        "dsh-notify-me",' + [Environment]::NewLine + '        "dsh-plugin-commander-bridge"'
        )
    }
    Write-Utf8NoBom -Path $manifestPath -Text $manifestJson

    $patchText = @'
# user patch
- insert:
    - id: other-plugin
      name: other-plugin
      config: {}
'@
    if ($PatchMode -eq 'Managed') {
        $patchText += @'

# >>> dsh-bridge managed block >>>
- insert:
    - id: dsh-bridge
      name: dsh-plugin-commander-bridge
      config: {}
# <<< dsh-bridge managed block <<<
'@
    } elseif ($PatchMode -eq 'Unmanaged') {
        $patchText += @'

- insert:
    - id: dsh-bridge
      name: dsh-plugin-commander-bridge
      config: {}
'@
    }
    Write-Utf8NoBom -Path $patchPath -Text ($patchText + [Environment]::NewLine)

    $credentialsPath = Join-Path $dshHome '.credentials.yaml'
    Write-Utf8NoBom -Path $credentialsPath -Text "fixture-credential-sentinel`n"
    $configPath = Join-Path $dshHome 'commander-bridge.json'
    Write-Utf8NoBom -Path $configPath -Text "{`"host`":`"127.0.0.1`",`"port`":17890,`"token`":`"fixture-only`"}`n"

    return [pscustomobject]@{
        Root = $root
        Profile = $profile
        DshHome = $dshHome
        Agy = $agy
        ManifestPath = $manifestPath
        PatchPath = $patchPath
        CredentialsPath = $credentialsPath
        ConfigPath = $configPath
        BackupsRoot = (Join-Path $dshHome 'backups\dsh-bridge')
        Target = (Join-Path $profile 'node_modules\dsh-plugin-commander-bridge')
        AgyTarget = (Join-Path $agy 'dsh-bridge')
    }
}

function Add-OwnedPluginDirectories {
    param([Parameter(Mandatory = $true)]$Fixture)
    New-Item -ItemType Directory -Path $Fixture.Target -Force | Out-Null
    Write-Utf8NoBom -Path (Join-Path $Fixture.Target 'package.json') -Text "{`"name`":`"dsh-plugin-commander-bridge`",`"version`":`"0.0.1-fixture`"}`n"
    Write-Utf8NoBom -Path (Join-Path $Fixture.Target 'old-marker.txt') -Text "old plugin fixture`n"
    New-Item -ItemType Directory -Path $Fixture.AgyTarget -Force | Out-Null
    Write-Utf8NoBom -Path (Join-Path $Fixture.AgyTarget 'plugin.json') -Text "{`"name`":`"dsh-bridge`",`"version`":`"0.0.1`"}`n"
}

function Start-DirectoryLock {
    param([Parameter(Mandatory = $true)][string]$Path)
    $ready = Join-Path $script:TempRoot ('lock-ready-' + [guid]::NewGuid().ToString('N'))
    $command = "Set-Content -LiteralPath '$ready' -Value ready; Start-Sleep -Seconds 180"
    $process = Start-Process -FilePath $script:PowerShellExe -ArgumentList @(
        '-NoProfile', '-ExecutionPolicy', 'Bypass', '-Command', $command
    ) -WorkingDirectory $Path -PassThru -WindowStyle Hidden
    $deadline = (Get-Date).AddSeconds(10)
    while (-not (Test-Path -LiteralPath $ready -PathType Leaf)) {
        if ($process.HasExited) {
            throw "Directory lock helper exited early with code $($process.ExitCode)"
        }
        if ((Get-Date) -gt $deadline) {
            Stop-Process -Id $process.Id -Force -ErrorAction SilentlyContinue
            throw "Timed out waiting for the directory lock helper at $Path"
        }
        Start-Sleep -Milliseconds 100
    }
    return $process
}

function Stop-DirectoryLock {
    param([AllowNull()]$Process)
    if ($null -ne $Process -and -not $Process.HasExited) {
        Stop-Process -Id $Process.Id -Force -ErrorAction SilentlyContinue
        $null = $Process.WaitForExit(5000)
    }
}

function Invoke-TestScript {
    param(
        [Parameter(Mandatory = $true)][string]$ScriptPath,
        [Parameter(Mandatory = $true)][string[]]$Arguments
    )
    $previous = $ErrorActionPreference
    $ErrorActionPreference = 'Continue'
    try {
        $raw = & $script:PowerShellExe -NoProfile -ExecutionPolicy Bypass -File $ScriptPath @Arguments 2>&1
        $exitCode = $LASTEXITCODE
    } finally {
        $ErrorActionPreference = $previous
    }
    $lines = @($raw | ForEach-Object {
        if ($_ -is [System.Management.Automation.ErrorRecord]) {
            $_.ToString()
        } else {
            [string]$_
        }
    })
    return [pscustomobject]@{
        ExitCode = $exitCode
        Output = ($lines -join [Environment]::NewLine)
    }
}

function Invoke-Install {
    param([Parameter(Mandatory = $true)]$Fixture)
    return Invoke-TestScript -ScriptPath $InstallScript -Arguments @(
        '-SkipBuild',
        '-ProfileDir', $Fixture.Profile,
        '-DshHome', $Fixture.DshHome,
        '-AntigravityPluginsDir', $Fixture.Agy
    )
}

function Invoke-Uninstall {
    param(
        [Parameter(Mandatory = $true)]$Fixture,
        [switch]$RemoveConfig
    )
    $arguments = @(
        '-ProfileDir', $Fixture.Profile,
        '-DshHome', $Fixture.DshHome,
        '-AntigravityPluginsDir', $Fixture.Agy
    )
    if ($RemoveConfig) {
        $arguments += '-RemoveConfig'
    }
    return Invoke-TestScript -ScriptPath $UninstallScript -Arguments $arguments
}

function Resolve-DependencySpec {
    param(
        [Parameter(Mandatory = $true)][string]$Spec,
        [Parameter(Mandatory = $true)][string]$ProfileDir
    )
    if (-not $Spec.StartsWith('file:')) {
        throw "Dependency is not a file: spec: $Spec"
    }
    $value = $Spec.Substring(5)
    if (-not [System.IO.Path]::IsPathRooted($value)) {
        $value = Join-Path $ProfileDir $value
    }
    return [System.IO.Path]::GetFullPath($value)
}

function Test-InstallIdempotentAndUninstall {
    Write-Host '==> install registers the bundle, migrates the legacy block, copies metadata, and is idempotent' -ForegroundColor Cyan
    $fixture = New-TestFixture -Name 'normal' -PatchMode Managed
    $credentialsBefore = [System.IO.File]::ReadAllText($fixture.CredentialsPath)

    $install = Invoke-Install $fixture
    Assert-Equal 0 $install.ExitCode "install should succeed. Output:`n$($install.Output)"
    Assert-True ($install.Output -match 'dsh-bridge installed') 'install output should report success'

    $manifest = Read-Json $fixture.ManifestPath
    $dependency = $manifest.dependencies.PSObject.Properties['dsh-plugin-commander-bridge']
    Assert-True ($null -ne $dependency) 'profile dependencies should include dsh-plugin-commander-bridge'
    $dependencySpec = [string]$dependency.Value
    Assert-True ($dependencySpec.StartsWith('file:')) 'profile dependency should be a local file: spec'
    $resolved = Resolve-DependencySpec -Spec $dependencySpec -ProfileDir $fixture.Profile
    Assert-Equal ([System.IO.Path]::GetFullPath($DshSource)) $resolved 'dependency spec should resolve to the source package'
    Assert-Equal '1.0.0' ([string]$manifest.dependencies.PSObject.Properties['dsh-notify-me'].Value) 'existing dependency should be preserved'
    Assert-Equal $true ([bool]$manifest.private) 'existing profile fields should be preserved'
    Assert-Equal '中文' ([string]$manifest.extra.keep) 'non-ASCII profile metadata should be preserved'

    $bundles = @($manifest.dsh.profile.bundles)
    Assert-Equal 2 $bundles.Count 'bundle selection should contain the existing and new bundle'
    Assert-True ($bundles -contains 'dsh-notify-me') 'existing bundle selection should be preserved'
    Assert-Equal 1 @($bundles | Where-Object { $_ -eq 'dsh-plugin-commander-bridge' }).Count 'bundle selection must not contain duplicates'

    $patch = [System.IO.File]::ReadAllText($fixture.PatchPath)
    Assert-True ($patch.Contains('other-plugin')) 'other cordis.patch.yml rows should be preserved'
    Assert-True (-not $patch.Contains('# >>> dsh-bridge managed block >>>')) 'legacy managed markers should be removed'
    Assert-True (-not ($patch -match '(?m)^\s*-\s+id:\s*dsh-bridge\s*$')) 'legacy dsh-bridge row should be removed'

    foreach ($relative in @('package.json', 'cordis.patch.yml', 'lib\index.js', 'client\index.js', 'locale\en.json', 'locale\zh.json', 'assets\icon.svg', 'README.md')) {
        Assert-True (Test-Path -LiteralPath (Join-Path $fixture.Target $relative) -PathType Leaf) "installed DSH payload should include $relative"
    }
    $installedManifest = Read-Json (Join-Path $fixture.Target 'package.json')
    Assert-Equal 'dsh-plugin-commander-bridge' ([string]$installedManifest.name) 'installed package manifest should identify the plugin'
    Assert-Equal './assets/icon.svg' ([string]$installedManifest.icon) 'installed package manifest should keep the icon field'
    Assert-Equal './client/index.js' ([string]$installedManifest.exports.PSObject.Properties['./client'].Value) 'installed package manifest should expose the client artifact'
    Assert-Equal 'web' ([string]$installedManifest.dsh.client.platform) 'installed package manifest should declare the web client'
    Assert-True (@($installedManifest.files) -contains 'client') 'installed package manifest should include the client directory in its files'
    foreach ($relative in @('plugin.json', 'mcp_config.json', 'server\mcp_server.py', 'server\codex_bridge.py', 'server\codex_daemon.py', 'server\hygiene_check.py', 'server\quality_check.py', 'server\bridge_cli.py', 'server\autopilot_state.py', 'rules\dsh-bridge-commander.md', 'skills\dsh-bridge\SKILL.md', 'skills\dsh-bridge\references\model-profiles.md', 'skills\dsh-bridge\references\task-and-code-quality.md', 'skills\dsh-bridge\references\repo-hygiene.md', 'skills\dsh-bridge\references\autopilot.md')) {
        Assert-True (Test-Path -LiteralPath (Join-Path $fixture.AgyTarget $relative) -PathType Leaf) "Antigravity payload should include $relative"
    }

    $backupDirs = @(Get-ChildItem -LiteralPath $fixture.BackupsRoot -Directory)
    Assert-True ($backupDirs.Count -ge 1) 'install should create a backup directory'
    Assert-True (Test-Path -LiteralPath (Join-Path $backupDirs[0].FullName 'package.json') -PathType Leaf) 'install backup should include package.json'
    Assert-True (Test-Path -LiteralPath (Join-Path $backupDirs[0].FullName 'cordis.patch.yml') -PathType Leaf) 'install backup should include cordis.patch.yml'
    Assert-Equal $credentialsBefore ([System.IO.File]::ReadAllText($fixture.CredentialsPath)) 'install must not modify credential files'

    $manifestText = [System.IO.File]::ReadAllText($fixture.ManifestPath)
    $patchText = [System.IO.File]::ReadAllText($fixture.PatchPath)
    $installAgain = Invoke-Install $fixture
    Assert-Equal 0 $installAgain.ExitCode "second install should succeed. Output:`n$($installAgain.Output)"
    Assert-Equal $manifestText ([System.IO.File]::ReadAllText($fixture.ManifestPath)) 'second install must not rewrite the profile manifest'
    Assert-Equal $patchText ([System.IO.File]::ReadAllText($fixture.PatchPath)) 'second install must not rewrite cordis.patch.yml'
    $manifestAfterSecond = Read-Json $fixture.ManifestPath
    Assert-Equal 2 @($manifestAfterSecond.dsh.profile.bundles).Count 'second install must not duplicate the bundle selection'
    Assert-Equal 1 @($manifestAfterSecond.dsh.profile.bundles | Where-Object { $_ -eq 'dsh-plugin-commander-bridge' }).Count 'second install must keep one dsh-bridge bundle entry'

    $uninstall = Invoke-Uninstall $fixture
    Assert-Equal 0 $uninstall.ExitCode "uninstall should succeed. Output:`n$($uninstall.Output)"
    $uninstalled = Read-Json $fixture.ManifestPath
    Assert-True ($null -eq $uninstalled.dependencies.PSObject.Properties['dsh-plugin-commander-bridge']) 'uninstall should remove the local dependency registration'
    Assert-Equal '1.0.0' ([string]$uninstalled.dependencies.PSObject.Properties['dsh-notify-me'].Value) 'uninstall should preserve other dependencies'
    Assert-Equal 1 @($uninstalled.dsh.profile.bundles).Count 'uninstall should preserve other bundle selections'
    Assert-True (@($uninstalled.dsh.profile.bundles) -notcontains 'dsh-plugin-commander-bridge') 'uninstall should remove the dsh-bridge bundle selection'
    Assert-Equal '中文' ([string]$uninstalled.extra.keep) 'uninstall should preserve non-ASCII profile metadata'
    $uninstalledPatch = [System.IO.File]::ReadAllText($fixture.PatchPath)
    Assert-True ($uninstalledPatch.Contains('other-plugin')) 'uninstall should preserve other cordis.patch.yml rows'
    Assert-True (-not ($uninstalledPatch -match '(?m)^\s*-\s+id:\s*dsh-bridge\s*$')) 'uninstall should leave no dsh-bridge patch row'
    Assert-True (-not (Test-Path -LiteralPath $fixture.Target)) 'uninstall should remove the DSH plugin package'
    Assert-True (-not (Test-Path -LiteralPath (Join-Path $fixture.Target 'client\index.js'))) 'uninstall should remove the installed client artifact'
    Assert-True (-not (Test-Path -LiteralPath $fixture.AgyTarget)) 'uninstall should remove the Antigravity plugin directory'
    Assert-True (Test-Path -LiteralPath $fixture.ConfigPath -PathType Leaf) 'uninstall should keep commander-bridge.json by default'
    Assert-Equal $credentialsBefore ([System.IO.File]::ReadAllText($fixture.CredentialsPath)) 'uninstall must not modify credential files'

    $uninstallBackups = @(Get-ChildItem -LiteralPath $fixture.BackupsRoot -Directory -Filter 'uninstall-*' | Sort-Object Name)
    Assert-True ($uninstallBackups.Count -ge 1) 'uninstall should back up the profile before changing it'
    $beforeUninstall = Read-Json (Join-Path $uninstallBackups[-1].FullName 'package.json')
    Assert-True (@($beforeUninstall.dsh.profile.bundles) -contains 'dsh-plugin-commander-bridge') 'uninstall backup should contain the pre-change registration'

    $uninstalledManifestText = [System.IO.File]::ReadAllText($fixture.ManifestPath)
    $uninstalledPatchText = [System.IO.File]::ReadAllText($fixture.PatchPath)
    $uninstallBackupCount = @(Get-ChildItem -LiteralPath $fixture.BackupsRoot -Directory -Filter 'uninstall-*').Count
    $uninstallAgain = Invoke-Uninstall $fixture
    Assert-Equal 0 $uninstallAgain.ExitCode "second uninstall should succeed. Output:`n$($uninstallAgain.Output)"
    Assert-Equal $uninstalledManifestText ([System.IO.File]::ReadAllText($fixture.ManifestPath)) 'second uninstall must not rewrite the profile manifest'
    Assert-Equal $uninstalledPatchText ([System.IO.File]::ReadAllText($fixture.PatchPath)) 'second uninstall must not rewrite cordis.patch.yml'
    Assert-Equal $uninstallBackupCount @(Get-ChildItem -LiteralPath $fixture.BackupsRoot -Directory -Filter 'uninstall-*').Count 'second uninstall must not create another backup'

    $removeConfig = Invoke-Uninstall $fixture -RemoveConfig
    Assert-Equal 0 $removeConfig.ExitCode "uninstall -RemoveConfig should succeed. Output:`n$($removeConfig.Output)"
    Assert-True (-not (Test-Path -LiteralPath $fixture.ConfigPath)) 'uninstall -RemoveConfig should remove commander-bridge.json'
}

function Test-HotUpdateInPlace {
    Write-Host '==> hot update replaces files in place while the Antigravity directory is locked and removes stale files' -ForegroundColor Cyan
    $fixture = New-TestFixture -Name 'hot-update-in-place' -PatchMode None
    Add-OwnedPluginDirectories $fixture
    $credentialsBefore = [System.IO.File]::ReadAllText($fixture.CredentialsPath)
    $staleDirectories = @(
        (Join-Path $fixture.Target 'obsolete'),
        (Join-Path $fixture.AgyTarget 'obsolete')
    )
    foreach ($directory in $staleDirectories) {
        $null = New-Item -ItemType Directory -Path $directory -Force
        Write-Utf8NoBom -Path (Join-Path $directory 'nested-old.txt') -Text "stale fixture`n"
    }
    Write-Utf8NoBom -Path (Join-Path $fixture.AgyTarget 'old-marker.txt') -Text "stale fixture`n"

    $lock = $null
    try {
        $lock = Start-DirectoryLock $fixture.AgyTarget
        $install = Invoke-Install $fixture
        Assert-Equal 0 $install.ExitCode "install should succeed while the Antigravity plugin directory is locked. Output:`n$($install.Output)"
        Assert-True (Test-Path -LiteralPath $fixture.Target -PathType Container) 'the DSH plugin directory itself should be preserved'
        Assert-True (Test-Path -LiteralPath $fixture.AgyTarget -PathType Container) 'the locked Antigravity plugin directory itself should be preserved'
        Assert-True (-not (Test-Path -LiteralPath (Join-Path $fixture.Target 'old-marker.txt'))) 'stale DSH files should be removed'
        Assert-True (-not (Test-Path -LiteralPath (Join-Path $fixture.AgyTarget 'old-marker.txt'))) 'stale Antigravity files should be removed'
        foreach ($directory in $staleDirectories) {
            Assert-True (-not (Test-Path -LiteralPath $directory)) "stale nested directory should be removed: $directory"
        }
        foreach ($relative in @('package.json', 'lib\index.js', 'client\index.js', 'locale\zh.json')) {
            Assert-True (Test-Path -LiteralPath (Join-Path $fixture.Target $relative) -PathType Leaf) "hot update should install DSH payload $relative"
        }
        foreach ($relative in @('plugin.json', 'mcp_config.json', 'server\mcp_server.py', 'server\codex_bridge.py', 'server\codex_daemon.py', 'server\hygiene_check.py', 'server\quality_check.py', 'server\bridge_cli.py', 'server\autopilot_state.py', 'rules\dsh-bridge-commander.md', 'skills\dsh-bridge\references\model-profiles.md', 'skills\dsh-bridge\references\task-and-code-quality.md', 'skills\dsh-bridge\references\repo-hygiene.md', 'skills\dsh-bridge\references\autopilot.md')) {
            Assert-True (Test-Path -LiteralPath (Join-Path $fixture.AgyTarget $relative) -PathType Leaf) "hot update should install Antigravity payload $relative"
        }
        foreach ($relative in @('rules\dsh-bridge-commander.md', 'skills\dsh-bridge\references\task-and-code-quality.md', 'skills\dsh-bridge\references\repo-hygiene.md', 'skills\dsh-bridge\references\autopilot.md', 'server\hygiene_check.py', 'server\quality_check.py', 'server\bridge_cli.py', 'server\autopilot_state.py', 'server\codex_daemon.py')) {
            Assert-Equal (Get-FileHash -LiteralPath (Join-Path $RepoRoot "packages\antigravity-plugin-dsh-bridge\$relative") -Algorithm SHA256).Hash (Get-FileHash -LiteralPath (Join-Path $fixture.AgyTarget $relative) -Algorithm SHA256).Hash "hot update should sync $relative byte-for-byte"
        }
        $sourceCodexBridgeHash = (Get-FileHash -LiteralPath (Join-Path $RepoRoot 'packages\antigravity-plugin-dsh-bridge\server\codex_bridge.py') -Algorithm SHA256).Hash
        $installedCodexBridgeHash = (Get-FileHash -LiteralPath (Join-Path $fixture.AgyTarget 'server\codex_bridge.py') -Algorithm SHA256).Hash
        Assert-Equal $sourceCodexBridgeHash $installedCodexBridgeHash 'hot update should sync codex_bridge.py byte-for-byte'
        $sourceBridgeCliHash = (Get-FileHash -LiteralPath (Join-Path $RepoRoot 'packages\antigravity-plugin-dsh-bridge\server\bridge_cli.py') -Algorithm SHA256).Hash
        $installedBridgeCliHash = (Get-FileHash -LiteralPath (Join-Path $fixture.AgyTarget 'server\bridge_cli.py') -Algorithm SHA256).Hash
        Assert-Equal $sourceBridgeCliHash $installedBridgeCliHash 'hot update should sync bridge_cli.py byte-for-byte'
        $sourceDsh = Read-Json (Join-Path $DshSource 'package.json')
        $installedDsh = Read-Json (Join-Path $fixture.Target 'package.json')
        Assert-Equal ([string]$sourceDsh.version) ([string]$installedDsh.version) 'the DSH package should be replaced with the current build'
        $sourceAgy = Read-Json (Join-Path $RepoRoot 'packages\antigravity-plugin-dsh-bridge\plugin.json')
        $installedAgy = Read-Json (Join-Path $fixture.AgyTarget 'plugin.json')
        Assert-Equal ([string]$sourceAgy.version) ([string]$installedAgy.version) 'the Antigravity manifest should be replaced with the current build'
        Assert-Equal $credentialsBefore ([System.IO.File]::ReadAllText($fixture.CredentialsPath)) 'hot update must not modify credential files'

        Write-Utf8NoBom -Path (Join-Path $fixture.Target 'stale-again.txt') -Text "stale again`n"
        Write-Utf8NoBom -Path (Join-Path $fixture.AgyTarget 'stale-again.txt') -Text "stale again`n"
        $second = Invoke-Install $fixture
        Assert-Equal 0 $second.ExitCode "repeated hot update should succeed while the directory is locked. Output:`n$($second.Output)"
        Assert-True (-not (Test-Path -LiteralPath (Join-Path $fixture.Target 'stale-again.txt'))) 'repeated hot update should remove newly stale DSH files'
        Assert-True (-not (Test-Path -LiteralPath (Join-Path $fixture.AgyTarget 'stale-again.txt'))) 'repeated hot update should remove newly stale Antigravity files'
        $latestBackup = @(Get-ChildItem -LiteralPath (Join-Path $fixture.DshHome 'backups\dsh-bridge') -Directory | Sort-Object Name)[-1]
        foreach ($relative in @('rules\dsh-bridge-commander.md', 'skills\dsh-bridge\references\task-and-code-quality.md', 'skills\dsh-bridge\references\repo-hygiene.md', 'skills\dsh-bridge\references\autopilot.md', 'server\hygiene_check.py', 'server\quality_check.py', 'server\bridge_cli.py', 'server\autopilot_state.py', 'server\codex_daemon.py')) { Assert-True (Test-Path -LiteralPath (Join-Path $latestBackup.FullName "antigravity-plugin-dsh-bridge\$relative") -PathType Leaf) "backup should include Antigravity payload $relative" }
    } finally {
        Stop-DirectoryLock $lock
    }
}

function Test-HotUpdateRollbackInPlace {
    Write-Host '==> a failed hot update restores package directories in place' -ForegroundColor Cyan
    $fixture = New-TestFixture -Name 'hot-update-rollback' -PatchMode Managed
    Add-OwnedPluginDirectories $fixture
    $conflict = Join-Path $fixture.AgyTarget 'mcp_config.json'
    $null = New-Item -ItemType Directory -Path $conflict -Force
    $manifestBefore = [System.IO.File]::ReadAllText($fixture.ManifestPath)
    $patchBefore = [System.IO.File]::ReadAllText($fixture.PatchPath)
    $credentialsBefore = [System.IO.File]::ReadAllText($fixture.CredentialsPath)
    $dshBefore = Read-Json (Join-Path $fixture.Target 'package.json')
    $agyBefore = Read-Json (Join-Path $fixture.AgyTarget 'plugin.json')
    $previousFiles = @('rules\dsh-bridge-commander.md', 'skills\dsh-bridge\references\repo-hygiene.md',
        'skills\dsh-bridge\references\task-and-code-quality.md') | ForEach-Object { Join-Path $fixture.AgyTarget $_ }
    foreach ($previousFile in $previousFiles) {
        $null = New-Item -ItemType Directory -Path (Split-Path -Parent $previousFile) -Force
        Write-Utf8NoBom -Path $previousFile -Text "previous payload`n"
    }

    $result = Invoke-Install $fixture
    Assert-True ($result.ExitCode -ne 0) 'install should fail when a payload file collides with a directory'
    Assert-True ($result.Output -match 'Backup:') 'install failure should report the backup location'
    Assert-Equal $manifestBefore ([System.IO.File]::ReadAllText($fixture.ManifestPath)) 'rollback should restore the profile manifest'
    Assert-Equal $patchBefore ([System.IO.File]::ReadAllText($fixture.PatchPath)) 'rollback should restore cordis.patch.yml'
    Assert-Equal $credentialsBefore ([System.IO.File]::ReadAllText($fixture.CredentialsPath)) 'rollback must not modify credential files'
    Assert-True (Test-Path -LiteralPath $fixture.Target -PathType Container) 'rollback should keep the DSH plugin directory'
    Assert-True (Test-Path -LiteralPath $fixture.AgyTarget -PathType Container) 'rollback should keep the Antigravity plugin directory'
    Assert-True (Test-Path -LiteralPath (Join-Path $fixture.Target 'old-marker.txt') -PathType Leaf) 'rollback should restore stale DSH files from backup'
    Assert-True (-not (Test-Path -LiteralPath (Join-Path $fixture.Target 'client'))) 'rollback should remove DSH files added by the failed update'
    Assert-True (-not (Test-Path -LiteralPath (Join-Path $fixture.AgyTarget 'server'))) 'rollback should remove Antigravity files added by the failed update'
    foreach ($previousFile in $previousFiles) { Assert-Equal "previous payload`n" ([System.IO.File]::ReadAllText($previousFile)) "rollback should restore previous payload $previousFile" }
    Assert-True (-not (Test-Path -LiteralPath (Join-Path $fixture.AgyTarget 'skills\dsh-bridge\SKILL.md'))) 'rollback should remove newly added Antigravity skill files'
    $dshAfter = Read-Json (Join-Path $fixture.Target 'package.json')
    $agyAfter = Read-Json (Join-Path $fixture.AgyTarget 'plugin.json')
    Assert-Equal ([string]$dshBefore.version) ([string]$dshAfter.version) 'rollback should restore the previous DSH package manifest'
    Assert-Equal ([string]$agyBefore.version) ([string]$agyAfter.version) 'rollback should restore the previous Antigravity manifest'
    Assert-True (Test-Path -LiteralPath $conflict -PathType Container) 'rollback should leave the pre-existing conflicting directory in place'
}

function Test-ConflictUnmanagedPatch {
    Write-Host '==> install refuses an unmanaged dsh-bridge row without side effects' -ForegroundColor Cyan
    $fixture = New-TestFixture -Name 'conflict-patch' -PatchMode Unmanaged
    $manifestBefore = [System.IO.File]::ReadAllText($fixture.ManifestPath)
    $patchBefore = [System.IO.File]::ReadAllText($fixture.PatchPath)
    $result = Invoke-Install $fixture
    Assert-True ($result.ExitCode -ne 0) 'install should fail on an unmanaged dsh-bridge row'
    Assert-True ($result.Output -match 'unmanaged "dsh-bridge" row') 'install error should explain the unmanaged row'
    Assert-Equal $manifestBefore ([System.IO.File]::ReadAllText($fixture.ManifestPath)) 'profile manifest must remain unchanged on conflict'
    Assert-Equal $patchBefore ([System.IO.File]::ReadAllText($fixture.PatchPath)) 'cordis.patch.yml must remain unchanged on conflict'
    Assert-True (-not (Test-Path -LiteralPath $fixture.Target)) 'plugin package must not be installed on conflict'
    Assert-True (-not (Test-Path -LiteralPath $fixture.BackupsRoot) -or @(Get-ChildItem -LiteralPath $fixture.BackupsRoot -Directory).Count -eq 0) 'conflict should fail before creating a backup'
}

function Test-ConflictNonLocalDependency {
    Write-Host '==> install refuses to overwrite a non-local dependency registration' -ForegroundColor Cyan
    $fixture = New-TestFixture -Name 'conflict-dependency' -PatchMode None -ExistingDependencySpec '^0.1.0' -ExistingBundle
    $manifestBefore = [System.IO.File]::ReadAllText($fixture.ManifestPath)
    $patchBefore = [System.IO.File]::ReadAllText($fixture.PatchPath)
    $result = Invoke-Install $fixture
    Assert-True ($result.ExitCode -ne 0) 'install should fail on a non-local dependency registration'
    Assert-True ($result.Output -match 'Refusing to overwrite') 'install error should explain the registration conflict'
    Assert-Equal $manifestBefore ([System.IO.File]::ReadAllText($fixture.ManifestPath)) 'profile manifest must remain unchanged on dependency conflict'
    Assert-Equal $patchBefore ([System.IO.File]::ReadAllText($fixture.PatchPath)) 'cordis.patch.yml must remain unchanged on dependency conflict'
    Assert-True (-not (Test-Path -LiteralPath $fixture.Target)) 'plugin package must not be installed on dependency conflict'
}

function Test-ConflictLocalDependencyElsewhere {
    Write-Host '==> install refuses to overwrite a local dependency pointing elsewhere' -ForegroundColor Cyan
    $fixture = New-TestFixture -Name 'conflict-local-dependency' -PatchMode None -ExistingDependencySpec 'file:../elsewhere' -ExistingBundle
    $manifestBefore = [System.IO.File]::ReadAllText($fixture.ManifestPath)
    $patchBefore = [System.IO.File]::ReadAllText($fixture.PatchPath)
    $result = Invoke-Install $fixture
    Assert-True ($result.ExitCode -ne 0) 'install should fail on a local dependency pointing elsewhere'
    Assert-True ($result.Output -match 'installation from another location') 'install error should explain the other local installation'
    Assert-Equal $manifestBefore ([System.IO.File]::ReadAllText($fixture.ManifestPath)) 'profile manifest must remain unchanged on local dependency conflict'
    Assert-Equal $patchBefore ([System.IO.File]::ReadAllText($fixture.PatchPath)) 'cordis.patch.yml must remain unchanged on local dependency conflict'
    Assert-True (-not (Test-Path -LiteralPath $fixture.Target)) 'plugin package must not be installed on local dependency conflict'
    Assert-True (-not (Test-Path -LiteralPath $fixture.BackupsRoot) -or @(Get-ChildItem -LiteralPath $fixture.BackupsRoot -Directory).Count -eq 0) 'local dependency conflict should fail before creating a backup'
}

function Test-LegacyUninstall {
    Write-Host '==> uninstall cleans a legacy manual installation without touching unrelated files' -ForegroundColor Cyan
    $fixture = New-TestFixture -Name 'legacy-uninstall' -PatchMode Managed
    Add-OwnedPluginDirectories $fixture
    $manifestBefore = [System.IO.File]::ReadAllText($fixture.ManifestPath)
    $result = Invoke-Uninstall $fixture
    Assert-Equal 0 $result.ExitCode "legacy uninstall should succeed. Output:`n$($result.Output)"
    Assert-Equal $manifestBefore ([System.IO.File]::ReadAllText($fixture.ManifestPath)) 'legacy uninstall should not rewrite a manifest with no registration'
    $patch = [System.IO.File]::ReadAllText($fixture.PatchPath)
    Assert-True ($patch.Contains('other-plugin')) 'legacy uninstall should preserve other patch rows'
    Assert-True (-not $patch.Contains('# >>> dsh-bridge managed block >>>')) 'legacy uninstall should remove managed markers'
    Assert-True (-not ($patch -match '(?m)^\s*-\s+id:\s*dsh-bridge\s*$')) 'legacy uninstall should remove the dsh-bridge row'
    Assert-True (-not (Test-Path -LiteralPath $fixture.Target)) 'legacy uninstall should remove the DSH plugin package'
    Assert-True (-not (Test-Path -LiteralPath $fixture.AgyTarget)) 'legacy uninstall should remove the Antigravity plugin directory'
    $backups = @(Get-ChildItem -LiteralPath $fixture.BackupsRoot -Directory -Filter 'uninstall-*')
    Assert-True ($backups.Count -ge 1) 'legacy uninstall should back up the patch file'
    Assert-True (Test-Path -LiteralPath (Join-Path $backups[0].FullName 'cordis.patch.yml') -PathType Leaf) 'legacy uninstall backup should contain cordis.patch.yml'
}

function Test-UninstallPreservesNonLocalDependency {
    Write-Host '==> uninstall preserves a package registered from a non-local dependency' -ForegroundColor Cyan
    $fixture = New-TestFixture -Name 'nonlocal-uninstall' -PatchMode None -ExistingDependencySpec '^0.1.0' -ExistingBundle
    Add-OwnedPluginDirectories $fixture
    $manifestBefore = [System.IO.File]::ReadAllText($fixture.ManifestPath)
    $result = Invoke-Uninstall $fixture
    Assert-Equal 0 $result.ExitCode "non-local uninstall should succeed. Output:`n$($result.Output)"
    Assert-True ($result.Output -match 'non-local dependency') 'uninstall should warn that the non-local package is preserved'
    Assert-Equal $manifestBefore ([System.IO.File]::ReadAllText($fixture.ManifestPath)) 'uninstall must not rewrite a non-local registration'
    Assert-True (Test-Path -LiteralPath $fixture.Target) 'uninstall must leave the non-local DSH package in place'
    Assert-True (-not (Test-Path -LiteralPath $fixture.AgyTarget)) 'uninstall should still remove the Antigravity plugin directory'
}

function Test-StaleStagingDirectoriesCleaned {
    Write-Host '==> install removes only stale exact-pattern staging leftovers and keeps active or ordinary directories' -ForegroundColor Cyan
    $fixture = New-TestFixture -Name 'stale-staging' -PatchMode None
    $nodeModules = Join-Path $fixture.Profile 'node_modules'
    $staleAgy = Join-Path $fixture.Agy '.dsh-bridge-staging-0123456789abcdef0123456789abcdef'
    $staleDsh = Join-Path $nodeModules '.dsh-bridge-staging-fedcba9876543210fedcba9876543210'
    $ordinary = Join-Path $fixture.Agy '.dsh-bridge-staging-not-a-guid'
    $active = Join-Path $fixture.Agy '.dsh-bridge-staging-aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa'
    $rejectedStale = Join-Path $fixture.Agy '.dsh-bridge-staging-11111111111111111111111111111111'
    # A just-created, still-empty staging directory (directory mtime fresh).
    $freshEmpty = Join-Path $fixture.Agy '.dsh-bridge-staging-bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb'
    $unrelated = Join-Path $fixture.Agy 'other-plugin'
    foreach ($directory in @($staleAgy, $staleDsh, $ordinary, $active, $rejectedStale, $freshEmpty, $unrelated)) {
        New-Item -ItemType Directory -Path $directory -Force | Out-Null
    }
    Write-Utf8NoBom -Path (Join-Path $staleAgy 'plugin.json') -Text "{`"name`":`"dsh-bridge`",`"version`":`"0.0.1-stale`"}`n"
    Write-Utf8NoBom -Path (Join-Path $staleDsh 'package.json') -Text "{`"name`":`"dsh-plugin-commander-bridge`"}`n"
    Write-Utf8NoBom -Path (Join-Path $ordinary 'keep.txt') -Text "ordinary fixture`n"
    Write-Utf8NoBom -Path (Join-Path $active 'staging.lock') -Text "active fixture`n"
    Write-Utf8NoBom -Path (Join-Path $rejectedStale 'keep.txt') -Text "rejected fixture`n"
    Write-Utf8NoBom -Path (Join-Path $unrelated 'plugin.json') -Text "{`"name`":`"dsh-bridge`"}`n"
    $old = (Get-Date).ToUniversalTime().AddHours(-2)
    foreach ($directory in @($staleAgy, $staleDsh, $rejectedStale)) {
        foreach ($item in @(Get-ChildItem -LiteralPath $directory -Recurse -Force)) {
            $item.LastWriteTimeUtc = $old
        }
        (Get-Item -LiteralPath $directory -Force).LastWriteTimeUtc = $old
    }

    # First: a rejected configuration must not clean any staging residue.
    $fixtureRejected = New-TestFixture -Name 'stale-staging-rejected' -PatchMode Unmanaged
    $rejectedDir = Join-Path $fixtureRejected.Agy '.dsh-bridge-staging-22222222222222222222222222222222'
    $null = New-Item -ItemType Directory -Path $rejectedDir -Force
    Write-Utf8NoBom -Path (Join-Path $rejectedDir 'plugin.json') -Text "{`"name`":`"dsh-bridge`"}`n"
    foreach ($item in @(Get-ChildItem -LiteralPath $rejectedDir -Recurse -Force)) { $item.LastWriteTimeUtc = $old }
    (Get-Item -LiteralPath $rejectedDir -Force).LastWriteTimeUtc = $old
    $rejected = Invoke-Install $fixtureRejected
    Assert-True ($rejected.ExitCode -ne 0) 'unmanaged patch should still be rejected'
    Assert-True (Test-Path -LiteralPath $rejectedDir -PathType Container) 'a rejected install must not delete staging directories'

    $install = Invoke-Install $fixture
    Assert-Equal 0 $install.ExitCode "install should succeed with stale staging directories present. Output:`n$($install.Output)"
    Assert-True (-not (Test-Path -LiteralPath $staleAgy)) 'stale exact-pattern Antigravity staging directory should be removed'
    Assert-True (-not (Test-Path -LiteralPath $staleDsh)) 'stale exact-pattern DSH staging directory should be removed'
    Assert-True (Test-Path -LiteralPath $ordinary -PathType Container) 'same-prefix ordinary directory must be preserved'
    Assert-True (Test-Path -LiteralPath $active -PathType Container) 'recently active staging directory must be preserved'
    Assert-True (Test-Path -LiteralPath $freshEmpty -PathType Container) 'just-created empty staging directory must be preserved by its own fresh mtime'
    Assert-True (Test-Path -LiteralPath $unrelated -PathType Container) 'unrelated plugin directories must be preserved'
    Assert-True (Test-Path -LiteralPath (Join-Path $fixture.AgyTarget 'plugin.json') -PathType Leaf) 'real Antigravity plugin should be installed'
    $installedManifest = Read-Json (Join-Path $fixture.AgyTarget 'plugin.json')
    Assert-True (-not (@($installedManifest.suggestedPrompts) -match '最多自动返修 2 次')) 'suggested prompts must not contain the old repair cap'
    Assert-True (@($installedManifest.suggestedPrompts | Where-Object { $_ -match '不设固定次数上限' }).Count -ge 1) 'suggested prompts should describe the unbounded repair policy'
}

Write-Host "Using child PowerShell: $PowerShellExe" -ForegroundColor Cyan
New-Item -ItemType Directory -Path $script:TempRoot -Force | Out-Null
try {
    Test-InstallIdempotentAndUninstall
    Test-HotUpdateInPlace
    Test-HotUpdateRollbackInPlace
    Test-ConflictUnmanagedPatch
    Test-ConflictNonLocalDependency
    Test-ConflictLocalDependencyElsewhere
    Test-LegacyUninstall
    Test-UninstallPreservesNonLocalDependency
    Test-StaleStagingDirectoriesCleaned
    Write-Host ''
    Write-Host "All dsh-bridge install tests passed ($($script:AssertionCount) assertions)." -ForegroundColor Green
} finally {
    if ($KeepTemporary) {
        Write-Host "Temporary fixtures kept at $script:TempRoot" -ForegroundColor Yellow
    } else {
        Remove-Item -LiteralPath $script:TempRoot -Recurse -Force -ErrorAction SilentlyContinue
    }
}
