[CmdletBinding(SupportsShouldProcess)]
param()

$ErrorActionPreference = 'Stop'
if ($IsLinux -or $IsMacOS) { throw 'setup-security.ps1 configures Windows file permissions only.' }
. (Join-Path $PSScriptRoot 'startup-common.ps1')

$account = [Security.Principal.WindowsIdentity]::GetCurrent().User
$trusted = @($account.Value, 'S-1-5-18', 'S-1-5-32-544')
$directories = @(Get-DataDirectories $PSScriptRoot)
$envFile = Join-Path $PSScriptRoot '.env'
$accessSection = [Security.AccessControl.AccessControlSections]::Access

function Test-ContainsPath($Parent, $Child) {
    $prefix = $Parent.TrimEnd('\', '/') + [IO.Path]::DirectorySeparatorChar
    return $Parent -eq $Child -or $Child.StartsWith($prefix, [StringComparison]::OrdinalIgnoreCase)
}

function Assert-SetupItem($Item) {
    if ($Item.Attributes -band [IO.FileAttributes]::ReparsePoint) {
        throw "Review the link or junction '$($Item.FullName)' manually before configuring permissions."
    }
    $acl = Get-WindowsFileAcl $Item
    if ($acl.GetOwner([Security.Principal.SecurityIdentifier]).Value -notin $trusted) {
        throw "Review the existing owner of '$($Item.FullName)' with its owner or administrator."
    }
    $other = @(Get-OtherAllowRules $acl $account)
    if ($other | Where-Object { -not $_.IsInherited }) {
        throw "Review the explicit access grants on '$($Item.FullName)' before running security setup."
    }
    return $other.Count -gt 0
}

foreach ($directory in $directories) {
    $projectCode = @('frontend', 'backend', 'model', '.git', '.venv', '.python', '.cache')
    if ($directory.TrimEnd('\', '/') -eq [IO.Path]::GetPathRoot($directory).TrimEnd('\', '/') -or
        (Test-ContainsPath $directory $PSScriptRoot) -or
        @($projectCode | Where-Object { Test-ContainsPath (Join-Path $PSScriptRoot $_) $directory }).Count -gt 0 -or
        @($directories | Where-Object { Test-ContainsPath $directory $_ }).Count -ne 1) {
        throw "Choose a dedicated backend data directory for '$directory', separate from project code and the other data directories."
    }
}

# Inspect existing data before making changes. Inherited grants are changed at the root.
$needsSetup = [Collections.Generic.List[string]]::new()
foreach ($target in $directories + @($envFile)) {
    if (-not (Test-Path -LiteralPath $target)) {
        if ($target -ne $envFile) { $needsSetup.Add($target) }
        continue
    }
    $item = Get-Item -LiteralPath $target -Force
    if ($item.PSIsContainer -ne ($target -ne $envFile)) { throw "Unexpected file type at '$target'." }
    if ((Assert-SetupItem $item) -or -not (Get-WindowsFileAcl $item $accessSection).AreAccessRulesProtected) {
        $needsSetup.Add($target)
    }
    if ($item.PSIsContainer) {
        $pending = [Collections.Generic.Stack[IO.DirectoryInfo]]::new()
        $pending.Push($item)
        while ($pending.Count) {
            foreach ($child in (Get-ChildItem -LiteralPath $pending.Pop().FullName -Force)) {
                [void](Assert-SetupItem $child)
                if ($child.PSIsContainer) { $pending.Push($child) }
            }
        }
    }
}

foreach ($target in $needsSetup) {
    if (-not $PSCmdlet.ShouldProcess($target, 'Restrict inherited Windows access permissions (DACL only)')) { continue }
    try {
        if (-not (Test-Path -LiteralPath $target)) { [void][IO.Directory]::CreateDirectory($target) }
        $item = Get-Item -LiteralPath $target -Force
        $acl = Get-WindowsFileAcl $item $accessSection
        $acl.SetAccessRuleProtection($true, $false)
        $inheritance = if ($item.PSIsContainer) { 'ContainerInherit,ObjectInherit' } else { 'None' }
        foreach ($sid in $trusted) {
            $rights = if ($sid -eq $account.Value) { 'Modify' } else { 'FullControl' }
            $rule = [Security.AccessControl.FileSystemAccessRule]::new(
                [Security.Principal.SecurityIdentifier]$sid, $rights, $inheritance, 'None', 'Allow')
            $acl.AddAccessRule($rule)
        }
        if ($PSVersionTable.PSEdition -eq 'Desktop') { $item.SetAccessControl($acl) }
        else { [IO.FileSystemAclExtensions]::SetAccessControl($item, $acl) }
        Assert-PrivateData $item $account
        Write-Host "Private data permissions configured: $target"
    } catch {
        throw "Could not configure private access on '$target'. Run security setup as its owner or ask the owner or administrator to grant Write DAC to this account. $($_.Exception.Message)"
    }
}
if (-not $needsSetup.Count) { Write-Host 'Windows data permissions are already configured.' }
