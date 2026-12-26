param([string]$Python = "python")
$ErrorActionPreference = "Stop"
Push-Location $PSScriptRoot
try {
    & $Python -B -c "from pypdf import PdfReader"
    if ($LASTEXITCODE) { throw "Install requirements-desktop.txt before packaging." }
    $extra = @()
    $cert = & $Python -B -c "import ssl; from pathlib import Path; print(Path(ssl.__file__).with_name('codex-rejected-cas.pem'))"
    if (Test-Path -LiteralPath $cert) { $extra = @("--add-data", "${cert}:.") }
    & $Python -B -m PyInstaller --noconfirm --onefile --windowed --icon "$PSScriptRoot\frontend\post-ripper.ico" --version-file "$PSScriptRoot\version.txt" --name "Post Ripper 1.2.31" --distpath output --workpath build --specpath build --add-data "$PSScriptRoot\frontend:frontend" @extra app.py
    if ($LASTEXITCODE) { throw "Build failed." }
} finally { Pop-Location }
