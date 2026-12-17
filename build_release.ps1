$ErrorActionPreference = 'Stop'
$root = Split-Path -Parent $MyInvocation.MyCommand.Path
Set-Location $root

if (Test-Path 'build') { Remove-Item 'build' -Recurse -Force }
if (Test-Path 'dist') { Remove-Item 'dist' -Recurse -Force }

$venvPy = Join-Path $root '.venv\Scripts\python.exe'
$py = if (Test-Path $venvPy) { $venvPy } else { 'python' }

Write-Host "Building WonderScreen.exe with $py..."
& $py -m PyInstaller --noconfirm WonderScreen.spec
if ($LASTEXITCODE -ne 0) { throw "PyInstaller failed with code $LASTEXITCODE" }

$isccCandidates = @(
    "$env:LOCALAPPDATA\Programs\Inno Setup 6\ISCC.exe",
    'C:\Program Files (x86)\Inno Setup 6\ISCC.exe',
    'C:\Program Files\Inno Setup 6\ISCC.exe'
)
$isccCmd = Get-Command iscc -ErrorAction SilentlyContinue
if ($isccCmd) { $isccCandidates = @($isccCmd.Source) + $isccCandidates }
$iscc = $isccCandidates | Where-Object { Test-Path $_ } | Select-Object -First 1
if (-not $iscc) { throw "Inno Setup 6 (ISCC.exe) not found" }

Write-Host "Building WonderScreen-Setup.exe with $iscc..."
& $iscc installer.iss
if ($LASTEXITCODE -ne 0) { throw "ISCC failed with code $LASTEXITCODE" }

$flagPath = Join-Path $root 'dist\WonderScreen\portable.flag'
'portable' | Out-File -FilePath $flagPath -Encoding ascii
Compress-Archive -Path 'dist\WonderScreen' -DestinationPath 'dist\WonderScreen-Portable.zip' -Force
Remove-Item $flagPath -Force

Get-ChildItem 'dist' | Select-Object Name, Length | Format-Table -AutoSize
