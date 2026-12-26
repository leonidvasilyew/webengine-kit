param(
    [string]$ClaudeHome = (Join-Path $HOME ".claude"),
    [string]$CodexHome = $(if ($env:CODEX_HOME) { $env:CODEX_HOME } else { Join-Path $HOME ".codex" }),
    [switch]$TestBrowser,
    [switch]$SkipSkills
)

$ErrorActionPreference = "Stop"
$scripts = Join-Path $PSScriptRoot ".venv\Scripts"
$python = Join-Path $scripts "python.exe"
if (-not (Test-Path -LiteralPath $python)) {
    py -3 -m venv (Join-Path $PSScriptRoot ".venv")
    if ($LASTEXITCODE) { throw "Cannot create virtual environment. Check py -3 --version." }
}
& $python -m pip install --disable-pip-version-check $PSScriptRoot
if ($LASTEXITCODE) { throw "Installation failed." }
$env:Path = "$scripts;$env:Path"
& (Join-Path $scripts "webengine.exe") doctor
if ($LASTEXITCODE) { throw "Check Chrome and Python dependencies above." }

if (-not $SkipSkills) {
    foreach ($root in @($ClaudeHome, $CodexHome)) {
        $folder = Join-Path $root "skills"
        New-Item -ItemType Directory -Force -Path $folder | Out-Null
        foreach ($skill in Get-ChildItem -Directory -LiteralPath (Join-Path $PSScriptRoot "skills")) {
            $link = Join-Path $folder $skill.Name
            if (Test-Path -LiteralPath $link) {
                if ((Get-Item -LiteralPath $link).Target -notcontains $skill.FullName) {
                    Write-Warning "Already exists, skipped: $link"
                }
                continue
            }
            New-Item -ItemType Junction -Path $link -Target $skill.FullName | Out-Null
            Write-Host "Linked $link"
        }
    }
}
$cli = Join-Path $scripts "webengine.exe"
if ($TestBrowser) {
    & $cli farm visit example.com https://example.com/
    if ($LASTEXITCODE) { throw "Browser check failed." }
}
Write-Host "Ready. Run from any directory: & '$cli' farm visit example.com https://example.com/"
