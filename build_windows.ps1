$ErrorActionPreference = 'Stop'
Set-Location $PSScriptRoot
function Check-Exit { if ($LASTEXITCODE -ne 0) { throw "Command exited with $LASTEXITCODE" } }
if (-not (Test-Path '.venv-win/Scripts/python.exe')) {
    python -c "import sys,struct; assert sys.platform=='win32' and sys.version_info[:2]==(3,12) and struct.calcsize('P')==8"
    Check-Exit
    python -m venv .venv-win
    Check-Exit
}
$python = '.venv-win/Scripts/python.exe'
& $python -m pip install -r requirements-windows.txt
Check-Exit
$env:PYTHONPATH = (Resolve-Path src).Path
& $python -m pytest -q
Check-Exit
& $python -m PyInstaller --clean --noconfirm TelegramExporter.spec
Check-Exit
$exe = (Resolve-Path 'dist/TelegramExporter.exe').Path
# Start the windowed EXE as an end user, with only Windows on the executable search path.
$originalPath = $env:PATH
try {
    $env:PATH = "$env:SystemRoot\System32;$env:SystemRoot"
    Remove-Item Env:PYTHONPATH -ErrorAction SilentlyContinue
    $smoke = Start-Process $exe -ArgumentList '--smoke-test' -PassThru
    if (-not $smoke.WaitForExit(90000)) { $smoke.Kill(); throw 'GUI smoke test timed out' }
    if ($smoke.ExitCode -ne 0) { throw "GUI smoke test exited with $($smoke.ExitCode)" }
} finally { $env:PATH = $originalPath }
$hash = (Get-FileHash $exe -Algorithm SHA256).Hash.ToLowerInvariant()
[IO.File]::WriteAllText("$exe.sha256", "$hash  TelegramExporter.exe`n", [Text.Encoding]::ASCII)
Write-Output "SHA-256 $hash"
