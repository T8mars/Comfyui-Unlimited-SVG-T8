param([switch]$Offline)
$ErrorActionPreference = 'Stop'
$Root = Split-Path -Parent $PSScriptRoot
$Spec = Get-Content -LiteralPath (Join-Path $PSScriptRoot 'runtime.json') -Raw | ConvertFrom-Json
if ($Spec.sha256 -notmatch '^[a-f0-9]{64}$' -or $Spec.name -ne [IO.Path]::GetFileName($Spec.name)) { throw 'Invalid runtime descriptor.' }
$Runtime = Join-Path $Root 'runtime'
$Cache = Join-Path $Root 'data\cache'
New-Item -ItemType Directory -Force -Path $Runtime, $Cache | Out-Null
$LegacyDigest = '6a5255c7ec01fdc54bdbd8e4507073cf6acda2fbeea74ae1829a50681af5fac6'

function Test-Archive($Path) {
    if (!(Test-Path -LiteralPath $Path -PathType Leaf) -or (Get-Item -LiteralPath $Path).Length -ne $Spec.size) { return $false }
    $Stream = [IO.File]::OpenRead($Path)
    $Algorithm = [Security.Cryptography.SHA256]::Create()
    try {
        return ([BitConverter]::ToString($Algorithm.ComputeHash($Stream)).Replace('-', '') -eq $Spec.sha256)
    } finally {
        $Algorithm.Dispose()
        $Stream.Dispose()
    }
}

function Test-Runtime($Path) {
    return ((Test-Path -LiteralPath (Join-Path $Path 'python_embeded\python.exe') -PathType Leaf) -and
            (Test-Path -LiteralPath (Join-Path $Path 'ComfyUI\main.py') -PathType Leaf))
}

$InstallLock = $null
$Stage = $null
try {
    $InstallLock = [IO.File]::Open((Join-Path $Cache 'bootstrap.lock'), [IO.FileMode]::OpenOrCreate, [IO.FileAccess]::ReadWrite, [IO.FileShare]::None)
    $Final = Join-Path $Runtime 'ComfyUI_windows_portable'
    $Receipt = Join-Path $Final 'runtime-state.json'
    $LegacyReceipt = Join-Path $Runtime 'runtime-state.json'
    if (Test-Runtime $Final) {
        $InstalledDigest = $LegacyDigest
        if (Test-Path -LiteralPath $Receipt) {
            $InstalledDigest = (Get-Content -LiteralPath $Receipt -Raw | ConvertFrom-Json).sha256
        } elseif (Test-Path -LiteralPath $LegacyReceipt) {
            $InstalledDigest = (Get-Content -LiteralPath $LegacyReceipt -Raw | ConvertFrom-Json).sha256
        } else {
            @{ sha256 = $InstalledDigest } | ConvertTo-Json -Compress | Set-Content -LiteralPath $LegacyReceipt -Encoding Ascii
        }
        if ($InstalledDigest -eq $Spec.sha256) { return }
        $Versioned = Join-Path (Join-Path $Root 'runtime_versions') $Spec.sha256
        $Final = Join-Path $Versioned 'ComfyUI_windows_portable'
        if (Test-Runtime $Final) { return }
        $AppState = Join-Path $Root 'data\active.json'
        $Deployment = Get-Content -LiteralPath (Join-Path $PSScriptRoot 'deployment.json') -Raw | ConvertFrom-Json
        if ((Test-Path -LiteralPath $AppState) -and
                (Get-Content -LiteralPath $AppState -Raw | ConvertFrom-Json).failed -eq $Deployment.version) { return }
    }
    $Wheelhouse = Join-Path $Root 'wheelhouse'
    if ($Offline -and !(Test-Path -LiteralPath $Wheelhouse -PathType Container)) {
        throw 'Offline installation needs the wheelhouse from the Windows Offline ZIP beside the launcher.'
    }
    $Archive = Join-Path $Root $Spec.name
    Write-Host '1/4 Checking the portable ComfyUI runtime...'
    if (Test-Path -LiteralPath $Archive) {
        if (!(Test-Archive $Archive)) { throw 'The runtime beside the launcher failed SHA-256. Extract a fresh Windows Offline ZIP.' }
    } else {
        $OldArchive = Join-Path $Cache $Spec.name
        $Archive = Join-Path $Cache ($Spec.sha256 + '-' + $Spec.name)
        if (!(Test-Path -LiteralPath $Archive) -and (Test-Path -LiteralPath $OldArchive) -and (Test-Archive $OldArchive)) {
            $Archive = $OldArchive
        }
        if ((Test-Path -LiteralPath $Archive) -and !(Test-Archive $Archive)) {
            Move-Item -LiteralPath $Archive -Destination ($Archive + '.invalid-' + [Guid]::NewGuid().ToString('N'))
        }
        if (!(Test-Path -LiteralPath $Archive)) {
            if ($Offline) { throw 'Offline installation needs the verified .7z from the Windows Offline ZIP beside the launcher.' }
            $Partial = $Archive + '.part'
            if ((Test-Path -LiteralPath $Partial) -and (Get-Item -LiteralPath $Partial).Length -gt $Spec.size) {
                Move-Item -LiteralPath $Partial -Destination ($Partial + '.invalid-' + [Guid]::NewGuid().ToString('N'))
            }
            if (!(Test-Path -LiteralPath $Partial) -or (Get-Item -LiteralPath $Partial).Length -ne $Spec.size) {
                & curl.exe --fail --location --retry 3 --continue-at - --output $Partial $Spec.url
                if ($LASTEXITCODE) { throw 'Could not retrieve the locked Windows runtime.' }
            }
            if (!(Test-Archive $Partial)) {
                Move-Item -LiteralPath $Partial -Destination ($Partial + '.invalid-' + [Guid]::NewGuid().ToString('N'))
                throw 'The download failed SHA-256. Run Start.cmd again to retry with a fresh download.'
            }
            Move-Item -LiteralPath $Partial -Destination $Archive
        }
    }
    Write-Host '2/4 Extracting the runtime...'
    $Stage = Join-Path $Runtime ('stage-' + [Guid]::NewGuid().ToString('N'))
    New-Item -ItemType Directory -Path $Stage | Out-Null
    & tar.exe -xf $Archive -C $Stage
    if ($LASTEXITCODE) { throw 'Could not extract the Windows runtime.' }
    $Extracted = Join-Path $Stage 'ComfyUI_windows_portable'
    $Python = Join-Path $Extracted 'python_embeded\python.exe'
    if (!(Test-Runtime $Extracted)) { throw 'The extracted runtime is missing its embedded Python or ComfyUI entry point.' }
    $DependencyPins = @('resvg-py==0.5.0', 'opencv-python-headless==4.14.0.94', 'cryptography==49.0.0')
    Write-Host '3/4 Installing Python dependencies...'
    if (Test-Path -LiteralPath $Wheelhouse -PathType Container) {
        & $Python -s -m pip install --disable-pip-version-check --no-index --find-links $Wheelhouse @DependencyPins
    } else {
        & $Python -s -m pip install --disable-pip-version-check @DependencyPins
    }
    if ($LASTEXITCODE) { throw 'Could not install the pinned node dependencies.' }
    if ($Versioned) {
        $VersionedParent = Split-Path -Parent $Versioned
        New-Item -ItemType Directory -Force -Path $VersionedParent | Out-Null
        $PublishLock = $null
        try {
            $PublishLock = [IO.File]::Open((Join-Path $Cache 'runtime-publish.lock'), [IO.FileMode]::OpenOrCreate, [IO.FileAccess]::ReadWrite, [IO.FileShare]::None)
            if (!(Test-Runtime $Final)) {
                if (Test-Path -LiteralPath $Versioned) {
                    Move-Item -LiteralPath $Versioned -Destination ($Versioned + '.invalid-' + [Guid]::NewGuid().ToString('N'))
                }
                [IO.Directory]::Move($Stage, $Versioned)
                $Stage = $null
            }
        } catch {
            if (!(Test-Runtime $Final)) { throw }
        } finally {
            if ($PublishLock) { $PublishLock.Dispose() }
        }
    } else {
        @{ sha256 = $Spec.sha256 } | ConvertTo-Json -Compress | Set-Content -LiteralPath (Join-Path $Extracted 'runtime-state.json') -Encoding Ascii
        if (Test-Path -LiteralPath $Final) {
            $Quarantine = $Final + '.invalid-' + [Guid]::NewGuid().ToString('N')
            Move-Item -LiteralPath $Final -Destination $Quarantine
        }
        [IO.Directory]::Move($Extracted, $Final)
    }
    Write-Host '4/4 Runtime ready. Starting ComfyUI...'
} catch {
    [Console]::Error.WriteLine('Unlimited-SVG: ' + $_.Exception.Message)
    exit 1
} finally {
    if ($Stage -and (Test-Path -LiteralPath $Stage -PathType Container)) {
        $FullStage = (Resolve-Path -LiteralPath $Stage).ProviderPath
        $FullRuntime = (Resolve-Path -LiteralPath $Runtime).ProviderPath
        if ((Split-Path -Parent $FullStage) -eq $FullRuntime -and (Split-Path -Leaf $FullStage) -match '^stage-[a-f0-9]{32}$') {
            Remove-Item -LiteralPath $FullStage -Recurse -Force -ErrorAction SilentlyContinue
        }
    }
    if ($InstallLock) { $InstallLock.Dispose() }
}
