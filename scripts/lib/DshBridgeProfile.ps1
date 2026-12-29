# Shared, side-effect-free helpers for install.ps1 and uninstall.ps1.
# Dot-source this file after setting StrictMode; it only defines variables and functions.

$script:DshBridgePackageName = 'dsh-plugin-commander-bridge'
$script:DshBridgeBundleName = 'dsh-plugin-commander-bridge'
$script:DshBridgeStartMarker = '# >>> dsh-bridge managed block >>>'
$script:DshBridgeEndMarker = '# <<< dsh-bridge managed block <<<'
$script:DshBridgeManagedBlockPattern = '(?s)' + [regex]::Escape($script:DshBridgeStartMarker) + '.*?' + [regex]::Escape($script:DshBridgeEndMarker) + '[ \t]*\r?\n?'
$script:DshBridgeConflictPattern = '(?m)^\s*-\s+id:\s*["'']?dsh-bridge["'']?(?:\s*#.*)?\s*$'

function Test-DshBridgeJsonObject {
    param([AllowNull()]$Value)
    return ($null -ne $Value) -and ($Value -is [System.Management.Automation.PSCustomObject])
}

function Test-DshBridgeJsonProperty {
    param(
        [AllowNull()]$Object,
        [Parameter(Mandatory = $true)][string]$Name
    )
    return ($null -ne $Object) -and ($null -ne $Object.PSObject.Properties[$Name])
}

function Get-DshBridgeJsonProperty {
    param(
        [AllowNull()]$Object,
        [Parameter(Mandatory = $true)][string]$Name
    )
    if ($null -eq $Object) {
        return $null
    }
    $property = $Object.PSObject.Properties[$Name]
    if ($null -eq $property) {
        return $null
    }
    $value = $property.Value
    if ($value -is [System.Array]) {
        # Avoid unrolling the array into individual pipeline objects, which
        # would turn a one-element bundles array into a plain string.
        return ,$value
    }
    return $value
}

function Set-DshBridgeJsonProperty {
    param(
        [Parameter(Mandatory = $true)]$Object,
        [Parameter(Mandatory = $true)][string]$Name,
        [AllowNull()]$Value
    )
    $Object | Add-Member -MemberType NoteProperty -Name $Name -Value $Value -Force
}

function Remove-DshBridgeJsonProperty {
    param(
        [Parameter(Mandatory = $true)]$Object,
        [Parameter(Mandatory = $true)][string]$Name
    )
    $null = $Object.PSObject.Properties.Remove($Name)
}

function ConvertTo-DshBridgeJsonText {
    param([Parameter(Mandatory = $true)]$Value)
    return (($Value | ConvertTo-Json -Depth 100) + [Environment]::NewLine)
}

function Get-DshBridgePatchPlan {
    param([AllowEmptyString()][string]$Existing)

    $withoutBlock = [regex]::Replace($Existing, $script:DshBridgeManagedBlockPattern, '')
    $hadBlock = $withoutBlock -ne $Existing
    $hasUnmanagedRow = [regex]::IsMatch($withoutBlock, $script:DshBridgeConflictPattern)
    if (-not $hadBlock) {
        return [pscustomobject]@{
            Changed = $false
            Text = $Existing
            HadBlock = $false
            HasUnmanagedRow = $hasUnmanagedRow
        }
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
    return [pscustomobject]@{
        Changed = $true
        Text = $newText
        HadBlock = $true
        HasUnmanagedRow = $hasUnmanagedRow
    }
}

function Get-DshBridgeFileDependencySpec {
    param(
        [Parameter(Mandatory = $true)][string]$ProfileDir,
        [Parameter(Mandatory = $true)][string]$SourceDir
    )
    $from = [System.IO.Path]::GetFullPath($ProfileDir).TrimEnd([char[]]@('\', '/'))
    $to = [System.IO.Path]::GetFullPath($SourceDir).TrimEnd([char[]]@('\', '/'))
    $fromRoot = [System.IO.Path]::GetPathRoot($from)
    $toRoot = [System.IO.Path]::GetPathRoot($to)
    if (-not [string]::Equals($fromRoot, $toRoot, [System.StringComparison]::OrdinalIgnoreCase)) {
        # Relative file: specs cannot cross Windows drives. pnpm accepts an
        # absolute file: dependency; DSH resolves it to an absolute path too.
        return 'file:' + $to.Replace('\', '/')
    }

    $compare = New-Object 'System.Collections.Generic.List[string]'
    if ($from.Length -gt $fromRoot.Length) {
        foreach ($part in @($from.Substring($fromRoot.Length) -split '[\\/]')) {
            if ($part.Length -gt 0) {
                $compare.Add($part)
            }
        }
    }
    $target = New-Object 'System.Collections.Generic.List[string]'
    if ($to.Length -gt $toRoot.Length) {
        foreach ($part in @($to.Substring($toRoot.Length) -split '[\\/]')) {
            if ($part.Length -gt 0) {
                $target.Add($part)
            }
        }
    }
    $common = 0
    while ($common -lt $compare.Count -and $common -lt $target.Count -and
        [string]::Equals($compare[$common], $target[$common], [System.StringComparison]::OrdinalIgnoreCase)) {
        $common++
    }
    $relative = @()
    for ($index = $common; $index -lt $compare.Count; $index++) {
        $relative += '..'
    }
    for ($index = $common; $index -lt $target.Count; $index++) {
        $relative += $target[$index]
    }
    if ($relative.Count -eq 0) {
        $relative = @('.')
    }
    return 'file:' + ($relative -join '/')
}

function Resolve-DshBridgeDependencyPath {
    param(
        [Parameter(Mandatory = $true)][string]$Spec,
        [Parameter(Mandatory = $true)][string]$ProfileDir
    )
    if (-not ($Spec.StartsWith('file:') -or $Spec.StartsWith('link:'))) {
        throw "Not a local file:/link: dependency spec: $Spec"
    }
    $value = $Spec.Substring(5)
    if ([string]::IsNullOrWhiteSpace($value)) {
        throw 'The local dependency spec has no path.'
    }
    if (-not [System.IO.Path]::IsPathRooted($value)) {
        $value = Join-Path $ProfileDir $value
    }
    return [System.IO.Path]::GetFullPath($value).TrimEnd([char[]]@('\', '/'))
}

function Update-DshBridgeProfileManifest {
    param(
        [Parameter(Mandatory = $true)]$Manifest,
        [Parameter(Mandatory = $true)][string]$DependencySpec,
        [string]$PackageName = $script:DshBridgePackageName,
        [string]$BundleName = $script:DshBridgeBundleName
    )
    if (-not (Test-DshBridgeJsonObject $Manifest)) {
        throw 'The DSH profile manifest must be a JSON object.'
    }
    if (-not ($DependencySpec.StartsWith('file:') -or $DependencySpec.StartsWith('link:'))) {
        throw "Refusing non-local dependency spec '$DependencySpec'; only this installer's local file: dependency is managed."
    }

    $changed = $false
    $dependencies = Get-DshBridgeJsonProperty $Manifest 'dependencies'
    if ($null -eq $dependencies) {
        if (Test-DshBridgeJsonProperty $Manifest 'dependencies') {
            throw 'The DSH profile field "dependencies" must be an object.'
        }
        $dependencies = [pscustomobject]@{}
        Set-DshBridgeJsonProperty $Manifest 'dependencies' $dependencies
    } elseif (-not (Test-DshBridgeJsonObject $dependencies)) {
        throw 'The DSH profile field "dependencies" must be an object.'
    }

    if (Test-DshBridgeJsonProperty $dependencies $PackageName) {
        $existingSpec = [string]$dependencies.PSObject.Properties[$PackageName].Value
        if (-not ($existingSpec.StartsWith('file:') -or $existingSpec.StartsWith('link:'))) {
            throw "The DSH profile already installs '$PackageName' from '$existingSpec'. Refusing to overwrite that installation; remove it from DSH Plugins first, then rerun this installer."
        }
        if ($existingSpec -ne $DependencySpec) {
            Set-DshBridgeJsonProperty $dependencies $PackageName $DependencySpec
            $changed = $true
        }
    } else {
        Set-DshBridgeJsonProperty $dependencies $PackageName $DependencySpec
        $changed = $true
    }

    $dsh = Get-DshBridgeJsonProperty $Manifest 'dsh'
    if ($null -eq $dsh) {
        if (Test-DshBridgeJsonProperty $Manifest 'dsh') {
            throw 'The DSH profile field "dsh" must be an object.'
        }
        $dsh = [pscustomobject]@{}
        Set-DshBridgeJsonProperty $Manifest 'dsh' $dsh
    } elseif (-not (Test-DshBridgeJsonObject $dsh)) {
        throw 'The DSH profile field "dsh" must be an object.'
    }

    $profile = Get-DshBridgeJsonProperty $dsh 'profile'
    if ($null -eq $profile) {
        if (Test-DshBridgeJsonProperty $dsh 'profile') {
            throw 'The DSH profile field "dsh.profile" must be an object.'
        }
        $profile = [pscustomobject]@{}
        Set-DshBridgeJsonProperty $dsh 'profile' $profile
    } elseif (-not (Test-DshBridgeJsonObject $profile)) {
        throw 'The DSH profile field "dsh.profile" must be an object.'
    }

    $bundles = Get-DshBridgeJsonProperty $profile 'bundles'
    if ($null -eq $bundles) {
        if (Test-DshBridgeJsonProperty $profile 'bundles') {
            throw 'The DSH profile field "dsh.profile.bundles" must be an array.'
        }
        $bundles = @()
        Set-DshBridgeJsonProperty $profile 'bundles' $bundles
    } elseif ($bundles -isnot [System.Array]) {
        throw 'The DSH profile field "dsh.profile.bundles" must be an array.'
    }

    if ($bundles -notcontains $BundleName) {
        Set-DshBridgeJsonProperty $profile 'bundles' (@($bundles) + $BundleName)
        $changed = $true
    }

    return [pscustomobject]@{
        Manifest = $Manifest
        Changed = $changed
    }
}

function Remove-DshBridgeProfileManifest {
    param(
        [Parameter(Mandatory = $true)]$Manifest,
        [string]$PackageName = $script:DshBridgePackageName,
        [string]$BundleName = $script:DshBridgeBundleName
    )
    if (-not (Test-DshBridgeJsonObject $Manifest)) {
        throw 'The DSH profile manifest must be a JSON object.'
    }

    $changed = $false
    $removedDependency = $false
    $removedBundle = $false
    $leftNonLocalDependency = $false

    if (Test-DshBridgeJsonProperty $Manifest 'dependencies') {
        $dependencies = Get-DshBridgeJsonProperty $Manifest 'dependencies'
        if (-not (Test-DshBridgeJsonObject $dependencies)) {
            throw 'The DSH profile field "dependencies" must be an object.'
        }
        if (Test-DshBridgeJsonProperty $dependencies $PackageName) {
            $existingSpec = [string]$dependencies.PSObject.Properties[$PackageName].Value
            if ($existingSpec.StartsWith('file:') -or $existingSpec.StartsWith('link:')) {
                Remove-DshBridgeJsonProperty $dependencies $PackageName
                $removedDependency = $true
                $changed = $true
            } else {
                $leftNonLocalDependency = $true
            }
        }
    }

    if (Test-DshBridgeJsonProperty $Manifest 'dsh') {
        $dsh = Get-DshBridgeJsonProperty $Manifest 'dsh'
        if (-not (Test-DshBridgeJsonObject $dsh)) {
            throw 'The DSH profile field "dsh" must be an object.'
        }
        if (Test-DshBridgeJsonProperty $dsh 'profile') {
            $profile = Get-DshBridgeJsonProperty $dsh 'profile'
            if (-not (Test-DshBridgeJsonObject $profile)) {
                throw 'The DSH profile field "dsh.profile" must be an object.'
            }
            if (Test-DshBridgeJsonProperty $profile 'bundles') {
                $bundles = Get-DshBridgeJsonProperty $profile 'bundles'
                if ($bundles -isnot [System.Array]) {
                    throw 'The DSH profile field "dsh.profile.bundles" must be an array.'
                }
                if (-not $leftNonLocalDependency -and ($bundles -contains $BundleName)) {
                    $remaining = @($bundles | Where-Object { $_ -ne $BundleName })
                    Set-DshBridgeJsonProperty $profile 'bundles' $remaining
                    $removedBundle = $true
                    $changed = $true
                }
            }
        }
    }

    return [pscustomobject]@{
        Manifest = $Manifest
        Changed = $changed
        RemovedDependency = $removedDependency
        RemovedBundle = $removedBundle
        LeftNonLocalDependency = $leftNonLocalDependency
    }
}
