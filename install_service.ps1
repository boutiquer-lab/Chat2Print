# Installs or removes the Chat2Print service. Runs elevated; messages are ASCII on purpose.
param([switch]$Remove)
$ErrorActionPreference = 'Stop'
$root = $PSScriptRoot; $name = 'Chat2Print'; $log = Join-Path $root 'data\install.log'
New-Item -ItemType Directory -Force (Join-Path $root 'data') | Out-Null
"start remove=$Remove" | Out-File $log -Encoding utf8
function Run-Sc { $text = & sc.exe @args; "$($args[0]) $($args[1]): $LASTEXITCODE" | Out-File $log -Append -Encoding utf8; if ($LASTEXITCODE) { throw "$args : $text" } }
try {
    if (Get-Service $name -ErrorAction SilentlyContinue) {
        Stop-Service $name -Force -ErrorAction SilentlyContinue
        Run-Sc delete $name
        for ($i = 0; $i -lt 20 -and (Get-Service $name -ErrorAction SilentlyContinue); $i++) { Start-Sleep -Milliseconds 500 }
    }
    if (-not $Remove) {
        if (Get-NetTCPConnection -LocalPort 8766, 8767 -State Listen -ErrorAction SilentlyContinue) { throw 'port 8766 or 8767 is used by another program' }
        $bin = '"{0}\runtime\python\python.exe" "{0}\service.py"' -f $root
        New-Service -Name $name -DisplayName 'Chat2Print' -Description 'Connects Claude and ChatGPT to the 3D printers' -BinaryPathName $bin -StartupType Automatic | Out-Null
        Run-Sc config $name obj= "NT SERVICE\$name" start= delayed-auto
        Run-Sc failure $name reset= 86400 actions= restart/5000/restart/30000/restart/60000
        # the service account must be able to read the program, also inside Downloads or Documents
        & icacls.exe $root /grant "NT SERVICE\${name}:(OI)(CI)RX" | Out-Null
        "acl root: $LASTEXITCODE" | Out-File $log -Append -Encoding utf8
        if ($LASTEXITCODE) { throw "acl $root" }
        # secrets: only this user, administrators and the service itself
        $user = (Get-CimInstance Win32_ComputerSystem).UserName
        if (-not $user) { $user = "$env:USERDOMAIN\$env:USERNAME" }
        $targets = @(Join-Path $root 'data')
        foreach ($t in $targets) {
            $flags = if (Test-Path $t -PathType Container) { '(OI)(CI)' } else { '' }
            & icacls.exe $t /inheritance:r /grant:r "*S-1-5-32-544:${flags}F" "*S-1-5-18:${flags}F" "${user}:${flags}M" "NT SERVICE\${name}:${flags}M" | Out-Null
            "acl $(Split-Path $t -Leaf): $LASTEXITCODE" | Out-File $log -Append -Encoding utf8
            if ($LASTEXITCODE) { throw "acl $t" }
        }
        foreach ($d in 'models_ai') {
            New-Item -ItemType Directory -Force (Join-Path $root $d) | Out-Null
            & icacls.exe (Join-Path $root $d) /grant "NT SERVICE\${name}:(OI)(CI)M" | Out-Null
        }
        Start-Service $name
    }
    'done' | Out-File $log -Append -Encoding utf8
} catch { "error $_" | Out-File $log -Append -Encoding utf8; exit 1 }
