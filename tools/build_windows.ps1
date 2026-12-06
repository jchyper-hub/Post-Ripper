param(
    [string]$Python = 'py'
)

$ErrorActionPreference = 'Stop'
$PSNativeCommandUseErrorActionPreference = $true
$project = (Resolve-Path -LiteralPath (Join-Path $PSScriptRoot '..')).Path
Push-Location -LiteralPath $project
try {
    $pythonArgs = @()
    if ($Python -eq 'py') { $pythonArgs = @('-3.12') }
    $runtimeDistrust = & $Python @pythonArgs -B -c "import ssl; from pathlib import Path; print(Path(ssl.__file__).with_name('codex-rejected-cas.pem'))"
    if ($LASTEXITCODE) { throw 'Could not locate the Python TLS runtime files.' }
    $extra = @()
    if (Test-Path -LiteralPath $runtimeDistrust -PathType Leaf) {
        $extra = @('--add-data', "${runtimeDistrust}:.")
    }
    $frontend = Join-Path $project 'frontend'
    $release = 'post-ripper'
    & $Python @pythonArgs -B -m PyInstaller --noconfirm --onedir --windowed `
        --name 'Post Ripper' --distpath "output/$release" --workpath "build/$release" `
        --specpath "build/$release" --add-data "${frontend}:frontend" @extra 'app.py'
    if ($LASTEXITCODE) { throw 'Post Ripper packaging failed.' }
}
finally { Pop-Location }
