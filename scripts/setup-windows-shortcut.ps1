param(
    [switch]$Desktop,
    [switch]$Legacy,
    [switch]$SkipDependencies
)

$ErrorActionPreference = "Stop"

if ($PSVersionTable.PSVersion.Major -lt 5) {
    throw "PowerShell 5 or newer is required."
}

# Packet 25: the default shortcut launches the full-stack web application
# (`-m tekken_vod_helper`, the same app `tvh` runs). `-Legacy` keeps a
# one-command rollback for the transition release by pointing the shortcut at
# the legacy Tkinter shell (`-m tekken_vod_helper desktop-legacy`).
# requirements.txt still resolves to the same set it always did (headless
# backend + legacy Tk/VLC shell), so neither mode can start missing its
# dependencies during the transition.
#
# The default mode also gets the console interpreter and a built UI, or it
# fails visibly instead of silently doing nothing: a clone carries no
# frontend\dist, and under pythonw the web app's one-line startup errors and
# its signed-in address are invisible (stdout/stderr are None) and Ctrl+C
# cannot reach the server.
$RepoRoot = (Resolve-Path (Join-Path $PSScriptRoot "..")).Path
$VenvDir = Join-Path $RepoRoot ".venv"
$VenvPython = Join-Path $VenvDir "Scripts\python.exe"
$VenvPythonw = Join-Path $VenvDir "Scripts\pythonw.exe"
$Requirements = Join-Path $RepoRoot "requirements.txt"
$FrontendDist = Join-Path $RepoRoot "frontend\dist\index.html"
$OfflineNpmRun = Join-Path $RepoRoot "frontend\.offline-npm\run.py"
$IconPath = Join-Path $RepoRoot "tekken_vod_helper\kwtekken-icon.ico"
$ShortcutName = "Tekken VOD Helper.lnk"

if (-not (Test-Path -LiteralPath $VenvPython)) {
    Write-Host "Creating virtual environment..."
    python -m venv $VenvDir
}

if (-not $SkipDependencies) {
    Write-Host "Installing Python dependencies..."
    & $VenvPython -m pip install -r $Requirements
}

function Build-FrontendUi {
    if (Test-Path -LiteralPath $FrontendDist) {
        return
    }
    Write-Host "Built web UI not found; building the frontend (this needs Node.js)..."
    if (Test-Path -LiteralPath $OfflineNpmRun) {
        & $VenvPython $OfflineNpmRun ci
        if ($LASTEXITCODE -ne 0) {
            throw "the frontend dependency install failed (exit $LASTEXITCODE)."
        }
        & $VenvPython $OfflineNpmRun run build
        if ($LASTEXITCODE -ne 0) {
            throw "the frontend build failed (exit $LASTEXITCODE)."
        }
    } else {
        $Npm = Get-Command npm -ErrorAction SilentlyContinue
        if (-not $Npm) {
            throw "neither frontend\.offline-npm\run.py nor npm is available to build the UI."
        }
        Push-Location (Join-Path $RepoRoot "frontend")
        try {
            npm ci
            if ($LASTEXITCODE -ne 0) {
                throw "npm ci failed (exit $LASTEXITCODE)."
            }
            npm run build
            if ($LASTEXITCODE -ne 0) {
                throw "npm run build failed (exit $LASTEXITCODE)."
            }
        }
        finally {
            Pop-Location
        }
    }
    if (-not (Test-Path -LiteralPath $FrontendDist)) {
        throw "the build finished but frontend\dist\index.html is still missing."
    }
    Write-Host "Frontend build complete."
}

if (-not $Legacy) {
    # The default shortcut launches the web app, which serves the built UI;
    # without frontend\dist it exits 2 before it can do anything, so a clone
    # gets the build here, and a build that cannot complete refuses the
    # shortcut instead of leaving an operator with a Start Menu entry that
    # silently does nothing.
    try {
        Build-FrontendUi
    } catch {
        Write-Host ""
        Write-Host "The default shortcut launches the web app, which serves the built UI in frontend\dist."
        Write-Host "The frontend build did not complete: $_"
        Write-Host "Install Node.js, fix the build and run this script again, or choose one of:"
        Write-Host "  .\scripts\setup-windows-shortcut.ps1 -Legacy    (the legacy desktop shortcut)"
        Write-Host "  docs\install.md                                (the release wheel carries the built UI)"
        throw
    }
}

if ($Legacy -and (Test-Path -LiteralPath $VenvPythonw)) {
    # The Tkinter shell is windowless by nature; it needs no console.
    $TargetPath = $VenvPythonw
} else {
    # The web app prints its signed-in address to the console and stops on
    # Ctrl+C. Under pythonw stdout and stderr are None, so the operator would
    # see neither the one-line startup errors nor the sign-in address, and
    # could not stop the server: the web mode gets the console interpreter.
    $TargetPath = $VenvPython
}

if (-not (Test-Path -LiteralPath $TargetPath)) {
    throw "Could not find Python in the virtual environment: $TargetPath"
}

if (-not (Test-Path -LiteralPath $IconPath)) {
    throw "Could not find shortcut icon: $IconPath"
}

function Join-OptionalPath {
    param(
        [string]$BasePath,
        [string]$ChildPath
    )

    if ([string]::IsNullOrWhiteSpace($BasePath)) {
        return $null
    }
    return Join-Path $BasePath $ChildPath
}

function Get-ShellFolderPath {
    param(
        [Parameter(Mandatory = $true)]
        [string]$Name,

        [Parameter(Mandatory = $true)]
        [string]$DotNetName,

        [Parameter(Mandatory = $true)]
        [string[]]$FallbackPaths
    )

    $Candidates = @()
    $Shell = New-Object -ComObject WScript.Shell
    $Candidates += $Shell.SpecialFolders.Item($Name)
    $Candidates += [Environment]::GetFolderPath($DotNetName)
    $Candidates += $FallbackPaths

    foreach ($FolderPath in $Candidates) {
        if (-not [string]::IsNullOrWhiteSpace($FolderPath)) {
            return $FolderPath
        }
    }

    throw "Windows did not return a path for the $Name folder."
}

function New-AppShortcut {
    param(
        [Parameter(Mandatory = $true)]
        [string]$Path
    )

    if ($Legacy) {
        $ShortcutArguments = "-m tekken_vod_helper desktop-legacy"
        $ShortcutDescription = "Launch the legacy Tekken VOD Helper desktop app (transitional rollback for the web app)."
    }
    else {
        $ShortcutArguments = "-m tekken_vod_helper"
        $ShortcutDescription = "Launch Tekken VOD Helper from this clone."
    }

    $Shell = New-Object -ComObject WScript.Shell
    $Shortcut = $Shell.CreateShortcut($Path)
    $Shortcut.TargetPath = $TargetPath
    $Shortcut.Arguments = $ShortcutArguments
    $Shortcut.WorkingDirectory = $RepoRoot
    $Shortcut.IconLocation = "$IconPath,0"
    $Shortcut.Description = $ShortcutDescription
    $Shortcut.Save()
}

$ProgramsDir = Get-ShellFolderPath `
    -Name "Programs" `
    -DotNetName "Programs" `
    -FallbackPaths @(
        (Join-OptionalPath $env:APPDATA "Microsoft\Windows\Start Menu\Programs"),
        (Join-OptionalPath $env:USERPROFILE "AppData\Roaming\Microsoft\Windows\Start Menu\Programs")
    )
$StartMenuDir = Join-Path $ProgramsDir "KWTekken"
New-Item -ItemType Directory -Force -Path $StartMenuDir | Out-Null
$StartMenuShortcut = Join-Path $StartMenuDir $ShortcutName
New-AppShortcut -Path $StartMenuShortcut
Write-Host "Start Menu shortcut: $StartMenuShortcut"

if ($Desktop) {
    $DesktopDir = Get-ShellFolderPath `
        -Name "Desktop" `
        -DotNetName "Desktop" `
        -FallbackPaths @(
            (Join-OptionalPath $env:USERPROFILE "Desktop"),
            (Join-OptionalPath $env:OneDrive "Desktop")
        )
    $DesktopShortcut = Join-Path $DesktopDir $ShortcutName
    New-AppShortcut -Path $DesktopShortcut
    Write-Host "Desktop shortcut: $DesktopShortcut"
}

if ($Legacy) {
    Write-Host "Done. The shortcut launches the legacy desktop app (desktop-legacy rollback)."
} else {
    Write-Host "Done. Launch Tekken VOD Helper from the Start Menu."
    Write-Host "Its console window shows the signed-in address; Ctrl+C there stops the server."
}
