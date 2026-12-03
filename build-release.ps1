# -FastNsis: installer without compression. Default is ON (Fast NSIS). Pass -Compress for compressed distribution.
# -Compress: enable NSIS compression for smaller release distribution size (slower build).
# -HotSync: sync Python backend + chat UI directly into the live install in seconds (skip Nuitka and NSIS).
# -BuildExe: with -HotSync, also rebuild atlas-desktop.exe incrementally (Vite + Cargo) and copy it over.
# -Launch: with -HotSync, launch Atlas Chat after syncing.
# -NoCoreCache: force Nuitka to recompile every core module instead of reusing build-tools/nuitka-cache.
# -Update <branch>: first take that GitHub branch with get_update.py (its checks, never a branch switch), then build.
# -Help: print when to use each flag (-HotSync, -BuildExe, -FastNsis, -Compress, -Update) and exit.
# CmdletBinding: a wrong option name (for example -FastNsi) stops the build instead of being ignored.
[CmdletBinding()]
param([string]$TargetRoot, [switch]$CloseApp, [switch]$SkipAppCheck, [switch]$FastNsis, [switch]$Compress, [string]$Update, [switch]$HotSync, [switch]$BuildExe, [switch]$Launch, [switch]$NoCoreCache, [switch]$AllowDirty, [switch]$Help)
$ErrorActionPreference = "Stop"

function Show-AtlasBuildGuide {
    Write-Host "`n===== ATLAS BUILD & ROLLOUT GUIDE =====" -ForegroundColor Cyan
    Write-Host "  1) Python backend / chat UI only (seconds, no rebuild):" -ForegroundColor Green
    Write-Host "       .\build-release.ps1 -HotSync -CloseApp -Launch"
    Write-Host "  2) React frame / tabs / Rust changed (fast local update):" -ForegroundColor Green
    Write-Host "       .\build-release.ps1 -HotSync -BuildExe -CloseApp -Launch"
    Write-Host "  3) Full Fast-NSIS installer (default; -FastNsis is already ON):" -ForegroundColor Green
    Write-Host "       .\build-release.ps1 -CloseApp"
    Write-Host "  4) Smaller compressed release installer (slower NSIS):" -ForegroundColor Green
    Write-Host "       .\build-release.ps1 -Compress -CloseApp"
    Write-Host "  Tip: Add -Update <branch> to any command above to pull from GitHub first." -ForegroundColor DarkGray
    Write-Host "       Uncommitted changes block every mode; commit/merge first, or add -AllowDirty on purpose." -ForegroundColor DarkGray
    Write-Host "       Run 'python get_update.py <branch>' to see which mode your changes need." -ForegroundColor DarkGray
}

if ($Help) {
    Show-AtlasBuildGuide
    return
}

if (-not $PSBoundParameters.ContainsKey('FastNsis')) {
    $FastNsis = -not $Compress
}
if ($Compress) {
    $FastNsis = $false
}
if ($HotSync) {
    $ModeLabel = if ($BuildExe) { "HotSync + BuildExe (live sync + incremental Vite/Cargo exe)" } else { "HotSync (live Python/chat UI sync only — pass -BuildExe if React/Rust changed)" }
} elseif ($Compress) {
    $ModeLabel = "Full Release Installer (compressed NSIS)"
} else {
    $ModeLabel = "Full Fast-NSIS Installer (uncompressed NSIS — default)"
}
Write-Host ("Build mode:     {0}  (run .\build-release.ps1 -Help for flag guide)" -f $ModeLabel) -ForegroundColor Cyan
if ($Update) {
    & python (Join-Path $PSScriptRoot "get_update.py") $Update
    if ($LASTEXITCODE -ne 0) { throw "get_update.py stopped (see above). Nothing was built." }
}
if ($HotSync) {
    $syncScript = Join-Path $PSScriptRoot "sync-live.ps1"
    & $syncScript -CloseApp:$CloseApp -SkipAppCheck:$SkipAppCheck -BuildExe:$BuildExe -Launch:$Launch -AllowDirty:$AllowDirty
    if ($LASTEXITCODE -ne 0) { throw "sync-live.ps1 failed with exit code $LASTEXITCODE." }
    return
}
# Dirty-tree guard: the installer packages the working tree, so uncommitted (unmerged) edits would ship.
# Build from a clean checkout of the merged branch, or pass -AllowDirty on purpose.
if ((Get-Command git -ErrorAction SilentlyContinue)) {
    $DirtyFiles = @(& git -C $PSScriptRoot status --porcelain --untracked-files=all -- "atlas-rust-desktop" 2>$null | Where-Object { $_ -and $_.Trim() })
    if ($LASTEXITCODE -eq 0 -and $DirtyFiles.Count -gt 0) {
        Write-Host "`nUNCOMMITTED CHANGES under atlas-rust-desktop ($($DirtyFiles.Count) file(s)):" -ForegroundColor Yellow
        $DirtyFiles | Select-Object -First 20 | ForEach-Object { Write-Host "  $_" -ForegroundColor Yellow }
        if (-not $AllowDirty) {
            throw "Refusing to build an installer from uncommitted changes. Merge them first, build from a clean checkout of the merged branch, or pass -AllowDirty."
        }
        Write-Host "-AllowDirty given: building with them anyway." -ForegroundColor Yellow
    }
}
$BuildTimer = [System.Diagnostics.Stopwatch]::StartNew()
$BuildStarted = Get-Date
Write-Host ("Build started:  {0:yyyy-MM-dd HH:mm:ss}" -f $BuildStarted) -ForegroundColor Cyan

# Live step board and window-title timer (display only; see build-progress.ps1).
try {
    $ProgressHelper = Join-Path $PSScriptRoot "build-progress.ps1"
    if (Test-Path -LiteralPath $ProgressHelper) { . $ProgressHelper }
}
catch { }
if (!(Get-Command Set-AtlasStep -ErrorAction SilentlyContinue)) {
    function Start-AtlasProgress { }
    function Set-AtlasStep { param([int]$Number) }
    function Complete-AtlasProgress { }
    function Stop-AtlasProgress { }
}
Start-AtlasProgress

# Building while Atlas runs can slow or stall the build (CPU, RAM, VRAM, antivirus scans) and a running
# target\release exe cannot be replaced. Installing over a running app can leave a half-replaced install.
# This check ends Atlas (politely first) and any llama-swap / llama-server it left behind.
# Use -CloseApp to skip the question, or -SkipAppCheck to bypass the check.

# The llama-swap / llama-server processes this check may stop. The Atlas web app (a separate program) starts
# its own llama-server on port 8083 with "--alias atlas-web" on its command line. That one is left alone. So is a llama-server whose command
# line Windows does not give: it may be that one.
# The same test is in sync-live.ps1 and in mcp_chat.py (_OTHER_APP_PATTERN).
function Get-AtlasModelProcesses {
    @(Get-CimInstance Win32_Process -Filter "Name='llama-swap.exe' OR Name='llama-server.exe'" -ErrorAction Stop |
        Where-Object { $_.Name -eq 'llama-swap.exe' -or ($_.CommandLine -and $_.CommandLine -cnotmatch '^(?:[^\x22]|\x22[^\x22]*\x22)*?\s--alias\s+(?:atlas-web|\x22atlas-web\x22)(?!\S)') })
}

function Assert-AtlasClosed {
    if ($SkipAppCheck) {
        Write-Host "`n===== CHECK RUNNING ATLAS (skipped by -SkipAppCheck) =====" -ForegroundColor Yellow
        return
    }
    Write-Host "`n===== CHECK RUNNING ATLAS =====" -ForegroundColor Cyan
    $appNames = @("atlas-desktop")
    $apps = @(Get-Process -Name $appNames -ErrorAction SilentlyContinue)
    $models = @(Get-AtlasModelProcesses)
    if (($apps.Count -eq 0) -and ($models.Count -eq 0)) {
        Write-Host "Atlas is not running. Safe to build." -ForegroundColor Green
        return
    }
    foreach ($proc in $apps) {
        Write-Host ("  running: {0} (PID {1})" -f $proc.ProcessName, $proc.Id) -ForegroundColor Yellow
    }
    foreach ($proc in $models) {
        Write-Host ("  running: {0} (PID {1})" -f $proc.Name, $proc.ProcessId) -ForegroundColor Yellow
    }
    if (-not $CloseApp) {
        $answer = Read-Host "Close these now so the build runs safely? [Y/n]"
        if ($answer -match '^(n|no)$') {
            throw "Build cancelled. Close Atlas Chat first, or run .\build-release.ps1 -CloseApp."
        }
    }
    foreach ($proc in $apps) {
        try { [void]$proc.CloseMainWindow() } catch { }
    }
    $deadline = (Get-Date).AddSeconds(25)
    while (((Get-Date) -lt $deadline) -and (@(Get-Process -Name $appNames -ErrorAction SilentlyContinue).Count -gt 0)) {
        Start-Sleep -Milliseconds 500
    }
    $still = @(Get-Process -Name $appNames -ErrorAction SilentlyContinue)
    if ($still.Count -gt 0) {
        Write-Host "Atlas did not close by itself. Ending it." -ForegroundColor Yellow
        $still | Stop-Process -Force -ErrorAction SilentlyContinue
        Start-Sleep -Seconds 2
    }
    Start-Sleep -Seconds 2
    $left = @(Get-AtlasModelProcesses)
    if ($left.Count -gt 0) {
        Write-Host "Stopping leftover llama-swap / llama-server processes." -ForegroundColor Yellow
        # By process id, never by name: by name also stops the model server of the Atlas web app.
        foreach ($proc in $left) { Stop-Process -Id $proc.ProcessId -Force -ErrorAction SilentlyContinue }
        Start-Sleep -Seconds 1
    }
    if (@(Get-Process -Name $appNames -ErrorAction SilentlyContinue).Count -gt 0) {
        throw "Atlas is still running and could not be closed. Close it manually, then run the build again."
    }
    Write-Host "Atlas is closed. Continuing." -ForegroundColor Green
}


$Root = if ($PSScriptRoot) { $PSScriptRoot } else { (Get-Location).Path }
$Desktop = Join-Path $Root "atlas-rust-desktop"
$Tauri = Join-Path $Desktop "src-tauri"
$Target = if ([string]::IsNullOrWhiteSpace($TargetRoot)) {
    Join-Path $Tauri "target"
} else {
    [System.IO.Path]::GetFullPath($TargetRoot)
}
if (!$Target.StartsWith($Tauri + [System.IO.Path]::DirectorySeparatorChar, [System.StringComparison]::OrdinalIgnoreCase)) {
    throw "TargetRoot must remain inside the Tauri source folder: $Target"
}
$Release = Join-Path $Target "release"
$Exe = Join-Path $Release "atlas-desktop.exe"
$Bundle = Join-Path $Release "bundle"
$Nsis = Join-Path $Bundle "nsis"
$Audit = Join-Path $Root ".atlas-patch-audit"

function Get-TreeManifest {
    param([string]$Path)

    if (!(Test-Path -LiteralPath $Path -PathType Container)) {
        throw "Directory missing for manifest: $Path"
    }

    $Base = (Get-Item -LiteralPath $Path).FullName.TrimEnd('\')
    $Files = @(Get-ChildItem -LiteralPath $Base -File -Recurse)

    $Entries = @(
        foreach ($File in $Files) {
            $Relative = $File.FullName.Substring($Base.Length).TrimStart('\')
            $Hash = (Get-FileHash -LiteralPath $File.FullName -Algorithm SHA256).Hash
            "$Relative|$Hash"
        }
    )

    return ,@($Entries | Sort-Object)
}

function Assert-TreeManifest {
    param(
        [string[]]$Expected,
        [string[]]$Actual,
        [string]$Description
    )

    $Differences = @(Compare-Object $Expected $Actual)
    if ($Differences.Count -gt 0) {
        throw "$Description manifest mismatch."
    }
}

$RolledBack = $false
function Invoke-Rollback {
    $script:RolledBack = $true
    if (!$BackupComplete) {
        Write-Host "Backup phase did not complete. No release outputs were isolated; original outputs were left in place." -ForegroundColor Yellow
        return
    }
    try {
        if ($ExeIsolated) {
            if (Test-Path -LiteralPath $Exe -PathType Leaf) {
                Move-Item -LiteralPath $Exe -Destination (Join-Path $BackupRoot "failed-executable")
            }

            $ExeRestore = "$Exe.restore-$RunStamp"
            Copy-Item -LiteralPath $ExeBackup -Destination $ExeRestore

            if ((Get-FileHash $ExeRestore -Algorithm SHA256).Hash -ne $ExeManifest[0]) {
                throw "Restored executable staging hash mismatch."
            }

            Move-Item -LiteralPath $ExeRestore -Destination $Exe
        }
        elseif (!$HadExe -and $BuildStarted -and (Test-Path -LiteralPath $Exe -PathType Leaf)) {
            Move-Item -LiteralPath $Exe -Destination (Join-Path $BackupRoot "failed-executable")
        }

        if ($BundleIsolated) {
            if (Test-Path -LiteralPath $Bundle -PathType Container) {
                Move-Item -LiteralPath $Bundle -Destination (Join-Path $BackupRoot "failed-bundle")
            }

            $BundleRestore = Join-Path $Release "bundle.restore-$RunStamp"
            Copy-Item -LiteralPath $BundleBackup -Destination $BundleRestore -Recurse

            $RestoreManifest = Get-TreeManifest $BundleRestore
            Assert-TreeManifest $BundleManifest $RestoreManifest "Restored bundle"

            Move-Item -LiteralPath $BundleRestore -Destination $Bundle
        }
        elseif (!$HadBundle -and $BuildStarted -and (Test-Path -LiteralPath $Bundle -PathType Container)) {
            Move-Item -LiteralPath $Bundle -Destination (Join-Path $BackupRoot "failed-bundle")
        }

        Write-Host "Previous release outputs restored and verified." -ForegroundColor Green
    }
    catch {
        Write-Host "ROLLBACK NEEDS MANUAL ATTENTION. Backups and failed outputs have been preserved." -ForegroundColor Red
        Write-Host $_
    }
}

$PreviousLocation = Get-Location
$HadTargetVariable = Test-Path Env:CARGO_TARGET_DIR
$PreviousTarget = $env:CARGO_TARGET_DIR

$HadExe = Test-Path -LiteralPath $Exe -PathType Leaf
$HadBundle = Test-Path -LiteralPath $Bundle -PathType Container

$BackupComplete = $false
$ExeIsolated = $false
$BundleIsolated = $false
$BuildStarted = $false
$BuildVerified = $false

$BackupRoot = $null
$ExeBackup = $null
$BundleBackup = $null
$ExeManifest = @()
$BundleManifest = @()

try {
    if (!(Test-Path -LiteralPath (Join-Path $Desktop "package.json") -PathType Leaf)) {
        throw "Desktop package.json missing."
    }
    if (!(Test-Path -LiteralPath (Join-Path $Tauri "Cargo.toml") -PathType Leaf)) {
        throw "Cargo.toml missing."
    }
    # A fresh clone has no node_modules, and pulling a branch that adds npm packages leaves node_modules stale.
    $LockFile = Join-Path $Desktop "package-lock.json"
    $LockStamp = Join-Path $Desktop "node_modules\.atlas-lock.sha256"
    $NeedNpmCi = !(Test-Path -LiteralPath (Join-Path $Desktop "node_modules\.bin\tauri.cmd") -PathType Leaf)
    if (-not $NeedNpmCi -and (Test-Path -LiteralPath $LockFile -PathType Leaf)) {
        $CurHash = (Get-FileHash -LiteralPath $LockFile -Algorithm SHA256).Hash
        $PrevHash = if (Test-Path -LiteralPath $LockStamp -PathType Leaf) { (Get-Content -LiteralPath $LockStamp -Raw).Trim() } else { "" }
        if ($CurHash -ne $PrevHash) { $NeedNpmCi = $true }
    }
    if ($NeedNpmCi) {
        Write-Host "node_modules missing or package-lock.json changed: running npm ci in $Desktop"
        Push-Location $Desktop
        try {
            & npm.cmd ci
            if ($LASTEXITCODE -ne 0) { throw "npm ci failed with exit code $LASTEXITCODE." }
            if (Test-Path -LiteralPath $LockFile -PathType Leaf) {
                (Get-FileHash -LiteralPath $LockFile -Algorithm SHA256).Hash | Set-Content -LiteralPath $LockStamp -NoNewline
            }
        }
        finally { Pop-Location }
    }
    if (!(Test-Path -LiteralPath (Join-Path $Tauri "tauri.conf.json") -PathType Leaf)) {
        throw "Tauri configuration missing."
    }
    # .env is not in git, so a fresh clone or worktree has none. The build still works, but CTF sign-in is off.
    $EnvFiles = @(".env", ".env.local", ".env.production", ".env.production.local" |
        ForEach-Object { Join-Path $Desktop $_ } | Where-Object { Test-Path -LiteralPath $_ -PathType Leaf })
    $HasFirebaseKey = [bool]$env:VITE_FIREBASE_API_KEY -or
        [bool]($EnvFiles | Where-Object { Select-String -LiteralPath $_ -Pattern '^\s*VITE_FIREBASE_API_KEY\s*=\s*["'']?[^\s"''#]' -Quiet })
    if (-not $HasFirebaseKey) {
        Write-Host "WARNING: no VITE_FIREBASE_API_KEY for this build, so the CTF page will be off. Copy your atlas-rust-desktop\.env here first to keep it." -ForegroundColor Yellow
    }

    Assert-AtlasClosed
    Set-AtlasStep 1
    Write-Host "`n===== CHECK BUNDLED BACKEND =====" -ForegroundColor Cyan
    $BundledPython = Join-Path $Tauri "resources\atlas\runtime\python\python.exe"
    if (!(Test-Path -LiteralPath $BundledPython -PathType Leaf)) {
        throw "Bundled Python missing: $BundledPython. It is not stored in git; copy the runtime\python folder into resources\atlas before building."
    }
    $StrayPythonZip = Join-Path $Tauri "resources\atlas\runtime\python.zip"
    if (Test-Path -LiteralPath $StrayPythonZip -PathType Leaf) {
        $zipMb = [math]::Round((Get-Item -LiteralPath $StrayPythonZip).Length / 1MB)
        Write-Host "WARNING: $StrayPythonZip ($zipMb MB) is inside resources\atlas\runtime and will be packed into the installer." -ForegroundColor Yellow
    }
    & $BundledPython (Join-Path $Root "check-bundle.py")
    if ($LASTEXITCODE -ne 0) {
        throw "Bundled backend check failed. Nothing was built or changed."
    }
    # The private core ships compiled (Nuitka .pyd), not as readable .py. compile_core.py makes
    # src-tauri\core-staging\atlas and tauri.core.conf.json, which points Tauri at that copy.
    Write-Host "`n===== COMPILE PRIVATE CORE (Nuitka) =====" -ForegroundColor Cyan
    $coreArgs = @((Join-Path $Root "compile_core.py"))
    if ($NoCoreCache) {
        $coreArgs += "--no-cache"
    }
    if ($FastNsis) {
        Write-Host "FAST NSIS: installer compression is OFF (fast build default). Pass -Compress for smaller release installer." -ForegroundColor Cyan
        $coreArgs += "--fast-nsis"
    } else {
        Write-Host "COMPRESSED NSIS: installer compression is ON." -ForegroundColor Yellow
    }
    & $BundledPython @coreArgs
    if ($LASTEXITCODE -ne 0) {
        throw "Core compile failed. Nothing was built or changed."
    }
    $CoreConfig = Join-Path $Tauri "core-staging\tauri.core.conf.json"
    if (!(Test-Path -LiteralPath $CoreConfig -PathType Leaf)) {
        throw "Core compile did not write $CoreConfig. Nothing was built or changed."
    }

    # FAILSAFE: stamp the shipped resources with the commit this installer is built from, so
    # get_update.py can warn when an installed app is behind your branch (same as the HotSync stamp).
    $CoreAtlas = Join-Path $Tauri "core-staging\atlas"
    if (Test-Path -LiteralPath $CoreAtlas -PathType Container) {
        $StampSha    = (& git -C $PSScriptRoot rev-parse HEAD 2>$null | Select-Object -First 1)
        $StampBranch = (& git -C $PSScriptRoot rev-parse --abbrev-ref HEAD 2>$null | Select-Object -First 1)
        $StampDirty  = [bool]((& git -C $PSScriptRoot status --porcelain --untracked-files=no 2>$null) | Select-Object -First 1)
        $StampInfo = [ordered]@{
            commit   = "$StampSha".Trim()
            branch   = "$StampBranch".Trim()
            built_at = (Get-Date).ToUniversalTime().ToString("yyyy-MM-ddTHH:mm:ssZ")
            built_by = "installer"
            dirty    = $StampDirty
        }
        try {
            $StampInfo | ConvertTo-Json | Set-Content -LiteralPath (Join-Path $CoreAtlas "BUILD_INFO.json") -Encoding utf8
            $StampShort = if ($StampInfo.commit.Length -ge 8) { $StampInfo.commit.Substring(0, 8) } else { $StampInfo.commit }
            Write-Host ("Stamped BUILD_INFO.json into installer: {0} on {1}{2}" -f $StampShort, $StampInfo.branch, $(if ($StampDirty) { ' (dirty tree)' } else { '' })) -ForegroundColor DarkGray
        } catch {
            Write-Host "NOTE: could not write BUILD_INFO.json ($($_.Exception.Message))" -ForegroundColor Yellow
        }
    }

    New-Item -ItemType Directory -Path $Audit -Force | Out-Null

    $RunStamp = Get-Date -Format "yyyyMMdd-HHmmss"
    $BackupRoot = Join-Path $Audit "release-output-$RunStamp"
    New-Item -ItemType Directory -Path $BackupRoot -Force | Out-Null

    Set-AtlasStep 2
    Write-Host "`n===== BACKUP EXISTING OUTPUTS =====" -ForegroundColor Cyan

    if ($HadExe) {
        $ExeBackup = Join-Path $BackupRoot "atlas-desktop.exe.before"
        Copy-Item -LiteralPath $Exe -Destination $ExeBackup

        $ExeManifest = @((Get-FileHash $Exe -Algorithm SHA256).Hash)
        $ExeBackupManifest = @((Get-FileHash $ExeBackup -Algorithm SHA256).Hash)
        Assert-TreeManifest $ExeManifest $ExeBackupManifest "Executable backup"
    }

    if ($HadBundle) {
        $BundleBackup = Join-Path $BackupRoot "bundle.before"
        Copy-Item -LiteralPath $Bundle -Destination $BundleBackup -Recurse

        $BundleManifest = Get-TreeManifest $Bundle
        $BundleBackupManifest = Get-TreeManifest $BundleBackup
        Assert-TreeManifest $BundleManifest $BundleBackupManifest "Bundle backup"
    }

    $BackupComplete = $true
    Write-Host "All existing release backups verified." -ForegroundColor Green

    Set-AtlasStep 3
    Write-Host "`n===== ISOLATE PREVIOUS OUTPUTS =====" -ForegroundColor Cyan

    if ($HadExe) {
        $ExeOriginal = Join-Path $BackupRoot "atlas-desktop.exe.original"
        Move-Item -LiteralPath $Exe -Destination $ExeOriginal

        if ((Get-FileHash $ExeOriginal -Algorithm SHA256).Hash -ne $ExeManifest[0]) {
            throw "Isolated executable does not match its verified backup."
        }

        $ExeIsolated = $true
    }

    if ($HadBundle) {
        $BundleOriginal = Join-Path $BackupRoot "bundle.original"
        Move-Item -LiteralPath $Bundle -Destination $BundleOriginal

        $MovedManifest = Get-TreeManifest $BundleOriginal
        Assert-TreeManifest $BundleManifest $MovedManifest "Isolated bundle"

        $BundleIsolated = $true
    }

    Set-Location $Desktop
    $env:CARGO_TARGET_DIR = $Target

    Set-AtlasStep 4
    Write-Host "`n===== RELEASE BUILD =====" -ForegroundColor Cyan
    Write-Host "Cargo target: $env:CARGO_TARGET_DIR"

    # Tauri copies resources into release\atlas but never deletes old files there. Clear everything
    # except runtime\ so the readable-core check sees only this build's files without re-deleting
    # thousands of Python stdlib files every build.
    $ReleaseResources = Join-Path $Release "atlas"
    if (Test-Path -LiteralPath $ReleaseResources) {
        Get-ChildItem -LiteralPath $ReleaseResources -Force | Where-Object { $_.Name -ne "runtime" } | Remove-Item -Recurse -Force
    }
    $BuildStarted = $true
    # cargo prints progress on stderr. With "Stop", PowerShell 5.1 turns each stderr line into a
    # terminating error when output is redirected (*>). The exit code below is the real check.
    # Data folder baked into this build. local-build.json is private (never exported):
    # {"data_root": "D:\\some\\folder"}. Without it the app uses %LOCALAPPDATA%\atlas-chat\data.
    # The app uses data_root only when that folder exists on the PC that runs it.
    $LocalBuild = Join-Path $Root "local-build.json"
    $env:ATLAS_BUILD_DATA_ROOT = ""
    if (Test-Path -LiteralPath $LocalBuild) {
        $DataRoot = [string]((Get-Content -LiteralPath $LocalBuild -Raw | ConvertFrom-Json).data_root)
        if (-not [string]::IsNullOrWhiteSpace($DataRoot)) {
            $env:ATLAS_BUILD_DATA_ROOT = $DataRoot.Trim()
        }
    }
    if ($env:ATLAS_BUILD_DATA_ROOT) {
        Write-Host "Data folder for this build: $env:ATLAS_BUILD_DATA_ROOT (from local-build.json)"
        if (-not (Test-Path -LiteralPath $env:ATLAS_BUILD_DATA_ROOT)) {
            Write-Host "WARNING: that folder does not exist on this PC, so the app here uses %LOCALAPPDATA%\atlas-chat\data." -ForegroundColor Yellow
        }
    } else {
        Write-Host "Data folder for this build: %LOCALAPPDATA%\atlas-chat\data (no local-build.json)"
    }

    $ErrorActionPreference = "Continue"
    & npm run tauri -- build --bundles nsis --config $CoreConfig
    $BuildExit = $LASTEXITCODE
    $ErrorActionPreference = "Stop"
    Remove-Item Env:ATLAS_BUILD_DATA_ROOT -ErrorAction SilentlyContinue

    if ($BuildExit -ne 0) {
        throw "Tauri build failed with exit code $BuildExit."
    }

    Set-AtlasStep 5
    if (!(Test-Path -LiteralPath $Exe -PathType Leaf)) {
        throw "New release executable missing: $Exe"
    }

    if (!(Test-Path -LiteralPath $Nsis -PathType Container)) {
        throw "New NSIS output directory missing: $Nsis"
    }

    $Installers = @(Get-ChildItem -LiteralPath $Nsis -Filter "*.exe" -File)

    if ($Installers.Count -eq 0) {
        throw "No NSIS installer was generated."
    }

    & $BundledPython (Join-Path $Root "compile_core.py") --check $ReleaseResources
    if ($LASTEXITCODE -ne 0) {
        throw "The build output holds readable core .py files (listed above). Do not ship this installer."
    }

    $ExeHash = (Get-FileHash $Exe -Algorithm SHA256).Hash
    if ([string]::IsNullOrWhiteSpace($ExeHash)) {
        throw "Executable hash verification failed."
    }

    foreach ($Installer in $Installers) {
        $InstallerHash = (Get-FileHash $Installer.FullName -Algorithm SHA256).Hash
        if ([string]::IsNullOrWhiteSpace($InstallerHash)) {
            throw "Installer hash verification failed: $($Installer.FullName)"
        }
    }

    $BuildVerified = $true
    Complete-AtlasProgress

    Write-Host "`n===== RELEASE BUILD VERIFIED =====" -ForegroundColor Green
    Write-Host "Executable: $Exe"
    Write-Host "Executable SHA256: $ExeHash"

    foreach ($Installer in $Installers) {
        Write-Host "`nInstaller: $($Installer.FullName)"
        Write-Host "Size: $($Installer.Length) bytes"
        Write-Host "SHA256: $((Get-FileHash $Installer.FullName -Algorithm SHA256).Hash)"
    }

    Write-Host "`nPrevious outputs preserved at: $BackupRoot"

    # Auto-prune old release backups: keep only the 2 most recent release-output-* folders.
    # Each one is ~3.7 GB (previous exe + bundle copies) and nothing deleted them before, so they
    # piled up (42 folders, 136 GB, cleaned by hand on 2026-11-25). Strictly scoped: only
    # release-output-* DIRECTORIES directly under .atlas-patch-audit are ever considered or removed.
    # The timestamp name (yyyyMMdd-HHmmss) is fixed width, so a descending name sort is newest-first.
    # Non-fatal: pruning never fails a verified build.
    try {
        $KeepBackups = 2
        $OldBackups = @(Get-ChildItem -LiteralPath $Audit -Directory -Filter "release-output-*" -ErrorAction Stop |
            Sort-Object Name -Descending | Select-Object -Skip $KeepBackups)
        foreach ($Old in $OldBackups) {
            Write-Host "Pruning old release backup: $($Old.FullName)" -ForegroundColor DarkGray
            Remove-Item -LiteralPath $Old.FullName -Recurse -Force -ErrorAction Stop
        }
        if ($OldBackups.Count -gt 0) {
            Write-Host "Kept the $KeepBackups most recent release-output backups; removed $($OldBackups.Count) older." -ForegroundColor Green
        }
    }
    catch {
        Write-Host "Could not prune old release backups (non-fatal): $($_.Exception.Message)" -ForegroundColor Yellow
    }
}
catch {
    $BuildError = $_
    Write-Host "`nBUILD FAILED. CHECKING SAFE RESTORATION." -ForegroundColor Red
    Invoke-Rollback

    throw $BuildError
}
finally {
    Stop-AtlasProgress
    if (!$BuildVerified -and !$RolledBack -and ($BuildStarted -or $ExeIsolated -or $BundleIsolated)) {
        Write-Host "`nBuild interrupted. CHECKING SAFE RESTORATION." -ForegroundColor Yellow
        Invoke-Rollback
    }
    if ($HadTargetVariable) {
        $env:CARGO_TARGET_DIR = $PreviousTarget
    }
    else {
        Remove-Item Env:CARGO_TARGET_DIR -ErrorAction SilentlyContinue
    }

    Set-Location $PreviousLocation
}

if (!$BuildVerified) {
    throw "Release build did not reach verified completion."
}

Write-Host "`nATLAS RELEASE BUILD VERIFIED. NOTHING WAS INSTALLED." -ForegroundColor Green
Write-Host ("Build started:   {0:yyyy-MM-dd HH:mm:ss}" -f $BuildStarted) -ForegroundColor Green
Write-Host ("Build finished:  {0:yyyy-MM-dd HH:mm:ss}" -f (Get-Date)) -ForegroundColor Green
Write-Host ("Total build time: {0:mm\:ss} (minutes:seconds)" -f $BuildTimer.Elapsed) -ForegroundColor Green

# Build restore point: tag this commit (local tag, never pushed) so you can roll the SOURCE
# back to the last build that worked, then rebuild. The previous installer is also kept (below).
try {
    # Read all output before $LASTEXITCODE: piping into Select-Object -First 1 can leave it at -1.
    $HeadLines = @(& git -C $PSScriptRoot rev-parse HEAD 2>$null)
    $Head = if ($HeadLines.Count -gt 0) { $HeadLines[0] } else { $null }
    if ($LASTEXITCODE -eq 0 -and $Head) {
        $Head = "$Head".Trim()
        $HeadShort = $Head.Substring(0, 7)
        $Dirty = [bool]((& git -C $PSScriptRoot status --porcelain 2>$null) -join "")
        # Newest existing build tag BEFORE we add this one = the build to roll back to.
        $PrevBuildTag = (& git -C $PSScriptRoot for-each-ref --sort=-creatordate --format="%(refname:short)" "refs/tags/build/*" 2>$null | Select-Object -First 1)
        $BuildTag = "build/$RunStamp-$HeadShort"
        Write-Host "`n===== BUILD RESTORE POINT =====" -ForegroundColor Cyan
        if ($Dirty) {
            Write-Host "Working tree is dirty (-AllowDirty build); no tag created. Commit for a clean restore point." -ForegroundColor Yellow
        } else {
            & git -C $PSScriptRoot tag $BuildTag $Head 2>$null | Out-Null
            Write-Host "Tagged this build (local tag, not pushed):  $BuildTag  ->  $HeadShort"
        }
        if ($PrevBuildTag) {
            Write-Host "Previous build is tagged $PrevBuildTag. To roll back, ask your coding assistant to rebuild from that tag." -ForegroundColor DarkGray
        } else {
            Write-Host "First build tag recorded; the next build gives you a point to roll back to." -ForegroundColor DarkGray
        }
        Write-Host "Or reinstall the previous installer kept in:  $BackupRoot" -ForegroundColor DarkGray
    }
} catch {
    Write-Host "NOTE: could not create build restore point ($($_.Exception.Message))" -ForegroundColor Yellow
}

# Installed-app check: a verified build is not proof the live app matches it (2026-12-02: a build
# hashed EA822CE2... but the installed exe was still B4335D0A..., an older build, because the
# installer had never actually been run). Compare the real install location
# (install-dir.nsh's ATLAS_DEFAULT_INSTALL_DIR) against this build's hash automatically, so
# "verified" never gets mistaken for "installed" again.
$LiveInstallDir = Join-Path $env:LOCALAPPDATA "atlas-chat\app"
$InstalledExe = Join-Path $LiveInstallDir "atlas-desktop.exe"
Write-Host "`n===== INSTALLED-APP CHECK =====" -ForegroundColor Cyan
if (Test-Path -LiteralPath $InstalledExe -PathType Leaf) {
    $InstalledHash = (Get-FileHash -LiteralPath $InstalledExe -Algorithm SHA256).Hash
    if ($InstalledHash -eq $ExeHash) {
        Write-Host "Installed app already matches this build: $InstalledExe" -ForegroundColor Green
        Write-Host "SHA256: $InstalledHash"
    } else {
        Write-Host "Installed app does NOT match this build yet: $InstalledExe" -ForegroundColor Yellow
        Write-Host "  Installed SHA256: $InstalledHash"
        Write-Host "  This build SHA256: $ExeHash"
        Write-Host "  Run the installer below, then re-check before calling this build live." -ForegroundColor Yellow
    }
} else {
    Write-Host "Nothing installed yet at $InstalledExe. Run the installer below." -ForegroundColor Yellow
}

# Next steps (printed only; this script never installs or launches anything).
$NewInstaller = @(Get-ChildItem -LiteralPath $Nsis -Filter "*.exe" -File)[0].FullName
Write-Host "`n===== HOW TO INSTALL AND LAUNCH THE UPDATED APP =====" -ForegroundColor Cyan
Write-Host "1. Close Atlas Chat if it is open (also check the system tray)."
Write-Host "2. Run the installer (launches Atlas Chat automatically when you click Finish; updates keep your existing folder and data):"
Write-Host "   Start-Process `"$NewInstaller`""
Write-Host "3. If something is wrong, the previous release files are in:"
Write-Host "   $BackupRoot"
Write-Host "4. After installing, confirm it took:"
Write-Host "   Get-FileHash `"$InstalledExe`" -Algorithm SHA256"
Write-Host "   (expect $ExeHash)"

