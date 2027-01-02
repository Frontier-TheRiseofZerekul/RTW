$ErrorActionPreference = 'Stop'
$probeRoot = Split-Path -Parent $PSScriptRoot
$probeOutput = Join-Path $probeRoot '.tmp/window-capture'
$vswhere = 'C:/Program Files (x86)/Microsoft Visual Studio/Installer/vswhere.exe'
if (-not (Test-Path -LiteralPath $vswhere)) {
    throw 'Microsoft Visual Studio Build Tools and Windows SDK are required.'
}
$installation = & $vswhere -latest -products '*' -requires Microsoft.VisualStudio.Component.VC.Tools.x86.x64 -property installationPath
if (-not $installation) {
    throw 'The Microsoft x64 C++ compiler was not found.'
}
$developerShell = Join-Path $installation 'Common7/Tools/Launch-VsDevShell.ps1'
& $developerShell -SkipAutomaticLocation -Arch amd64 -HostArch amd64
New-Item -ItemType Directory -Path $probeOutput -Force | Out-Null
Push-Location -LiteralPath $probeOutput
try {
    $source = Join-Path $PSScriptRoot 'window_capture.cpp'
    & cl.exe /nologo /std:c++20 /EHsc /W4 /O2 /MT /DUNICODE /D_UNICODE $source /Fe:window_capture.exe /link d3d11.lib dwmapi.lib windowsapp.lib user32.lib
    if ($LASTEXITCODE -ne 0) {
        throw "Windows Graphics Capture helper build failed with exit code $LASTEXITCODE."
    }
}
finally {
    Pop-Location
}
Write-Output (Join-Path $probeOutput 'window_capture.exe')
