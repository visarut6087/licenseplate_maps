function Get-BackendPort {
    $port = 8000
    if ($env:UVICORN_PORT -and (-not [int]::TryParse($env:UVICORN_PORT, [ref]$port) -or $port -lt 1 -or $port -gt 65535)) {
        throw 'UVICORN_PORT must be an integer from 1 to 65535.'
    }
    return $port
}

function Assert-StartupPort($Service, $Port) {
    $listener = [Net.Sockets.TcpListener]::new([Net.IPAddress]::Loopback, $Port)
    try {
        $listener.ExclusiveAddressUse = $true
        $listener.Start()
    } catch {
        throw "$Service cannot bind to 127.0.0.1:$Port. Check whether a service already uses or reserves this port."
    } finally {
        $listener.Stop()
    }
}

function Get-DataDirectories($Root) {
    $settings = @{
        'results' = $env:RESULTS_DIR
        'uploads' = $null
        'camera-configs' = $env:CAMERA_CONFIGS_DIR
    }
    foreach ($name in 'results', 'uploads', 'camera-configs') {
        $directory = $settings[$name]
        if (-not $directory) { $directory = $name }
        if (-not [IO.Path]::IsPathRooted($directory)) { $directory = Join-Path $Root $directory }
        [IO.Path]::GetFullPath($directory)
    }
}

function Get-WindowsFileAcl($Item, $Sections = [Security.AccessControl.AccessControlSections]'Access,Owner') {
    if ($PSVersionTable.PSEdition -eq 'Desktop') { return $Item.GetAccessControl($Sections) }
    return [IO.FileSystemAclExtensions]::GetAccessControl($Item, $Sections)
}

function Get-OtherAllowRules($Acl, $Account) {
    $trusted = @($Account.Value, 'S-1-5-18', 'S-1-5-32-544')
    $Acl.GetAccessRules($true, $true, [Security.Principal.SecurityIdentifier]) |
        Where-Object { $_.AccessControlType -eq 'Allow' -and $_.IdentityReference.Value -notin $trusted }
}

function Assert-PrivateData($Item, $Account) {
    if ($Item.Attributes -band [IO.FileAttributes]::ReparsePoint) {
        throw "Use a regular file or directory for private data: $($Item.FullName)"
    }
    $acl = Get-WindowsFileAcl $Item
    $owner = $acl.GetOwner([Security.Principal.SecurityIdentifier]).Value
    if ($owner -notin @($Account.Value, 'S-1-5-18', 'S-1-5-32-544') -or (Get-OtherAllowRules $acl $Account)) {
        throw "Unsafe access permissions on '$($Item.FullName)'. Review them with setup-security.ps1 before starting the backend."
    }
}

function Assert-WritableDirectory($Directory) {
    $probe = Join-Path $Directory ('.startup-' + [guid]::NewGuid().ToString('N'))
    try {
        $stream = [IO.FileStream]::new($probe, [IO.FileMode]::CreateNew, [IO.FileAccess]::ReadWrite,
            [IO.FileShare]::None, 4096, [IO.FileOptions]::DeleteOnClose)
        try {
            $stream.WriteByte(1)
            $stream.Position = 0
            if ($stream.ReadByte() -ne 1) { throw 'Read-back failed.' }
        } finally {
            $stream.Dispose()
        }
    } catch {
        throw "Backend needs read and write access to '$Directory'. Check folder permissions and available disk space. $($_.Exception.Message)"
    }
}
